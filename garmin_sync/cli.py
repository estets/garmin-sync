"""garmin-sync init | login [--force] | serve | status | sync [--days N]"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
import time

from .config import settings


def cmd_login(cfg, force: bool) -> int:
    """Interactive, once: the password is typed here, used for one login and never stored; only tokens are saved."""
    from garminconnect import Garmin
    cfg.secrets.mkdir(parents=True, exist_ok=True, mode=0o700)
    tokens = cfg.tokens_dir
    if tokens.exists() and not force:
        try:
            g = Garmin()
            g.login(str(tokens))
            print(f"Already connected as {g.get_full_name()}. Use `garmin-sync login --force` to connect a different account.")
            return 0
        except Exception as e:
            print(f"Saved tokens no longer work ({type(e).__name__}); logging in again.")
    if tokens.exists():
        tokens.rename(tokens.with_name(f"{tokens.name}.old-{int(time.time())}"))
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password (not stored): ")
    g = Garmin(email, password, prompt_mfa=lambda: input("Garmin MFA code (from email/app): ").strip())
    try:
        g.login(str(tokens))
    except Exception as e:
        print(f"Login failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    os.chmod(cfg.secrets, 0o700)
    print(f"Connected as {g.get_full_name()}. Tokens saved in {tokens}. The service picks them up by itself.")
    return 0


def cmd_init(cfg) -> int:
    """Create the secrets and data directories and, if there is none, the approval password. Safe to repeat."""
    import secrets
    for d in (cfg.secrets, cfg.data):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)
    pw = cfg.password_file
    if pw.is_file() and pw.read_text().strip():
        print(f"approval password already set: {pw}")
    else:
        fd = os.open(pw, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(18) + "\n")
        print(f"generated the approval password: {pw} (read it there; replace it with your own if you like)")
    return 0


def _service(cfg):
    from .garmin import GarminClient
    from .server import Service
    from .store import Store
    from .sync import Sync
    client, store = GarminClient(cfg.tokens_dir), Store(cfg.db)
    return Service(client, store, Sync(client, store, cfg.tz, cfg.backfill_days, cfg.units))


def main() -> None:
    logging.basicConfig(level=os.environ.get("GARMIN_SYNC_LOG", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="garmin-sync", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    from importlib.metadata import version
    ap.add_argument("--version", action="version", version=version("garmin-sync"))
    sub.add_parser("init", help="create the config directory and the approval password")
    sub.add_parser("serve", help="run the MCP server")
    sub.add_parser("login", help="connect the Garmin account (interactive)").add_argument("--force", action="store_true")
    sub.add_parser("status", help="show connection and cache state")
    sub.add_parser("sync", help="sync now").add_argument("--days", type=int, default=2)
    a = ap.parse_args()
    cfg = settings()
    if a.cmd == "serve":
        from .server import serve
        serve(cfg)
    elif a.cmd == "init":
        sys.exit(cmd_init(cfg))
    elif a.cmd == "login":
        sys.exit(cmd_login(cfg, a.force))
    elif a.cmd == "status":
        print(json.dumps(asyncio.run(_service(cfg).status()), indent=2, default=str))
    elif a.cmd == "sync":
        print(json.dumps(asyncio.run(_service(cfg).sync.run_once(a.days, backfill=cfg.backfill_days)), indent=2))


if __name__ == "__main__":
    main()
