"""Manual non-run session logging: parsing, slot matching, the dashboard tick
and the /log command's failure paths."""

import asyncio
import re
from datetime import date
from types import SimpleNamespace

import pytest

from src.dashboard import _render_this_week
from src.db import Database
from src.telegram_bot import CoachBot
from src.workouts import match_workouts, parse_day, parse_kind, plan_kind
from test_training_plan import _load

MON = date(2026, 10, 12)


def _week(tmp_path):
    def mutate(p):
        p["weeks"] = [{
            "n": 1, "start": MON, "phase": "Test", "target_km": 5,
            "mon": "Gym cardio 45–60 min easy (bike, HR ≤140)",
            "tue": {"type": "easy", "km": 5},
            "wed": "Tennis 1 h (flexible)",
            "thu": "REST — jet lag",
            "fri": "Leg strength — full hour",
            "sat": "Upper-body strength + 15–20 min easy bike warm-up",
        }]
    plan = _load(tmp_path, mutate)
    return plan, plan.get_week_for_date(MON)


def _w(day, kind):
    return {"workout_date": day, "kind": kind}


@pytest.mark.parametrize("text,kind", [
    ("Tennis 1 h (flexible)", "tennis"),
    ("Leg strength — full hour", "legs"),
    ("Upper-body strength + 15–20 min easy bike warm-up", "upper"),
    ("Gym cardio 45–60 min easy", "cardio"),
    ("SF — hotel gym: upper body", "upper"),
    ("REST — jet lag", None),
    ("rest", None),
])
def test_plan_kind(text, kind):
    assert plan_kind(text) == kind


def test_parse_kind_and_day():
    assert parse_kind("Leg") == "legs" and parse_kind("golf") is None
    assert parse_day("monday", MON) == MON
    assert parse_day("wed", MON) == date(2026, 10, 7)  # most recent Wednesday
    assert parse_day("yesterday", MON) == date(2026, 10, 11)
    assert parse_day("2026-10-10", MON) == date(2026, 10, 10)
    assert parse_day("2026-10-13", MON) is None  # future
    assert parse_day("tennis", MON) is None and parse_day("2026-13-45", MON) is None


def test_tennis_played_monday_ticks_wednesdays_slot(tmp_path):
    _, week = _week(tmp_path)
    assert match_workouts(week, [_w("2026-10-12", "tennis")]) == {date(2026, 10, 14): MON}


def test_same_day_match_wins_over_an_earlier_unrelated_log(tmp_path):
    _, week = _week(tmp_path)
    got = match_workouts(week, [_w("2026-10-12", "tennis"), _w("2026-10-14", "tennis")])
    assert got == {date(2026, 10, 14): date(2026, 10, 14)}  # one slot, one tick


def test_wrong_kind_and_other_weeks_do_not_tick(tmp_path):
    _, week = _week(tmp_path)
    assert match_workouts(week, [_w("2026-10-12", "legs")]) == {date(2026, 10, 16): MON}
    assert match_workouts(week, [_w("2026-10-11", "tennis"), _w("2026-10-19", "tennis")]) == {}
    assert match_workouts(week, []) == {}


def test_upper_and_legs_are_separate_slots(tmp_path):
    _, week = _week(tmp_path)
    got = match_workouts(week, [_w("2026-10-17", "upper")])
    assert got == {date(2026, 10, 17): date(2026, 10, 17)}


def test_db_roundtrip_range_and_delete(tmp_path):
    db = Database(tmp_path / "w.db")
    a = db.save_workout("2026-10-12", "tennis", "match")
    db.save_workout("2026-10-20", "legs")
    got = db.get_workouts_for_range("2026-10-12", "2026-10-18")
    assert [(w["workout_date"], w["kind"], w["note"]) for w in got] == [("2026-10-12", "tennis", "match")]
    assert db.get_last_workout()["kind"] == "legs"
    assert db.delete_workout(a) is True and db.delete_workout(a) is False


def _cells(html):
    return re.findall(r'<div class="day[^"]*"[^>]*>.*?(?=<div class="day[ "]|</div></section>)', html)


def test_dashboard_ticks_a_moved_tennis_session_and_marks_nothing_missed(tmp_path):
    plan, week = _week(tmp_path)
    db = Database(tmp_path / "d.db")
    db.save_workout("2026-10-12", "tennis")
    cells = _cells(_render_this_week(plan, db, week, date(2026, 10, 15)))
    assert 'class="day done event"' in cells[2] and "✓ Tennis" in cells[2] and "done Mon" in cells[2]
    assert "done Mon 12 Oct" in cells[2]
    # Unlogged sessions stay plain, even in the past.
    assert "done" not in cells[0] and "missed" not in cells[0]
    assert "done" not in cells[4]


def test_dashboard_without_logs_looks_as_before(tmp_path):
    plan, week = _week(tmp_path)
    db = Database(tmp_path / "e.db")
    html = _render_this_week(plan, db, week, date(2026, 10, 15))
    assert "✓" not in html and "done" not in html


# ---------------- /log ----------------


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, parse_mode=None):
        self.sent.append(text)


def _bot(tmp_path):
    bot = object.__new__(CoachBot)
    bot.db = Database(tmp_path / "b.db")
    bot._is_authorized = lambda update: True
    return bot


def _run(bot, fn, *args):
    msg = _Msg()
    asyncio.run(fn(SimpleNamespace(message=msg), SimpleNamespace(args=list(args))))
    return msg.sent[0]


def test_log_saves_with_day_and_note(tmp_path):
    bot = _bot(tmp_path)
    reply = _run(bot, bot.cmd_log, "tennis", "2026-10-12", "singles", "w/", "Sam")
    assert reply.startswith("Logged Tennis on Mon 12 Oct")
    w = bot.db.get_last_workout()
    assert (w["workout_date"], w["kind"], w["note"]) == ("2026-10-12", "tennis", "singles w/ Sam")


def test_log_defaults_to_today_and_keeps_a_note_that_is_not_a_day(tmp_path):
    bot = _bot(tmp_path)
    _run(bot, bot.cmd_log, "legs", "heavy", "squats")
    w = bot.db.get_last_workout()
    assert w["workout_date"] == date.today().isoformat() and w["note"] == "heavy squats"


@pytest.mark.parametrize("args", [(), ("golf",), ("tennis", "2999-01-01"), ("tennis", "2026-02-30")])
def test_log_rejects_bad_input_without_saving(tmp_path, args):
    bot = _bot(tmp_path)
    reply = _run(bot, bot.cmd_log, *args)
    assert "Usage" in reply or "not a past" in reply
    assert bot.db.get_last_workout() is None


def test_unlog_removes_only_the_last_and_survives_empty(tmp_path):
    bot = _bot(tmp_path)
    assert _run(bot, bot.cmd_unlog) == "Nothing logged."
    bot.db.save_workout("2026-10-12", "tennis")
    bot.db.save_workout("2026-10-13", "legs")
    assert "Leg strength" in _run(bot, bot.cmd_unlog)
    assert bot.db.get_last_workout()["kind"] == "tennis"


# ---------------- Garmin sync ----------------

from src.poller import sync_workouts  # noqa: E402


class _FakeGarmin:
    def __init__(self, acts=None, boom=False):
        self.acts, self.boom = acts or [], boom

    def get_recent_workouts(self, limit=30):
        if self.boom:
            raise RuntimeError("garmin down")
        return self.acts


def _act(aid, key, start, dur=3600.0, hr=130):
    return {"activityId": aid, "activityType": {"typeKey": key}, "startTimeLocal": start,
            "duration": dur, "averageHR": hr}


def test_sync_stores_once_and_maps_types(tmp_path):
    db = Database(tmp_path / "s.db")
    g = _FakeGarmin([_act(1, "tennis_v2", "2026-10-12 17:24:36"),
                     _act(2, "strength_training", "2026-10-09 12:01:18"),
                     _act(3, "indoor_cycling", "2026-10-05 08:04:02")])
    assert sync_workouts(g, db) == 3
    assert sync_workouts(g, db) == 0  # idempotent
    got = db.get_workouts_for_range("2026-10-01", "2026-10-31")
    assert [(w["kind"], w["source"]) for w in got] == [
        ("cardio", "garmin"), ("strength", "garmin"), ("tennis", "garmin")]
    assert got[2]["duration_seconds"] == 3600.0 and got[2]["avg_hr"] == 130


def test_sync_adopts_a_manual_log_instead_of_doubling_it(tmp_path):
    db = Database(tmp_path / "a.db")
    db.save_workout("2026-10-12", "tennis")
    assert sync_workouts(_FakeGarmin([_act(1, "tennis_v2", "2026-10-12 17:24:36")]), db) == 1
    got = db.get_workouts_for_range("2026-10-12", "2026-10-12")
    assert len(got) == 1 and got[0]["source"] == "garmin" and got[0]["activity_id"] == 1


def test_sync_survives_garmin_failure_and_bad_rows(tmp_path):
    db = Database(tmp_path / "f.db")
    assert sync_workouts(_FakeGarmin(boom=True), db) == 0
    bad = _act(9, "tennis_v2", "")
    assert sync_workouts(_FakeGarmin([bad, _act(10, "tennis_v2", "2026-10-12 17:00:00")]), db) == 1


def test_unlog_never_removes_a_synced_session(tmp_path):
    bot = _bot(tmp_path)
    sync_workouts(_FakeGarmin([_act(1, "tennis_v2", "2026-10-12 17:00:00")]), bot.db)
    assert _run(bot, bot.cmd_unlog) == "Nothing logged."
    assert len(bot.db.get_workouts_for_range("2026-10-12", "2026-10-12")) == 1


def test_generic_strength_fills_the_slot_of_its_own_day(tmp_path):
    _, week = _week(tmp_path)  # legs Fri 16th, upper Sat 17th
    assert match_workouts(week, [_w("2026-10-17", "strength")]) == {date(2026, 10, 17): date(2026, 10, 17)}
    assert match_workouts(week, [_w("2026-10-16", "strength")]) == {date(2026, 10, 16): date(2026, 10, 16)}


def test_generic_strength_on_another_day_fills_the_first_open_strength_slot(tmp_path):
    _, week = _week(tmp_path)
    assert match_workouts(week, [_w("2026-10-14", "strength")]) == {date(2026, 10, 16): date(2026, 10, 14)}
    two = match_workouts(week, [_w("2026-10-13", "strength"), _w("2026-10-14", "strength")])
    assert set(two) == {date(2026, 10, 16), date(2026, 10, 17)}


def test_specific_log_beats_generic_strength_for_its_slot(tmp_path):
    _, week = _week(tmp_path)
    got = match_workouts(week, [_w("2026-10-16", "strength"), _w("2026-10-17", "legs")])
    # legs log claims Fri's slot (it's the right kind); the watch session takes Sat.
    assert got == {date(2026, 10, 16): date(2026, 10, 17), date(2026, 10, 17): date(2026, 10, 16)}
