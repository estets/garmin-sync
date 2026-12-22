"""A small workout language -> Garmin Connect workout JSON (the format the Connect web app uploads).

steps = [
  {"type": "warmup", "duration": "10:00", "target": {"hr_zone": 2}},
  {"repeat": 5, "steps": [
      {"type": "interval", "distance": "1km", "target": {"pace": ["4:20", "4:10"]}, "note": "smooth"},
      {"type": "recovery", "duration": "2:00"}]},
  {"type": "cooldown"}                                   # no duration/distance = until the lap button
]
type:     warmup | interval (alias run, work, main) | recovery | rest | cooldown | other
duration: "mm:ss" | "h:mm:ss" | "90s" | "10min" | seconds as a number      distance: "400m" | "1.5km" | "1mi" | metres
target:   {"hr_zone": 1-5} | {"hr": [low, high]} bpm | {"pace": ["slow", "fast"]} min:ss per km |
          {"speed_kmh": [low, high]} | {"power_zone": 1-7} | {"power": [low, high]} W | {"cadence": [low, high]}
"""
from __future__ import annotations

import re

SPORTS = {"running": 1, "cycling": 2, "other": 3, "swimming": 4, "strength_training": 5, "cardio_training": 6, "yoga": 7,
          "pilates": 8, "hiit": 9, "mobility": 11}
SPORT_ALIASES = {"run": "running", "trail_running": "running", "treadmill": "running", "bike": "cycling", "ride": "cycling",
                 "swim": "swimming", "strength": "strength_training", "cardio": "cardio_training"}
NOT_STORABLE = {"hiking", "hike", "walking", "walk"}       # Garmin has no workout sport type for these
STEP_TYPES = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4, "rest": 5, "other": 7}
STEP_ALIASES = {"run": "interval", "work": "interval", "main": "interval", "warm_up": "warmup", "cool_down": "cooldown",
                "recover": "recovery"}
DEFAULT_SPEED = {"running": 2.8, "cycling": 7.0, "swimming": 0.9}      # m/s, only to estimate the duration of distance steps
MAX_STEPS = 200


class WorkoutError(ValueError):
    pass


def seconds(v) -> float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        s = float(v)
    else:
        t = str(v).strip().lower().replace(" ", "")
        if m := re.fullmatch(r"(?:(\d+):)?(\d{1,3}):(\d{2})", t):
            s = int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3])
        elif m := re.fullmatch(r"(\d+(?:\.\d+)?)(s|sec|m|min|h)", t):
            s = float(m[1]) * {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600}[m[2]]
        else:
            raise WorkoutError(f"bad duration {v!r}: use 'mm:ss', '90s', '10min' or seconds")
    if not 0 < s <= 24 * 3600:
        raise WorkoutError(f"duration {v!r} out of range")
    return s


def metres(v) -> float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        m = float(v)
    else:
        t = str(v).strip().lower().replace(" ", "")
        mt = re.fullmatch(r"(\d+(?:\.\d+)?)(m|km|mi)", t)
        if not mt:
            raise WorkoutError(f"bad distance {v!r}: use '400m', '1.5km', '1mi' or metres")
        m = float(mt[1]) * {"m": 1, "km": 1000, "mi": 1609.344}[mt[2]]
    if not 0 < m <= 1_000_000:
        raise WorkoutError(f"distance {v!r} out of range")
    return m


def pace_mps(v) -> float:
    """'m:ss' per km (or seconds per km) -> m/s."""
    return 1000.0 / seconds(v)


def _pair(v, name) -> tuple[float, float]:
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        raise WorkoutError(f"target {name} needs [low, high]")
    return v[0], v[1]


def _zone(v, name, top) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= top:
        raise WorkoutError(f"target {name} must be 1..{top}")
    return v


def _target(t: dict | None) -> dict:
    def tt(i, key): return {"workoutTargetTypeId": i, "workoutTargetTypeKey": key, "displayOrder": i}

    def rng(i, key, lo, hi):
        lo, hi = sorted((float(lo), float(hi)))
        return {"targetType": tt(i, key), "targetValueOne": lo, "targetValueTwo": hi}

    if not t:
        return {"targetType": tt(1, "no.target")}
    if not isinstance(t, dict) or len(t) != 1:
        raise WorkoutError("target must be one of hr_zone, hr, pace, speed_kmh, power_zone, power, cadence")
    (k, v), = t.items()
    if k == "hr_zone": return {"targetType": tt(4, "heart.rate.zone"), "zoneNumber": _zone(v, k, 5)}
    if k == "power_zone": return {"targetType": tt(2, "power.zone"), "zoneNumber": _zone(v, k, 7)}
    if k == "hr": return rng(4, "heart.rate.zone", *_pair(v, k))
    if k == "power": return rng(2, "power.zone", *_pair(v, k))
    if k == "cadence": return rng(3, "cadence", *_pair(v, k))
    if k == "pace":
        a, b = _pair(v, k)
        return rng(6, "pace.zone", pace_mps(a), pace_mps(b))
    if k == "speed_kmh":
        a, b = _pair(v, k)
        return rng(5, "speed.zone", float(a) / 3.6, float(b) / 3.6)
    raise WorkoutError(f"unknown target {k!r}: use hr_zone, hr, pace, speed_kmh, power_zone, power or cadence")


class _Builder:
    def __init__(self, sport: str):
        self.order, self.sport, self.secs = 0, sport, 0.0

    def steps(self, items, mult: int = 1, depth: int = 0) -> list[dict]:
        if not isinstance(items, list) or not items:
            raise WorkoutError("steps must be a non-empty list")
        out = []
        for it in items:
            if not isinstance(it, dict):
                raise WorkoutError(f"each step must be an object, got {it!r}")
            self.order += 1
            if self.order > MAX_STEPS:
                raise WorkoutError(f"more than {MAX_STEPS} steps")
            out.append(self.repeat(it, mult, depth) if "repeat" in it else self.step(it, mult))
        return out

    def repeat(self, it: dict, mult: int, depth: int) -> dict:
        n = it["repeat"]
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 99:
            raise WorkoutError("repeat must be 1..99")
        if depth >= 1:
            raise WorkoutError("repeats cannot be nested more than once")      # the watch does not support deeper nesting
        order = self.order
        return {"type": "RepeatGroupDTO", "stepOrder": order,
                "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6}, "numberOfIterations": n,
                "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False},
                "endConditionValue": float(n), "smartRepeat": False,
                "workoutSteps": self.steps(it.get("steps"), mult * n, depth + 1)}

    def step(self, it: dict, mult: int) -> dict:
        unknown = set(it) - {"type", "duration", "distance", "target", "note"}
        if unknown:
            raise WorkoutError(f"unknown step field(s) {sorted(unknown)}")
        kind = str(it.get("type", "interval")).lower()
        kind = STEP_ALIASES.get(kind, kind)
        if kind not in STEP_TYPES:
            raise WorkoutError(f"unknown step type {kind!r}: use {', '.join(STEP_TYPES)}")
        if "duration" in it and "distance" in it:
            raise WorkoutError("a step takes duration OR distance, not both")
        sid = STEP_TYPES[kind]
        s = {"type": "ExecutableStepDTO", "stepOrder": self.order,
             "stepType": {"stepTypeId": sid, "stepTypeKey": kind, "displayOrder": sid}}
        if "duration" in it:
            sec = seconds(it["duration"])
            s |= {"endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True},
                  "endConditionValue": sec}
            self.secs += sec * mult
        elif "distance" in it:
            m = metres(it["distance"])
            s |= {"endCondition": {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True},
                  "endConditionValue": m}
            self.secs += m / DEFAULT_SPEED.get(self.sport, 2.8) * mult
        else:
            s |= {"endCondition": {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1,
                                   "displayable": True}}
        s |= _target(it.get("target"))
        if it.get("note"):
            s["description"] = str(it["note"])[:512]
        return s


def build(name: str, sport: str, steps: list, description: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise WorkoutError("name is required")
    sport = (sport or "").strip().lower().replace(" ", "_")
    if sport in NOT_STORABLE:
        raise WorkoutError(f"Garmin has no structured-workout sport type for {sport}: use sport='other' (or 'running')")
    sport = SPORT_ALIASES.get(sport, sport)
    if sport not in SPORTS:
        raise WorkoutError(f"unknown sport {sport!r}: use {', '.join(SPORTS)}")
    st = {"sportTypeId": SPORTS[sport], "sportTypeKey": sport, "displayOrder": SPORTS[sport]}
    b = _Builder(sport)
    w = {"workoutName": name[:80], "sportType": st, "estimatedDurationInSecs": 0,
         "workoutSegments": [{"segmentOrder": 1, "sportType": st, "workoutSteps": b.steps(steps)}]}
    w["estimatedDurationInSecs"] = int(round(b.secs))
    if description:
        w["description"] = description[:1024]
    return w


def describe(w: dict) -> dict:
    """Garmin workout JSON -> a compact outline (for listing what is on the account)."""
    def fmt(s: dict) -> dict:
        if s.get("type") == "RepeatGroupDTO" or s.get("numberOfIterations"):
            return {"repeat": s.get("numberOfIterations"), "steps": [fmt(x) for x in s.get("workoutSteps") or []]}
        out = {"type": (s.get("stepType") or {}).get("stepTypeKey")}
        cond, val = (s.get("endCondition") or {}).get("conditionTypeKey"), s.get("endConditionValue")
        if cond == "time" and val: out["duration_s"] = int(val)
        elif cond == "distance" and val: out["distance_m"] = int(val)
        elif cond: out["until"] = cond
        tk = (s.get("targetType") or {}).get("workoutTargetTypeKey")
        if tk and tk != "no.target":
            out["target"] = {"kind": tk, **{k: s[k] for k in ("zoneNumber", "targetValueOne", "targetValueTwo") if s.get(k) is not None}}
        if s.get("description"): out["note"] = s["description"]
        return out
    steps = [fmt(s) for seg in w.get("workoutSegments") or [] for s in seg.get("workoutSteps") or []]
    out = {"id": w.get("workoutId"), "name": w.get("workoutName"), "sport": (w.get("sportType") or {}).get("sportTypeKey"),
           "est_min": round((w.get("estimatedDurationInSecs") or 0) / 60, 1) or None, "description": w.get("description"),
           "updated": w.get("updateDate") or w.get("updatedDate")}
    if steps:
        out["steps"] = steps
    return {k: v for k, v in out.items() if v is not None}
