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


YARD_SET = [{"type": "warmup", "distance": "200yd", "stroke": "free", "effort": "easy"},
            {"repeat": 6, "steps": [{"type": "interval", "distance": "100yd", "stroke": "freestyle",
                                     "target": {"pace_100": ["2:10", "2:05"]}, "note": "even"},
                                    {"type": "rest", "duration": "0:30"}]},
            {"type": "interval", "distance": "50 yards", "stroke": "kick", "equipment": "board"},
            {"type": "recovery"},
            {"type": "cooldown", "distance": "100yd"}]
YD = {"unitId": 230, "unitKey": "yard", "factor": 91.44}


def test_yard_pool_swim():
    """The JSON a 25 yd pool needs, as Garmin itself stored and returned it for a hand-built probe workout."""
    w = W.build("Even 100s", "swim", YARD_SET, pool="25yd")
    assert w["poolLength"] == 25.0 and w["poolLengthUnit"] == YD and w["sportType"]["sportTypeKey"] == "swimming"
    wu, rep, kick, wall, cd = w["workoutSegments"][0]["workoutSteps"]
    assert wu["endConditionValue"] == 200.0 and wu["preferredEndConditionUnit"] == YD
    assert wu["strokeType"] == {"strokeTypeId": 6, "strokeTypeKey": "free", "displayOrder": 6}
    assert wu["secondaryTargetType"]["workoutTargetTypeKey"] == "swim.instruction" and wu["secondaryTargetValueOne"] == 3
    main, rest = rep["workoutSteps"]
    assert main["endConditionValue"] == 100.0 and main["preferredEndConditionUnit"] == YD and main["description"] == "even"
    assert main["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert round(91.44 / main["targetValueOne"]) == 130 and round(91.44 / main["targetValueTwo"]) == 125    # 2:10 and 2:05 per 100 yd
    assert rest["stepType"]["stepTypeKey"] == "rest" and rest["endCondition"]["conditionTypeKey"] == "fixed.rest"
    assert rest["endConditionValue"] == 30 and "strokeType" not in rest and "preferredEndConditionUnit" not in rest
    assert kick["strokeType"]["strokeTypeKey"] == "drill" and kick["equipmentType"]["equipmentTypeKey"] == "kickboard"
    assert kick["endConditionValue"] == 50.0
    assert wall["stepType"]["stepTypeKey"] == "rest" and wall["endCondition"]["conditionTypeKey"] == "lap.button"
    assert cd["strokeType"]["strokeTypeKey"] == "any_stroke"
    assert w["estimatedDurationInSecs"] == round((182.88 + 6 * 91.44 + 45.72 + 91.44) / 0.9 + 6 * 30)


def test_swim_describe_reads_back_in_yards():
    d = W.describe({**W.build("x", "swimming", YARD_SET, pool="25yd"), "workoutId": 9})
    assert d["pool"] == "25yd" and d["steps"][0] == {"type": "warmup", "distance": "200yd", "stroke": "free", "effort": "easy"}
    assert d["steps"][1]["steps"][0] == {"type": "interval", "distance": "100yd", "stroke": "free",
                                         "target": {"pace_100yd": ["2:10", "2:05"]}, "note": "even"}
    assert d["steps"][1]["steps"][1] == {"type": "rest", "duration_s": 30}


def test_metre_pool_and_no_pool():
    w = W.build("x", "swimming", [{"distance": "400m", "target": {"pace_100": ["2:00", "1:50"]}}], pool="50m")
    s = w["workoutSegments"][0]["workoutSteps"][0]
    assert w["poolLength"] == 50 and s["preferredEndConditionUnit"]["unitKey"] == "meter" and s["targetValueTwo"] == pytest.approx(100 / 110)
    s = W.build("x", "swimming", [{"distance": "100yd"}])["workoutSegments"][0]["workoutSteps"][0]     # no pool: keep the unit given
    assert s["preferredEndConditionUnit"] == YD and s["endConditionValue"] == 100.0
    s = W.build("x", "swimming", [{"distance": "100yd", "target": {"pace_100m": ["2:00", "2:00"]}}], pool="25yd")
    assert s["workoutSegments"][0]["workoutSteps"][0]["targetValueOne"] == pytest.approx(100 / 120)


def test_imperial_targets_on_land():
    s = W.build("x", "running", [{"distance": "1mi", "target": {"pace_mi": ["8:30", "8:00"]}}])["workoutSegments"][0]["workoutSteps"][0]
    assert s["endConditionValue"] == 1609.34 and "preferredEndConditionUnit" not in s
    assert s["targetValueOne"] == pytest.approx(1609.344 / 510) and s["targetValueTwo"] == pytest.approx(1609.344 / 480)
    s = W.build("x", "cycling", [{"duration": "10:00", "target": {"speed_mph": [18, 20]}}])["workoutSegments"][0]["workoutSteps"][0]
    assert s["targetValueTwo"] == pytest.approx(8.9408)


@pytest.mark.parametrize("sport,steps,pool,msg", [
    ("swimming", [{"distance": "110yd"}], "25yd", "whole number of 25yd pool lengths"),
    ("swimming", [{"distance": "100m"}], "25yd", "whole number of 25yd pool lengths"),
    ("swimming", [{"distance": "100yd"}], "25ft", "bad pool"),
    ("swimming", [{"distance": "100yd", "stroke": "doggy"}], "25yd", "unknown stroke"),
    ("swimming", [{"distance": "100yd", "equipment": "jetpack"}], "25yd", "unknown equipment"),
    ("swimming", [{"distance": "100yd", "target": {"pace": ["5:00", "4:00"]}}], "25yd", "swim pace is per 100"),
    ("swimming", [{"type": "rest", "distance": "100yd"}], "25yd", "swim rest takes only a duration"),
    ("running", [{"distance": "1mi", "stroke": "free"}], "", "only apply to swimming"),
    ("running", [{"distance": "1mi", "target": {"pace_100": ["2:00", "1:50"]}}], "", "is for swimming"),
    ("running", [{"distance": "1mi"}], "25yd", "pool only applies to swimming"),
])
def test_swim_and_unit_rejects(sport, steps, pool, msg):
    with pytest.raises(W.WorkoutError, match=msg):
        W.build("x", sport, steps, pool=pool)


def test_yard_steps_hold_yards_not_metres():
    """Checked in Garmin Connect on a 25 yd pool: a step stored as 200.0 + yard shows 200 yd; stored as 182.88 it
    shows 175 yd (and 297.18 -> 300, 617.22 -> 625): the app divides the number by the pool length as it stands."""
    for yd in (25, 200, 325, 675, 1650):
        w = W.build("x", "swimming", [{"distance": f"{yd}yd"}], pool="25yd")
        s = w["workoutSegments"][0]["workoutSteps"][0]
        assert s["endConditionValue"] == float(yd) and s["preferredEndConditionUnit"] == YD
        assert W.describe(w)["steps"][0]["distance"] == f"{yd}yd"
    w = W.build("x", "swimming", [{"distance": "400m"}], pool="25m")
    assert w["workoutSegments"][0]["workoutSteps"][0]["endConditionValue"] == 400.0
    # workouts saved by earlier versions hold metres: they still read back as the yards that were asked for
    for stored, yd in ((91.44, "100yd"), (182.88, "200yd"), (182.881, "200yd"), (22.86, "25yd"), (617.22, "675yd"), (100.0, "100yd")):
        old = {"workoutSegments": [{"workoutSteps": [{"endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": stored,
                                                       "preferredEndConditionUnit": YD}]}]}
        assert W.describe(old)["steps"][0]["distance"] == yd


LIFTS = [{"type": "warmup", "note": "load the bar"},
         {"repeat": 3, "steps": [{"exercise": "dumbbell row", "reps": 12, "weight": "30lb", "note": "per side"},
                                 {"type": "rest", "duration": "2:00"}]},
         {"exercise": "GOBLET_SQUAT", "reps": 15, "weight": "15 kg"},
         {"exercise": "Plank", "duration": "1:00"},
         {"exercise": "ROW/DUMBBELL_ROW"}]


def test_strength_steps_fill_garmins_exercise_fields():
    """The fields Garmin stored and returned for a hand-built probe: category, exerciseName, reps, weight in its own unit."""
    w = W.build("Full body", "strength", LIFTS)
    warm, sets, squat, plank, free = w["workoutSegments"][0]["workoutSteps"]
    row, rest = sets["workoutSteps"]
    assert sets["numberOfIterations"] == 3 and "category" not in warm
    assert (row["category"], row["exerciseName"]) == ("ROW", "DUMBBELL_ROW") and row["description"] == "per side"
    assert row["endCondition"]["conditionTypeKey"] == "reps" and row["endCondition"]["conditionTypeId"] == 10 and row["endConditionValue"] == 12.0
    assert row["weightValue"] == 30.0 and row["weightUnit"] == {"unitId": 9, "unitKey": "pound", "factor": 453.59237}
    assert rest["stepType"]["stepTypeKey"] == "rest" and rest["endConditionValue"] == 120 and "category" not in rest
    assert (squat["category"], squat["exerciseName"]) == ("SQUAT", "GOBLET_SQUAT") and squat["weightValue"] == 15.0
    assert squat["weightUnit"]["unitKey"] == "kilogram"
    assert plank["category"] == "PLANK" and plank["endCondition"]["conditionTypeKey"] == "time" and "weightValue" not in plank
    assert free["exerciseName"] == "DUMBBELL_ROW" and free["endCondition"]["conditionTypeKey"] == "lap.button"
    assert w["estimatedDurationInSecs"] == 3 * (12 * 3 + 120) + 15 * 3 + 60

    row["weightValue"] = 29.99830001549629                                # what Garmin returns for 30 lb
    d = W.describe(w)["steps"]
    assert d[1]["steps"][0] == {"type": "interval", "reps": 12, "exercise": "Dumbbell Row", "weight": "30lb", "note": "per side"}
    assert d[2] == {"type": "interval", "reps": 15, "exercise": "Goblet Squat", "weight": "15kg"}
    assert d[3] == {"type": "interval", "duration_s": 60, "exercise": "Plank"}


def test_exercise_search_and_rejects():
    assert W.find_exercises("dumbbell row", 3)[0] == {"exercise": "Dumbbell Row", "category": "ROW", "key": "DUMBBELL_ROW",
                                                      "equipment": ["DUMBBELL"], "muscles": ["LATS", "TRAPS"]}
    assert W.find_exercises("zzz") == []
    for sport, step, msg in (("strength", {"exercise": "dumbell row", "reps": 10}, "unknown exercise 'dumbell row'; Garmin's names nearby: Row"),
                             ("strength", {"exercise": "Dumbbell Row", "reps": 0}, "reps must be"),
                             ("strength", {"exercise": "Dumbbell Row", "reps": 10, "duration": "1:00"}, "reps OR a duration"),
                             ("strength", {"exercise": "Dumbbell Row", "weight": "30"}, "bad weight"),
                             ("strength", {"reps": 10, "weight": "30lb"}, "weight needs the exercise"),
                             ("running", {"exercise": "Dumbbell Row"}, "only apply to strength-type workouts"),
                             ("swimming", {"distance": "100m", "reps": 4}, "only apply to strength-type workouts")):
        with pytest.raises(W.WorkoutError, match=msg):
            W.build("x", sport, [step])
