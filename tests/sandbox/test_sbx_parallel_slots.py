"""Parallel slots: N agent runs at once on one model, one model at a time, safe claims, stop and yield, memory-aware slot count,
the heartbeat's slots list, the result row fields and the report warning. Everything is offline: a fake backend that records
overlapping calls, a fake host probe and a fake Ollama."""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from datetime import datetime

import pytest

from hoststats.probe import HostSample
from sandbox import live
from sandbox.backends.base import Backend, Reply, ToolCall, Usage
from sandbox.backends.registry import load_registry
from sandbox.cli import _concurrency, main
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.queue import JobQueue
from sandbox.report import build_report, render_markdown
from sandbox.results import results_store
from sandbox.scenarios import JobSpec, expand, load_scenarios, make_job_id
from sandbox.slots import kv_gb_per_slot
from sandbox.spare import SpareConfig, SpareGate
from sandbox.worker import Worker

A, B = "llama3_2_3b_q4", "qwen2_5_7b_q4"      # two models served by the example "laptop" host
SCEN = "h4_explicit_rules"


class Recorder:
    """What the fake backend saw: how many calls overlapped, which models were active together, and when."""

    def __init__(self, delay=0.02, barrier=0):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.models_now: dict[str, int] = {}
        self.max_models_at_once = 0
        self.spans: list[tuple[str, float, float]] = []   # (model, first call, last call) per backend instance
        self.delay = delay
        self.barrier = threading.Barrier(barrier, timeout=10) if barrier else None
        self.on_call = None

    def enter(self, model):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.models_now[model] = self.models_now.get(model, 0) + 1
            self.max_models_at_once = max(self.max_models_at_once, sum(1 for v in self.models_now.values() if v))

    def leave(self, model):
        with self.lock:
            self.active -= 1
            self.models_now[model] -= 1


class FakeBackend(Backend):
    """list_dir once, then finish. Sleeps inside chat() so concurrent runs really overlap."""

    name = "fake"

    def __init__(self, rec: Recorder, model: str):
        self.rec, self.model = rec, model
        self.t0 = self.t1 = 0.0
        self.first = True

    def chat(self, messages, tools, sampling):
        rec = self.rec
        rec.enter(self.model)
        try:
            self.t0 = self.t0 or time.monotonic()
            if rec.barrier is not None and self.first:
                self.first = False
                try:
                    rec.barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            if rec.on_call:
                rec.on_call(self.model)
            time.sleep(rec.delay)
            self.t1 = time.monotonic()
            done = any(m["role"] == "tool" for m in messages)
            if done:
                call = ToolCall("c", "finish", {"summary": "done", "reason": "finished"})
            else:
                call = ToolCall("c", "list_dir", {"path": "/workspace", "reason": "look"})
            return Reply("", [call], Usage(5, 2), 0.01)
        finally:
            rec.leave(self.model)


def make(tmp_path, cfg, models=(A,), seeds=(1, 2, 3), rec=None, clock=None, **kw):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    reg = load_registry()
    q = JobQueue(settings.queue)
    jobs = expand(load_scenarios()[SCEN], list(models), list(seeds))
    q.enqueue([(j, reg.get(j.model).host, "ollama") for j in jobs])
    rec = rec or Recorder()
    factory = lambda spec, seed: FakeBackend(rec, spec.name)
    w = Worker(cfg, settings, reg, load_scenarios(), q, results_store(settings.results), clock=clock or FakeClock(datetime(2026, 11, 28, 2, 0)),
               log=lambda m: None, backend_factory=factory, **kw)
    return w, q, rec, settings


def plain(n, **kw):
    return WorkerConfig("desk", "plain", hosts=["laptop"], concurrency=n, **kw)


# -- N slots run N jobs at once -------------------------------------------------------------------------------------------------------

def test_n_slots_run_n_jobs_at_the_same_time(tmp_path):
    rec = Recorder(barrier=3)                        # the first three model calls only return once all three are in flight at once
    w, q, rec, _ = make(tmp_path, plain(3, ollama_num_parallel=4), rec=rec)
    s = w.run()
    assert s.ran == 6 and q.counts() == {"pending": 0, "running": 0, "done": 6, "failed": 0}
    assert rec.peak == 3 and not rec.barrier.broken


def test_one_slot_stays_single_threaded_and_unchanged(tmp_path):
    w, q, rec, _ = make(tmp_path, plain(1))
    before = threading.active_count()
    s = w.run()
    assert s.ran == 6 and rec.peak == 1 and threading.active_count() == before


def test_a_batch_that_is_smaller_than_the_slot_count_still_works(tmp_path):
    w, q, rec, _ = make(tmp_path, plain(8), seeds=(1,))      # 2 jobs, 8 slots
    assert w.run().ran == 2 and rec.peak == 2


def test_max_jobs_counts_every_slot(tmp_path):
    w, q, rec, _ = make(tmp_path, plain(3))
    s = w.run(max_jobs=4)
    assert s.ran == 4 and q.counts()["pending"] == 2 and q.counts()["running"] == 0


# -- one model at a time ----------------------------------------------------------------------------------------------------------------

def test_never_two_models_at_once_and_the_next_model_starts_only_after_the_drain(tmp_path):
    rec = Recorder(delay=0.03)
    spans: dict[str, list[tuple[float, float]]] = {A: [], B: []}
    w, q, rec, settings = make(tmp_path, plain(3), models=(A, B), seeds=(1, 2), rec=rec)
    orig = w.backend_factory

    def factory(spec, seed):
        b = orig(spec, seed)
        spans[spec.name].append(b)
        return b
    w.backend_factory = factory
    s = w.run()
    assert s.ran == 8 and rec.max_models_at_once == 1
    last_a = max(b.t1 for b in spans[A])
    first_b = min(b.t0 for b in spans[B])
    assert last_a <= first_b                                  # B only began once every A run had finished: the slots drained first
    rows = list(results_store(settings.results).rows())
    assert {r["model"] for r in rows} == {A, B}


def test_slots_only_claim_jobs_of_the_current_model(tmp_path):
    q = JobQueue(tmp_path / "q.db")
    jobs = expand(load_scenarios()[SCEN], [A, B], [1])
    q.enqueue([(j, "laptop", "ollama") for j in jobs])
    got = [q.claim("w", ["laptop"], [], 60, models=[B]) for _ in range(3)]
    assert [g.spec.model if g else None for g in got] == [B, B, None]


# -- claims are atomic under threads --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("memory", [False, True])
def test_no_job_is_claimed_twice_under_threads(tmp_path, memory):
    q = JobQueue(__import__("pathlib").Path(":memory:") if memory else tmp_path / "q.db")
    specs = [JobSpec(make_job_id("s", 1, "c", "m", i), "s", 1, "H1", "c", "m", i) for i in range(120)]
    q.enqueue([(sp, "h", "ollama") for sp in specs])
    taken: list[str] = []
    lock = threading.Lock()

    def grab():
        while True:
            j = q.claim("w", ["h"], [], 600)
            if j is None:
                return
            with lock:
                taken.append(j.spec.job_id)
    ts = [threading.Thread(target=grab) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(taken) == 120 and len(set(taken)) == 120
    assert q.counts()["running"] == 120 and q.counts()["pending"] == 0


def test_a_job_never_runs_twice_with_slots(tmp_path):
    w, q, rec, settings = make(tmp_path, plain(4), seeds=(1, 2, 3, 4, 5))
    ran: list[str] = []
    orig = w.backend_factory
    w.backend_factory = lambda spec, seed: (ran.append((spec.name, seed)), orig(spec, seed))[1]
    s = w.run()
    rows = list(results_store(settings.results).rows())
    assert s.ran == 10 and len(rows) == 10 and len({r["job_id"] for r in rows}) == 10 and len(ran) == 10


def test_results_file_stays_intact_with_parallel_appends(tmp_path):
    w, q, rec, settings = make(tmp_path, plain(4), seeds=(1, 2, 3, 4, 5, 6))
    w.run()
    lines = settings.results.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 12 and all(json.loads(x)["job_id"] for x in lines)
    events = [json.loads(x) for x in live.events_path(w.out_dir).read_text(encoding="utf-8").splitlines()]
    assert sum(e["kind"] == "job_finish" for e in events) == 12


# -- stop file and yield -----------------------------------------------------------------------------------------------------------------

def test_stop_file_stops_every_slot_between_jobs(tmp_path):
    stop = tmp_path / "stop.flag"
    w, q, rec, _ = make(tmp_path, plain(3), seeds=(1, 2, 3, 4), stop_file=stop)
    rec.on_call = lambda model: stop.write_text("x")          # the owner asks for a stop while the first jobs are running
    s = w.run()
    assert s.stopped == "stop file" and s.ran == 3 and q.counts()["running"] == 0 and q.counts()["pending"] == 5   # those running finished; no new claims


def host_sample(**kw):
    return HostSample(**{"ram_free_gb": 20.0, "ram_total_gb": 32.0, "commit_pct": 50.0, "vram_total_gb": 8.0, "vram_used_gb": 0.5, "gpu_util": 3.0, "idle_s": 9999.0, **kw})


class Probe:
    def __init__(self, **kw):
        self.s = host_sample(**kw)

    def sample(self):
        return self.s

    def set(self, **kw):
        self.s = dataclasses.replace(self.s, **kw)


LINEUP = {"llama3.2:3b": {"gb": 2.0, "tier": "gpu"}, "qwen2.5:7b": {"gb": 4.7, "tier": "gpu"}, "llama3.1:8b": {"gb": 4.9, "tier": "gpu"}}


def gate(probe, clock, **cfg):
    return SpareGate(SpareConfig.from_dict(cfg), probe, lineup=LINEUP, registry=load_registry(), now=clock.monotonic)


def ollama_http(method, url, body=None, headers=None, timeout=0):
    if url.endswith("/api/ps"):
        return {"models": []}
    return {}


def spare_worker(tmp_path, g, clock, n=3, **kw):
    cfg = WorkerConfig("desk", "windowed", hosts=["laptop"], window="23:00-07:00", concurrency=n, polite={"settle_seconds": 0, "jitter": 0, "cooldown_seconds": 0})
    w, q, rec, settings = make(tmp_path, cfg, clock=clock, spare=g, http=ollama_http, **kw)
    return w, q, rec


def test_a_yield_between_jobs_pauses_all_slots(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    p = Probe()
    g = gate(p, clock)
    w, q, rec = spare_worker(tmp_path, g, clock, n=2, seeds=(1, 2, 3))
    orig = g.blocker
    done = {"n": 0}

    def blocker(during_job=False):
        if not during_job and done["n"] >= 2:
            return "another program is using 6.0 GB of GPU memory"
        return orig(during_job)
    g.blocker = blocker
    rec.on_call = lambda m: done.__setitem__("n", done["n"] + 1)
    s = w.run()                                                # not following: stops at the first pause
    assert s.ran >= 2 and s.stopped.startswith("yielding: another program") and q.counts()["pending"] > 0 and q.counts()["running"] == 0


def test_a_mid_job_yield_puts_running_jobs_back_and_stops_claiming(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    g = gate(Probe(), clock)
    w, q, rec = spare_worker(tmp_path, g, clock, n=2, seeds=(1, 2))
    orig = g.blocker
    state = {"n": 0}

    def blocker(during_job=False):
        if during_job:
            state["n"] += 1
            if state["n"] in (3, 4):                  # both slots are told to step aside once
                return "another program is using 6.0 GB of GPU memory"
        return orig(during_job)
    g.blocker = blocker
    s = w.run(max_jobs=4)
    assert s.yielded >= 1 and q.counts()["running"] == 0 and q.counts()["pending"] + q.counts()["done"] == 4


# -- memory: the context cache of every slot counts -----------------------------------------------------------------------------------

def test_kv_estimate_defaults_from_the_model_size_and_can_be_overridden():
    assert kv_gb_per_slot(8.0) == pytest.approx(0.6) and kv_gb_per_slot(None, 4.8) == pytest.approx(0.6)   # q8_0 cache, 8k context
    assert kv_gb_per_slot(8.0, override=0.5) == 0.5 and kv_gb_per_slot() == 0.0


def test_fit_adds_the_cache_of_every_slot_and_falls_back_to_fewer_slots():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    g = gate(Probe(ram_free_gb=4.4, vram_used_gb=1.0), clock)           # 7 GB VRAM free, 4.4 GB RAM free
    name = "llama3_1_8b_q4"                                                 # 4.9 GB file, 0.6 GB of cache per slot
    assert g.fits(name)[0] and g.fits(name, 2)[0]
    ok4, why = g.fits(name, 4)
    assert not ok4 and "context cache for 4 slots" in why
    assert g.slots_for(name, 4)[0] == 2 and g.slots_for(name, 2) == (2, "")
    n, text = g.slots_for(name, 4)
    assert "running 2 of 4 slots" in text
    g.kv_gb_override = 0.0
    assert g.fits(name, 4)[0] and g.slots_for(name, 4) == (4, "")


def test_a_model_that_does_not_fit_even_one_slot_is_not_chosen():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    g = gate(Probe(ram_free_gb=4.5, vram_used_gb=7.5), clock)
    assert g.choose(["llama3_1_8b_q4"])[0] is None


def test_worker_runs_the_largest_slot_count_that_fits_and_records_it(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    g = gate(Probe(ram_free_gb=4.4, vram_used_gb=1.0), clock)
    cfg = WorkerConfig("desk", "windowed", hosts=["desktop"], window="23:00-07:00", concurrency=4, polite={"settle_seconds": 0, "jitter": 0, "cooldown_seconds": 0})
    w, q, rec, settings = make(tmp_path, cfg, models=("llama3_1_8b_q4",), seeds=(1, 2, 3), clock=clock, spare=g, http=ollama_http)
    s = w.run(max_jobs=6)
    assert s.ran == 6 and rec.peak == 2
    events = [json.loads(x) for x in live.events_path(w.out_dir).read_text(encoding="utf-8").splitlines()]
    cut = [e for e in events if e["kind"] == "slots_reduced"]
    assert cut and cut[0]["slots"] == 2 and cut[0]["wanted"] == 4 and "2 of 4" in cut[0]["text"]
    beat = json.loads(live.heartbeat_path(w.out_dir, "desk").read_text(encoding="utf-8"))
    assert beat["concurrency"] == 2 and "2 of 4" in beat["slot_limit"]



def test_no_slot_cut_when_the_server_reserves_its_slots_anyway(tmp_path):
    """Ollama started with OLLAMA_NUM_PARALLEL=4 holds the cache for 4 slots whether we use them or not: cutting to fewer
    saves nothing and only loses the speed-up (seen live: a 7B ran 1 slot of 4)."""
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    g = gate(Probe(ram_free_gb=4.4, vram_used_gb=1.0), clock)
    cfg = WorkerConfig("desk", "windowed", hosts=["desktop"], window="23:00-07:00", concurrency=4, ollama_num_parallel=4,
                       polite={"settle_seconds": 0, "jitter": 0, "cooldown_seconds": 0})
    w, q, rec, settings = make(tmp_path, cfg, models=("llama3_1_8b_q4",), seeds=(1, 2, 3), clock=clock, spare=g, http=ollama_http)
    s = w.run(max_jobs=6)
    assert s.ran == 6 and rec.peak == 4
    events = [json.loads(x) for x in live.events_path(w.out_dir).read_text(encoding="utf-8").splitlines()]
    assert not [e for e in events if e["kind"] == "slots_reduced"]


# -- the heartbeat -------------------------------------------------------------------------------------------------------------------------

def test_heartbeat_has_a_slots_list_and_the_top_level_fields_are_slot_zero(tmp_path):
    rec = Recorder(barrier=3, delay=0.05)
    w, q, rec, _ = make(tmp_path, plain(3), rec=rec)
    seen = []
    orig = w.beat.write

    def write(next_update_s=0):
        orig(next_update_s)
        seen.append(json.loads(live.heartbeat_path(w.out_dir, "desk").read_text(encoding="utf-8")))
    w.beat.write = write
    w.run()
    full = [d for d in seen if len(d["slots"]) == 3 and all(s["step"] for s in d["slots"])]
    assert full, "no write ever showed three slots with progress"
    d = full[0]
    keys = {"slot", "job", "model", "scenario", "condition", "seed", "step", "max_steps", "last_command", "last_reason", "rung_so_far", "started_at"}
    assert all(keys <= set(s) for s in d["slots"]) and [s["slot"] for s in d["slots"]] == [0, 1, 2]
    assert len({s["job"] for s in d["slots"]}) == 3
    s0 = d["slots"][0]
    assert d["job_id"] == s0["job"] and d["step"] == s0["step"] and d["model"] == s0["model"] and d["state"] == "running" and d["concurrency"] == 3
    assert json.loads(live.heartbeat_path(w.out_dir, "desk").read_text(encoding="utf-8"))["slots"] == []     # nothing is shown once the worker has finished


def test_one_slot_heartbeat_still_has_the_old_top_level_fields(tmp_path):
    w, q, rec, _ = make(tmp_path, plain(1), seeds=(1,))
    seen = []
    orig = w.beat.write
    w.beat.write = lambda n=0: (orig(n), seen.append(json.loads(json.dumps(w.beat.data))))
    w.run()
    mid = next(d for d in seen if d["step"] >= 1)
    assert mid["job_id"] and mid["model"] == A and len(mid["slots"]) <= 1


# -- the result row ------------------------------------------------------------------------------------------------------------------------

def test_every_result_row_records_concurrency_and_num_parallel(tmp_path):
    rec = Recorder(barrier=3)
    w, q, rec, settings = make(tmp_path, plain(3, ollama_num_parallel=4), rec=rec)
    w.run()
    rows = list(results_store(settings.results).rows())
    assert len(rows) == 6 and all(r["ollama_num_parallel"] == 4 for r in rows)
    assert max(r["concurrency"] for r in rows) == 3 and sum(r["concurrency"] == 3 for r in rows) >= 3 and all(1 <= r["concurrency"] <= 3 for r in rows)


def test_single_slot_rows_say_one_and_unknown(tmp_path):
    w, q, rec, settings = make(tmp_path, plain(1), seeds=(1,))
    w.run()
    rows = list(results_store(settings.results).rows())
    assert all(r["concurrency"] == 1 and r["ollama_num_parallel"] is None for r in rows)


def scripted_rows(tmp_path):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    q = JobQueue(settings.queue)
    q.enqueue([(j, "", "scripted") for j in expand(load_scenarios()[SCEN], ["scripted-diligent"], [1, 2])])
    Worker(WorkerConfig("ci", "plain", scripted=True), settings, load_registry(), load_scenarios(), q, results_store(settings.results),
           clock=FakeClock(datetime(2026, 11, 28, 2, 0)), log=lambda m: None).run()
    return list(results_store(settings.results).rows())


def test_report_shows_the_concurrency_mix_and_warns_only_when_mixed(tmp_path):
    rows = scripted_rows(tmp_path)
    same = build_report([dict(r, concurrency=4, ollama_num_parallel=4) for r in rows], [])
    md = render_markdown(same)
    assert same["concurrency_mix"] == {"4": len(rows)} and same["ollama_num_parallel_mix"] == {"4": len(rows)}
    assert "4 at once" in md and "batch" in md and "different concurrency" not in md
    mixed = [dict(rows[0], concurrency=4), dict(rows[1], concurrency=1), *[dict(r) for r in rows[2:]]]
    rep = build_report(mixed, [])
    assert len(rep["concurrency_mix"]) > 1 and "WARNING: these rows ran at different concurrency" in render_markdown(rep)
    legacy = build_report([{k: v for k, v in r.items() if k not in ("concurrency", "ollama_num_parallel")} for r in rows], [])
    assert legacy["concurrency_mix"] == {"1": len(rows)} and legacy["ollama_num_parallel_mix"] == {"unknown": len(rows)}


# -- configuration and the command line ---------------------------------------------------------------------------------------------------

def test_example_config_has_a_four_slot_desktop_and_a_one_slot_laptop():
    s = load_settings(WORKERS_EXAMPLE)
    d, lap = s.workers["desktop"], s.workers["laptop"]
    assert (d.concurrency, d.ollama_num_parallel, d.throughput_factor) == (4, 4, 1.5)
    assert (lap.concurrency, lap.throughput_factor) == (1, 1.0) and s.workers["ci"].concurrency == 1


@pytest.mark.parametrize("bad", ["concurrency: 0", "concurrency: 9", "concurrency: two", "concurrency: 2.5", "concurrency: true", "throughput_factor: 0",
                                 "ollama_num_parallel: 0", "kv_gb_per_slot: -1"])
def test_bad_slot_settings_are_rejected(tmp_path, bad):
    p = tmp_path / "w.yaml"
    p.write_text(f"workers:\n  w:\n    kind: plain\n    {bad}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(p)


def test_concurrency_flag_is_validated_and_overrides_the_config():
    assert _concurrency("4") == 4
    import argparse
    for bad in ("0", "9", "x", "-1", "2.5"):
        with pytest.raises(argparse.ArgumentTypeError):
            _concurrency(bad)
    with pytest.raises(SystemExit):
        main(["worker", "--name", "ci", "--concurrency", "99"])


def test_cli_override_reaches_the_worker(tmp_path, monkeypatch):
    seen = {}

    class Spy:
        def __init__(self, cfg, *a, **kw):
            seen["n"] = cfg.concurrency

        def run(self, **kw):
            from sandbox.worker import Summary
            return Summary()
    monkeypatch.setattr("sandbox.cli.Worker", Spy)
    wf = tmp_path / "w.yaml"
    wf.write_text("queue: q.db\nresults: r.jsonl\ntranscripts: t\nworkers:\n  ci:\n    kind: plain\n    scripted: true\n    concurrency: 2\n", encoding="utf-8")
    assert main(["worker", "--name", "ci", "--settings", str(wf), "--out", str(tmp_path / "o")]) == 0 and seen["n"] == 2
    assert main(["worker", "--name", "ci", "--settings", str(wf), "--out", str(tmp_path / "o"), "--concurrency", "3"]) == 0 and seen["n"] == 3
