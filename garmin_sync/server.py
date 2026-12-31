"""garmin-sync: one Streamable-HTTP MCP server between Claude and Garmin Connect. See README.md."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from datetime import timedelta
from urllib.parse import urlparse

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.routing import Route

from . import summarize as S
from . import watch as WS
from . import workouts as W
from .config import Settings, settings
from .garmin import GarminClient, GarminError
from .oauth import OAuth
from .store import Store
from .sync import Sync

log = logging.getLogger("garmin_sync")

INSTRUCTIONS = """Garmin Connect for one athlete (a fenix watch): read health, recovery and training data, and write
structured workouts back to the watch. Distances, paces and elevation come in the units of the Garmin account
(status() says which: imperial = miles, feet, pace per mile); every field name carries its unit (distance_mi,
pace_per_100yd, ...). Pool swims are always in the pool's own unit, yards in a yard pool.
Dates are YYYY-MM-DD in the athlete's time zone; 'today', 'yesterday', '-7'
(days ago) and '+3' (days ahead) also work.
- Start with daily() for the overview (steps, sleep, HRV, Body Battery, readiness, training load), activities() for
  workouts done, then activity()/activity_stream() for one session. sleep() and readiness() give one day in detail.
- Anything else Garmin knows (race predictions, endurance score, body composition, gear, ...) is reachable through
  garmin_get(method, args), which calls any read-only get_* method of python-garminconnect.
- Strength sessions: name each lift with a step's "exercise" (search exercises() for Garmin's name), with "reps" and
  "weight", so the watch shows them and logs each set by name. Do not put the lift only in the note.
- To put a session on the watch: workout_create(name, sport, steps, date=...) creates it and schedules it on that day;
  it reaches the watch at its next sync with Garmin Connect. workout_push sends one to the watch right away instead.
- settings() shows what Garmin Connect holds of the watch's and the athlete's settings (alarms, heart-rate alerts,
  formats, units, heart-rate and power zones, step goal); settings_update(area, changes) changes them. Ask the athlete
  before changing a setting they did not ask for. For swimming, Garmin holds the lap-swim pool size (area 'sport');
  data screens, watch faces and the rest of an activity profile exist only on the watch and are not reachable.
- Every result is compact JSON; on failure {ok:false,error}. If the error says Garmin is not connected, the owner has
  to run `garmin-sync login` on the server."""

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
RW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DEL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
MAX_DAYS = 62


def dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str)


async def _safe(coro, limit: float = 170) -> str:
    """Hard timeout + no stack traces to the client: errors come back as {ok:false,error}."""
    try:
        return dumps(await asyncio.wait_for(coro, limit))
    except TimeoutError:
        return dumps({"ok": False, "error": f"timed out after {limit:.0f}s (Garmin is slow; data fetched so far is cached, try again)"})
    except (GarminError, ValueError, KeyError, TypeError) as e:
        return dumps({"ok": False, "error": str(e).strip('"')})
    except Exception as e:
        log.exception("tool error")
        return dumps({"ok": False, "error": f"{type(e).__name__}: {e}"})


def _trim(obj, max_chars: int):
    text = dumps(obj)
    if len(text) <= max_chars:
        return obj
    return {"truncated": True, "chars": len(text), "hint": "narrow the request or raise max_chars", "head": text[:max_chars]}


class Service:
    def __init__(self, client: GarminClient, store: Store, sync: Sync, pool: str = ""):
        self.g, self.store, self.sync, self.pool = client, store, sync, pool

    async def default_pool(self) -> str:
        """The configured pool ('25yd'), else the pool of the most recent pool swim, else ''."""
        if self.pool:
            return self.pool
        for a in self.store.activities("2000-01-01", "2999-12-31", "lap_swimming", 3):
            found = W.pool_of(a)
            if not found and a.get("activityId"):
                try:
                    aid = str(a["activityId"])
                    found = W.pool_of((await self._cached("activity", aid, "get_activity", aid) or {}).get("summaryDTO") or {})
                except GarminError:
                    found = None
            if found:
                return found
        return ""

    async def status(self) -> dict:
        out = {"ok": True, "garmin": "connected", "cache": self.store.counts(),
               "last_sync_min_ago": round((time.time() - self.sync.last_ok) / 60, 1) if self.sync.last_ok else None,
               "last_sync_error": self.sync.last_error or None}
        try:
            devs = await self.g.call("get_devices")
            out["devices"] = [{k: d.get(k) for k in ("deviceId", "productDisplayName", "displayName", "softwareVersionString")
                               if d.get(k) is not None} for d in devs or [] if isinstance(d, dict)]
            out["today"] = (await self.sync.today()).isoformat()
            out["time_zone"] = str(await self.sync.tz())
            out["units"] = await self.sync.units()
            out["default_pool"] = await self.default_pool() or None
        except GarminError as e:
            out["garmin"] = str(e)
        return out

    async def _range(self, start: str, end: str) -> list:
        a, b = await self.sync.resolve(start), await self.sync.resolve(end)
        if b < a:
            a, b = b, a
        if (b - a).days >= MAX_DAYS:
            raise ValueError(f"at most {MAX_DAYS} days per call")
        return [a + timedelta(days=i) for i in range((b - a).days + 1)]

    async def daily(self, start: str, end: str, refresh: bool) -> dict:
        today = await self.sync.today()
        days = [d for d in await self._range(start, end) if d <= today]
        units = await self.sync.units()
        return {"ok": True, "units": units,
                "days": [S.day_row(d.isoformat(), **await self.sync.day_all(d, refresh), units=units) for d in days]}

    async def sleep(self, date: str) -> dict:
        d = await self.sync.resolve(date)
        return {"ok": True, "date": d.isoformat(), "sleep": S.sleep_row(await self.sync.day(d, "sleep")),
                "hrv": S.hrv_row(await self.sync.day(d, "hrv"))}

    async def readiness(self, date: str) -> dict:
        d = await self.sync.resolve(date)
        st = await self.sync.day(d, "stats") or {}
        return {"ok": True, "date": d.isoformat(), "readiness": S.readiness_row(await self.sync.day(d, "readiness")),
                "training": S.training_row(await self.sync.day(d, "training_status")),
                "hrv": S.hrv_row(await self.sync.day(d, "hrv")),
                "body_battery": S._clean({"high": st.get("bodyBatteryHighestValue"), "low": st.get("bodyBatteryLowestValue"),
                                          "now": st.get("bodyBatteryMostRecentValue")}),
                "resting_hr": st.get("restingHeartRate"), "stress_avg": st.get("averageStressLevel")}

    async def activities(self, start: str, end: str, type: str, limit: int) -> dict:
        a, b = sorted((await self.sync.resolve(start), await self.sync.resolve(end)))
        acts, source = await self.sync.activities(a, b, type, max(1, min(limit, 200)))
        units = await self.sync.units()
        return {"ok": True, "source": source, "count": len(acts), "activities": [S.activity_row(x, units) for x in acts]}

    async def _cached(self, kind: str, key: str, method: str, *args, refresh=False):
        hit = None if refresh else self.store.get(kind, key)
        if hit:
            return hit[0]
        value = await self.g.call(method, *args)
        self.store.put(kind, key, value)
        return value

    async def activity(self, activity_id: int, laps: bool, refresh: bool) -> dict:
        aid = str(int(activity_id))
        a = await self._cached("activity", aid, "get_activity", aid, refresh=refresh) or {}
        flat = {**(a.get("summaryDTO") or {}), "activityId": a.get("activityId"), "activityName": a.get("activityName"),
                "activityType": a.get("activityTypeDTO") or a.get("activityType"), "description": a.get("description"),
                "locationName": a.get("locationName")}
        flat["avgPower"], flat["normPower"] = flat.get("averagePower"), flat.get("normalizedPower")
        flat["aerobicTrainingEffect"] = flat.get("trainingEffect")
        flat["averageRunningCadenceInStepsPerMinute"] = flat.get("averageRunCadence")
        units = await self.sync.units()
        out = {"ok": True, "activity": S.activity_row(flat, units)}
        if laps:
            splits = await self._cached("activity_splits", aid, "get_activity_splits", aid, refresh=refresh)
            out["laps"] = S.lap_rows(splits, "swim" in out["activity"].get("type", ""), units, S.swim_unit(flat, units))
            try:
                zones = await self._cached("activity_hr_zones", aid, "get_activity_hr_in_timezones", aid, refresh=refresh)
                out["hr_zones_min"] = {f"z{z.get('zoneNumber')}": round((z.get("secsInZone") or 0) / 60, 1)
                                       for z in zones or [] if isinstance(z, dict)}
            except GarminError:
                pass
        return out

    async def activity_stream(self, activity_id: int, metrics: list[str] | None, max_points: int) -> dict:
        n = max(10, min(int(max_points), 2000))
        d = await self.g.call("get_activity_details", str(int(activity_id)), n, 0)
        return {"ok": True, **S.stream(d, metrics or ["sumDuration", "sumDistance", "directHeartRate", "directSpeed",
                                                       "directElevation", "directPower", "directRunCadence"])}

    async def garmin_get(self, method: str, args: dict | None, max_chars: int) -> dict:
        from garminconnect import Garmin
        if not method.startswith("get_") or not callable(getattr(Garmin, method, None)):
            names = sorted(n for n in dir(Garmin) if n.startswith("get_") and (not method or method.lower() in n))
            return {"ok": False, "error": f"unknown read method {method!r}", "did_you_mean": names[:80]}
        return {"ok": True, "result": _trim(await self.g.call(method, **(args or {})), max(1000, min(max_chars, 200_000)))}

    async def _device(self, device_id: int) -> int:
        if device_id:
            return int(device_id)
        devs = await self.g.call("get_devices") or []
        if not devs:
            raise ValueError("no device on the Garmin account")
        return int(devs[0]["deviceId"])

    async def _settings_raw(self, area: str, device_id: int = 0):
        if area == "watch":
            return await self.g.call("get_device_settings", await self._device(device_id))
        if area in ("sport", "prefs"):
            return await self.g.call("connectapi", WS.STORE_URL.format(await self._device(device_id)))
        if area == "user":
            return await self.g.call("get_user_profile")
        if area == "hr_zones":
            return {"zones": await self.g.call("get_heart_rate_zones_v2")}
        if area == "power_zones":
            return {"zones": await self.g.call("get_power_zones")}
        if area == "steps_goal":
            return await self.g.call("get_steps_goal")
        raise ValueError(f"unknown area {area!r}; areas: {', '.join(WS.AREAS)}")

    async def settings(self, area: str, device_id: int) -> dict:
        out = {"ok": True}
        for a in ([area] if area else WS.AREAS):
            raw = await self._settings_raw(a, device_id)
            if a in ("sport", "prefs"):
                out[a] = WS.store_view(raw, a)
            else:
                out[a] = WS.watch_view(raw) if a == "watch" else WS.prune(raw.get("zones") if "zones" in a else raw)
        return out

    async def settings_update(self, area: str, changes: dict, device_id: int) -> dict:
        before = await self._settings_raw(area, device_id)
        if area == "watch":
            dev = await self._device(device_id)
            await self.g.call("update_device_settings", dev, WS.merge(before, changes, area))    # the whole object, as the app sends it
        elif area in ("sport", "prefs"):                 # the whole store goes back with one value changed
            await self.g.call("put_json", WS.STORE_URL.format(await self._device(device_id)), WS.store_set(before, changes, area))
        elif area == "user":
            merged = WS.merge(before, changes, area)
            await self.g.call("update_user_settings", {k: merged[k] for k in changes})
        elif area in ("hr_zones", "power_zones"):
            sport = str((changes or {}).get("sport") or "")
            if not sport:
                raise ValueError("changes need the sport, e.g. {\"sport\": \"DEFAULT\", \"zone2Floor\": 110}")
            new = WS.merge(WS.pick_sport(before["zones"], sport), {k: v for k, v in changes.items() if k != "sport"} or {}, area)
            if area == "hr_zones":
                await self.g.call("update_heart_rate_zones", [new])
            else:                                                                                # this endpoint takes every sport
                await self.g.call("update_power_zones", [new if z is WS.pick_sport(before["zones"], sport) else z for z in before["zones"]])
        elif area == "steps_goal":
            steps = (changes or {}).get("steps")
            if set(changes or {}) != {"steps"} or not isinstance(steps, int) or isinstance(steps, bool) or not 0 <= steps <= 100_000:
                raise ValueError("changes must be {\"steps\": N} with N from 1 to 100000, or 0 for Garmin's automatic goal")
            await self.g.call("set_steps_goal", steps or None)
        after = await self._settings_raw(area, device_id)
        if "zones" in area:
            sport = str(changes["sport"])
            changed = WS.diff(WS.pick_sport(before["zones"], sport), WS.pick_sport(after["zones"], sport))
        elif area in ("sport", "prefs"):
            changed = WS.store_diff(before, after, area)
        else:
            changed = WS.diff(before, after)
        out = {"ok": True, "area": area, "changed": changed}
        if not changed:
            out["note"] = "Garmin accepted the request but nothing reads back differently (already set, or not applied)"
        elif area != "steps_goal":
            out["note"] = "saved on Garmin Connect; the watch takes it at its next sync"
        return out

    # --- writes ----------------------------------------------------------------------------------------------------
    async def workouts(self, limit: int) -> dict:
        ws = await self.g.call("get_workouts", 0, max(1, min(limit, 100)))
        return {"ok": True, "workouts": [W.describe(w) for w in ws or []]}

    async def workout_get(self, workout_id: int) -> dict:
        return {"ok": True, "workout": W.describe(await self.g.call("get_workout_by_id", int(workout_id)))}

    async def workout_create(self, name, sport, steps, description, date, push_to_watch, pool="") -> dict:
        swim = W.SPORT_ALIASES.get(str(sport).strip().lower(), str(sport).strip().lower()) == "swimming"
        if swim and not pool:
            pool = await self.default_pool()
        payload = W.build(name, sport, steps, description, pool)
        day = (await self.sync.resolve(date)).isoformat() if date else ""
        created = await self.g.call("upload_workout", payload)
        wid = (created or {}).get("workoutId")
        out = {"ok": True, "workout_id": wid, "name": payload["workoutName"],
               "est_min": round(payload["estimatedDurationInSecs"] / 60, 1)}
        if W.pool_of(payload):
            out["pool"] = W.pool_of(payload)
        elif swim:
            out["note"] = "no pool length known: the workout has no pool size, pass pool='25yd' (or '25m', '50m')"
        if wid and day:
            try:
                out["scheduled"] = _sched(await self.g.call("schedule_workout", wid, day), day)
            except GarminError as e:
                out |= {"ok": False, "error": f"workout created but not scheduled: {e}"}
        if wid and push_to_watch:
            try:
                await self.g.call("push_workout_to_device", wid)
                out["pushed_to_watch"] = True
            except GarminError as e:
                out["pushed_to_watch"] = f"failed: {e}"
        return out

    async def workout_schedule(self, workout_id: int, date: str) -> dict:
        day = (await self.sync.resolve(date)).isoformat()
        return {"ok": True, "scheduled": _sched(await self.g.call("schedule_workout", int(workout_id), day), day)}

    async def calendar(self, start: str, end: str) -> dict:
        a, b = sorted((await self.sync.resolve(start), await self.sync.resolve(end)))
        items = await self.g.call("get_scheduled_workouts_by_period", a.isoformat(), b.isoformat())
        return {"ok": True, "scheduled": [_sched(x) for x in items or []]}

    async def log_weight(self, kg: float, when: str, lb: float = 0) -> dict:
        if bool(kg) == bool(lb):
            raise ValueError("give the weight as kg OR lb")
        value, unit = (float(lb), "lbs") if lb else (float(kg), "kg")
        if not 20 <= value * (0.45359237 if lb else 1) <= 400:
            raise ValueError("weight must be between 20 and 400 kg (44..880 lb)")
        await self.g.call("add_weigh_in", value, unit, when or "")
        return {"ok": True, f"logged_{'lb' if lb else 'kg'}": value}

    async def activity_update(self, activity_id: int, name: str, description: str | None) -> dict:
        aid, done = str(int(activity_id)), []
        if name:
            await self.g.call("set_activity_name", aid, name[:200]); done.append("name")
        if description is not None:
            await self.g.call("set_activity_description", aid, description[:2000]); done.append("description")
        if not done:
            raise ValueError("give name and/or description")
        self.store.put("activity", aid, await self.g.call("get_activity", aid))
        return {"ok": True, "updated": done}


def _sched(x, day: str = "") -> dict:
    """A scheduled-workout record without the full step tree."""
    if not isinstance(x, dict):
        return {"date": day} if day else {}
    w = x.get("workout") if isinstance(x.get("workout"), dict) else {}
    out = {"scheduled_id": x.get("workoutScheduleId") or x.get("scheduledWorkoutId") or x.get("id"),
           "date": x.get("calendarDate") or x.get("date") or x.get("scheduleDate") or day,
           "workout_id": w.get("workoutId") or x.get("workoutId"),
           "name": w.get("workoutName") or x.get("workoutName") or x.get("title"),
           "sport": (w.get("sportType") or {}).get("sportTypeKey") or x.get("sportTypeKey")}
    return {k: v for k, v in out.items() if v is not None}


def register_tools(mcp: FastMCP, svc: Service) -> None:
    async def status() -> str:
        """Is Garmin connected, which devices are on the account, the athlete's time zone and today's date, the units in use
        (metric | imperial, from the Garmin account) and the default pool for swim workouts, what the
        local cache holds and when the background sync last ran."""
        return await _safe(svc.status(), 30)

    async def daily(start: str = "-6", end: str = "today", refresh: bool = False) -> str:
        """One compact row per day (max 62): steps, distance, calories, intensity minutes, resting/min/max HR, stress,
        Body Battery high/low/charged/drained, SpO2, respiration, sleep (hours, score, deep, REM, start, end), HRV (last
        night, weekly average, status), training readiness (score, level) and training status (status, VO2max, acute and
        chronic load, ratio). Distance is in the account's units (distance_mi or distance_km).
        Finished days come from the local cache; today and yesterday are at most 15 min old.
        refresh=true refetches everything from Garmin."""
        return await _safe(svc.daily(start, end, refresh))

    async def sleep(date: str = "today") -> str:
        """One night in detail (the night that ENDED on `date`): duration, stages, score and its feedback, start/end,
        respiration, stress, SpO2, overnight HRV with baseline and status, resting HR, Body Battery change."""
        return await _safe(svc.sleep(date), 60)

    async def readiness(date: str = "today") -> str:
        """Recovery picture for one day: training readiness (score, level, recovery time, contributing factors),
        training status, VO2max, acute/chronic load, HRV status, Body Battery and resting HR."""
        return await _safe(svc.readiness(date), 60)

    async def activities(start: str = "-13", end: str = "today", type: str = "", limit: int = 50) -> str:
        """Recorded activities in a date range, newest first: id, name, start, type, distance, duration, elevation, HR,
        pace or speed, calories, training effect, training load, power, cadence, in the account's units (distance_mi,
        avg_pace_per_mi, elev_gain_ft when imperial). Pool swims: distance and pace per 100 in the pool's unit
        (distance_yd, avg_pace_per_100yd in a yard pool), pool size, lengths, strokes. type is Garmin's activity type key
        (running, trail_running, cycling, hiking, lap_swimming, strength_training, ...). `source` says whether the list
        came from Garmin or, when Garmin could not be reached, from the local cache."""
        return await _safe(svc.activities(start, end, type, limit), 60)

    async def activity(activity_id: int, laps: bool = True, refresh: bool = False) -> str:
        """One activity: its summary, and with laps=true every lap (distance, time, pace, HR, elevation, power, cadence;
        for swims each interval and rest with distance and pace per 100 in the pool's unit, lengths, stroke, strokes, SWOLF) plus minutes
        in each heart-rate zone."""
        return await _safe(svc.activity(activity_id, laps, refresh), 60)

    async def activity_stream(activity_id: int, metrics: list[str] | None = None, max_points: int = 300) -> str:
        """Time series of one activity, downsampled by Garmin to about max_points rows (10..2000): {columns, rows}.
        Default columns: sumDuration (s), sumDistance (m), directHeartRate, directSpeed (m/s), directElevation (m),
        directPower, directRunCadence. `available` lists every metric key this activity has (directLatitude,
        directLongitude, directAirTemperature, directVerticalOscillation, ...); pass the ones you want in metrics."""
        return await _safe(svc.activity_stream(activity_id, metrics, max_points), 90)

    async def garmin_get(method: str, args: dict | None = None, max_chars: int = 20000) -> str:
        """Call any read-only get_* method of python-garminconnect with keyword args, e.g.
        garmin_get('get_race_predictions'), garmin_get('get_endurance_score', {'startdate': '2026-12-01'}),
        garmin_get('get_body_composition', {'startdate': '2026-11-01', 'enddate': '2026-12-01'}),
        garmin_get('get_heart_rates', {'cdate': '2026-12-20'}), garmin_get('get_personal_record'),
        garmin_get('get_gear_stats', ...). An unknown name returns the matching method names (method='' lists them all).
        The raw result is cut at max_chars."""
        return await _safe(svc.garmin_get(method, args, max_chars), 90)

    async def workouts(limit: int = 30) -> str:
        """Structured workouts saved on the Garmin account (id, name, sport, estimated minutes), newest first."""
        return await _safe(svc.workouts(limit), 60)

    async def workout_get(workout_id: int) -> str:
        """One saved workout with its steps as an outline."""
        return await _safe(svc.workout_get(workout_id), 60)

    async def workout_create(name: str, sport: str, steps: list[dict], description: str = "", date: str = "",
                             push_to_watch: bool = False, pool: str = "") -> str:
        """Create a structured workout on the Garmin account and, with date, schedule it on that day so the watch
        picks it up at its next sync and offers it that day. push_to_watch=true also queues it to the watch directly.
        sport: running | cycling | swimming | strength_training | cardio_training | hiit | yoga | pilates | mobility |
        other (Garmin has no hiking/walking workout type: use other).
        steps: a list of steps and repeat groups, e.g.
          [{"type":"warmup","duration":"15:00","target":{"hr_zone":2}},
           {"repeat":5,"steps":[{"type":"interval","distance":"1km","target":{"pace":["4:20","4:10"]},"note":"relaxed"},
                                {"type":"recovery","duration":"2:00"}]},
           {"type":"cooldown","duration":"10:00"}]
        step type: warmup | interval | recovery | rest | cooldown | other. End with duration ("mm:ss", "90s", "10min")
        OR distance ("400m", "1.5km", "1mi", "100yd"); neither = until the lap button.
        target (optional, one of): {"hr_zone":1-5} | {"hr":[low,high]} | {"pace":["5:00","4:40"]} (min:ss per km) |
        {"pace_mi":["8:30","8:00"]} (per mile) | {"speed_kmh":[low,high]} | {"speed_mph":[low,high]} |
        {"power_zone":1-7} | {"power":[low,high]} | {"cadence":[low,high]}.
        SWIMMING: pool is the pool length, "25yd" | "25m" | "50m"; empty = the athlete's usual pool (status() shows it as
        default_pool). Give distances in the pool's unit; each must be a whole number of lengths, and the watch then
        counts lengths and shows yards in a yard pool. Swim steps also take "stroke" (free | back | breast | fly | im |
        drill | mixed | any), "equipment" (fins | kickboard | paddles | pull_buoy | snorkel) and "effort" (recovery |
        very_easy | easy | moderate | hard | very_hard | all_out | fast | ascend | descend); the pace target is
        {"pace_100":["2:10","2:05"]} per 100 of the pool's unit; a rest is {"type":"rest","duration":"0:30"}. E.g.
          [{"type":"warmup","distance":"200yd","stroke":"free","effort":"easy"},
           {"repeat":6,"steps":[{"type":"interval","distance":"100yd","stroke":"free","target":{"pace_100":["2:10","2:05"]}},
                                {"type":"rest","duration":"0:30"}]},
           {"type":"cooldown","distance":"100yd"}]
        STRENGTH (strength_training, also cardio_training, hiit, yoga, pilates, mobility): a step can name the lift with
        "exercise" (Garmin's own name, e.g. "Dumbbell Row", "Goblet Squat": find names with exercises()), end after "reps"
        and carry a "weight" ("30lb" or "15kg"), so the watch shows the lift, reps and weight and the activity logs each
        set under that exercise. Sets are a repeat with a timed rest, e.g.
          [{"repeat":3,"steps":[{"exercise":"Dumbbell Row","reps":12,"weight":"30lb","note":"per side"},
                                {"type":"rest","duration":"2:00"}]}]
        An unknown exercise name is refused with the nearest names.
        Returns workout_id, the pool used (and the scheduled entry)."""
        return await _safe(svc.workout_create(name, sport, steps, description, date, push_to_watch, pool), 90)

    async def workout_schedule(workout_id: int, date: str) -> str:
        """Put a saved workout on the Garmin calendar for a day; it syncs to the watch."""
        return await _safe(svc.workout_schedule(workout_id, date), 60)

    async def workout_unschedule(scheduled_id: int) -> str:
        """Remove one calendar entry (scheduled_id from calendar()); the workout itself stays saved."""
        async def run():
            await svc.g.call("unschedule_workout", int(scheduled_id))
            return {"ok": True, "unscheduled": int(scheduled_id)}
        return await _safe(run(), 60)

    async def workout_delete(workout_id: int) -> str:
        """Delete a saved workout from the Garmin account for good (its calendar entries go with it)."""
        async def run():
            await svc.g.call("delete_workout", int(workout_id))
            return {"ok": True, "deleted": int(workout_id)}
        return await _safe(run(), 60)

    async def workout_push(workout_id: int, device_id: int = 0) -> str:
        """Queue a saved workout for the watch right now (delivered at its next sync), without a calendar date.
        device_id 0 = the device last used; status() lists device ids."""
        async def run():
            await svc.g.call("push_workout_to_device", int(workout_id), int(device_id) or None)
            return {"ok": True, "pushed": int(workout_id)}
        return await _safe(run(), 60)

    async def calendar(start: str = "today", end: str = "+14") -> str:
        """Workouts scheduled on the Garmin calendar in a date range: scheduled_id, date, workout_id, name, sport."""
        return await _safe(svc.calendar(start, end), 60)

    async def log_weight(kg: float = 0, when: str = "", lb: float = 0) -> str:
        """Record a weigh-in on Garmin Connect, given in kg OR lb. when: ISO timestamp 'YYYY-MM-DDTHH:MM:SS'
        (empty = now)."""
        return await _safe(svc.log_weight(kg, when, lb), 60)

    async def activity_update(activity_id: int, name: str = "", description: str | None = None) -> str:
        """Rename an activity and/or set its description (notes) on Garmin Connect."""
        return await _safe(svc.activity_update(activity_id, name, description), 60)

    async def exercises(query: str, limit: int = 20) -> str:
        """Search Garmin's exercise catalogue (about 1,900 lifts and drills) by words in the name, e.g. 'dumbbell row',
        'goblet', 'plank'. Returns the names to use as a strength step's "exercise", with category, equipment and
        primary muscles."""
        async def run():
            hits = W.find_exercises(query, limit)
            return {"ok": True, "exercises": hits} if hits else {"ok": False, "error": f"no exercise name holds {query!r}; try fewer words"}
        return await _safe(run(), 30)

    async def settings(area: str = "", device_id: int = 0) -> str:
        """Settings Garmin Connect holds for the watch and the athlete, without empty fields. area: 'watch' (alarms with
        time as HH:MM and alarmTime in minutes after midnight, heart-rate alerts and pulse-ox under activityTracking,
        time/date format, units, start of week, intensity-minute zones, controls menu), 'user' (weight in grams, height
        in cm, units, sleep and wake time, ...), 'hr_zones', 'power_zones' (per sport), 'steps_goal', 'sport' (per-sport
        values: lap_swim_pool such as '25yd', auto-lap distance in metres, virtual pacer; sport and subsport are FIT
        numbers, 5/17 = lap swimming), 'prefs' (device and training preferences: units per quantity, suggested-workout
        days, coaching targets, ...); empty = all. Data screens and watch faces are kept on the watch only: Garmin
        Connect holds none of them, so they cannot be read or changed here.
        device_id defaults to the first watch on the account."""
        return await _safe(svc.settings(area, device_id), 90)

    async def settings_update(area: str, changes: dict, device_id: int = 0) -> str:
        """Change settings; read them with settings() first and use the same names. changes is laid over the current
        values, so give only what changes. Returns {changed: {path: [old, new]}} as read back from Garmin.
        - watch: e.g. {"activityTracking": {"highHrAlertThreshold": 130}} or {"timeFormat": "time_twenty_four_hr"}.
          A list (alarms) is replaced whole: send every alarm from settings(), edited.
        - user: e.g. {"userData": {"measurementSystem": "metric"}} or {"userSleep": {"sleepTime": 79200}}.
        - hr_zones / power_zones: one sport at a time, e.g. {"sport": "DEFAULT", "maxHeartRateUsed": 178, "zone2Floor": 107}.
        - steps_goal: {"steps": 8000}; {"steps": 0} returns to Garmin's automatic goal.
        - sport: {"pool": "25yd"} sets the lap-swim pool size; any other value as {"setting": "AUTO_LAP_DISTANCE_IN_METERS",
          "sport": 2, "subsport": 29, "value": 1609.34}. prefs: {"setting": "TEMPERATURE_UNIT", "value": "metric"}; add
          "index" where settings() shows one. Only values that already exist can be changed, to a value of the same kind.
        Unknown setting names are refused. Watch settings reach the watch at its next sync."""
        return await _safe(svc.settings_update(area, changes, device_id), 90)

    async def sync_now(days: int = 2) -> str:
        """Refresh the last `days` days (1..14) and the recent activity list from Garmin now, and backfill some history."""
        async def run():
            return {"ok": True, **await svc.sync.run_once(max(1, min(int(days), 14)))}
        return await _safe(run())

    for fn, ann in ((status, RO), (daily, RO), (sleep, RO), (readiness, RO), (activities, RO), (activity, RO),
                    (activity_stream, RO), (garmin_get, RO), (workouts, RO), (workout_get, RO), (calendar, RO),
                    (workout_create, RW), (workout_schedule, RW), (workout_unschedule, DEL), (workout_delete, DEL),
                    (workout_push, RW), (log_weight, RW), (activity_update, RW), (sync_now, RO), (exercises, RO), (settings, RO),
                    (settings_update, RW)):
        mcp.add_tool(fn, name=fn.__name__, annotations=ann, structured_output=False)


class AuthGate:
    """/mcp always needs a live OAuth bearer: there is no trusted listener and no static token."""

    def __init__(self, app, oauth: OAuth):
        self.app, self.oauth = app, oauth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        hdr = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        a = hdr.get("authorization", "")
        tok = (a[7:].strip() or None) if a[:7].lower() == "bearer " else None
        if self.oauth.check(tok):
            return await self.app(scope, receive, send)
        body = json.dumps({"error": "invalid_token" if tok else "unauthorized",
                           "error_description": "OAuth bearer token required"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store"),
            (b"www-authenticate", self.oauth.challenge_header(hdr, scope.get("scheme", "http")).encode())]})
        await send({"type": "http.response.body", "body": body})


def secure_secrets(d) -> None:
    """The secrets dir must be 700 and every file in it 600, owned by us: tighten what is looser, refuse foreign ones."""
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in [d, *d.rglob("*")]:
        st = p.lstat()
        if st.st_uid != os.getuid():
            raise RuntimeError(f"{p} is not owned by uid {os.getuid()}: refusing to start")
        if not p.is_symlink() and st.st_mode & 0o077:
            os.chmod(p, 0o700 if p.is_dir() else 0o600)
            log.warning("tightened permissions on %s", p)


def create_app(cfg: Settings | None = None, client: GarminClient | None = None, store: Store | None = None) -> Starlette:
    cfg = cfg or settings()
    client = client or GarminClient(cfg.tokens_dir)
    store = store or Store(cfg.db)
    sync = Sync(client, store, cfg.tz, cfg.backfill_days, cfg.units)
    svc = Service(client, store, sync, cfg.pool)
    mcp = FastMCP("garmin-sync", instructions=INSTRUCTIONS, host=cfg.host, port=cfg.port, streamable_http_path="/mcp",
                  stateless_http=True, json_response=True,
                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                               allowed_hosts=list(cfg.allowed_hosts),
                                                               allowed_origins=list(cfg.allowed_origins)))
    register_tools(mcp, svc)
    oauth = OAuth(cfg.oauth_store, cfg.password_file, cfg.public_url, list(cfg.allowed_hosts), public_port=cfg.port)
    gated = AuthGate(mcp.streamable_http_app(), oauth)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        secure_secrets(cfg.secrets)
        task = asyncio.create_task(sync.loop(cfg.sync_minutes)) if cfg.sync_minutes > 0 else None
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if task:
                task.cancel()

    async def health(request):
        from starlette.responses import PlainTextResponse
        return PlainTextResponse("ok")

    app = Starlette(routes=oauth.routes() + [Route("/healthz", health), Route("/mcp", gated), Route("/mcp/{rest:path}", gated)],
                    lifespan=lifespan)
    app.state.svc, app.state.oauth, app.state.mcp = svc, oauth, mcp
    return app


def serve(cfg: Settings | None = None) -> None:
    cfg = cfg or settings()
    u = urlparse(cfg.public_url)
    if u.scheme not in ("https", "http") or not u.netloc:
        raise SystemExit("GARMIN_SYNC_PUBLIC_URL is not set: give the public https address of this server, "
                         "e.g. GARMIN_SYNC_PUBLIC_URL=https://garmin.example.com")
    if not cfg.password_file.is_file() or not cfg.password_file.read_text().strip():
        log.warning("no approval password at %s: nobody can authorize (run `garmin-sync init`)", cfg.password_file)
    # proxy_headers=False: the socket peer is never replaced by X-Forwarded-For
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, proxy_headers=False, server_header=False, log_level="info",
                timeout_keep_alive=30)
