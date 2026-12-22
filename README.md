# garmin-sync

A self-hosted bridge between a Garmin watch and Claude, in both directions:

- **Garmin → Claude:** health, recovery and training data from Garmin Connect (steps, sleep, HRV, Body Battery, stress,
  training readiness and status, VO2max, activities with laps and time series) as MCP tools.
- **Claude → Garmin:** structured workouts created on the Garmin account, scheduled on the calendar and pushed to the
  watch; weigh-ins; activity names and notes.

It is one small Python service (an MCP server over Streamable HTTP) meant to run on a home server behind a Cloudflare
tunnel, added to Claude as a custom connector.

```
 watch ──BLE/Wi-Fi──> Garmin Connect <──https──> garmin-sync (forge, 127.0.0.1:8798) <── cloudflared ──> Claude
                                                  ├ SQLite cache  (~/.local/share/garmin-sync/cache.db)
                                                  ├ background sync every 20 min + 60-day backfill
                                                  └ OAuth 2.1 gate (one owner password)
```

## How it works

| Piece | File | What it does |
|---|---|---|
| Garmin client | `garmin_sync/garmin.py` | Wraps [python-garminconnect]. Resumes from saved tokens only, serialises calls (≥ 0.25 s apart), reconnects once on an auth error, stops all traffic for 15 min after a 429. |
| Cache | `garmin_sync/store.py`, `sync.py` | Raw Garmin JSON per `(kind, day)` in SQLite. A day is *final* once fetched ≥ 12 h after it ended and is then served locally forever; today and yesterday are at most 15 min old. If Garmin is unreachable, the last copy is served. |
| Views | `garmin_sync/summarize.py` | Turns Garmin's large nested JSON into compact rows. A field Garmin did not send is left out, never invented. |
| Workouts | `garmin_sync/workouts.py` | A small step language (warmup / interval / recovery / repeat, with HR, pace, power, cadence targets) compiled to Garmin's workout JSON. |
| Server | `garmin_sync/server.py` | The MCP tools, and the gate: `/mcp` always needs an OAuth bearer token. |
| OAuth | `garmin_sync/oauth.py` | lb-hub's OAuth 2.1 implementation: dynamic registration, PKCE S256, redirects only to claude.ai / claude.com / loopback, one approval password, hashed tokens, lockouts. |

### Tools

Read: `status` · `daily` · `sleep` · `readiness` · `activities` · `activity` · `activity_stream` · `workouts` ·
`workout_get` · `calendar` · `garmin_get` (any read-only `get_*` method of python-garminconnect: race predictions,
endurance score, body composition, gear, heart-rate day curve, ...) · `sync_now`

Write: `workout_create` (optionally scheduled on a date and pushed to the watch) · `workout_schedule` ·
`workout_unschedule` · `workout_delete` · `workout_push` · `log_weight` · `activity_update`

Dates are `YYYY-MM-DD` in the athlete's time zone (read from the Garmin account); `today`, `yesterday`, `-7`, `+3` work too.

## Install (forge)

```bash
git clone <this repo> ~/garmin-sync && cd ~/garmin-sync
deploy/install.sh                      # venv, units, tunnel garmin.panelwtf.com -> 127.0.0.1:8798
garmin-sync login                      # once: Garmin email, password, MFA code
```

`install.sh` is idempotent (re-run it to update). It creates:

- `~/.config/garmin-sync/` (700): `password` (the OAuth approval password, generated if missing), `oauth.json`,
  `garmin-tokens/`, optional `env`
- `~/.local/share/garmin-sync/cache.db`
- `garmin-sync.service` and `garmin-sync-tunnel.service` (system units), `~/.cloudflared/garmin-sync.yml`

Then in Claude: **Settings → Connectors → Add custom connector**, URL `https://garmin.panelwtf.com/mcp`. Claude opens
the approval page; enter the password from `~/.config/garmin-sync/password`.

Useful commands: `garmin-sync status`, `garmin-sync sync --days 7`, `journalctl -u garmin-sync -f`.

Settings (in `~/.config/garmin-sync/env`, as `GARMIN_SYNC_<NAME>=value`): `TZ` (default: the Garmin account's),
`SYNC_MINUTES` (20; 0 = off), `BACKFILL_DAYS` (60), `PORT` (8798), `PUBLIC_URL`.

## Security model

- The Garmin **password is never stored**: `garmin-sync login` uses it for one sign-in and keeps only the refreshable
  tokens (`garmin-tokens/garmin_tokens.json`, 600). It is typed on the server, never sent through Claude.
- The only listener is `127.0.0.1:8798`; the tunnel is the only way in, and `/mcp` answers 401 without a live OAuth
  token. There is no trusted listener and no static token.
- Tokens are bound to the approval password: changing `password` or deleting `oauth.json` logs every client out.
- `garmin_get` only reaches methods whose name starts with `get_`; every write is a separate, named tool.
- The unit is sandboxed (`ProtectSystem=strict`, home read-only except its two directories, no new privileges).

## Limits, stated plainly

- This uses Garmin Connect's **unofficial** web API through python-garminconnect (Garmin's official Health API is for
  approved business partners only). Garmin can change or block it; then `status` and the tool errors say so, and the
  fix is usually `pip install -U garminconnect` (re-run `deploy/install.sh`).
- Data appears here after the watch has synced to Garmin Connect (phone or Wi-Fi), not before.
- Scheduled workouts reach the watch at its next sync. Hiking and walking have no structured-workout type at Garmin:
  use `other`.
- **inReach** messages, tracking points and SOS live in Garmin Messenger / Explore, not in Garmin Connect, and are not
  exposed here. Activities recorded on the watch are, like on any fenix.
- The compact views were written against Garmin's field names without a live account at hand; if a field comes back
  empty that the Connect app shows, `garmin_get` returns the raw data and the mapping in `summarize.py` is one line.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest && .venv/bin/ruff check .
```

Tests run against a fake Garmin (`tests/conftest.py`): cache policy, error handling, the workout compiler (validated
against python-garminconnect's own typed model), the full OAuth flow and MCP tool calls over HTTP.

[python-garminconnect]: https://github.com/cyberjunky/python-garminconnect
