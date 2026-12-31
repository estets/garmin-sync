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
        assert (await call(http, token, "log_weight", kg=5))["error"].startswith("weight must be")




async def test_not_logged_in_is_explained(cfg, store):
    async with serving(cfg, None, store) as http:                      # real client, no tokens on disk
        token = (await authorize(http))[0].json()["access_token"]
        r = await call(http, token, "sleep", date="2026-12-20")
        assert not r["ok"] and "garmin-sync login" in r["error"]
        assert "garmin-sync login" in (await call(http, token, "status"))["garmin"]


async def test_imperial_account_and_yard_pool(cfg, client, store, fake):
    """A US account with a 25 yd pool: miles on land, yards in the water, and swim workouts built for that pool."""
    fake.system = "statute_us"
    store.put_activities([{"activityId": 77, "startTimeLocal": "2026-12-21 18:32:17", "activityType": {"typeKey": "lap_swimming"},
                           "distance": 731.52, "averageSpeed": 0.727, "poolLength": 2286.0,
                           "unitOfPoolLength": {"unitId": 230, "unitKey": "yard", "factor": 91.44}}])   # as the list gives it
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        st = await call(http, token, "status")
        assert st["units"] == "imperial" and st["default_pool"] == "25yd"
        d = await call(http, token, "daily", start="2026-12-20", end="2026-12-20")
        assert d["units"] == "imperial" and d["days"][0]["distance_mi"] == 6.14 and "distance_km" not in d["days"][0]
        acts = (await call(http, token, "activities", start="2026-12-01", end="2026-12-31"))["activities"]
        assert acts[0]["distance_mi"] == 6.21 and acts[0]["avg_pace_per_mi"] == "8:03"
        swim = (await call(http, token, "activity", activity_id=77, laps=False))["activity"]
        assert swim["distance_yd"] == 800 and swim["pool"] == "25 yd" and swim["avg_pace_per_100yd"] == "2:06"

        steps = [{"repeat": 4, "steps": [{"type": "interval", "distance": "100yd", "stroke": "free"}, {"type": "rest", "duration": "0:20"}]}]
        w = await call(http, token, "workout_create", name="4x100", sport="swimming", steps=steps)
        assert w["ok"] and w["pool"] == "25yd"                                     # no pool given: the usual pool
        sent = fake.workouts[901]
        assert sent["poolLength"] == 25.0 and sent["poolLengthUnit"]["unitKey"] == "yard"
        assert sent["workoutSegments"][0]["workoutSteps"][0]["workoutSteps"][0]["preferredEndConditionUnit"]["unitKey"] == "yard"
        w = await call(http, token, "workout_create", name="4x100", sport="swimming", steps=steps, pool="50m")
        assert "whole number of 50m pool lengths" in w["error"]

        assert await call(http, token, "log_weight", lb=176.5) == {"ok": True, "logged_lb": 176.5}
        assert ("add_weigh_in", (176.5, "lbs", ""), {}) in fake.calls
        assert (await call(http, token, "log_weight", kg=80, lb=176))["error"] == "give the weight as kg OR lb"
        assert (await call(http, token, "log_weight"))["error"] == "give the weight as kg OR lb"


async def test_swim_workout_without_any_known_pool(cfg, client, store):
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        w = await call(http, token, "workout_create", name="x", sport="swimming", steps=[{"type": "interval", "distance": "100yd"}])
        assert w["ok"] and "pool" not in w and "pass pool=" in w["note"]


def test_public_url_is_required_and_proxy_safe(cfg, monkeypatch, tmp_path):
    from garmin_sync.config import settings
    from garmin_sync.oauth import OAuth
    from garmin_sync.server import serve
    monkeypatch.delenv("GARMIN_SYNC_PUBLIC_URL", raising=False)
    monkeypatch.setenv("GARMIN_SYNC_SECRETS", str(tmp_path / "s"))
    assert settings().public_url == "" and "" not in settings().allowed_hosts
    try:
        serve(settings())
        raise AssertionError("served without a public URL")
    except SystemExit as e:
        assert "GARMIN_SYNC_PUBLIC_URL" in str(e)
    o = OAuth(cfg.oauth_store, cfg.password_file, cfg.public_url, list(cfg.allowed_hosts))
    assert o.origin({"host": "garmin.example"}) == "https://garmin.example"        # a proxy that sends no forwarded-proto
    assert o.origin({"host": "127.0.0.1:8798"}) == "http://127.0.0.1:8798"


def test_init_creates_the_password_once(cfg, capsys):
    from garmin_sync.cli import cmd_init
    cfg.password_file.unlink()
    assert cmd_init(cfg) == 0
    pw = cfg.password_file.read_text().strip()
    assert len(pw) >= 20 and cfg.password_file.stat().st_mode & 0o777 == 0o600
    assert cmd_init(cfg) == 0 and cfg.password_file.read_text().strip() == pw      # never replaced
    assert pw not in capsys.readouterr().out                                       # and never printed


async def test_settings_read_and_write(cfg, client, store, fake):
    import random
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        s = await call(http, token, "settings")
        w = s["watch"]
        assert w["timeFormat"] == "time_twelve_hr" and "backlightMode" not in w and "supportedLanguages" not in w    # no nulls, no capability lists
        assert w["alarms"] == [{"alarmId": 1, "alarmMode": "OFF", "alarmTime": 480, "alarmDays": ["ONCE"], "time": "08:00"}]
        assert w["controlsMenuList"] == ["LTE", "FLASHLIGHT"] and w["activityTracking"] == {"highHrAlertEnabled": True, "highHrAlertThreshold": 120}
        assert s["user"]["userSleep"]["sleepTime"] == 79200 and s["hr_zones"][0]["maxHeartRateUsed"] == 175
        assert s["power_zones"][1]["sport"] == "RUNNING" and s["steps_goal"]["deviceGoal"] == 4670
        assert set(await call(http, token, "settings", area="hr_zones")) == {"ok", "hr_zones"}

        fake.calls.clear()
        r = await call(http, token, "settings_update", area="watch", changes={"activityTracking": {"highHrAlertThreshold": 130}})
        assert r["changed"] == {"activityTracking.highHrAlertThreshold": [120, 130]} and "next sync" in r["note"]
        dev, sent = next(c for c in fake.calls if c[0] == "update_device_settings")[1]
        assert dev == 7 and sent["activityTracking"] == {"highHrAlertEnabled": True, "highHrAlertThreshold": 130, "moveAlertEnabled": None}
        assert sent["alarms"] == fake.device["alarms"] and sent["timeFormat"] == "time_twelve_hr"        # the whole object goes back
        random.shuffle(fake.device["liveEventSharingMsgContents"])                                       # Garmin reorders such lists
        r = await call(http, token, "settings_update", area="watch", changes={"timeFormat": "time_twelve_hr"})
        assert r["changed"] == {} and "nothing reads back differently" in r["note"]
        alarms = [{**fake.device["alarms"][0], "alarmMode": "ON", "alarmTime": 390}]
        r = await call(http, token, "settings_update", area="watch", changes={"alarms": alarms})
        assert fake.device["alarms"][0]["alarmTime"] == 390 and "alarms" in r["changed"]

        for changes, msg in (({"timeFromat": "x"}, "unknown setting 'timeFromat'"), ({"deviceId": 9}, "cannot be changed"),
                             ({"supportedLanguages": []}, "cannot be changed"), ({"activityTracking": {"nope": 1}}, "unknown setting 'activityTracking.nope'"),
                             ({"activityTracking": 5}, "is an object"), ({}, "non-empty")):
            assert msg in (await call(http, token, "settings_update", area="watch", changes=changes))["error"], changes
        assert len([c for c in fake.calls if c[0] == "update_device_settings"]) == 3                                                     # refused before any write

        r = await call(http, token, "settings_update", area="user", changes={"userData": {"measurementSystem": "metric"}})
        assert r["changed"] == {"userData.measurementSystem": ["statute_us", "metric"]} and fake.user["userData"]["weight"] == 78500.0
        assert "cannot be changed" in (await call(http, token, "settings_update", area="user", changes={"id": 1}))["error"]

        r = await call(http, token, "settings_update", area="hr_zones", changes={"sport": "default", "maxHeartRateUsed": 178})
        assert r["changed"] == {"maxHeartRateUsed": [175, 178]} and fake.hr[0]["zone2Floor"] == 105
        r = await call(http, token, "settings_update", area="power_zones", changes={"sport": "RUNNING", "functionalThresholdPower": 410.0})
        assert r["changed"] == {"functionalThresholdPower": [402.0, 410.0]} and fake.power[0]["functionalThresholdPower"] == 218.0
        assert "no zones for sport 'ROWING'" in (await call(http, token, "settings_update", area="hr_zones", changes={"sport": "ROWING", "zone1Floor": 1}))["error"]
        assert "need the sport" in (await call(http, token, "settings_update", area="hr_zones", changes={"zone1Floor": 1}))["error"]

        r = await call(http, token, "settings_update", area="steps_goal", changes={"steps": 8000})
        assert r["changed"]["userGoal"] == [0, 8000] and ("set_steps_goal", (8000,), {}) in fake.calls
        await call(http, token, "settings_update", area="steps_goal", changes={"steps": 0})
        assert fake.steps["userGoalCategory"] == "my-auto"
        assert "must be" in (await call(http, token, "settings_update", area="steps_goal", changes={"steps": -5}))["error"]
        assert "unknown area" in (await call(http, token, "settings_update", area="faces", changes={"a": 1}))["error"]


async def test_sport_and_preference_settings(cfg, client, store, fake):
    """The per-device store, in the shapes a fenix returns: it is where the lap-swim pool size lives."""
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        s = (await call(http, token, "settings", area="sport"))["sport"]
        assert s["lap_swim_pool"] == "25yd" and len(s["values"]) == 5
        assert {"setting": "POOL_LENGTH", "sport": 5, "subsport": 17, "sport_name": "swimming/lap_swimming", "value": 2286.0} in s["values"]
        p = (await call(http, token, "settings", area="prefs"))["prefs"]["values"]
        assert {"setting": "TEMPERATURE_UNIT", "value": "statute_us"} in p and len(p) == 4          # derived and deleted entries are left out
        assert {"setting": "DAY_OF_WEEK_DAILY_SUGGESTED_WORKOUT_PREFERENCE", "index": 5, "value": 2} in p
        assert set(await call(http, token, "settings")) == {"ok", "watch", "sport", "prefs", "user", "hr_zones", "power_zones", "steps_goal"}

        r = await call(http, token, "settings_update", area="sport", changes={"pool": "50m"})
        assert r["changed"] == {"POOL_LENGTH swimming/lap_swimming 5 17": [2286.0, 5000.0], "POOL_LENGTH_UNIT swimming/lap_swimming 5 17": ["statute_us", "metric"]}
        kind, path, sent = next(c for c in fake.calls if c[0] == "put")[1]
        assert path == "/devicesettings-service/device/7" and len(sent["settingValues"]) == 11      # the whole store goes back
        assert (await call(http, token, "settings", area="sport"))["sport"]["lap_swim_pool"] == "50m"
        await call(http, token, "settings_update", area="sport", changes={"pool": "25yd"})
        assert fake.store_doc["settingValues"][0]["floatValue"] == 2286.0

        r = await call(http, token, "settings_update", area="sport", changes={"setting": "virtual_pacer_pace", "sport": 1, "value": 2800})
        assert r["changed"] == {"VIRTUAL_PACER_PACE running 1 59": [2899, 2800]}
        r = await call(http, token, "settings_update", area="prefs", changes={"setting": "DAY_OF_WEEK_DAILY_SUGGESTED_WORKOUT_PREFERENCE", "index": 0, "value": 1})
        assert list(r["changed"].values()) == [[0, 1]]
        r = await call(http, token, "settings_update", area="prefs", changes={"setting": "TEMPERATURE_UNIT", "value": "metric"})
        assert list(r["changed"].values()) == [["statute_us", "metric"]]

        puts = len([c for c in fake.calls if c[0] == "put"])
        for area, changes, msg in (("sport", {"setting": "VIRTUAL_PACER_PACE", "value": 1}, "exists 2 times"),
                                   ("sport", {"setting": "DATA_SCREENS", "value": 1}, "no sport setting"),
                                   ("sport", {"setting": "TEMPERATURE_UNIT", "value": "metric"}, "no sport setting"),
                                   ("prefs", {"setting": "AGE", "value": 30}, "no prefs setting"),
                                   ("prefs", {"setting": "WEEKLY_TRAINING_REPORT_ENABLED", "value": "yes"}, "same kind"),
                                   ("sport", {"setting": "AUTO_LAP_DISTANCE_IN_METERS", "value": "far"}, "same kind"),
                                   ("sport", {"pool": "3km"}, "bad pool"), ("sport", {"value": 1}, "changes must be")):
            assert msg in (await call(http, token, "settings_update", area=area, changes=changes))["error"], changes
        assert len([c for c in fake.calls if c[0] == "put"]) == puts                               # refused before any write


async def test_exercise_search_tool_and_strength_create(cfg, client, store, fake):
    async with serving(cfg, client, store) as http:
        token = (await authorize(http))[0].json()["access_token"]
        r = await call(http, token, "exercises", query="goblet")
        assert r["exercises"][0]["exercise"] == "Goblet Squat" and r["exercises"][0]["category"] == "SQUAT"
        assert "no exercise name holds" in (await call(http, token, "exercises", query="zzzz"))["error"]
        w = await call(http, token, "workout_create", name="Rows", sport="strength_training",
                       steps=[{"repeat": 2, "steps": [{"exercise": "Dumbbell Row", "reps": 12, "weight": "30lb"}, {"type": "rest", "duration": "2:00"}]}])
        assert w["ok"]
        sent = fake.workouts[w["workout_id"]]["workoutSegments"][0]["workoutSteps"][0]["workoutSteps"][0]
        assert sent["exerciseName"] == "DUMBBELL_ROW" and sent["weightValue"] == 30.0
        bad = await call(http, token, "workout_create", name="x", sport="strength", steps=[{"exercise": "Dumbel Rows", "reps": 5}])
        assert "unknown exercise" in bad["error"]
