"""Smoke tests for the LLM call sites in src/coach.py.

The Apr 28 silent-failure bug (`StopIteration` from `next(b.text for b in
response.content if b.type == "text")` when the model emitted only thinking
blocks) is the regression these tests are designed to catch. If you change
how `_extract_text` handles missing text blocks, run these.

Run with: `.venv/bin/python -m pytest tests/`
"""

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.coach import (
    Coach,
    _extract_text,
    _format_weekly_target,
    _splits_list,
    compute_acr,
    compute_adherence,
    compute_cadence_context,
    compute_easy_run_trend,
    compute_hr_drift,
    detect_strides,
    format_strides,
    compute_mileage_delta,
    compute_weekly_target,
    format_cadence_context,
    compute_zone_distribution,
    format_feel,
    format_recovery,
    format_splits,
    format_weather,
    format_workout_structure,
    format_load_flag,
    heat_note,
    load_flag_status,
    parse_hr_band,
    quality_session_guidance,
    resolve_runner_today,
    segment_workout,
    split_finish,
)
from src.config import DB_PATH, TRAINING_PLAN_PATH
from src.db import Database
from src.training_plan import TrainingPlan


def _plan_or_skip() -> TrainingPlan:
    """Load the runner's real plan, or skip.

    plan.yaml holds personal training data and are gitignored, so they exist
    locally but not in a fresh clone. These tests exercise the coach against the
    live plan; without it there is nothing meaningful to assert.
    """
    if not Path(TRAINING_PLAN_PATH).exists():
        pytest.skip(f"{TRAINING_PLAN_PATH.name} not present (gitignored — personal training data)")
    return TrainingPlan(str(TRAINING_PLAN_PATH))


def _block(btype: str, text: str | None = None) -> SimpleNamespace:
    """Stand-in for an Anthropic content block with .type and .text."""
    return SimpleNamespace(type=btype, text=text or "")


def _response(blocks: list, stop_reason: str = "end_turn") -> SimpleNamespace:
    """Stand-in for an anthropic.types.Message."""
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=100, output_tokens=200),
    )


def _wire_stream(client, response):
    """Wire a MagicMock client so coach's _stream_message yields `response`.

    The analyze_run / weekly_summary call sites now stream (see the 2026-06-04
    fix): `with client.messages.stream(**kw) as s: return s.get_final_message()`.
    Mirror that shape so call_args land on `.stream`, not `.create`.
    """
    ctx = client.messages.stream.return_value
    ctx.__enter__.return_value.get_final_message.return_value = response
    return client.messages.stream


# ---------------- _extract_text ----------------


def test_extract_text_returns_text_block():
    resp = _response([_block("text", "Hello, runner.")])
    assert _extract_text(resp) == "Hello, runner."


def test_extract_text_skips_thinking_block_and_returns_text():
    """Sonnet 4.6 with adaptive thinking emits both blocks; we want the text one."""
    resp = _response([
        _block("thinking", "internal reasoning"),
        _block("text", "Solid easy run."),
    ])
    assert _extract_text(resp) == "Solid easy run."


def test_extract_text_raises_when_only_thinking_block_present():
    """The Apr 28 bug: max_tokens hit during thinking, no text block emitted.

    Old code raised `StopIteration` with `str(e) == ""`, producing blank
    error logs. The new helper must raise something with stop_reason and
    block types in the message so journalctl tells us what happened.
    """
    resp = _response([_block("thinking", "ran out of tokens here")], stop_reason="max_tokens")
    with pytest.raises(RuntimeError) as exc_info:
        _extract_text(resp)
    msg = str(exc_info.value)
    # The message must surface stop_reason so the operator can act on it
    assert "max_tokens" in msg
    assert "thinking" in msg


def test_extract_text_raises_on_empty_content():
    resp = _response([])
    with pytest.raises(RuntimeError):
        _extract_text(resp)


# ---------------- analyze_run integration smoke test ----------------


@pytest.fixture
def coach():
    """Real plan + DB, mocked Anthropic client. Coach reads from DB but never
    writes during analyze_run, so this is safe against prod data."""
    plan = _plan_or_skip()
    db = Database(DB_PATH)
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    return c


def test_analyze_run_happy_path_returns_text(coach):
    """End-to-end: analyze_run builds a prompt, streams the API, extracts text."""
    _wire_stream(coach.client, _response([
        _block("thinking", "..."),
        _block("text", "Verdict: solid run."),
    ]))
    activity = {
        "start_time": "2026-04-28 09:23:45",
        "distance_km": 4.0,
        "duration_seconds": 1670,
        "avg_pace_min_km": "6:57",
        "avg_hr": 147,
        "max_hr": 165,
        "splits_json": "[]",
        "hr_zones_json": None,
    }
    result = coach.analyze_run(activity)
    assert result == "Verdict: solid run."
    assert coach.client.messages.stream.called

    # Sanity-check the request shape that the production bug depended on
    call_kwargs = coach.client.messages.stream.call_args.kwargs
    assert call_kwargs["max_tokens"] >= 8192, (
        "max_tokens must leave headroom for adaptive thinking + text — 4096 was "
        "fully consumed by thinking on 2026-06-04, leaving no review (stop=max_tokens)"
    )
    assert call_kwargs["thinking"] == {"type": "adaptive"}, (
        "budget_tokens is rejected by the API for adaptive — see Apr 28 regression"
    )


def test_analyze_run_propagates_no_text_failure(coach):
    """If the model returns only thinking, the failure must reach the caller
    (poller's outer try/except) instead of being silently swallowed."""
    _wire_stream(
        coach.client, _response([_block("thinking", "...")], stop_reason="max_tokens")
    )
    activity = {
        "start_time": "2026-04-28 09:23:45",
        "distance_km": 4.0,
        "duration_seconds": 1670,
        "avg_pace_min_km": "6:57",
        "avg_hr": 147,
        "max_hr": 165,
        "splits_json": "[]",
        "hr_zones_json": None,
    }
    with pytest.raises(RuntimeError, match="max_tokens"):
        coach.analyze_run(activity)


# ---------------- streaming (2026-06-04 disconnect regression) ----------------
#
# The per-run analysis failed on 2026-06-04 with APIConnectionError ("Server
# disconnected without sending a response"). Root cause: the non-streaming
# request sat idle for ~180s while adaptive thinking ran, and an upstream proxy
# closed the connection. Streaming keeps the connection alive with incremental
# events. These tests lock in that the heavy thinking call sites stream and that
# the helper drains the context manager correctly.


def test_stream_message_drains_context_manager_and_returns_final():
    """_stream_message must open the stream as a context manager, return its
    final message, and exit the manager (releasing the connection)."""
    from src.coach import _stream_message

    client = MagicMock()
    sentinel = _response([_block("text", "done")])
    cm = client.messages.stream.return_value
    cm.__enter__.return_value.get_final_message.return_value = sentinel

    out = _stream_message(client, model="m", max_tokens=8192)

    assert out is sentinel
    client.messages.stream.assert_called_once_with(model="m", max_tokens=8192)
    cm.__enter__.assert_called_once()
    cm.__exit__.assert_called_once()  # connection released even on the happy path


def test_analyze_run_streams_rather_than_blocking(coach):
    """The fix: analyze_run must stream, never the blocking create() that the
    upstream idle timeout killed mid-thinking on 2026-06-04."""
    _wire_stream(coach.client, _response([
        _block("thinking", "long adaptive reasoning that used to outlive the idle timeout"),
        _block("text", "Verdict: ok."),
    ]))
    activity = {
        "start_time": "2026-06-04 10:22:21",
        "distance_km": 7.0,
        "duration_seconds": 2517,
        "avg_pace_min_km": "5:59",
        "avg_hr": 160,
        "max_hr": 183,
        "splits_json": "[]",
        "hr_zones_json": None,
    }
    result = coach.analyze_run(activity)
    assert result == "Verdict: ok."
    assert coach.client.messages.stream.called
    assert not coach.client.messages.create.called, (
        "non-streaming create() is what the upstream proxy disconnected — must stream"
    )


def test_weekly_summary_streams_with_headroom(coach):
    """weekly_summary shares analyze_run's adaptive-thinking shape, so it carries
    the same disconnect/truncation risk and must stream with the same headroom."""
    _wire_stream(coach.client, _response([
        _block("thinking", "..."),
        _block("text", "Week in review: solid."),
    ]))
    result = coach.weekly_summary("2026-06-01", "2026-06-07")
    assert result == "Week in review: solid."
    assert coach.client.messages.stream.called
    assert not coach.client.messages.create.called
    call_kwargs = coach.client.messages.stream.call_args.kwargs
    assert call_kwargs["max_tokens"] >= 8192
    assert call_kwargs["thinking"] == {"type": "adaptive"}


# ---------------- weather + RPE/feel formatting ----------------


def test_format_feel_snaps_to_garmin_buckets():
    assert format_feel(0) == "Very Weak"
    assert format_feel(25) == "Weak"
    assert format_feel(50) == "Normal"
    assert format_feel(75) == "Strong"
    assert format_feel(100) == "Very Strong"
    # Off-bucket values round to the nearest 25
    assert format_feel(60) == "Normal"
    assert format_feel(None) is None


def test_format_weather_outdoor_run():
    text = format_weather({
        "temp_c": 22, "apparent_temp_c": 24, "humidity_pct": 65,
        "wind_kph": 10, "weather_label": "Cloudy",
    })
    assert "22°C" in text
    assert "65%" in text or "65" in text
    assert "Cloudy" in text


def test_format_weather_indoor_fallback():
    assert "indoor" in format_weather({}).lower()


def test_heat_note_fires_above_25c():
    assert "heat" in heat_note({"temp_c": 28, "humidity_pct": 50}).lower()


def test_heat_note_fires_for_warm_and_humid():
    assert heat_note({"temp_c": 22, "humidity_pct": 80}) != ""


def test_heat_note_quiet_in_cool_conditions():
    assert heat_note({"temp_c": 12, "humidity_pct": 60}) == ""


# ---------------- watch-stop residual split ----------------
#
# Garmin flushes whatever distance is left as a final "lap" when the watch is
# stopped, even if that's a couple of metres recorded a few seconds after the
# run itself finished. A real case (2026-09-11, activity 24318418514): 5 real
# ~1000m splits, then a 6th of 7.89m in 1.98s -> averageSpeed computes to a
# 4:11/km pace on an easy run that averaged 6:00/km, which read as a genuine
# surge/anomaly worth flagging — it wasn't, it was time-to-press-stop.

_REAL_SPLITS = [
    {"distance": 1000.0, "duration": 334.2, "averageSpeed": 2.99, "averageHR": 136},
    {"distance": 1000.0, "duration": 355.3, "averageSpeed": 2.81, "averageHR": 148},
    {"distance": 1000.0, "duration": 355.9, "averageSpeed": 2.81, "averageHR": 145},
    {"distance": 1000.0, "duration": 375.9, "averageSpeed": 2.66, "averageHR": 147},
    {"distance": 1000.0, "duration": 382.2, "averageSpeed": 2.62, "averageHR": 144},
]
_WATCH_STOP_RESIDUAL = {"distance": 7.89, "duration": 1.984, "averageSpeed": 3.977, "averageHR": 150}


def test_splits_list_drops_a_trailing_watch_stop_residual():
    result = _splits_list(_REAL_SPLITS + [_WATCH_STOP_RESIDUAL])
    assert len(result) == 5
    assert result == _REAL_SPLITS


def test_splits_list_keeps_a_genuine_partial_final_km():
    """A final split under 1000m isn't automatically noise — only one under
    the residual threshold is. 870m is a real partial last kilometre."""
    real_partial = {"distance": 870.0, "duration": 320.0, "averageSpeed": 2.7, "averageHR": 140}
    result = _splits_list(_REAL_SPLITS + [real_partial])
    assert len(result) == 6
    assert result[-1] == real_partial


def test_splits_list_only_trims_the_trailing_split_not_a_leading_one():
    """The artifact only ever happens at the end (watch stopped after
    finishing) — a small first split (e.g. a slow GPS lock) must survive."""
    small_first = {"distance": 50.0, "duration": 40.0, "averageSpeed": 1.25, "averageHR": 110}
    result = _splits_list([small_first] + _REAL_SPLITS)
    assert len(result) == 6
    assert result[0] == small_first


def test_splits_list_handles_an_all_residual_list_without_crashing():
    assert _splits_list([_WATCH_STOP_RESIDUAL]) == []


def test_splits_list_does_not_treat_a_missing_distance_as_zero():
    """compute_zone_distribution's HR-only fallback path passes splits with
    no "distance" field at all — a missing value is not the same as a 0m
    residual and must never be trimmed on that basis."""
    hr_only_splits = [
        {"averageHR": 120, "duration": 300},
        {"averageHR": 140, "duration": 300},
        {"averageHR": 160, "duration": 300},
    ]
    assert _splits_list(hr_only_splits) == hr_only_splits


def test_format_splits_omits_the_watch_stop_residual_line():
    text = format_splits(_REAL_SPLITS + [_WATCH_STOP_RESIDUAL])
    assert "Km 6" not in text
    assert text.strip().splitlines()[-1].startswith("  Km 5:")


def test_compute_hr_drift_is_unaffected_by_the_watch_stop_residual():
    """The residual isn't just cosmetic in the prompt text — compute_hr_drift
    averages splits unweighted, so a 2-second split got the same voice as a
    full ~6-minute one and skewed which splits land in which half."""
    with_residual = compute_hr_drift(_REAL_SPLITS + [_WATCH_STOP_RESIDUAL])
    without = compute_hr_drift(_REAL_SPLITS)
    assert with_residual == without


# ---------------- zone distribution ----------------


def test_zone_distribution_counts_z1_and_z2_as_easy():
    """The original bug: Z2=73%, Z1=10% → coach said "missed 80% easy target".
    Both should count toward easy time."""
    zones = [
        {"zoneNumber": 1, "secsInZone": 100},
        {"zoneNumber": 2, "secsInZone": 737},
        {"zoneNumber": 3, "secsInZone": 163},
        {"zoneNumber": 4, "secsInZone": 0},
        {"zoneNumber": 5, "secsInZone": 0},
    ]
    import json as _json
    dist = compute_zone_distribution(_json.dumps(zones), None, 134, 148)
    assert dist is not None
    assert dist["z1_pct"] == 10.0
    assert dist["z2_pct"] == 73.7
    assert dist["easy_pct"] == 83.7
    assert dist["easy_pct"] >= 80, "Z1+Z2 should clear the 80% easy threshold"


def test_zone_distribution_splits_fallback_buckets_by_hr():
    """When Garmin zones aren't available, split HR is bucketed by Z2 bounds."""
    splits = [
        {"averageHR": 120, "duration": 300},  # below Z2_min → Z1
        {"averageHR": 140, "duration": 300},  # in Z2
        {"averageHR": 160, "duration": 300},  # above Z2_max → Z3+
    ]
    dist = compute_zone_distribution(None, splits, 134, 148)
    assert dist is not None
    assert dist["z1_pct"] == pytest.approx(33.3, abs=0.5)
    assert dist["z2_pct"] == pytest.approx(33.3, abs=0.5)
    assert dist["z3plus_pct"] == pytest.approx(33.3, abs=0.5)
    assert dist["easy_pct"] == pytest.approx(66.7, abs=0.5)
    assert dist["source"] == "splits_fallback"


def test_zone_distribution_handles_empty():
    assert compute_zone_distribution(None, None, 134, 148) is None
    assert compute_zone_distribution(None, [], 134, 148) is None


# ---------------- format_recovery staleness ----------------


def test_format_recovery_quiet_when_data_is_fresh():
    """Yesterday's wellness data is fresh — Garmin records sleep after waking."""
    today = date(2026, 5, 14)
    wellness = {
        "date": "2026-05-13",
        "sleep_seconds": 7 * 3600,
        "hrv_last_night": 55,
    }
    out = format_recovery(wellness, today)
    assert "stale" not in out.lower()
    assert "7.0h" in out


def test_format_recovery_flags_stale_data():
    """Wellness 3 days old should be flagged so the model discounts it."""
    today = date(2026, 5, 14)
    wellness = {
        "date": "2026-05-11",
        "sleep_seconds": 5 * 3600,
        "hrv_last_night": 40,
    }
    out = format_recovery(wellness, today)
    assert "stale" in out.lower()
    assert "3 days" in out


def test_format_recovery_without_today_skips_staleness_check():
    """Backwards compat — older callers without `today` arg don't trip the check."""
    wellness = {"date": "2026-05-01", "sleep_seconds": 7 * 3600}
    out = format_recovery(wellness)  # no today arg
    assert "stale" not in out.lower()


def test_format_recovery_handles_missing_date():
    """A wellness row without a `date` key must not crash."""
    wellness = {"sleep_seconds": 7 * 3600, "hrv_last_night": 55}
    out = format_recovery(wellness, date(2026, 5, 14))
    assert "stale" not in out.lower()


# ---------------- runner timezone resolver ----------------


def test_resolve_runner_today_uses_recent_activity_offset():
    """When a recent activity has an offset, that wins — env var ignored."""
    db = MagicMock()
    db.get_latest_tz_offset_minutes.return_value = 600  # Sydney UTC+10
    today, label = resolve_runner_today(db)
    assert "UTC+10:00" in label
    assert "auto-derived" in label
    # today should match the actual date in UTC+10
    from datetime import datetime, timedelta, timezone
    expected = datetime.now(timezone(timedelta(minutes=600))).date()
    assert today == expected


def test_resolve_runner_today_handles_half_hour_offset():
    db = MagicMock()
    db.get_latest_tz_offset_minutes.return_value = 330  # India UTC+5:30
    _, label = resolve_runner_today(db)
    assert "UTC+05:30" in label


def test_resolve_runner_today_falls_back_to_env():
    """No recent run → use the env-configured fallback."""
    db = MagicMock()
    db.get_latest_tz_offset_minutes.return_value = None
    _, label = resolve_runner_today(db)
    # The label should mention the env var fallback, regardless of what RUNNER_TIMEZONE is
    assert "env var" in label or "RUNNER_TIMEZONE unset" in label


def test_get_latest_tz_offset_only_returns_recent():
    """Activities outside the 14-day window must not bleed back in."""
    import tempfile
    from pathlib import Path as _P
    from datetime import datetime as _dt, timedelta as _td
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(_P(tmp) / "test.db")
        # An offset from 30 days ago — outside the default 14-day window
        old = (_dt.utcnow() - _td(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        db.save_activity(
            activity_id=1, start_time=old, activity_type="running",
            distance_km=5, duration_seconds=1800, avg_pace="6:00",
            avg_hr=140, max_hr=160, calories=300, aerobic_te=2.0,
            vo2max=None, raw_json="{}", splits_json="[]",
            tz_offset_minutes=60,  # London
        )
        assert db.get_latest_tz_offset_minutes(within_days=14) is None
        # Widening the window should find it
        assert db.get_latest_tz_offset_minutes(within_days=60) == 60
        db.close()


def test_update_activity_subjective_round_trips():
    """The backfill path must set rpe/feel on an existing row."""
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(_P(tmp) / "test.db")
        db.save_activity(
            activity_id=42, start_time="2026-05-14 09:30:00", activity_type="running",
            distance_km=8.0, duration_seconds=3000, avg_pace="6:15",
            avg_hr=150, max_hr=165, calories=500, aerobic_te=3.0,
            vo2max=None, raw_json="{}", splits_json="[]",
        )
        # Pre-condition: stored NULL (the bug we're recovering from)
        before = db.conn.execute("SELECT rpe, feel FROM activities WHERE activity_id=42").fetchone()
        assert before["rpe"] is None and before["feel"] is None

        db.update_activity_subjective(42, rpe=3.0, feel=75)
        after = db.conn.execute("SELECT rpe, feel FROM activities WHERE activity_id=42").fetchone()
        assert after["rpe"] == 3.0
        assert after["feel"] == 75
        db.close()


def test_backfill_tz_offsets_populates_from_raw_json():
    """Existing rows without tz_offset_minutes should pick it up from raw_json on next open."""
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as tmp:
        db_path = _P(tmp) / "test.db"
        db = Database(db_path)
        raw = (
            '{"startTimeLocal": "2026-05-14 09:30:00", '
            '"startTimeGMT": "2026-05-13 23:30:00"}'
        )
        # Insert WITHOUT tz_offset_minutes (simulates a row from before the migration)
        db.conn.execute(
            "INSERT INTO activities (activity_id, start_time, raw_json) VALUES (?, ?, ?)",
            (99, "2026-05-14 09:30:00", raw),
        )
        db.conn.commit()
        # The next backfill call should derive +600 minutes
        updated = db.backfill_tz_offsets()
        assert updated >= 1
        row = db.conn.execute(
            "SELECT tz_offset_minutes FROM activities WHERE activity_id = 99"
        ).fetchone()
        assert row["tz_offset_minutes"] == 600
        # Second call should be a no-op
        assert db.backfill_tz_offsets() == 0
        db.close()


def test_analyze_run_prompt_includes_conditions_and_subjective(coach):
    """Both new prompt sections must reach the model when fields are present."""
    _wire_stream(coach.client, _response([_block("text", "ok")]))
    activity = {
        "start_time": "2026-05-14 09:23:45",
        "distance_km": 8.0,
        "duration_seconds": 3000,
        "avg_pace_min_km": "6:15",
        "avg_hr": 152,
        "max_hr": 168,
        "splits_json": "[]",
        "hr_zones_json": None,
        "temp_c": 28,
        "humidity_pct": 60,
        "weather_label": "Sunny",
        "rpe": 7,
        "feel": 25,  # "Weak"
    }
    coach.analyze_run(activity)
    prompt = coach.client.messages.stream.call_args.kwargs["messages"][-1]["content"]
    assert "CONDITIONS:" in prompt
    assert "28°C" in prompt
    assert "Sunny" in prompt
    assert "SUBJECTIVE EFFORT" in prompt
    assert "RPE 7" in prompt
    assert "Weak" in prompt
    # Heat cue should be present for 28°C runs
    assert "heat" in prompt.lower()


def test_chat_returns_text_with_rich_context(coach):
    """chat() should call the API and return the text block."""
    coach.client.messages.create.return_value = _response([_block("text", "Sure thing.")])
    result = coach.chat("how am I tracking?")
    assert result == "Sure thing."

    # The user message should have a context prefix that includes adherence /
    # weekly target etc. (added in the Apr 28 rich-chat change).
    call_kwargs = coach.client.messages.create.call_args.kwargs
    last_user_msg = call_kwargs["messages"][-1]["content"]
    # Rich context prefix is bracketed; if it's missing, chat() lost its data.
    assert "[Context for this conversation" in last_user_msg or "Recent runs" in last_user_msg


# ---------------- weekly target framing ----------------
#
# Regression: on May 18 2026 the run-review said "16km remaining across 6 days
# (avg ~2.7km/day)". The runner doesn't run every day — the plan has rest days
# — so per-day averaging across the whole week is misleading. compute_weekly_target
# now exposes remaining *prescribed runs* and _format_weekly_target frames the
# string around that, so the model has no reason to divide by calendar days.


def test_compute_weekly_target_excludes_rest_days_from_remaining_runs(tmp_path):
    from test_training_plan import _write_plan

    plan = TrainingPlan(str(_write_plan(tmp_path / "p.yaml")))
    db = Database(tmp_path / "t.db")
    # Fixture week runs Tue (5 km) + Sat (20 km); Monday's loading session is
    # not a run, so after Monday only Tue + Sat remain.
    t = compute_weekly_target(plan, db, date(2026, 3, 2))
    db.close()
    assert t is not None
    assert t["remaining_runs_count"] == 2
    weekdays = [r["weekday"] for r in t["remaining_runs"]]
    assert weekdays == ["Tue", "Sat"]
    assert t["remaining_runs_km"] == 25


def test_format_weekly_target_uses_runs_not_days():
    target = {
        "week_number": 9,
        "phase": "Base (Bridge)",
        "actual_km": 6.0,
        "target_km": 22.0,
        "pct": 27.3,
        "days_remaining": 6,
        "remaining_runs_count": 2,
        "remaining_runs_km": 16.0,
        "remaining_runs": [
            {"weekday": "Wed", "type": "easy", "km": 5.0},
            {"weekday": "Fri", "type": "easy", "km": 11.0},
        ],
    }
    out = _format_weekly_target(target)
    assert "2 prescribed run(s) left" in out
    assert "16.0km total" in out
    assert "Wed easy 5.0km" in out and "Fri easy 11.0km" in out
    # The misleading framings must not appear.
    assert "days remaining" not in out
    assert "days left" not in out
    assert "/day" not in out


def test_format_weekly_target_handles_no_runs_left():
    target = {
        "week_number": 9, "phase": "Base", "actual_km": 22.0, "target_km": 22.0,
        "pct": 100.0, "days_remaining": 1, "remaining_runs_count": 0,
        "remaining_runs_km": 0.0, "remaining_runs": [],
    }
    out = _format_weekly_target(target)
    assert "No more runs scheduled" in out
    assert "days" not in out


def test_format_weekly_target_handles_outside_plan_window():
    assert _format_weekly_target(None) == "Outside training plan window"


def test_cadence_context_baselines_against_prior_runs_only():
    activity = {
        "start_time": "2026-05-20 08:04:40", "avg_cadence": 172.0,
        "ground_contact_ms": 272.8, "stride_length_cm": 87.3,
        "vertical_oscillation_cm": 7.9,
    }
    recent = [
        {"start_time": "2026-05-20 08:04:40", "avg_cadence": 172.0},  # the run itself — excluded
        {"start_time": "2026-05-18 07:30:57", "avg_cadence": 176.0},
        {"start_time": "2026-05-16 08:35:10", "avg_cadence": 178.0},
    ]
    ctx = compute_cadence_context(activity, recent)
    assert ctx["current"] == 172.0
    assert ctx["baseline"] == 177.0       # mean of 176 + 178, NOT diluted by today
    assert ctx["n_baseline"] == 2
    assert ctx["delta"] == -5.0           # down 5 spm from the runner's own usual
    assert ctx["ground_contact_ms"] == 272.8


def test_cadence_context_none_without_cadence():
    assert compute_cadence_context({"start_time": "x", "avg_cadence": None}, []) is None


def test_format_cadence_context_grounds_in_baseline_not_generic_target():
    ctx = compute_cadence_context(
        {"start_time": "d1", "avg_cadence": 172.0, "ground_contact_ms": 272.8,
         "vertical_oscillation_cm": 7.9, "stride_length_cm": 87.3},
        [{"start_time": "d0", "avg_cadence": 176.0}],
    )
    out = format_cadence_context(ctx)
    assert "your recent baseline 176.0 spm" in out
    assert "-4.0" in out
    assert "ground contact 273ms" in out
    assert "175" not in out and "178" not in out  # no stock target leaks in


def test_format_cadence_context_omits_missing_dynamics():
    ctx = compute_cadence_context({"start_time": "d1", "avg_cadence": 170.0}, [])
    out = format_cadence_context(ctx)
    assert "no prior baseline yet" in out
    assert "ground contact" not in out and "oscillation" not in out


def test_mileage_delta_uses_trailing_window_and_agrees_with_acr():
    """Mid-week, trailing-7d volume must agree in direction with ACR.

    Reproduces the 2026-05-20 artifact: a Wednesday (3 of 7 calendar days
    elapsed) with a big long run in the trailing window. The old calendar
    week-to-date comparison read volume as DOWN (only Mon+Wed banked) while
    ACR read load as UP — a contradiction the coach surfaced as a paradox.
    With matched rolling windows, volume reads up and the two never disagree.
    """
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(_P(tmp) / "test.db")
        # (date, km, load). Trailing 7d ending Wed 05-20 holds 23km incl. the
        # 05-16 long run; the prior weeks ramp up from a low post-layoff base.
        runs = [
            ("2026-04-24", 4.0, 50.0), ("2026-04-27", 4.0, 50.0),
            ("2026-05-02", 4.0, 58.5), ("2026-05-05", 5.0, 71.4),
            ("2026-05-07", 5.0, 70.2), ("2026-05-09", 10.0, 69.7),
            ("2026-05-12", 5.0, 69.4),
            ("2026-05-14", 4.0, 55.2), ("2026-05-16", 8.0, 111.8),
            ("2026-05-18", 6.0, 71.8), ("2026-05-20", 5.0, 66.7),
        ]
        for i, (d, km, load) in enumerate(runs):
            db.save_activity(
                activity_id=i + 1, start_time=f"{d} 08:00:00",
                activity_type="running", distance_km=km, duration_seconds=1800,
                avg_pace="6:30", avg_hr=145, max_hr=160, calories=300,
                aerobic_te=2.0, vo2max=None, raw_json="{}", splits_json="[]",
                training_load=load, tz_offset_minutes=60,
            )

        today = date(2026, 5, 20)  # a Wednesday — only 3/7 calendar days elapsed
        delta = compute_mileage_delta(db, today)
        acr = compute_acr(db, today)

        # Trailing 7d captures the full 23km, not the 11km calendar week-to-date.
        assert delta["last_7d_km"] == 23.0
        # Volume reads UP (was negative under the old calendar-week logic)...
        assert delta["pct_delta"] > 0
        # ...and agrees in direction with ACR — both say "ramping". The invariant
        # the fix guarantees: shared window ⇒ sign(delta) matches (ACR > 1).
        assert (delta["pct_delta"] > 0) == (acr["ratio"] > 1)
        db.close()


# ---------------- shifted run days ----------------
#
# The plan pins each session to a weekday, but a Saturday long run often gets
# done on Sunday. Before shift-tolerant resolution that run lost its
# prescription entirely (analysed as "No run prescribed") and Saturday was
# booked as a missed run, so adherence fell for a week that was actually
# completed in full.


@pytest.fixture
def shift_env(tmp_path):
    """Synthetic one-week plan + empty DB.

    The fixture week is Mon 2026-03-02 – Sun 03-08, running Tue (easy 5 km) and
    Sat (long 20 km). Built here rather than loaded from the real plan so
    these run in a fresh clone, where the plan is gitignored.
    """
    from test_training_plan import _write_plan

    plan = TrainingPlan(str(_write_plan(tmp_path / "shift.yaml")))
    db = Database(tmp_path / "shift.db")
    yield plan, db
    db.close()


def _save_run(db: Database, activity_id: int, day: str, km: float = 20.0) -> None:
    db.save_activity(
        activity_id=activity_id, start_time=f"{day} 08:00:00", activity_type="running",
        distance_km=km, duration_seconds=int(km * 400), avg_pace="6:40",
        avg_hr=145, max_hr=160, calories=int(km * 60), aerobic_te=3.0,
        vo2max=None, raw_json="{}", splits_json="[]",
    )


def test_adherence_credits_a_long_run_moved_to_sunday(shift_env):
    """Saturday's slot is completed by the Sunday run, not missed."""
    plan, db = shift_env
    _save_run(db, 1, "2026-03-08")  # Sunday
    adherence = compute_adherence(plan, db, date(2026, 3, 9), lookback_runs=2)
    assert adherence["completed"] == 1
    assert "2026-03-07" not in adherence["missed_dates"]
    # Tuesday genuinely wasn't run, and still shows as missed.
    assert adherence["missed_dates"] == ["2026-03-03"]


def test_adherence_still_flags_a_genuinely_missed_run(shift_env):
    """Nothing run at all → both slots missed. The shift tolerance must not
    quietly forgive skipped weeks."""
    plan, db = shift_env
    adherence = compute_adherence(plan, db, date(2026, 3, 9), lookback_runs=2)
    assert adherence["completed"] == 0
    assert adherence["missed_dates"] == ["2026-03-07", "2026-03-03"]


def test_adherence_does_not_let_one_run_cover_two_slots(shift_env):
    """A Sunday run credits Saturday; Tuesday stays missed even though it's the
    only slot left. One run, one slot."""
    plan, db = shift_env
    _save_run(db, 1, "2026-03-08")
    adherence = compute_adherence(plan, db, date(2026, 3, 9), lookback_runs=2)
    assert adherence["total"] == 2
    assert adherence["completed"] == 1


@pytest.fixture
def shift_env_two_weeks(tmp_path):
    """Two consecutive plan weeks (Tue + Sat runs each), for shifts that cross
    the week boundary — a Saturday long run done the following Monday."""
    from test_training_plan import _write_two_week_plan

    plan = TrainingPlan(str(_write_two_week_plan(tmp_path / "two_week.yaml")))
    db = Database(tmp_path / "two_week.db")
    yield plan, db
    db.close()


def test_adherence_credits_a_long_run_moved_across_the_week_boundary(shift_env_two_weeks):
    """A Saturday long run done two days later, the following Monday, crosses
    into the next plan week. It must still credit week 1's Saturday slot —
    not book that week as a miss while week 2 gets an unprescribed extra."""
    plan, db = shift_env_two_weeks
    _save_run(db, 1, "2026-03-03")  # Tue, week 1 — its own slot
    _save_run(db, 2, "2026-03-09", km=20.0)  # Mon, week 2 — week 1's delayed long run
    _save_run(db, 3, "2026-03-10")  # Tue, week 2 — its own slot

    adherence = compute_adherence(plan, db, date(2026, 3, 16), lookback_runs=4)
    assert adherence["completed"] == 3
    assert "2026-03-07" not in adherence["missed_dates"]  # week 1's Saturday, done on the 9th
    assert adherence["missed_dates"] == ["2026-03-14"]  # week 2's Saturday genuinely missed


def test_analyze_run_prompt_carries_the_prescription_of_a_moved_run(shift_env):
    """The whole point: a Sunday long run is judged against Saturday's slot."""
    plan, db = shift_env
    _save_run(db, 1, "2026-03-08")
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-08 08:00:00",
        "distance_km": 20.0,
        "duration_seconds": 8000,
        "avg_pace_min_km": "6:40",
        "avg_hr": 145,
        "max_hr": 160,
        "splits_json": "[]",
        "hr_zones_json": None,
    })
    prompt = c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]
    assert "No run prescribed" not in prompt
    assert "Long 20 km" in prompt
    assert "carried over from Saturday Mar 07" in prompt
    # The model has to be told not to read the day mismatch as a missed session.
    assert "not missed" in prompt


def test_db_get_wellness_for_date_falls_back_to_most_recent_prior_row(tmp_path):
    """Exact-date match wins; missing that date falls back to the nearest row
    before it, never one after."""
    db = Database(tmp_path / "wellness.db")
    db.save_daily_wellness(
        "2026-03-05", sleep_seconds=None, sleep_score=None, hrv_last_night=None,
        hrv_7d_avg=None, hrv_status=None, rhr=50, raw_json="{}",
    )
    db.save_daily_wellness(
        "2026-03-10", sleep_seconds=None, sleep_score=None, hrv_last_night=None,
        hrv_7d_avg=None, hrv_status=None, rhr=45, raw_json="{}",
    )
    assert db.get_wellness_for_date("2026-03-10")["rhr"] == 45  # exact match
    assert db.get_wellness_for_date("2026-03-07")["rhr"] == 50  # falls back, not forward
    assert db.get_wellness_for_date("2026-03-01") is None  # nothing before it
    db.close()


def test_analyze_run_uses_wellness_from_the_runs_own_date(shift_env):
    """A replay done days later must not pull the replay day's wellness into
    the analysis of an older run — it has to use what was true that morning.
    """
    plan, db = shift_env
    db.save_daily_wellness(
        "2026-03-07", sleep_seconds=27000, sleep_score=62, hrv_last_night=47.0,
        hrv_7d_avg=59.0, hrv_status="BALANCED", rhr=47, raw_json="{}",
    )
    db.save_daily_wellness(
        "2026-03-10", sleep_seconds=30000, sleep_score=71, hrv_last_night=63.0,
        hrv_7d_avg=57.0, hrv_status="BALANCED", rhr=46, raw_json="{}",
    )
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-07 08:00:00",
        "distance_km": 20.0,
        "duration_seconds": 8000,
        "avg_pace_min_km": "6:40",
        "avg_hr": 145,
        "max_hr": 160,
        "splits_json": "[]",
        "hr_zones_json": None,
    })
    prompt = c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]
    assert "HRV: 47.0ms" in prompt
    assert "RHR: 47 bpm" in prompt
    assert "HRV: 63.0ms" not in prompt
    assert "RHR: 46 bpm" not in prompt


# ---------------- Quality sessions (tempo) ----------------
#
# The easy-run yardsticks — ≥80% of time in Z1+Z2, low HR drift — are wrong for
# a tempo, which is meant to leave Zone 2. Without saying so, the prompt tells
# the model every tempo was run too hard.

_ZONES = json.dumps([
    {"zoneNumber": 1, "secsInZone": 300}, {"zoneNumber": 2, "secsInZone": 900},
    {"zoneNumber": 3, "secsInZone": 1200}, {"zoneNumber": 4, "secsInZone": 300},
    {"zoneNumber": 5, "secsInZone": 0},
])
_SPLITS = json.dumps([
    {"averageHR": hr, "averageSpeed": spd}
    for hr, spd in [(140, 2.6), (160, 3.0), (162, 3.0), (164, 3.0), (145, 2.6), (141, 2.6)]
])


def _analyze_prompt(tmp_path, tue_session: dict) -> str:
    from test_training_plan import _base_plan, _dump

    raw = _base_plan()
    raw["weeks"][0]["tue"] = tue_session
    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", raw)))
    db = Database(tmp_path / "q.db")
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-03 08:00:00", "distance_km": 8.0, "duration_seconds": 2700,
        "avg_pace_min_km": "5:37", "avg_hr": 155, "max_hr": 168,
        "splits_json": _SPLITS, "hr_zones_json": _ZONES,
    })
    db.close()
    return c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]


def test_tempo_prompt_waives_the_easy_run_zone_target(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "tempo", "km": 8, "pace": "HR 158–168",
                                        "note": "2 × 10 min"})
    assert "Tempo 8 km @ HR 158–168 — 2 × 10 min" in prompt
    assert "the ≥80% easy target does NOT apply" in prompt
    assert "target ≥80% on easy runs" not in prompt
    assert "not meaningful on a quality session" in prompt


def test_easy_prompt_keeps_the_easy_run_zone_target(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "easy", "km": 8})
    assert "target ≥80% on easy runs" in prompt
    assert "does NOT apply" not in prompt
    assert "not meaningful on a quality session" not in prompt


# ---------------- Claude Sonnet 5.5 ----------------
#
# Sonnet 5.5 recalibrated effort and defaults it to `high`, which thinks before
# nearly every reply — enough, inside a 2048-token cap, to reproduce the
# "thinking used the whole budget, no text" failure. The short-form calls pin
# `low`; the long-form ones stay at `medium` with 8192 and streaming.


def test_model_is_sonnet_5_5():
    from src.coach import MODEL
    assert MODEL == "claude-sonnet-5-6"


def test_extract_text_reports_a_refusal_instead_of_returning_a_fragment():
    """A mid-stream decline can leave partial text behind. That's a fragment,
    not a reply, and the old 'increase max_tokens' hint would send the operator
    the wrong way."""
    resp = _response([_block("text", "Here is the start of")], stop_reason="refusal")
    resp.stop_details = SimpleNamespace(category="general_harms", explanation="declined")
    with pytest.raises(RuntimeError) as exc_info:
        _extract_text(resp)
    msg = str(exc_info.value)
    assert "declined" in msg and "general_harms" in msg
    assert "max_tokens" not in msg


def test_extract_text_refusal_without_stop_details_still_raises():
    with pytest.raises(RuntimeError, match="declined"):
        _extract_text(_response([], stop_reason="refusal"))


def test_chat_pins_low_effort(coach):
    coach.client.messages.create.return_value = _response([_block("text", "ok")])
    coach.chat("hi")
    kw = coach.client.messages.create.call_args.kwargs
    assert kw["model"] == "claude-sonnet-5-6"
    assert kw["output_config"] == {"effort": "low"}


def test_morning_brief_pins_low_effort(shift_env):
    plan, db = shift_env
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    c.client.messages.create.return_value = _response([_block("text", "Stick with plan.")])
    assert c.morning_brief(date(2026, 3, 3)) == "Stick with plan."
    kw = c.client.messages.create.call_args.kwargs
    assert kw["model"] == "claude-sonnet-5-6"
    assert kw["output_config"] == {"effort": "low"}
    assert kw["max_tokens"] == 2048


def test_analyze_run_keeps_medium_effort_and_headroom(shift_env):
    plan, db = shift_env
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    stream = _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-03 08:00:00", "distance_km": 5.0, "duration_seconds": 1800,
        "avg_pace_min_km": "6:00", "avg_hr": 140, "max_hr": 150,
        "splits_json": "[]", "hr_zones_json": None,
    })
    kw = stream.call_args.kwargs
    assert kw["model"] == "claude-sonnet-5-6"
    assert kw["output_config"] == {"effort": "medium"}
    assert kw["thinking"] == {"type": "adaptive"}
    assert kw["max_tokens"] == 8192


# ---------------- Structured workouts ----------------
#
# Last tempo (Nov 26, "2-(2x8min)-2") was read as an unstructured run with no
# warm-up: the laps carry the watch's workout steps, but they were numbered as
# kilometres. Laps below are the real shape of that session.


def _lap(i, dist, dur, hr, mx, step, itype="ACTIVE"):
    return {"lapIndex": i, "distance": dist, "duration": dur, "averageHR": hr, "maxHR": mx,
            "averageSpeed": dist / dur, "intensityType": itype, "wktStepIndex": step}


_TEMPO_LAPS = [
    _lap(1, 1000, 359.6, 131, 150, 0), _lap(2, 1000, 364.8, 146, 154, 0),
    _lap(3, 1000, 301.1, 162, 169, 1), _lap(4, 523.3, 178.9, 162, 167, 1),
    _lap(5, 533.8, 180.0, 149, 158, 2, "RECOVERY"),
    _lap(6, 1000, 326.9, 164, 169, 1), _lap(7, 498.3, 153.1, 162, 165, 1),
    _lap(8, 439.4, 180.0, 155, 165, 2, "RECOVERY"),
    _lap(9, 1000, 394.3, 144, 154, 4), _lap(10, 1000, 405.9, 140, 145, 4),
    {"lapIndex": 11, "distance": 6.8, "duration": 2.3, "averageHR": 139, "maxHR": 139,
     "averageSpeed": 3.0, "intensityType": "ACTIVE", "wktStepIndex": None},
]


def test_segment_workout_regroups_laps_into_the_workout_steps():
    seg = segment_workout(json.dumps({"lapDTOs": _TEMPO_LAPS}))
    assert [p["role"] for p in seg["phases"]] == [
        "warmup", "work", "recovery", "work", "recovery", "cooldown"]
    assert len(seg["reps"]) == 2
    rep1 = seg["reps"][0]
    assert round(rep1["duration_s"]) == 480          # two laps, one 8-minute rep
    assert round(rep1["distance_m"]) == 1523
    assert rep1["avg_hr"] == 162 and rep1["max_hr"] == 169
    assert isinstance(rep1["max_hr"], int)
    assert round(seg["phases"][0]["distance_m"]) == 2000   # warm-up


def test_segment_workout_is_none_for_an_ordinary_run():
    plain = [{"distance": 1000, "duration": 360, "averageHR": 140, "averageSpeed": 2.8}] * 6
    assert segment_workout(json.dumps({"lapDTOs": plain})) is None
    assert segment_workout("[]") is None
    assert segment_workout(None) is None
    assert segment_workout("not json") is None


def test_segment_workout_handles_a_continuous_tempo_with_no_recovery():
    laps = [_lap(1, 2000, 720, 135, 150, 0), _lap(2, 4000, 1200, 162, 168, 1),
            _lap(3, 2000, 800, 140, 150, 2)]
    seg = segment_workout(json.dumps(laps))
    assert [p["role"] for p in seg["phases"]] == ["warmup", "work", "cooldown"]


def test_segment_workout_trusts_garmin_warmup_and_cooldown_labels():
    laps = [_lap(1, 2000, 720, 135, 150, 0, "WARMUP"), _lap(2, 3000, 900, 162, 168, 1),
            _lap(3, 2000, 800, 140, 150, 2, "COOLDOWN")]
    seg = segment_workout(json.dumps(laps))
    assert [p["role"] for p in seg["phases"]] == ["warmup", "work", "cooldown"]


def _interval_laps(pickups=3, reps=5, pickup_s=20, rep_s=180):
    """The shape push_workouts builds: labelled warm-up, pickups, reps, cool-down."""
    laps = [_lap(0, 1000, 390, 138, 149, 0, "WARMUP")]
    for _ in range(pickups):
        laps += [_lap(0, 70, pickup_s, 150, 157, 1), _lap(0, 120, 40, 152, 158, 2, "RECOVERY")]
    for i in range(reps):
        laps.append(_lap(0, 590, rep_s, 170, 178, 4))
        if i < reps - 1:
            laps.append(_lap(0, 300, 120, 160, 172, 5, "RECOVERY"))
    return laps + [_lap(0, 1000, 450, 150, 170, 7, "COOLDOWN")]


def test_warmup_pickups_are_not_counted_as_reps():
    seg = segment_workout(json.dumps(_interval_laps()))
    assert len(seg["reps"]) == 5
    assert all(round(r["duration_s"]) == 180 for r in seg["reps"])
    text = format_workout_structure(seg)
    assert "Pickups: 3 short accelerations (20/20/20 s)" in text
    assert text.count("Pickups:") == 1
    assert "Work total: 5 rep(s), 15:00 of work" in text
    assert "Rep 5:" in text and "Rep 6:" not in text
    assert "Recovery 4:" in text and "Recovery 5:" not in text
    # First vs last now compares two real reps, which are identical here.
    assert "(+0 s/km), HR +0 bpm" in text


def test_intervals_without_pickups_are_unchanged():
    seg = segment_workout(json.dumps(_interval_laps(pickups=0)))
    assert len(seg["reps"]) == 5
    assert "Pickups" not in format_workout_structure(seg)


def test_a_workout_of_only_short_efforts_keeps_them_as_reps():
    laps = [_lap(0, 140, 60, 119, 125, 0, "WARMUP")]
    for _ in range(5):
        laps += [_lap(0, 75, 20, 130, 140, 1), _lap(0, 53, 40, 125, 137, 2, "RECOVERY")]
    seg = segment_workout(json.dumps(laps))
    assert len(seg["reps"]) == 5
    assert not [p for p in seg["phases"] if p["role"].startswith("pickup")]


def test_a_real_rep_cut_short_is_still_a_rep():
    """Same step as the full reps, so stopping rep 1 after 30 s isn't a pickup."""
    laps = _interval_laps(pickups=0)
    laps[1] = _lap(0, 100, 30, 160, 165, 4)
    seg = segment_workout(json.dumps(laps))
    assert [round(r["duration_s"]) for r in seg["reps"]] == [30, 180, 180, 180, 180]


def test_short_efforts_after_the_reps_are_not_warmup_pickups():
    laps = _interval_laps(pickups=0, reps=3)
    laps[-1:-1] = [_lap(0, 75, 20, 150, 160, 8), _lap(0, 50, 40, 140, 150, 9, "RECOVERY")] * 2
    seg = segment_workout(json.dumps(laps))
    assert len(seg["reps"]) == 5
    assert not [p for p in seg["phases"] if p["role"] == "pickup"]


def test_segment_workout_gives_up_when_work_cannot_be_told_from_warmup():
    laps = [_lap(1, 2000, 720, 135, 150, 0), _lap(2, 4000, 1200, 162, 168, 1)]
    assert segment_workout(json.dumps(laps)) is None


def test_segment_workout_with_no_warmup_does_not_invent_one():
    laps = [_lap(1, 400, 100, 170, 175, 0), _lap(2, 200, 90, 150, 160, 1, "RECOVERY"),
            _lap(3, 400, 100, 172, 176, 0), _lap(4, 200, 90, 152, 160, 1, "RECOVERY"),
            _lap(5, 400, 100, 173, 178, 0)]
    seg = segment_workout(json.dumps(laps))
    assert [p["role"] for p in seg["phases"]].count("work") == 3
    assert seg["phases"][0]["role"] == "work" and seg["phases"][-1]["role"] == "work"


def test_parse_hr_band():
    assert parse_hr_band("HR 158–168") == (158, 168)
    assert parse_hr_band("HR 158-168") == (158, 168)
    assert parse_hr_band(None, "x", "Zone 3, HR 150–160") == (150, 160)
    assert parse_hr_band("10 km effort", None) is None
    assert parse_hr_band("HR 168–158") is None


def test_format_workout_structure_judges_each_rep_against_the_band():
    seg = segment_workout(json.dumps({"lapDTOs": _TEMPO_LAPS}))
    text = format_workout_structure(seg, (158, 168))
    assert "NOT per-km splits" in text
    assert "Warm-up: 2.00 km" in text and "Cool-down: 2.00 km" in text
    assert "Rep 1: 1.52 km in 8:00" in text and "Rep 2:" in text
    assert "Recovery 1" in text and "Recovery 2" in text
    assert "Work total: 2 rep(s), 16:00" in text
    assert "rep 1 avg 162 inside the band" in text
    assert "touched 1 over the 168 ceiling" in text
    assert "169.0" not in text
    assert "Rep consistency" in text


def test_format_workout_structure_flags_a_rep_above_the_band():
    laps = [_lap(1, 2000, 720, 135, 150, 0), _lap(2, 1500, 480, 172, 178, 1),
            _lap(3, 500, 180, 150, 160, 2, "RECOVERY"), _lap(4, 1500, 480, 150, 156, 1),
            _lap(5, 2000, 800, 140, 150, 3)]
    text = format_workout_structure(segment_workout(json.dumps(laps)), (158, 168))
    assert "rep 1 avg 172 above the band" in text
    assert "rep 2 avg 150 below the band" in text


def test_format_workout_structure_without_a_band_makes_no_band_claim():
    seg = segment_workout(json.dumps({"lapDTOs": _TEMPO_LAPS}))
    assert "Against prescribed" not in format_workout_structure(seg, None)


def test_quality_guidance_is_empty_for_an_ordinary_run():
    assert quality_session_guidance("easy", False, None) == ""
    assert quality_session_guidance(None, False, None) == ""


def test_quality_guidance_for_a_structured_tempo():
    g = quality_session_guidance("tempo", True, (158, 168))
    assert "AVERAGE HR against HR 158–168" in g
    assert "never say there was no warm-up" in g.lower() or "no warm-up or cool-down" in g
    assert "comfortably hard" in g


def _tempo_prompt(tmp_path, splits):
    from test_training_plan import _base_plan, _dump

    raw = _base_plan()
    raw["weeks"][0]["tue"] = {"type": "tempo", "km": 8, "pace": "HR 158–168",
                              "note": "2 × 8 min, 3 min jog"}
    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", raw)))
    db = Database(tmp_path / "q.db")
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-03 08:00:00", "distance_km": 8.0, "duration_seconds": 2850,
        "avg_pace_min_km": "5:55", "avg_hr": 149, "max_hr": 169,
        "splits_json": splits, "hr_zones_json": _ZONES,
    })
    db.close()
    return c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]


def test_structured_tempo_prompt_replaces_km_splits_with_steps(tmp_path):
    prompt = _tempo_prompt(tmp_path, json.dumps({"lapDTOs": _TEMPO_LAPS}))
    assert "WORKOUT STEPS:" in prompt
    assert "Km 1:" not in prompt and "SPLITS:" not in prompt
    assert "rep 1 avg 162 inside the band" in prompt
    assert "HOW TO JUDGE THIS SESSION:" in prompt
    assert "Not computed — this was a structured workout" in prompt
    assert "decoupling" not in prompt.split("RUN QUALITY:")[1].split("RUNNING FORM")[0]
    assert "not a measure of the reps" in prompt


def test_ordinary_run_prompt_is_unchanged_by_workout_support(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "easy", "km": 8})
    assert "SPLITS:\n  Km 1:" in prompt
    assert "WORKOUT STEPS" not in prompt
    assert "HOW TO JUDGE THIS SESSION:" not in prompt
    assert "decoupling" in prompt


def test_unstructured_tempo_still_gets_tempo_guidance_without_steps(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "tempo", "km": 8, "pace": "HR 158–168",
                                        "note": "2 × 10 min"})
    assert "WORKOUT STEPS" not in prompt and "SPLITS:" in prompt
    assert "Tempo is run by HR" in prompt
    assert "no warm-up or cool-down when those steps" not in prompt


# ---------------- Marathon-pace sessions ----------------
#
# The MP zone keeps a pace in its pace column and the HR band in its HR column,
# unlike tempo, so the band has to be read from there.

_MP_LAPS = [_lap(1, 2000, 760, 138, 148, 0, "WARMUP"),
            _lap(2, 5000, 1850, 158, 163, 1),
            _lap(3, 2000, 780, 145, 152, 2, "COOLDOWN")]


def _mp_prompt(tmp_path, splits, mp_hr="Low Zone 3, HR 155–160"):
    from test_training_plan import _base_plan, _dump

    raw = _base_plan()
    mp = next(z for z in raw["zones"] if z["type"] == "mp")
    mp.update(pace="6:05–6:10/km", hr=mp_hr)
    raw["weeks"][0]["tue"] = {"type": "mp_tempo", "km": 9, "pace": "MP",
                              "note": "2 km easy, 5 km @ MP, 2 km easy"}
    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", raw)))
    db = Database(tmp_path / "q.db")
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-03 08:00:00", "distance_km": 9.0, "duration_seconds": 3390,
        "avg_pace_min_km": "6:17", "avg_hr": 151, "max_hr": 163,
        "splits_json": splits, "hr_zones_json": _ZONES,
    })
    db.close()
    return c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]


def test_structured_mp_run_is_judged_against_the_mp_zone_hr_band(tmp_path):
    prompt = _mp_prompt(tmp_path, json.dumps({"lapDTOs": _MP_LAPS}))
    assert "WORKOUT STEPS:" in prompt
    assert "Against prescribed HR 155–160: rep 1 avg 158 inside the band" in prompt
    assert "touched 3 over the 160 ceiling" in prompt
    assert "AVERAGE HR against HR 155–160" in prompt
    assert "PROVISIONAL" in prompt and "report the pace that band actually gave" in prompt
    assert "Tempo is run by HR" not in prompt


def test_unstructured_mp_run_points_at_the_mp_segment_km_splits(tmp_path):
    prompt = _mp_prompt(tmp_path, _SPLITS)
    assert "WORKOUT STEPS" not in prompt and "SPLITS:" in prompt
    assert "AVERAGE HR against HR 155–160" in prompt
    assert "km splits of the MP segment" in prompt


def test_mp_run_without_a_band_in_the_plan_makes_no_band_claim(tmp_path):
    prompt = _mp_prompt(tmp_path, json.dumps({"lapDTOs": _MP_LAPS}), mp_hr="Zone 3")
    assert "Against prescribed" not in prompt
    assert "against the MP HR band" in prompt


def test_tempo_band_still_comes_from_the_tempo_zone_not_mp():
    g = quality_session_guidance("tempo", True, (158, 168))
    assert "AVERAGE HR against HR 158–168" in g and "PROVISIONAL" not in g


def test_real_plan_mp_zone_carries_a_parseable_hr_band():
    plan = _plan_or_skip()
    mp = next(z for z in plan.pace_zones if z.type == "mp")
    assert parse_hr_band(mp.pace, mp.hr_zone) is not None


# ---------------- Long runs with an MP finish ----------------


def _long_laps(steps=False):
    def lap(i, sec, hr, step):
        return {"lapIndex": i, "distance": 1000.0, "duration": sec, "averageHR": hr,
                "maxHR": hr + 4, "averageSpeed": 1000 / sec,
                "wktStepIndex": step if steps else None, "intensityType": "ACTIVE"}
    easy = [lap(i, 410, 140 + i // 4, 0) for i in range(1, 17)]   # 16 km @ 6:50, HR 140-144
    mp = [lap(16 + i, 365, 157 + i // 3, 1) for i in range(1, 5)]  # 4 km @ 6:05, HR 157-158
    return easy + mp


def test_split_finish_by_distance_from_the_end():
    sp = split_finish(json.dumps(_long_laps()), 4)
    assert len(sp["easy"]) == 16 and len(sp["finish"]) == 4
    assert "last 4 km" in sp["source"]


def test_split_finish_prefers_the_workout_step():
    laps = _long_laps(steps=True)
    laps[-5]["wktStepIndex"] = 1  # the runner started the MP step a km early
    sp = split_finish(json.dumps(laps), 4)
    assert len(sp["finish"]) == 5 and "workout step" in sp["source"]


def test_split_finish_gives_up_on_a_short_run():
    assert split_finish(json.dumps(_long_laps()[-6:]), 4) is None
    assert split_finish(json.dumps(_long_laps()), 0) is None


def _long_prompt(tmp_path, laps, finish_pace="MP", finish=None):
    from test_training_plan import _base_plan, _dump

    raw = _base_plan()
    mp = next(z for z in raw["zones"] if z["type"] == "mp")
    mp.update(pace="6:05–6:10/km", hr="Low Zone 3, HR 155–160")
    raw["weeks"][0]["sat"] = {"type": "long", "km": 20, "finish": finish or {"km": 4, "pace": finish_pace}}
    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", raw)))
    db = Database(tmp_path / "q.db")
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-07 08:00:00", "distance_km": 20.0, "duration_seconds": 8020,
        "avg_pace_min_km": "6:41", "avg_hr": 145, "max_hr": 162,
        "splits_json": json.dumps(laps), "hr_zones_json": _ZONES,
    })
    db.close()
    return c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]


def test_long_run_with_mp_finish_is_judged_in_two_parts(tmp_path):
    prompt = _long_prompt(tmp_path, _long_laps())
    assert "LONG RUN FINISH:" in prompt
    assert "Easy part: 16.0 km @ 6:50/km" in prompt
    assert "Finish (last 4 km @ MP): 4.00 km" in prompt and "@ 6:05/km" in prompt
    assert "Finish against MP HR 155–160: avg 158 inside the band" in prompt
    assert "easy part only, the planned finish excluded" in prompt
    assert "Judge it in two parts" in prompt
    assert "including the planned faster finish" in prompt


def test_structured_long_run_with_mp_finish_is_not_read_as_a_workout(tmp_path):
    prompt = _long_prompt(tmp_path, _long_laps(steps=True))
    assert "WORKOUT STEPS" not in prompt and "warm-up" not in prompt.split("SPLITS:")[1][:2000]
    assert "From the watch's workout step" in prompt
    assert "Finish against MP HR 155–160" in prompt


def test_finish_at_a_set_pace_makes_no_band_claim(tmp_path):
    prompt = _long_prompt(tmp_path, _long_laps(), finish_pace="6:45/km")
    assert "LONG RUN FINISH:" in prompt and "Finish against MP" not in prompt


def test_plain_long_run_has_no_finish_section(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "long", "km": 8})
    assert "LONG RUN FINISH" not in prompt and "easy part only" not in prompt


def _split_laps(steps=False, step_no=(0, 1, 2, 3)):
    """13 km easy, then 3 km @ MP, 1 km easy, 3 km @ MP."""
    out = []
    for n, sec, hr, step in ((13, 410, 142, 0), (3, 365, 157, 1), (1, 430, 146, 2), (3, 367, 159, 3)):
        out += [{"distance": 1000.0, "duration": sec, "averageHR": hr, "maxHR": hr + 3,
                 "averageSpeed": 1000 / sec, "intensityType": "ACTIVE",
                 "wktStepIndex": step_no[step] if steps else None} for _ in range(n)]
    return out


def _split_prompt(tmp_path, laps):
    return _long_prompt(tmp_path, laps, finish={"km": 6, "pace": "MP", "blocks": 2, "easy": 1})


@pytest.mark.parametrize("steps", [False, True])
def test_split_finish_blocks_leave_out_the_easy_running(steps):
    sp = split_finish(json.dumps(_split_laps(steps)), 6, 2, 1)
    assert len(sp["easy"]) == 13 and [len(b) for b in sp["blocks"]] == [3, 3]
    assert {l["averageHR"] for l in sp["finish"]} == {157, 159}
    assert ("workout steps" if steps else "last 7 km") in sp["source"]


def test_split_finish_blocks_give_up_on_a_short_run():
    assert split_finish(json.dumps(_split_laps()[-9:]), 6, 2, 1) is None
    assert split_finish(json.dumps(_split_laps()[-5:]), 6, 2, 1) is None


@pytest.mark.parametrize("steps", [False, True])
def test_split_mp_blocks_are_judged_as_a_long_run_not_reps(tmp_path, steps):
    prompt = _split_prompt(tmp_path, _split_laps(steps))
    assert "WORKOUT STEPS" not in prompt
    assert "Easy part: 13.0 km @ 6:50/km" in prompt
    assert "Finish (last 7 km: 2 × 3 km @ MP, 1 km easy between): 6.00 km" in prompt
    assert "Finish against MP HR 155–160: avg 158 inside the band" in prompt
    assert "Block 1: 3.00 km @ 6:05/km, HR 157" in prompt and "Block 2: 3.00 km @ 6:07/km, HR 159" in prompt
    assert "easy part only, the planned finish excluded" in prompt
    assert "Judge it in two parts" in prompt


# ---------------- Strides add-ons ----------------
#
# Nov 24: a 7 km easy run, then "+ 4–6 × 20 s strides after" recorded as a second
# 1.1 km activity. It was analysed as a stopped 7 km ("the file is unreliable,
# tell me why") and counted as a third easy run in the trend.


def _slap(dist, dur, itype, hr=140, mx=150):
    return {"distance": dist, "duration": dur, "averageHR": hr, "maxHR": mx,
            "averageSpeed": dist / dur, "intensityType": itype, "wktStepIndex": None}


_STRIDE_LAPS = [
    _slap(146, 61, "WARMUP"),
    _slap(77, 21, "ACTIVE", 150, 160), _slap(96, 40, "REST"),
    _slap(95, 20, "ACTIVE", 155, 165), _slap(97, 41, "REST"),
    _slap(84, 23, "ACTIVE", 158, 166), _slap(98, 41, "REST"),
    _slap(76, 21, "ACTIVE", 156, 166), _slap(97, 40, "REST"),
    _slap(72, 21, "ACTIVE", 157, 166), _slap(173, 77, "REST"),
]
_STRIDE_SPLITS = json.dumps({"lapDTOs": _STRIDE_LAPS})


def test_detect_strides_finds_the_efforts_and_walkbacks():
    det = detect_strides(_STRIDE_SPLITS)
    assert len(det["strides"]) == 5
    assert [round(s["duration_s"]) for s in det["strides"]] == [21, 20, 23, 21, 21]
    assert len(det["rests"]) == 5


def test_detect_strides_ignores_ordinary_runs_and_real_intervals():
    km_laps = [_slap(1000, 380, "INTERVAL")] * 7
    assert detect_strides(json.dumps({"lapDTOs": km_laps})) is None
    reps = [_slap(400, 100, "ACTIVE"), _slap(200, 90, "REST")] * 4   # 100 s reps
    assert detect_strides(json.dumps({"lapDTOs": reps})) is None
    assert detect_strides("[]") is None and detect_strides(None) is None


def test_detect_strides_needs_enough_efforts_and_rests():
    assert detect_strides(json.dumps([_slap(77, 21, "ACTIVE"), _slap(96, 40, "REST"),
                                      _slap(95, 20, "ACTIVE")])) is None
    no_rests = [_slap(77, 21, "ACTIVE")] * 4
    assert detect_strides(json.dumps(no_rests)) is None


def test_detect_strides_leaves_structured_workouts_alone():
    assert detect_strides(json.dumps({"lapDTOs": _TEMPO_LAPS})) is None


def test_format_strides_lists_each_effort_and_the_main_run():
    text = format_strides(detect_strides(_STRIDE_SPLITS),
                          {"distance_km": 7.0, "avg_pace_min_km": "6:27", "avg_hr": 139})
    assert "5 stride(s)" in text and "Stride 1: 21 s, 77 m" in text and "Stride 5" in text
    assert "7.00 km at 6:27/km" in text
    assert "Walk-backs between: 40–77 s" in text


def test_easy_run_trend_skips_the_strides_addon(tmp_path):
    from test_training_plan import _base_plan, _dump

    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", _base_plan())))

    def run(day, km, splits="[]"):
        hour = 7 if km > 5 else 8   # the add-on follows the main run
        return {"start_time": f"2026-03-{day:02d} {hour:02d}:00:00", "distance_km": km,
                "avg_pace_min_km": "6:30", "avg_hr": 145, "splits_json": splits}

    # Only Tuesday (Mar 3) is an easy day in the fixture week, so two easy runs
    # are two activities that day: the 7 km run and the strides add-on. Without
    # the add-on there is one easy run — and with it counted there would be two.
    runs = [run(3, 7.0), run(3, 1.1, _STRIDE_SPLITS)]
    assert compute_easy_run_trend(plan, list(reversed(runs))) is None
    # Control: the same shape without the strides laps IS two easy runs.
    runs = [run(3, 7.0), run(3, 1.1)]
    trend = compute_easy_run_trend(plan, list(reversed(runs)))
    assert [r["distance_km"] for r in trend["runs"]] == [7.0, 1.1]


def _strides_prompt(tmp_path):
    from test_training_plan import _base_plan, _dump

    raw = _base_plan()
    raw["weeks"][0]["tue"] = {"type": "easy", "km": 7, "note": "+ 4–6 × 20 s strides after"}
    plan = TrainingPlan(str(_dump(tmp_path / "p.yaml", raw)))
    db = Database(tmp_path / "q.db")
    db.conn.execute(
        "INSERT INTO activities (activity_id, start_time, activity_type, distance_km, "
        "duration_seconds, avg_pace_min_km, avg_hr) VALUES (1, '2026-03-03 07:12:00', "
        "'running', 7.0, 2700, '6:27', 139)")
    db.conn.commit()
    c = Coach(api_key="test-key", plan=plan, db=db)
    c.client = MagicMock()
    _wire_stream(c.client, _response([_block("text", "ok")]))
    c.analyze_run({
        "start_time": "2026-03-03 07:58:00", "distance_km": 1.1, "duration_seconds": 406,
        "avg_pace_min_km": "6:46", "avg_hr": 152, "max_hr": 166,
        "splits_json": _STRIDE_SPLITS, "hr_zones_json": _ZONES,
    })
    db.close()
    return c.client.messages.stream.call_args.kwargs["messages"][-1]["content"]


def test_strides_prompt_judges_strides_not_a_short_run(tmp_path):
    prompt = _strides_prompt(tmp_path)
    assert "STRIDES:" in prompt and "5 stride(s)" in prompt
    assert "SPLITS:" not in prompt and "WORKOUT STEPS" not in prompt
    assert "strides add-on" in prompt
    assert "Main run earlier today" in prompt and "7.00 km at 6:27/km" in prompt
    assert "Never call it a stopped, short, mis-recorded" in prompt
    assert "Not applicable — strides add-on" in prompt
    assert "+ 4–6 × 20 s strides after" in prompt     # the day's prescription still shown


def test_main_easy_run_prompt_has_no_strides_handling(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "easy", "km": 8})
    assert "STRIDES:" not in prompt and "Never call it a stopped" not in prompt


# ---------------- Review shape: lean by default ----------------
#
# Reviews ran 2,250–2,900 chars with 8–10 sections, restated the same ACR flag
# on every run, and had a mandatory "Watch" that forced a criticism even on a
# good run. The shape is now tiered; a standing load flag is only raised when it
# appears or grows.


def _load_db(tmp_path, loads: dict[str, float]):
    db = Database(tmp_path / "load.db")
    for i, (day, load) in enumerate(sorted(loads.items())):
        db.conn.execute(
            "INSERT INTO activities (activity_id, start_time, activity_type, distance_km, "
            "duration_seconds, training_load) VALUES (?, ?, 'running', 8, 2800, ?)",
            (i + 1, f"{day} 07:00:00", load))
    db.conn.commit()
    return db


# Daily load of 10 from Jan 20 fills the 28-day chronic window: ACR ≈ 1.1.
_BASE = {(date(2026, 1, 20) + __import__("datetime").timedelta(days=i)).isoformat(): 10
         for i in range(38)}  # through Feb 26


def test_load_flag_is_none_when_acr_is_in_range(tmp_path):
    db = _load_db(tmp_path, {**_BASE, "2026-02-27": 10})
    assert load_flag_status(db, date(2026, 2, 27)) is None
    assert "none" in format_load_flag(None)


def test_load_flag_is_new_when_acr_crosses_since_the_last_run(tmp_path):
    db = _load_db(tmp_path, {**_BASE, "2026-02-27": 400})
    flag = load_flag_status(db, date(2026, 2, 27))
    assert flag["status"] == "NEW"
    assert flag["prev_date"] == "2026-02-26"
    assert "NEW" in format_load_flag(flag)


def test_load_flag_is_ongoing_when_already_high_and_not_rising(tmp_path):
    db = _load_db(tmp_path, {**_BASE, "2026-02-25": 400, "2026-02-27": 10})
    flag = load_flag_status(db, date(2026, 2, 27))
    assert flag["status"] == "ONGOING", flag
    assert "do not repeat it" in format_load_flag(flag)


def test_load_flag_is_worsening_when_it_climbs_further(tmp_path):
    db = _load_db(tmp_path, {**_BASE, "2026-02-26": 300, "2026-02-27": 300})
    flag = load_flag_status(db, date(2026, 2, 27))
    assert flag["status"] == "WORSENING", flag
    assert flag["ratio"] - flag["prev_ratio"] >= 0.15


def test_load_flag_without_a_previous_run_counts_as_new(tmp_path):
    db = _load_db(tmp_path, {"2026-02-01": 50, "2026-02-27": 400})
    flag = load_flag_status(db, date(2026, 2, 27))
    assert flag["status"] == "NEW" and flag["prev_ratio"] is None


def test_review_prompt_is_tiered_with_no_mandatory_criticism(tmp_path):
    prompt = _analyze_prompt(tmp_path, {"type": "easy", "km": 8})
    for header in ("🎯 **Verdict** [always]", "💪 **What worked** [always]",
                   "🔧 **One thing** [only if", "🚩 **Heads-up** [only if",
                   "⏭️ **Next Up** [always]"):
        assert header in prompt
    assert "👀 **Watch**" not in prompt                  # the forced criticism
    assert "📋 **Prescribed vs Actual**" not in prompt
    assert "🔋 **Recovery & Load** [always]" not in prompt
    assert "ON PLAN ≤ 600 characters" in prompt
    assert "never hunt for something to say" in prompt
    assert "Load flag:" in prompt
    # Domain rules survive the reshape
    assert "TIME IN ZONE" in prompt
    assert "never a per-day" in prompt


# ---------------- Output checks used by scripts/eval_reviews.py ----------------

from scripts.eval_reviews import check_review, headers  # noqa: E402

_GOOD = ("🎯 **Verdict**\n\nEasy 8 km, properly easy.\n\n"
         "💪 **What worked**\n\nYou held the cap on the climbs.\n\n"
         "⏭️ **Next Up**\n\nSunday 16 km long run.")


def test_check_review_passes_a_short_on_plan_review():
    assert headers(_GOOD) == ["Verdict", "What worked", "Next Up"]
    assert check_review(_GOOD) == []


def test_check_review_flags_old_style_sections_and_missing_ones():
    text = _GOOD.replace("💪 **What worked**", "👀 **Watch**")
    problems = check_review(text)
    assert "unexpected section 'Watch'" in problems
    assert "missing section 'What worked'" in problems


def test_check_review_flags_length_by_tier():
    padded = _GOOD + "\n\n" + "x" * 700
    assert any("over the 600 limit" in p for p in check_review(padded))
    with_fix = padded.replace("⏭️", "🔧 **One thing**\n\nTry it.\n\n⏭️")
    assert not any("limit" in p for p in check_review(with_fix))   # 1,100 allowed


def test_check_review_flags_commanding_language_and_double_corrections():
    text = _GOOD.replace("You held", "You should hold") + "\n\n🔧 **One thing**\n\na\n\n🔧 **One thing**\n\nb"
    problems = check_review(text)
    assert "commanding language: you should" in problems
    assert "more than one 'One thing' section" in problems


def test_check_review_allows_a_predictive_should():
    text = _GOOD.replace("properly easy.", "the rest of the run should stay in Z2.")
    assert check_review(text) == []
    assert check_review(_GOOD.replace("You held", "You must hold"))[0].startswith("commanding")
