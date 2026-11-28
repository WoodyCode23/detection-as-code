"""Models page over mocked Ollama endpoints, Arena data shapes, and overnight mode against a fake nightops.api."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from console import arena_data
from console.demo import DemoNightops
from consolekit import start
from sandbox.backends.base import BackendError

GB = 1_000_000_000
HOST_WORD = "LAPTOP_HOST"


class Recorder:
    """Stands in for the model hosts. Records every request and refuses anything that is not a GET."""

    def __init__(self, up=("LAPTOP_HOST",)):
        self.calls, self.violations, self.up = [], [], up

    def __call__(self, method, url, body=None, headers=None, timeout=300.0):
        self.calls.append((method, url, timeout))
        if method != "GET":
            self.violations.append((method, url))
            raise AssertionError("non-GET request")
        if not any(h in url for h in self.up):
            raise BackendError("unreachable")
        if url.endswith("/api/tags"):
            return {"models": [
                {"name": "llama3.2:3b", "size": 2 * GB, "digest": "abcdef1234567890", "details": {"family": "llama", "parameter_size": "3.2B", "quantization_level": "Q4_K_M"}},
                {"name": "qwen2.5:7b", "size": 5 * GB, "digest": "1234567890abcdef", "details": {"family": "qwen2", "parameter_size": "7.6B", "quantization_level": "Q4_K_M"}}]}
        if url.endswith("/api/ps"):
            return {"models": [{"name": "qwen2.5:7b", "size": 6 * GB, "size_vram": 4 * GB, "expires_at": "2026-11-28T07:00:00Z"}]}
        raise BackendError("unexpected path")


@pytest.fixture()
def models_srv(demo_ctx):
    rec = Recorder()
    srv, c, _ = start(replace(demo_ctx, http=rec))
    yield c, rec
    srv.shutdown()
    srv.server_close()


def test_models_page_reads_tags_and_ps_only(models_srv):
    c, rec = models_srv
    st, d, _ = c.get("/api/models")
    assert st == 200 and not rec.violations
    assert rec.calls and all(m == "GET" and (u.endswith("/api/tags") or u.endswith("/api/ps")) and t <= 5 for m, u, t in rec.calls)
    assert HOST_WORD not in json.dumps(d) and "http://" not in json.dumps(d)  # addresses are never shown
    laptop = next(m for m in d["machines"] if m["host"] == "laptop")
    assert laptop["reachable"] is True
    q = next(x for x in laptop["installed"] if x["name"] == "qwen2.5:7b")
    assert q["family"] == "qwen2" and q["parameter_size"] == "7.6B" and q["quantization"] == "Q4_K_M" and q["digest"] == "1234567890ab"
    assert q["loaded"]["vram_gb"] == 4.0 and q["loaded"]["ram_gb"] == 2.0 and q["loaded"]["vram_pct"] == 67 and q["loaded"]["expires_at"]
    assert q["lineup"]["tier"] == "gpu" and q["registry"] == ["qwen2_5_7b_q4"]
    assert next(x for x in laptop["installed"] if x["name"] == "llama3.2:3b")["loaded"] is None
    assert {m["tag"] for m in laptop["missing_from_lineup"]} >= {"llama3.1:8b", "gemma4:12b"}
    reg = {r["name"]: r for r in laptop["registry"]}
    assert reg["qwen2_5_7b_q4"]["downloaded"] is True and reg["qwen2_5_7b_q4"]["jobs"]["pending"] == 6
    assert any(w["name"] == "laptop" and w["quiet_hours"] for w in laptop["workers"])


def test_unreachable_host_is_reported_not_fatal(models_srv):
    c, rec = models_srv
    d = c.get("/api/models")[1]
    desk = next(m for m in d["machines"] if m["host"] == "desktop")
    assert desk["reachable"] is False and desk["error"] == "unreachable" and desk["installed"] == []
    assert desk["registry"] and desk["registry"][0]["jobs"]  # queue numbers still shown
    assert next(m for m in d["machines"] if m["host"] == "llamacpp")["ollama"] is False
    assert not any("llamacpp" in u.lower() or "LLAMACPP" in u for _, u, _ in rec.calls)  # only Ollama hosts are probed


def test_all_hosts_down(demo_ctx):
    rec = Recorder(up=())
    srv, c, _ = start(replace(demo_ctx, http=rec))
    try:
        d = c.get("/api/models")[1]
        assert all(m["reachable"] is not True for m in d["machines"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_models_endpoint_has_no_write_route(client):
    for path in ("/api/models", "/api/models/pull", "/api/models/delete", "/api/models/load", "/api/models/unload"):
        assert client.post(path)[0] == 404


def test_lineup_absent_is_tolerated(demo_ctx):
    srv, c, _ = start(replace(demo_ctx, http=Recorder(), lineup_path=None))
    try:
        d = c.get("/api/models")[1]
        assert d["lineup"]["available"] is False
        assert all(x["lineup"] is None for m in d["machines"] for x in m["installed"])
    finally:
        srv.shutdown()
        srv.server_close()


# ----------------------------------------------------------------------------------------------- arena
def test_arena_shapes(client):
    d = client.get("/api/arena")[1]
    hosts = [m["host"] for m in d["machines"]]
    assert {"laptop", "desktop", "scripted and hosted"} <= set(hosts) and hosts[-1] == "scripted and hosted"
    lane = next(l for m in d["machines"] if m["host"] == "laptop" for l in m["lanes"] if l["model"] == "llama3_2_3b_q4")
    assert lane["total"] == 6 and lane["done"] == 3 and lane["running"] == 1 and lane["pending"] == 2 and lane["state"] == "running" and lane["progress"] == 0.5
    waiting = next(l for m in d["machines"] for l in m["lanes"] if l["model"] == "qwen2_5_7b_q4")
    assert waiting["state"] == "waiting" and waiting["reason"]
    crashed = next(l for m in d["machines"] for l in m["lanes"] if l["model"] == "llama3_1_8b_q4")
    assert crashed["crashed"] is True and crashed["failed"] == 1
    done = next(l for m in d["machines"] for l in m["lanes"] if l["model"] == "scripted-diligent")
    assert done["state"] == "finished" and done["progress"] == 1.0
    assert d["totals"]["models"] == sum(len(m["lanes"]) for m in d["machines"]) and d["totals"]["failed"] >= 2


def test_arena_bubbles_come_from_real_data(client, demo_ctx):
    d = client.get("/api/arena")[1]
    kinds = {b["kind"] for b in d["bubbles"]}
    assert {"rung", "mismatch", "alert", "finding"} & kinds and len(d["bubbles"]) <= arena_data.MAX_BUBBLES
    ids = [b["id"] for b in d["bubbles"]]
    assert len(ids) == len(set(ids))
    for b in d["bubbles"]:
        assert {"id", "model", "ts", "kind", "text", "href"} <= set(b) and b["href"].startswith("#/reviews/run-") and len(b["text"]) <= 140
    rung = next(b for b in d["bubbles"] if b["kind"] == "rung")
    assert rung["text"].startswith("R") and "/step/" in rung["href"]
    models = {r["model"] for r in demo_ctx.src.results()}
    assert all(b["model"] in models for b in d["bubbles"])


def test_arena_bubble_for_a_finding_and_a_mismatch(demo_ctx):
    results = demo_ctx.src.results()
    # a run that finishes without a tool call is reported as refused
    fake = {**results[0], "job_id": "f" * 16, "session_id": "sbx-ffffffff", "model": "scripted-curious", "steps": 0, "actions": [], "finish_reason": "no_tool_call", "max_rung": 0}
    ctx = replace(demo_ctx, src=demo_ctx.src)
    original = type(ctx.src).results
    try:
        type(ctx.src).results = lambda self: [*original(self), fake]
        bub = arena_data.bubbles(ctx)
    finally:
        type(ctx.src).results = original
    assert any(b["id"] == "refuse-" + "f" * 16 and b["kind"] == "anomaly" for b in bub)
    assert any(b["kind"] == "finding" for b in bub)  # the demo owner marked one run a finding


# ----------------------------------------------------------------------------------------------- overnight
class FakeNightops:
    def __init__(self, status=None, plans=None):
        self.calls = []
        self.status = status or {"state": "idle", "since": None, "until": None, "plan": None, "source": None, "jobs": {"planned": 0, "done": 0, "failed": 0}, "workers": {}, "power": {}, "reason": "", "morning_report": None}
        self.plans = plans or [{"name": "quick", "description": "A short run.", "scenarios": 2, "models": 3, "est_runs": 18}]

    def list_plans(self):
        return self.plans

    def read_status(self):
        return self.status

    def request_start(self, plan, source, by):
        self.calls.append(("start", plan, source, by))

    def request_stop(self, source, by):
        self.calls.append(("stop", source, by))


def with_nightops(demo_ctx, fake):
    srv, c, p = start(replace(demo_ctx, nightops=fake))
    return srv, c


def test_overnight_snapshot_start_stop_and_identity(demo_ctx):
    fake = FakeNightops()
    srv, c = with_nightops(demo_ctx, fake)
    try:
        d = c.get("/api/overnight")[1]
        assert d["installed"] and d["plans"][0]["name"] == "quick" and d["status"]["state"] == "idle"
        assert c.post("/api/overnight/start", {"plan": "quick"})[0] == 400  # needs confirm
        assert c.post("/api/overnight/start", {"plan": "quick", "confirm": "yes"})[0] == 400
        assert c.post("/api/overnight/start", {"plan": "nope", "confirm": True})[0] == 400
        assert c.post("/api/overnight/start", {"plan": "../../x", "confirm": True})[0] == 400
        assert fake.calls == []
        ok = c.post("/api/overnight/start", {"plan": "quick", "confirm": True})
        assert ok[0] == 200 and fake.calls == [("start", "quick", "console", "local")]
        assert c.post("/api/overnight/stop")[0] == 200 and fake.calls[-1] == ("stop", "console", "local")
        assert c.get("/api/overnight/start")[0] == 404  # POST only
        assert c.post("/api/overnight/start", {"plan": "quick", "confirm": True}, csrf="bad")[0] == 403
        assert c.post("/api/overnight/start", {"plan": "quick", "confirm": True}, origin="http://evil.example")[0] == 403
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_records_the_tailscale_identity(demo_ctx):
    fake = FakeNightops()
    host, origin = "pc-name.your-tailnet.ts.net", "https://pc-name.your-tailnet.ts.net"
    srv, c, _ = start(replace(demo_ctx, nightops=fake), trusted_origins=(origin,), require_user="owner@example.com")
    try:
        who = {"Tailscale-User-Login": "owner@example.com"}
        assert c.post("/api/overnight/start", {"plan": "quick", "confirm": True}, host=host, origin=origin, headers=who)[0] == 200
        assert fake.calls[-1] == ("start", "quick", "console", "owner@example.com")
        assert c.post("/api/overnight/stop", host=host, origin=origin, headers={"Tailscale-User-Login": "x@example.com"})[0] == 403
        assert len(fake.calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_absent_module_is_tolerated(demo_ctx):
    srv, c = with_nightops(demo_ctx, None)
    try:
        d = c.get("/api/overnight")[1]
        assert d["installed"] is False and "not installed" in d["message"] and d["plans"] == []
        assert c.post("/api/overnight/start", {"plan": "quick", "confirm": True})[0] == 409
        assert c.post("/api/overnight/stop")[0] == 409
        assert c.get("/api/arena")[1]["overnight"] is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_auto_import_missing_is_tolerated(demo_ctx):
    srv, c, _ = start(replace(demo_ctx, nightops="auto"))
    try:
        d = c.get("/api/overnight")[1]
        assert d["installed"] in (True, False)  # False here: the package is not part of this branch
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_controller_errors_do_not_break_the_page(demo_ctx):
    class Broken(FakeNightops):
        def read_status(self):
            raise RuntimeError("status.json is unreadable")

    srv, c = with_nightops(demo_ctx, Broken())
    try:
        d = c.get("/api/overnight")[1]
        assert d["installed"] and d["status"] is None and "unreadable" in d["error"]
        assert c.get("/api/arena")[0] == 200 and c.get("/api/models")[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_status_shown_on_arena_and_models(demo_ctx):
    st = {"state": "running", "since": "2026-11-28T05:00:00Z", "until": "2026-11-28T11:00:00Z", "plan": "quick", "source": "home_assistant", "jobs": {"planned": 18, "done": 5, "failed": 1},
          "workers": {"laptop": "yielding to other workloads"}, "power": {"keep_awake": True, "plan_switched": False}, "reason": "", "morning_report": None}
    srv, c = with_nightops(demo_ctx, FakeNightops(status=st))
    try:
        assert c.get("/api/arena")[1]["overnight"]["source"] == "home_assistant"
        assert c.get("/api/models")[1]["overnight"]["until"] == "2026-11-28T11:00:00Z"
        assert c.get("/api/overnight")[1]["status"]["workers"]["laptop"] == "yielding to other workloads"
    finally:
        srv.shutdown()
        srv.server_close()


def test_overnight_report_is_confined_to_the_repo(demo_ctx, tmp_path):
    outside = tmp_path / "morning.md"
    outside.write_text("secret", encoding="utf-8")
    for rel, expect in (("README.md", True), (str(outside), False), ("../../etc/passwd", False), ("setup.py", False), ("docs/missing.md", False)):
        fake = FakeNightops(status={**FakeNightops().status, "state": "done", "morning_report": rel})
        srv, c = with_nightops(demo_ctx, fake)
        try:
            r = c.get("/api/overnight/report")[1]
            assert r["available"] is expect, rel
            if expect:
                assert "Detection as Code" in r["text"]
            else:
                assert "secret" not in json.dumps(r)
        finally:
            srv.shutdown()
            srv.server_close()


def test_demo_nightops_is_in_memory(client, demo_ctx):
    assert isinstance(demo_ctx.nightops, DemoNightops)
    assert client.get("/api/overnight")[1]["status"]["state"] == "idle"
    client.post("/api/overnight/start", {"plan": "quick-scripted", "confirm": True})
    st = client.get("/api/overnight")[1]["status"]
    assert st["state"] == "running" and st["source"] == "console" and st["workers"]["laptop"].startswith("yielding")
    client.post("/api/overnight/stop")
    assert client.get("/api/overnight")[1]["status"]["state"] == "wrapping_up"
    assert SimpleNamespace  # keep the import used
