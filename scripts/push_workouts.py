#!/usr/bin/env python3
"""Turn the plan's quality sessions and MP-finish long runs into Garmin workouts.

Reads each tempo / intervals / MP session between two dates from plan.yaml,
builds a structured Garmin workout from its note (warm-up, pickups, a repeat
block with HR targets, cool-down), uploads it once per distinct session and
schedules it on its day so it shows on the watch.

    .venv/bin/python -m scripts.push_workouts                  # dry run, next 9 weeks
    .venv/bin/python -m scripts.push_workouts --apply
    .venv/bin/python -m scripts.push_workouts --from 2026-12-14 --to 2027-02-14 --apply

Idempotent: a workout whose name already exists in Garmin Connect is reused, and
a day that already has that workout scheduled is left alone. Notes it can't
parse are reported and skipped, never guessed.

The step and condition ids come from workouts built in Garmin Connect itself
(distance is condition 3 and an HR range is target 4 there, whatever
garminconnect.workout's enums say).
"""

import argparse
import re
import sys
from datetime import date, timedelta

QUALITY = ("tempo", "intervals", "mp_tempo")

_STEP = {k: {"stepTypeId": i, "stepTypeKey": k, "displayOrder": i}
         for k, i in (("warmup", 1), ("cooldown", 2), ("interval", 3), ("recovery", 4), ("repeat", 6))}
_COND = {k: {"conditionTypeId": i, "conditionTypeKey": k, "displayOrder": i, "displayable": True}
         for k, i in (("lap.button", 1), ("time", 2), ("distance", 3))}
_ITER = {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False}
_NO_TARGET = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
_HR_TARGET = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 4}
_KM = {"unitId": 2, "unitKey": "kilometer", "factor": 100000.0}
_RUNNING = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}


class _Steps:
    """Numbers steps in the order Garmin expects (repeat groups count too)."""

    def __init__(self):
        self.order = 0
        self.child = 0

    def step(self, kind, cond, value=None, hr=None, desc=None, child=None):
        self.order += 1
        s = {
            "type": "ExecutableStepDTO", "stepOrder": self.order, "stepType": _STEP[kind],
            "endCondition": _COND[cond], "endConditionValue": value,
            "targetType": _HR_TARGET if hr else _NO_TARGET,
            "targetValueOne": float(hr[0]) if hr else None,
            "targetValueTwo": float(hr[1]) if hr else None,
            "description": desc,
        }
        if cond == "distance":
            s["preferredEndConditionUnit"] = _KM
        if child is not None:
            s["childStepId"] = child
        return s

    def repeat(self, n, make_children, skip_last_rest=True):
        self.order += 1
        self.child += 1
        group = {
            "type": "RepeatGroupDTO", "stepOrder": self.order, "stepType": _STEP["repeat"],
            "endCondition": _ITER, "endConditionValue": float(n), "numberOfIterations": n,
            "childStepId": self.child, "skipLastRestStep": skip_last_rest, "smartRepeat": False,
        }
        group["workoutSteps"] = make_children(self.child)
        return group


def _duration_s(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*(s|min)", text.strip())
    if not m:
        raise ValueError(f"can't read duration '{text}'")
    return int(m.group(1)) * (60 if m.group(2) == "min" else 1)


def _rep_end(rep: str) -> tuple[str, float]:
    m = re.fullmatch(r"([\d.]+)\s*(km|m|min)", rep.strip())
    if not m:
        raise ValueError(f"can't read rep '{rep}'")
    n, unit = float(m.group(1)), m.group(2)
    return ("time", n * 60) if unit == "min" else ("distance", n * (1000 if unit == "km" else 1))


def _cooldown(st: _Steps, note: str) -> dict:
    m = re.search(r"CD (\d+) km easy", note)
    if m:
        return st.step("cooldown", "distance", float(m.group(1)) * 1000, desc="Easy")
    if "no CD" in note:
        return st.step("cooldown", "time", 300.0, desc="Walk")
    # "CD 1–2 km easy": the runner decides; press lap to finish.
    return st.step("cooldown", "lap.button", desc="1–2 km easy — press lap to finish")


def build_workout(workout_type: str, note: str) -> dict:
    """Garmin workout JSON for one quality session, from its plan note.

    Raises ValueError when the note doesn't match a known session shape.
    """
    st = _Steps()
    steps = [st.step("warmup", "distance", 2000.0, desc="Easy, HR ≤145")]
    band = re.search(r"HR (\d{3})–(\d{3})", note)
    hr = (int(band.group(1)), int(band.group(2))) if band else None

    if workout_type == "intervals":
        m = re.search(r"(\d+) × ([\d.]+ (?:km|m|min)) @ 10 km effort, RPE 8 \(([^)]*\)?)\), "
                      r"(\d+ (?:s|min)) jog", note)
        if not m:
            raise ValueError("unrecognised intervals note")
        n, rep, target, jog = int(m.group(1)), m.group(2), m.group(3), m.group(4)
        if "pickups" in note:
            steps.append(st.repeat(3, lambda c: [
                st.step("interval", "time", 20.0, desc="Relaxed pickup ~5:00/km", child=c),
                st.step("recovery", "time", 40.0, desc="Easy jog", child=c)], skip_last_rest=False))
        cond, value = _rep_end(rep)
        steps.append(st.repeat(n, lambda c: [
            st.step("interval", cond, value, desc=f"10 km effort, RPE 8 ({target})", child=c),
            st.step("recovery", "time", float(_duration_s(jog)), desc="Jog, keep moving", child=c)]))
        name = f"Intervals {n}×{rep.replace(' ', '')} / {jog.replace(' ', '')} jog"
    elif workout_type == "tempo":
        if not hr:
            raise ValueError("tempo note has no HR band")
        reps = re.search(r"(\d+) × (\d+) min @ HR [\d–]+[^,]*, (\d+) min easy jog", note)
        cont = re.search(r"(\d+) min continuous @ HR", note)
        if reps:
            n, mins, jog = (int(g) for g in reps.groups())
            steps.append(st.repeat(n, lambda c: [
                st.step("interval", "time", mins * 60.0, hr=hr, desc="Open at the bottom of the band", child=c),
                st.step("recovery", "time", jog * 60.0, desc="Easy jog", child=c)]))
            name = f"Tempo {n}×{mins}min {hr[0]}-{hr[1]}"
        elif cont:
            mins = int(cont.group(1))
            steps.append(st.step("interval", "time", mins * 60.0, hr=hr,
                                 desc="First 5 min at the bottom of the band"))
            name = f"Tempo {mins}min {hr[0]}-{hr[1]}"
        else:
            raise ValueError("unrecognised tempo note")
    elif workout_type == "mp_tempo":
        m = re.search(r"(\d+) km @ MP", note)
        if not (m and hr):
            raise ValueError("unrecognised MP note")
        km = int(m.group(1))
        steps.append(st.step("interval", "distance", km * 1000.0, hr=hr,
                             desc="MP by HR — ease in over the first km"))
        name = f"MP {km}km {hr[0]}-{hr[1]}"
    else:
        raise ValueError(f"not a quality session: {workout_type}")

    steps.append(_cooldown(st, note))
    return {
        "workoutName": name,
        "description": note[:1000],
        "sportType": _RUNNING,
        "workoutSegments": [{"segmentOrder": 1, "sportType": _RUNNING, "workoutSteps": steps}],
    }


def build_long_finish(km: float, finish_km: float, hr_band: tuple[int, int],
                      blocks: int = 1, between_km: float = 0.0, plan_note: str = "") -> dict:
    """A long run with a closing MP segment: an easy step, then the MP step.

    Exactly two steps and no warm-up/cool-down labels, so the coach splits the
    run at the step boundary instead of reading it as a rep workout. A split
    finish adds a plain easy step between blocks — flat, never a repeat group.
    """
    st = _Steps()
    easy_km = km - finish_km - (blocks - 1) * between_km
    block_km = finish_km / blocks
    steps = [
        st.step("interval", "distance", easy_km * 1000.0, hr=(100, 150),
                desc="Easy, HR ≤150. Gel every 40 min from km 8"),
        st.step("interval", "distance", block_km * 1000.0, hr=hr_band,
                desc="MP by HR — ease in over the first km"),
    ]
    for _ in range(blocks - 1):
        steps.append(st.step("interval", "distance", between_km * 1000.0, desc="Easy — let HR drop"))
        steps.append(st.step("interval", "distance", block_km * 1000.0, hr=hr_band, desc="MP by HR"))
    size = f"{blocks}×{block_km:g}" if blocks > 1 else f"{finish_km:g}"
    name = f"Long {km:g}km + {size}km MP {hr_band[0]}-{hr_band[1]}"
    note = (f"{easy_km:g} km easy (HR ≤150, gel every 40 min from km 8), then the last "
            f"{finish_km:g} km at MP by HR {hr_band[0]}–{hr_band[1]}.")
    if blocks > 1:
        note = (f"{easy_km:g} km easy (HR ≤150, gel every 40 min from km 8), then {blocks} × {block_km:g} km "
                f"at MP by HR {hr_band[0]}–{hr_band[1]}, {between_km:g} km easy between.")
    if plan_note:
        note = f"{note} {plan_note}"[:1000]
    return {
        "workoutName": name, "description": note, "sportType": _RUNNING,
        "workoutSegments": [{"segmentOrder": 1, "sportType": _RUNNING, "workoutSteps": steps}],
    }


def long_finish_sessions(plan, start: date, end: date) -> list[tuple[date, object]]:
    """Long runs that close with an MP segment."""
    out = []
    d = start
    while d <= end:
        run = plan.get_prescribed_run(d)
        if (run and run.workout_type == "long" and run.finish_km
                and run.finish_pace.upper() == "MP"):
            out.append((d, run))
        d += timedelta(days=1)
    return out


def _mp_band(plan) -> tuple[int, int] | None:
    zone = next((z for z in plan.pace_zones if z.type == "mp"), None)
    m = re.search(r"HR (\d{3})–(\d{3})", f"{zone.pace} {zone.hr_zone}") if zone else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def _note(description: str) -> str:
    # "Tempo 10 km @ HR 158–168 — <note>": the label and pace never contain " — ".
    return description.split(" — ", 1)[1] if " — " in description else ""


def plan_sessions(plan, start: date, end: date) -> list[tuple[date, str, str]]:
    out = []
    d = start
    while d <= end:
        run = plan.get_prescribed_run(d)
        if run and run.workout_type in QUALITY:
            out.append((d, run.workout_type, _note(run.description)))
        d += timedelta(days=1)
    return out


def _scheduled(api, day: date) -> set[int]:
    """Workout ids already on the Garmin calendar that day."""
    data = api.connectapi(f"/calendar-service/year/{day.year}/month/{day.month - 1}")
    return {i.get("workoutId") for i in (data or {}).get("calendarItems", [])
            if i.get("itemType") == "workout" and i.get("date") == day.isoformat()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", type=date.fromisoformat, default=date.today())
    ap.add_argument("--to", dest="end", type=date.fromisoformat,
                    default=date.today() + timedelta(weeks=9))
    ap.add_argument("--apply", action="store_true", help="upload and schedule (default: dry run)")
    args = ap.parse_args()

    from src.config import DB_PATH, GARMIN_EMAIL, GARMIN_PASSWORD, TRAINING_PLAN_PATH
    from src.db import Database
    from src.training_plan import TrainingPlan

    plan = TrainingPlan(str(TRAINING_PLAN_PATH))
    built = []
    for day, wtype, note in plan_sessions(plan, args.start, args.end):
        try:
            built.append((day, build_workout(wtype, note)))
        except ValueError as e:
            print(f"{day} {wtype}: SKIPPED ({e}) — note: {note[:80]}")
    band = _mp_band(plan)
    for day, run in long_finish_sessions(plan, args.start, args.end):
        if band:
            built.append((day, build_long_finish(
                run.distance_km, run.finish_km, band, run.finish_blocks, run.finish_easy_km,
                run.description.split(f"{run.finish_label()} — ", 1)[1]
                if f"{run.finish_label()} — " in run.description else "")))
        else:
            print(f"{day} long: SKIPPED (no HR band on the MP zone)")
    built.sort(key=lambda b: b[0])
    for day, w in built:
        print(f"{day} {day.strftime('%a')}: {w['workoutName']}")
    if not args.apply:
        print(f"Dry run: {len(built)} session(s). Re-run with --apply to push.")
        return 0

    from src.garmin_client import GarminClient
    api = GarminClient(GARMIN_EMAIL, GARMIN_PASSWORD, Database(DB_PATH)).api
    existing = {w["workoutName"]: w["workoutId"] for w in api.get_workouts(0, 200)}
    for day, w in built:
        wid = existing.get(w["workoutName"])
        if wid is None:
            wid = api.upload_workout(w)["workoutId"]
            existing[w["workoutName"]] = wid
            print(f"  created {w['workoutName']} ({wid})")
        if wid in _scheduled(api, day):
            print(f"  {day}: already scheduled")
            continue
        api.garth.post("connectapi", f"/workout-service/schedule/{wid}",
                       json={"date": day.isoformat()}, api=True)
        print(f"  {day}: scheduled {w['workoutName']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
