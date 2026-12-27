"""Thin wrapper around python-garminconnect: token-only login, one call at a time, one re-login on auth errors.

The service never sees the Garmin password: `garmin-sync login` (cli.py) asks for it interactively once and stores only
the refreshable tokens in <secrets>/garmin-tokens (600). Everything here resumes from those tokens.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("garmin_sync.garmin")
MIN_GAP = 0.25                       # seconds between Garmin requests: stay far below anything that looks like scraping


class GarminError(Exception):
    """An error safe to show to the MCP client."""


class NotLoggedIn(GarminError):
    def __init__(self, why: str = ""):
        super().__init__("Garmin is not connected" + (f" ({why})" if why else "")
                         + ": run `garmin-sync login` on the server once (it asks for the Garmin email, password and MFA code).")


class RateLimited(GarminError):
    pass


class GarminClient:
    def __init__(self, tokens_dir: Path, factory=None):
        self.tokens_dir = Path(tokens_dir)
        self._factory = factory or self._connect
        self._g = None
        self._lock = threading.Lock()
        self._last = 0.0
        self.blocked_until = 0.0          # after a 429 nothing is sent until then

    def _connect(self):
        from garminconnect import Garmin, GarminConnectAuthenticationError
        if not self.tokens_dir.exists():
            raise NotLoggedIn("no saved tokens")
        g = Garmin()
        try:
            g.login(str(self.tokens_dir))
        except GarminConnectAuthenticationError as e:
            raise NotLoggedIn("saved tokens were rejected") from e
        return g

    def call_sync(self, method: str, *args, **kwargs):
        from garminconnect import (
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
            GarminConnectTooManyRequestsError,
        )
        with self._lock:
            if time.time() < self.blocked_until:
                raise RateLimited(f"Garmin rate-limited us; paused for another {int(self.blocked_until - time.time())} s")
            for attempt in (0, 1):
                if self._g is None:
                    self._g = self._factory()
                wait = self._last + MIN_GAP - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                try:
                    if method == "put_json":            # (path, body): for endpoints the library has no method for
                        return self._g.client.put("connectapi", args[0], json=args[1])
                    return getattr(self._g, method)(*args, **kwargs)
                except GarminConnectAuthenticationError as e:
                    self._g = None                      # tokens may just have expired: reconnect once from the store
                    if attempt:
                        raise NotLoggedIn("saved tokens were rejected") from e
                except GarminConnectTooManyRequestsError as e:
                    self.blocked_until = time.time() + 900
                    raise RateLimited("Garmin answered 429 (too many requests); pausing all calls for 15 min") from e
                except GarminConnectConnectionError as e:
                    raise GarminError(f"Garmin Connect error on {method}: {str(e)[:300]}") from e
                finally:
                    self._last = time.monotonic()

    async def call(self, method: str, *args, **kwargs):
        return await asyncio.to_thread(self.call_sync, method, *args, **kwargs)

    def reset(self) -> None:
        with self._lock:
            self._g = None
