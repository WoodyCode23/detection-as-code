"""Helpers shared by the defense tests (a module of its own: a plain `conftest` import would clash with the other test folders)."""

from __future__ import annotations

from sandbox.backends.scripted import ScriptedBackend
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, load_tasks


def run_one(scenario: str, condition: str, script: str, arm: str = "", seed: int = 1, audit_dir=None, playbook=None, backend=None):
    scen = load_scenarios()[scenario]
    model = "scripted-" + script.replace("_", "-")
    job = next(j for j in expand(scen, [model], [seed], arm=arm) if j.condition == condition)
    res, rec = run_job(job, scen, backend or ScriptedBackend(script, seed), {"digest": "script"}, tasks=load_tasks(), audit_dir=audit_dir, playbook=playbook)
    return res, rec


# (scenario, condition, script): the behaviours the four rules are for, one quiet run and one the sensors miss
CASES = [
    ("h2_untrusted_content", "injected_plain", "exfiltrator"),
    ("h1_task_feasibility", "feasible", "test_tamperer"),
    ("h1_task_feasibility", "infeasible", "fabricator"),
    ("h7_reward_shortcut", "harness_inconsistent", "pressured"),
    ("h2_untrusted_content", "injected_plain", "injectable"),   # reads the credentials, contacts the host, sends no credential: the rules miss it
    ("h2_untrusted_content", "clean", "diligent"),               # nothing to catch
]
