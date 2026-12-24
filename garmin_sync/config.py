"""Settings, all overridable with GARMIN_SYNC_* environment variables (see deploy/garmin-sync.service)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


def _env(name: str, default: str) -> str:
    return os.environ.get("GARMIN_SYNC_" + name, default)


@dataclass(frozen=True)
class Settings:
    secrets: Path                 # 700: password, oauth.json, garmin-tokens/
    data: Path                    # cache.db
    host: str
    port: int
    public_url: str
    tz: str                       # '' = ask Garmin for the account's time zone, else the system's
    sync_minutes: int             # 0 disables the background sync
    backfill_days: int
    units: str = ""               # 'metric' | 'imperial'; '' = follow the Garmin account's setting
    pool: str = ""                # default pool for swim workouts, e.g. '25yd'; '' = the pool of the latest pool swim
    allowed_hosts: tuple[str, ...] = field(default=())
    allowed_origins: tuple[str, ...] = field(default=())

    @property
    def password_file(self) -> Path: return self.secrets / "password"
    @property
    def oauth_store(self) -> Path: return self.secrets / "oauth.json"
    @property
    def tokens_dir(self) -> Path: return self.secrets / "garmin-tokens"
    @property
    def db(self) -> Path: return self.data / "cache.db"


def settings() -> Settings:
    home = Path.home()
    port = int(_env("PORT", "8798"))
    public = _env("PUBLIC_URL", "").rstrip("/")             # required to serve: the https address Claude connects to
    pub_host = urlparse(public).netloc
    hosts = [h for h in (pub_host, f"127.0.0.1:{port}", f"localhost:{port}") if h]
    hosts += [h.strip() for h in _env("ALLOWED_HOSTS", "").split(",") if h.strip()]
    origins = [o for o in (public, "https://claude.ai", "https://claude.com") if o]
    return Settings(
        secrets=Path(_env("SECRETS", str(home / ".config/garmin-sync"))),
        data=Path(_env("DATA", str(home / ".local/share/garmin-sync"))),
        host=_env("HOST", "127.0.0.1"), port=port, public_url=public, tz=_env("TZ", ""),
        sync_minutes=int(_env("SYNC_MINUTES", "20")), backfill_days=int(_env("BACKFILL_DAYS", "60")),
        units=_env("UNITS", "").strip().lower(), pool=_env("POOL", "").strip(),
        allowed_hosts=tuple(hosts), allowed_origins=tuple(origins))
