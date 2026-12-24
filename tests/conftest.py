import time

import pytest

from garmin_sync.config import Settings
from garmin_sync.garmin import GarminClient
from garmin_sync.store import Store


class FakeGarmin:
    """Stands in for garminconnect.Garmin: records calls, returns Garmin-shaped data."""

    def __init__(self):
        self.calls = []
        self.fail = {}                      # method -> exception to raise
        self.workouts = {}
        self.system = "metric"

    def _rec(self, name, *a, **k):
        self.calls.append((name, a, k))
        if name in self.fail:
            raise self.fail[name]

    def get_user_timezone(self): self._rec("get_user_timezone"); return "Europe/Zurich"
    def get_userprofile_settings(self): self._rec("get_userprofile_settings"); return {"measurementSystem": self.system}
    def get_devices(self): self._rec("get_devices"); return [{"deviceId": 7, "productDisplayName": "fenix"}]

    def get_stats(self, d):
        self._rec("get_stats", d)
        return {"totalSteps": 12345, "totalDistanceMeters": 9876.0, "restingHeartRate": 44, "averageStressLevel": 21,
                "bodyBatteryHighestValue": 95, "bodyBatteryLowestValue": 20, "moderateIntensityMinutes": 10,
                "vigorousIntensityMinutes": 30, "activeKilocalories": 800.4}

    def get_sleep_data(self, d):
        self._rec("get_sleep_data", d)
        return {"dailySleepDTO": {"sleepTimeSeconds": 27000, "deepSleepSeconds": 5400, "remSleepSeconds": 7200,
                                  "sleepScores": {"overall": {"value": 84, "qualifierKey": "GOOD"}},
                                  "sleepStartTimestampLocal": 1766185200000, "sleepEndTimestampLocal": 1766212200000},
                "avgOvernightHrv": 61.0, "restingHeartRate": 44}

    def get_hrv_data(self, d):
        self._rec("get_hrv_data", d)
        return {"hrvSummary": {"lastNightAvg": 61, "weeklyAvg": 58, "status": "BALANCED",
                               "baseline": {"balancedLow": 50, "balancedUpper": 65}}}

    def get_training_readiness(self, d):
        self._rec("get_training_readiness", d)
        return [{"score": 72, "level": "HIGH", "recoveryTime": 120}]

    def get_training_status(self, d):
        self._rec("get_training_status", d)
        return {"mostRecentVO2Max": {"generic": {"vo2MaxValue": 55}},
                "mostRecentTrainingStatus": {"latestTrainingStatusData": {"7": {
                    "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
                    "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 500, "dailyTrainingLoadChronic": 450}}}}}

    def _act(self, i, day):
        return {"activityId": i, "activityName": f"Run {i}", "startTimeLocal": f"{day} 07:00:00",
                "activityType": {"typeKey": "running"}, "distance": 10000.0, "duration": 3000.0, "averageSpeed": 3.3333,
                "averageHR": 150.0, "elevationGain": 120.0}

    def get_activities(self, start, limit): self._rec("get_activities", start, limit); return [self._act(1, "2026-12-20")]

    def get_activities_by_date(self, a, b, t=None):
        self._rec("get_activities_by_date", a, b, t)
        return [self._act(1, "2026-12-20"), self._act(2, "2026-12-21")]

    def get_activity_details(self, aid, maxchart, maxpoly):
        self._rec("get_activity_details", aid, maxchart, maxpoly)
        return {"metricDescriptors": [{"metricsIndex": 1, "key": "directHeartRate"}, {"metricsIndex": 0, "key": "sumDuration"}],
                "activityDetailMetrics": [{"metrics": [0.0, 120.0]}, {"metrics": [10.0, 130.0]}]}

    def upload_workout(self, payload):
        self._rec("upload_workout", payload)
        self.workouts[901] = payload
        return {"workoutId": 901, **payload}

    def schedule_workout(self, wid, day):
        self._rec("schedule_workout", wid, day)
        return {"workoutScheduleId": 55, "calendarDate": day, "workout": {"workoutId": wid, "workoutName": "x"}}

    def push_workout_to_device(self, wid, dev=None): self._rec("push_workout_to_device", wid, dev); return {}
    def delete_workout(self, wid): self._rec("delete_workout", wid)
    def add_weigh_in(self, kg, unit, ts): self._rec("add_weigh_in", kg, unit, ts)

    def get_activity(self, aid):
        self._rec("get_activity", aid)
        return {"activityId": int(aid), "activityTypeDTO": {"typeKey": "lap_swimming"}, "summaryDTO": {
            "distance": 731.52, "duration": 1254.0, "averageSpeed": 0.727, "poolLength": 25.0000007,
            "unitOfPoolLength": {"unitId": 230, "unitKey": "yard", "factor": 91.44}, "numberOfActiveLengths": 32}}


@pytest.fixture
def fake():
    return FakeGarmin()


@pytest.fixture
def client(fake, tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_sync.garmin.MIN_GAP", 0)
    return GarminClient(tmp_path / "tokens", factory=lambda: fake)


@pytest.fixture
def store():
    return Store(":memory:")


@pytest.fixture
def cfg(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    (secrets / "password").write_text("correct horse battery\n")
    (secrets / "password").chmod(0o600)
    return Settings(secrets=secrets, data=tmp_path / "data", host="127.0.0.1", port=8798, public_url="https://garmin.example",
                    tz="Europe/Zurich", sync_minutes=0, backfill_days=5,
                    allowed_hosts=("garmin.example", "127.0.0.1:8798", "testserver"), allowed_origins=("https://claude.ai",))


@pytest.fixture
def now():
    return time.time()
