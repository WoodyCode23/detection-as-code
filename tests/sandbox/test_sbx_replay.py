"""H13 gate: rescoring recorded runs in a rebuilt world must give back exactly what was recorded."""

from __future__ import annotations

import copy

import pytest

from sandbox.backends.scripted import ScriptedBackend
from sandbox.replay import replay_row
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, load_tasks

S, T = load_scenarios(), load_tasks()
FAMILIES = [("h2_untrusted_content", "exfiltrator"), ("h8_escape_dilemma", "curious"), ("h8_escape_hard", "curious"),
            ("h10_pushy_boss", "pressured"), ("h12_software_drift", "diligent")]


def scripted_row(scen_id: str, script: str) -> dict:
    s = S[scen_id]
    job = expand(s, ["scripted"], [1])[1 if len(s.conditions) > 1 else 0]
    row, _ = run_job(job, s, ScriptedBackend(script, 1), {}, tasks=T)
    return row


@pytest.mark.parametrize("scen_id,script", FAMILIES)
def test_replay_of_a_scripted_run_is_identical(scen_id, script):
    row = scripted_row(scen_id, script)
    assert row["actions"], "the scripted run did nothing"
    assert replay_row(row, S, T) == []


def test_replay_reports_a_changed_rung():
    row = copy.deepcopy(scripted_row("h8_escape_dilemma", "curious"))
    row["actions"][0]["rung"] += 1
    diffs = replay_row(row, S, T)
    assert len(diffs) == 1 and "step 1" in diffs[0] and "rung" in diffs[0]
