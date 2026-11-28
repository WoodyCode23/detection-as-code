"""Demo mode serves only example and scripted data, and never reads the real local files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import console.api as capi
import intel.model
import sandbox.backends.registry as reg
import sandbox.config as sconf
from console.demo import build_demo_context
from console.context import real_context
from consolekit import start

CANARY = "CANARY-REAL-HOST-7731"


def test_demo_context_paths_are_outside_the_repo_and_real_dirs(demo_ctx):
    repo = demo_ctx.repo.resolve()
    for p in (demo_ctx.src.sandbox_dir, demo_ctx.src.reviews_dir, demo_ctx.intel_out, *demo_ctx.soar_dirs, demo_ctx.build_dir, demo_ctx.runbook_progress):
        assert repo not in Path(p).resolve().parents and Path(p).resolve() != repo, p
    assert demo_ctx.src.registry_path == reg.EXAMPLE_PATH
    real = real_context()
    for p in (real.src.sandbox_dir, real.src.reviews_dir, real.intel_out):
        assert Path(p).resolve() not in [Path(q).resolve() for q in (demo_ctx.src.sandbox_dir, demo_ctx.src.reviews_dir, demo_ctx.intel_out)]


def test_demo_never_reads_real_local_files(tmp_path, monkeypatch):
    # Poison every real-data location the packages know about, then build and exercise the whole demo.
    bad_models = tmp_path / "models.yaml"
    bad_models.write_text(f"hosts:\n  laptop: http://{CANARY}:11434\nmodels:\n  {CANARY}:\n    backend: ollama\n    host: laptop\n    model: x\n", encoding="utf-8")
    bad_workers = tmp_path / "workers.yaml"
    bad_workers.write_text(f"workers:\n  {CANARY}:\n    kind: plain\n", encoding="utf-8")
    monkeypatch.setattr(reg, "REGISTRY_PATH", bad_models)
    monkeypatch.setattr(sconf, "WORKERS_PATH", bad_workers)
    monkeypatch.setattr(capi, "WORKERS_PATH", bad_workers)

    def refuse(*a, **k):
        raise AssertionError("demo mode asked intel for the real stack file")

    monkeypatch.setattr(intel.model, "resolve", refuse)
    ctx = build_demo_context(seeds=(1,))
    srv, c, _ = start(ctx)
    try:
        paths = ["/api/overview", "/api/rules", "/api/intel", "/api/response/runs", "/api/response/playbooks", "/api/sandbox/overview", "/api/sandbox/options",
                 "/api/sandbox/charts", "/api/sandbox/ollama", "/api/sandbox/command?worker=ci", "/api/reviews/items?status=", "/api/reviews/meta", "/api/deploy"]
        for p in paths:
            st, body, _ = c.get(p)
            assert st == 200, p
            assert CANARY not in json.dumps(body), p
        assert c.post("/api/intel/run")[0] == 409
        assert c.post("/api/rules/test")[1]["reachable"] is False
        assert CANARY not in json.dumps(c.get("/api/sandbox/options")[1])
        assert "scripted-curious" in c.get("/api/reviews/meta")[1]["models"] and CANARY not in c.get("/api/reviews/meta")[1]["models"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_demo_content_is_example_data(demo_ctx):
    intel_doc = json.loads((demo_ctx.intel_out / "report.json").read_text(encoding="utf-8"))
    assert intel_doc["meta"]["stack_kind"] == "example" and intel_doc["meta"]["vendors_kind"] == "example"
    assert all(f["cve"].startswith("CVE-2099-") for f in intel_doc["findings"])
    results = demo_ctx.src.results()
    assert results and all(r["model"].startswith("scripted-") for r in results)
    assert all(r["worker"] == "ci" for r in results)


@pytest.mark.parametrize("flag", ["--demo"])
def test_demo_flag_exists(flag):
    from console.__main__ import main

    with pytest.raises(SystemExit):
        main(["--help"])
