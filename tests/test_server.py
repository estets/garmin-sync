import base64
import contextlib
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

import httpx

from garmin_sync.server import create_app

BASE = "http://127.0.0.1:8798"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@contextlib.asynccontextmanager
async def serving(cfg, client, store):
    """The app with its lifespan, entered and left inside the test's own task (anyio cancel scopes demand that)."""
    app = create_app(cfg, client, store)
    app.state.oauth.fail_delay = 0
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
            yield c


async def authorize(http, password="correct horse battery"):
    reg = (await http.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT]})).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    form = {"response_type": "code", "client_id": reg["client_id"], "redirect_uri": REDIRECT, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "s1", "pw": password}
    r = await http.post("/oauth/authorize", data=form)
    if r.status_code != 303:
        return r, None
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["s1"] and r.headers["location"].startswith(REDIRECT)
    tok = await http.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": reg["client_id"],
                                                "code": q["code"][0], "redirect_uri": REDIRECT, "code_verifier": verifier})
    return tok, reg


async def call(http, token, tool, **args):
    r = await http.post("/mcp", headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    assert r.status_code == 200, r.text
    return json.loads(r.json()["result"]["content"][0]["text"])


async def test_mcp_needs_a_token(cfg, client, store):
    async with serving(cfg, client, store) as http:
        r = await http.post("/mcp", json={})
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == 'Bearer resource_metadata="http://127.0.0.1:8798/.well-known/oauth-protected-resource"'
        assert (await http.post("/mcp", json={}, headers={"authorization": "Bearer nope"})).status_code == 401
        assert (await http.get("/mcp/anything")).status_code == 401
        meta = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/oauth/register")
        spoofed = (await http.get("/.well-known/oauth-protected-resource", headers={"host": "evil.example"})).json()
        assert spoofed["resource"] == "https://garmin.example/mcp"




async def test_oauth_rejects(cfg, client, store):
    async with serving(cfg, client, store) as http:
        bad = await http.post("/oauth/register", json={"redirect_uris": ["https://evil.example/cb"]})
        assert bad.status_code == 400
        r, _ = await authorize(http, "wrong")
        assert r.status_code == 401 and "wrong password" in r.text
        tok, reg = await authorize(http)
        assert tok.status_code == 200
        replay = await http.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": reg["client_id"],
                                                       "code": "x", "redirect_uri": REDIRECT, "code_verifier": "y"})
        assert replay.status_code == 400




async def test_password_change_logs_everyone_out(cfg, client, store):
    async with serving(cfg, client, store) as http:
        tok, reg = await authorize(http)
        access, refresh = tok.json()["access_token"], tok.json()["refresh_token"]
        assert (await call(http, access, "daily", start="2026-12-20", end="2026-12-20"))["ok"]
        new = await http.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": reg["client_id"], "refresh_token": refresh})
        assert new.status_code == 200
        again = await http.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": reg["client_id"], "refresh_token": refresh})
        assert again.status_code == 400                                    # refresh tokens rotate
        cfg.password_file.write_text("something else")
        r = await http.post("/mcp", json={}, headers={"authorization": f"Bearer {new.json()['access_token']}"})
        assert r.status_code == 401




async def test_tools(cfg, client, store, fake):
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        hdr = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"}
        lst = await http.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in lst.json()["result"]["tools"]}
        assert {"status", "daily", "sleep", "readiness", "activities", "activity_stream", "garmin_get", "workout_create",
                "workout_delete", "calendar", "log_weight"} <= names

        d = await call(http, token, "daily", start="2026-12-19", end="2026-12-20")
        assert [x["date"] for x in d["days"]] == ["2026-12-19", "2026-12-20"] and d["days"][0]["resting_hr"] == 44
        assert (await call(http, token, "daily", start="2020-01-01", end="2026-01-01"))["error"] == "at most 62 days per call"
        assert (await call(http, token, "sleep", date="2026-12-20"))["sleep"]["score"] == 84
        assert (await call(http, token, "activities", start="2026-12-01", end="2026-12-31"))["count"] == 2
        st = await call(http, token, "status")
        assert st["garmin"] == "connected" and st["time_zone"] == "Europe/Zurich" and st["devices"][0]["deviceId"] == 7

        w = await call(http, token, "workout_create", name="Easy", sport="running", date="2026-12-24", push_to_watch=True,
                       steps=[{"type": "interval", "duration": "40:00", "target": {"hr_zone": 2}}])
        assert w == {"ok": True, "workout_id": 901, "name": "Easy", "est_min": 40.0, "pushed_to_watch": True,
                     "scheduled": {"scheduled_id": 55, "date": "2026-12-24", "workout_id": 901, "name": "x"}}
        assert ("schedule_workout", (901, "2026-12-24"), {}) in fake.calls
        bad = await call(http, token, "workout_create", name="x", sport="hiking", steps=[{"type": "interval"}])
        assert not bad["ok"] and "other" in bad["error"] and sum(c[0] == "upload_workout" for c in fake.calls) == 1

        g = await call(http, token, "garmin_get", method="get_devices")
        assert g["result"] == [{"deviceId": 7, "productDisplayName": "fenix"}]
        no = await call(http, token, "garmin_get", method="delete_workout", args={"workout_id": 1})
        assert not no["ok"] and not any(c[0] == "delete_workout" for c in fake.calls)      # writes cannot go through garmin_get
        assert (await call(http, token, "log_weight", kg=5))["error"].startswith("kg must be")




async def test_not_logged_in_is_explained(cfg, store):
    async with serving(cfg, None, store) as http:                      # real client, no tokens on disk
        token = (await authorize(http))[0].json()["access_token"]
        r = await call(http, token, "sleep", date="2026-12-20")
        assert not r["ok"] and "garmin-sync login" in r["error"]
        assert "garmin-sync login" in (await call(http, token, "status"))["garmin"]
