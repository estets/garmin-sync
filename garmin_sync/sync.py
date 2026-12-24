"""Read-through cache over Garmin's per-day endpoints, plus the background sync that keeps it warm.

A day's data is final once it was fetched at least FINAL_AFTER after that day ended (in the athlete's time zone): it is
then served from SQLite forever. Until then it is refetched when older than RECENT_TTL.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .garmin import GarminClient, GarminError, NotLoggedIn, RateLimited
from .store import Store

log = logging.getLogger("garmin_sync.sync")

DAY_KINDS = {"stats": "get_stats", "sleep": "get_sleep_data", "hrv": "get_hrv_data", "readiness": "get_training_readiness",
             "training_status": "get_training_status"}
RECENT_TTL = 15 * 60
FINAL_AFTER = 12 * 3600
BACKFILL_PER_CYCLE = 10


def parse_date(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        raise ValueError(f"bad date {s!r}: use YYYY-MM-DD") from None


class Sync:
    def __init__(self, client: GarminClient, store: Store, tz: str = "", backfill_days: int = 60, units: str = ""):
        self.client, self.store, self._tz_name, self.backfill_days = client, store, tz, backfill_days
        if units not in ("", "metric", "imperial"):
            raise ValueError(f"units must be 'metric' or 'imperial', not {units!r}")
        self._units = units
        self._tz: ZoneInfo | None = None
        self.last_ok = 0.0
        self.last_error = ""

    async def units(self) -> str:
        """'metric' | 'imperial': the configured value, else the Garmin account's measurement system (asked once per
        process; the last known answer is used when Garmin cannot be reached)."""
        if not self._units:
            try:
                system = (await self.client.call("get_userprofile_settings") or {}).get("measurementSystem") or ""
                self._units = "imperial" if str(system).startswith("statute") else "metric"
                self.store.meta("units", self._units)
            except GarminError:
                return self.store.meta("units") or "metric"
        return self._units

    # --- time ------------------------------------------------------------------------------------------------------
    async def tz(self):
        if self._tz is None:
            name = self._tz_name or self.store.meta("tz")
            if not name:
                try:
                    name = await self.client.call("get_user_timezone")
                    if name:
                        self.store.meta("tz", name)
                except GarminError:
                    name = None
            try:
                self._tz = ZoneInfo(name) if name else None
            except Exception:
                self._tz = None
            if self._tz is None:
                return datetime.now().astimezone().tzinfo           # not cached: retry Garmin next time
        return self._tz

    async def today(self) -> date:
        return datetime.now(await self.tz()).date()

    async def resolve(self, s: str) -> date:
        """'' or 'today' -> today; 'yesterday'; '-3' -> three days ago; '+7' -> in a week; else YYYY-MM-DD."""
        s = (s or "today").strip().lower()
        t = await self.today()
        if s == "today": return t
        if s == "yesterday": return t - timedelta(days=1)
        if s[:1] in "+-" and s[1:].isdigit() and len(s) <= 5: return t + timedelta(days=int(s))
        return parse_date(s)

    async def _final(self, d: date, fetched_at: float) -> bool:
        end = datetime.combine(d + timedelta(days=1), datetime.min.time(), await self.tz()).timestamp()
        return fetched_at >= end + FINAL_AFTER

    # --- per-day data ----------------------------------------------------------------------------------------------
    async def day(self, d: date, kind: str, refresh: bool = False):
        key = d.isoformat()
        hit = self.store.get(kind, key)
        if hit and not refresh and (await self._final(d, hit[1]) or time.time() - hit[1] < RECENT_TTL):
            return hit[0]
        try:
            value = await self.client.call(DAY_KINDS[kind], key)
        except (NotLoggedIn, RateLimited):
            if hit:
                return hit[0]                                       # stale beats nothing
            raise
        except GarminError as e:
            log.info("%s %s: %s", kind, key, e)
            if hit:
                return hit[0]
            value = None                                            # e.g. no HRV recorded that night
        self.store.put(kind, key, value)
        return value

    async def day_all(self, d: date, refresh: bool = False) -> dict:
        return {k: await self.day(d, k, refresh) for k in DAY_KINDS}

    # --- activities ------------------------------------------------------------------------------------------------
    async def activities(self, start: date, end: date, type_key: str = "", limit: int = 100) -> tuple[list[dict], str]:
        """(activities newest first, 'garmin' | 'cache')."""
        try:
            acts = await self.client.call("get_activities_by_date", start.isoformat(), end.isoformat(), type_key or None)
            self.store.put_activities(acts or [])
            acts = sorted(acts or [], key=lambda a: str(a.get("startTimeLocal") or ""), reverse=True)
            return acts[:limit], "garmin"
        except GarminError:
            cached = self.store.activities(start.isoformat(), end.isoformat(), type_key, limit)
            if not cached:
                raise
            return cached, "cache"

    # --- background ------------------------------------------------------------------------------------------------
    async def run_once(self, recent_days: int = 2, backfill: int = BACKFILL_PER_CYCLE) -> dict:
        today = await self.today()
        for i in range(recent_days):
            await self.day_all(today - timedelta(days=i))
        acts = await self.client.call("get_activities", 0, 30)
        n_acts = self.store.put_activities(acts or [])
        have = self.store.keys("stats")
        missing = [d for d in (today - timedelta(days=i) for i in range(recent_days, self.backfill_days))
                   if d.isoformat() not in have][:backfill]
        for d in missing:
            await self.day_all(d)
        self.last_ok, self.last_error = time.time(), ""
        self.store.meta("last_sync", str(self.last_ok))
        return {"days_refreshed": recent_days, "days_backfilled": len(missing), "activities_seen": n_acts}

    async def loop(self, minutes: int) -> None:
        while True:
            try:
                log.info("sync: %s", await self.run_once())
            except NotLoggedIn as e:
                self.last_error = str(e)
                log.warning("sync skipped: %s", e)
            except Exception as e:                                   # never let the loop die
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("sync failed: %s", self.last_error)
            await asyncio.sleep(minutes * 60)
