"""Watch and account settings: compact views of what Garmin Connect holds, and safe merging of changes.

Garmin Connect only holds part of a watch's configuration (alarms, heart-rate alerts, pulse-ox, formats, units, zones,
goals). Data screens, watch faces, activity profiles and sensors live on the watch alone and are not reachable."""
from __future__ import annotations

import copy

AREAS = ("watch", "user", "hr_zones", "power_zones", "steps_goal")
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
