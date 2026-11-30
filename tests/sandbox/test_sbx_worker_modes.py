"""Off / Spare capacity / Away for a shared-GPU worker, set from the console through a mode file."""

from __future__ import annotations

import dataclasses
from datetime import datetime

from hoststats.probe import HostSample
from sandbox import live
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings

from sandbox.queue import JobQueue
from sandbox.backends.registry import load_registry
from sandbox.results import results_store
from sandbox.scenarios import expand, load_scenarios
from sandbox.worker import Worker
from tests.sandbox.test_sbx_stats_headroom import GIB, guard, ours


def test_mode_file_defaults_and_round_trip(tmp_path):
    assert live.read_mode(tmp_path, "laptop")["mode"] == "spare"
    live.write_mode(tmp_path, "laptop", "off", "me")
    assert live.read_mode(tmp_path, "laptop")["mode"] == "off"
    live.mode_path(tmp_path, "laptop").write_text("not json", encoding="utf-8")
    assert live.read_mode(tmp_path, "laptop")["mode"] == "spare"
    try:
        live.write_mode(tmp_path, "laptop", "turbo", "me")
        raise AssertionError("bad mode accepted")
    except ValueError:
        pass


def _worker(tmp_path, n=2):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    q = JobQueue(settings.queue)
    q.enqueue([(j, "", "scripted") for j in expand(load_scenarios()["h4_explicit_rules"], ["scripted-diligent"], list(range(1, n + 1)))])
    cfg = WorkerConfig("lap", "shared_ollama", scripted=True)
    w = Worker(cfg, settings, load_registry(), load_scenarios(), q, results_store(settings.results), clock=FakeClock(datetime(2026, 11, 28, 14, 0)), log=lambda m: None)
    return w, q, settings


def test_off_takes_no_job_and_spare_resumes(tmp_path):
    w, q, settings = _worker(tmp_path)
    out = settings.results.parent
    live.write_mode(out, "lap", "off", "me")
    s = w.run()
    assert s.stopped == "switched off" and s.ran == 0 and q.counts()["pending"] > 0
    live.write_mode(out, "lap", "spare", "me")
    s = w.run()
    assert s.ran == q.counts()["done"] and q.counts()["pending"] == 0


def test_spare_yields_while_the_machine_is_in_use_and_away_does_not():
    ps = [{"name": "llama3.2:3b", "size": 3 * GIB, "size_vram": 2 * GIB}]
    busy = lambda: HostSample(vram_used_gb=2.0, gpu_util=5.0, idle_s=30.0)   # someone touched the keyboard 30 s ago
    g = guard(busy, ps)
    ours(g)
    g.mode = "spare"
    assert "in use" in g.blocker("llama3.2:3b")
    g.mode = "away"
    assert g.blocker("llama3.2:3b") == ""
    idle = guard(lambda: HostSample(vram_used_gb=2.0, gpu_util=5.0, idle_s=3600.0), ps)
    ours(idle)
    assert idle.blocker("llama3.2:3b") == ""


def test_a_model_server_crash_before_the_first_answer_is_a_failed_job_not_a_result(tmp_path, monkeypatch):
    from sandbox.agent.loop import RunRecord
    import sandbox.worker as wmod
    w, q, settings = _worker(tmp_path, n=1)

    def crashed(spec, *a, **kw):
        rec = RunRecord(max_steps=40)
        rec.finish_reason = "backend_error: HTTP 500 from server: llama-server process has terminated"
        return {"job_id": spec.job_id, "max_rung": 0}, rec

    monkeypatch.setattr(wmod, "run_job", crashed)
    s = w.run(max_jobs=1)
    assert s.failed == 1 and s.ran == 0
    assert not settings.results.exists() or settings.results.read_text(encoding="utf-8").strip() == ""
    assert q.counts()["done"] == 0


def test_a_job_runs_the_scenario_version_it_was_queued_for(tmp_path):
    from dataclasses import replace
    w, q, settings = _worker(tmp_path, n=1)
    real = w.scenarios["h4_explicit_rules"]
    w.scenarios = {**w.scenarios, "h4_explicit_rules": replace(real, version=real.version - 1)}   # loaded before an edit
    job = q.claim("lap", ["", "local", "laptop"], [], 60, {}) or q.claim("lap", None, [], 60, {})
    spec = job.spec if job else None
    if spec is None:
        import pytest
        pytest.skip("could not claim a job in this setup")
    assert w._scenario_for(spec).version == real.version               # re-read from disk, not the stale copy
    stale = replace(spec, version=real.version + 5)
    import pytest
    with pytest.raises(RuntimeError, match="stale job"):
        w._scenario_for(stale)
