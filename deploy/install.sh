#!/usr/bin/env bash
# Install or update garmin-sync on this host. Run from the repository root as the user that will own the service:
#   deploy/install.sh [--hostname garmin.example.com] [--no-tunnel]
# Idempotent: re-run it after pulling a new version. Needs passwordless sudo for the two systemd units.
set -euo pipefail

HOSTNAME_="garmin.panelwtf.com"; TUNNEL=1
while [ $# -gt 0 ]; do
  case "$1" in
    --hostname) HOSTNAME_="$2"; shift 2 ;;
    --no-tunnel) TUNNEL=0; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_="$(id -un)"
SECRETS="$HOME/.config/garmin-sync"
DATA="$HOME/.local/share/garmin-sync"
PORT=8798

[ -x "$DIR/.venv/bin/python" ] || python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install --quiet --upgrade pip
"$DIR/.venv/bin/pip" install --quiet "$DIR"

install -d -m 700 "$SECRETS" "$DATA"
if [ ! -s "$SECRETS/password" ]; then
  (umask 077; "$DIR/.venv/bin/python" -c "import secrets; print(secrets.token_urlsafe(18))" > "$SECRETS/password")
  echo "generated the approval password: $SECRETS/password (read it there; replace it with your own if you like)"
fi
mkdir -p "$HOME/.local/bin" && ln -sf "$DIR/.venv/bin/garmin-sync" "$HOME/.local/bin/garmin-sync"

fill() { sed -e "s|@USER@|$USER_|g" -e "s|@DIR@|$DIR|g" -e "s|@HOME@|$HOME|g" -e "s|@HOSTNAME@|$HOSTNAME_|g" \
             -e "s|@CLOUDFLARED@|$(command -v cloudflared || echo /usr/bin/cloudflared)|g" "$1"; }
fill "$DIR/deploy/garmin-sync.service" | sudo -n tee /etc/systemd/system/garmin-sync.service >/dev/null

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
  fill "$DIR/deploy/garmin-sync-tunnel.service" | sudo -n tee /etc/systemd/system/garmin-sync-tunnel.service >/dev/null
fi

sudo -n systemctl daemon-reload
sudo -n systemctl enable --quiet garmin-sync
sudo -n systemctl restart garmin-sync
if [ "$TUNNEL" = 1 ]; then sudo -n systemctl enable --quiet garmin-sync-tunnel; sudo -n systemctl restart garmin-sync-tunnel; fi
sleep 2
systemctl is-active garmin-sync
curl -fsS "http://127.0.0.1:$PORT/healthz" && echo " <- local health"
echo "next: 'garmin-sync login' (once), then add https://$HOSTNAME_/mcp as a custom connector in Claude"
