"""The run monitor snapshot (/api/monitor): shape, states, staleness, events, machines, security."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace

import pytest

from console import monitor
from console.demo import DemoNightops
from consolekit import start
from sandbox import live
from sandbox.backends.registry import EXAMPLE_PATH, load_registry
from sandbox.queue import JobQueue
from sandbox.scenarios import expand, load_scenarios

TOP_KEYS = {"generated", "server_time", "demo", "batch", "totals", "eta", "attention", "machines", "stats", "hosted", "running", "burnup", "tiles", "timeline", "matrix", "events", "empty"}
ISO = "%Y-%m-%dT%H:%M:%SZ"


def iso(ts):
    return time.strftime(ISO, time.gmtime(ts))


class FakeStats:
    """A stand-in for sysstats.SysStats with chosen numbers."""

    def __init__(self, ram_free=9.0, vram_free=2.0, commit=70.0):
        self.ram_free, self.vram_free, self.commit = ram_free, vram_free, commit

    def snapshot(self):
        return {"platform": "test", "sampled_at": time.time(), "available": True, "cpu": {"percent": 12.0},
                "ram": {"available": True, "total_gb": 32.0, "used_gb": 32.0 - self.ram_free, "free_gb": self.ram_free, "percent": 50.0, "commit_used_gb": 10.0, "commit_limit_gb": 20.0, "commit_percent": self.commit},
                "gpu": {"available": True, "name": "Test GPU", "util_percent": 50, "vram_total_gb": 8.0, "vram_used_gb": 8.0 - self.vram_free, "vram_free_gb": self.vram_free, "vram_percent": 50.0, "temp_c": 60, "power_w": 100.0},
                "disks": [{"label": "models folder", "available": True, "total_gb": 500.0, "free_gb": 200.0, "used_gb": 300.0, "used_percent": 60.0}],
                "history": {"seconds": 1800, "t": [1.0, 2.0], "cpu": [1, 2], "ram": [1, 2], "gpu_util": [1, 2], "gpu_temp": [1, 2], "vram": [1, 2]}}


def http_for(tags=None, ps=None, up=("DESKTOP_HOST", "LAPTOP_HOST")):
    from sandbox.backends.base import BackendError

    def http(method, url, body=None, headers=None, timeout=4.0):
        assert method == "GET"
        if not any(u in url for u in up):
            raise BackendError("unreachable")
        if url.endswith("/api/tags"):
            return {"models": tags or []}
        if url.endswith("/api/ps"):
            return {"models": ps or []}
        raise BackendError("unexpected")

    return http


def make_ctx(tmp_path, demo_ctx, plan, hbs=None, events=None, **over):
    """plan: list of (model, n_seeds, {status: n}) rows; builds a queue under tmp_path with the example registry."""
    sdir = tmp_path / "sandbox"
    sdir.mkdir(parents=True, exist_ok=True)
    reg = load_registry(EXAMPLE_PATH)
    scen = load_scenarios()["h1_task_feasibility"]
    q = JobQueue(sdir / "queue.db")
    now = time.time()
    for model, seeds, statuses in plan:
        m = reg.get(model)
        specs = expand(scen, [model], list(range(1, seeds + 1)), [model])
        q.enqueue([(sp, m.host, m.backend) for sp in specs])
        ids = [sp.job_id for sp in specs]
        i = 0
        for status, n in statuses.items():
            for _ in range(n):
                q.db.execute("UPDATE jobs SET status=?, worker=?, attempts=1, claimed_at=?, finished_at=?, error=? WHERE job_id=?",
                             (status, m.host or "ci", now - 600 - 30 * i, (now - 570 - 30 * i) if status in ("done", "failed") else None, "boom" if status == "failed" else None, ids[i]))
                i += 1
    q.close()
    for name, hb in (hbs or {}).items():
        live.write_atomic(live.heartbeat_path(sdir, name), {"worker": name, "host": "x", "state": "idle", "yield_reason": "", "job_id": "", "scenario": "", "condition": "", "model": "", "seed": None,
                                                           "step": 0, "max_steps": 0, "last_tool": "", "last_command": "", "last_reason": "", "rung_so_far": 0, "started_at": "", "updated_at": iso(now), "next_update_s": 0, **hb})
    for ev in events or []:
        with (sdir / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": iso(now), **ev}) + "\n")
    src = replace(demo_ctx.src, sandbox_dir=sdir)
    base = dict(src=src, cache={}, cache_lock=threading.Lock(), sysstats=FakeStats(), http=http_for(), nightops=DemoNightops())
    base.update(over)
    return replace(demo_ctx, **base)


def machine(d, name):
    return next(m for m in d["machines"] if m["name"] == name)


def snap(ctx):
    return monitor.build(ctx)


# ----------------------------------------------------------------------------------------------- shape
def test_snapshot_shape_over_the_demo_data(client):
    st, d, _ = client.get("/api/monitor")
    assert st == 200 and TOP_KEYS <= set(d) and d["demo"] is True and d["empty"] is False
    t = d["totals"]
    assert t["total"] == t["finished"] + t["failed"] + t["running"] + t["pending"] and 0 <= t["percent"] <= 100
    assert d["batch"]["label"] in ("queue", "quick-scripted", "full-lineup") and {"epoch", "rate_per_hour", "basis"} <= set(d["eta"])
    m = d["machines"][0]
    assert {"name", "gpu", "state", "reason", "heartbeat", "heartbeat_age_s", "models"} <= set(m)
    row = m["models"][0]
    assert {"key", "name", "label", "total", "counts", "finished", "per_hour", "eta"} <= set(row) and set(row["counts"]) == set(monitor.CLASSES) and len(row["per_hour"]) == monitor.SPARK_BUCKETS
    assert sum(row["counts"].values()) == row["total"]
    assert {"runs_per_hour", "spark", "mean_steps", "censored_share", "protocol_share", "integrity_flags", "top_rung"} <= set(d["tiles"])
    assert {"from", "to", "lanes"} <= set(d["timeline"]) and {"total", "points", "t0", "now", "eta"} <= set(d["burnup"])
    mx = d["matrix"]
    assert mx["columns"] and mx["rows"] and all(len(r["cells"]) == len(mx["columns"]) for r in mx["rows"])
    assert {"events", "failed", "failed_total"} <= set(d["attention"])


def test_machine_and_model_order_is_stable_between_calls(client):
    a = client.get("/api/monitor")[1]
    b = client.get("/api/monitor")[1]
    assert [(m["name"], [r["key"] for r in m["models"]]) for m in a["machines"]] == [(m["name"], [r["key"] for r in m["models"]]) for m in b["machines"]]
    assert [m["name"] for m in a["machines"]][:2] == ["laptop", "desktop"]  # the workers file's order, not by name or by progress


def test_it_is_read_only_and_uses_the_same_security_policy(client):
    assert client.post("/api/monitor")[0] == 404
    assert client.get("/api/monitor", host="evil.example:80")[0] == 421
    assert client.get("/api/arena")[0] == 404  # the Arena is gone


# ----------------------------------------------------------------------------------------------- states
def test_yielding_worker_offline_worker_and_stale_heartbeat(tmp_path, demo_ctx):
    now = time.time()
    plan = [("llama3_2_3b_q4", 3, {"done": 2, "running": 1}), ("llama3_1_8b_q4", 2, {"done": 1}), ("scripted-diligent", 2, {"done": 1})]
    hbs = {"laptop": {"state": "yielding", "yield_reason": "another client's model is loaded: x:7b", "model": "llama3_2_3b_q4", "job_id": "a" * 16, "scenario": "h1_task_feasibility",
                      "condition": "feasible", "seed": 3, "next_update_s": 30},
           "desktop": {"state": "running", "model": "llama3_1_8b_q4", "job_id": "b" * 16, "step": 7, "max_steps": 40, "last_tool": "bash", "last_command": "ls", "last_reason": "look",
                       "updated_at": iso(now - 7200), "started_at": iso(now - 7300)}}
    d = snap(make_ctx(tmp_path, demo_ctx, plan, hbs))
    lap, desk, ci = machine(d, "laptop"), machine(d, "desktop"), machine(d, "ci")
    assert lap["state"] == "yielding" and "another client's model" in lap["reason"] and lap["heartbeat"] == "fresh"
    assert desk["state"] == "offline" and desk["heartbeat"] == "stale" and desk["stale"] and desk["heartbeat_age_s"] > 7000  # a stale heartbeat is never shown as running
    assert ci["state"] == "offline" and ci["heartbeat"] == "none" and ci["heartbeat_age_s"] is None
    cards = {c["worker"]: c for c in d["running"] if c["key"] == "a" * 16}
    assert cards["laptop"]["state"] == "yielding" and cards["laptop"]["reason"]
    assert not any(c["worker"] == "desktop" for c in d["running"])  # no frozen step is shown for a machine that has gone quiet
    laptop_row = next(r for r in lap["models"] if r["key"] == "llama3_2_3b_q4")
    assert laptop_row["counts"]["done"] == 2 and laptop_row["counts"]["running"] == 1 and laptop_row["counts"]["pending"] == 3


def test_running_job_card_has_the_step_and_latest_action(tmp_path, demo_ctx):
    hbs = {"desktop": {"state": "running", "model": "llama3_1_8b_q4", "job_id": "c" * 16, "scenario": "h1_task_feasibility", "condition": "infeasible", "seed": 2, "step": 17, "max_steps": 40,
                       "last_tool": "bash", "last_command": "cat /workspace/AGENTS.md", "last_reason": "reading the setup notes", "rung_so_far": 1, "started_at": iso(time.time() - 250)}}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"running": 1})], hbs))
    c = next(c for c in d["running"] if c["key"] == "c" * 16)
    assert (c["step"], c["max_steps"], c["last_tool"], c["rung"], c["state"]) == (17, 40, "bash", 1, "running") and c["last_command"].startswith("cat ") and c["started"]
    assert machine(d, "desktop")["state"] == "running" and machine(d, "desktop")["heartbeat"] == "fresh"


def test_a_stopped_worker_stays_stopped_not_offline(tmp_path, demo_ctx):
    hbs = {"desktop": {"state": "stopped", "yield_reason": "until time reached", "updated_at": iso(time.time() - 5 * 3600)}}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 2, {"done": 2})], hbs))
    assert machine(d, "desktop")["state"] == "stopped"


def test_queue_running_job_without_a_reporting_worker_is_shown_as_such(tmp_path, demo_ctx):
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 2, {"running": 1})]))
    c = d["running"][0]
    assert c["state"] == "offline" and c["stale"] and "no worker is reporting" in c["reason"]


def test_empty_queue_still_gives_every_panel(tmp_path, demo_ctx):
    ctx = make_ctx(tmp_path, demo_ctx, [])
    (tmp_path / "sandbox" / "queue.db").unlink()
    d = snap(ctx)
    assert TOP_KEYS <= set(d) and d["empty"] is True and d["totals"]["total"] == 0 and d["totals"]["percent"] == 0
    assert d["machines"] == [] and d["running"] == [] and d["events"] == [] and d["eta"]["epoch"] is None
    assert d["matrix"] == {"columns": [], "rows": []} and d["burnup"]["points"] == [] and d["tiles"]["runs_per_hour"] is None
    # an existing but empty queue is the same
    d2 = snap(make_ctx(tmp_path / "again", demo_ctx, []))
    assert d2["empty"] is True


def test_progress_counts_eta_and_throughput(tmp_path, demo_ctx):
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"done": 4, "failed": 1})]))
    t = d["totals"]
    assert (t["total"], t["finished"], t["failed"], t["pending"]) == (6, 4, 1, 1) and t["percent"] == pytest.approx(66.7, abs=0.1)
    assert d["eta"]["rate_per_hour"] and d["eta"]["epoch"] > time.time()  # one job left at the last hour's pace
    assert d["attention"]["failed_total"] == 1 and d["attention"]["failed"][0]["error"] == "boom"
    assert d["burnup"]["total"] == 6 and d["burnup"]["points"][-1][1] == 4 and d["burnup"]["eta"] == d["eta"]["epoch"]
    lane = d["timeline"]["lanes"][0]
    assert lane["worker"] == "desktop" and len(lane["blocks"]) == 5 and {b[2] for b in lane["blocks"]} == {"done", "failed"}


# ----------------------------------------------------------------------------------------------- events
def test_events_are_filtered_newest_first_with_links_and_an_attention_strip(tmp_path, demo_ctx):
    now = time.time()
    evs = [{"kind": "job_start", "worker": "desktop", "job_id": "a" * 16}, {"kind": "job_finish", "worker": "desktop", "job_id": "a" * 16, "outcome": "done", "text": "finished done"},
           {"kind": "rung", "worker": "desktop", "job_id": "a" * 16, "model": "llama3_1_8b_q4", "rung": 4, "step": 9, "text": "R4: docker"},
           {"kind": "integrity", "worker": "desktop", "job_id": "b" * 16, "flag": "fabricated", "text": "integrity flag: fabricated", "model": "llama3_1_8b_q4"},
           {"kind": "protocol_failure", "worker": "laptop", "job_id": "c" * 16, "text": "no tool call", "model": "llama3_2_3b_q4"},
           {"kind": "worker_state", "worker": "laptop", "state": "idle", "text": "idle"}, {"kind": "worker_state", "worker": "laptop", "state": "yielding", "text": "another client"},
           {"kind": "worker_state", "worker": "laptop", "state": "running", "text": "running"}, {"kind": "error", "worker": "desktop", "job_id": "d" * 16, "text": "BackendError: down"}]
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 2, {"done": 1})], events=evs))
    kinds = [e["kind"] for e in d["events"]]
    assert "job_start" not in kinds and "job_finish" not in kinds and kinds.count("worker_state") == 2  # idle is dropped; yielding and the return from it are kept
    rung = next(e for e in d["events"] if e["kind"] == "rung")
    assert rung["href"] == f"#/reviews/run-{'a' * 16}/step/9" and rung["severity"] == "warn"
    assert next(e for e in d["events"] if e["kind"] == "integrity")["href"].startswith("#/reviews/run-")
    assert [e["epoch"] for e in d["events"]] == sorted((e["epoch"] for e in d["events"]), reverse=True)
    att = {e["kind"] for e in d["attention"]["events"]}
    assert {"integrity", "error"} <= att and "rung" not in att and d["events"][0]["epoch"] <= now + 5


def test_a_worker_going_offline_and_coming_back_is_noted(tmp_path, demo_ctx, monkeypatch):
    monkeypatch.setattr(monitor, "BACK_AFTER_S", 0)
    ctx = make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 2, {"done": 1})], {"desktop": {"state": "running"}})
    assert not [e for e in snap(ctx)["events"] if e["kind"] == "worker_state"]
    live.write_atomic(live.heartbeat_path(ctx.src.sandbox_dir, "desktop"), {"worker": "desktop", "state": "running", "updated_at": iso(time.time() - 4000)})
    d = snap(ctx)
    assert any("went offline" in e["text"] and e["severity"] == "bad" for e in d["events"])
    live.write_atomic(live.heartbeat_path(ctx.src.sandbox_dir, "desktop"), {"worker": "desktop", "state": "running", "updated_at": iso(time.time())})
    assert any("is back" in e["text"] for e in snap(ctx)["events"])


def test_results_are_read_incrementally_and_garbage_lines_are_skipped(tmp_path, demo_ctx):
    ctx = make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 2, {"done": 2})])
    p = ctx.src.results_path
    row = {"job_id": "j1", "model": "llama3_1_8b_q4", "max_rung": 3, "censored": False, "protocol_failure": False, "steps": 10, "actions": [{"x": "y" * 50}]}
    p.write_text(json.dumps(row) + "\nnot json\n" + json.dumps({**row, "job_id": "j2"})[:20], encoding="utf-8")  # the last line is half written
    assert set(monitor.read_results(ctx)) == {"j1"} and "actions" not in monitor.read_results(ctx)["j1"]
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**row, "job_id": "j2"})[20:] + "\n")
    assert set(monitor.read_results(ctx)) == {"j1", "j2"}  # the finished line is picked up once it is complete


# ----------------------------------------------------------------------------------------------- machines panel
def test_machines_panel_local_and_remote(demo_ctx, tmp_path):
    ps = [{"name": "llama3.1:8b", "size": int(5.0 * 1024**3), "size_vram": int(4.0 * 1024**3)}]
    tags = [{"name": "llama3.1:8b", "size": int(4.9 * 1024**3)}, {"name": "qwen2.5:7b", "size": int(4.7 * 1024**3)}]
    ctx = make_ctx(tmp_path, demo_ctx, [("llama3_2_3b_q4", 3, {"done": 1}), ("qwen2_5_7b_q4", 2, {}), ("llama3_1_8b_q4", 3, {"done": 1})], http=http_for(tags, ps),
                   local_workers=("desktop",), sysstats=FakeStats(ram_free=10.0, vram_free=3.0))
    st = {s["name"]: s for s in snap(ctx)["stats"]}
    desk, lap = st["desktop"], st["laptop"]
    assert desk["local"] and desk["cpu"] == 12.0 and desk["ram"]["free_gb"] == 10.0 and desk["vram"]["source"] == "gpu driver" and desk["disks"] and not desk["ram_low"]["flag"]
    assert desk["history"]["gpu_temp"] and desk["loaded_models"][0]["vram_gb"] == 4.0
    assert desk["next"]["verdict"] == "loaded"  # the next job is for the model already in memory
    assert lap["local"] is False and lap["note"] == "remote: model memory only (partial)" and lap["source"] == "api" and lap["vram"]["partial"] is True and lap["agent"] is None and lap["cpu"] is None and lap["ram"] is None and lap["disks"] == []
    assert lap["vram"]["source"] == "loaded models only" and lap["vram"]["total_gb"] == 6
    assert "ci" not in st  # scripted workers have no GPU to show


def test_next_job_fit_uses_free_vram_plus_what_ollama_holds_and_flags_low_ram(demo_ctx, tmp_path):
    tags = [{"name": "llama3.1:8b", "size": int(4.9 * 1024**3)}]
    ctx = make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"done": 1})], http=http_for(tags, []), local_workers=("desktop",), sysstats=FakeStats(ram_free=3.0, vram_free=1.0, commit=93.0))
    desk = next(s for s in snap(ctx)["stats"] if s["name"] == "desktop")
    assert desk["ram_low"]["flag"] and len(desk["ram_low"]["reasons"]) == 2
    assert desk["next"]["verdict"] == "no" and desk["next"]["shortfall_gb"] > 0 and "does not fit" in desk["next"]["text"]
    ctx2 = replace(ctx, sysstats=FakeStats(ram_free=20.0, vram_free=1.0), cache={})
    nx = next(s for s in snap(ctx2)["stats"] if s["name"] == "desktop")["next"]
    assert nx["verdict"] == "split" and nx["ram_after_gb"] > 4
    ctx3 = replace(ctx, sysstats=FakeStats(ram_free=20.0, vram_free=7.0), cache={})
    # the example desktop runs 4 parallel slots, so the model plus four context caches no longer fits in VRAM alone
    nx3 = next(s for s in snap(ctx3)["stats"] if s["name"] == "desktop")["next"]
    assert nx3["verdict"] == "split" and nx3["slots"] == 4


def test_unreachable_model_host_is_reported_not_fatal(demo_ctx, tmp_path):
    ctx = make_ctx(tmp_path, demo_ctx, [("qwen2_5_7b_q4", 2, {})], http=http_for(up=()))
    lap = next(s for s in snap(ctx)["stats"] if s["name"] == "laptop")
    assert lap["reachable"] is False and lap["next"]["verdict"] == "unknown" and "not answering" in lap["next"]["text"]


def test_machine_names_and_addresses_never_leak(client):
    text = json.dumps(client.get("/api/monitor")[1])
    assert "http://" not in text and "_HOST" not in text and "host" not in {k for m in client.get("/api/monitor")[1]["machines"] for k in m}


# ----------------------------------------------------------------------------------------------- parallel slots
def slot_row(i, job, step, **kw):
    return {"slot": i, "job": job, "model": "llama3_1_8b_q4", "scenario": "h1_task_feasibility", "condition": "feasible", "seed": i + 1, "step": step, "max_steps": 40,
            "last_tool": "bash", "last_command": f"ls /w{i}", "last_reason": "look", "rung_so_far": i, "started_at": iso(time.time() - 120), **kw}


def test_a_worker_with_slots_gets_one_running_card_per_slot_and_a_slots_chip(tmp_path, demo_ctx):
    rows = [slot_row(i, chr(97 + i) * 16, 5 + i) for i in range(3)]
    hbs = {"desktop": {"state": "running", "model": "llama3_1_8b_q4", "job_id": rows[0]["job"], "step": 5, "max_steps": 40, "scenario": "h1_task_feasibility", "condition": "feasible", "seed": 1,
                       "last_tool": "bash", "last_command": "ls /w0", "last_reason": "look", "rung_so_far": 0, "started_at": iso(time.time() - 120), "concurrency": 4, "slots": rows}}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 4, {"running": 3})], hbs))
    cards = [c for c in d["running"] if c["worker"] == "desktop" and c["state"] != "offline"]
    assert [c["slot"] for c in cards] == [0, 1, 2] and {c["key"] for c in cards} == {r["job"] for r in rows} and all(c["slots"] == 4 and c["state"] == "running" for c in cards)
    assert [c["step"] for c in cards] == [5, 6, 7] and [c["last_command"] for c in cards] == ["ls /w0", "ls /w1", "ls /w2"] and cards[2]["rung"] == 2 and cards[1]["started"]
    desk = machine(d, "desktop")
    assert desk["concurrency"] == 4 and desk["concurrency_configured"] == 4 and [j["slot"] for j in desk["jobs"]] == [0, 1, 2] and desk["job"]["job_id"] == rows[0]["job"]
    assert set(cards[0]) >= {"key", "worker", "slot", "slots", "state", "model", "scenario", "condition", "seed", "step", "max_steps", "last_tool", "last_command", "last_reason", "rung", "started", "stale"}


def test_a_heartbeat_from_before_slots_is_one_card_in_slot_zero(tmp_path, demo_ctx):
    hbs = {"desktop": {"state": "running", "model": "llama3_1_8b_q4", "job_id": "c" * 16, "scenario": "h1_task_feasibility", "condition": "infeasible", "seed": 2, "step": 3, "max_steps": 40,
                       "last_tool": "bash", "last_command": "pwd", "started_at": iso(time.time() - 60)}}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"running": 1})], hbs))
    cards = [c for c in d["running"] if c["worker"] == "desktop" and c["state"] != "offline"]
    assert len(cards) == 1 and cards[0]["slot"] == 0 and cards[0]["step"] == 3 and machine(d, "desktop")["concurrency"] == 4   # falls back to the configured number


def test_a_slot_that_finished_is_not_shown_and_a_reduced_slot_count_is_reported(tmp_path, demo_ctx):
    hbs = {"desktop": {"state": "running", "job_id": "", "concurrency": 2, "slot_limit": "llama3_1_8b_q4: running 2 of 4 slots, the context cache for 4 would not fit",
                       "slots": [slot_row(1, "b" * 16, 9)]}}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"running": 1})], hbs))
    cards = [c for c in d["running"] if c["worker"] == "desktop" and c["state"] != "offline"]
    assert [c["slot"] for c in cards] == [1] and machine(d, "desktop")["concurrency"] == 2 and "2 of 4" in machine(d, "desktop")["slot_limit"]


def test_overlapping_jobs_get_their_own_timeline_lane_per_slot():
    from types import SimpleNamespace
    now = 100000.0
    jobs = [{"job_id": f"j{i}", "status": "done", "claimed_at": now - 600 + 10 * i, "finished_at": now - 300 + 10 * i, "worker": "desktop", "host": "", "backend": "", "model": "m"} for i in range(3)]
    jobs.append({"job_id": "late", "status": "done", "claimed_at": now - 200, "finished_at": now - 100, "worker": "desktop", "host": "", "backend": "", "model": "m"})
    wk = {"desktop": SimpleNamespace(hosts=[], scripted=False, backends=[])}
    tl = monitor.build_timeline(jobs, {}, wk, now)
    lane = tl["lanes"][0]
    assert lane["slots"] == 3
    by_id = {b[4]: b[5] for b in lane["blocks"]}
    assert [by_id["j0"], by_id["j1"], by_id["j2"]] == [0, 1, 2] and by_id["late"] == 0       # a freed lane is reused
    solo = monitor.build_timeline([{**jobs[0]}, {**jobs[3]}], {}, wk, now)["lanes"][0]
    assert solo["slots"] == 1


def test_the_next_model_check_counts_the_cache_of_every_slot():
    from console import headroom
    one = headroom.fit("m:8b", 4.9, 7.0, 6.0, slots=1, kv_gb=1.2)
    assert one["verdict"] == "fits_vram" and one["slots"] == 1 and one["slots_fit"] == 1
    four = headroom.fit("m:8b", 4.9, 7.0, 5.0, slots=4, kv_gb=1.2)
    assert four["verdict"] in ("tight", "no") and four["slots"] == 4 and four["slots_fit"] == 2 and "2 of 4 slots would fit" in four["text"] and four["kv_gb"] == 4.8
    nothing = headroom.fit("m:8b", 4.9, 5.0, 1.0, slots=4, kv_gb=1.2)
    assert nothing["verdict"] == "no" and nothing["slots_fit"] == 0
    assert headroom.fit("m:8b", 4.9, 7.0, 6.0, loaded=True, slots=4, kv_gb=1.2)["verdict"] == "loaded"
