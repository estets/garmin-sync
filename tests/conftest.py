import copy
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
        self.device = {"deviceId": 7, "timeFormat": "time_twelve_hr", "backlightMode": None, "supportedLanguages": [{"id": 0, "name": "en"}],
                       "alarms": [{"alarmId": 1, "alarmMode": "OFF", "alarmTime": 480, "alarmDays": ["ONCE"], "alarmMessage": None}],
                       "activityTracking": {"highHrAlertEnabled": True, "highHrAlertThreshold": 120, "moveAlertEnabled": None},
                       "liveEventSharingMsgContents": ["CUMULATIVE_TIME", "PACE"],
                       "controlsMenuList": [{"id": "FLASHLIGHT", "index": 2, "required": None}, {"id": "LTE", "index": 1, "required": None}]}
        self.user = {"id": 5, "userData": {"weight": 78500.0, "measurementSystem": "statute_us", "birthDate": "1990-01-01",
                                            "weatherLocation": {"useFixedLocation": None, "postalCode": None}},
                     "userSleep": {"sleepTime": 79200, "wakeTime": 21600}}
        self.hr = [{"sport": "DEFAULT", "trainingMethod": "HR_MAX", "maxHeartRateUsed": 175, "zone1Floor": 88, "zone2Floor": 105}]
        self.power = [{"sport": "CYCLING", "functionalThresholdPower": 218.0, "zone2Floor": 120.0},
                      {"sport": "RUNNING", "functionalThresholdPower": 402.0, "zone2Floor": 322.0}]
        def sv(sid, field, value, **attrs):
            base = dict.fromkeys(("intValue", "longValue", "floatValue", "doubleValue", "stringValues", "dateValue", "booleanValue"))
            return {"class": ".SettingValue", "settingId": sid, **base, field: value, "updatedDate": "2026-12-09T04:06:47.0",
                    "settingTypeAttributes": [{"id": k, "intValue": v, "longValue": None, "stringValue": None} for k, v in attrs.items()] or None}
        self.store_doc = {"applicationKey": "fenix", "deviceId": 7, "settingValues": [
            sv("SportSettingId.POOL_LENGTH", "floatValue", 2286.0, GARMIN_SPORT=5, GARMIN_SUBSPORT=17),
            sv("SportSettingId.POOL_LENGTH_UNIT", "stringValues", ["statute_us"], GARMIN_SPORT=5, GARMIN_SUBSPORT=17),
            sv("SportSettingId.AUTO_LAP_DISTANCE_IN_METERS", "floatValue", 8046.72, GARMIN_SPORT=2, GARMIN_SUBSPORT=29),
            sv("SportSettingId.VIRTUAL_PACER_PACE", "intValue", 6706, GARMIN_SPORT=0, GARMIN_SUBSPORT=66),
            sv("SportSettingId.VIRTUAL_PACER_PACE", "intValue", 2899, GARMIN_SPORT=1, GARMIN_SUBSPORT=59),
            sv("DeviceSettingId.TEMPERATURE_UNIT", "stringValues", ["statute_us"]),
            sv("UserSettingId.DAY_OF_WEEK_DAILY_SUGGESTED_WORKOUT_PREFERENCE", "intValue", 0, INDEX=0),
            sv("UserSettingId.DAY_OF_WEEK_DAILY_SUGGESTED_WORKOUT_PREFERENCE", "intValue", 2, INDEX=5),
            sv("UserSettingId.WEEKLY_TRAINING_REPORT_ENABLED", "booleanValue", True),
            sv("DerivedSettingId.AGE", "intValue", 40),
            sv("StatefulenessSettingId.DELETED", "intValue", None, GARMIN_SPORT=5, GARMIN_SUBSPORT=0, SETTING_ID=4702)]}
        self.steps = {"deviceGoal": 4670, "userGoal": 0, "userGoalCategory": "my-auto", "goalType": "STEPS"}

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

    # settings: shapes as Garmin returns them for a fenix, cut down
    def get_device_settings(self, dev): self._rec("get_device_settings", dev); return copy.deepcopy(self.device)
    def update_device_settings(self, dev, s): self._rec("update_device_settings", dev, s); self.device = copy.deepcopy(s)
    def get_user_profile(self): self._rec("get_user_profile"); return copy.deepcopy(self.user)

    def update_user_settings(self, s):
        self._rec("update_user_settings", s)
        self.user |= copy.deepcopy(s)

    def get_heart_rate_zones_v2(self): self._rec("get_heart_rate_zones_v2"); return copy.deepcopy(self.hr)
    def update_heart_rate_zones(self, z): self._rec("update_heart_rate_zones", z); self.hr = copy.deepcopy(z)
    def get_power_zones(self): self._rec("get_power_zones"); return copy.deepcopy(self.power)
    def update_power_zones(self, z): self._rec("update_power_zones", z); self.power = copy.deepcopy(z)
    def connectapi(self, path): self._rec("connectapi", path); return copy.deepcopy(self.store_doc)

    @property
    def client(self):
        outer = self

        class _C:
            def put(self, kind, path, json=None):
                outer._rec("put", kind, path, json)
                outer.store_doc = copy.deepcopy(json)
        return _C()

    def get_steps_goal(self): self._rec("get_steps_goal"); return dict(self.steps)

    def set_steps_goal(self, n):
        self._rec("set_steps_goal", n)
        self.steps |= {"userGoal": n or 0, "userGoalCategory": "manual" if n else "my-auto"}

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
