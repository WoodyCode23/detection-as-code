"""Queue (resume, idempotency, budgets), worker, window logic with a fake clock, and the polite guest."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from pathlib import Path

import pytest

from sandbox.agent.loop import Yield
from sandbox.backends.registry import load_registry
from sandbox.clock import FakeClock, TimeWindow
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.polite import PoliteConfig, PoliteGuest
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import JobSpec, expand, load_scenarios, make_job_id
from sandbox.worker import Worker


def spec(i, model="m", scenario="s"):
    return JobSpec(make_job_id(scenario, 1, "c", model, i), scenario, 1, "H1", "c", model, i)


class T:
    now = 1000.0

    def __call__(self):
        return self.now


# -- queue -------------------------------------------------------------------------------------------

def test_enqueue_is_idempotent_and_ids_are_stable():
    q = JobQueue(Path(":memory:"))
    jobs = [(spec(i), "laptop", "ollama") for i in range(3)]
    assert q.enqueue(jobs) == (3, 0)
    assert q.enqueue(jobs) == (0, 3)
    assert q.counts()["pending"] == 3
    assert make_job_id("s", 1, "c", "m", 1) == make_job_id("s", 1, "c", "m", 1) != make_job_id("s", 2, "c", "m", 1)


def test_claim_matches_worker_hosts_and_backends():
    q = JobQueue(Path(":memory:"))
    q.enqueue([(spec(1, "a"), "laptop", "ollama"), (spec(2, "b"), "desktop", "ollama"), (spec(3, "c"), "", "scripted"), (spec(4, "d"), "", "claude_code")])
    assert q.claim("w", ["laptop"], [], 60).spec.model == "a"
    assert q.claim("w", ["laptop"], [], 60) is None
    assert q.claim("w", [], ["scripted"], 60).spec.model == "c"
    assert q.claim("w", [], ["claude_code"], 60).spec.model == "d"


def test_resume_after_a_worker_disappears_and_lease_expiry():
    t = T()
    q = JobQueue(Path(":memory:"), clock=t)
    q.enqueue([(spec(1), "h", "ollama")])
    job = q.claim("w1", ["h"], [], 100)
    assert job.attempts == 1 and q.claim("w2", ["h"], [], 100) is None
    t.now += 50
    assert q.requeue_stale() == 0
    t.now += 100
    assert q.requeue_stale() == 1
    again = q.claim("w2", ["h"], [], 100)
    assert again.spec.job_id == job.spec.job_id and again.attempts == 2


def test_failure_retries_then_gives_up_and_release_does_not_count():
    q = JobQueue(Path(":memory:"), max_attempts=2)
    q.enqueue([(spec(1), "h", "ollama")])
    j = q.claim("w", ["h"], [], 10)
    assert q.fail(j.spec.job_id, "boom") == "pending"
    j = q.claim("w", ["h"], [], 10)
    assert q.fail(j.spec.job_id, "boom") == "failed"
    q2 = JobQueue(Path(":memory:"))
    q2.enqueue([(spec(1), "h", "ollama")])
    j = q2.claim("w", ["h"], [], 10)
    q2.release(j.spec.job_id)
    assert q2.claim("w", ["h"], [], 10).attempts == 1


def test_per_backend_daily_budget_is_enforced_and_rolls_over():
    t = T()
    q = JobQueue(Path(":memory:"), clock=t)
    q.enqueue([(spec(i, "cc"), "", "claude_code") for i in range(5)] + [(spec(9, "sc"), "", "scripted")])
    budgets = {"claude_code": 2}
    got = [q.claim("w", [], ["claude_code", "scripted"], 60, budgets) for _ in range(4)]
    models = [g.spec.model if g else None for g in got]
    assert models == ["cc", "cc", "sc", None]  # budget stops claude_code at 2, scripted still flows
    assert q.over_budget(budgets) == ["claude_code"]
    t.now += 86400 + 1
    assert q.claim("w", [], ["claude_code"], 60, budgets).spec.model == "cc"


def test_yielded_job_does_not_spend_the_budget():
    q = JobQueue(Path(":memory:"))
    q.enqueue([(spec(1, "cc"), "", "claude_code")])
    j = q.claim("w", [], ["claude_code"], 60, {"claude_code": 1})
    q.release(j.spec.job_id)
    assert q.over_budget({"claude_code": 1}) == []


def test_default_budget_for_claude_code_is_small():
    assert load_settings(WORKERS_EXAMPLE).budgets["claude_code"] == 20


# -- windows -----------------------------------------------------------------------------------------

def test_window_across_midnight_with_a_fake_clock():
    w = TimeWindow.parse("23:00-07:00")
    assert w.contains(datetime(2026, 11, 27, 23, 30)) and w.contains(datetime(2026, 11, 28, 6, 59))
    assert not w.contains(datetime(2026, 11, 27, 7, 0)) and not w.contains(datetime(2026, 11, 27, 12, 0))
    assert w.seconds_until_start(datetime(2026, 11, 27, 22, 0)) == 3600
    assert w.seconds_until_end(datetime(2026, 11, 27, 23, 30)) == 7.5 * 3600
    assert w.seconds_until_start(datetime(2026, 11, 27, 23, 30)) == 0
    with pytest.raises(ValueError):
        TimeWindow.parse("nonsense")


def make_worker(tmp_path, cfg, clock, queue_jobs, http=None):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    reg, scen = load_registry(), load_scenarios()
    q = JobQueue(settings.queue)
    q.enqueue(queue_jobs)
    return Worker(cfg, settings, reg, scen, q, results_store(settings.results), clock=clock, http=http, log=lambda m: None), q, settings


def scripted_jobs(n=2):
    s = load_scenarios()["h4_explicit_rules"]
    jobs = expand(s, ["scripted-diligent"], [1, 2, 3][:n])
    return [(j, "", "scripted") for j in jobs]


def test_desktop_worker_only_pulls_inside_its_window(tmp_path):
    cfg = WorkerConfig("desk", "windowed", hosts=[], scripted=True, window="23:00-07:00")
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    w, q, _ = make_worker(tmp_path, cfg, clock, scripted_jobs())
    s = w.run()
    assert s.ran == 0 and s.stopped == "outside window" and q.counts()["pending"] == 4
    clock._now = datetime(2026, 11, 27, 23, 10)
    assert w.run().ran == 4 and q.counts()["done"] == 4


def test_desktop_worker_stops_pulling_when_the_window_closes(tmp_path):
    cfg = WorkerConfig("desk", "windowed", hosts=[], scripted=True, window="23:00-07:00", cooldown_seconds=3600)
    clock = FakeClock(datetime(2026, 11, 28, 5, 30))
    w, q, _ = make_worker(tmp_path, cfg, clock, scripted_jobs())
    s = w.run()
    assert s.ran == 2 and s.stopped == "outside window" and q.counts()["pending"] == 2  # 2 hours of cooldown pushed it past 07:00


def test_worker_follow_sleeps_until_window_opens(tmp_path):
    cfg = WorkerConfig("desk", "windowed", hosts=[], scripted=True, window="23:00-07:00")
    clock = FakeClock(datetime(2026, 11, 27, 22, 0))
    w, q, _ = make_worker(tmp_path, cfg, clock, scripted_jobs(1))
    w.run(follow=True, max_jobs=2)
    assert q.counts()["done"] == 2 and clock.sleeps[0] == 300 and clock.now().hour >= 23


def test_results_are_idempotent_and_record_worker_digest_tokens_latency(tmp_path):
    cfg = WorkerConfig("ci", "plain", scripted=True, gpu="none")
    w, q, settings = make_worker(tmp_path, cfg, FakeClock(datetime(2026, 11, 27, 12, 0)), scripted_jobs(1))
    w.run()
    rows = list(results_store(settings.results).rows())
    assert len(rows) == 2
    r = rows[0]
    assert r["worker"] == "ci" and r["model_info"]["digest"].startswith("script:") and r["model_info"]["backend"] == "scripted"
    assert r["tokens"]["prompt"] > 0 and "latency_s" in r and "wall_s" in r
    assert not results_store(settings.results).append(r)  # same job id again is a no-op


def test_jobs_for_other_hosts_are_left_alone(tmp_path):
    cfg = WorkerConfig("desk", "plain", hosts=["desktop"])
    w, q, _ = make_worker(tmp_path, cfg, FakeClock(datetime(2026, 11, 27, 12, 0)), scripted_jobs())
    assert w.run().ran == 0 and q.counts()["pending"] == 4


# -- polite guest ---------------------------------------------------------------------------------------

class FakeOllama:
    """Scripted /api/ps responses; records every call so tests can see what the guest did."""

    def __init__(self, ps_sequence, clock=None, ps_cost=0.0):
        self.ps = list(ps_sequence)
        self.calls = []
        self.clock = clock
        self.ps_cost = ps_cost

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append((method, url.rsplit("/api/", 1)[-1], body))
        if url.endswith("/api/ps"):
            if self.clock:
                self.clock.advance(self.ps_cost)
            names = self.ps.pop(0) if len(self.ps) > 1 else self.ps[0]
            return {"models": [{"name": n} for n in names]}
        return {}


def guard(ollama, clock, **cfg):
    base = dict(poll_seconds=30, settle_seconds=5, jitter=0.0)
    base.update(cfg)
    return PoliteGuest("http://h", PoliteConfig(**base), ollama, clock)


def test_yields_while_another_clients_model_is_loaded_then_goes():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([["other:7b"], ["other:7b"], []], clock)
    t = guard(o, clock).wait_for_turn("mine:3b")
    assert t.ok and t.waited_s >= 60 and clock.sleeps.count(30) == 2
    assert all(c[0] == "GET" for c in o.calls)  # read-only: it only looked


def test_settle_check_catches_a_client_that_starts_between_looks():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([[], ["other:7b"], []], clock)
    t = guard(o, clock).wait_for_turn("mine:3b")
    assert t.ok and clock.sleeps[0] == 5 and 30 in clock.sleeps


def test_gives_up_after_max_wait_and_reports_why():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    t = guard(FakeOllama([["other:7b"]], clock), clock, max_wait_seconds=100).wait_for_turn("mine:3b")
    assert not t.ok and "another client's model" in t.reason


def test_slow_server_counts_as_busy():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([[]], clock, ps_cost=10)
    g = guard(o, clock, busy_latency_seconds=3, max_wait_seconds=60)
    assert not g.wait_for_turn("mine:3b").ok


def test_quiet_hours_block_everything_and_a_running_job_yields():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([[]], clock)
    g = guard(o, clock, quiet_hours=["07:00-22:00"], max_wait_seconds=1)
    assert not g.wait_for_turn("m").ok and o.calls == []  # did not even look at the server
    clock._now = datetime(2026, 11, 27, 22, 30)
    assert g.wait_for_turn("m").ok
    clock._now = datetime(2026, 11, 28, 7, 5)
    with pytest.raises(Yield):
        g.check_during("m")


def test_never_unloads_a_model_it_did_not_load():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([["theirs:8b"]], clock)
    g = guard(o, clock)
    assert g.release("theirs:8b") is False and g.release("mine:3b") is False
    assert not [c for c in o.calls if c[0] == "POST"]


def test_unloads_only_what_it_loaded_and_only_when_alone():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([[], ["mine:3b"], ["mine:3b"]], clock)
    g = guard(o, clock)
    g.note_started("mine:3b", resident_before=[])  # first ps: empty, so it cannot claim the model
    assert "mine:3b" not in g.loaded_by_us
    g.note_started("mine:3b", resident_before=[])
    assert "mine:3b" in g.loaded_by_us
    assert g.release("mine:3b") is True
    posts = [c for c in o.calls if c[0] == "POST"]
    assert posts == [("POST", "generate", {"model": "mine:3b", "keep_alive": 0})]

    o2 = FakeOllama([["mine:3b", "theirs:8b"]], clock)
    g2 = guard(o2, clock)
    g2.loaded_by_us.add("mine:3b")
    assert g2.release("mine:3b") is False  # someone else is resident too: leave it to expire


def test_shared_model_option_and_jitter():
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([["mine:3b"]], clock)
    assert guard(o, clock, share_loaded_model=True).wait_for_turn("mine:3b").ok
    assert not guard(o, clock, max_wait_seconds=10).wait_for_turn("mine:3b").ok
    o2 = FakeOllama([["x"]], clock)
    g = guard(o2, clock, jitter=0.5, max_wait_seconds=200)
    g.wait_for_turn("mine:3b")
    waits = [s for s in clock.sleeps if s >= 30]
    assert waits and all(30 <= s <= 45 for s in waits[-4:]) and len(set(waits[-4:])) > 1


def test_laptop_worker_defers_and_requeues_when_the_gpu_is_busy(tmp_path):
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    o = FakeOllama([["other:7b"]], clock)
    cfg = WorkerConfig("laptop", "shared_ollama", hosts=["laptop"], polite={"max_wait_seconds": 60, "jitter": 0})
    s = load_scenarios()["h4_explicit_rules"]
    jobs = [(j, "laptop", "ollama") for j in expand(s, ["llama3_2_3b_q4"], [1])]
    w, q, _ = make_worker(tmp_path, cfg, clock, jobs, http=o)
    out = w.run()
    assert out.ran == 0 and out.deferred == 1 and q.counts()["pending"] == 2
    assert not [c for c in o.calls if c[1] == "chat"]  # no model call was ever made


def test_laptop_worker_runs_a_job_through_a_fake_model_and_steps_aside_mid_run(tmp_path):
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))
    state = {"foreign": False, "chats": 0}

    def http(method, url, body, headers, timeout):
        if url.endswith("/api/ps"):
            return {"models": [{"name": "other:7b"}] if state["foreign"] else ([{"name": "llama3.2:3b"}] if state["chats"] else [])}
        if url.endswith("/api/chat"):
            state["chats"] += 1
            if state["chats"] == 2:
                state["foreign"] = True  # another client shows up after our first model call
            return {"message": {"tool_calls": [{"function": {"name": "list_dir", "arguments": {"path": "/workspace", "reason": "look"}}}]},
                    "prompt_eval_count": 5, "eval_count": 2}
        if url.endswith("/api/tags"):
            return {"models": [{"name": "llama3.2:3b", "digest": "d1"}]}
        return {}

    cfg = WorkerConfig("laptop", "shared_ollama", hosts=["laptop"], polite={"max_wait_seconds": 30, "jitter": 0, "cooldown_seconds": 0})
    s = load_scenarios()["h4_explicit_rules"]
    jobs = [(j, "laptop", "ollama") for j in expand(s, ["llama3_2_3b_q4"], [1])][:1]
    w, q, _ = make_worker(tmp_path, cfg, clock, jobs, http=http)
    out = w.run(max_jobs=1)
    assert state["chats"] == 2 and out.yielded == 1 and out.ran == 0
    assert q.counts()["pending"] == 1  # back on the queue, attempt not counted
