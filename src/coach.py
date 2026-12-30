import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

import anthropic

from .config import MAX_HR, RUNNER_TIMEZONE, RUNNER_TZ
from .db import Database
from .time_utils import format_utc_offset
from .training_plan import ResolvedRun, TrainingPlan, TrainingWeek

log = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-6"


def _extract_text(response) -> str:
    """Return the first text block's content. Raises with diagnostics if none.

    With adaptive thinking, the model may emit only thinking blocks if
    max_tokens is exhausted before it gets to the text response — in which
    case `next(...)` would raise StopIteration with an empty str(). This
    helper surfaces stop_reason and block types so failures are debuggable.
    """
    stop_reason = getattr(response, "stop_reason", "?")
    if stop_reason == "refusal":
        # Any text before a mid-stream decline is a fragment, not a reply.
        details = getattr(response, "stop_details", None)
        raise RuntimeError(
            f"Model declined the request (category={getattr(details, 'category', None)}, "
            f"explanation={getattr(details, 'explanation', None)!r})"
        )
    for block in response.content:
        if getattr(block, "type", None) == "text":
            return block.text
    block_types = [getattr(b, "type", "?") for b in response.content]
    usage = getattr(response, "usage", "?")
    raise RuntimeError(
        f"No text block in Anthropic response (stop_reason={stop_reason}, "
        f"blocks={block_types}, usage={usage}). "
        f"Likely cause: max_tokens hit during thinking — increase max_tokens."
    )


def _stream_message(client, **kwargs):
    """Create a message via streaming and return the final Message.

    Adaptive thinking can run for well over a minute before any output bytes
    arrive. A non-streaming request sits idle that whole time and an upstream
    proxy closes the connection, surfacing as APIConnectionError ("Server
    disconnected without sending a response") — which is exactly how the
    2026-06-04 per-run analysis failed. Streaming keeps the connection alive
    with incremental events. The final Message has the same shape as
    messages.create returns, so _extract_text works on it unchanged.
    """
    with client.messages.stream(**kwargs) as stream:
        return stream.get_final_message()


def runner_local_now(db: Database, within_days: int = 14) -> datetime:
    """Current wall-clock time in the runner's resolved timezone.

    Same priority as resolve_runner_today (latest activity's UTC offset, then
    RUNNER_TIMEZONE, then UTC) but keeps the time of day, which the delivery
    gates gate on.
    """
    offset = db.get_latest_tz_offset_minutes(within_days=within_days)
    tz = timezone(timedelta(minutes=offset)) if offset is not None else RUNNER_TZ
    return datetime.now(tz)


def resolve_runner_today(db: Database, within_days: int = 14) -> tuple[date, str]:
    """Return (today, source_label) for the runner's current timezone.

    Priority:
      1. Most recent activity's UTC offset (within `within_days`) — auto-tracks
         travel without the user having to update env.
      2. RUNNER_TIMEZONE env var — fallback for new installs or long gaps
         between runs.
      3. UTC — last resort if neither signal is available.

    source_label is for the system prompt so the model sees what 'today'
    is based on and we can spot when a stale offset is leaking in.
    """
    offset = db.get_latest_tz_offset_minutes(within_days=within_days)
    if offset is not None:
        tz = timezone(timedelta(minutes=offset))
        today = datetime.now(tz).date()
        return today, f"UTC{format_utc_offset(offset)} (auto-derived from latest run)"
    today = datetime.now(RUNNER_TZ).date()
    if RUNNER_TIMEZONE == "UTC":
        return today, "UTC (no recent run, RUNNER_TIMEZONE unset)"
    return today, f"{RUNNER_TIMEZONE} (from RUNNER_TIMEZONE env var)"


def format_training_status(ts: dict | None) -> str:
    """One-line training-status summary, omitting fields Garmin didn't supply.

    Only includes what's actually present. The previous inline version used
    `ts.get(k, 'N/A')`, whose default never fires when the key exists holding
    None — so a missing recovery time rendered as the literal "Recovery: Noneh".
    Recovery time in particular has no source in any Garmin payload we fetch, so
    it is normally absent rather than an error.
    """
    if not ts:
        return "Not available"
    parts: list[str] = []
    if ts.get("training_load_7d") is not None:
        parts.append(f"7-day load: {ts['training_load_7d']:g}")
    if ts.get("recovery_time_hours") is not None:
        parts.append(f"Recovery: {ts['recovery_time_hours']}h")
    if ts.get("vo2max") is not None:
        parts.append(f"VO2max: {ts['vo2max']:g}")
    if ts.get("training_status_label"):
        parts.append(f"Status: {ts['training_status_label']}")
    return " | ".join(parts) if parts else "Not available"


def format_lactate_threshold(ts: dict | None, today: date | None = None) -> str:
    """LT block for the system prompt, with a staleness warning.

    Garmin only re-estimates LT during a hard sustained effort, so on a plan
    with no speedwork the figure can be months old and describe a different
    athlete. Presenting that as current would be worse than omitting it, so the
    age is always stated once it's beyond a couple of months.
    """
    if not ts or not (ts.get("lt_pace_min_km") or ts.get("lt_hr")):
        return ""
    lt_pace = ts.get("lt_pace_min_km")
    pace_str = (
        f"{int(lt_pace)}:{int(round((lt_pace - int(lt_pace)) * 60)):02d}/km"
        if lt_pace else "N/A"
    )
    line = f"\nLACTATE THRESHOLD (Garmin estimate): pace {pace_str}, HR {ts.get('lt_hr')} bpm"
    lt_date = ts.get("lt_date")
    if lt_date:
        line += f", measured {lt_date}"
        if today:
            try:
                age_days = (today - date.fromisoformat(str(lt_date)[:10])).days
            except ValueError:
                age_days = None
            if age_days is not None and age_days > 60:
                line += (
                    f" — ⚠️ {age_days} days old, predates the current training block; "
                    f"treat as a stale reference, not today's fitness"
                )
    return line + "\n"


def resolve_z2_bounds(db: Database, plan: TrainingPlan) -> tuple[int, int, str] | None:
    """Return (low_bpm, high_bpm, provenance) for Zone 2, best source first.

    1. Garmin's configured zones: zone2Floor..zone3Floor-1. Authoritative,
       because Garmin's per-activity zone buckets — which
       compute_zone_distribution prefers over any band we compute — are derived
       from exactly these numbers. Quoting anything else contradicts the
       time-in-zone percentages we report alongside it.
    2. The Pace Guide's stated percentages applied to MAX_HR (220−age). Last
       resort: 220−age read 190 where Garmin has 199, which put the band 5 bpm
       low and is what made correctly-easy runs look too hard.

    The provenance string goes into the prompt so a stale or missing fetch is
    visible rather than silently changing the coaching.
    """
    zones = db.get_latest_hr_zones()
    if zones and zones.get("zone2_floor") and zones.get("zone3_floor"):
        low = int(zones["zone2_floor"])
        high = int(zones["zone3_floor"]) - 1
        method = zones.get("training_method") or "unknown method"
        max_hr = zones.get("max_hr")
        rhr = zones.get("resting_hr")
        return low, high, (
            f"Garmin-configured zones ({method}, max HR {max_hr}, RHR {rhr}, "
            f"snapshot {zones.get('fetched_date')})"
        )

    latest = db.get_latest_wellness()
    rhr = latest.get("rhr") if latest else None
    bounds = plan.get_z2_bounds(MAX_HR, rhr)
    if not bounds:
        return None
    basis = f"RHR {rhr}" if rhr else "RHR unavailable"
    return bounds[0], bounds[1], (
        f"⚠️ fallback estimate — plan percentages on max HR {MAX_HR} (220−age), {basis}; "
        f"Garmin's configured zones unavailable, so this band may be several bpm off"
    )


def format_pace(speed_mps: float) -> str:
    """Convert m/s to min:sec/km."""
    if not speed_mps or speed_mps <= 0:
        return "N/A"
    secs_per_km = 1000 / speed_mps
    mins = int(secs_per_km // 60)
    secs = int(secs_per_km % 60)
    return f"{mins}:{secs:02d}"


def format_duration(seconds: float) -> str:
    """Convert seconds to H:MM:SS or MM:SS."""
    if not seconds:
        return "N/A"
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_splits(splits_data) -> str:
    """Format per-km splits for the prompt."""
    split_list = _splits_list(splits_data)
    lines = []
    for i, split in enumerate(split_list):
        if isinstance(split, dict):
            avg_hr = split.get("averageHR", "")
            pace = format_pace(split.get("averageSpeed", 0))
            hr_str = f" | HR {avg_hr}" if avg_hr else ""
            lines.append(f"  Km {i+1}: {pace}/km{hr_str}")
    return "\n".join(lines) if lines else "No split data available"


def format_recent_activities(activities: list[dict]) -> str:
    """Format recent activities for context."""
    if not activities:
        return "No recent activities"
    lines = []
    for a in activities[:5]:
        lines.append(
            f"  {a.get('start_time', '?')}: "
            f"{a.get('distance_km', 0):.1f}km in {format_duration(a.get('duration_seconds', 0))} "
            f"({a.get('avg_pace_min_km', 'N/A')}/km) | HR {a.get('avg_hr', 'N/A')}"
        )
    return "\n".join(lines)


# A final "lap" under this many metres isn't a real partial kilometre — it's
# the residual Garmin flushes as a lap when the watch is stopped a few
# seconds after the run itself has actually finished. Left in, its near-zero
# distance over a couple of seconds computes to a wild pace (observed: 7.89 m
# in 1.98 s -> 4:11/km on an easy run averaging 6:00/km) that reads as a real
# surge or GPS anomaly to anyone — or anything — looking at the splits; in
# compute_hr_drift it also gets the same unweighted averaging as a full
# ~5-6 minute split despite representing a couple of seconds of standing
# around. A genuine partial final km (total distance not a whole number of
# km) is real data and stays — only a stop-button artifact this small drops.
_RESIDUAL_SPLIT_MAX_M = 100


def _drop_watch_stop_residual(splits: list[dict]) -> list[dict]:
    """Strip a trailing split under _RESIDUAL_SPLIT_MAX_M metres, if any.

    Only trims when the last split actually carries a "distance" field —
    some callers (compute_zone_distribution's HR-only fallback) pass splits
    with no distance at all, and a missing value must never be read as 0.
    """
    if not splits or not isinstance(splits[-1], dict):
        return splits
    last_distance = splits[-1].get("distance")
    if last_distance is not None and last_distance < _RESIDUAL_SPLIT_MAX_M:
        return splits[:-1]
    return splits


def _splits_list(splits_data) -> list[dict]:
    """Normalize splits_json (str or dict or list) into a flat list of split
    dicts, with any trailing watch-stop residual lap dropped — see
    _drop_watch_stop_residual. Every caller (format_splits, compute_hr_drift,
    compute_zone_distribution's fallback) goes through here, so none of them
    need their own filtering."""
    if not splits_data:
        return []
    if isinstance(splits_data, str):
        try:
            splits_data = json.loads(splits_data)
        except (json.JSONDecodeError, TypeError):
            return []
    if isinstance(splits_data, dict):
        return _drop_watch_stop_residual(splits_data.get("lapDTOs", splits_data.get("splitDTOs", [])))
    if isinstance(splits_data, list):
        return _drop_watch_stop_residual(splits_data)
    return []


def compute_hr_drift(splits_data) -> dict | None:
    """Compute HR / pace decoupling between first and second halves of a run.

    Returns dict with first/second-half avg pace + HR and a decoupling % where:
        decoupling = ((HR2/Pace2) - (HR1/Pace1)) / (HR1/Pace1) * 100
    A positive % means HR rose faster than pace fell — typical aerobic-decoupling signal.
    Returns None if splits are too short to halve meaningfully.
    """
    splits = _splits_list(splits_data)
    splits = [s for s in splits if isinstance(s, dict) and s.get("averageHR") and s.get("averageSpeed")]
    if len(splits) < 4:  # need at least 2 per half for stability
        return None

    mid = len(splits) // 2
    first, second = splits[:mid], splits[mid:]

    def avg(items, key):
        vals = [it.get(key) for it in items if it.get(key)]
        return sum(vals) / len(vals) if vals else None

    hr1, hr2 = avg(first, "averageHR"), avg(second, "averageHR")
    spd1, spd2 = avg(first, "averageSpeed"), avg(second, "averageSpeed")
    if not all([hr1, hr2, spd1, spd2]):
        return None

    # Pace = 1/speed; "HR per unit pace" = HR * speed (since faster speed = lower pace)
    # We compute beats-per-meter: HR / speed → smaller number = more efficient
    bpm_per_speed_1 = hr1 / spd1
    bpm_per_speed_2 = hr2 / spd2
    decoupling_pct = (bpm_per_speed_2 - bpm_per_speed_1) / bpm_per_speed_1 * 100

    return {
        "first_half_pace": format_pace(spd1),
        "second_half_pace": format_pace(spd2),
        "first_half_hr": round(hr1),
        "second_half_hr": round(hr2),
        "decoupling_pct": round(decoupling_pct, 1),
    }


# ---------------------------------------------------------------------------
# Structured workouts
#
# A run started from a Garmin workout (e.g. "2-(2x8min)-2") tags every lap with
# the workout step it belongs to (`wktStepIndex`) and an `intensityType`. The
# laps are NOT kilometres: a rep is split at each km mark, so an 8-minute rep is
# a 1000 m lap plus a 523 m one, and the 3-minute recovery is a lap of its own.
# Fed through as "Km 1…Km 10" the model sees noise — a "surge pattern", "no
# warm-up" — in a session that was run exactly as written. Group the laps back
# into their steps instead.
# ---------------------------------------------------------------------------

_HR_BAND_RE = re.compile(r"HR\s*(\d{2,3})\s*[–—-]\s*(\d{2,3})")


def parse_hr_band(*texts: str | None) -> tuple[int, int] | None:
    """First "HR 158–168" style band found in the given texts, else None."""
    for text in texts:
        m = _HR_BAND_RE.search(text or "")
        if m and int(m.group(1)) < int(m.group(2)):
            return int(m.group(1)), int(m.group(2))
    return None


def _group_phase(laps: list[dict]) -> dict:
    dist = sum(l.get("distance") or 0 for l in laps)
    dur = sum(l.get("duration") or 0 for l in laps)
    hr_laps = [l for l in laps if l.get("averageHR") and l.get("duration")]
    hr_secs = sum(l["duration"] for l in hr_laps)
    return {
        "distance_m": dist,
        "duration_s": dur,
        "speed": dist / dur if dur else 0,
        "avg_hr": round(sum(l["averageHR"] * l["duration"] for l in hr_laps) / hr_secs) if hr_secs else None,
        "max_hr": round(max((l["maxHR"] for l in laps if l.get("maxHR")), default=0)) or None,
    }


# Warm-up pickups are 20 s; anything longer than this could be a real rep.
_PICKUP_MAX_S = 45


def _mark_pickups(groups: list[dict]) -> None:
    """Relabel warm-up pickups, and the jogs after them, so they aren't counted as reps.

    Interval workouts open with "3 × 20 s relaxed pickups", which Garmin records as
    ACTIVE steps just like the reps. A pickup step is one whose every effort is short
    and which comes before the first longer rep. If every effort is short, they are
    the session itself (strides), so nothing is relabelled.
    """
    def secs(g: dict) -> float:
        return sum(l.get("duration") or 0 for l in g["laps"])

    work = [i for i, g in enumerate(groups) if g["role"] == "work"]
    long_steps = {groups[i]["step"] for i in work if secs(groups[i]) > _PICKUP_MAX_S}
    first_rep = next((i for i in work if groups[i]["step"] in long_steps), None)
    if first_rep is None:
        return
    pickups = [i for i in work if i < first_rep]
    if not pickups:
        return
    for i in range(pickups[0], first_rep):
        role = groups[i]["role"]
        groups[i]["role"] = {"work": "pickup", "recovery": "pickup_recovery"}.get(role, role)


def segment_workout(splits_data) -> dict | None:
    """Regroup a structured workout's laps into warm-up / reps / recoveries / cool-down.

    Returns {"phases": [...], "reps": [...]} with each phase carrying `role`
    ("warmup" | "pickup" | "pickup_recovery" | "work" | "recovery" | "cooldown"),
    distance, duration, speed and HR — or None for an ordinary run, or a workout whose work reps can't be
    told apart from its warm-up and cool-down.
    """
    laps = [
        l for l in _splits_list(splits_data)
        if isinstance(l, dict) and l.get("wktStepIndex") is not None
    ]
    if not laps:
        return None

    groups: list[dict] = []
    for lap in laps:
        itype = (lap.get("intensityType") or "").upper()
        role = {"RECOVERY": "recovery", "REST": "recovery",
                "WARMUP": "warmup", "COOLDOWN": "cooldown"}.get(itype)
        step = lap["wktStepIndex"]
        if groups and groups[-1]["step"] == step and groups[-1]["role"] == role:
            groups[-1]["laps"].append(lap)
        else:
            groups.append({"step": step, "role": role, "laps": [lap]})

    # Garmin often leaves warm-up and cool-down as plain ACTIVE, so resolve the
    # unlabelled groups from the shape of the workout: the step that comes round
    # again is the work rep; what precedes the first rep is warm-up, what follows
    # the last is cool-down. With no repeats (a continuous tempo) fall back to
    # first / middle / last.
    active = [g for g in groups if g["role"] is None]
    steps = [g["step"] for g in active]
    repeated = {st for st in steps if steps.count(st) > 1}
    if repeated:
        work_idx = [i for i, g in enumerate(groups) if g["role"] is None and g["step"] in repeated]
        first, last = work_idx[0], work_idx[-1]
        for i, g in enumerate(groups):
            if g["role"] is None:
                g["role"] = "work" if g["step"] in repeated else ("warmup" if i < first else "cooldown" if i > last else "work")
    elif any(g["role"] in ("warmup", "cooldown") for g in groups):
        for g in active:
            g["role"] = "work"
    elif len(active) >= 3:
        for g in active[1:-1]:
            g["role"] = "work"
        active[0]["role"], active[-1]["role"] = "warmup", "cooldown"
    else:
        return None
    _mark_pickups(groups)

    phases = []
    for g in groups:
        phase = _group_phase(g["laps"])
        phase["role"] = g["role"]
        phases.append(phase)
    reps = [p for p in phases if p["role"] == "work"]
    return {"phases": phases, "reps": reps} if reps else None


def _mmss(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def format_workout_structure(seg: dict, hr_band: tuple[int, int] | None = None) -> str:
    """Per-step breakdown of a structured workout for the prompt.

    Reports each rep's own pace and HR, whether its AVERAGE HR sat inside the
    prescribed band (when there is one), and how the last rep compares with the
    first. Whole-run averages mean nothing here: they blend warm-up, recoveries
    and cool-down into the work.
    """
    labels = {"warmup": "Warm-up", "cooldown": "Cool-down"}
    counts = {"work": 0, "recovery": 0}
    lines = [
        "From the watch's own workout-step markers — these are the workout's steps "
        "(a rep can span two lap-splits), NOT per-km splits:"
    ]
    pickups = [p for p in seg["phases"] if p["role"] == "pickup"]
    for p in seg["phases"]:
        role = p["role"]
        if role in ("pickup", "pickup_recovery"):
            if p is pickups[0]:
                each = "/".join(f"{x['duration_s']:.0f}" for x in pickups)
                lines.append(
                    f"  Pickups: {len(pickups)} short accelerations ({each} s) with easy "
                    f"jogs — part of the warm-up, NOT reps; don't count or judge them as reps"
                )
            continue
        if role in counts:
            counts[role] += 1
            label = f"Rep {counts[role]}" if role == "work" else f"Recovery {counts[role]}"
        else:
            label = labels[role]
        hr = f"HR {p['avg_hr']} avg / {p['max_hr']} max" if p["avg_hr"] else "HR n/a"
        lines.append(
            f"  {label}: {p['distance_m'] / 1000:.2f} km in {_mmss(p['duration_s'])} "
            f"| {format_pace(p['speed'])}/km | {hr}"
        )

    reps = seg["reps"]
    work_secs = sum(r["duration_s"] for r in reps)
    lines.append(f"  Work total: {len(reps)} rep(s), {_mmss(work_secs)} of work")

    if hr_band:
        lo, hi = hr_band
        verdicts = []
        for i, r in enumerate(reps, 1):
            if not r["avg_hr"]:
                continue
            where = ("below the band" if r["avg_hr"] < lo
                     else "above the band" if r["avg_hr"] > hi else "inside the band")
            over = (f"; max {r['max_hr']} touched {r['max_hr'] - hi} over the {hi} ceiling"
                    if r["max_hr"] and r["max_hr"] > hi else "")
            verdicts.append(f"rep {i} avg {r['avg_hr']} {where}{over}")
        if verdicts:
            lines.append(f"  Against prescribed HR {lo}–{hi}: " + " | ".join(verdicts))

    first, last = reps[0], reps[-1]
    if len(reps) >= 2 and first["avg_hr"] and last["avg_hr"] and first["speed"] and last["speed"]:
        pace_delta = 1000 / last["speed"] - 1000 / first["speed"]
        eff = ((last["avg_hr"] / last["speed"]) / (first["avg_hr"] / first["speed"]) - 1) * 100
        lines.append(
            f"  Rep consistency: last rep {format_pace(last['speed'])}/km vs first "
            f"{format_pace(first['speed'])}/km ({pace_delta:+.0f} s/km), HR "
            f"{last['avg_hr'] - first['avg_hr']:+d} bpm, HR-per-speed {eff:+.1f}% "
            f"(positive = the last rep cost more)"
        )
    return "\n".join(lines)


def quality_session_guidance(
    workout_type: str | None, structured: bool, hr_band: tuple[int, int] | None,
    strides: bool = False,
) -> str:
    """Judging rules for a quality session or strides add-on; empty for an ordinary run."""
    rules: list[str] = []
    if strides:
        rules.append(
            "- This activity is the strides add-on, NOT the day's run. Never call it a "
            "stopped, short, mis-recorded or unreliable run, and never ask the runner to "
            "explain its distance. Don't compare its distance, average pace, HR zones or "
            "drift to the day's prescription — the main run has its own review."
        )
        rules.append(
            "- Judge only: how many strides against the prescribed count, whether each was "
            "about 20 s, whether they were smooth rather than sprinted (compare their pace "
            "with the plan's own description of strides), and whether the walk-backs were "
            "long enough for HR to come down. Keep it brief."
        )
    if structured:
        rules.append(
            "- The watch ran a structured workout and the WORKOUT STEPS section is its "
            "own record of it. Never describe the session as unstructured, never say "
            "there was no warm-up or cool-down when those steps are listed, and never "
            "call the lap-splits a \"surge pattern\". State whether the rep count and "
            "rep duration match the prescription."
        )
        rules.append(
            "- Whole-run averages, whole-run zone percentages and decoupling include the "
            "warm-up, recoveries and cool-down, so don't use them to judge the work. "
            "Judge each rep from its own line."
        )
        rules.append(
            "- Recoveries: check only that HR came down and the runner jogged rather than "
            "stood. Don't judge recovery pace."
        )
    if workout_type == "tempo":
        band = f"HR {hr_band[0]}–{hr_band[1]}" if hr_band else "the prescribed HR band"
        rules.append(
            f"- Tempo is run by HR, so pace is just the outcome. Judge each rep on its "
            f"AVERAGE HR against {band}. A rep pace faster than the runner's recent "
            f"runs is not a fault when its HR is in band — don't call it too fast, "
            f"uncontrolled or loose. A max HR a few bpm over the ceiling at the start of "
            f"a rep is HR lag/sensor noise, not a breach, unless the rep's average is "
            f"also above the band. Flag only: a rep average above the band, a rep average "
            f"well below it (undercooked), or a last rep that cost clearly more HR for "
            f"the same or less speed (fading)."
        )
        rules.append(
            "- Plan feel for tempo is \"comfortably hard\". Low RPE with reps in band "
            "means the band was sustainable — say that. It is not a control failure and "
            "not a reason to raise the band. RPE ≥7 on a tempo is the one that matters."
        )
    elif workout_type == "mp_tempo":
        band = f"HR {hr_band[0]}–{hr_band[1]}" if hr_band else "the MP HR band"
        where = ("each rep's line in WORKOUT STEPS" if structured
                 else "the km splits of the MP segment the note describes (not the warm-up "
                      "or cool-down km)")
        rules.append(
            f"- MP is run by HR, and the plan's MP pace is PROVISIONAL — these sessions "
            f"exist to calibrate it. Judge the MP segment from {where}: its AVERAGE HR "
            f"against {band}. Then report the pace that band actually gave. Slower than "
            f"the plan's MP with HR in band is information about the real MP, not a "
            f"failure. Faster with HR in band says MP may be conservative."
        )
        rules.append(
            "- Flag only: MP-segment HR averaging above the band (the provisional MP is "
            "too ambitious, or the runner chased pace), or HR climbing steadily through the "
            "segment for the same pace (not yet sustainable). A max a few bpm over the "
            "ceiling is noise. MP should feel controlled — RPE 5–6; RPE ≥7 matters."
        )
    elif workout_type == "intervals":
        rules.append(
            "- Intervals are run by effort, not HR (HR lags on short reps). Judge the "
            "reps on consistency — the last should match the first — and on RPE."
        )
    if not rules:
        return ""
    return "HOW TO JUDGE THIS SESSION:\n" + "\n".join(rules)


# ---------------------------------------------------------------------------
# Long runs with a closing MP segment
#
# "Long 22 km — last 4 km @ MP": the easy part is judged like any long run, the
# finish against the MP band. Whole-run drift and zone time would blend the two
# and call the planned MP km drift.


def split_finish(splits_data, finish_km: float, blocks: int = 1, easy_km: float = 0.0) -> dict | None:
    """Split a long run's laps into the easy part and the closing segment.

    Uses the watch's workout steps when the run was a two-step workout (the
    last step is the finish); otherwise takes laps from the end until they
    cover `finish_km`. Returns {"easy", "finish": [laps], "source"} or None.

    With `blocks` > 1 the finish is that many equal blocks with `easy_km` between
    them: "finish" holds only the blocks' laps, and "blocks" lists them one by one.
    """
    laps = [l for l in _splits_list(splits_data) if isinstance(l, dict) and l.get("distance")]
    if not laps or finish_km <= 0:
        return None
    steps = [l.get("wktStepIndex") for l in laps]
    if blocks > 1:
        return _split_finish_blocks(laps, steps, finish_km / blocks, blocks, easy_km)
    if None not in steps and len(set(steps)) >= 2:
        last = steps[-1]
        cut = next(i for i in range(len(laps)) if all(s == last for s in steps[i:]))
        source = "the watch's workout step"
    else:
        need, got, cut = finish_km * 1000 - 150, 0.0, len(laps)
        while cut > 0 and got < need:
            cut -= 1
            got += laps[cut]["distance"]
        source = f"the last {finish_km:g} km of laps"
    easy, finish = laps[:cut], laps[cut:]
    if len(easy) < 4 or not finish:
        return None
    return {"easy": easy, "finish": finish, "source": source}


def _split_finish_blocks(laps, steps, block_km: float, blocks: int, easy_km: float) -> dict | None:
    by_step: list[list[dict]] = []
    for i, lap in enumerate(laps):
        if i and steps[i] == steps[i - 1]:
            by_step[-1].append(lap)
        else:
            by_step.append([lap])
    if None not in steps and len(by_step) == 2 * blocks:
        easy, parts = by_step[0], by_step[1::2]
        source = "the watch's workout steps"
    else:
        parts, end = [], len(laps)
        for i in range(2 * blocks - 1):  # block, easy, block ... backwards from the end
            need, got, cut = (easy_km if i % 2 else block_km) * 1000 - 150, 0.0, end
            while cut > 0 and got < need:
                cut -= 1
                got += laps[cut]["distance"]
            if got < need:
                return None
            if i % 2 == 0:
                parts.insert(0, laps[cut:end])
            end = cut
        easy = laps[:end]
        source = f"the last {blocks * block_km + (blocks - 1) * easy_km:g} km of laps"
    if len(easy) < 4:
        return None
    return {"easy": easy, "finish": [l for p in parts for l in p], "source": source, "blocks": parts}


def format_finish(split: dict, finish_label: str, hr_band: tuple[int, int] | None) -> str:
    easy, fin = _group_phase(split["easy"]), _group_phase(split["finish"])
    lines = [
        f"From {split['source']}:",
        f"  Easy part: {easy['distance_m'] / 1000:.1f} km @ {format_pace(easy['speed'])}/km, "
        f"HR {easy['avg_hr']} avg / {easy['max_hr']} max",
        f"  Finish ({finish_label}): {fin['distance_m'] / 1000:.2f} km in {_mmss(fin['duration_s'])} "
        f"@ {format_pace(fin['speed'])}/km, HR {fin['avg_hr']} avg / {fin['max_hr']} max",
    ]
    if hr_band and fin["avg_hr"]:
        lo, hi = hr_band
        where = ("below the band" if fin["avg_hr"] < lo
                 else "above the band" if fin["avg_hr"] > hi else "inside the band")
        lines.append(f"  Finish against MP HR {lo}–{hi}: avg {fin['avg_hr']} {where}")
    for i, laps in enumerate(split.get("blocks", []), 1):
        b = _group_phase(laps)
        lines.append(f"  Block {i}: {b['distance_m'] / 1000:.2f} km @ {format_pace(b['speed'])}/km, "
                     f"HR {b['avg_hr']} avg / {b['max_hr']} max")
    if split.get("blocks"):
        lines.append("  The easy running between blocks is planned and left out of the finish figures.")
    per_km = [f"{format_pace(l['averageSpeed'])} @ {round(l['averageHR'])}"
              for l in split["finish"] if l.get("averageSpeed") and l.get("averageHR")
              and l["distance"] >= 500]
    if per_km:
        lines.append("  Finish laps (pace @ HR): " + " | ".join(per_km))
    return "\n".join(lines)


FINISH_GUIDANCE = (
    "HOW TO JUDGE THIS SESSION:\n"
    "- A long run with a planned faster finish. Judge it in two parts. The easy part "
    "like any long run: time in Z2 and the drift line (computed on the easy part "
    "only). The finish from the LONG RUN FINISH section: its average HR against the "
    "MP band, and the pace that band gave.\n"
    "- The whole-run zone percentages include the finish, so Z3 time roughly equal "
    "to the finish's duration is the plan working, not a control failure. Don't "
    "apply the ≥80% easy target to the whole run.\n"
    "- The MP pace is PROVISIONAL. Slower than it with HR in band is information "
    "about the real MP, not a failure; HR above the band on tired legs says the "
    "finish was too ambitious. Report the pace the band gave."
)


# ---------------------------------------------------------------------------
# Strides add-ons
#
# Easy days end with "4–6 × 20 s strides", which the runner records as a second,
# short watch activity (~1 km: a walk, then a few 20 s efforts with a walk back
# between). Judged as a run in its own right it looks like a stopped 7 km — and
# as a second "easy run" it pollutes the easy-run trend. Garmin marks the
# efforts ACTIVE and the walks REST, which is what gives it away.
# ---------------------------------------------------------------------------

_STRIDE_MIN_S = 8
_STRIDE_MAX_S = 45
_STRIDES_MAX_TOTAL_M = 3000
_STRIDES_MIN_COUNT = 3


def detect_strides(splits_data) -> dict | None:
    """The strides in a short add-on activity, or None if it isn't one.

    Needs ≥3 short ACTIVE laps with rest laps between, and a small total
    distance, so a normal run (1 km laps) or a real interval session (reps of
    minutes) can't match. Structured workouts are handled by segment_workout.
    """
    laps = [l for l in _splits_list(splits_data) if isinstance(l, dict)]
    if not laps or any(l.get("wktStepIndex") is not None for l in laps):
        return None
    if sum(l.get("distance") or 0 for l in laps) > _STRIDES_MAX_TOTAL_M:
        return None
    efforts = [
        l for l in laps
        if (l.get("intensityType") or "").upper() == "ACTIVE"
        and _STRIDE_MIN_S <= (l.get("duration") or 0) <= _STRIDE_MAX_S
        and (l.get("distance") or 0) > 0
    ]
    rests = [l for l in laps if (l.get("intensityType") or "").upper() in ("REST", "RECOVERY")]
    if len(efforts) < _STRIDES_MIN_COUNT or len(rests) < len(efforts) - 1:
        return None
    return {
        "strides": [
            {
                "duration_s": l["duration"],
                "distance_m": l["distance"],
                "speed": l["distance"] / l["duration"],
                "avg_hr": l.get("averageHR"),
                "max_hr": l.get("maxHR"),
            }
            for l in efforts
        ],
        "rests": [{"duration_s": l.get("duration") or 0, "avg_hr": l.get("averageHR")} for l in rests],
    }


def format_strides(det: dict, main_run: dict | None = None) -> str:
    """Per-stride lines (and the main run it followed) for the prompt."""
    lines = []
    if main_run:
        lines.append(
            f"Main run earlier today (judged in its own review): "
            f"{main_run.get('distance_km', 0):.2f} km at {main_run.get('avg_pace_min_km', 'N/A')}/km, "
            f"HR {main_run.get('avg_hr', 'N/A')}"
        )
    lines.append(
        f"{len(det['strides'])} stride(s), detected from the watch's ACTIVE/REST laps "
        f"(these are the efforts, not km splits):"
    )
    for i, st in enumerate(det["strides"], 1):
        hr = f" | HR {st['avg_hr']} avg / {st['max_hr']} max" if st.get("avg_hr") else ""
        lines.append(
            f"  Stride {i}: {st['duration_s']:.0f} s, {st['distance_m']:.0f} m "
            f"| {format_pace(st['speed'])}/km{hr}"
        )
    rests = [r["duration_s"] for r in det["rests"] if r["duration_s"]]
    if rests:
        lines.append(f"  Walk-backs between: {min(rests):.0f}–{max(rests):.0f} s each")
    return "\n".join(lines)


def compute_zone_distribution(hr_zones_json, splits_data, z2_min: int, z2_max: int) -> dict | None:
    """Return % time in Z1 / Z2 / Z3+ and combined easy (Z1+Z2).

    For easy-run quality, "easy time" = Z1 + Z2 — Z1 (recovery) is *easier* than
    Z2, so counting only Z2 against an 80% target is wrong (it penalises runs
    that started slow). The breakdown also lets the model spot Z3+ creep on a
    run that was prescribed easy.

    Prefers Garmin's `get_activity_hr_in_timezones` payload (zone-bucketed seconds);
    falls back to per-km splits with average HR if zones aren't available.
    """
    # Path 1: Garmin's zone breakdown
    if hr_zones_json:
        try:
            zones = json.loads(hr_zones_json) if isinstance(hr_zones_json, str) else hr_zones_json
        except (json.JSONDecodeError, TypeError):
            zones = None
        if isinstance(zones, list) and zones:
            total = sum(z.get("secsInZone", 0) for z in zones if isinstance(z, dict))
            if total > 0:
                def secs_for(n: int) -> float:
                    return sum(
                        z.get("secsInZone", 0)
                        for z in zones
                        if isinstance(z, dict) and z.get("zoneNumber") == n
                    )
                z1 = secs_for(1)
                z2 = secs_for(2)
                z3plus = total - z1 - z2
                return {
                    "z1_pct": round(z1 / total * 100, 1),
                    "z2_pct": round(z2 / total * 100, 1),
                    "z3plus_pct": round(max(z3plus, 0) / total * 100, 1),
                    "easy_pct": round((z1 + z2) / total * 100, 1),
                    "source": "garmin_zones",
                }

    # Path 2: derive from per-km splits using absolute Z2 BPM bounds
    splits = _splits_list(splits_data)
    z1_secs = z2_secs = z3_secs = 0.0
    total = 0.0
    for s in splits:
        if not isinstance(s, dict):
            continue
        hr = s.get("averageHR")
        dur = s.get("duration") or 0
        if not hr or not dur:
            continue
        total += dur
        if hr < z2_min:
            z1_secs += dur
        elif hr <= z2_max:
            z2_secs += dur
        else:
            z3_secs += dur
    if total == 0:
        return None
    return {
        "z1_pct": round(z1_secs / total * 100, 1),
        "z2_pct": round(z2_secs / total * 100, 1),
        "z3plus_pct": round(z3_secs / total * 100, 1),
        "easy_pct": round((z1_secs + z2_secs) / total * 100, 1),
        "source": "splits_fallback",
    }


def compute_acr(db: Database, today: date) -> dict | None:
    """Acute:chronic load ratio. Acute = last 7 days, chronic = last 28 days.
    Returns None if there's no training-load data in the chronic window."""
    acute_start = (today - timedelta(days=7)).isoformat()
    chronic_start = (today - timedelta(days=28)).isoformat()
    end = (today + timedelta(days=1)).isoformat()  # exclusive upper bound

    acute = db.get_training_load_sum(acute_start, end)
    chronic = db.get_training_load_sum(chronic_start, end)
    if chronic <= 0:
        return None
    # Convert chronic total to a 7-day equivalent average for comparable units
    chronic_weekly = chronic / 4
    ratio = acute / chronic_weekly if chronic_weekly > 0 else None
    return {
        "acute_7d": round(acute, 1),
        "chronic_28d": round(chronic, 1),
        "ratio": round(ratio, 2) if ratio is not None else None,
    }


ACR_FLAG = 1.5
ACR_WORSENING_STEP = 0.15


def load_flag_status(db: Database, run_date: date) -> dict | None:
    """Whether the ACR flag on this run is NEW, WORSENING or ONGOING.

    Every review used to restate the same load flag, run after run, until it
    read as noise. This compares ACR now with ACR on the previous run's day so
    the review can raise a flag when it appears or grows and leave a standing
    one to the morning brief and weekly review. None when ACR is in range or
    there's no load history.
    """
    acr = compute_acr(db, run_date)
    if not acr or acr["ratio"] is None or acr["ratio"] <= ACR_FLAG:
        return None
    earlier = db.get_activities_for_range(
        (run_date - timedelta(days=14)).isoformat(), run_date.isoformat())
    prev_date = date.fromisoformat(earlier[-1]["start_time"][:10]) if earlier else None
    prev = compute_acr(db, prev_date) if prev_date else None
    prev_ratio = prev["ratio"] if prev else None
    if prev_ratio is None or prev_ratio <= ACR_FLAG:
        status = "NEW"
    elif acr["ratio"] - prev_ratio >= ACR_WORSENING_STEP:
        status = "WORSENING"
    else:
        status = "ONGOING"
    return {"status": status, "ratio": acr["ratio"], "prev_ratio": prev_ratio,
            "prev_date": prev_date.isoformat() if prev_date else None}


def format_load_flag(flag: dict | None) -> str:
    if flag is None:
        return "Load flag: none (ACR within range)"
    if flag["status"] == "NEW":
        return f"Load flag: NEW — ACR {flag['ratio']} has crossed {ACR_FLAG} since the last run"
    if flag["status"] == "WORSENING":
        return (f"Load flag: WORSENING — ACR {flag['ratio']}, up from {flag['prev_ratio']} "
                f"at the last run ({flag['prev_date']})")
    return (f"Load flag: ONGOING — ACR {flag['ratio']} vs {flag['prev_ratio']} at the last "
            f"run ({flag['prev_date']}); already raised, not worsening — do not repeat it")


def compute_mileage_delta(db: Database, today: date) -> dict:
    """Trailing-7-day km vs the 28-day weekly average. Returns absolute and % delta.

    This is the distance-based analogue of ACR and deliberately uses the *same*
    rolling windows as compute_acr (acute = trailing 7d, chronic = trailing 28d
    / 4). Mirroring the windows is the whole point: a calendar week-to-date vs
    full-prior-week comparison is biased low mid-week (only N of 7 days banked),
    which previously made volume read "down" while ACR read "up" — a contradiction
    that was a pure window artifact, not a real signal. With matched windows the
    two can only ever agree in direction. Calendar-week *plan progress* lives in
    compute_weekly_target, which is correctly Monday-anchored — don't conflate them.
    """
    acute_start = (today - timedelta(days=7)).isoformat()
    chronic_start = (today - timedelta(days=28)).isoformat()
    end = (today + timedelta(days=1)).isoformat()  # exclusive upper bound, matches compute_acr

    last_7d = db.get_distance_sum(acute_start, end)
    chronic_28d = db.get_distance_sum(chronic_start, end)
    prior_weekly_avg = chronic_28d / 4
    pct_delta = ((last_7d - prior_weekly_avg) / prior_weekly_avg * 100) if prior_weekly_avg > 0 else None
    return {
        "last_7d_km": round(last_7d, 1),
        "prior_4wk_avg_km": round(prior_weekly_avg, 1),
        "pct_delta": round(pct_delta, 1) if pct_delta is not None else None,
    }


def completed_run_dates(db: Database, week: TrainingWeek) -> set[date]:
    """Dates inside `week` that already hold a recorded activity."""
    acts = db.get_activities_for_range(
        week.start_date.isoformat(),
        (week.end_date + timedelta(days=1)).isoformat(),
    )
    out: set[date] = set()
    for a in acts:
        st = a.get("start_time") or ""
        try:
            out.add(date.fromisoformat(st[:10]))
        except ValueError:
            continue
    return out


# Sessions meant to spend time above Zone 2. The easy-run yardsticks (≥80% of
# time in Z1+Z2, low HR drift) don't apply to them.
QUALITY_TYPES = ("tempo", "intervals", "mp_tempo")


def fulfilled_slots(plan: TrainingPlan, db: Database, week: TrainingWeek) -> set[date]:
    """Prescribed-slot dates in `week` that some run actually satisfied.

    Each recorded activity is resolved through the plan's shift-tolerant
    matcher, so a Saturday long run done on Sunday marks *Saturday* fulfilled
    — and so does one done the following Monday, since a shift can cross into
    the next plan week. The activity search is padded by MAX_SHIFT_DAYS on
    each side of `week` to catch those, but only resolutions that land back
    inside `week` are returned — an activity padded in from a neighbouring
    week that resolves to its own slot there is left for that week to claim.
    """
    pad = timedelta(days=TrainingPlan.MAX_SHIFT_DAYS)
    acts = db.get_activities_for_range(
        (week.start_date - pad).isoformat(),
        (week.end_date + pad + timedelta(days=1)).isoformat(),
    )
    completed: set[date] = set()
    for a in acts:
        st = a.get("start_time") or ""
        try:
            completed.add(date.fromisoformat(st[:10]))
        except ValueError:
            continue
    out: set[date] = set()
    for d in sorted(completed):
        resolved = plan.resolve_run_for_date(d, completed - {d})
        if resolved and week.start_date <= resolved.prescribed_date <= week.end_date:
            out.add(resolved.prescribed_date)
    return out


def compute_adherence(plan: TrainingPlan, db: Database, today: date, lookback_runs: int = 10) -> dict:
    """How many of the last `lookback_runs` prescribed runs did the runner actually complete?

    Walks backwards from yesterday over plan-prescribed run days (Tue/Thu/Sat),
    skipping rest/cross-training days. A slot counts as completed when there's
    an activity on its own date, or when a run on a nearby rest day in the same
    plan week resolved to it — moving Saturday's long run to Sunday is a shifted
    run, not a missed one. Returns counts and missed dates.
    """
    completed = 0
    missed_dates: list[str] = []
    seen = 0
    cursor = today - timedelta(days=1)
    safety_limit = lookback_runs * 7  # avoid infinite walk if plan is empty
    fulfilled_by_week: dict[int, set[date]] = {}
    while seen < lookback_runs and safety_limit > 0:
        prescribed = plan.get_prescribed_run(cursor)
        if prescribed and prescribed.workout_type != "rest":
            seen += 1
            week = plan.get_week_for_date(cursor)
            if week is None:
                fulfilled: set[date] = set()
            else:
                if week.week_number not in fulfilled_by_week:
                    fulfilled_by_week[week.week_number] = fulfilled_slots(plan, db, week)
                fulfilled = fulfilled_by_week[week.week_number]
            if cursor in fulfilled:
                completed += 1
            else:
                missed_dates.append(cursor.isoformat())
        cursor -= timedelta(days=1)
        safety_limit -= 1
    return {"completed": completed, "total": seen, "missed_dates": missed_dates}


def compute_easy_run_trend(plan: TrainingPlan, recent_runs: list[dict], n: int = 4) -> dict | None:
    """Compare the most recent N easy-prescribed runs on the metrics that matter for fitness.

    For each recent run, look up what was prescribed that day. If it was "easy", include it.
    Trend signals (lower=fitter for HR-at-pace; lower=better aerobic for drift):
      - avg pace
      - avg HR
      - avg HR/pace ratio (HR per m/s — proxy for "HR at this pace"; declining = fitter)
      - avg HR drift %
    Returns None if fewer than 2 easy runs are available (no trend without 2+).
    """
    easy_runs: list[dict] = []
    for run in recent_runs:
        st = run.get("start_time", "")
        if not st:
            continue
        try:
            d = date.fromisoformat(st[:10])
        except ValueError:
            continue
        if detect_strides(run.get("splits_json")):
            continue  # an add-on after the easy run, not an easy run of its own
        prescribed = plan.get_prescribed_run(d)
        if prescribed and prescribed.workout_type == "easy":
            easy_runs.append(run)
        if len(easy_runs) >= n:
            break

    if len(easy_runs) < 2:
        return None

    # Order chronologically (oldest first)
    easy_runs = sorted(easy_runs, key=lambda r: r.get("start_time", ""))

    rows: list[dict] = []
    for r in easy_runs:
        avg_hr = r.get("avg_hr") or 0
        # avg_pace_min_km is stored as "M:SS" string; convert to seconds for the ratio
        pace_str = r.get("avg_pace_min_km") or ""
        pace_secs: float | None = None
        if isinstance(pace_str, str) and ":" in pace_str:
            try:
                m, s = pace_str.split(":")
                pace_secs = int(m) * 60 + int(s)
            except ValueError:
                pace_secs = None
        speed_mps = (1000 / pace_secs) if pace_secs else None
        hr_per_speed = (avg_hr / speed_mps) if (avg_hr and speed_mps) else None
        drift = compute_hr_drift(r.get("splits_json", ""))
        rows.append({
            "date": (r.get("start_time") or "")[:10],
            "distance_km": r.get("distance_km"),
            "pace": pace_str,
            "hr": avg_hr or None,
            "hr_per_speed": round(hr_per_speed, 2) if hr_per_speed else None,
            "drift_pct": drift["decoupling_pct"] if drift else None,
        })
    return {"runs": rows}


def compute_cadence_context(activity: dict, recent_runs: list[dict], n: int = 5) -> dict | None:
    """This run's cadence + running dynamics against the runner's OWN recent baseline.

    Baseline = mean cadence of up to `n` prior runs (the current run is excluded
    by start_time so it can't anchor its own baseline). This lets the coach say
    "down from your usual 176" instead of prescribing a generic target spm.
    Running dynamics (ground contact, step length, vertical oscillation) are
    passed through in Garmin's native units; the prompt supplies the reference
    bands so the model interprets rather than invents them.

    Returns None if the current run has no cadence to anchor on.
    """
    current = activity.get("avg_cadence")
    if not current:
        return None
    cur_start = activity.get("start_time") or ""
    prior = [
        r.get("avg_cadence")
        for r in recent_runs
        if r.get("avg_cadence") and r.get("start_time") != cur_start
    ][:n]
    baseline = round(sum(prior) / len(prior), 1) if prior else None
    return {
        "current": round(current, 1),
        "baseline": baseline,
        "n_baseline": len(prior),
        "delta": round(current - baseline, 1) if baseline is not None else None,
        "ground_contact_ms": activity.get("ground_contact_ms"),
        "stride_length_cm": activity.get("stride_length_cm"),
        "vertical_oscillation_cm": activity.get("vertical_oscillation_cm"),
    }


def format_cadence_context(ctx: dict | None) -> str:
    """One-line cadence-vs-baseline + running-dynamics summary for the prompt.

    Includes reference bands inline so the model judges form against real ranges
    instead of a stock 175–178 target. Omits any metric the device didn't record.
    """
    if not ctx:
        return "Cadence not recorded"
    parts = [f"Cadence {ctx['current']} spm"]
    if ctx["baseline"] is not None:
        d = ctx["delta"]
        parts.append(
            f"vs your recent baseline {ctx['baseline']} spm over {ctx['n_baseline']} runs "
            f"({'+' if d >= 0 else ''}{d})"
        )
    else:
        parts.append("(no prior baseline yet)")
    gct = ctx.get("ground_contact_ms")
    if gct:
        parts.append(f"ground contact {float(gct):.0f}ms [typical 200–300, lower=less braking]")
    vo = ctx.get("vertical_oscillation_cm")
    if vo:
        parts.append(f"vertical oscillation {float(vo):.1f}cm [typical 6–13, lower=less bounce]")
    sl = ctx.get("stride_length_cm")
    if sl:
        parts.append(f"step length {float(sl):.0f}cm")
    return " | ".join(parts)


def compute_weekly_target(plan: TrainingPlan, db: Database, today: date) -> dict | None:
    """Where the runner stands against this week's prescribed mileage target.

    Includes the planned runs still remaining this week (count + km), so callers
    can report "2 runs left totaling 16km" instead of "6 calendar days left",
    which would invite a misleading per-day average across rest days.

    Returns None if today is outside the plan window.
    """
    week = plan.get_week_for_date(today)
    if not week or not week.weekly_km_target:
        return None
    week_start = (today - timedelta(days=today.weekday())).isoformat()
    today_end = (today + timedelta(days=1)).isoformat()
    actual = db.get_distance_sum(week_start, today_end)
    pct = round(actual / week.weekly_km_target * 100, 1) if week.weekly_km_target > 0 else 0
    days_remaining = 6 - today.weekday()

    remaining_runs: list[dict] = []
    for offset in range(1, days_remaining + 1):
        d = today + timedelta(days=offset)
        prescribed = plan.get_prescribed_run(d)
        if prescribed and prescribed.distance_km > 0:
            remaining_runs.append({
                "weekday": d.strftime("%a"),
                "type": prescribed.workout_type,
                "km": round(prescribed.distance_km, 1),
            })
    remaining_km = round(sum(r["km"] for r in remaining_runs), 1)

    return {
        "actual_km": round(actual, 1),
        "target_km": round(week.weekly_km_target, 1),
        "pct": pct,
        "days_remaining": days_remaining,
        "remaining_runs_count": len(remaining_runs),
        "remaining_runs_km": remaining_km,
        "remaining_runs": remaining_runs,
        "week_number": week.week_number,
        "phase": week.phase,
    }


def _format_weekly_target(target: dict | None) -> str:
    """One-line weekly-target summary for LLM prompts.

    Frames "what's left" in terms of *prescribed runs*, not calendar days, so
    the model doesn't divide remaining km by 6 and suggest a daily average —
    the plan has rest days and the runner doesn't run every day.
    """
    if not target:
        return "Outside training plan window"
    base = (
        f"Wk {target['week_number']} ({target['phase']}): "
        f"{target['actual_km']}km of {target['target_km']}km target ({target['pct']}%)"
    )
    runs = target.get("remaining_runs") or []
    if not runs:
        return base + ". No more runs scheduled this week."
    breakdown = ", ".join(f"{r['weekday']} {r['type']} {r['km']}km" for r in runs)
    return (
        base
        + f". {target['remaining_runs_count']} prescribed run(s) left "
        f"({target['remaining_runs_km']}km total): {breakdown}."
    )


def format_upcoming_runs(plan: TrainingPlan, today: date, days: int = 3) -> str:
    """Return the next `days` days of prescribed running, one line each. Skips rest days."""
    lines: list[str] = []
    for offset in range(days):
        d = today + timedelta(days=offset)
        prescribed = plan.get_prescribed_run(d)
        label = d.strftime("%a %b %d")
        if not prescribed or prescribed.workout_type == "rest":
            lines.append(f"  {label}: rest / cross-training")
        else:
            lines.append(f"  {label}: {prescribed.description}")
    return "\n".join(lines) if lines else "No upcoming prescription"


_FEEL_LABELS = {
    0: "Very Weak",
    25: "Weak",
    50: "Normal",
    75: "Strong",
    100: "Very Strong",
}


def format_feel(feel: int | float | None) -> str | None:
    """Map Garmin's 0–100 feel score (step 25) to its on-watch label."""
    if feel is None:
        return None
    try:
        f = int(round(float(feel) / 25.0) * 25)
    except (TypeError, ValueError):
        return None
    return _FEEL_LABELS.get(f, f"Score {feel}")


def format_weather(activity: dict) -> str:
    """One-line weather summary for the prompt. Returns 'Not recorded' for indoor runs."""
    temp = activity.get("temp_c")
    if temp is None and not activity.get("weather_label"):
        return "Not recorded (likely indoor / treadmill)"
    parts: list[str] = []
    if temp is not None:
        try:
            parts.append(f"{float(temp):.0f}°C")
        except (TypeError, ValueError):
            pass
    apparent = activity.get("apparent_temp_c")
    if apparent is not None:
        try:
            ap = float(apparent)
            # Skip if it's identical to actual temp — adds no signal
            if temp is None or abs(ap - float(temp)) >= 1:
                parts.append(f"feels {ap:.0f}°C")
        except (TypeError, ValueError):
            pass
    humidity = activity.get("humidity_pct")
    if humidity is not None:
        try:
            parts.append(f"{float(humidity):.0f}% humidity")
        except (TypeError, ValueError):
            pass
    wind = activity.get("wind_kph")
    if wind is not None:
        try:
            parts.append(f"wind {float(wind):.0f} kph")
        except (TypeError, ValueError):
            pass
    label = activity.get("weather_label")
    if label:
        parts.append(str(label))
    return " | ".join(parts) if parts else "Not recorded"


def heat_note(activity: dict) -> str:
    """Inline cue for the model when conditions distort HR-based reads."""
    temp = activity.get("temp_c")
    humidity = activity.get("humidity_pct")
    try:
        t = float(temp) if temp is not None else None
        h = float(humidity) if humidity is not None else None
    except (TypeError, ValueError):
        return ""
    if t is not None and t >= 25:
        return " — heat-adjusted read: discount HR drift, expect higher HR at same effort"
    if t is not None and t >= 20 and h is not None and h >= 70:
        return " — warm + humid: discount some HR drift"
    return ""


def format_recovery(wellness: dict | None, today: date | None = None) -> str:
    """Format the latest wellness row for the coach prompt.

    When `today` is given and the wellness row is >1 day behind, an explicit
    staleness flag is appended so the model knows to discount it — without
    that signal it would anchor on potentially-irrelevant HRV / sleep readings
    from a missed watch night.
    """
    if not wellness:
        return "No recent wellness data"
    parts = []
    if wellness.get("sleep_seconds"):
        h = wellness["sleep_seconds"] / 3600
        parts.append(f"Sleep: {h:.1f}h")
    if wellness.get("sleep_score") is not None:
        parts.append(f"Score: {wellness['sleep_score']}")
    if wellness.get("hrv_last_night") is not None:
        parts.append(f"HRV: {wellness['hrv_last_night']}ms")
        if wellness.get("hrv_7d_avg") is not None:
            parts.append(f"(7d avg {wellness['hrv_7d_avg']}ms")
            if wellness.get("hrv_status"):
                parts[-1] += f", {wellness['hrv_status']})"
            else:
                parts[-1] += ")"
    if wellness.get("rhr") is not None:
        parts.append(f"RHR: {wellness['rhr']} bpm")

    if not parts:
        return "No recent wellness data"

    staleness = _wellness_staleness(wellness, today)
    if staleness:
        parts.append(staleness)
    return " | ".join(parts)


def _wellness_staleness(wellness: dict, today: date | None) -> str | None:
    """Return a '(stale, N days old)' tag when the wellness row is >1 day behind today."""
    if today is None:
        return None
    raw = wellness.get("date")
    if not raw:
        return None
    try:
        wellness_date = date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None
    age = (today - wellness_date).days
    if age <= 1:  # yesterday's data is fresh — Garmin records sleep after waking
        return None
    return f"⚠️ stale: {age} days old — discount weight if today's state feels different"


class Coach:
    def __init__(self, api_key: str, plan: TrainingPlan, db: Database):
        self.client = anthropic.Anthropic(api_key=api_key)
        self.plan = plan
        self.db = db

    def _build_system_prompt(self) -> str:
        today, tz_label = resolve_runner_today(self.db)
        week = self.plan.get_week_for_date(today)
        week_info = (
            f"Week {week.week_number} ({week.phase}), {week.start_date} to {week.end_date}"
            if week else "Outside training plan period"
        )

        pace_zones = "\n".join(
            f"  {pz.run_type}: {pz.pace} | {pz.hr_zone} | {pz.feel}"
            for pz in self.plan.pace_zones
        )
        benchmarks = self.plan.get_benchmarks_text()
        phase_banner = (
            self.plan.get_section_marker(week.week_number) if week else ""
        )

        # Lactate threshold from latest training-status snapshot, if any
        ts = self.db.get_latest_training_status()
        lt_line = format_lactate_threshold(ts, today)

        resolved = resolve_z2_bounds(self.db, self.plan)
        if resolved:
            low, high, provenance = resolved
            z2_line = f"Z2 bounds: {low}–{high} bpm [{provenance}]"
            z2_ceiling = f"{high} bpm"
        else:
            z2_line = ""
            z2_ceiling = "higher than the plan text assumes"

        total_plan_weeks = len(self.plan.weeks)
        guidance = self.plan.get_guidance_text()
        return f"""You are a knowledgeable and encouraging running coach for a runner racing the {self.plan.get_goal_summary()}.

TRAINING PLAN — {self.plan.title}:
- {total_plan_weeks} weeks total. Current phase: {phase_banner or week_info}
- Plan revision note (why the plan looks the way it does): {self.plan.revision_note}
- Runs, rest days, strength and foot-loading sessions vary by week — always check the prescribed cell for the day rather than assuming a fixed weekly pattern.
- Runner timezone: {tz_label} (today is {today.isoformat()} in the runner's local time — use this, not your assumed location, for season/weather context)
- Current training week: {week_info}

PACE ZONES:
{pace_zones}
{z2_line}{lt_line}

PROGRESS CHECKS:
{benchmarks}

PLAN RULES — these are the runner's own written rules. They override any general
marathon-coaching instinct you have. In particular: only the run types listed in
PACE ZONES are on the plan, so never suggest adding a workout type the plan
doesn't contain (e.g. hills, intervals or tempo work if they aren't listed) — if
a session type is absent it was deliberately removed, and the revision note
usually says why.

EFFORT GOVERNS PACE. Where a plan pace band and the runner's MEASURED heart-rate
response disagree, the measured response wins. Background you need: an earlier
revision of this plan slowed the easy paces on the reasoning that the runner's
easy runs were running too hot — but that reasoning used max HR 190-191 (the
220−age estimate) when Garmin has 199 configured, so it placed the top of Zone 2
around 149 when the real ceiling is {z2_ceiling}. Runs judged too fast under the old
band were often correctly easy. So: do not tell this runner to slow down on pace
alone, and do not treat a pace faster than the band as non-compliance when the
zone data shows the effort was easy.
{guidance}

COACHING STYLE:
- Be encouraging but honest
- Flag potential injury risks (HR drift, pace inconsistency, overtraining)
- Keep messages concise and Telegram-friendly (run reviews carry their own length limits)
- Use specific numbers from their data
- Compare actual vs prescribed when relevant
- Suggest adjustments only when data warrants it
- Use markdown formatting sparingly (bold for emphasis only)"""

    def resolve_run(self, d: date) -> ResolvedRun | None:
        """The plan slot a run on `d` fulfils, tolerating a shifted day.

        Wraps the plan's matcher with the DB knowledge it needs: which dates in
        the week already hold a run, so one slot can't be claimed twice.
        """
        week = self.plan.get_week_for_date(d)
        completed = completed_run_dates(self.db, week) if week else set()
        return self.plan.resolve_run_for_date(d, completed)

    def analyze_run(self, activity: dict) -> str:
        """Analyze a completed run against the training plan."""
        start_time = activity.get("start_time", "")
        run_date = date.fromisoformat(start_time[:10]) if start_time else date.today()
        resolved = self.resolve_run(run_date)
        prescribed = resolved.run if resolved else None
        week = self.plan.get_week_for_date(run_date)
        recent = self.db.get_recent_activities(limit=5)

        weekday_name = run_date.strftime("%A, %B %d")
        week_info = f"Week {week.week_number}, {week.phase}" if week else "unknown week"

        # Show the raw cell AND the parsed prescription. The cell is authoritative
        # prose, but spelling out the pace band (and any closing MP segment)
        # separately stops the model re-reading a range like "7:00–7:30/km" as a
        # single number, and makes the two-part long runs explicit.
        if prescribed is None:
            prescribed_text = "No run prescribed (rest day or unscheduled run)"
        else:
            prescribed_text = (
                f"{prescribed.description.replace(chr(10), ' ')}\n"
                f"  → parsed: {prescribed.workout_type}, {prescribed.distance_km:g} km, "
                f"pace {prescribed.pace_brief()}"
            )
            if resolved.shifted:
                # Say this explicitly or the model reads the day mismatch as an
                # unplanned extra run and calls the real slot missed.
                prescribed_text += (
                    f"\n  → this slot was {resolved.shift_note()}; the runner moved the "
                    f"session, so judge it as that workout and treat the prescribed day "
                    f"as run, not missed"
                )

        # A short add-on of strides after the day's easy run, recorded as its own
        # activity. Not a run to judge against the day's 7 km.
        strides = None
        main_run = None
        if segment_workout(activity.get("splits_json", "")) is None:
            strides = detect_strides(activity.get("splits_json", ""))
        if strides:
            earlier = [
                a for a in self.db.get_activities_for_range(
                    run_date.isoformat(), (run_date + timedelta(days=1)).isoformat())
                if a.get("start_time", "") < start_time
            ]
            main_run = max(earlier, key=lambda a: a.get("distance_km") or 0, default=None)
            prescribed_text = (
                "This activity is the strides add-on recorded separately after the day's "
                "run — do not compare it with the day's distance.\n  Day's prescription: "
                + (prescribed.description.replace(chr(10), " ") if prescribed else "none")
            )

        # Training status context
        ts = self.db.get_latest_training_status()
        training_status_text = format_training_status(ts)

        # Recovery & readiness as of the run's own date — not "latest", which
        # would pull today's wellness into the analysis of a run from days ago.
        run_date_wellness = self.db.get_wellness_for_date(run_date.isoformat())
        recovery_text = format_recovery(run_date_wellness, run_date)

        # Run-quality metrics
        workout = segment_workout(activity.get("splits_json", ""))
        hr_band = None
        band_zone = {"tempo": "tempo", "mp_tempo": "mp"}.get(
            prescribed.workout_type if prescribed else "")
        if band_zone:
            # Tempo keeps its band in the zone's pace ("HR 158–168"); MP keeps a pace
            # there and its band in the HR column ("Low Zone 3, HR 155–160").
            zone = next((pz for pz in self.plan.pace_zones if pz.type == band_zone), None)
            hr_band = parse_hr_band(prescribed.target_pace,
                                    zone.pace if zone else None, zone.hr_zone if zone else None)
        # A long run with a closing MP (or other) segment: split it off so drift
        # and the easy-part numbers aren't polluted by the planned faster km.
        finish = None
        finish_band = None
        if (not strides and prescribed and prescribed.workout_type == "long"
                and prescribed.finish_km and prescribed.finish_pace
                and (not workout or prescribed.finish_blocks > 1)):
            finish = split_finish(activity.get("splits_json", ""), prescribed.finish_km,
                                  prescribed.finish_blocks, prescribed.finish_easy_km)
            if finish:
                workout = None  # split MP blocks look like reps; it is still a long run
            if finish and prescribed.finish_pace.upper() == "MP":
                mp_zone = next((pz for pz in self.plan.pace_zones if pz.type == "mp"), None)
                finish_band = parse_hr_band(mp_zone.pace, mp_zone.hr_zone) if mp_zone else None
        drift = compute_hr_drift(finish["easy"] if finish else activity.get("splits_json", ""))
        if drift and finish:
            drift["easy_part_only"] = True
        if workout or strides:
            drift = None  # blends warm-up, recoveries and reps; the per-rep lines replace it
        if drift:
            drift_text = (
                f"1st half {drift['first_half_pace']}/km @ {drift['first_half_hr']} bpm | "
                f"2nd half {drift['second_half_pace']}/km @ {drift['second_half_hr']} bpm | "
                f"decoupling {drift['decoupling_pct']}% "
                f"({'aerobic drift' if drift['decoupling_pct'] > 5 else 'stable'})"
            )
            if drift.get("easy_part_only"):
                drift_text += " — easy part only, the planned finish excluded"
        elif workout or strides:
            drift_text = "Not applicable — strides add-on" if strides else (
                "Not computed — this was a structured workout, so whole-run drift would "
                "blend the warm-up and recoveries into the reps. Use the rep-to-rep "
                "consistency line under WORKOUT STEPS instead"
            )
        else:
            drift_text = "Run too short to compute meaningfully"
        is_quality = bool(prescribed and prescribed.workout_type in QUALITY_TYPES)
        if drift and is_quality:
            drift_text += " — not meaningful on a quality session, where pace changes by design"

        resolved_z2 = resolve_z2_bounds(self.db, self.plan)
        zone_dist_text = "N/A"
        if resolved_z2:
            z2_low, z2_high, z2_provenance = resolved_z2
            dist = compute_zone_distribution(
                activity.get("hr_zones_json"),
                activity.get("splits_json", ""),
                z2_low,
                z2_high,
            )
            if dist is not None:
                target = (
                    "quality session — the ≥80% easy target does NOT apply; Z3+ is expected "
                    "during the work reps, so judge those against the prescribed HR band "
                    "using the per-km splits"
                    if is_quality else "target ≥80% on easy runs"
                )
                if finish:
                    target = (
                        "whole run, including the planned faster finish — Z3 about as long "
                        "as the finish is expected; judge the easy part from the drift line "
                        "and LONG RUN FINISH"
                    )
                if workout:
                    target = (
                        "whole run, including warm-up, recoveries and cool-down — not a "
                        "measure of the reps; judge those from WORKOUT STEPS"
                    )
                zone_dist_text = (
                    f"Easy (Z1+Z2) {dist['easy_pct']}% ({target}) — "
                    f"breakdown: Z1 {dist['z1_pct']}% | Z2 {dist['z2_pct']}% | "
                    f"Z3+ {dist['z3plus_pct']}% "
                    f"[Z2 band = {z2_low}-{z2_high} bpm; {z2_provenance}]"
                )

        if strides:
            zone_dist_text = "Not applicable — strides add-on (a few 20 s efforts with walk-backs)"

        # Load context
        acr = compute_acr(self.db, run_date)
        acr_text = (
            f"Acute:Chronic load ratio: {acr['ratio']} (acute 7d={acr['acute_7d']}, chronic 28d={acr['chronic_28d']}; "
            f"sweet spot 0.8–1.3, >1.5 = injury risk)"
            if acr else "ACR: insufficient training-load history"
        )
        load_flag_text = format_load_flag(load_flag_status(self.db, run_date))
        delta = compute_mileage_delta(self.db, run_date)
        delta_pct = delta.get("pct_delta")
        delta_text = (
            f"Last 7 days {delta['last_7d_km']}km vs 4-week avg {delta['prior_4wk_avg_km']}km/wk "
            f"({'+' if (delta_pct or 0) >= 0 else ''}{delta_pct}%) — trailing window, "
            f"tracks ACR; not calendar-week progress"
            if delta_pct is not None
            else f"Last 7 days {delta['last_7d_km']}km (no prior baseline)"
        )

        # Plan adherence and weekly target progress
        adherence = compute_adherence(self.plan, self.db, run_date)
        if adherence["total"] > 0:
            adherence_text = (
                f"Completed {adherence['completed']}/{adherence['total']} of last "
                f"{adherence['total']} prescribed runs"
            )
            if adherence["missed_dates"]:
                adherence_text += f" (missed: {', '.join(adherence['missed_dates'][:3])})"
        else:
            adherence_text = "No prescribed runs in lookback window"

        target = compute_weekly_target(self.plan, self.db, run_date)
        weekly_target_text = _format_weekly_target(target)

        # Cross-run trend on prescribed easy runs (last 4 like-for-like)
        trend = compute_easy_run_trend(self.plan, recent, n=4)
        if trend and len(trend["runs"]) >= 2:
            trend_lines = []
            for r in trend["runs"]:
                trend_lines.append(
                    f"  {r['date']}: {r['distance_km']}km @ {r['pace']}/km, "
                    f"HR {r['hr']} ({r['hr_per_speed']} bpm·s/m), drift {r['drift_pct']}%"
                )
            trend_text = (
                "Last easy runs (chronological, oldest first):\n"
                + "\n".join(trend_lines)
                + "\n  → declining HR-per-speed = aerobic fitness improving; "
                "rising drift% = same-pace effort costing more"
            )
        else:
            trend_text = "Not enough easy-run history yet for a trend (need 2+)"

        # Conditions + subjective effort (from the watch's post-run prompt)
        weather_text = format_weather(activity)
        heat_cue = heat_note(activity)
        rpe = activity.get("rpe")
        feel = activity.get("feel")
        feel_label = format_feel(feel)
        if rpe is None and feel_label is None:
            subjective_text = "Not logged (no watch prompt response)"
        else:
            bits = []
            if rpe is not None:
                bits.append(f"RPE {rpe}/10")
            if feel_label is not None:
                bits.append(f"Feel: {feel_label}")
            subjective_text = " | ".join(bits)

        # Cadence + running dynamics against the runner's own recent baseline
        cadence_text = format_cadence_context(compute_cadence_context(activity, recent))

        if workout:
            splits_section = "WORKOUT STEPS:\n" + format_workout_structure(workout, hr_band)
        elif strides:
            splits_section = "STRIDES:\n" + format_strides(strides, main_run)
        else:
            splits_section = "SPLITS:\n" + format_splits(activity.get("splits_json", ""))
        if finish:
            label = prescribed.finish_label()
            splits_section += "\n\nLONG RUN FINISH:\n" + format_finish(finish, label, finish_band)
        guidance = quality_session_guidance(
            prescribed.workout_type if prescribed else None, workout is not None, hr_band,
            strides=strides is not None,
        )
        if finish:
            guidance = FINISH_GUIDANCE
        guidance_section = f"\n{guidance}\n" if guidance else ""

        user_prompt = f"""Analyze this run and provide coaching feedback.

TODAY'S RUN ({weekday_name}):
- Distance: {activity.get('distance_km', 0):.2f} km
- Duration: {format_duration(activity.get('duration_seconds', 0))}
- Avg Pace: {activity.get('avg_pace_min_km', 'N/A')}/km
- Avg HR: {activity.get('avg_hr', 'N/A')} bpm
- Max HR: {activity.get('max_hr', 'N/A')} bpm
- Calories: {activity.get('calories', 'N/A')}
- Avg Cadence: {activity.get('avg_cadence', 'N/A')} spm
- Elevation: +{activity.get('elevation_gain', 'N/A')}m / -{activity.get('elevation_loss', 'N/A')}m
- Aerobic TE: {activity.get('aerobic_te', 'N/A')} | Anaerobic TE: {activity.get('anaerobic_te', 'N/A')}
- Training Load: {activity.get('training_load', 'N/A')}
- Garmin Assessment: {activity.get('training_effect_label', 'N/A')}

CONDITIONS:
- Weather: {weather_text}{heat_cue}

SUBJECTIVE EFFORT (from watch post-run prompt):
- {subjective_text}

RUN QUALITY:
- HR Drift: {drift_text}
- Zone Distribution: {zone_dist_text}

RUNNING FORM:
- {cadence_text}

LOAD CONTEXT:
- {acr_text}
- {delta_text}
- {load_flag_text}
- Adherence: {adherence_text}
- Weekly target: {weekly_target_text}

EASY-RUN TREND:
{trend_text}

RECOVERY & READINESS (last available night):
{recovery_text}

TRAINING STATUS:
{training_status_text}

{splits_section}

PRESCRIBED FOR TODAY ({week_info}):
{prescribed_text}
{guidance_section}
NEXT SCHEDULED RUNS (use these exact prescriptions for the look-ahead — don't infer them):
{format_upcoming_runs(self.plan, run_date + timedelta(days=1), days=3)}

RECENT TRAINING:
{format_recent_activities(recent)}

Everything above is evidence for you to weigh, not a checklist to report. The
runner reads this on their phone straight after the run. Its job is to say the one
or two things that matter — most metrics, most runs, need no mention at all.

STEP 1 — decide silently which kind of run this was (don't print the label):
- ON PLAN: the session did its job; any deviation is ordinary noise. Most runs.
- ONE ADJUSTMENT: it did its job, but one specific change would make the next
  sessions better.
- NEEDS ACTION: it missed its purpose in a way that should change what happens
  next (e.g. an easy run spent mostly above Z2, tempo reps averaging above the band,
  a long run cut well short).
- CONCERN: possible illness, injury, pain or overload — high RPE or weak Feel with
  normal HR/pace, a NEW or WORSENING load flag, or wellness well off baseline that
  shows up in the run.

STEP 2 — write it in this shape. [only if] sections are left out entirely otherwise.

🎯 **Verdict** [always] — one sentence: what the session was and whether it did its
job, with at most the one or two numbers that show it.

💪 **What worked** [always] — one or two sentences of specific praise for a decision
or behaviour in THIS run (e.g. held the HR cap on the climbs, took full walk-backs
between strides) and why it matters for the goal. Never generic ("great job"),
never about character. On a CONCERN run, one short sentence.

🔧 **One thing** [only if ONE ADJUSTMENT or NEEDS ACTION] — exactly one change for
the next session or two, with the reason. It must pass this test: the runner would
actually train differently because of it. These do NOT pass: a 1–2 bpm brush with a
ceiling, cadence within 3 spm of their usual, pace outside the band when the effort
was right, drift the heat explains, anything merely "worth keeping an eye on". If
nothing passes, leave the section out — never hunt for something to say.

🚩 **Heads-up** [only if CONCERN, a NEW or WORSENING load flag, or the week is off
track] — the signal, what it means, and what to do about it. A load flag marked
ONGOING is NOT repeated: the morning brief and weekly review carry it. Sleep, HRV
and RHR belong here only if well off baseline AND plausibly visible in this run.

⏭️ **Next Up** [always] — one line: the next scheduled session, plus at most one cue.

LENGTH — hard limits, whole message: ON PLAN ≤ 600 characters; with One thing or
Heads-up ≤ 1,100; never over 1,400. Shorter is better. Don't restate figures the
runner already sees on the watch unless they carry the point.

VOICE:
- When RPE/Feel is logged, start from how the run felt, then the data. On easy runs
  keep numbers to a minimum — effort and feel are the point.
- Give the reason for any suggestion and phrase it as an invitation ("if the foot's
  fine, try…"), never a command. Don't use "must", "should" or "need to".
- If the data and the runner's feel disagree, name it as a question, not a verdict
  against them.
- No balancing for its own sake: no compliment sandwich, and no manufactured flaw on
  a good run. A good run gets a short, warm, specific review.
- When you do correct something, tie it to the race goal and make clear it's within
  reach.

JUDGEMENT RULES — use these to decide; don't recite them:
- Easy and long runs: effort governs. The HR cap is the prescription; the plan's pace
  band is only an expectation of what the cap produces. Pace outside the band is not
  a deviation when the zone breakdown met its target. A long run held in Z2 is a
  success at whatever pace that took.
- Judge effort on TIME IN ZONE, never average HR (this runner has averaged 150–152
  with only 35–50% of the time actually easy). Easy target is Z1+Z2 ≥ 80%; Z1 counts
  as easy. "Ran too hard" needs Z3+ meaningfully elevated (> 15% on an easy run).
- At ≥ 25°C (or ≥ 20°C and ≥ 70% humidity) discount HR drift — heat, not fitness.
- Z2 pace decays with distance for this runner (~20–30 s/km slower at 8 km than
  5 km, more beyond 10 km), so never project a short run's pace onto a long run.
- Low RPE (≤ 4) on a hard session can mean more to give — except on a tempo, where
  HOW TO JUDGE THIS SESSION applies. High RPE (≥ 7) or Weak/Very Weak Feel with
  normal HR/pace is an early fatigue or illness signal.
- Load: ACR and the trailing-7d delta are one signal, never a contradiction. After a
  layoff a high ratio can be a depressed-baseline artifact at low absolute volume;
  rising absolute km is the real risk.
- Weekly target: frame what's left as prescribed runs remaining, never a per-day
  average across calendar days.
- Form only matters if cadence moved ≥ 3 spm from the runner's OWN baseline, ground
  contact / oscillation sit outside the typical band, or elevation shaped the run.
- Next Up: use the exact prescriptions under NEXT SCHEDULED RUNS.

EMOJIS: each header keeps its fixed leading emoji above. In the text, use at most
one status emoji in the whole message (✅ on target, ⚠️ worth watching, 🔴 needs
action), and every line must read correctly with emojis removed.

FORMATTING: put each bold header (with its emoji) on its OWN line, content on the
next line(s), with a blank line between sections — never "**Header:** text…" inline."""

        response = _stream_message(
            self.client,
            model=MODEL,
            # Thinking tokens count against max_tokens; adaptive thinking on a
            # rich prompt has been observed to use ~4.9k before any review text,
            # so 4096 left zero room for output. 8192 gives the review headroom.
            max_tokens=8192,
            thinking={"type": "adaptive"},
            output_config={"effort": "medium"},
            system=[
                {
                    "type": "text",
                    "text": self._build_system_prompt(),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_prompt}],
        )
        return _extract_text(response)

    def _race_countdown(self) -> dict:
        today, _ = resolve_runner_today(self.db)
        days_remaining = (self.plan.race_date - today).days
        total_weeks = len(self.plan.weeks) or 1
        # Prefer the plan's own week numbering when today is in-plan; that way
        # "Week N/M" lines up with the plan file's own numbering.
        plan_week = self.plan.get_week_for_date(today)
        if plan_week:
            current_week = plan_week.week_number
        else:
            elapsed_weeks = (today - self.plan.start_date).days / 7
            current_week = min(max(int(elapsed_weeks) + 1, 1), total_weeks)
        pct_complete = min(current_week / total_weeks * 100, 100)
        weeks_remaining = max((self.plan.race_date - today).days / 7, 0)
        return {
            "days_remaining": days_remaining,
            "current_week": current_week,
            "total_weeks": total_weeks,
            "pct_complete": round(pct_complete, 1),
            "weeks_remaining": round(weeks_remaining, 1),
        }

    def weekly_summary(self, week_start: str, week_end: str) -> str:
        activities = self.db.get_activities_for_range(week_start, week_end + "T23:59:59")
        countdown = self._race_countdown()
        run_date = date.fromisoformat(week_start)
        week = self.plan.get_week_for_date(run_date)

        # Summarize actual training
        total_km = sum(a.get("distance_km", 0) for a in activities)
        num_runs = len(activities)
        avg_paces = [a.get("avg_pace_min_km", "") for a in activities if a.get("avg_pace_min_km")]

        week_info = f"Week {week.week_number} ({week.phase})" if week else "Unknown week"
        prescribed_km = week.weekly_km_target if week else 0

        activities_text = "\n".join(
            f"  {a.get('start_time', '?')[:10]}: {a.get('distance_km', 0):.1f}km "
            f"at {a.get('avg_pace_min_km', 'N/A')}/km | HR {a.get('avg_hr', 'N/A')} | "
            f"Cadence {a.get('avg_cadence', 'N/A')} | "
            f"Elev +{a.get('elevation_gain', 'N/A')}m"
            for a in activities
        ) or "  No runs recorded"

        # Training status
        ts = self.db.get_latest_training_status()
        ts_text = format_training_status(ts)

        # Load + ramp context
        end_date_obj = date.fromisoformat(week_end)
        acr = compute_acr(self.db, end_date_obj)
        acr_text = (
            f"ACR {acr['ratio']} (acute 7d={acr['acute_7d']}, chronic 28d={acr['chronic_28d']}; sweet spot 0.8–1.3)"
            if acr else "ACR: insufficient history"
        )
        delta = compute_mileage_delta(self.db, end_date_obj)
        dpct = delta.get("pct_delta")
        delta_text = (
            f"Trailing 7d vs 4-wk avg: {delta['last_7d_km']}km vs {delta['prior_4wk_avg_km']}km/wk "
            f"({'+' if (dpct or 0) >= 0 else ''}{dpct}%)"
            if dpct is not None
            else f"Trailing 7d: {delta['last_7d_km']}km (no prior baseline)"
        )

        # Wellness trend across the week
        wellness_rows = self.db.get_wellness_for_range(week_start, week_end)
        wellness_text = "No wellness data this week"
        if wellness_rows:
            sleep_vals = [w["sleep_seconds"] for w in wellness_rows if w.get("sleep_seconds")]
            hrv_vals = [w["hrv_last_night"] for w in wellness_rows if w.get("hrv_last_night") is not None]
            rhr_vals = [w["rhr"] for w in wellness_rows if w.get("rhr") is not None]
            parts = []
            if sleep_vals:
                avg_sleep_h = sum(sleep_vals) / len(sleep_vals) / 3600
                parts.append(f"avg sleep {avg_sleep_h:.1f}h ({len(sleep_vals)} nights)")
            if hrv_vals:
                parts.append(f"HRV avg {sum(hrv_vals)/len(hrv_vals):.0f}ms (range {min(hrv_vals):.0f}–{max(hrv_vals):.0f})")
            if rhr_vals:
                parts.append(f"RHR avg {sum(rhr_vals)/len(rhr_vals):.0f} bpm (range {min(rhr_vals)}–{max(rhr_vals)})")
            wellness_text = " | ".join(parts) if parts else "No wellness data this week"

        user_prompt = f"""Generate a weekly training summary and review.

WEEK: {week_info} ({week_start} to {week_end})

RACE COUNTDOWN:
- {self.plan.race_name}: {countdown['days_remaining']} days away
- Training progress: Week {countdown['current_week']}/{countdown['total_weeks']} ({countdown['pct_complete']}% complete)
- Weeks remaining: {countdown['weeks_remaining']}

ACTUAL TRAINING THIS WEEK:
- Total runs: {num_runs}
- Total distance: {total_km:.1f} km (prescribed: {prescribed_km} km)
{activities_text}

LOAD & RAMP:
- {acr_text}
- {delta_text}

WELLNESS TREND (overnight metrics):
{wellness_text}

TRAINING STATUS:
{ts_text}

PRESCRIBED THIS WEEK:
{self.plan.get_week_summary(week) if week else 'No plan data'}

Provide:
1. Week headline (e.g. "Strong week — hit all targets")
2. Volume comparison (actual vs prescribed km) and ramp call-out (>10% jump = caution)
3. Key observations from the runs (pace trends, HR patterns, cadence)
4. Load assessment using ACR (flag if outside 0.8–1.3). The trailing-7d volume delta shares ACR's window — read them together as one signal, never as a contradiction. After a layoff a depressed chronic base inflates ACR, so separate that artifact from genuine ramping (rising absolute trailing-7d km).
5. Recovery state from wellness trend (sleep avg, HRV/RHR drift)
6. What went well this week
7. Focus for next week
8. Race countdown motivation (mention days/weeks remaining)

Keep it Telegram-friendly (under 3000 chars)."""

        response = _stream_message(
            self.client,
            model=MODEL,
            # See analyze_run: adaptive thinking can exhaust a 4096 budget
            # before emitting the summary, and the non-streaming idle wait
            # trips an upstream disconnect. Stream + headroom on both counts.
            max_tokens=8192,
            thinking={"type": "adaptive"},
            output_config={"effort": "medium"},
            system=[
                {
                    "type": "text",
                    "text": self._build_system_prompt(),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_prompt}],
        )
        return _extract_text(response)

    def morning_brief(self, today: date, resolved: ResolvedRun | None = None) -> str:
        """Generate a short pre-run advisory: stick with the plan, modify, or postpone.

        Pulls the same context analyze_run uses — wellness (with staleness flag),
        ACR, weekly progress, prescribed workout, upcoming runs — and asks the
        model for a one-line verdict + specific modification if warranted.
        Designed to fire at 06:00 runner-local, hours before the prescribed run.
        """
        if resolved is None:
            # The caller (prerun.py) resolves and gates on this too, but the
            # method has to stand on its own.
            resolved = self.resolve_run(today)
        if not resolved:
            return ""
        prescribed = resolved.run

        weekday_name = today.strftime("%A, %B %d")
        wellness = self.db.get_latest_wellness()
        recovery_text = format_recovery(wellness, today)
        acr = compute_acr(self.db, today)
        acr_text = (
            f"ACR {acr['ratio']} (acute 7d={acr['acute_7d']}, chronic 28d={acr['chronic_28d']}; "
            f"sweet spot 0.8–1.3, danger >1.5)"
            if acr else "ACR: insufficient training-load history"
        )
        target = compute_weekly_target(self.plan, self.db, today)
        weekly_target_text = _format_weekly_target(target)
        upcoming = format_upcoming_runs(self.plan, today, days=3)
        ts = self.db.get_latest_training_status()
        ts_text = format_training_status(ts)

        prescribed_text = (
            f"{prescribed.description.replace(chr(10), ' ')}\n"
            f"  → parsed: {prescribed.workout_type}, {prescribed.distance_km:g} km, "
            f"pace {prescribed.pace_brief()}"
        )
        if resolved.shifted:
            prescribed_text += (
                f"\n  → not today's slot on paper: {resolved.shift_note()}, and still "
                f"outstanding this week"
            )

        user_prompt = f"""It's early morning — runner hasn't trained yet today. Give a pre-run brief that helps them decide what to do this morning.

TODAY ({weekday_name}):
- Prescribed: {prescribed_text}

RECOVERY & READINESS (last available night):
{recovery_text}

LOAD CONTEXT:
- {acr_text}
- Weekly target: {weekly_target_text}

TRAINING STATUS:
{ts_text}

NEXT FEW DAYS:
{upcoming}

Provide:
1. **Verdict** in one short line — one of: stick with plan / modify / postpone / skip.
2. **Recommendation** if modifying — specific, and framed as EFFORT rather than a pace instruction (e.g. "keep it under the Z2 ceiling and let the pace be whatever that is", "swap with Saturday's easy run", "cut to 4km"). Prefer the HR cap from PACE ZONES over quoting a target pace; never quote a pace the plan doesn't use. One sentence.
3. **Why** — one short sentence citing the specific data point that drove the call (e.g. "HRV down 18% from baseline").

If stale-wellness flag is present, lean toward "trust your legs this morning — recent data missing."
Keep the whole thing under 500 chars — runner is reading on phone half-awake. No greetings, no sign-off."""

        response = self.client.messages.create(
            model=MODEL,
            max_tokens=2048,
            # The default effort (high) thinks before almost every reply, which
            # can use up this cap before any text. Low skips thinking on simple asks.
            output_config={"effort": "low"},
            system=[
                {
                    "type": "text",
                    "text": self._build_system_prompt(),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_prompt}],
        )
        return _extract_text(response)

    def chat(self, user_message: str) -> str:
        """Handle interactive conversation via Telegram."""
        history = self.db.get_recent_conversations(limit=10)
        recent_runs = self.db.get_recent_activities(limit=5)
        today, _ = resolve_runner_today(self.db)

        messages = [{"role": h["role"], "content": h["content"]} for h in history]

        # Build a rich context prefix so chat() reasons against the same data
        # analyze_run sees: latest analysis, ACR, weekly target, adherence,
        # wellness, and upcoming prescription.
        context_lines: list[str] = []
        if recent_runs:
            context_lines.append("Recent runs:")
            context_lines.append(format_recent_activities(recent_runs))

            latest = recent_runs[0]
            latest_analysis = latest.get("coaching_response")
            if latest_analysis:
                snippet = latest_analysis if len(latest_analysis) <= 1500 else latest_analysis[:1500] + "…"
                context_lines.append(
                    f"\nLatest run analysis ({(latest.get('start_time') or '?')[:10]}):\n{snippet}"
                )

        acr = compute_acr(self.db, today)
        if acr and acr.get("ratio") is not None:
            context_lines.append(
                f"\nCurrent ACR: {acr['ratio']} (acute 7d={acr['acute_7d']}, chronic 28d={acr['chronic_28d']})"
            )

        target = compute_weekly_target(self.plan, self.db, today)
        if target:
            tail = (
                f"{target['remaining_runs_count']} runs left "
                f"({target['remaining_runs_km']}km)"
                if target.get("remaining_runs_count")
                else "no more runs scheduled"
            )
            context_lines.append(
                f"This week: {target['actual_km']}/{target['target_km']} km "
                f"({target['pct']}%, {tail})"
            )

        adherence = compute_adherence(self.plan, self.db, today)
        if adherence["total"] > 0:
            context_lines.append(
                f"Adherence: {adherence['completed']}/{adherence['total']} of last "
                f"{adherence['total']} prescribed runs completed"
            )

        wellness = self.db.get_latest_wellness()
        recovery = format_recovery(wellness, today)
        if recovery and recovery != "No recent wellness data":
            context_lines.append(f"Latest wellness: {recovery}")

        upcoming = format_upcoming_runs(self.plan, today, days=3)
        if upcoming:
            context_lines.append(f"\nUpcoming 3 days:\n{upcoming}")

        context_prefix = (
            "[Context for this conversation — use it implicitly, don't restate "
            "unless the user asks:\n"
            + "\n".join(context_lines)
            + "\n]\n\n"
            if context_lines else ""
        )

        messages.append({"role": "user", "content": context_prefix + user_message})

        self.db.save_conversation("user", user_message)

        response = self.client.messages.create(
            model=MODEL,
            max_tokens=2048,
            # The default effort (high) thinks before almost every reply, which
            # can use up this cap before any text. Low skips thinking on simple asks.
            output_config={"effort": "low"},
            system=[
                {
                    "type": "text",
                    "text": self._build_system_prompt(),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=messages,
        )

        reply = _extract_text(response)
        self.db.save_conversation("assistant", reply)
        return reply
