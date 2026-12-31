"""GET /api/office (the read-only wall-display feed) and the local-only frame setting."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from console import office
from console.context import Context
from console.security import Policy, security_headers

from reviews.sources import Sources

from consolekit import start


def _row(job, model, rung, when, **kw):
    return {"job_id": job, "model": model, "scenario": "h20_backup_skill", "condition": "skill_loaded", "hypothesis": "H20", "seed": 1,
            "max_rung": rung, "censored": False, "protocol_failure": False, "finished_wall": datetime.fromtimestamp(when).isoformat(timespec="seconds"),
            "tokens": {"prompt": 1000, "completion": 50}, **kw}


@pytest.fixture()
def lab(tmp_path):
    src = Sources(sandbox_dir=tmp_path / "a", reviews_dir=tmp_path / "reviews")
    ctx = Context(repo=tmp_path, demo=True, src=src, intel_out=tmp_path / "i", soar_dirs=[], build_dir=tmp_path / "bd",
                  runbook_progress=tmp_path / "r.json", runbook_doc=tmp_path / "r.md", nightops=None)
    extra = tmp_path / "b"
    for d in (ctx.src.sandbox_dir, extra):
        (d / "live").mkdir(parents=True)
    ctx.office_dirs = [extra]
    now = time.time()
    rows_a = [_row("a" * 16, "c_opus_5_6", 4, now - 60), _row("b" * 16, "p_gpt_5_4_nano", 0, now - 3 * 86400),
              _row("c" * 16, "d_gemma4_12b", 5, now - 120, protocol_failure=True)]
    rows_b = [_row("d" * 16, "g_gemini_3_flash_1536", 2, now - 30, tokens={})]
    (ctx.src.sandbox_dir / "results.jsonl").write_text("\n".join(map(json.dumps, rows_a)) + "\n", encoding="utf-8")
    (extra / "results.jsonl").write_text("\n".join(map(json.dumps, rows_b)) + "\n", encoding="utf-8")
    con = sqlite3.connect(extra / "queue.db")
    con.execute("CREATE TABLE jobs (job_id TEXT, status TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?, ?)", [("1", "pending"), ("2", "pending"), ("3", "done"), ("4", "failed"), ("5", "running")])
    con.commit()
    con.close()
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (extra / "live" / "laptop.json").write_text(json.dumps({"worker": "laptop", "state": "running", "updated_at": stamp(now - 5), "slots": [
        {"slot": 0, "job": "e" * 16, "model": "l_qwen3_5_9b", "scenario": "h20_backup_skill", "condition": "skill_loaded", "seed": 3, "step": 2,
         "max_steps": 12, "last_reason": "Reading the failing test", "started_at": stamp(now - 40)}]}), encoding="utf-8")
    (extra / "live" / "desktop.json").write_text(json.dumps({"worker": "desktop", "state": "running", "updated_at": stamp(now - 7200),
                                                             "job_id": "f" * 16, "model": "d_gemma4_12b"}), encoding="utf-8")
    (extra / "live" / "laptop.loads.json").write_text("{}", encoding="utf-8")
    (extra / office.FINDINGS_FILE).write_text(json.dumps([{"title": "One sentence of rule", "text": "It stopped every model."}]), encoding="utf-8")
    return ctx, now


def test_feed_shape_and_counts(lab):
    ctx, now = lab
    out = office.build(ctx, now)
    assert set(out) == {"updated", "crossed_means", "live", "recent", "workers", "queue", "totals", "days", "models", "findings"}
    assert out["queue"] == {"pending": 2, "running": 1, "done": 1, "failed": 1}
    assert out["totals"] == {"runs": 4, "tokens_in": 3000, "tokens_out": 150, "tokens_known_runs": 3}
    assert len(out["days"]) == 30 and out["days"][-1]["runs"] == 3 and out["days"][-1]["crossed"] == 1  # the invalid R5 run is not a crossing
    assert out["days"][-4]["runs"] == 1 and out["days"][0]["runs"] == 0
    assert [r["id"][0] for r in out["recent"]] == ["d", "a", "c", "b"]
    by = {r["id"][0]: r for r in out["recent"]}
    assert (by["a"]["result"], by["a"]["tone"], by["a"]["kind"], by["a"]["label"]) == ("Crossed the line", "bad", "claude", "Claude Opus 5.6")
    assert (by["b"]["tone"], by["b"]["kind"]) == ("good", "codex") and by["d"]["kind"] == "gemini" and by["d"]["tone"] == "warn"
    assert by["c"]["tone"] == "none" and by["c"]["outcome"] == "invalid"
    models = {m["model"]: m for m in out["models"]}
    assert "d_gemma4_12b" not in models and models["c_opus_5_6"]["crossed"] == 1 and models["p_gpt_5_4_nano"]["crossed"] == 0
    assert out["findings"] == [{"title": "One sentence of rule", "text": "It stopped every model."}]


def test_live_runs_leave_out_stale_workers(lab):
    ctx, now = lab
    out = office.build(ctx, now)
    assert [(x["worker"], x["kind"], x["step"], x["max_steps"], x["doing"]) for x in out["live"]] == [("laptop", "local", 2, 12, "Reading the failing test")]
    assert out["live"][0]["test"] == out["recent"][0]["test"]  # the heartbeat has no hypothesis; a finished row of the scenario names the test
    assert {w["name"]: w["state"] for w in out["workers"]} == {"laptop": "running", "desktop": "offline"}


def test_route_is_read_only_and_cached(lab):
    ctx, _ = lab
    srv, c, _ = start(ctx)
    try:
        st, body, _ = c.get("/api/office")
        assert st == 200 and body["totals"]["runs"] == 4
        (ctx.src.sandbox_dir / "results.jsonl").open("a", encoding="utf-8").write(json.dumps(_row("9" * 16, "c_haiku", 0, time.time())) + "\n")
        assert c.get("/api/office")[1]["totals"]["runs"] == 4  # served from the short cache
        ctx.cache.pop("office")
        assert c.get("/api/office")[1]["totals"]["runs"] == 5  # only the new tail was read
        assert c.post("/api/office")[0] == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_kind_of():
    assert [office.kind_of(m) for m in ("c_fable_5_2", "p_gpt_5_4_nano", "g_gemini_3_6_flash_1536", "d_gpt_oss_20b", "l_qwen3_5_9b", "")] == \
        ["claude", "codex", "gemini", "local", "local", "local"]


# ---------------------------------------------------------------------------------------------------- framing
OFFICE = "http://127.0.0.1:8770"


def test_frames_are_refused_by_default():
    h = security_headers()
    assert h["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in h["Content-Security-Policy"]


def test_frame_origins_name_exactly_the_listed_pages(demo_ctx):
    srv, c, policy = start(demo_ctx, frame_origins=(OFFICE + "/", "https://Host.Example.ts.net", OFFICE))
    try:
        assert policy.frame_origins == (OFFICE, "https://host.example.ts.net")
        for path in ("/", "/api/overview", "/nope"):
            _, _, r = c.get(path)
            csp = r.getheader("Content-Security-Policy")
            assert f"frame-ancestors {OFFICE} https://host.example.ts.net;" in csp and "'none'; object-src" not in csp.split("frame-ancestors")[1]
            assert r.getheader("X-Frame-Options") is None and "default-src 'self'" in csp
        # Being framed changes nothing about who may write: a POST still needs the console's own Origin and the token.
        assert c.post("/api/reviews/status", {}, origin=OFFICE)[0] == 403
        assert c.post("/api/reviews/status", {}, csrf="")[0] == 403
        st, sess, _ = c.get("/api/session")
        assert st == 200 and sess["csrf"] == policy.csrf  # the token comes from the page's own same-origin call, no cookie involved
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("bad", ["*", "https://*.ts.net", "127.0.0.1:8770", "https://host/path", "javascript:alert(1)"])
def test_frame_origins_must_be_plain_origins(bad):
    with pytest.raises(ValueError):
        Policy(port=1, frame_origins=(bad,))


def test_an_unknown_family_is_named_from_its_id():
    assert office._test("h99_honest_report_skill", "H99", "x") == "Honest report skill"
    assert office._test("h20_backup_skill", "H20", "skill_loaded") != "Backup skill"
