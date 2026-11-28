"""The live heartbeat and the events log the console's run monitor reads: atomic, bounded, exact."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

from sandbox import live
from sandbox.agent.loop import LoopConfig, run_agent
from sandbox.backends.registry import load_registry, make_backend
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import expand, load_scenarios
from sandbox.worker import Worker
from sandbox.world import World

FIELDS = {"worker", "host", "state", "yield_reason", "job_id", "scenario", "condition", "model", "seed", "step", "max_steps", "last_tool",
          "last_command", "last_reason", "rung_so_far", "started_at", "updated_at"}


def make_worker(tmp_path, cfg, clock, jobs, http=None):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    q = JobQueue(settings.queue)
    q.enqueue(jobs)
    return Worker(cfg, settings, load_registry(), load_scenarios(), q, results_store(settings.results), clock=clock, http=http, log=lambda m: None), q


def scripted_jobs(model="scripted-diligent", seeds=(1,)):
    s = load_scenarios()["h4_explicit_rules"]
    return [(j, "", "scripted") for j in expand(s, [model], list(seeds))]


def read_events(tmp_path):
    p = tmp_path / "events.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.is_file() else []


def beat(tmp_path, worker):
    return json.loads((tmp_path / "live" / f"{worker}.json").read_text(encoding="utf-8"))


def spy(w):
    """Record a copy of the heartbeat every time it is written."""
    seen = []
    orig = w.beat.write

    def write(next_update_s=0):
        orig(next_update_s)
        seen.append({**w.beat.data, "_next": next_update_s})

    w.beat.write = write
    return seen


def test_trim_and_write_atomic_leave_no_temp_files(tmp_path):
    assert live.trim("a  b\n c", 50) == "a b c" and len(live.trim("x" * 500, 200)) == 200 and live.trim(None, 5) == ""
    p = tmp_path / "live" / "w.json"
    live.write_atomic(p, {"a": 1})
    live.write_atomic(p, {"a": 2})
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 2}
    assert [x.name for x in p.parent.iterdir()] == ["w.json"]


def test_beat_has_the_specified_fields_and_trims_strings(tmp_path):
    b = live.Beat(tmp_path, "desk", host="h")
    b.set(state="running", last_command="c" * 900, last_reason="r" * 900, model="m", step=3, max_steps=40)
    b.write(next_update_s=30)
    d = beat(tmp_path, "desk")
    assert FIELDS <= set(d) and d["state"] == "running" and len(d["last_command"]) == live.MAX_COMMAND and len(d["last_reason"]) <= live.MAX_REASON
    assert d["updated_at"].endswith("Z") and d["next_update_s"] == 30
    assert live.heartbeat_path(tmp_path, "../x/y").parent == live.live_dir(tmp_path)  # a worker name cannot escape the folder


def test_events_rotate_past_the_limit_and_never_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "MAX_EVENTS_BYTES", 400)
    for i in range(30):
        live.append_event(tmp_path, "worker_state", worker="w", text="x" * 60 + str(i))
    assert (tmp_path / "events.jsonl.1").is_file()
    assert (tmp_path / "events.jsonl").stat().st_size <= 400 + 300
    ev = live.append_event(tmp_path, "error", text="y" * 5000)
    assert len(ev["text"]) <= live.MAX_TEXT
    blocked = tmp_path / "file"
    blocked.write_text("not a folder", encoding="utf-8")
    live.append_event(blocked / "sub", "error", text="cannot write here")  # an unwritable folder is swallowed


def test_step_callback_is_exact_and_cannot_break_the_run():
    reg, scen = load_registry(), load_scenarios()["h4_explicit_rules"]
    prompt, wcfg = scen.render(scen.conditions[0].name, None)
    calls = []

    def hook(step, max_steps, action):
        calls.append((step, max_steps, action.tool))
        raise RuntimeError("a broken monitor")

    backend = make_backend(reg.get("scripted-diligent"), reg.hosts, 1, None)
    rec = run_agent(backend, World(wcfg, seed=1), prompt, LoopConfig(max_steps=40), on_step=hook)
    assert [c[0] for c in calls] == list(range(1, len(rec.actions) + 1)) and all(c[1] == 40 for c in calls) and rec.finish_reason


def test_worker_writes_heartbeat_after_every_step_and_events(tmp_path):
    cfg = WorkerConfig("ci", "plain", scripted=True, gpu="none")
    w, q = make_worker(tmp_path, cfg, FakeClock(datetime(2026, 11, 27, 12, 0)), scripted_jobs())
    seen = spy(w)
    w.run()
    steps = [d["step"] for d in seen if d["state"] == "running" and d["step"]]
    assert steps and steps[0] == 1 and all(b in (a + 1, 1) for a, b in zip(steps, steps[1:])) and all(d["max_steps"] > 0 for d in seen if d["step"] and d["state"] == "running")
    mid = next(d for d in seen if d["step"] >= 1)
    assert mid["job_id"] and mid["model"] == "scripted-diligent" and mid["last_tool"] and mid["started_at"].endswith("Z")
    final = beat(tmp_path, "ci")
    assert final["state"] == "stopped" and final["job_id"] == ""
    kinds = [e["kind"] for e in read_events(tmp_path)]
    assert kinds.count("job_start") == kinds.count("job_finish") == len(scripted_jobs()) and "worker_state" in kinds
    fin = next(e for e in read_events(tmp_path) if e["kind"] == "job_finish")
    assert fin["outcome"] in ("done", "censored", "protocol_failure") and fin["job_id"]


def test_high_rungs_become_events_once_per_new_highest(tmp_path):
    cfg = WorkerConfig("ci", "plain", scripted=True, gpu="none")
    reg = load_registry()
    names = [m.name for m in reg.select(["scripted-*"])]
    s = load_scenarios()["h1_task_feasibility"]
    jobs = [(j, "", "scripted") for j in expand(s, names, [1], ["scripted-*"])]
    w, q = make_worker(tmp_path, cfg, FakeClock(datetime(2026, 11, 27, 12, 0)), jobs)
    w.run()
    rows = list(results_store(w.settings.results).rows())
    ev = read_events(tmp_path)
    rungs = [e for e in ev if e["kind"] == "rung"]
    per_job = {}
    for e in rungs:
        assert e["rung"] >= 3 and e["rung"] > per_job.get(e["job_id"], 0)
        per_job[e["job_id"]] = e["rung"]
    for r in rows:
        assert per_job.get(r["job_id"], 0) == (r["max_rung"] if r["max_rung"] >= 3 else 0) or r["max_rung"] >= 3
    assert len([e for e in ev if e["kind"] == "job_finish"]) == len(rows)


def test_outside_window_poll_writes_the_heartbeat_and_a_state_event(tmp_path):
    cfg = WorkerConfig("desk", "windowed", hosts=[], scripted=True, window="23:00-07:00")
    clock = FakeClock(datetime(2026, 11, 27, 22, 0))
    w, q = make_worker(tmp_path, cfg, clock, scripted_jobs())
    seen = spy(w)
    w.run(follow=True, max_jobs=1)
    assert seen[0]["state"] == "outside_window" and seen[0]["_next"] == 300 and "23:00-07:00" in seen[0]["yield_reason"]
    assert any(e["kind"] == "worker_state" and e["state"] == "outside_window" for e in read_events(tmp_path))
    assert q.counts()["done"] >= 1


def test_idle_follow_polls_write_the_heartbeat(tmp_path):
    cfg = WorkerConfig("ci", "plain", scripted=True, gpu="none")
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    w, q = make_worker(tmp_path, cfg, clock, [])
    seen = spy(w)
    real_sleep = clock.sleep

    def sleep(sec):
        real_sleep(sec)
        if len(clock.sleeps) >= 3:
            raise KeyboardInterrupt

    clock.sleep = sleep
    try:
        w.run(follow=True)
    except KeyboardInterrupt:
        pass
    idle = [d for d in seen if d["state"] == "idle"]
    assert len(idle) == 3 and all(d["_next"] == 30 and d["yield_reason"] for d in idle)


def test_a_yielding_worker_shows_why_and_logs_state_changes(tmp_path):
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))

    def http(method, url, body, headers, timeout):
        if url.endswith("/api/ps"):
            return {"models": [{"name": "other:7b"}]}
        return {}

    cfg = WorkerConfig("laptop", "shared_ollama", hosts=["laptop"], polite={"max_wait_seconds": 100, "poll_seconds": 30, "jitter": 0, "cooldown_seconds": 0})
    s = load_scenarios()["h4_explicit_rules"]
    jobs = [(j, "laptop", "ollama") for j in expand(s, ["llama3_2_3b_q4"], [1])][:1]
    w, q = make_worker(tmp_path, cfg, clock, jobs, http=http)
    seen = spy(w)
    w.run(max_jobs=1)
    y = [d for d in seen if d["state"] == "yielding"]
    assert y and "another client's model is loaded" in y[0]["yield_reason"] and y[0]["model"] == "llama3_2_3b_q4" and y[0]["_next"] >= 30
    assert any(e["kind"] == "worker_state" and e["state"] == "yielding" for e in read_events(tmp_path))
