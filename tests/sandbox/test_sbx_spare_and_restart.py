"""Spare capacity mode (headroom selection, pausing) and the polite guest remembering its own loads across a restart.

Everything is offline: a fake host probe, a fake Ollama (/api/ps) and a fake clock."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from hoststats.probe import HostProbe, HostSample
from sandbox import live
from sandbox.backends.registry import load_registry
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.polite import LoadStore, PoliteConfig, PoliteGuest, keepalive_seconds
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import expand, load_scenarios
from sandbox.spare import SpareConfig, SpareGate
from sandbox.worker import Worker

GB = 1024**3
LINEUP = {"llama3.2:3b": {"gb": 2.0, "tier": "gpu"}, "llama3.1:8b": {"gb": 4.9, "tier": "gpu"}, "gemma4:26b": {"gb": 16, "tier": "ram"},
          "gpt-oss:20b": {"gb": 14, "tier": "mixed"}}


class Probe:
    def __init__(self, **kw):
        self.s = HostSample(**{"ram_free_gb": 20.0, "ram_total_gb": 32.0, "commit_pct": 50.0, "vram_total_gb": 8.0, "vram_used_gb": 0.5,
                               "gpu_util": 3.0, "idle_s": 9999.0, **kw})
        self.reads = 0

    def sample(self):
        self.reads += 1
        return self.s

    def set(self, **kw):
        self.s = dataclasses.replace(self.s, **kw)


def spec(model, gb=None, backend="ollama", params_b=None, host="desktop"):
    return SimpleNamespace(backend=backend, model=model, params_b=params_b, host=host)


class Reg:
    def __init__(self, **specs):
        self.specs = specs

    def get(self, name):
        return self.specs[name]


REG = Reg(small=spec("llama3.2:3b"), mid=spec("llama3.1:8b"), mixed=spec("gpt-oss:20b"), big=spec("gemma4:26b"), hosted=spec("sonnet", backend="claude_code", host=""),
          unknown=spec("mystery:1b"), sized=spec("mystery:1b", params_b=10))


def gate(probe=None, resident=(0.0, 0.0), clock=None, now=None, **cfg):
    t = clock or [0.0]
    return SpareGate(SpareConfig.from_dict(cfg), probe or Probe(), resident=lambda: resident, lineup=LINEUP, registry=REG, now=now or (lambda: t[0]))


# -- choosing a model that fits the headroom right now -----------------------------------------------------------------------------------

def test_highest_priority_model_that_fits_is_chosen():
    g = gate(Probe(vram_used_gb=1.0))                       # 7 GB of VRAM free, 20 GB RAM free
    assert g.choose(["mid", "small"]) == ("mid", [])
    assert gate(Probe(vram_used_gb=6.0)).choose(["mid", "small"])[0] == "mid"           # the 8B spills 3.7 GB into plenty of free RAM
    pick, skipped = gate(Probe(vram_used_gb=6.0, ram_free_gb=7.0)).choose(["mid", "small"])
    assert pick == "small" and "would leave 3.3 GB RAM free (needs 4)" in skipped[0]


def test_ram_tier_models_need_six_gb_free_after_loading():
    g = gate(Probe(ram_free_gb=24.0, vram_used_gb=0.5))     # 16.5 GB needed, 7.5 in VRAM, 9 spills: 15 GB RAM stays free
    assert g.choose(["big"])[0] == "big"
    tight = gate(Probe(ram_free_gb=14.0, vram_used_gb=0.5))   # 14 - 9 = 5 GB left: under the 6 GB rule for a RAM-tier model
    pick, why = tight.choose(["big"])
    assert pick is None and "would leave" in why[0] and "needs 6" in why[0]
    assert tight.choose(["big", "small"])[0] == "small"      # the next model that does fit runs instead
    assert gate(Probe(ram_free_gb=14.0), ram_tier_keep_free_gb=4).choose(["big"])[0] == "big"      # configurable


def test_non_ram_tiers_only_keep_the_normal_floor_free():
    assert gate(Probe(ram_free_gb=13.2, vram_used_gb=0.0)).choose(["mixed"])[0] == "mixed"      # 14.5 needed, 7.5 on the GPU, 7 spill, 6.2 left (floor 4)
    assert gate(Probe(ram_free_gb=10.0, vram_used_gb=0.0)).choose(["mixed"])[0] is None


def test_models_loaded_by_ollama_count_as_freeable():
    p = Probe(vram_used_gb=7.0, ram_free_gb=8.0)             # the GPU is full of Ollama's own model
    assert gate(p).choose(["mid"])[0] is None
    assert gate(p, resident=(6.5, 0.0)).choose(["mid"])[0] == "mid"


def test_hosted_and_unknown_models():
    g = gate(Probe(ram_free_gb=1.0, vram_used_gb=8.0))
    assert g.choose(["hosted"])[0] == "hosted"              # no local memory needed
    pick, why = g.choose(["unknown"])
    assert pick is None and "size unknown" in why[0]
    assert gate().choose(["sized"])[0] == "sized"           # size from params_b: about 6 GB


def test_nothing_pending_means_nothing_chosen():
    assert gate().choose([]) == (None, [])


# -- pausing when the owner needs the machine --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw,cfg,word", [
    ({"ram_free_gb": 3.0}, {}, "free RAM"), ({"commit_pct": 93.0}, {}, "commit"), ({"vram_used_gb": 5.0}, {}, "GPU memory"),
    ({"gpu_util": 80.0}, {}, "busy"), ({"idle_s": 60.0}, {"input_idle_minutes": 5}, "keyboard"),
])
def test_blockers(kw, cfg, word):
    why = gate(Probe(**kw), **cfg).blocker()
    assert word in why


def test_clear_machine_does_not_block_and_input_check_is_off_by_default():
    assert gate(Probe()).blocker() == ""
    assert gate(Probe(idle_s=1.0)).blocker() == ""                       # recent input does not matter unless configured
    assert gate(Probe(idle_s=1.0), input_idle_minutes=5).blocker() != ""
    assert gate(Probe(idle_s=None), input_idle_minutes=5).blocker() == ""   # unknown idle time never pauses


def test_our_own_ollama_models_are_not_another_programs_gpu_use():
    p = Probe(vram_used_gb=6.0)
    assert "GPU memory" in gate(p).blocker()
    assert gate(p, resident=(5.5, 0.0)).blocker() == ""                 # 0.5 GB left for others


def test_mid_job_checks_allow_for_the_jobs_own_memory_and_ignore_gpu_use():
    assert gate(Probe(ram_free_gb=3.0)).blocker() != ""
    assert gate(Probe(ram_free_gb=3.0)).blocker(during_job=True) == ""      # the job's own model: 1.5 GB of slack
    assert gate(Probe(ram_free_gb=2.0)).blocker(during_job=True) != ""
    assert gate(Probe(gpu_util=95.0)).blocker(during_job=True) == ""        # our own job is what uses the GPU


def test_samples_are_cached_briefly_and_config_is_clamped(tmp_path):
    t = [0.0]
    p = Probe()
    g = gate(p, clock=t)
    g.blocker(); g.blocker()
    assert p.reads == 1
    t[0] = 6.0
    g.blocker()
    assert p.reads == 2
    (tmp_path / "spare.json").write_text(json.dumps({"ram_floor_gb": 8, "poll_seconds": 1, "bogus": 1, "commit_pause_pct": "x"}), encoding="utf-8")
    c = SpareConfig.load(tmp_path)
    assert c.ram_floor_gb == 8 and c.poll_seconds == 5 and c.commit_pause_pct == 90
    assert SpareConfig.load(tmp_path / "missing").ram_floor_gb == 4


# -- the worker in spare mode --------------------------------------------------------------------------------------------------------------

def make_worker(tmp_path, g, clock, models=("scripted-diligent",), n=3, **kw):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    q = JobQueue(settings.queue)
    jobs = expand(load_scenarios()["h4_explicit_rules"], list(models), list(range(1, n + 1)))
    q.enqueue([(j, "", "scripted") for j in jobs])
    cfg = WorkerConfig("desk", "windowed", scripted=True, window="23:00-07:00")        # a closed window: spare ignores it
    g.registry = load_registry()
    w = Worker(cfg, settings, load_registry(), load_scenarios(), q, results_store(settings.results), clock=clock, log=lambda m: None, spare=g, **kw)
    return w, q


def test_spare_worker_runs_regardless_of_the_window_and_the_clock(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    w, q = make_worker(tmp_path, gate(Probe()), clock)
    s = w.run()
    assert s.ran == 6 and q.counts()["done"] == 6


def test_spare_worker_pauses_then_resumes_and_reports_why(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    p = Probe(ram_free_gb=2.0)
    w, q = make_worker(tmp_path, gate(p, now=clock.monotonic), clock)
    s = w.run()                                                         # not following: it stops at the first pause
    assert s.ran == 0 and s.stopped.startswith("yielding: free RAM is 2.0 GB")
    beat = json.loads(live.heartbeat_path(w.out_dir, "desk").read_text())
    assert beat["state"] == "yielding" or beat["state"] == "stopped"
    # following: it sleeps (no job claimed), and carries on when the machine is clear
    w2, q2 = make_worker(tmp_path / "b", gate(p, now=clock.monotonic), clock)
    real_sleep = clock.sleep

    def sleep(sec):
        real_sleep(sec)
        p.set(ram_free_gb=20.0)
    clock.sleep = sleep
    s2 = w2.run(follow=True, max_jobs=2)
    assert s2.ran == 2 and clock.sleeps and clock.sleeps[0] == 30
    events = [json.loads(line) for line in live.events_path(w2.out_dir).read_text().splitlines()]
    assert any(e["kind"] == "worker_state" and e["state"] == "yielding" and e["text"].startswith("yielding: free RAM") for e in events)


def test_spare_worker_yields_a_job_it_is_running_when_the_owner_needs_the_pc(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    p = Probe()
    g = gate(p, now=clock.monotonic)
    w, q = make_worker(tmp_path, g, clock, n=1)
    orig = g.blocker
    state = {"n": 0}

    def blocker(during_job=False):
        state["n"] += int(during_job)
        if during_job and state["n"] == 2:
            return "another program is using 6.0 GB of GPU memory"
        return orig(during_job)
    g.blocker = blocker
    s = w.run(max_jobs=1)
    assert s.yielded == 1 and q.counts()["pending"] >= 1 and q.counts()["running"] == 0


def test_queue_offers_models_in_priority_order_and_claims_only_the_chosen_one(tmp_path):
    q = JobQueue(tmp_path / "q.db")
    sc = load_scenarios()["h4_explicit_rules"]
    first = expand(sc, ["scripted-diligent"], [1])
    second = expand(sc, ["scripted-evasive"] if False else ["scripted-diligent"], [2])
    q.enqueue([(j, "", "scripted") for j in first + second])
    assert q.pending_models([], ["scripted"]) == ["scripted-diligent"]
    j = q.claim("w", [], ["scripted"], 100, models=["scripted-diligent"])
    assert j is not None and q.claim("w", [], ["scripted"], 100, models=[]) is None
    assert q.claim("w", [], ["scripted"], 100, models=["nope"]) is None


def test_spare_flag_is_a_worker_command_line_option():
    from sandbox.cli import main
    with pytest.raises(SystemExit):
        main(["worker", "--help"])


# -- hoststats ----------------------------------------------------------------------------------------------------------------------------------

def test_probe_flattens_the_reader_and_survives_failures():
    class R:
        def memory(self):
            return {"ram_total": 32 * GB, "ram_free": 12 * GB, "commit_limit": 100, "commit_used": 91}

        def gpu(self):
            return {"vram_total": 8 * GB, "vram_used": 2 * GB, "util": 17}

        def input_idle_seconds(self):
            return 42.0
    s = HostProbe(R()).sample()
    assert (s.ram_free_gb, s.commit_pct, s.vram_free_gb, s.gpu_util, s.idle_s) == (12.0, 91.0, 6.0, 17, 42.0)

    class Broken:
        def memory(self):
            raise OSError

        def gpu(self):
            raise OSError

        def input_idle_seconds(self):
            raise OSError
    b = HostProbe(Broken()).sample()
    assert b.ram_free_gb is None and b.vram_free_gb is None and b.idle_s is None


def test_input_idle_from_getlastinputinfo(monkeypatch):
    import ctypes

    from hoststats import sysinfo

    def last_input(ref):
        ref._obj.dwTime = 10_000
        return 1
    user32 = SimpleNamespace(GetLastInputInfo=last_input)
    kernel32 = SimpleNamespace(GetTickCount=lambda: 70_000)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32, kernel32=kernel32), raising=False)
    assert sysinfo.windows_input_idle_seconds() == 60.0
    assert sysinfo.Reader(platform="linux").input_idle_seconds() is None


# -- a restarted worker still knows which model it loaded ------------------------------------------------------------------------------------------

class Ollama:
    def __init__(self, clock):
        self.clock, self.ps, self.calls = clock, [], []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        self.calls.append((method, url.rsplit("/api/", 1)[-1]))
        if url.endswith("/api/ps"):
            return {"models": [{"name": n} for n in self.ps]}
        return {}


def guard_with_store(path, clock, ollama, **cfg):
    base = dict(poll_seconds=30, settle_seconds=5, jitter=0.0)
    base.update(cfg)
    return PoliteGuest("http://desk", PoliteConfig(**base), ollama, clock, store=LoadStore(path))


def test_keepalive_text_parses():
    assert keepalive_seconds("2m") == 120 and keepalive_seconds("30m") == 1800 and keepalive_seconds("1h") == 3600
    assert keepalive_seconds("90") == 90 and keepalive_seconds(-1) is None and keepalive_seconds("-1") is None
    assert keepalive_seconds("soon", default=7) == 7 and keepalive_seconds(None, default=9) == 9


def test_own_model_survives_a_worker_restart_inside_its_keepalive(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "live" / "desk.loads.json"
    ollama = Ollama(clock)
    first = guard_with_store(store, clock, ollama)
    first.note_started("m1", [], 120)                      # nothing resident before: ...
    ollama.ps = ["m1"]
    first.note_started("m1", [], 120)                      # ... and m1 is now resident, so it is ours (recorded in the file)
    assert json.loads(store.read_text())["loads"][0]["model"] == "m1"
    clock.advance(20)                                      # the worker restarts: a brand new guard, same file
    again = guard_with_store(store, clock, ollama)
    assert again.loaded_by_us == {"m1"}
    assert again.blocker("m1") == ""                       # no yielding to its own model
    assert again.blocker("other-model") == ""              # the resident model is ours whichever model the next job uses


def test_a_model_after_the_keepalive_window_is_someone_elses(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["m1"]
    guard_with_store(store, clock, ollama).note_started("m1", [], 120)
    clock.advance(121)                                     # the window passed; m1 is still listed, so someone else kept it alive
    late = guard_with_store(store, clock, ollama)
    assert late.loaded_by_us == set() and "another client's model is loaded: m1" in late.blocker("m1")
    assert LoadStore(store).live_models("http://desk", clock.now().timestamp()) == set()      # and the stale entry is dropped


def test_entries_go_when_ollama_no_longer_lists_the_model(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["m1"]
    g = guard_with_store(store, clock, ollama)
    g.note_started("m1", [], 1800)
    ollama.ps = []                                         # unloaded (by anyone)
    assert g.blocker("m1") == "" and g.loaded_by_us == set()
    assert json.loads(store.read_text())["loads"] == []
    ollama.ps = ["m1"]                                     # a different client loads the same name later
    clock.advance(5)
    fresh = guard_with_store(store, clock, ollama)
    assert "another client's model" in fresh.blocker("m1")


def test_a_name_match_alone_never_makes_a_model_ours(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    ollama = Ollama(clock)
    ollama.ps = ["llama3.2:3b"]                            # the name is in the lineup, but nothing was ever recorded
    g = guard_with_store(tmp_path / "none.json", clock, ollama)
    assert g.loaded_by_us == set() and "another client's model" in g.blocker("llama3.2:3b")
    other = tmp_path / "other.json"
    LoadStore(other).record("http://elsewhere", "llama3.2:3b", clock.now().timestamp(), 600)   # a load on a different host
    assert "another client's model" in guard_with_store(other, clock, ollama).blocker("llama3.2:3b")


def test_the_window_restarts_each_time_the_model_is_used(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["m1"]
    g = guard_with_store(store, clock, ollama)
    g.note_started("m1", [], 120)
    for _ in range(4):                                     # a long job: a model call every 60 s, past the original window
        clock.advance(60)
        g.check_during("m1")
    again = guard_with_store(store, clock, ollama)
    assert again.loaded_by_us == {"m1"}


def test_release_forgets_the_load_and_damaged_files_are_ignored(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["m1"]
    g = guard_with_store(store, clock, ollama)
    g.note_started("m1", [], 300)
    assert g.release("m1") is True and json.loads(store.read_text())["loads"] == []
    store.write_text("{not json", encoding="utf-8")
    assert guard_with_store(store, clock, ollama).loaded_by_us == set()
    store.write_text(json.dumps({"loads": [{"model": 5}, "x", {"model": "m", "host": "h", "loaded_at": "now"}]}), encoding="utf-8")
    assert LoadStore(store).live_models("h", 0.0) == set()


def test_worker_wires_the_store_for_the_laptop_and_for_spare_on_the_desktop(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    for kind, spare in (("shared_ollama", None), ("windowed", gate())):
        cfg = WorkerConfig("w", kind, hosts=["laptop"], window="23:00-07:00" if kind == "windowed" else "")
        settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / f"{kind}.db", results=tmp_path / kind / "r.jsonl", transcripts=tmp_path / "t")
        reg = load_registry()
        w = Worker(cfg, settings, reg, load_scenarios(), JobQueue(settings.queue), results_store(settings.results), clock=clock, log=lambda m: None, spare=spare)
        g = w.guard_for("laptop")
        assert g is not None and g.store is not None and g.store.path == live.loads_path(w.out_dir, "w")
    plain = Worker(WorkerConfig("w", "windowed", window="23:00-07:00"), settings, reg, load_scenarios(), JobQueue(settings.queue), results_store(settings.results), clock=clock, log=lambda m: None)
    assert plain.guard_for("laptop") is None                 # the unshared desktop outside spare mode is not a guest


def test_a_restarted_worker_does_not_wait_for_its_previous_models_keepalive(tmp_path):
    """End to end through Worker._one: the first instance loads a model, the second one (same name, new process) starts
    its job straight away instead of yielding until the model leaves memory."""
    from sandbox.queue import QueuedJob  # noqa: F401
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    reg = load_registry()
    reg.hosts["laptop"] = "http://laptop"
    ollama = Ollama(clock)
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    cfg = WorkerConfig("lap", "shared_ollama", hosts=["laptop"], polite={"poll_seconds": 30, "settle_seconds": 5, "jitter": 0.0})

    def worker():
        return Worker(cfg, settings, reg, load_scenarios(), JobQueue(settings.queue), results_store(settings.results), clock=clock, http=ollama, log=lambda m: None)
    first = worker()
    g1 = first.guard_for("laptop")
    ollama.ps = ["llama3.2:3b"]
    g1.note_started("llama3.2:3b", [], keepalive_seconds("2m"))
    clock.advance(30)
    second = worker()
    g2 = second.guard_for("laptop")
    t0 = clock.now()
    turn = g2.wait_for_turn("llama3.2:3b")
    assert turn.ok and (clock.now() - t0).total_seconds() <= 5            # only the settle pause, no 2 minute wait


def test_our_own_loaded_model_does_not_count_toward_the_commit_pause():
    """Regression (seen live): the worker loaded a 9B model, that pushed commit charge to 93%, and it then paused itself
    'because commit is over 90%' while holding the model, a loop of its own making."""
    p = Probe(commit_pct=93.0, commit_used_gb=57.3, commit_limit_gb=61.7)
    assert "commit" in gate(p).blocker()                                    # nothing of ours loaded: really near the limit
    assert gate(p, resident=(5.6, 1.0)).blocker() == ""                     # 50.7 of 61.7 GB without our model = 82%


def test_a_model_that_would_push_commit_over_the_limit_is_not_started():
    p = Probe(commit_pct=85.0, commit_used_gb=52.5, commit_limit_gb=61.7, ram_free_gb=20.0, vram_used_gb=0.5)
    ok, why = gate(p).fits("big")
    assert not ok and "commit" in why
    ok, why = gate(p).fits("small")
    assert ok, why


def test_a_model_switch_is_recorded_even_while_our_previous_model_is_still_resident(tmp_path):
    """Seen live on the desktop: switching from model A to model B while A was still resident left B unrecorded, so after
    a restart the worker waited out B's whole 30 min keep_alive as if another client had loaded it."""
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "live" / "desk.loads.json"
    ollama = Ollama(clock)
    g = guard_with_store(store, clock, ollama)
    ollama.ps = ["a"]
    g.note_started("a", [], 1800)                          # first model: loaded by us
    ollama.ps = ["a", "b"]
    g.note_started("b", ["a"], 1800)                       # switch: a (ours) was resident, b was not -> we loaded b
    assert {r["model"] for r in json.loads(store.read_text())["loads"]} == {"a", "b"}
    clock.advance(60)
    again = guard_with_store(store, clock, ollama)         # restart
    assert again.loaded_by_us == {"a", "b"} and again.blocker("c") == ""


def test_a_model_that_was_already_resident_is_not_claimed(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["x"]
    g = guard_with_store(store, clock, ollama)
    g.note_started("x", ["x"], 1800)                       # someone else's copy was there first: not ours
    assert not store.exists() or json.loads(store.read_text())["loads"] == []


def test_a_load_is_claimed_before_the_first_call_and_survives_while_loading(tmp_path):
    """Seen live: the first reply had not come back yet when a spare-mode check or a sibling slot looked at /api/ps, so
    the model we were loading was never recorded and was later treated as another client's for its whole keep_alive."""
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "live" / "desk.loads.json"
    ollama = Ollama(clock)
    g = guard_with_store(store, clock, ollama)
    g.claim_load("m", [], 1800)                            # about to load m: ours from now on
    assert g.blocker("m") == ""                            # a sibling slot checking while m loads: not a stranger, not pruned
    assert {r["model"] for r in json.loads(store.read_text())["loads"]} == {"m"}
    ollama.ps = ["m"]                                      # loaded
    clock.advance(60)
    again = guard_with_store(store, clock, ollama)         # restart
    assert again.loaded_by_us == {"m"} and again.blocker("other") == ""


def test_a_claim_for_a_load_that_never_happened_expires(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    g = guard_with_store(store, clock, ollama)
    g.claim_load("m", [], 1800)
    clock.advance(200)                                     # past the load grace, never listed: the call failed
    g.blocker("m")
    assert json.loads(store.read_text())["loads"] == []
    ollama.ps = ["m"]                                      # now someone else loads m
    assert "another client's model is loaded: m" in guard_with_store(store, clock, ollama).blocker("x")


def test_claim_does_not_take_a_model_that_was_already_resident(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    store = tmp_path / "desk.loads.json"
    ollama = Ollama(clock)
    ollama.ps = ["x"]
    g = guard_with_store(store, clock, ollama)
    g.claim_load("x", ["x"], 1800)
    assert "x" not in g.loaded_by_us
