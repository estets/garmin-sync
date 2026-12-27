"""Watch and account settings: compact views of what Garmin Connect holds, and safe merging of changes.

Garmin Connect only holds part of a watch's configuration (alarms, heart-rate alerts, pulse-ox, formats, units, zones,
goals). Data screens, watch faces, activity profiles and sensors live on the watch alone and are not reachable."""
from __future__ import annotations

import copy

AREAS = ("watch", "sport", "prefs", "user", "hr_zones", "power_zones", "steps_goal")
# never writable: identity, capability lists Garmin reports, and personal data that is not a setting
LOCKED = {"watch": ("deviceId", "supported", "multipleSupportedWatchFace", "maxAlarm", "dbDrivenDefaults"),
          "user": ("id", "connectDate", "sourceType", "birthDate", "gender")}


class SettingsError(ValueError):
    pass


def prune(v):
    """Drop nulls and empty containers, so a settings object shows only what is actually set."""
    if isinstance(v, dict):
        out = {k: p for k, x in v.items() if (p := prune(x)) not in (None, {}, [])}
        return out
    if isinstance(v, list):
        return [p for x in v if (p := prune(x)) not in (None, {}, [])]
    return v


def hhmm(minutes) -> str:
    return f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"


def watch_view(s: dict) -> dict:
    """Device settings without the nulls and the long capability lists; alarm times as HH:MM next to the raw minutes."""
    out = prune({k: v for k, v in s.items() if not k.startswith("supported")})
    for a in out.get("alarms", []):
        if isinstance(a.get("alarmTime"), (int, float)):
            a["time"] = hhmm(a["alarmTime"])
    if "controlsMenuList" in out:
        out["controlsMenuList"] = [c.get("id") for c in sorted(s["controlsMenuList"], key=lambda c: c.get("index") or 0)]
    return out


def merge(current: dict, changes: dict, area: str, path: str = "") -> dict:
    """current with changes laid over it, dicts merged key by key, lists and values replaced. Every key must already
    exist in the object Garmin returned: a misspelt setting is refused here, not silently ignored there."""
    if not isinstance(changes, dict) or not changes:
        raise SettingsError("changes must be a non-empty object, e.g. {\"activityTracking\": {\"highHrAlertThreshold\": 130}}")
    out = copy.deepcopy(current)
    for k, v in changes.items():
        here = f"{path}{k}"
        if k not in current:
            raise SettingsError(f"unknown setting {here!r}; settings here: {', '.join(sorted(current))}")
        if not path and k.startswith(LOCKED.get(area, ())):
            raise SettingsError(f"{here!r} cannot be changed")
        if isinstance(v, dict) and isinstance(current[k], dict) and current[k]:
            out[k] = merge(current[k], v, area, here + ".")
        elif isinstance(v, dict) != isinstance(current[k], dict) and current[k] is not None and v is not None:
            raise SettingsError(f"{here!r} is {'an object' if isinstance(current[k], dict) else 'a plain value'} in Garmin's settings")
        else:
            out[k] = v
    return out


def _norm(v):
    """Lists of plain values compare as sets: Garmin returns some of them in a different order on every read."""
    if isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v):
        return sorted(v, key=str)
    return v


def diff(a, b, path: str = "") -> dict:
    """{'path': [old, new]} for every value that differs between two settings objects."""
    out: dict = {}
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out |= diff(a.get(k), b.get(k), f"{path}.{k}" if path else k)
    elif _norm(a) != _norm(b):
        out[path] = [a, b]
    return out


def pick_sport(zones: list, sport: str) -> dict:
    """The zone object of one sport (case-insensitive) from Garmin's per-sport list."""
    for z in zones or []:
        if str(z.get("sport", "")).upper() == sport.upper():
            return z
    raise SettingsError(f"no zones for sport {sport!r}; sports here: {', '.join(str(z.get('sport')) for z in zones or [])}")


# --- the per-device settings store (/devicesettings-service/device/{id}) ------------------------------------------------
# A flat list of typed values; sport settings carry the FIT sport and sub-sport numbers as attributes. This is where
# Garmin keeps the lap-swim pool size, auto-lap distances, the virtual pacer and the training preferences.
STORE_URL = "/devicesettings-service/device/{}"
SPORTS = {0: "generic", 1: "running", 2: "cycling", 5: "swimming", 12: "cross_country_skiing", 15: "rowing"}
SUBSPORTS = {0: "", 17: "lap_swimming", 18: "open_water"}
VALUE_FIELDS = ("intValue", "longValue", "floatValue", "doubleValue", "booleanValue", "stringValues", "dateValue")
HIDDEN = ("DerivedSettingId.", "StatefulenessSettingId.", "AlarmSettingId.", "DeviceSettingId.CONTROLS_MENU_LIST",
          "UserSettingId.BIRTH_DATE", "UserSettingId.GENDER", "UserSettingId.FULL_NAME")       # identity, not settings
POOL_UNITS = {"statute_us": ("yd", 91.44), "metric": ("m", 100.0)}        # the store holds pool lengths in centimetres


def _attrs(s: dict) -> dict:
    return {a["id"]: a.get("intValue") for a in s.get("settingTypeAttributes") or []}


def _field(s: dict) -> str | None:
    return next((f for f in VALUE_FIELDS if s.get(f) is not None), None)


def _row(s: dict) -> dict:
    a, f = _attrs(s), _field(s)
    v = s.get(f) if f else None
    out = {"setting": s["settingId"].split(".", 1)[1]}
    if "GARMIN_SPORT" in a:
        out |= {"sport": a["GARMIN_SPORT"], "subsport": a.get("GARMIN_SUBSPORT") or 0}
        name = "/".join(x for x in (SPORTS.get(out["sport"], ""), SUBSPORTS.get(out["subsport"], "")) if x)
        if name:
            out["sport_name"] = name
    if "INDEX" in a:
        out["index"] = a["INDEX"]
    out["value"] = v[0] if f == "stringValues" and isinstance(v, list) and len(v) == 1 else v
    return out


def store_pool(d: dict) -> str | None:
    """'25yd' from the lap-swim POOL_LENGTH (centimetres) and POOL_LENGTH_UNIT values, else None."""
    vals = {s["settingId"]: s for s in d.get("settingValues") or [] if _attrs(s).get("GARMIN_SPORT") == 5}
    n, u = vals.get("SportSettingId.POOL_LENGTH"), vals.get("SportSettingId.POOL_LENGTH_UNIT")
    unit = POOL_UNITS.get(((u or {}).get("stringValues") or ["metric"])[0])
    if not n or not unit or not n.get("floatValue"):
        return None
    x = round(n["floatValue"] / unit[1], 2)
    return f"{int(x) if x == int(x) else x}{unit[0]}"


def store_view(d: dict, area: str) -> dict:
    """area 'sport': the per-sport values and the lap-swim pool; 'prefs': the device and training preferences."""
    rows = [_row(s) for s in d.get("settingValues") or []
            if not s["settingId"].startswith(HIDDEN) and s["settingId"].startswith("SportSettingId.") == (area == "sport")]
    rows.sort(key=lambda r: (r.get("sport", -1), r.get("subsport", 0), r["setting"], r.get("index", 0)))
    return {"lap_swim_pool": store_pool(d), "values": rows} if area == "sport" else {"values": rows}


def store_set(d: dict, changes: dict, area: str) -> dict:
    """The whole store object with one value changed. changes: {"pool": "25yd"} or {"setting": NAME, "value": V} plus
    "sport"/"subsport"/"index" when the name alone matches several values. Only values that already exist can be set."""
    out = copy.deepcopy(d)
    vals = out.get("settingValues") or []
    if set(changes) == {"pool"}:
        from .workouts import WorkoutError, pool_length
        try:
            n, unit = pool_length(changes["pool"])
        except WorkoutError as e:
            raise SettingsError(str(e)) from None
        system = "statute_us" if unit == "yd" else "metric"
        hit = {s["settingId"]: s for s in vals
               if _attrs(s).get("GARMIN_SPORT") == 5 and s["settingId"].startswith("SportSettingId.POOL_LENGTH")}
        if len(hit) != 2:
            raise SettingsError("Garmin holds no lap-swim pool size for this watch yet: set it once on the watch")
        hit["SportSettingId.POOL_LENGTH"]["floatValue"] = round(n * POOL_UNITS[system][1], 2)
        hit["SportSettingId.POOL_LENGTH_UNIT"]["stringValues"] = [system]
        return out
    extra = set(changes) - {"setting", "value", "sport", "subsport", "index"} if isinstance(changes, dict) else {1}
    if extra or "setting" not in changes or "value" not in changes:
        raise SettingsError('changes must be {"pool": "25yd"} or {"setting": NAME, "value": V} with optional sport, subsport, index')
    want = {k: changes[k] for k in ("sport", "subsport", "index") if k in changes}
    name = str(changes["setting"]).upper()
    hits = [s for s in vals
            if not s["settingId"].startswith(HIDDEN) and s["settingId"].startswith("SportSettingId.") == (area == "sport")
            and s["settingId"].split(".", 1)[1] == name and all(_row(s).get(k) == v for k, v in want.items())]
    if not hits:
        raise SettingsError(f"no {area} setting {changes['setting']!r} with {want or 'that name'}: read settings('{area}') for what exists")
    if len(hits) > 1:
        raise SettingsError(f"{changes['setting']!r} exists {len(hits)} times: add sport, subsport or index as shown by settings('{area}')")
    s, v = hits[0], changes["value"]
    f = _field(s)
    if f is None:
        raise SettingsError(f"{changes['setting']!r} has no value Garmin would accept a change for")
    old = s[f]
    if f == "stringValues":
        v = v if isinstance(v, list) else [v]
        ok = all(isinstance(x, str) for x in v)
    elif f == "booleanValue":
        ok = isinstance(v, bool)
    elif f in ("intValue", "longValue"):
        ok = isinstance(v, int) and not isinstance(v, bool)
    elif f == "dateValue":
        ok = isinstance(v, str)
    else:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    if not ok:
        raise SettingsError(f"{changes['setting']!r} is {old!r} now: the new value must be of the same kind")
    s[f] = v
    return out


def store_diff(a: dict, b: dict, area: str) -> dict:
    key = lambda r: " ".join(str(r[k]) for k in ("setting", "sport_name", "sport", "subsport", "index") if k in r)  # noqa: E731
    x, y = ({key(r): r["value"] for r in store_view(d, area)["values"]} for d in (a, b))
    return {k: [x.get(k), y.get(k)] for k in sorted(set(x) | set(y)) if x.get(k) != y.get(k)}
