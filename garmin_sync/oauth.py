"""OAuth 2.1 for /mcp, so only the owner's Claude clients get in.

The claude.ai connector (and Claude Code) find this on their own: /mcp answers 401 with a WWW-Authenticate header that points
at /.well-known/oauth-protected-resource; they read /.well-known/oauth-authorization-server, register (RFC 7591), send the
owner to /oauth/authorize, where the approval password is asked, and swap the code (PKCE S256 only) for tokens at /oauth/token.
- Redirects only to claude.ai / claude.com over https, or to a loopback address (Claude Code's local callback).
- Tokens are random, stored only as sha256 in ~/.config/garmin-sync/oauth.json (600): access 8 h, refresh 90 days, rotated.
- Every token is bound to the password in ~/.config/garmin-sync/password (re-read on every check): changing it logs every
  client out; deleting oauth.json does the same. A missing or empty password file means nobody can authorize, ever.
- Wrong passwords: 10 wrong in 15 min from one client IP closes the form for that IP for 15 min. There is no global
  lock (that would let an attacker lock the owner out); instead each wrong answer is delayed 1.5 s, growing with the
  number of wrong answers from everyone in the last hour, up to 10 s.
- Unauthenticated endpoints are bounded: request bodies <= 8 KB, <= 5 redirect URIs of <= 512 chars, registrations
  rate-limited per client IP (20/hour), at most 200 clients; clients without live tokens are evicted oldest-first to
  make room, a client that holds live tokens never is.
- "Client IP" is Cloudflare's Cf-Connecting-IP only for requests that arrived on the PUBLIC (tunnel) listener; on any
  other listener the header is attacker-controlled, so the socket peer counts. IPv6 addresses count per /64.
- At most MAX_PW_INFLIGHT password checks run at once; more get 429 at once. Without this, parallel guesses each
  waiting out their own delay would make the delay meaningless.
- The store is re-read when oauth.json changes on disk (deleting it revokes everything immediately).
Tokens, codes and passwords are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

ACCESS_TTL = 8 * 3600
REFRESH_TTL = 90 * 86400
CODE_TTL = 300
MAX_CLIENTS = 200
MAX_BODY = 8 * 1024
MAX_URIS = 5
MAX_URI_LEN = 512
MAX_FIELD = 1024
REG_PER_IP_HOUR = 20
FAIL_PER_IP = (10, 900)          # wrong passwords per client IP per 15 min -> that IP is locked out
FAIL_WINDOW = 3600               # wrong passwords from everyone in this window grow the delay ...
MAX_FAIL_DELAY = 10.0            # ... up to this many seconds
MAX_PW_INFLIGHT = 3              # concurrent password checks
REDIRECT_HOSTS = ("claude.ai", "claude.com")
AUTH_KEYS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "scope",
             "resource")

PAGE = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Garmin sync — allow access</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1114;color:#eee;font:16px system-ui,sans-serif}
form{display:flex;flex-direction:column;gap:12px;width:min(340px,90vw)}h1{margin:0;letter-spacing:.12em;font-size:20px;color:#4fb3ff}
p{margin:0;color:#bbb;line-height:1.4}b{color:#fff}input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid #2c3a44;background:#141c22;color:#eee}
button{background:#4fb3ff;color:#141c22;font-weight:700;border:0}.e{color:#ffb000;min-height:1.2em}</style></head><body>
<form method=post><h1>GARMIN SYNC — ALLOW ACCESS</h1><p><b>%NAME%</b> asks to read your Garmin health and training data
and to create workouts on your Garmin account.<br>It will return to <b>%HOST%</b>.</p>
%HIDDEN%<input type=password name=pw placeholder="garmin-sync password" autofocus autocomplete=current-password>
<button>allow</button><div class=e>%ERR%</div></form></body></html>"""


def _h(tok: str) -> str: return hashlib.sha256(tok.encode()).hexdigest()
def _esc(s) -> str: return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
def _hdr(request) -> dict: return {k.lower(): v for k, v in request.headers.items()}


def _json(obj, status=200):
    return JSONResponse(obj, status_code=status, headers={"Cache-Control": "no-store"})


def redirect_ok(uri: str) -> bool:
    """https://claude.ai|claude.com/... (exact host, no port) or http://<loopback>[:port]/... Never userinfo,
    backslashes, control characters or fragments."""
    if not isinstance(uri, str) or len(uri) > MAX_URI_LEN or "@" in uri or "\\" in uri or any(ord(c) < 33 for c in uri):
        return False
    try:
        u = urlparse(uri)
        port = u.port
    except Exception:
        return False
    if u.fragment or u.username is not None or u.password is not None:
        return False
    if u.scheme == "https":
        return u.netloc in REDIRECT_HOSTS and port is None
    return u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")


class BodyTooLarge(Exception):
    pass


async def _body(request, limit: int = MAX_BODY) -> bytes:
    """Read the request body, refusing more than `limit` bytes (checked while streaming, not just Content-Length)."""
    cl = request.headers.get("content-length", "")
    if cl.isdigit() and int(cl) > limit:
        raise BodyTooLarge
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise BodyTooLarge
    return bytes(buf)


async def _form(request) -> dict:
    return {k: v[0] for k, v in parse_qs((await _body(request)).decode(errors="ignore")).items()}


def client_ip(request, public_port: int | None = None) -> str:
    """Rate-limit key: Cloudflare's view of the client for tunnel traffic (requests on the public listener only), else
    the socket peer. IPv6 addresses are keyed by their /64 (one subscriber usually owns a whole /64)."""
    server = request.scope.get("server") or ("", None)
    cf = request.headers.get("cf-connecting-ip") if public_port is not None and server[1] == public_port else None
    raw = (cf or (request.client.host if request.client else "?")).strip()
    try:
        a = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return raw[:64]
    if isinstance(a, ipaddress.IPv6Address):
        if a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(ipaddress.IPv6Network((a, 64), strict=False))
    return str(a)


def _bounded(handler):
    async def wrapped(self, request):
        try:
            return await handler(self, request)
        except BodyTooLarge:
            return _json({"error": "invalid_request", "error_description": f"body over {MAX_BODY} bytes"}, 413)
    wrapped.__name__ = handler.__name__
    return wrapped


class OAuth:
    def __init__(self, store: Path, password_file: Path, public_url: str, allowed_hosts: list[str],
                 resource_name: str = "Garmin sync", fail_delay: float = 1.5, public_port: int | None = None):
        self.store, self.password_file = Path(store), Path(password_file)
        self.public_url, self.allowed_hosts = public_url.rstrip("/"), set(allowed_hosts)
        self.resource_name, self.fail_delay, self.public_port = resource_name, fail_delay, public_port
        self._pw_inflight = 0
        self._v: dict | None = None
        self._key = None                                  # (inode, mtime, size) of the store we loaded
        self._codes: dict[str, dict] = {}
        self._fail: list[tuple[float, str]] = []          # (time, client ip) of wrong passwords
        self._regs: list[tuple[float, str]] = []          # (time, client ip) of registrations

    # --- state ---------------------------------------------------------------------------------------------------
    def password(self) -> str:
        """The approval password, re-read every time; '' if missing (then nothing ever authorizes)."""
        try:
            return self.password_file.read_text().strip()
        except OSError:
            return ""

    def failure_delay(self) -> float:
        """Delay for a wrong password: fail_delay, growing by 10 % per wrong answer (anyone's) in the last hour,
        capped at MAX_FAIL_DELAY. Slows distributed guessing without ever locking the owner out."""
        recent = sum(time.time() - t < FAIL_WINDOW for t, _ in self._fail)
        return min(MAX_FAIL_DELAY, self.fail_delay * (1 + recent / 10))

    def _pwmark(self, pw: str) -> str: return _h("garmin-sync-oauth|" + pw)[:16]

    def _stat_key(self):
        try:
            st = self.store.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _load(self) -> dict:
        """The store, re-read whenever oauth.json changed on disk; a missing file is an empty store."""
        key = self._stat_key()
        if self._v is None or key != self._key:
            self._v = {"clients": {}, "tokens": {}}
            if key is not None:
                try:
                    v = json.loads(self.store.read_text())
                    if isinstance(v, dict):
                        self._v = {"clients": dict(v.get("clients") or {}), "tokens": dict(v.get("tokens") or {})}
                except Exception:
                    pass
            self._key = key
        return self._v

    def _save(self) -> None:
        v = self._load(); now = time.time()
        v["tokens"] = {k: t for k, t in v["tokens"].items() if t["exp"] > now}
        self.store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.store.with_name(self.store.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(v, f)
        os.replace(tmp, self.store)
        self._key = self._stat_key()

    # --- helpers used by the gate ----------------------------------------------------------------------------------
    def origin(self, hdr: dict, scheme: str = "http") -> str:
        """Public origin of this request (the tunnel is https although it reaches us as plain http). Unknown Host
        headers fall back to the configured public URL, so metadata never points at an attacker-chosen host."""
        host = hdr.get("host", "")
        if host not in self.allowed_hosts or host == urlparse(self.public_url).netloc:
            return self.public_url                        # also right behind a proxy that does not say it is https
        https = scheme == "https" or hdr.get("x-forwarded-proto") == "https" or "cf-connecting-ip" in hdr
        return ("https://" if https else "http://") + host

    def check(self, tok: str | None) -> bool:
        """True if tok is a live access token issued under the current (non-empty) password."""
        pw = self.password()
        if not pw or not tok:
            return False
        t = self._load()["tokens"].get(_h(tok))
        return bool(t and t["kind"] == "access" and t["exp"] > time.time()
                    and hmac.compare_digest(t.get("pw", ""), self._pwmark(pw)))

    def challenge_header(self, hdr: dict, scheme: str = "http") -> str:
        return f'Bearer resource_metadata="{self.origin(hdr, scheme)}/.well-known/oauth-protected-resource"'

    # --- endpoints -------------------------------------------------------------------------------------------------
    async def protected_resource(self, request):
        o = self.origin(_hdr(request), request.url.scheme)
        return _json({"resource": o + "/mcp", "authorization_servers": [o], "bearer_methods_supported": ["header"],
                      "resource_name": self.resource_name})

    async def auth_server(self, request):
        o = self.origin(_hdr(request), request.url.scheme)
        return _json({"issuer": o, "authorization_endpoint": o + "/oauth/authorize", "token_endpoint": o + "/oauth/token",
                      "registration_endpoint": o + "/oauth/register", "response_types_supported": ["code"],
                      "grant_types_supported": ["authorization_code", "refresh_token"],
                      "code_challenge_methods_supported": ["S256"],
                      "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                      "scopes_supported": ["mcp"]})

    @_bounded
    async def register(self, request):
        try:
            body = json.loads((await _body(request)) or b"{}")
            assert isinstance(body, dict)
        except BodyTooLarge:
            raise
        except Exception:
            return _json({"error": "invalid_client_metadata", "error_description": "body is not a JSON object"}, 400)
        uris = body.get("redirect_uris") or []
        if (not isinstance(uris, list) or not uris or len(uris) > MAX_URIS
                or not all(isinstance(u, str) and redirect_ok(u) for u in uris)):
            return _json({"error": "invalid_redirect_uri", "error_description":
                          f"1..{MAX_URIS} URIs: https claude.ai / claude.com or a loopback address only"}, 400)
        now = time.time(); ip = client_ip(request, self.public_port)
        self._regs[:] = [(t, i) for t, i in self._regs if now - t < 3600]
        if sum(i == ip for _, i in self._regs) >= REG_PER_IP_HOUR:
            return _json({"error": "too_many_requests", "error_description": "too many registrations, try later"}, 429)
        v = self._load()
        if len(v["clients"]) >= MAX_CLIENTS:              # make room, but never evict a client that holds live tokens
            live = {t["cid"] for t in v["tokens"].values() if t["exp"] > now}
            spare = sorted((k for k in v["clients"] if k not in live), key=lambda k: v["clients"][k]["t"])
            if len(v["clients"]) - len(spare) >= MAX_CLIENTS:
                return _json({"error": "temporarily_unavailable", "error_description": "client registry full"}, 503)
            for k in spare[:len(v["clients"]) - MAX_CLIENTS + 1]:
                v["clients"].pop(k)
        self._regs.append((now, ip))
        method = body.get("token_endpoint_auth_method") or "none"
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            method = "none"
        cid = "gs-" + secrets.token_urlsafe(16); now = int(now)
        c = {"name": str(body.get("client_name") or "client")[:60], "redirect_uris": uris[:10], "method": method, "t": now}
        out = {"client_id": cid, "client_id_issued_at": now, "redirect_uris": c["redirect_uris"], "client_name": c["name"],
               "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
               "token_endpoint_auth_method": method}
        if method != "none":
            sec = secrets.token_urlsafe(32); c["secret"] = _h(sec)
            out["client_secret"] = sec; out["client_secret_expires_at"] = 0
        v["clients"][cid] = c                                 # anyone may register; registering alone grants nothing
        self._save()
        return _json(out, 201)

    @_bounded
    async def authorize(self, request):
        form = await _form(request) if request.method == "POST" else dict(request.query_params)
        p = {k: form.get(k, "") for k in AUTH_KEYS}
        if any(len(x) > MAX_FIELD for x in p.values()):
            return PlainTextResponse("request parameters too long", status_code=400)
        c = self._load()["clients"].get(p["client_id"])
        if not c or p["redirect_uri"] not in c["redirect_uris"]:
            return PlainTextResponse("unknown client or redirect", status_code=400)   # never redirect to an unknown address

        def back(**q):
            q = {k: v for k, v in q.items() if v}
            sep = "&" if "?" in p["redirect_uri"] else "?"
            return RedirectResponse(p["redirect_uri"] + sep + urlencode(q), status_code=303)

        if p["response_type"] != "code":
            return back(error="unsupported_response_type", state=p["state"])
        if p["code_challenge_method"] != "S256" or len(p["code_challenge"]) < 43:
            return back(error="invalid_request", error_description="PKCE S256 required", state=p["state"])
        sec = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}

        def page(err="", status=200):
            hidden = "".join(f'<input type=hidden name="{k}" value="{_esc(v)}">' for k, v in p.items())
            html = (PAGE.replace("%NAME%", _esc(c["name"])).replace("%HOST%", _esc(urlparse(p["redirect_uri"]).hostname or ""))
                    .replace("%HIDDEN%", hidden).replace("%ERR%", _esc(err)))
            return HTMLResponse(html, status_code=status, headers=sec)

        if request.method != "POST":
            return page()
        now = time.time(); ip = client_ip(request, self.public_port)
        self._fail[:] = [(t, i) for t, i in self._fail if now - t < max(FAIL_PER_IP[1], FAIL_WINDOW)]
        if sum(i == ip and now - t < FAIL_PER_IP[1] for t, i in self._fail) >= FAIL_PER_IP[0]:
            return page("too many wrong passwords from your address: try again in 15 minutes", 429)
        pw = self.password()
        if not pw:
            return page("access is disabled: no password is configured on the server", 503)
        if self._pw_inflight >= MAX_PW_INFLIGHT:
            return page("busy: too many password attempts in progress, try again in a few seconds", 429)
        self._pw_inflight += 1
        try:
            if not hmac.compare_digest(form.get("pw", "").encode(), pw.encode()):
                self._fail.append((now, ip))
                await asyncio.sleep(self.failure_delay())
                return page("wrong password", 401)
        finally:
            self._pw_inflight -= 1
        for k in [k for k, v in self._codes.items() if v["exp"] < now]:
            self._codes.pop(k)
        code = secrets.token_urlsafe(32)
        self._codes[code] = {"cid": p["client_id"], "redirect_uri": p["redirect_uri"], "challenge": p["code_challenge"],
                             "exp": now + CODE_TTL, "scope": p["scope"] or "mcp", "pw": self._pwmark(pw)}
        return back(code=code, state=p["state"], iss=self.origin(_hdr(request), request.url.scheme))

    def _client_auth(self, request, form, c) -> bool:
        if c["method"] == "none":
            return True
        cid, sec = form.get("client_id", ""), form.get("client_secret", "")
        a = request.headers.get("authorization", "")
        if a.lower().startswith("basic "):
            try:
                cid, _, sec = base64.b64decode(a[6:]).decode().partition(":")
            except Exception:
                return False
        return bool(sec) and hmac.compare_digest(_h(sec), c.get("secret", ""))

    def _issue(self, cid, scope, pw):
        v = self._load(); now = time.time(); mark = self._pwmark(pw)
        acc, ref = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        v["tokens"][_h(acc)] = {"kind": "access", "cid": cid, "exp": now + ACCESS_TTL, "pw": mark, "scope": scope}
        v["tokens"][_h(ref)] = {"kind": "refresh", "cid": cid, "exp": now + REFRESH_TTL, "pw": mark, "scope": scope}
        self._save()
        return _json({"access_token": acc, "token_type": "Bearer", "expires_in": ACCESS_TTL, "refresh_token": ref,
                      "scope": scope})

    @_bounded
    async def token(self, request):
        form = await _form(request)
        a = request.headers.get("authorization", "")
        if not form.get("client_id") and a.lower().startswith("basic "):
            try:
                form["client_id"] = base64.b64decode(a[6:]).decode().partition(":")[0]
            except Exception:
                pass
        v = self._load(); c = v["clients"].get(form.get("client_id", ""))
        if not c or not self._client_auth(request, form, c):
            return _json({"error": "invalid_client"}, 401)
        pw = self.password()
        if not pw:
            return _json({"error": "invalid_grant", "error_description": "authorization disabled"}, 400)
        gt = form.get("grant_type")
        if gt == "authorization_code":
            d = self._codes.pop(form.get("code", ""), None)                     # one use only
            if (not d or d["exp"] < time.time() or d["cid"] != form["client_id"]
                    or d["redirect_uri"] != form.get("redirect_uri", "") or d["pw"] != self._pwmark(pw)):
                return _json({"error": "invalid_grant"}, 400)
            ver = form.get("code_verifier", "")
            chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode()
            if not ver or not hmac.compare_digest(chal, d["challenge"]):
                return _json({"error": "invalid_grant", "error_description": "PKCE"}, 400)
            return self._issue(form["client_id"], d["scope"], pw)
        if gt == "refresh_token":
            k = _h(form.get("refresh_token", "")); t = v["tokens"].get(k)
            if (not t or t["kind"] != "refresh" or t["cid"] != form["client_id"] or t["exp"] < time.time()
                    or not hmac.compare_digest(t.get("pw", ""), self._pwmark(pw))):
                return _json({"error": "invalid_grant"}, 400)
            v["tokens"].pop(k)                                                  # rotate: a refresh token works once
            return self._issue(form["client_id"], t.get("scope", "mcp"), pw)
        return _json({"error": "unsupported_grant_type"}, 400)

    def routes(self) -> list[Route]:
        return [Route("/.well-known/oauth-protected-resource", self.protected_resource),
                Route("/.well-known/oauth-protected-resource/mcp", self.protected_resource),
                Route("/.well-known/oauth-authorization-server", self.auth_server),
                Route("/.well-known/oauth-authorization-server/mcp", self.auth_server),
                Route("/oauth/register", self.register, methods=["POST"]),
                Route("/oauth/authorize", self.authorize, methods=["GET", "POST"]),
                Route("/oauth/token", self.token, methods=["POST"])]
