#!/usr/bin/env bash
# Install or update garmin-sync on a Linux host with systemd. Run from the repository root as the user that will own
# the service (not root):
#   deploy/install.sh --hostname garmin.example.com [--cloudflare-tunnel] [--port 8798]
# --hostname            the public https name Claude will connect to (required)
# --cloudflare-tunnel   also create a Cloudflare tunnel + DNS record for that name and run it as a service
#                       (needs `cloudflared` installed and `cloudflared tunnel login` done once for the domain).
#                       Without it the service listens on 127.0.0.1 only: put your own https reverse proxy in front.
# Idempotent: re-run it after pulling a new version. Needs sudo for the systemd units.
set -euo pipefail

HOSTNAME_=""; TUNNEL=0; PORT=8798
while [ $# -gt 0 ]; do
  case "$1" in
    --hostname) HOSTNAME_="${2:-}"; shift 2 ;;
    --cloudflare-tunnel) TUNNEL=1; shift ;;
    --port) PORT="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done
[ -n "$HOSTNAME_" ] || { echo "--hostname is required, e.g. --hostname garmin.example.com" >&2; exit 2; }
case "$HOSTNAME_" in *://*|*/*) echo "--hostname takes a bare name such as garmin.example.com, not a URL" >&2; exit 2 ;; esac
[ "$(id -u)" != 0 ] || { echo "run this as the user that will own the service, not as root" >&2; exit 2; }
command -v systemctl >/dev/null || { echo "systemd not found: use Docker instead (see README)" >&2; exit 1; }
PY="$(command -v python3.13 || command -v python3.12 || command -v python3)"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || { echo "Python 3.12+ is required ($PY is older)" >&2; exit 1; }
if [ "$TUNNEL" = 1 ]; then
  command -v cloudflared >/dev/null || { echo "cloudflared is not installed" >&2; exit 1; }
  [ -f "$HOME/.cloudflared/garmin-sync.yml" ] || [ -f "$HOME/.cloudflared/cert.pem" ] \
    || { echo "run 'cloudflared tunnel login' once first" >&2; exit 1; }
fi

DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_="$(id -un)"

[ -x "$DIR/.venv/bin/python" ] || "$PY" -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install --quiet --upgrade pip
"$DIR/.venv/bin/pip" install --quiet "$DIR"
"$DIR/.venv/bin/garmin-sync" init
mkdir -p "$HOME/.local/bin" && ln -sf "$DIR/.venv/bin/garmin-sync" "$HOME/.local/bin/garmin-sync"

fill() { sed -e "s|@USER@|$USER_|g" -e "s|@DIR@|$DIR|g" -e "s|@HOME@|$HOME|g" -e "s|@HOSTNAME@|$HOSTNAME_|g" -e "s|@PORT@|$PORT|g" \
             -e "s|@CLOUDFLARED@|$(command -v cloudflared || echo /usr/bin/cloudflared)|g" "$1"; }
fill "$DIR/deploy/garmin-sync.service" | sudo tee /etc/systemd/system/garmin-sync.service >/dev/null

if [ "$TUNNEL" = 1 ]; then
  CF="$HOME/.cloudflared"
  if [ ! -f "$CF/garmin-sync.yml" ]; then
    cloudflared tunnel list --output json | grep -q '"name": *"garmin-sync"' || cloudflared tunnel create garmin-sync >/dev/null
    UUID="$(cloudflared tunnel list --output json | "$DIR/.venv/bin/python" -c \
      "import json,sys; print(next(t['id'] for t in json.load(sys.stdin) if t['name']=='garmin-sync'))")"
    [ -f "$CF/$UUID.json" ] || { echo "tunnel garmin-sync exists but $CF/$UUID.json is missing" >&2; exit 1; }
    (umask 077; cat > "$CF/garmin-sync.yml" <<YML
tunnel: $UUID
credentials-file: $CF/$UUID.json
ingress:
  - hostname: $HOSTNAME_
    service: http://127.0.0.1:$PORT
    originRequest: {connectTimeout: 10s, keepAliveTimeout: 600s}
  - service: http_status:404
YML
    )
    cloudflared tunnel route dns garmin-sync "$HOSTNAME_"
  fi
  fill "$DIR/deploy/garmin-sync-tunnel.service" | sudo tee /etc/systemd/system/garmin-sync-tunnel.service >/dev/null
fi

sudo systemctl daemon-reload
sudo systemctl enable --quiet garmin-sync
sudo systemctl restart garmin-sync
if [ "$TUNNEL" = 1 ]; then sudo systemctl enable --quiet garmin-sync-tunnel; sudo systemctl restart garmin-sync-tunnel; fi
sleep 2
systemctl is-active garmin-sync
curl -fsS "http://127.0.0.1:$PORT/healthz" && echo " <- local health"
[ "$TUNNEL" = 1 ] || echo "note: listening on 127.0.0.1:$PORT only; point your https reverse proxy for $HOSTNAME_ at it"
echo "next: 'garmin-sync login' (once), then add https://$HOSTNAME_/mcp as a custom connector in Claude"
