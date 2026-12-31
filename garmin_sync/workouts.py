"""A small workout language -> Garmin Connect workout JSON (the format the Connect web app uploads).

steps = [
  {"type": "warmup", "duration": "10:00", "target": {"hr_zone": 2}},
  {"repeat": 5, "steps": [
      {"type": "interval", "distance": "1km", "target": {"pace": ["4:20", "4:10"]}, "note": "smooth"},
      {"type": "recovery", "duration": "2:00"}]},
  {"type": "cooldown"}                                   # no duration/distance = until the lap button
]
type:     warmup | interval (alias run, work, main, swim) | recovery | rest | cooldown | other
duration: "mm:ss" | "h:mm:ss" | "90s" | "10min" | seconds as a number
distance: "400m" | "1.5km" | "1mi" | "100yd" | metres as a number
target:   {"hr_zone": 1-5} | {"hr": [low, high]} bpm | {"pace": ["slow", "fast"]} min:ss per km |
          {"pace_mi": [...]} min:ss per mile | {"speed_kmh": [low, high]} | {"speed_mph": [low, high]} |
          {"power_zone": 1-7} | {"power": [low, high]} W | {"cadence": [low, high]}

Swimming (pool="25yd" | "25m" | "50m" ...): distances must be whole pool lengths and are stored in the pool's unit, so
a 25 yd pool shows 100 yd, not 91 m.
  {"type": "interval", "distance": "100yd", "stroke": "free", "target": {"pace_100": ["2:10", "2:05"]}, "effort": "hard"}
  {"type": "rest", "duration": "0:30"}                  # a timed rest; without duration = rest until the lap button
stroke:    free | back | breast | fly | im | drill | mixed | any (default)
equipment: fins | kickboard | paddles | pull_buoy | snorkel
effort:    recovery | very_easy | easy | moderate | hard | very_hard | all_out | fast | ascend | descend
target:    {"pace_100": ["slow", "fast"]} min:ss per 100 of the pool's unit (or pace_100yd / pace_100m to be explicit)
"""
from __future__ import annotations

import re

from .summarize import _num, pool_size

SPORTS = {"running": 1, "cycling": 2, "other": 3, "swimming": 4, "strength_training": 5, "cardio_training": 6, "yoga": 7,
          "pilates": 8, "hiit": 9, "mobility": 11}
SPORT_ALIASES = {"run": "running", "trail_running": "running", "treadmill": "running", "bike": "cycling", "ride": "cycling",
                 "swim": "swimming", "strength": "strength_training", "cardio": "cardio_training"}
NOT_STORABLE = {"hiking", "hike", "walking", "walk"}       # Garmin has no workout sport type for these
STEP_TYPES = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4, "rest": 5, "other": 7}
STEP_ALIASES = {"run": "interval", "work": "interval", "main": "interval", "swim": "interval", "warm_up": "warmup",
                "cool_down": "cooldown", "recover": "recovery"}
DEFAULT_SPEED = {"running": 2.8, "cycling": 7.0, "swimming": 0.9}      # m/s, only to estimate the duration of distance steps
MAX_STEPS = 200
LIFTING = {"strength_training", "cardio_training", "hiit", "pilates", "yoga", "mobility"}     # sports whose steps name an exercise
WEIGHT_UNITS = {"lb": {"unitId": 9, "unitKey": "pound", "factor": 453.59237}, "kg": {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}}
SECS_PER_REP = 3
STEP_FIELDS = {"type", "duration", "distance", "target", "note", "stroke", "equipment", "effort", "exercise", "reps", "weight"}
# Garmin's unit records (unitId, unitKey, factor = centimetres per unit), as the Connect API returns them
UNITS = {"m": {"unitId": 1, "unitKey": "meter", "factor": 100.0}, "yd": {"unitId": 230, "unitKey": "yard", "factor": 91.44}}
TO_M = {"m": 1.0, "km": 1000.0, "mi": 1609.344, "yd": 0.9144}
UNIT_ALIASES = {"meter": "m", "meters": "m", "metre": "m", "metres": "m", "yard": "yd", "yards": "yd", "y": "yd", "yds": "yd",
                "mile": "mi", "miles": "mi", "kilometer": "km", "kilometers": "km"}
STROKES = {"any_stroke": 1, "backstroke": 2, "breaststroke": 3, "drill": 4, "fly": 5, "free": 6, "individual_medley": 7, "mixed": 8}
STROKE_ALIASES = {"any": "any_stroke", "back": "backstroke", "breast": "breaststroke", "butterfly": "fly", "freestyle": "free",
                  "im": "individual_medley", "choice": "any_stroke", "kick": "drill", "pull": "drill"}
EQUIPMENT = {"fins": 1, "kickboard": 2, "paddles": 3, "pull_buoy": 4, "snorkel": 5}
EQUIPMENT_ALIASES = {"board": "kickboard", "buoy": "pull_buoy", "pullbuoy": "pull_buoy", "pull buoy": "pull_buoy", "fin": "fins"}
EFFORTS = {"recovery": 1, "very_easy": 2, "easy": 3, "moderate": 4, "hard": 5, "very_hard": 6, "all_out": 7, "fast": 8,
           "ascend": 9, "descend": 10}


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


def distance(v) -> tuple[float, str]:
    """(metres, the unit it was given in: m | km | mi | yd)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        m, unit = float(v), "m"
    else:
        t = str(v).strip().lower().replace(" ", "")
        mt = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z]+)", t)
        unit = UNIT_ALIASES.get(mt[2], mt[2]) if mt else ""
        if unit not in TO_M:
            raise WorkoutError(f"bad distance {v!r}: use '400m', '1.5km', '1mi', '100yd' or metres")
        m = float(mt[1]) * TO_M[unit]
    if not 0 < m <= 1_000_000:
        raise WorkoutError(f"distance {v!r} out of range")
    return m, unit


def metres(v) -> float:
    return distance(v)[0]


def pool_length(v) -> tuple[float, str] | None:
    """'25yd' | '25m' | '50m' -> (length in its own unit, 'yd' | 'm'); '' -> None."""
    if v in (None, "", 0):
        return None
    t = str(v).strip().lower().replace(" ", "")
    mt = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z]+)", t)
    unit = UNIT_ALIASES.get(mt[2], mt[2]) if mt else ""
    if unit not in UNITS or not 10 <= float(mt[1]) <= 150:
        raise WorkoutError(f"bad pool {v!r}: use '25yd', '25m', '50m' (10..150 yards or metres)")
    return float(mt[1]), unit


def swim_value(m: float, unit: str) -> float:
    """What Garmin wants as a swim step's distance: the number in the step's own unit, not metres. Checked in
    Garmin Connect on a 25 yd pool: 200.0 with the yard unit shows as 200 yd, while 182.88 (the same in metres)
    shows as 175 yd, because the app divides the number by the pool length as it stands."""
    return round(m / TO_M[unit], 2)


def swim_yards(val: float) -> float:
    """Yards of a stored yard step. Workouts made before this was known hold metres (91.44 for 100 yd): a number
    that is not whole itself but is a whole number of yards once converted is read as metres."""
    yd = val / TO_M["yd"]
    if abs(val - round(val)) > 0.005 and abs(yd - round(yd)) < 0.01:
        return float(round(yd))
    return val


def fmt_len(metres_: float, unit: str) -> str:
    """Metres -> '100yd' / '400m' in the given unit, without float noise."""
    n = round(metres_ / TO_M[unit], 2)
    return f"{int(n) if n == int(n) else n}{unit}"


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


def _target(t: dict | None, swim: bool = False, pool_unit: str = "m") -> dict:
    def tt(i, key): return {"workoutTargetTypeId": i, "workoutTargetTypeKey": key, "displayOrder": i}

    def rng(i, key, lo, hi):
        lo, hi = sorted((float(lo), float(hi)))
        return {"targetType": tt(i, key), "targetValueOne": lo, "targetValueTwo": hi}

    def pace(v, k, per_m):
        a, b = _pair(v, k)
        return rng(6, "pace.zone", per_m / seconds(a), per_m / seconds(b))

    if not t:
        return {"targetType": tt(1, "no.target")}
    kinds = "hr_zone, hr, pace, pace_mi, pace_100, speed_kmh, speed_mph, power_zone, power, cadence"
    if not isinstance(t, dict) or len(t) != 1:
        raise WorkoutError(f"target must be one of {kinds}")
    (k, v), = t.items()
    if k == "hr_zone": return {"targetType": tt(4, "heart.rate.zone"), "zoneNumber": _zone(v, k, 5)}
    if k == "power_zone": return {"targetType": tt(2, "power.zone"), "zoneNumber": _zone(v, k, 7)}
    if k == "hr": return rng(4, "heart.rate.zone", *_pair(v, k))
    if k == "power": return rng(2, "power.zone", *_pair(v, k))
    if k == "cadence": return rng(3, "cadence", *_pair(v, k))
    if k in ("pace_100", "pace_100yd", "pace_100m"):
        if not swim:
            raise WorkoutError(f"target {k} is for swimming: use pace (per km) or pace_mi (per mile)")
        return pace(v, k, 100 * TO_M[{"pace_100": pool_unit, "pace_100yd": "yd", "pace_100m": "m"}[k]])
    if k in ("pace", "pace_mi"):
        if swim:
            raise WorkoutError(f"swim pace is per 100: use pace_100 (per 100 {pool_unit}), pace_100yd or pace_100m")
        return pace(v, k, 1000.0 if k == "pace" else TO_M["mi"])
    if k in ("speed_kmh", "speed_mph"):
        a, b = _pair(v, k)
        f = 1 / 3.6 if k == "speed_kmh" else TO_M["mi"] / 3600
        return rng(5, "speed.zone", float(a) * f, float(b) * f)
    raise WorkoutError(f"unknown target {k!r}: use {kinds}")


def _pick(v, table: dict, aliases: dict, what: str) -> tuple[str, int]:
    key = str(v).strip().lower().replace("-", "_")
    key = aliases.get(key, key).replace(" ", "_")
    if key not in table:
        raise WorkoutError(f"unknown {what} {v!r}: use {', '.join(table)}")
    return key, table[key]


def _norm(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(name).lower()).split())


def _catalog() -> tuple[dict, dict]:
    """Garmin's exercise catalogue (shipped with python-garminconnect): by normalised name or key, and by (category, key)."""
    global _CATALOG
    if _CATALOG is None:
        from garminconnect.exercises import EXERCISES
        by_name: dict = {}
        keys = (lambda e: (e["name"], e["display_name"]), lambda e: (f"{e['category']} {e['exercise']}",),
                lambda e: (e["exercise"] or e["category"],))          # a plain name wins over another category's key
        for pick in keys:
            for e in EXERCISES:
                for k in pick(e):
                    by_name.setdefault(_norm(k), e)
        _CATALOG = (by_name, {(e["category"], e["exercise"]): e for e in EXERCISES})
    return _CATALOG


_CATALOG = None


def find_exercises(query: str, limit: int = 20) -> list[dict]:
    """Catalogue entries whose name holds every word of the query, shortest names first."""
    words = _norm(query).split()
    hits = [e for e in _catalog()[1].values() if all(w in _norm(e["name"]) for w in words)]
    hits.sort(key=lambda e: (len(e["name"]), e["name"]))
    return [{"exercise": e["name"], "category": e["category"], "key": e["exercise"], "equipment": e.get("equipment") or None,
             "muscles": e.get("primary_muscles") or None} for e in hits[:max(1, min(limit, 100))]]


def exercise(name) -> dict:
    """The catalogue entry for a name such as 'Dumbbell Row', 'dumbbell row', 'DUMBBELL_ROW' or 'ROW/DUMBBELL_ROW'."""
    e = _catalog()[0].get(_norm(name))
    if e is None:
        last = (_norm(name).split() or [""])[-1]
        near = [x["exercise"] for x in find_exercises(name, 8) or find_exercises(last, 8)]
        raise WorkoutError(f"unknown exercise {name!r}; Garmin's names nearby: {', '.join(near) or 'none: search with exercises()'}")
    return e


def weight(v) -> tuple[float, str]:
    """'30lb' | '30 lbs' | '15kg' -> (30.0, 'lb'). Garmin keeps the number in the unit given."""
    mt = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(lb|lbs|pound|pounds|kg|kgs)\s*", str(v).lower())
    if not mt or not 0 < float(mt[1]) <= 2000:
        raise WorkoutError(f"bad weight {v!r}: use '30lb' or '15kg'")
    return float(mt[1]), "kg" if mt[2].startswith("kg") else "lb"


class _Builder:
    def __init__(self, sport: str, pool: tuple[float, str] | None = None):
        self.order, self.sport, self.secs, self.pool = 0, sport, 0.0, pool
        self.swim = sport == "swimming"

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
        unknown = set(it) - STEP_FIELDS
        if unknown:
            raise WorkoutError(f"unknown step field(s) {sorted(unknown)}")
        swim_only = sorted(k for k in ("stroke", "equipment", "effort") if it.get(k))
        if swim_only and not self.swim:
            raise WorkoutError(f"{', '.join(swim_only)} only apply to swimming workouts")
        lift_only = sorted(k for k in ("exercise", "reps", "weight") if it.get(k) is not None)
        if lift_only and self.sport not in LIFTING:
            raise WorkoutError(f"{', '.join(lift_only)} only apply to strength-type workouts ({', '.join(sorted(LIFTING))})")
        if "reps" in it and ("duration" in it or "distance" in it):
            raise WorkoutError("a step ends after reps OR a duration OR a distance, not several")
        if it.get("weight") is not None and not it.get("exercise"):
            raise WorkoutError("weight needs the exercise it is for")
        kind = str(it.get("type", "interval")).lower()
        kind = STEP_ALIASES.get(kind, kind)
        if kind not in STEP_TYPES:
            raise WorkoutError(f"unknown step type {kind!r}: use {', '.join(STEP_TYPES)}")
        if "duration" in it and "distance" in it:
            raise WorkoutError("a step takes duration OR distance, not both")
        resting = self.swim and kind in ("rest", "recovery")
        if resting:
            kind = "rest"                                  # in the pool a recovery is a rest at the wall
            if "distance" in it or swim_only:
                raise WorkoutError("a swim rest takes only a duration (or none: until the lap button)")
        sid = STEP_TYPES[kind]
        s = {"type": "ExecutableStepDTO", "stepOrder": self.order,
             "stepType": {"stepTypeId": sid, "stepTypeKey": kind, "displayOrder": sid}}
        unit = self.pool[1] if self.pool else "m"
        if "reps" in it:
            n = it["reps"]
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 999:
                raise WorkoutError("reps must be a whole number from 1 to 999")
            s |= {"endCondition": {"conditionTypeId": 10, "conditionTypeKey": "reps", "displayOrder": 10, "displayable": True},
                  "endConditionValue": float(n)}
            self.secs += n * SECS_PER_REP * mult
        elif "duration" in it:
            sec = seconds(it["duration"])
            cond = (8, "fixed.rest") if resting else (2, "time")
            s |= {"endCondition": {"conditionTypeId": cond[0], "conditionTypeKey": cond[1], "displayOrder": cond[0],
                                   "displayable": True}, "endConditionValue": sec}
            self.secs += sec * mult
        elif "distance" in it:
            m, given = distance(it["distance"])
            s |= {"endCondition": {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True},
                  "endConditionValue": round(m, 2)}
            if self.swim:
                if self.pool:
                    one = self.pool[0] * TO_M[unit]
                    n = m / one
                    if round(n) < 1 or abs(n - round(n)) > 0.02:
                        raise WorkoutError(f"{it['distance']} is not a whole number of {fmt_len(one, unit)} pool lengths "
                                           f"({fmt_len(m, unit)}): the watch counts whole lengths")
                    m = round(n) * one
                else:
                    unit = given if given in UNITS else "m"
                s["endConditionValue"] = swim_value(m, unit)
                s["preferredEndConditionUnit"] = dict(UNITS[unit])
            self.secs += m / DEFAULT_SPEED.get(self.sport, 2.8) * mult
        else:
            s |= {"endCondition": {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1,
                                   "displayable": True}}
        s |= _target(it.get("target"), self.swim, unit)
        if self.swim and not resting:
            key, i = _pick(it.get("stroke") or "any", STROKES, STROKE_ALIASES, "stroke")
            s["strokeType"] = {"strokeTypeId": i, "strokeTypeKey": key, "displayOrder": i}
            if it.get("equipment"):
                key, i = _pick(it["equipment"], EQUIPMENT, EQUIPMENT_ALIASES, "equipment")
                s["equipmentType"] = {"equipmentTypeId": i, "equipmentTypeKey": key, "displayOrder": i}
            if it.get("effort"):
                _, i = _pick(it["effort"], EFFORTS, {}, "effort")
                s |= {"secondaryTargetType": {"workoutTargetTypeId": 18, "workoutTargetTypeKey": "swim.instruction",
                                              "displayOrder": 18}, "secondaryTargetValueOne": i}
        if it.get("exercise"):
            e = exercise(it["exercise"])
            s |= {"category": e["category"], "exerciseName": e["exercise"]}
            if it.get("weight") is not None:
                n, u = weight(it["weight"])
                s |= {"weightValue": n, "weightUnit": dict(WEIGHT_UNITS[u])}
        if it.get("note"):
            s["description"] = str(it["note"])[:512]
        return s


def build(name: str, sport: str, steps: list, description: str = "", pool: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise WorkoutError("name is required")
    sport = (sport or "").strip().lower().replace(" ", "_")
    if sport in NOT_STORABLE:
        raise WorkoutError(f"Garmin has no structured-workout sport type for {sport}: use sport='other' (or 'running')")
    sport = SPORT_ALIASES.get(sport, sport)
    if sport not in SPORTS:
        raise WorkoutError(f"unknown sport {sport!r}: use {', '.join(SPORTS)}")
    pl = pool_length(pool)
    if pl and sport != "swimming":
        raise WorkoutError("pool only applies to swimming workouts")
    st = {"sportTypeId": SPORTS[sport], "sportTypeKey": sport, "displayOrder": SPORTS[sport]}
    b = _Builder(sport, pl)
    w = {"workoutName": name[:80], "sportType": st, "estimatedDurationInSecs": 0,
         "workoutSegments": [{"segmentOrder": 1, "sportType": st, "workoutSteps": b.steps(steps)}]}
    w["estimatedDurationInSecs"] = int(round(b.secs))
    if pl:
        w |= {"poolLength": pl[0], "poolLengthUnit": dict(UNITS[pl[1]])}
    if description:
        w["description"] = description[:1024]
    return w


def _unit_of(rec) -> str | None:
    """Garmin unit record -> 'yd' | 'm' | None."""
    key = (rec or {}).get("unitKey") if isinstance(rec, dict) else None
    return next((u for u, r in UNITS.items() if r["unitKey"] == key), None)


def pool_of(w: dict) -> str | None:
    """'25yd' from a Garmin workout or activity record, else None."""
    size = pool_size(w)
    return f"{_num(size[0])}{size[1]}" if size else None


def describe(w: dict) -> dict:
    """Garmin workout JSON -> a compact outline (for listing what is on the account)."""
    swim = (w.get("sportType") or {}).get("sportTypeKey") == "swimming"
    efforts = {v: k for k, v in EFFORTS.items()}

    def m_ss(sec: float) -> str:
        sec = round(sec)
        return f"{sec // 60}:{sec % 60:02d}"

    def fmt(s: dict) -> dict:
        if s.get("type") == "RepeatGroupDTO" or s.get("numberOfIterations"):
            return {"repeat": s.get("numberOfIterations"), "steps": [fmt(x) for x in s.get("workoutSteps") or []]}
        out = {"type": (s.get("stepType") or {}).get("stepTypeKey")}
        cond, val = (s.get("endCondition") or {}).get("conditionTypeKey"), s.get("endConditionValue")
        unit = _unit_of(s.get("preferredEndConditionUnit"))
        if cond in ("time", "fixed.rest") and val: out["duration_s"] = int(val)
        elif cond == "distance" and val and unit == "yd": out["distance"] = fmt_len(swim_yards(val) * TO_M["yd"], "yd")
        elif cond == "distance" and val: out["distance_m"] = int(val)
        elif cond == "reps" and val: out["reps"] = int(val)
        elif cond: out["until"] = cond
        for field in ("strokeType", "equipmentType"):
            key = (s.get(field) or {}).get(field[:-4] + "TypeKey")
            if key: out[field[:-4]] = key
        if (s.get("secondaryTargetType") or {}).get("workoutTargetTypeKey") == "swim.instruction":
            out["effort"] = efforts.get(int(s.get("secondaryTargetValueOne") or 0))
        tk = (s.get("targetType") or {}).get("workoutTargetTypeKey")
        lo, hi = s.get("targetValueOne"), s.get("targetValueTwo")
        if tk == "pace.zone" and swim and lo and hi:
            u = unit or "m"
            out["target"] = {f"pace_100{u}": [m_ss(100 * TO_M[u] / lo), m_ss(100 * TO_M[u] / hi)]}
        elif tk and tk != "no.target":
            out["target"] = {"kind": tk, **{k: s[k] for k in ("zoneNumber", "targetValueOne", "targetValueTwo")
                                            if s.get(k) is not None}}
        if s.get("category"):
            e = _catalog()[1].get((s["category"], s.get("exerciseName") or ""))
            out["exercise"] = e["name"] if e else "/".join(x for x in (s["category"], s.get("exerciseName")) if x)
            wu = {"pound": "lb", "kilogram": "kg"}.get((s.get("weightUnit") or {}).get("unitKey"))
            if s.get("weightValue") and wu:                    # Garmin keeps grams: 30 lb comes back as 29.998
                out["weight"] = f"{_num(round(s['weightValue'] * 2) / 2)}{wu}"
        if s.get("description"): out["note"] = s["description"]
        return {k: v for k, v in out.items() if v is not None}
    steps = [fmt(s) for seg in w.get("workoutSegments") or [] for s in seg.get("workoutSteps") or []]
    out = {"id": w.get("workoutId"), "name": w.get("workoutName"), "sport": (w.get("sportType") or {}).get("sportTypeKey"),
           "pool": pool_of(w), "est_min": round((w.get("estimatedDurationInSecs") or 0) / 60, 1) or None,
           "description": w.get("description"), "updated": w.get("updateDate") or w.get("updatedDate")}
    if steps:
        out["steps"] = steps
    return {k: v for k, v in out.items() if v is not None}
