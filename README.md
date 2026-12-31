# garmin-sync

A self-hosted bridge between a Garmin watch and Claude, in both directions:

- **Garmin → Claude:** health, recovery and training data from Garmin Connect (steps, sleep, HRV, Body Battery, stress,
  training readiness and status, VO2max, activities with laps and time series) as MCP tools.
- **Claude → Garmin:** structured workouts created on the Garmin account, scheduled on the calendar and pushed to the
  watch; weigh-ins; activity names and notes.

It is one small Python service (an MCP server over Streamable HTTP) that you run on your own always-on machine and add
to Claude as a custom connector. One install serves one person: your Garmin account, your data, your server.

```
 watch ──BLE/Wi-Fi──> Garmin Connect <──https──> garmin-sync (your server, 127.0.0.1:8798) <── https ──> Claude
                                                  ├ SQLite cache
                                                  ├ background sync every 20 min + 60-day backfill
                                                  └ OAuth 2.1 gate (one owner password)
```

Not affiliated with or endorsed by Garmin. It talks to Garmin Connect's unofficial web API; see
[Limits](#limits-stated-plainly).

## Quick start

You need: a Linux machine that stays on, a hostname you control with https in front of the service (a Cloudflare
tunnel is the easiest: no open ports), and a Claude plan that allows custom connectors.

**Docker**

```bash
git clone https://github.com/estets/garmin-sync && cd garmin-sync
cp .env.example .env                    # set GARMIN_SYNC_PUBLIC_URL=https://garmin.example.com
docker compose up -d                    # or: docker compose --profile tunnel up -d   (with TUNNEL_TOKEN in .env)
docker compose exec garmin-sync garmin-sync login          # once: Garmin email, password, MFA code
docker compose exec garmin-sync cat /config/password       # the approval password for step 3
```

**systemd (no Docker)**

```bash
git clone https://github.com/estets/garmin-sync ~/garmin-sync && cd ~/garmin-sync
deploy/install.sh --hostname garmin.example.com --cloudflare-tunnel     # drop the flag to use your own reverse proxy
garmin-sync login                       # once
cat ~/.config/garmin-sync/password      # the approval password
```

**Then, in Claude:** Settings → Connectors → Add custom connector, URL `https://garmin.example.com/mcp`. Claude opens
the approval page; enter the approval password. Ask Claude "what does my Garmin status say?".

[INSTALL.md](INSTALL.md) has every step with its check, the reverse-proxy and tunnel options, updating and
troubleshooting. If you are an AI assistant installing this for someone, follow that file.

## How it works

| Piece | File | What it does |
|---|---|---|
| Garmin client | `garmin_sync/garmin.py` | Wraps [python-garminconnect]. Resumes from saved tokens only, serialises calls (≥ 0.25 s apart), reconnects once on an auth error, stops all traffic for 15 min after a 429. |
| Cache | `garmin_sync/store.py`, `sync.py` | Raw Garmin JSON per `(kind, day)` in SQLite. A day is *final* once fetched ≥ 12 h after it ended and is then served locally forever; today and yesterday are at most 15 min old. If Garmin is unreachable, the last copy is served. |
| Views | `garmin_sync/summarize.py` | Turns Garmin's large nested JSON into compact rows. A field Garmin did not send is left out, never invented. |
| Workouts | `garmin_sync/workouts.py` | A small step language (warmup / interval / recovery / repeat, with HR, pace, power, cadence targets) compiled to Garmin's workout JSON. |
| Server | `garmin_sync/server.py` | The MCP tools, and the gate: `/mcp` always needs an OAuth bearer token. |
| OAuth | `garmin_sync/oauth.py` | OAuth 2.1: dynamic registration, PKCE S256, redirects only to claude.ai / claude.com / loopback, one approval password, hashed tokens, lockouts. |

### Tools

Read: `status` · `daily` · `sleep` · `readiness` · `activities` · `activity` · `activity_stream` · `workouts` ·
`workout_get` · `exercises` · `calendar` · `garmin_get` (any read-only `get_*` method of python-garminconnect: race predictions,
endurance score, body composition, gear, heart-rate day curve, ...) · `sync_now`

Write: `workout_create` (optionally scheduled on a date and pushed to the watch) · `workout_schedule` ·
`workout_unschedule` · `workout_delete` · `workout_push` · `log_weight` · `activity_update`

Settings: `settings` reads what Garmin Connect holds for the watch and the athlete (alarms, heart-rate alerts,
pulse-ox, time and date format, units, sleep times, heart-rate and power zones, step goal) and `settings_update`
changes them, reporting what changed as read back from Garmin. Unknown setting names are refused, and watch changes
arrive at the watch's next sync. Area `sport` holds the per-sport values Garmin keeps (the lap-swim pool size,
auto-lap distance, virtual pacer) and `prefs` the device and training preferences. Data screens, watch faces, the rest
of an activity profile and sensors exist only on the watch: Garmin Connect's servers hold none of them, so no tool can
read or change them.

### Units

Results follow the Garmin account's measurement system (`status` shows it): with US units, land activities come in miles,
feet and pace per mile, and every field name says its unit (`distance_mi`, `elev_gain_ft`, `avg_pace_per_mi`). Pool swims
are always reported in the pool's own unit: a swim in a 25 yd pool is `distance_yd`, `pace_per_100yd`, `pool: "25 yd"`.

Workouts accept both systems: distances as `400m`, `1.5km`, `1mi`, `100yd`; targets as `pace` (per km), `pace_mi`,
`speed_kmh`, `speed_mph`. Swim workouts carry the pool length (`pool="25yd"`, default: the pool of your latest pool
swim, or `GARMIN_SYNC_POOL`), so the watch counts lengths and shows yards; distances must be whole pool lengths. Swim
steps take `stroke`, `equipment`, `effort` and a `pace_100` target (per 100 of the pool's unit). `log_weight` takes
`kg` or `lb`.

Strength workouts use Garmin's own exercise fields: a step names the lift (`"exercise": "Dumbbell Row"`, any of the
about 1,900 names in Garmin's catalogue; the `exercises` tool searches them), ends after `reps` and can carry a
`weight` (`"30lb"`, `"15kg"`), so the workout card reads "Dumbbell Row, 12 reps, 30 lb" instead of a note.

Dates are `YYYY-MM-DD` in the athlete's time zone (read from the Garmin account); `today`, `yesterday`, `-7`, `+3` work too.

## Configuration

Environment variables (`.env` for Docker, `~/.config/garmin-sync/env` for systemd):

| Variable | Default | Meaning |
|---|---|---|
| `GARMIN_SYNC_PUBLIC_URL` | required | The https address Claude connects to, e.g. `https://garmin.example.com` |
| `GARMIN_SYNC_TZ` | the Garmin account's | Time zone for "today" |
| `GARMIN_SYNC_UNITS` | the Garmin account's | `metric` or `imperial` |
| `GARMIN_SYNC_POOL` | pool of the latest pool swim | Default pool for swim workouts, e.g. `25yd` |
| `GARMIN_SYNC_SYNC_MINUTES` | `20` | Background sync interval; `0` = off |
| `GARMIN_SYNC_BACKFILL_DAYS` | `60` | History fetched in the background |
| `GARMIN_SYNC_PORT` / `GARMIN_SYNC_HOST` | `8798` / `127.0.0.1` | Listener |

Files: the secrets directory (`~/.config/garmin-sync`, `/config` in Docker; mode 700) holds `password`, `oauth.json`
and `garmin-tokens/`; the data directory (`~/.local/share/garmin-sync`, `/data`) holds `cache.db`.

Commands: `garmin-sync init | login [--force] | serve | status | sync --days N`.

## Security model

- The Garmin **password is never stored**: `garmin-sync login` uses it for one sign-in and keeps only the refreshable
  tokens (`garmin-tokens/garmin_tokens.json`, 600). It is typed on the server, never sent through Claude.
- The listener is `127.0.0.1:8798`; your tunnel or reverse proxy is the only way in, and `/mcp` answers 401 without a
  live OAuth token. There is no trusted listener and no static token.
- Tokens are bound to the approval password: changing `password` or deleting `oauth.json` logs every client out.
- `garmin_get` only reaches methods whose name starts with `get_`; every write is a separate, named tool.
- The systemd unit is sandboxed (`ProtectSystem=strict`, home read-only except its two directories, no new
  privileges); the container runs as a non-root user on a read-only filesystem with all capabilities dropped.
- Whoever holds the approval password can read your health data and change workouts on your Garmin account. Keep it
  to yourself; this is a single-user service, not something to share a login to.

## Limits, stated plainly

- This uses Garmin Connect's **unofficial** web API through python-garminconnect (Garmin's official Health API is for
  approved business partners only). Garmin can change or block it; then `status` and the tool errors say so, and the
  fix is usually a newer python-garminconnect (update and reinstall, see INSTALL.md). Using it may be against
  Garmin's terms of use; that risk is yours.
- Data appears here after the watch has synced to Garmin Connect (phone or Wi-Fi), not before.
- Whether the watch shows a swim step's pace target during the swim is not something Garmin Connect reports back; the
  target is stored and visible in Connect.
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
