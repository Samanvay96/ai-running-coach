"""Plan notes -> Garmin workout JSON. The ids match workouts built in Garmin Connect."""

from datetime import date

import pytest

from scripts.push_workouts import _note, build_workout, plan_sessions

TEMPO = ("WU 2 km easy (HR ≤145) → 3 × 8 min @ HR 158–168 (expect ~5:15–5:30/km), 2 min easy "
         "jog between → CD 1–2 km easy. Open each rep at 158–162.")
CONT = "WU 2 km easy (HR ≤145) → 25 min continuous @ HR 158–168 → CD 1–2 km easy. First 5 min."
INTERVALS = ("First intervals. WU 2 km easy (HR ≤145) + 3 × 20 s relaxed pickups → 5 × 3 min @ "
             "10 km effort, RPE 8 (~5:05–5:15/km), 2 min jog between — keep moving → CD 1–2 km easy.")
KM_REPS = ("WU 2 km easy (HR ≤145) + 3 × 20 s relaxed pickups → 4 × 1.6 km @ 10 km effort, RPE 8 "
           "(~8:08–8:24 per rep (5:05–5:15/km)), 3 min jog between — keep moving → CD 1–2 km easy.")
MP = ("WU 2 km easy (HR ≤145) → 5 km @ MP: HR 155–160 (provisional 6:05–6:10/km) → CD 2 km easy.")
MP_NO_CD = "WU 2 km easy (HR ≤145) → 12 km @ MP: HR 155–160 (provisional) → no CD — walk 5 min."


def _flat(w):
    out = []
    for s in w["workoutSegments"][0]["workoutSteps"]:
        out.append(s)
        out.extend(s.get("workoutSteps", []))
    return out


def _kinds(w):
    return [s["stepType"]["stepTypeKey"] for s in _flat(w)]


def test_tempo_reps_carry_the_hr_band_and_skip_the_last_jog():
    w = build_workout("tempo", TEMPO)
    assert w["workoutName"] == "Tempo 3×8min 158-168"
    assert _kinds(w) == ["warmup", "repeat", "interval", "recovery", "cooldown"]
    rep_block = w["workoutSegments"][0]["workoutSteps"][1]
    assert rep_block["numberOfIterations"] == 3 and rep_block["skipLastRestStep"] is True
    rep, jog = rep_block["workoutSteps"]
    assert rep["endConditionValue"] == 480 and jog["endConditionValue"] == 120
    assert rep["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert (rep["targetValueOne"], rep["targetValueTwo"]) == (158, 168)
    assert jog["targetType"]["workoutTargetTypeKey"] == "no.target"


def test_continuous_tempo_is_one_hr_targeted_step():
    w = build_workout("tempo", CONT)
    assert w["workoutName"] == "Tempo 25min 158-168"
    assert _kinds(w) == ["warmup", "interval", "cooldown"]
    assert _flat(w)[1]["endConditionValue"] == 1500


def test_intervals_have_pickups_then_reps_with_no_hr_target():
    w = build_workout("intervals", INTERVALS)
    assert w["workoutName"] == "Intervals 5×3min / 2min jog"
    assert _kinds(w) == ["warmup", "repeat", "interval", "recovery",
                         "repeat", "interval", "recovery", "cooldown"]
    pickups, reps = w["workoutSegments"][0]["workoutSteps"][1:3]
    assert pickups["numberOfIterations"] == 3 and pickups["skipLastRestStep"] is False
    assert reps["numberOfIterations"] == 5
    rep = reps["workoutSteps"][0]
    assert rep["endCondition"]["conditionTypeKey"] == "time" and rep["endConditionValue"] == 180
    assert rep["targetType"]["workoutTargetTypeKey"] == "no.target"
    assert "5:05–5:15" in rep["description"]


def test_distance_reps_use_garmin_distance_condition_3():
    w = build_workout("intervals", KM_REPS)
    rep = w["workoutSegments"][0]["workoutSteps"][2]["workoutSteps"][0]
    assert rep["endCondition"] == {"conditionTypeId": 3, "conditionTypeKey": "distance",
                                   "displayOrder": 3, "displayable": True}
    assert rep["endConditionValue"] == 1600
    assert rep["preferredEndConditionUnit"]["unitKey"] == "kilometer"
    assert w["workoutName"] == "Intervals 4×1.6km / 3min jog"


def test_mp_is_a_distance_step_on_the_mp_band():
    w = build_workout("mp_tempo", MP)
    assert w["workoutName"] == "MP 5km 155-160"
    wu, mp, cd = _flat(w)
    assert mp["endConditionValue"] == 5000 and (mp["targetValueOne"], mp["targetValueTwo"]) == (155, 160)
    assert cd["endCondition"]["conditionTypeKey"] == "distance" and cd["endConditionValue"] == 2000


def test_cooldown_shapes():
    assert _flat(build_workout("tempo", TEMPO))[-1]["endCondition"]["conditionTypeKey"] == "lap.button"
    walk = _flat(build_workout("mp_tempo", MP_NO_CD))[-1]
    assert walk["endCondition"]["conditionTypeKey"] == "time" and walk["endConditionValue"] == 300


def test_step_orders_are_sequential_across_repeat_groups():
    w = build_workout("intervals", INTERVALS)
    assert [s["stepOrder"] for s in _flat(w)] == list(range(1, 9))
    groups = [s for s in _flat(w) if s["type"] == "RepeatGroupDTO"]
    assert [g["childStepId"] for g in groups] == [1, 2]
    for g in groups:
        assert {c["childStepId"] for c in g["workoutSteps"]} == {g["childStepId"]}


@pytest.mark.parametrize("wtype, note", [
    ("tempo", "3 × 8 min, 2 min jog"),           # old-style note with no HR band
    ("intervals", "5 × 3 min, 2 min jog"),
    ("mp_tempo", "8 km steady"),
    ("easy", TEMPO),
])
def test_unparseable_notes_raise_instead_of_guessing(wtype, note):
    with pytest.raises(ValueError):
        build_workout(wtype, note)


def test_note_is_split_from_the_description():
    assert _note("Tempo 10 km @ HR 158–168 — WU 2 km — then reps") == "WU 2 km — then reps"
    assert _note("Easy 8 km @ 6:40/km") == ""


def test_every_quality_session_in_the_real_plan_builds():
    from test_coach import _plan_or_skip

    plan = _plan_or_skip()
    sessions = plan_sessions(plan, date(2026, 12, 14), date(2027, 2, 14))
    assert len(sessions) >= 10
    names = {}
    for d, wtype, note in sessions:
        w = build_workout(wtype, note)
        # One name must always mean one workout: the push reuses by name.
        assert names.setdefault(w["workoutName"], w["workoutSegments"]) == w["workoutSegments"], d


def test_long_finish_is_two_plain_steps_so_the_coach_splits_it():
    import json

    from src.coach import segment_workout
    from scripts.push_workouts import build_long_finish

    w = build_long_finish(22, 4, (155, 160))
    assert w["workoutName"] == "Long 22km + 4km MP 155-160"
    easy, mp = w["workoutSegments"][0]["workoutSteps"]
    assert [easy["stepType"]["stepTypeKey"], mp["stepType"]["stepTypeKey"]] == ["interval", "interval"]
    assert easy["endConditionValue"] == 18000 and easy["targetValueTwo"] == 150
    assert mp["endConditionValue"] == 4000 and (mp["targetValueOne"], mp["targetValueTwo"]) == (155, 160)
    # What the watch records for it must not be read as a rep workout.
    laps = [{"distance": 1000, "duration": 410, "averageHR": 142, "maxHR": 146,
             "averageSpeed": 2.44, "intensityType": "INTERVAL", "wktStepIndex": 0}] * 18
    laps += [{"distance": 1000, "duration": 365, "averageHR": 157, "maxHR": 160,
              "averageSpeed": 2.74, "intensityType": "INTERVAL", "wktStepIndex": 1}] * 4
    assert segment_workout(json.dumps(laps)) is None


def test_split_finish_is_flat_steps_that_add_up_to_the_run():
    from scripts.push_workouts import build_long_finish

    w = build_long_finish(30, 12, (155, 160), 3, 1, "Test note")
    assert w["workoutName"] == "Long 30km + 3×4km MP 155-160"
    assert "3 × 4 km at MP" in w["description"] and w["description"].endswith("Test note")
    steps = w["workoutSegments"][0]["workoutSteps"]
    assert [s["endConditionValue"] for s in steps] == [16000, 4000, 1000, 4000, 1000, 4000]
    assert [s["targetValueOne"] for s in steps] == [100, 155, None, 155, None, 155]
    assert {s["type"] for s in steps} == {"ExecutableStepDTO"}
    assert [s["stepOrder"] for s in steps] == [1, 2, 3, 4, 5, 6]


def test_real_plan_long_runs_with_mp_finish_are_found():
    from test_coach import _plan_or_skip

    from scripts.push_workouts import _mp_band, long_finish_sessions

    plan = _plan_or_skip()
    found = long_finish_sessions(plan, date(2027, 1, 4), date(2027, 1, 17))
    assert [(d.isoformat(), r.finish_km) for d, r in found] == [("2027-01-10", 4.0), ("2027-01-17", 6.0)]
    assert _mp_band(plan) == (155, 160)
