import time
from datetime import date, timedelta

import pytest

from garmin_sync import summarize as S
from garmin_sync.garmin import GarminError, NotLoggedIn, RateLimited
from garmin_sync.sync import DAY_KINDS, Sync


def n(fake, name): return sum(c[0] == name for c in fake.calls)


async def test_day_cache_policy(client, store, fake):
    sync = Sync(client, store, "Europe/Zurich")
    today = await sync.today()
    old = today - timedelta(days=10)
    await sync.day(old, "stats"); await sync.day(old, "stats")
    assert n(fake, "get_stats") == 1                                  # an old day fetched now is final
    await sync.day(today, "stats"); await sync.day(today, "stats")
    assert n(fake, "get_stats") == 2                                  # today: fresh for 15 min
    store._db.execute("UPDATE cache SET fetched_at=? WHERE key=?", (time.time() - 3600, today.isoformat()))
    await sync.day(today, "stats")
    assert n(fake, "get_stats") == 3                                  # ... then refetched
    await sync.day(old, "stats", refresh=True)
    assert n(fake, "get_stats") == 4


async def test_day_fetched_before_it_ended_is_not_final(client, store, fake):
    sync = Sync(client, store, "Europe/Zurich")
    d = await sync.today() - timedelta(days=3)
    await sync.day(d, "sleep")
    store._db.execute("UPDATE cache SET fetched_at=? WHERE kind='sleep'", (time.time() - 4 * 86400,))   # fetched during that day
    await sync.day(d, "sleep")
    assert n(fake, "get_sleep_data") == 2


async def test_errors(client, store, fake):
    from garminconnect import GarminConnectAuthenticationError, GarminConnectConnectionError, GarminConnectTooManyRequestsError
    sync = Sync(client, store, "Europe/Zurich")
    d = await sync.today() - timedelta(days=10)
    fake.fail["get_hrv_data"] = GarminConnectConnectionError("404")
    assert await sync.day(d, "hrv") is None and store.get("hrv", d.isoformat()) == (None, pytest.approx(time.time(), abs=5))
    fake.fail["get_stats"] = GarminConnectAuthenticationError("401")
    with pytest.raises(NotLoggedIn):
        await sync.day(d, "stats")
    assert n(fake, "get_stats") == 2                                  # one reconnect, then give up
    fake.fail["get_sleep_data"] = GarminConnectTooManyRequestsError("429")
    with pytest.raises(RateLimited):
        await sync.day(d, "sleep")
    with pytest.raises(RateLimited):                                  # paused: nothing is sent at all
        await client.call("get_devices")
    assert n(fake, "get_devices") == 0


async def test_stale_served_when_garmin_is_down(client, store, fake):
    from garminconnect import GarminConnectAuthenticationError
    sync = Sync(client, store, "Europe/Zurich")
    today = await sync.today()
    await sync.day(today, "stats")
    fake.fail["get_stats"] = GarminConnectAuthenticationError("401")
    assert (await sync.day(today, "stats", refresh=True))["totalSteps"] == 12345


async def test_run_once_and_activities(client, store, fake):
    sync = Sync(client, store, "Europe/Zurich", backfill_days=5)
    r = await sync.run_once()
    assert r == {"days_refreshed": 2, "days_backfilled": 3, "activities_seen": 1}
    assert store.counts()["stats"] == 5 and store.counts()["activities"] == 1
    assert (await sync.run_once())["days_backfilled"] == 0
    acts, src = await sync.activities(date(2026, 12, 1), date(2026, 12, 31))
    assert src == "garmin" and [a["activityId"] for a in acts] == [2, 1]
    from garminconnect import GarminConnectConnectionError
    fake.fail["get_activities_by_date"] = GarminConnectConnectionError("down")
    acts, src = await sync.activities(date(2026, 12, 21), date(2026, 12, 21))
    assert src == "cache" and [a["activityId"] for a in acts] == [2]
    with pytest.raises(GarminError):
        await sync.activities(date(2020, 1, 1), date(2020, 1, 2))


async def test_resolve(client, store):
    sync = Sync(client, store, "Europe/Zurich")
    t = await sync.today()
    assert await sync.resolve("") == t and await sync.resolve("yesterday") == t - timedelta(days=1)
    assert await sync.resolve("-7") == t - timedelta(days=7) and await sync.resolve("+3") == t + timedelta(days=3)
    assert await sync.resolve("2026-01-02") == date(2026, 1, 2)
    with pytest.raises(ValueError):
        await sync.resolve("7")


async def test_summaries(client, store, fake):
    sync = Sync(client, store, "Europe/Zurich")
    row = S.day_row("2026-12-20", **await sync.day_all(date(2026, 12, 20)))
    assert set(DAY_KINDS) == {"stats", "sleep", "hrv", "readiness", "training_status"}
    assert row["steps"] == 12345 and row["intensity_min"] == 70 and row["sleep"]["hours"] == 7.5 and row["sleep"]["score"] == 84
    assert row["sleep"]["start"] == "2025-12-19 23:00" and row["sleep"]["end"] == "2025-12-20 06:30"
    assert row["hrv"] == {"last_night_avg": 61, "weekly_avg": 58, "status": "BALANCED"}
    assert row["readiness"] == {"score": 72, "level": "HIGH"} and row["training"]["vo2max"] == 55
    assert S.day_row("2026-12-20") == {"date": "2026-12-20"}          # nothing recorded: nothing invented
    a = S.activity_row(fake._act(1, "2026-12-20"))
    assert a["avg_pace_per_km"] == "5:00" and a["distance_km"] == 10.0 and "avg_speed_kmh" not in a
    st = S.stream(fake.get_activity_details(1, 10, 0), ["directHeartRate", "sumDuration"])
    assert st["columns"] == ["sumDuration", "directHeartRate"] and st["rows"] == [[0.0, 120.0], [10.0, 130.0]]


def test_swim_rows():
    """Shapes taken from a real pool swim (25 yd pool): metres and pace per 100 m, rests marked, no per-km pace."""
    a = S.activity_row({"activityId": 1, "activityType": {"typeKey": "lap_swimming"}, "distance": 731.52, "duration": 1254.0,
                        "averageSpeed": 0.727, "poolLength": 25.0000007, "unitOfPoolLength": {"unitKey": "yard", "factor": 91.44},
                        "numberOfActiveLengths": 32,
                        "startTimeLocal": "2026-12-21T18:32:17.0"})
    assert a["distance_m"] == 732 and a["avg_pace_per_100m"] == "2:18" and a["lengths"] == 32 and a["pool_length_m"] == 22.86
    assert a["start"] == "2026-12-21 18:32:17" and not {"distance_km", "avg_speed_kmh", "avg_pace_per_km"} & set(a)
    laps = S.lap_rows({"lapDTOs": [
        {"distance": 91.44, "duration": 106.539, "averageSpeed": 0.858, "numberOfActiveLengths": 4, "averageSWOLF": 37.0,
         "swimStroke": "FREESTYLE", "totalNumberOfStrokes": 42, "averageHR": 148.0},
        {"distance": 0.0, "duration": 29.4, "averageSpeed": 0.0, "numberOfActiveLengths": 0, "averageHR": 157.0}]}, swim=True)
    assert laps[0] == {"lap": 1, "distance_m": 91, "duration_s": 107, "pace_per_100m": "1:57", "lengths": 4,
                       "stroke": "FREESTYLE", "strokes": 42, "swolf": 37, "avg_hr": 148}
    assert laps[1] == {"lap": 2, "rest": True, "duration_s": 29, "avg_hr": 157}
