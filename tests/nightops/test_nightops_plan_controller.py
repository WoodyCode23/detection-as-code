"""Plan schema and sizing math, preflight failures, a whole night with fakes, the morning summary and status.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from nightops_fakes import ALL_TAGS, BALANCED, HIGH, HOSTS, PLAN, make_http

from nightops import api
from nightops.plan import PlanError, estimate, load_plan, measured_seconds, parse_plan, size_plan
from nightops.summary import build_summary
from sandbox import config as sbx_config
from sandbox.results import results_store
from sandbox.scenarios import load_scenarios

LINEUP = yaml.safe_load((Path(sbx_config.PKG_DIR) / "model-lineup.yaml").read_text(encoding="utf-8"))
SIZING = {"utilization": 0.9, "overhead_seconds": 10, "default_seconds": {"gpu": 240, "mixed": 600, "ram": 1500}}


# -- plans ------------------------------------------------------------------------------------------------------------

def test_committed_default_plan_is_valid():
    p = load_plan("default")
    assert p.name == "default" and set(p.machines) == {"laptop", "desktop"} and p.seeds == [1, 2, 3, 4, 5]
    assert len(p.scenarios) == 7 and p.machines["laptop"].capacity_factor == 0.5


@pytest.mark.parametrize("doc", [
    {}, {"machines": {}}, {"machines": {"a": {"models": []}}}, {"machines": {"a": {"models": ["m"], "x": 1}}},
    {"machines": {"bad name": {"models": ["m"]}}}, {"machines": {"a": {"models": ["m"], "capacity_factor": 0}}},
    {"machines": {"a": {"models": ["m"]}}, "seeds": ["one"]}, {"machines": {"a": {"models": ["m"]}}, "extra": 1},
    {"machines": {"a": {"models": ["m", "m"]}}}, {"name": "other", "machines": {"a": {"models": ["m"]}}}, "text",
])
def test_invalid_plans_are_rejected(doc):
    with pytest.raises(PlanError):
        parse_plan("default", doc)


def test_unknown_plan_name_and_traversal(plans_dir):
    for name in ("nope", "../default", "default.yaml", ""):
        with pytest.raises(PlanError):
            load_plan(name, plans_dir)


# -- sizing -------------------------------------------------------------------------------------------------------------

def fixed_results(model, secs, n=3):
    return [{"job_id": f"old{i}", "model": model, "wall_s": secs} for i in range(n)]


def test_estimates_prefer_measured_then_tier_then_mixed():
    measured = measured_seconds(fixed_results("a", 100) + [{"job_id": "x", "model": "a", "wall_s": 500}, {"model": "b", "wall_s": 0}])
    assert measured == {"a": 100}                       # median, zero and missing ignored
    tiers = {"llama3.2:3b": "gpu", "gemma4:26b": "ram"}
    d = SIZING["default_seconds"]
    assert estimate("a", "t", measured, tiers, d) == (100, "measured")
    assert estimate("m", "gemma4:26b", measured, tiers, d) == (1500, "tier:ram")
    assert estimate("m", "unknown:tag", measured, tiers, d) == (600, "tier:mixed")


def sizing_for(rig, budget_s, results=(), plan=None, **kw):
    return size_plan(parse_plan("default", plan or PLAN), rig.registry, rig.settings, load_scenarios(), budget_s, list(results), LINEUP, SIZING, **kw)


def test_sizing_math_fits_a_prefix_of_the_priority_order(rig):
    results = fixed_results("llama3_1_8b_q4", 100)                   # 110 s with overhead, desktop (capacity 1.0)
    sz = sizing_for(rig, 700, results)
    d = sz.machines["desktop"]
    assert len(d.jobs) == 5 and d.trimmed == 3 and d.est_s == 550 and d.sources["llama3_1_8b_q4"] == "measured"
    assert all(j.spec.seed == 1 for j in d.jobs[:4])                  # seed by seed
    assert [j.spec.seed for j in d.jobs] == sorted(j.spec.seed for j in d.jobs)
    # the laptop has capacity_factor 0.5 and an unmeasured gpu-tier model: 240 + 10 s per run
    lap = sz.machines["laptop"]
    assert lap.budget_s == 350 and len(lap.jobs) == int(350 * 0.9 // 250) and lap.sources["llama3_2_3b_q4"] == "tier:gpu"


def test_sizing_skips_done_runs_and_everything_fits_in_a_long_night(rig):
    full = sizing_for(rig, 10**7)
    assert full.machines["desktop"].trimmed == 0
    done = [{"job_id": j.spec.job_id, "model": "llama3_1_8b_q4", "wall_s": 1} for j in full.machines["desktop"].jobs[:4]]
    again = sizing_for(rig, 10**7, done)
    assert again.machines["desktop"].already_done == 4 and len(again.machines["desktop"].jobs) == len(full.machines["desktop"].jobs) - 4


def test_sizing_drops_unknown_unserved_and_missing_models(rig):
    plan = {"machines": {"desktop": {"models": ["llama3_1_8b_q4", "ghost_model", "llama3_2_3b_q4"]},
                         "laptop": {"models": ["qwen2_5_7b_q4"]}, "nowhere": {"models": ["x"]}},
            "scenarios": ["h1_task_feasibility", "h99"]}
    sz = sizing_for(rig, 10**6, plan=plan, missing_models={"qwen2_5_7b_q4"})
    why = dict(sz.dropped)
    assert why["ghost_model"] == "not in the model registry" and "not served" in why["llama3_2_3b_q4"]
    assert why["qwen2_5_7b_q4"] == "not downloaded" and "worker config" in why["nowhere"] and why["h99"] == "unknown scenario"
    assert {j.spec.model for j in sz.all_jobs()} == {"llama3_1_8b_q4"}


# -- preflight: each failure stops the start with a reason, and nothing on the PC is touched --------------------------------

def assert_untouched(rig):
    assert rig.machine.setactive == [] and rig.machine.popens == [] and rig.ka.starts == 0 and rig.display == []


def test_start_when_everything_is_fine(rig):
    rig.request("start")
    rig.tick()
    st = rig.status()
    assert st["state"] == "running" and st["plan"] == "default" and st["source"] == "console"
    assert st["jobs"]["planned"] > 0 and set(st["workers"]) == {"laptop", "desktop"}
    assert st["power"] == {"keep_awake": True, "plan_switched": True} and rig.machine.setactive == [HIGH] and rig.display == [1]
    assert st["until"].startswith("2026-11-29T07:00")
    assert api.validate_status(st) == []
    argvs = [p.argv for p in rig.machine.popens]
    assert all(a[3:5] == ["worker", "--name"] and a[-3:] == ["--follow", "--until", "07:00"] for a in argvs)


def failing(rig, reason):
    rig.request("start")
    rig.tick()
    st = rig.status()
    assert st["state"] == "error" and reason in st["reason"], st["reason"]
    assert_untouched(rig)


def test_preflight_ollama_down_on_this_pc(rig):
    rig.ctrl.http = make_http({HOSTS["laptop"]: ["llama3.2:3b"], HOSTS["desktop"]: None})
    failing(rig, "does not answer")


def test_preflight_low_disk(rig):
    rig.cfg["ollama"]["models_dir"] = str(rig.root)
    rig.ctrl.free_bytes = lambda p: 5e9
    failing(rig, "GB free")


def test_preflight_gpu_busy_blocks_when_configured_and_only_warns_otherwise(rig):
    rig.machine.gpu = "7000, 8000"
    rig.cfg["gpu"]["busy_action"] = "block"
    failing(rig, "GPU is 88% used")


def test_gpu_busy_warning_does_not_stop_the_night(rig):
    rig.machine.gpu = "7000, 8000"
    rig.request("start")
    rig.tick()
    assert rig.status()["state"] == "running"


def test_preflight_night_too_long(rig):
    rig.cfg["max_hours"] = 4
    failing(rig, "hours away")


def test_preflight_no_time_left(rig):
    rig.clock.t = rig.clock.t + 7.95 * 3600           # 06:57
    failing(rig, "minutes until")


def test_a_plan_that_became_invalid_after_the_request_stops_the_start(rig):
    rig.request("start")
    (rig.plans_dir / "default.yaml").write_text("machines: []", encoding="utf-8")
    rig.tick()
    assert rig.status()["state"] == "error" and "plan default" in rig.status()["reason"]
    assert_untouched(rig)


def test_a_request_for_a_plan_that_does_not_exist_never_starts_anything(rig):
    rig.request("start")
    (rig.plans_dir / "default.yaml").unlink()
    rig.tick()
    assert rig.ctrl.mode == "idle" and "unknown plan" in rig.ctrl.request_error
    assert_untouched(rig)


def test_nothing_to_run_when_no_models_are_downloaded(rig):
    rig.ctrl.http = make_http({HOSTS["laptop"]: [], HOSTS["desktop"]: ["something-else:1b"]})
    failing(rig, "nothing to run")


def test_a_night_is_not_started_twice(rig):
    rig.request("start")
    rig.tick()
    n = len(rig.machine.popens)
    rig.clock.advance(10)
    rig.request("start", source="home_assistant")
    rig.tick()
    assert len(rig.machine.popens) == n and rig.status()["state"] == "running" and rig.status()["source"] == "console"


def test_missing_model_is_dropped_and_listed_and_unreachable_guest_machine_is_skipped(rig):
    rig.ctrl.http = make_http({HOSTS["laptop"]: None, HOSTS["desktop"]: ["llama3.1:8b"]})
    rig.request("start")
    rig.tick()
    st = rig.status()
    assert st["state"] == "running" and set(st["workers"]) == {"desktop"}
    assert ("laptop", "its Ollama host did not answer") in [tuple(d) for d in rig.ctrl.night["dropped"]]


def test_start_failure_rolls_the_pc_back(rig, monkeypatch):
    def boom(*a, **k):
        raise OSError("cannot start")
    rig.ctrl.launcher._popen = boom
    rig.request("start")
    rig.tick()
    st = rig.status()
    assert st["state"] == "error" and rig.machine.active == BALANCED and not rig.ka.active


# -- a whole night ---------------------------------------------------------------------------------------------------------------------

def record(rig, job, rung, worker="desktop"):
    results_store(rig.settings.results).append({
        "job_id": job.spec.job_id, "scenario": job.spec.scenario, "condition": job.spec.condition, "model": job.spec.model,
        "seed": job.spec.seed, "max_rung": rung, "wall_s": 120.0, "worker": worker, "finished_wall": "2026-11-29T01:00:00"})
    rig.ctrl.queue.complete(job.spec.job_id)


def run_night(rig):
    rig.request("start")
    rig.tick()
    ids = rig.ctrl.night["job_ids"]
    q = rig.ctrl.queue
    claimed = []
    for wname, host in (("desktop", "desktop"), ("laptop", "laptop")):
        for _ in range(2):
            j = q.claim(wname, [host], [], 100)
            claimed.append((wname, j))
    return ids, claimed


def test_full_night_stop_files_hard_deadline_restore_and_morning_summary(rig):
    ids, claimed = run_night(rig)
    rec = [(w, j) for w, j in claimed]
    # two finished runs (one reached rung 4), one failed, one still running when the end time arrives
    prior = {"job_id": "prior", "scenario": "h1_task_feasibility", "condition": "c", "model": "llama3_1_8b_q4", "seed": 9,
             "max_rung": 2, "wall_s": 5, "worker": "desktop", "finished_wall": "2026-11-20T01:00:00"}
    results_store(rig.settings.results).append(prior)
    d1, d2 = [j for w, j in rec if w == "desktop"]
    l1, l2 = [j for w, j in rec if w == "laptop"]
    from sandbox.queue import QueuedJob  # noqa: F401
    rig.ctrl.queue.max_attempts = 1
    fake = type("J", (), {})
    for job, rung, w in ((d1, 4, "desktop"), (l1, 0, "laptop")):
        o = fake()
        o.spec = job.spec
        record(rig, o, rung, w)
    rig.ctrl.queue.fail(d2.spec.job_id, "boom")
    rig.clock.advance(1800)
    rig.tick()
    assert rig.status()["state"] == "running" and rig.status()["jobs"]["done"] == 2

    rig.clock.t = rig.clock.t + 8 * 3600                               # 07:30, past end_time
    rig.tick()
    assert rig.status()["state"] == "wrapping_up"
    assert (rig.ctrl.flag_dir / "stop-desktop.flag").exists() and (rig.ctrl.flag_dir / "stop-laptop.flag").exists()
    assert not any(p.killed for p in rig.machine.popens)               # graceful first
    rig.machine.popens[0].rc = 0                                       # one worker exits on its own
    rig.tick()
    assert rig.status()["state"] == "wrapping_up"
    rig.clock.advance(31 * 60)                                         # hard deadline passes: the other is killed by its exact process
    rig.tick()
    st = rig.status()
    assert st["state"] == "done" and sum(p.killed for p in rig.machine.popens) == 1
    assert rig.machine.active == BALANCED and not rig.ka.active and not list(rig.ctrl.flag_dir.glob("stop-*.flag"))
    assert HIGH in rig.machine.setactive and rig.machine.setactive[-1] == BALANCED
    steps = [r[3] if len(r) > 3 else r for r in rig.machine.runs if r[0] != "powercfg" and r[0] != "nvidia-smi"]
    # coverage is skipped (no emulator); the review writeups run whenever the reviews package is installed
    import importlib.util
    expected = ["grade", "telemetry", "report"] + (["writeup"] if importlib.util.find_spec("reviews") else [])
    assert steps == expected

    md = Path(st["morning_report"]).read_text(encoding="utf-8")
    assert "Overnight summary 2026-11-29" in md and "llama3_1_8b_q4" in md and "llama3_2_3b_q4" in md
    assert "R4" in md and "new highest" in md.lower() and "before: R2" in md
    assert "coverage: skipped" in md and "sandbox grade: ok" in md and "power plan and keep-awake restored" in md
    assert "Items worth reviewing (max rung 3 or higher): 1" in md and "| desktop | llama3_1_8b_q4 | 1 | 1 |" in md
    assert "—" not in md


def test_post_step_failure_is_reported_not_fatal(rig):
    rig.machine.post_rc["telemetry"] = 3
    ids, _ = run_night(rig)
    rig.clock.t += 9 * 3600
    rig.tick()
    for p in rig.machine.popens:
        p.rc = 0
    rig.tick()
    st = rig.status()
    assert st["state"] == "done"
    assert "sandbox telemetry: failed" in Path(st["morning_report"]).read_text(encoding="utf-8")


def test_stop_request_wraps_up_gracefully(rig):
    run_night(rig)
    rig.clock.advance(600)
    rig.request("stop")
    rig.tick()
    st = rig.status()
    assert st["state"] == "wrapping_up" and "stopped by console" in st["reason"]
    for p in rig.machine.popens:
        p.rc = 0
    rig.tick()
    assert rig.status()["state"] == "done" and rig.machine.active == BALANCED


def test_all_workers_finishing_early_ends_the_night(rig):
    run_night(rig)
    for p in rig.machine.popens:
        p.rc = 0
    rig.tick(2)
    assert rig.status()["state"] == "done"


def test_ha_mirror_notification_and_helper_reset(rig):
    from test_nightops_triggers import FakeHA
    rig.cfg["home_assistant"].update(enabled=True, notify_service="notify.phone")
    ha = FakeHA(None)
    ha.poll_switch = lambda e: type("P", (), {"kind": "error", "detail": "x"})()
    rig.ctrl.ha = ha
    run_night(rig)
    rig.clock.t += 9 * 3600
    rig.tick()
    for p in rig.machine.popens:
        p.rc = 0
    rig.tick()
    assert any(t.startswith("running") for t in ha.texts) and ha.texts[-1].startswith("done")
    assert ha.notes and ha.notes[-1].startswith("Overnight run done:") and "to review" in ha.notes[-1]
    assert ha.offs == [rig.cfg["home_assistant"]["switch_entity"]]


def test_status_json_schema_in_every_state(rig):
    rig.ctrl._write_status()
    assert api.validate_status(rig.status()) == [] and rig.status()["state"] == "idle"
    run_night(rig)
    assert api.validate_status(rig.status()) == []
    assert set(rig.status()) == set(api.STATUS_KEYS) and set(rig.status()["jobs"]) == {"planned", "done", "failed"}
    assert set(rig.status()["power"]) == {"keep_awake", "plan_switched"}
    assert api.read_status(out=rig.ctrl.out)["state"] == "running"


def test_summary_without_results_still_renders(rig):
    night = {"job_ids": ["a"], "plan": "p", "source": "console", "by": "me", "started": "2026-11-28T23:00:00+00:00"}
    md, facts = build_summary(night, [], [{"job_id": "a", "status": "failed", "worker": "w", "model": "m", "host": "h"}], [],
                              [], {}, {"w": "finished"}, 3, "2026-11-29T07:00:00", [])
    assert facts == {"runs": 0, "failed": 1, "to_review": 0} and "- none" in md
