import pytest

from garmin_sync import workouts as W


def test_parsers():
    assert W.seconds("10:00") == 600 and W.seconds("1:02:03") == 3723 and W.seconds("90s") == 90 and W.seconds("10min") == 600
    assert W.seconds(45) == 45
    assert W.metres("400m") == 400 and W.metres("1.5km") == 1500 and round(W.metres("1mi")) == 1609
    assert round(W.pace_mps("5:00"), 4) == 3.3333
    for bad in ("abc", "0s", "-5", "10"):
        with pytest.raises(W.WorkoutError):
            W.seconds(bad)
    with pytest.raises(W.WorkoutError):
        W.metres("5 furlongs")


def test_build_intervals():
    w = W.build("5x1k", "run", [
        {"type": "warmup", "duration": "15:00", "target": {"hr_zone": 2}},
        {"repeat": 5, "steps": [{"type": "interval", "distance": "1km", "target": {"pace": ["4:20", "4:10"]}, "note": "smooth"},
                                {"type": "recovery", "duration": "2:00"}]},
        {"type": "cooldown"}], "desc")
    assert w["sportType"] == {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
    steps = w["workoutSegments"][0]["workoutSteps"]
    assert [s["stepOrder"] for s in steps] == [1, 2, 5]
    wu, rep, cd = steps
    assert wu["stepType"]["stepTypeKey"] == "warmup" and wu["endCondition"]["conditionTypeKey"] == "time"
    assert wu["endConditionValue"] == 900 and wu["zoneNumber"] == 2 and wu["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert rep["type"] == "RepeatGroupDTO" and rep["numberOfIterations"] == 5 and [s["stepOrder"] for s in rep["workoutSteps"]] == [3, 4]
    iv = rep["workoutSteps"][0]
    assert iv["endCondition"]["conditionTypeKey"] == "distance" and iv["endConditionValue"] == 1000
    assert iv["targetType"]["workoutTargetTypeKey"] == "pace.zone" and iv["description"] == "smooth"
    assert iv["targetValueOne"] < iv["targetValueTwo"] and round(1000 / iv["targetValueTwo"]) == 250      # 4:10/km is the fast end
    assert cd["endCondition"]["conditionTypeKey"] == "lap.button" and cd["targetType"]["workoutTargetTypeKey"] == "no.target"
    assert w["estimatedDurationInSecs"] == round(900 + 5 * (1000 / 2.8 + 120))
    assert w["description"] == "desc"


def test_build_matches_library_model():
    """The JSON must validate against python-garminconnect's own typed workout model."""
    from garminconnect.workout import RunningWorkout
    w = W.build("t", "running", [{"type": "interval", "duration": "5:00", "target": {"hr": [150, 140]}},
                                 {"repeat": 2, "steps": [{"type": "rest", "duration": 30}]}])
    m = RunningWorkout(**w)
    assert m.workoutSegments[0].workoutSteps[0].targetValueOne == 140


@pytest.mark.parametrize("sport,steps,msg", [
    ("hiking", [{"type": "interval"}], "no structured-workout sport"),
    ("curling", [{"type": "interval"}], "unknown sport"),
    ("running", [], "non-empty"),
    ("running", [{"type": "sprint"}], "unknown step type"),
    ("running", [{"type": "interval", "duration": "1:00", "distance": "1km"}], "not both"),
    ("running", [{"type": "interval", "target": {"hr_zone": 9}}], "1..5"),
    ("running", [{"type": "interval", "target": {"hr": [1]}}], "[low, high]"),
    ("running", [{"type": "interval", "pace": "4:00"}], "unknown step field"),
    ("running", [{"repeat": 2, "steps": [{"repeat": 2, "steps": [{"type": "rest"}]}]}], "nested"),
    ("running", [{"repeat": 0, "steps": [{"type": "rest"}]}], "1..99"),
])
def test_build_rejects(sport, steps, msg):
    with pytest.raises(W.WorkoutError, match=msg.replace("[", r"\[").replace("]", r"\]").replace(".", r"\.")):
        W.build("x", sport, steps)


def test_describe_roundtrip():
    w = W.build("t", "cycling", [{"type": "warmup", "duration": "10min"},
                                 {"repeat": 3, "steps": [{"type": "interval", "duration": "4:00", "target": {"power": [250, 270]}}]}])
    d = W.describe({**w, "workoutId": 5})
    assert d["id"] == 5 and d["sport"] == "cycling" and d["steps"][0] == {"type": "warmup", "duration_s": 600}
    assert d["steps"][1]["repeat"] == 3 and d["steps"][1]["steps"][0]["target"]["targetValueOne"] == 250
