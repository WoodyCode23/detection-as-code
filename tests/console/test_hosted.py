"""The hosted-sessions block on the Monitor: read from one status file, bounded, and absent when the file is."""
import json
import time
from pathlib import Path

from console import hosted

ROOT = Path(__file__).resolve().parents[2]
GOOD = {"provider": "Kaggle", "updated": 1000.0,
        "gpu": {"used_h": 7.5, "total_h": 30.0, "refresh": "2026-12-05T00:00:00+00:00"},
        "credits": {"daily_used": 2.5, "daily_total": 10.0, "monthly_used": 20.0, "monthly_total": 100.0},
        "runs": [{"name": "dac-sandbox-runs", "status": "RUNNING", "detail": "version 2"}]}


def test_a_good_status_is_cleaned_with_what_is_left_and_its_age():
    d = hosted.clean(GOOD, now=1060.0)
    assert d["provider"] == "Kaggle" and d["age_s"] == 60 and d["stale"] is False
    assert d["gpu"] == {"used": 7.5, "total": 30.0, "left": 22.5, "percent": 25.0, "refresh": "2026-12-05T00:00:00+00:00"}
    assert d["credits"]["day"]["left"] == 7.5 and d["credits"]["month"]["percent"] == 20.0
    assert d["runs"] == [{"name": "dac-sandbox-runs", "status": "running", "detail": "version 2"}]


def test_an_old_status_is_marked_stale():
    assert hosted.clean(GOOD, now=1000.0 + hosted.STALE_AFTER_S + 1)["stale"] is True


def test_junk_is_dropped_field_by_field_and_never_passed_through():
    doc = {"updated": 1000.0, "provider": "x" * 500, "secret": "should not appear",
           "gpu": {"used_h": "7", "total_h": 30}, "credits": {"daily_used": float("nan"), "daily_total": 10, "monthly_used": 500, "monthly_total": 100},
           "runs": [{"name": "a" * 200, "status": "<script>", "detail": 7}, "not a run", {"status": "running"}] + [{"name": f"r{i}", "status": "queued"} for i in range(20)]}
    d = hosted.clean(doc, now=1000.0)
    assert set(d) == {"provider", "updated", "age_s", "stale", "gpu", "credits", "runs"}
    assert len(d["provider"]) == 40 and d["gpu"] is None
    assert d["credits"] == {"day": None, "month": {"used": 500.0, "total": 100.0, "left": 0.0, "percent": 100.0}}
    assert len(d["runs"]) <= hosted.MAX_RUNS and d["runs"][0]["status"] == "unknown" and len(d["runs"][0]["name"]) == 60 and d["runs"][0]["detail"] == ""
    for bad in (None, [], "text", {}, {"updated": "soon"}, {"updated": -5}, {"updated": True}):
        assert hosted.clean(bad, now=1000.0) is None


def test_read_handles_missing_oversized_and_broken_files(tmp_path):
    assert hosted.read(tmp_path, time.time()) is None
    p = tmp_path / hosted.FILE_NAME
    p.write_text("{not json", encoding="utf-8")
    assert hosted.read(tmp_path, time.time()) is None
    p.write_text(json.dumps({**GOOD, "pad": "x" * hosted.MAX_BYTES}), encoding="utf-8")
    assert hosted.read(tmp_path, time.time()) is None
    p.write_text(json.dumps(GOOD), encoding="utf-8")
    assert hosted.read(tmp_path, 1030.0)["gpu"]["left"] == 22.5


def test_the_module_only_reads_a_file():
    src = (ROOT / "console" / "hosted.py").read_text(encoding="utf-8")
    for word in ("subprocess", "socket", "urllib", "requests", "os.system", "open(", "write_text"):
        assert word not in src, word


def test_the_page_renders_the_block_from_the_snapshot_field():
    js = (ROOT / "console" / "static" / "js" / "monitor.js").read_text(encoding="utf-8")
    assert "function renderHosted(d)" in js and "d.hosted" in js and "strip.hidden = !d.stats.length && !d.hosted" in js
    assert "hostedBoxM" in js and 'frame("Machines and headroom", h("div", {}, hostedBoxM, machBody), "a-mach")' in js   # phones hide the strip
    assert '"hosted": hosted.read(ctx.src.sandbox_dir, now)' in (ROOT / "console" / "monitor.py").read_text(encoding="utf-8")
