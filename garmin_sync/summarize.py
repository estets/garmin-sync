"""Compact views of Garmin's (large, deeply nested) JSON. Everything is defensive: a missing field is just left out."""
from __future__ import annotations

from datetime import UTC, datetime


def _dig(obj, *path):
    for p in path:
        if isinstance(obj, dict):
            obj = obj.get(p)
        elif isinstance(obj, list) and isinstance(p, int) and -len(obj) <= p < len(obj):
            obj = obj[p]
        else:
            return None
    return obj


def _clean(d: dict) -> dict:
    """Drop None values and empty sub-dicts."""
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            v = _clean(v)
        if v is None or v == {}:
            continue
        out[k] = v
    return out


def _r(v, nd=1, div=1.0):
    return round(v / div, nd) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _local(ms):
    """Garmin '...TimestampLocal' values are local wall-clock time encoded as epoch ms."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M") if isinstance(ms, (int, float)) else None


def pace(mps) -> str | None:
    """m/s -> 'm:ss' per km."""
    if not isinstance(mps, (int, float)) or mps <= 0.2:
        return None
    s = round(1000 / mps)
    return f"{s // 60}:{s % 60:02d}"


def sleep_row(sleep) -> dict:
    d = _dig(sleep, "dailySleepDTO") or {}
    return _clean({
        "hours": _r(d.get("sleepTimeSeconds"), 2, 3600), "score": _dig(d, "sleepScores", "overall", "value"),
        "quality": _dig(d, "sleepScores", "overall", "qualifierKey"),
        "deep_h": _r(d.get("deepSleepSeconds"), 2, 3600), "light_h": _r(d.get("lightSleepSeconds"), 2, 3600),
        "rem_h": _r(d.get("remSleepSeconds"), 2, 3600), "awake_h": _r(d.get("awakeSleepSeconds"), 2, 3600),
        "start": _local(d.get("sleepStartTimestampLocal")), "end": _local(d.get("sleepEndTimestampLocal")),
        "avg_respiration": _r(d.get("averageRespirationValue")), "avg_stress": _r(d.get("avgSleepStress")),
        "avg_spo2": _r(d.get("averageSpO2Value")), "overnight_hrv": _r(_dig(sleep, "avgOvernightHrv")),
        "resting_hr": _dig(sleep, "restingHeartRate"), "body_battery_change": _dig(sleep, "bodyBatteryChange"),
        "feedback": d.get("sleepScoreFeedback")})


def hrv_row(hrv) -> dict:
    s = _dig(hrv, "hrvSummary") or {}
    return _clean({"last_night_avg": s.get("lastNightAvg"), "last_night_5min_high": s.get("lastNight5MinHigh"),
                   "weekly_avg": s.get("weeklyAvg"), "status": s.get("status"),
                   "baseline": _clean({"low": _dig(s, "baseline", "balancedLow"), "high": _dig(s, "baseline", "balancedUpper")})})


def readiness_row(readiness) -> dict:
    items = readiness if isinstance(readiness, list) else [readiness] if isinstance(readiness, dict) else []
    r = next((x for x in items if isinstance(x, dict) and x.get("score") is not None), None) or {}
    return _clean({"score": r.get("score"), "level": r.get("level"), "feedback": r.get("feedbackShort"),
                   "recovery_time_h": _r(r.get("recoveryTime"), 1, 60), "acute_load": r.get("acuteLoad"),
                   "sleep_factor_pct": r.get("sleepScoreFactorPercent"), "hrv_factor_pct": r.get("hrvFactorPercent"),
                   "recovery_factor_pct": r.get("recoveryTimeFactorPercent"), "stress_factor_pct": r.get("stressHistoryFactorPercent")})


def training_row(ts) -> dict:
    latest = _dig(ts, "mostRecentTrainingStatus", "latestTrainingStatusData") or {}
    dev = next((v for v in latest.values() if isinstance(v, dict)), {}) if isinstance(latest, dict) else {}
    acl = dev.get("acuteTrainingLoadDTO") or {}
    vo2 = _dig(ts, "mostRecentVO2Max") or {}
    return _clean({
        "status": dev.get("trainingStatusFeedbackPhrase") or dev.get("trainingStatus"),
        "vo2max": _dig(vo2, "generic", "vo2MaxPreciseValue") or _dig(vo2, "generic", "vo2MaxValue"),
        "vo2max_cycling": _dig(vo2, "cycling", "vo2MaxPreciseValue") or _dig(vo2, "cycling", "vo2MaxValue"),
        "acute_load": acl.get("dailyTrainingLoadAcute"), "chronic_load": acl.get("dailyTrainingLoadChronic"),
        "load_ratio": acl.get("dailyAcuteChronicWorkloadRatio"), "load_ratio_status": acl.get("acwrStatus")})


def day_row(date: str, stats=None, sleep=None, hrv=None, readiness=None, training_status=None) -> dict:
    s = stats if isinstance(stats, dict) else {}
    mod, vig = s.get("moderateIntensityMinutes"), s.get("vigorousIntensityMinutes")
    sl = sleep_row(sleep)
    return _clean({
        "date": date, "steps": s.get("totalSteps"), "distance_km": _r(s.get("totalDistanceMeters"), 2, 1000),
        "active_kcal": _r(s.get("activeKilocalories"), 0), "total_kcal": _r(s.get("totalKilocalories"), 0),
        "floors": _r(s.get("floorsAscended"), 0),
        "intensity_min": (mod or 0) + 2 * (vig or 0) if mod is not None or vig is not None else None,
        "resting_hr": s.get("restingHeartRate"), "min_hr": s.get("minHeartRate"), "max_hr": s.get("maxHeartRate"),
        "stress_avg": s.get("averageStressLevel"),
        "body_battery": {"high": s.get("bodyBatteryHighestValue"), "low": s.get("bodyBatteryLowestValue"),
                         "charged": s.get("bodyBatteryChargedValue"), "drained": s.get("bodyBatteryDrainedValue")},
        "spo2_avg": _r(s.get("averageSpo2")), "respiration_avg": _r(s.get("avgWakingRespirationValue")),
        "sleep": {k: sl.get(k) for k in ("hours", "score", "deep_h", "rem_h", "start", "end")},
        "hrv": {k: v for k, v in hrv_row(hrv).items() if k in ("last_night_avg", "weekly_avg", "status")},
        "readiness": {k: v for k, v in readiness_row(readiness).items() if k in ("score", "level")},
        "training": training_row(training_status)})


def pace100(mps) -> str | None:
    """m/s -> 'm:ss' per 100 m (swimming)."""
    if not isinstance(mps, (int, float)) or mps <= 0.1:
        return None
    s = round(100 / mps)
    return f"{s // 60}:{s % 60:02d}"


def _start(v):
    """'2026-12-21T18:32:17.0' and '2026-12-21 18:32:17' -> the latter."""
    return str(v).replace("T", " ").split(".")[0] if v else None


def activity_row(a: dict) -> dict:
    t = _dig(a, "activityType", "typeKey") or ""
    speed = a.get("averageSpeed")
    foot = any(x in t for x in ("run", "walk", "hik", "trail"))
    swim = "swim" in t
    pool = a.get("poolLength")                                   # in the pool's own unit; factor = centimetres per unit
    factor = _dig(a, "unitOfPoolLength", "factor")
    if isinstance(pool, (int, float)) and isinstance(factor, (int, float)) and factor > 0:
        pool = pool * factor / 100
    return _clean({
        "id": a.get("activityId"), "name": a.get("activityName"), "start": _start(a.get("startTimeLocal")), "type": t,
        "distance_km": None if swim else _r(a.get("distance"), 2, 1000), "distance_m": _r(a.get("distance"), 0) if swim else None,
        "duration_min": _r(a.get("duration"), 1, 60),
        "moving_min": _r(a.get("movingDuration"), 1, 60), "elev_gain_m": _r(a.get("elevationGain"), 0),
        "elev_loss_m": _r(a.get("elevationLoss"), 0), "avg_hr": _r(a.get("averageHR"), 0), "max_hr": _r(a.get("maxHR"), 0),
        "avg_pace_per_km": pace(speed) if foot else None, "avg_pace_per_100m": pace100(speed) if swim else None,
        "avg_speed_kmh": None if foot or swim else _r(speed, 1, 1 / 3.6),
        "pool_length_m": _r(pool, 2) if swim else None, "lengths": a.get("numberOfActiveLengths") if swim else None,
        "strokes": _r(a.get("totalNumberOfStrokes") or a.get("strokes"), 0) if swim else None,
        "avg_swolf": _r(a.get("averageSwolf"), 0) if swim else None,
        "calories": _r(a.get("calories"), 0), "aerobic_te": _r(a.get("aerobicTrainingEffect")),
        "anaerobic_te": _r(a.get("anaerobicTrainingEffect")), "training_load": _r(a.get("activityTrainingLoad"), 0),
        "avg_power": _r(a.get("avgPower"), 0), "norm_power": _r(a.get("normPower"), 0),
        "avg_cadence": _r(a.get("averageRunningCadenceInStepsPerMinute") or a.get("averageBikingCadenceInRevPerMinute"), 0),
        "vo2max": a.get("vO2MaxValue"), "location": a.get("locationName"), "description": a.get("description")})


def lap_rows(splits, swim: bool = False) -> list[dict]:
    out = []
    for i, lap in enumerate(_dig(splits, "lapDTOs") or [], 1):
        dist = lap.get("distance")
        if swim:
            rest = not lap.get("numberOfActiveLengths")
            out.append(_clean({
                "lap": i, "rest": True if rest else None, "distance_m": None if rest else _r(dist, 0),
                "duration_s": _r(lap.get("duration"), 0), "pace_per_100m": None if rest else pace100(lap.get("averageSpeed")),
                "lengths": lap.get("numberOfActiveLengths") or None, "stroke": None if rest else lap.get("swimStroke"),
                "strokes": None if rest else _r(lap.get("totalNumberOfStrokes"), 0) or None,       # drills record none
                "swolf": None if rest else _r(lap.get("averageSWOLF"), 0) or None,
                "avg_hr": _r(lap.get("averageHR"), 0), "max_hr": _r(lap.get("maxHR"), 0)}))
            continue
        out.append(_clean({
            "lap": i, "distance_km": _r(dist, 2, 1000), "duration_min": _r(lap.get("duration"), 2, 60),
            "pace_per_km": pace(lap.get("averageSpeed")), "avg_hr": _r(lap.get("averageHR"), 0), "max_hr": _r(lap.get("maxHR"), 0),
            "elev_gain_m": _r(lap.get("elevationGain"), 0), "elev_loss_m": _r(lap.get("elevationLoss"), 0),
            "avg_power": _r(lap.get("averagePower"), 0), "avg_cadence": _r(lap.get("averageRunCadence"), 0),
            "intensity": lap.get("intensityType")}))
    return out


def stream(details, metrics: list[str] | None = None) -> dict:
    """get_activity_details -> {columns, rows}; metrics filters by Garmin key (directHeartRate, directSpeed, ...)."""
    desc = sorted((d for d in _dig(details, "metricDescriptors") or [] if isinstance(d, dict)),
                  key=lambda d: d.get("metricsIndex", 0))
    keys = [(d.get("metricsIndex"), d.get("key")) for d in desc if not metrics or d.get("key") in metrics]
    rows = []
    for p in _dig(details, "activityDetailMetrics") or []:
        m = p.get("metrics") or []
        rows.append([_r(m[i], 3) if isinstance(i, int) and i < len(m) else None for i, _ in keys])
    return {"columns": [k for _, k in keys], "rows": rows,
            "available": [d.get("key") for d in desc]}
