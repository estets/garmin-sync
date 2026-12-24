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


SWIM = {"activityId": 1, "activityType": {"typeKey": "lap_swimming"}, "distance": 731.52, "duration": 1254.0,
        "averageSpeed": 0.727, "numberOfActiveLengths": 32, "startTimeLocal": "2026-12-21T18:32:17.0"}
YARD_POOL = {"poolLength": 25.0000007, "unitOfPoolLength": {"unitId": 230, "unitKey": "yard", "factor": 91.44}}
LAPS = {"lapDTOs": [
    {"distance": 91.44, "duration": 106.539, "averageSpeed": 0.858, "numberOfActiveLengths": 4, "averageSWOLF": 37.0,
     "swimStroke": "FREESTYLE", "totalNumberOfStrokes": 42, "averageHR": 148.0},
    {"distance": 0.0, "duration": 29.4, "averageSpeed": 0.0, "numberOfActiveLengths": 0, "averageHR": 157.0}]}


def test_yard_pool_swim_is_in_yards():
    """Shapes taken from a real swim in a 25 yd pool: 731.52 m is 800 yd, whatever the account's units are."""
    for units in ("metric", "imperial"):
        a = S.activity_row({**SWIM, **YARD_POOL}, units)
        assert a["distance_yd"] == 800 and a["avg_pace_per_100yd"] == "2:06" and a["pool"] == "25 yd" and a["lengths"] == 32
        assert a["start"] == "2026-12-21 18:32:17" and not [k for k in a if k.endswith(("_km", "_m", "_mi", "kmh", "100m"))]
        laps = S.lap_rows(LAPS, True, units, S.swim_unit({**SWIM, **YARD_POOL}, units))
        assert laps[0] == {"lap": 1, "distance_yd": 100, "duration_s": 107, "pace_per_100yd": "1:47", "lengths": 4,
                           "stroke": "FREESTYLE", "strokes": 42, "swolf": 37, "avg_hr": 148}
        assert laps[1] == {"lap": 2, "rest": True, "duration_s": 29, "avg_hr": 157}


def test_pool_size_in_list_and_detail_records():
    """Seen on a real account: the activity list gives a 25 yd pool as 2286 (centimetres), the detail as 25.0."""
    yard = {"unitId": 230, "unitKey": "yard", "factor": 91.44}
    assert S.pool_size({"poolLength": 2286.0, "unitOfPoolLength": yard}) == (25.0, "yd")
    assert S.pool_size({"poolLength": 25.0000007, "unitOfPoolLength": yard}) == (25.0, "yd")
    assert S.pool_size({"poolLength": 5000.0, "unitOfPoolLength": {"unitKey": "meter"}}) == (50.0, "m")
    assert S.pool_size({"poolLength": 25.0, "poolLengthUnit": yard}) == (25.0, "yd")              # a workout record
    assert S.pool_size({"poolLength": 0.0, "poolLengthUnit": {"unitKey": None}}) is None
    assert S.activity_row({**SWIM, "poolLength": 2286.0, "unitOfPoolLength": yard})["pool"] == "25 yd"


def test_metre_pool_and_unknown_pool():
    m = S.activity_row({**SWIM, "distance": 800.0, "poolLength": 25.0, "unitOfPoolLength": {"unitKey": "meter", "factor": 100.0}},
                       "imperial")
    assert m["distance_m"] == 800 and m["avg_pace_per_100m"] == "2:18" and m["pool"] == "25 m"       # the pool wins over the account
    assert S.activity_row(SWIM, "imperial")["distance_yd"] == 800 and "pool" not in S.activity_row(SWIM, "imperial")
    assert S.activity_row(SWIM, "metric")["distance_m"] == 732


def test_imperial_rows(fake):
    run = fake._act(1, "2026-12-20") | {"distance": 16093.44, "duration": 4800.0, "averageSpeed": 3.3528, "elevationGain": 304.8}
    a = S.activity_row(run, "imperial")
    assert a["distance_mi"] == 10.0 and a["avg_pace_per_mi"] == "8:00" and a["elev_gain_ft"] == 1000
    assert not [k for k in a if k.endswith(("_km", "_m", "kmh"))]
    ride = run | {"activityType": {"typeKey": "cycling"}, "averageSpeed": 8.9408}
    assert S.activity_row(ride, "imperial")["avg_speed_mph"] == 20.0 and S.activity_row(ride)["avg_speed_kmh"] == 32.2
    lap = S.lap_rows({"lapDTOs": [{"distance": 1609.344, "duration": 480.0, "averageSpeed": 3.3528, "elevationGain": 30.48}]},
                     units="imperial")[0]
    assert lap == {"lap": 1, "distance_mi": 1.0, "pace_per_mi": "8:00", "elev_gain_ft": 100, "duration_min": 8.0}
    assert S.day_row("d", {"totalDistanceMeters": 8046.72}, units="imperial")["distance_mi"] == 5.0
    assert S.day_row("d", {"totalDistanceMeters": 8046.72})["distance_km"] == 8.05


async def test_units_follow_the_account(client, store, fake):
    assert await Sync(client, store, "Europe/Zurich").units() == "metric"
    fake.system = "statute_us"
    sync = Sync(client, store, "Europe/Zurich")
    assert await sync.units() == "imperial" and await sync.units() == "imperial"
    assert n(fake, "get_userprofile_settings") == 2                    # asked once per Sync, then remembered
    assert await Sync(client, store, "Europe/Zurich", units="metric").units() == "metric"      # configured wins
    from garminconnect import GarminConnectConnectionError
    fake.fail["get_userprofile_settings"] = GarminConnectConnectionError("down")
    assert await Sync(client, store, "Europe/Zurich").units() == "imperial"                    # last known answer
    with pytest.raises(ValueError):
        Sync(client, store, units="furlongs")
