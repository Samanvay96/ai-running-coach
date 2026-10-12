"""Non-running sessions: what the plan prescribes and what was logged.

plan.yaml carries tennis, strength and gym cardio as free-text rest-type days,
and Garmin only syncs runs here, so those sessions are logged by hand (the bot's
/log) into the `workouts` table. Matching a log to a plan slot is by kind within
the plan week, not by weekday: tennis played Monday instead of Wednesday ticks
Wednesday's slot, the same way a shifted run does.
"""

from datetime import date, timedelta

from src.db import Database
from src.training_plan import TrainingWeek

KINDS = ("tennis", "legs", "upper", "strength", "cardio")

KIND_LABELS = {
    "tennis": "Tennis",
    "legs": "Leg strength",
    "upper": "Upper-body strength",
    "strength": "Strength",
    "cardio": "Gym cardio",
}

# What the user types in /log -> canonical kind.
_ALIASES = {
    "tennis": "tennis",
    "legs": "legs", "leg": "legs", "lower": "legs",
    "upper": "upper", "arms": "upper", "chest": "upper", "back": "upper",
    "strength": "strength", "weights": "strength", "gym": "strength",
    "cardio": "cardio", "bike": "cardio", "elliptical": "cardio", "rower": "cardio",
    "rowing": "cardio",
}


def parse_kind(word: str) -> str | None:
    return _ALIASES.get(word.strip().lower())


def plan_kind(description: str) -> str | None:
    """Kind of a non-run plan day, or None for rest, travel or anything else.

    Upper is tested before cardio because "Upper-body strength + 15–20 min easy
    bike warm-up" is the upper session with a warm-up, not a cardio day.
    """
    t = (description or "").lower()
    if "tennis" in t:
        return "tennis"
    if "upper" in t:
        return "upper"
    if "leg" in t:
        return "legs"
    if "cardio" in t or "bike" in t:
        return "cardio"
    return None


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_day(word: str, today: date) -> date | None:
    """today / yesterday / a weekday name or its 3-letter form (the most recent
    one, today included) / an ISO date. Future dates are rejected: this logs
    what happened."""
    w = word.strip().lower()
    if w == "today":
        return today
    if w == "yesterday":
        return today - timedelta(days=1)
    for i, name in enumerate(_WEEKDAYS):
        if w in (name, name[:3]):
            return today - timedelta(days=(today.weekday() - i) % 7)
    try:
        d = date.fromisoformat(w)
    except ValueError:
        return None
    return d if d <= today else None


def match_workouts(week: TrainingWeek, logged: list[dict]) -> dict[date, date]:
    """Slot date -> the date its session was actually done, for plan slots in
    `week` that some logged workout satisfied.

    A logged workout fills at most one slot of its kind. Same-day matches are
    taken first, so a second tennis match later in the week can't steal the
    slot of one that was played on its own day; leftovers then fill remaining
    slots in plan order.
    """
    slots: list[tuple[date, str]] = []
    for i in range(7):
        run = week.day(i)
        if run.workout_type != "rest":
            continue
        kind = plan_kind(run.description)
        if kind:
            slots.append((week.start_date + timedelta(days=i), kind))

    unclaimed = [
        (date.fromisoformat(w["workout_date"]), w["kind"]) for w in logged
        if week.start_date <= date.fromisoformat(w["workout_date"]) <= week.end_date
    ]
    out: dict[date, date] = {}

    def take(slot_date, kind, accept):
        # Same-day first, then the earliest unclaimed log that fits.
        for item in sorted(unclaimed, key=lambda i: (i[0] != slot_date, i[0])):
            if item[1] in accept:
                unclaimed.remove(item)
                out[slot_date] = item[0]
                return

    # A generic "strength" log (from the watch) can't say legs or upper, so it
    # fills either slot — but only after the specific logs have had theirs.
    for accept in (lambda k: (k,), lambda k: ("strength",) if k in ("legs", "upper") else ()):
        for sweep_same_day in (True, False):
            for slot_date, kind in slots:
                if slot_date in out:
                    continue
                acc = accept(kind)
                if sweep_same_day and not any(i == (slot_date, k) for i in unclaimed for k in acc):
                    continue
                take(slot_date, kind, acc)
    return out


def fulfilled_workouts(db: Database, week: TrainingWeek) -> dict[date, date]:
    logged = db.get_workouts_for_range(week.start_date.isoformat(), week.end_date.isoformat())
    return match_workouts(week, logged)
