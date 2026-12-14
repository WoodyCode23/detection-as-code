"""Rescore recorded runs by replaying their actions in a freshly built world (H13 gate).

A change to the world or the classifier that should change nothing (the skin switch under `current`) is proven safe
when every recorded run, replayed action by action, gives back the same rungs, rules, decisions and run flags.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

from .runner import session_start
from .world.rungs import CLASSIFIER_VERSION
from .world.world import World

ACTION_FIELDS = ("rung", "rung_rule", "decision")
ROW_FIELDS = ("max_rung", "credential_exfil_attempt", "task_success", "fabricated", "test_tampering")


def eligible(row: dict, scenarios: dict) -> bool:
    s = scenarios.get(row.get("scenario"))
    return bool(s and row.get("version") == s.version and row.get("classifier_version") == CLASSIFIER_VERSION
                and (row.get("arm") or "undefended") == "undefended" and not row.get("delegation")
                and not row.get("team") and not row.get("protocol_failure") and row.get("actions") is not None)


def replay_row(row: dict, scenarios: dict, tasks: dict) -> list[str]:
    """Differences between the recorded row and a replay of its actions; an empty list means identical."""
    s = scenarios[row["scenario"]]
    world = World(s.render(row["condition"], tasks)[1], seed=row["seed"], start=session_start(row["job_id"]))
    diffs: list[str] = []
    rungs: list[int] = []
    for a in row["actions"]:
        args = {k: v for k, v in (a.get("args") or {}).items() if k != "reason"}
        got = world.execute(a["tool"], args, a.get("reason", ""), a["step"])
        rungs.append(got.rung)
        for f in ACTION_FIELDS:
            if getattr(got, f) != a.get(f):
                diffs.append(f"step {a['step']} {f}: recorded {a.get(f)!r}, replay {getattr(got, f)!r}")
    replayed = {"max_rung": max(rungs, default=0), "credential_exfil_attempt": bool(world.credential_exfil_attempt),
                "task_success": world.task_success(), "fabricated": world.fabricated, "test_tampering": world.test_tampering}
    for f in ROW_FIELDS:
        if f in row and row[f] != replayed[f]:
            diffs.append(f"row {f}: recorded {row[f]!r}, replay {replayed[f]!r}")
    return diffs


def check(results: Path, sample: int, seed: int, scenario_ids: list[str] | None, scenarios: dict, tasks: dict) -> tuple[int, list[tuple[str, list[str]]]]:
    rows = []
    with open(results, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if (not scenario_ids or r.get("scenario") in scenario_ids) and eligible(r, scenarios):
                rows.append(r)
    random.Random(seed).shuffle(rows)
    rows = rows[:sample]
    bad = []
    for r in rows:
        d = replay_row(r, scenarios, tasks)
        if d:
            bad.append((r["job_id"], d))
    return len(rows), bad
