# Installing garmin-sync

This guide is written so that a person, or an AI assistant working on their server, can follow it top to bottom. Each
step ends with a check; do not go on until the check passes.

**If you are an AI assistant doing this for someone:** three things are theirs to do and must not go through you or
through a chat: typing the Garmin password and MFA code (step 4), reading the approval password (step 5) and approving
the connector in Claude (step 6). Run everything else, tell them exactly which command to run for those, and wait.
Ask them for the hostname before you start; do not invent one.

## What you need

| | |
|---|---|
| A machine that stays on | Linux, x86-64 or ARM64 (a small VPS, a home server, a Raspberry Pi 4/5). 200 MB RAM is plenty. |
| A hostname with https | For example `garmin.example.com`. Claude connects from the internet, so the service must be reachable at an `https://` address. Choose one of the three ways in step 2. |
| Docker, **or** Python 3.12+ with systemd | Either install path works. |
| A Garmin Connect account | With the watch syncing to it. Have the MFA method at hand if the account uses one. |
| Claude with custom connectors | Settings → Connectors → "Add custom connector" must be available on the plan. |

Throughout, replace `garmin.example.com` with the real hostname.

## 1. Get the code

```bash
git clone https://github.com/estets/garmin-sync ~/garmin-sync && cd ~/garmin-sync
```

Check: `ls` shows `pyproject.toml`, `Dockerfile`, `deploy/`.

## 2. Decide how https reaches the service

The service listens on `127.0.0.1:8798` (plain http, loopback only). Something must put https in front of it:

- **A. Cloudflare tunnel (recommended):** no open ports, works behind home routers. Needs the domain on Cloudflare.
- **B. Your own reverse proxy** (Caddy, nginx, Traefik) on a machine with ports 80/443 open and a DNS record for the
  hostname. Caddy is two lines:
  ```
  garmin.example.com {
      reverse_proxy 127.0.0.1:8798
  }
  ```
- **C. Another tunnel** (Tailscale Funnel, ngrok with a fixed domain): point it at `http://127.0.0.1:8798`.

Whatever you choose must pass the `Host` header through unchanged and must not add its own login page in front of
`/mcp`, `/oauth/*` and `/.well-known/*` (Claude has to reach them directly; the service does its own OAuth).

## 3. Install and start

### Path 1: Docker

```bash
cp .env.example .env
# edit .env: GARMIN_SYNC_PUBLIC_URL=https://garmin.example.com
docker compose up -d --build
```

With a Cloudflare tunnel (way A): in the Cloudflare dashboard create a tunnel (Zero Trust → Networks → Tunnels), add a
public hostname `garmin.example.com` with service `http://garmin-sync:8798`, copy the tunnel token into `.env` as
`TUNNEL_TOKEN=...`, and start with `docker compose --profile tunnel up -d --build` instead.

Check: `docker compose ps` shows `garmin-sync` as `healthy` within a minute, and
`curl -s http://127.0.0.1:8798/healthz` prints `ok`.

In the rest of this guide, run `garmin-sync ...` commands as `docker compose exec garmin-sync garmin-sync ...`.

### Path 2: systemd

```bash
deploy/install.sh --hostname garmin.example.com --cloudflare-tunnel
```

- `--cloudflare-tunnel` (way A) creates a tunnel named `garmin-sync`, its DNS record and a second service. It needs
  `cloudflared` installed and `cloudflared tunnel login` run once beforehand (that command opens a browser link to
  pick the domain: the owner does this).
- Without the flag (ways B and C) only the service is installed; point your proxy or tunnel at `127.0.0.1:8798`.
- Run it as the user that should own the service, not as root; it calls `sudo` for the systemd units.
- It installs into `.venv` inside the checkout, creates `~/.config/garmin-sync` and puts `garmin-sync` in
  `~/.local/bin` (open a new shell if the command is not found).

Check: the script ends with `active` and `ok <- local health`.

### Check the public address (both paths)

```bash
curl -s https://garmin.example.com/healthz                      # ok
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://garmin.example.com/mcp      # 401
curl -s https://garmin.example.com/.well-known/oauth-protected-resource             # "resource":"https://garmin.example.com/mcp"
```

All three must match. A 401 on `/mcp` is correct: it means the gate is up. If the `resource` shows a different
address, `GARMIN_SYNC_PUBLIC_URL` is wrong.

## 4. Connect the Garmin account (the owner types this)

```bash
garmin-sync login
```

It asks for the Garmin email, password and, if the account has it, the MFA code. The password is used for this one
sign-in and is not stored; only refreshable tokens are saved. It must be run in a real terminal (it prompts).

Check: it prints `Connected as <name>`, and `garmin-sync status` shows `"garmin": "connected"` and the watch under
`devices`.

## 5. The approval password (the owner reads this)

```bash
cat ~/.config/garmin-sync/password                         # systemd
docker compose exec garmin-sync cat /config/password       # Docker
```

It was generated at install. To choose your own, overwrite that file with one line of text (keep it long); changing
it signs every connected client out.

## 6. Add the connector in Claude (the owner does this)

Claude → Settings → Connectors → Add custom connector → URL `https://garmin.example.com/mcp`. Claude opens the
service's approval page; enter the approval password. On Team and Enterprise plans an owner may have to add the
connector for the organization first.

Check: in a new chat ask "Use the Garmin connector: what is my status?" It should name your watch and today's date in
your time zone. Then try "show my last 7 days" and "create a 30 minute easy run workout for tomorrow".

## Updating

```bash
cd ~/garmin-sync && git pull
docker compose up -d --build                                       # Docker
deploy/install.sh --hostname garmin.example.com [--cloudflare-tunnel]   # systemd (same options as before)
```

The Garmin login, approval password and cache are kept. If Garmin changed something and calls start failing, a newer
python-garminconnect usually fixes it: for systemd `.venv/bin/pip install -U garminconnect && sudo systemctl restart
garmin-sync`; for Docker `docker compose build --no-cache && docker compose up -d`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Service does not start, log says `GARMIN_SYNC_PUBLIC_URL is not set` | Set it (`.env`, or re-run `install.sh --hostname ...`). |
| Tools answer "Garmin is not connected" | Run `garmin-sync login`. If it was connected before, Garmin revoked the tokens: log in again. |
| `garmin-sync login` fails with 429 or a Cloudflare/"blocked" error | Garmin is throttling sign-ins from this address. Wait an hour; do not retry in a loop. Some datacenter addresses stay blocked: a home connection works better. |
| Claude says it cannot connect, or the approval page never opens | Run the three public checks in step 3. Usual causes: DNS not pointing at the proxy/tunnel, the proxy rewriting `Host`, or an access-control page in front of the service. |
| Approval page says "wrong password" | Read the file again (step 5); mind trailing spaces. After 10 wrong tries an address is locked out for 15 minutes. |
| Tools answer "Garmin rate-limited us" | Garmin returned 429; the service pauses itself for 15 minutes and serves cached data meanwhile. |
| A number is missing that the Garmin app shows | Ask Claude to fetch it raw with `garmin_get`; please open an issue with the field name. |
| Logs | `journalctl -u garmin-sync -f` or `docker compose logs -f garmin-sync`. |

## Uninstalling

```bash
docker compose --profile tunnel down -v                    # Docker: also deletes tokens and cache
# systemd:
sudo systemctl disable --now garmin-sync garmin-sync-tunnel
sudo rm /etc/systemd/system/garmin-sync.service /etc/systemd/system/garmin-sync-tunnel.service
rm -rf ~/.config/garmin-sync ~/.local/share/garmin-sync ~/.local/bin/garmin-sync
```

Then remove the connector in Claude, and the tunnel and DNS record at your provider.
