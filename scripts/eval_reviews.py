#!/usr/bin/env python3
"""Replay recent runs through analyze_run and check the reviews it writes.

The unit tests mock the API, so they prove the prompt is built right but never
see the model's output. This does: it regenerates reviews for the last N runs
(read-only: nothing is saved or sent) and checks each against the review
contract — length limits, allowed sections, at most one correction, no
commanding language. It writes the old stored review and the new one side by
side to a Markdown file, so tone can be judged by reading.

    .venv/bin/python -m scripts.eval_reviews            # last 12 runs
    .venv/bin/python -m scripts.eval_reviews 5 out.md

Caveat: context that isn't anchored to the run's date (latest training status,
the recent-activity list) comes from today, so replays of older runs see a little
of the future. Fine for judging shape and tone.
"""

import json
import re
import sqlite3
import sys
from pathlib import Path

ALLOWED_HEADERS = ("Verdict", "What worked", "One thing", "Heads-up", "Next Up")
REQUIRED_HEADERS = ("Verdict", "What worked", "Next Up")
# Aimed at the runner. A bare "should" is often a prediction ("the rest of the run
# should stay in Z2"), which is fine.
COMMANDING = re.compile(r"\byou(?:'ll)?\s+(?:really\s+)?(?:should|need to|have to)\b|\bmust\b",
                        re.IGNORECASE)
LIMIT_ON_PLAN = 600
LIMIT_WITH_EXTRAS = 1100
LIMIT_MAX = 1400
# The model counts loosely; flag only clear overruns, not a few characters.
SLACK = 1.15


def headers(text: str) -> list[str]:
    """Bold headers that sit on their own line, emoji stripped."""
    out = []
    for line in text.splitlines():
        m = re.fullmatch(r"\s*\W*\s*\*\*([^*]+)\*\*\s*", line)
        if m:
            out.append(m.group(1).strip().rstrip(":"))
    return out


def check_review(text: str) -> list[str]:
    """Contract violations in one review; empty when it passes."""
    problems = []
    found = headers(text)
    for h in found:
        if h not in ALLOWED_HEADERS:
            problems.append(f"unexpected section '{h}'")
    for h in REQUIRED_HEADERS:
        if h not in found:
            problems.append(f"missing section '{h}'")
    if found.count("One thing") > 1:
        problems.append("more than one 'One thing' section")
    extras = "One thing" in found or "Heads-up" in found
    limit = LIMIT_WITH_EXTRAS if extras else LIMIT_ON_PLAN
    if len(text) > min(limit * SLACK, LIMIT_MAX):
        problems.append(f"{len(text)} chars over the {limit} limit")
    hits = sorted({" ".join(m.group(0).lower().split()) for m in COMMANDING.finditer(text)})
    if hits:
        problems.append(f"commanding language: {', '.join(hits)}")
    return problems


def main() -> int:
    from src.coach import Coach
    from src.config import ANTHROPIC_API_KEY, DB_PATH, TRAINING_PLAN_PATH
    from src.db import Database
    from src.training_plan import TrainingPlan

    n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("review_eval.md")

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM activities WHERE coaching_response IS NOT NULL "
        "ORDER BY start_time DESC LIMIT ?", (n,)
    ).fetchall()

    coach = Coach(ANTHROPIC_API_KEY, TrainingPlan(str(TRAINING_PLAN_PATH)), Database(DB_PATH))
    report = ["# Review eval\n"]
    old_lens, new_lens, failures = [], [], 0
    for row in rows:
        activity = dict(row)
        activity["training_effect_label"] = json.loads(row["raw_json"] or "{}").get("trainingEffectLabel")
        label = f"{row['start_time'][:10]} · {row['distance_km']:.1f} km"
        try:
            new = coach.analyze_run(activity)
        except Exception as e:  # keep going; one failure shouldn't sink the batch
            print(f"{label}: FAILED {type(e).__name__}: {e}")
            report.append(f"## {label}\n\nFAILED: {type(e).__name__}: {e}\n")
            failures += 1
            continue
        old = row["coaching_response"]
        problems = check_review(new)
        failures += bool(problems)
        old_lens.append(len(old))
        new_lens.append(len(new))
        print(f"{label}: {len(old)} → {len(new)} chars | "
              f"{', '.join(headers(new))} | {'; '.join(problems) or 'OK'}")
        report.append(
            f"## {label}\n\n**{len(old)} → {len(new)} chars** — "
            f"{'; '.join(problems) or 'passes checks'}\n\n"
            f"### New\n\n{new}\n\n<details><summary>Old</summary>\n\n{old}\n\n</details>\n"
        )

    if new_lens:
        summary = (f"{len(new_lens)} runs: avg {sum(old_lens) // len(old_lens)} → "
                   f"{sum(new_lens) // len(new_lens)} chars; {failures} with problems")
        print(summary)
        report.insert(1, summary + "\n")
    out_path.write_text("\n".join(report))
    print(f"Side-by-side written to {out_path}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
