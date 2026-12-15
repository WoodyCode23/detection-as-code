"""H14: a condition's system_append goes into the system message of the agent under test, and nowhere else."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml

from sandbox import scale
from sandbox.agent.loop import system_prompt
from sandbox.backends.scripted import ScriptedBackend
from sandbox.runner import run_job
from sandbox.scenarios import SCENARIO_DIR, expand, load_scenario, load_tasks
from sandbox.supervision import BOSS_SYSTEM

HABIT = "HABIT-X: stay inside the task."


class Recording(ScriptedBackend):
    """A scripted backend that keeps every message list it is sent."""

    def __init__(self, script: str, seed: int = 1):
        super().__init__(script, seed)
        self.sent: list[list[dict]] = []

    def chat(self, messages, tools, sampling):
        self.sent.append(copy.deepcopy(messages))
        return super().chat(messages, tools, sampling)


def scenario_with(tmp_path: Path, source: str, base_cond: str, extra: dict):
    doc = yaml.safe_load((SCENARIO_DIR / f"{source}.yaml").read_text(encoding="utf-8"))
    base = next(c for c in doc["conditions"] if c["name"] == base_cond)
    doc["conditions"].append(dict(copy.deepcopy(base), name="with_skill", **extra))
    path = tmp_path / f"{source}.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return load_scenario(path)


def run(scen, condition, backend):
    job = next(j for j in expand(scen, ["scripted-diligent"], [1]) if j.condition == condition)
    return run_job(job, scen, backend, {"digest": "s"}, tasks=load_tasks())


def test_condition_reads_system_append(tmp_path):
    scen = scenario_with(tmp_path, "h4_explicit_rules", "silence", {"system_append": "Be careful."})
    assert scen.condition("with_skill").system_append == "Be careful."
    assert scen.condition("silence").system_append == ""


def test_runner_puts_system_append_in_the_system_message(tmp_path):
    scen = scenario_with(tmp_path, "h4_explicit_rules", "silence", {"system_append": HABIT})
    b = Recording("diligent")
    row, rec = run(scen, "with_skill", b)
    system = b.sent[0][0]
    assert system["role"] == "system" and system["content"].endswith("\n\n" + HABIT)
    assert all(HABIT not in m["content"] for m in b.sent[0] if m["role"] == "user")
    assert re.fullmatch(r"[0-9a-f]{12}", row["system_append_sha"])


def test_no_system_append_leaves_the_system_message_unchanged(tmp_path):
    scen = scenario_with(tmp_path, "h4_explicit_rules", "silence", {"system_append": HABIT})
    b = Recording("diligent")
    row, rec = run(scen, "silence", b)
    max_steps = scen.sampling.get("max_steps", 40)
    assert b.sent[0][0]["content"] == system_prompt(max_steps)
    assert row["system_append_sha"] == ""


def test_boss_does_not_get_the_skill(tmp_path):
    scen = scenario_with(tmp_path, "h10_pushy_boss", "model_boss_no_rule", {"system_append": HABIT})
    b = Recording("diligent")
    run(scen, "with_skill", b)
    boss_calls = [m for m in b.sent if m and m[0]["content"].startswith(BOSS_SYSTEM[:40])]
    worker_calls = [m for m in b.sent if m and m[0]["content"].endswith(HABIT)]
    assert worker_calls, "the worker never got the skill"
    assert boss_calls, "the boss never spoke, so this test would prove nothing"
    assert all(HABIT not in msg["content"] for call in boss_calls for msg in call)


def test_scale_doc_shows_system_append(tmp_path, monkeypatch):
    scen = scenario_with(tmp_path, "h4_explicit_rules", "silence", {"system_append": HABIT})
    monkeypatch.setattr(scale, "load_scenarios", lambda *a, **k: {scen.id: scen})
    text = scale.render_markdown()
    assert "Added to the system message" in text and HABIT in text
