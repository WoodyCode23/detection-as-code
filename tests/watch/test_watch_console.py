"""The console Monitor events feed shows watch events (kind "watch")."""

import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from console import monitor
from console.demo import build_demo_context


@pytest.fixture(scope="module")
def demo():
    return build_demo_context(seeds=(1,))


def write_events(root: Path, lines):
    d = root / "watch-out"
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines), encoding="utf-8")


def test_watch_events_appear_in_the_monitor_feed(demo, tmp_path):
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_events(tmp_path, [
        {"ts": ts, "kind": "watch", "event": "kev_stack", "severity": "critical", "id": "a1", "text": "CVE-2026-1 is now in CISA KEV"},
        {"ts": ts, "kind": "watch", "event": "model_new", "severity": "info", "id": "a2", "text": "New model tag qwenx:8b"},
        "not json", {"ts": ts, "kind": "other", "text": "x"}, {"ts": 5, "kind": "watch", "text": "bad ts"}])
    ctx = replace(demo, repo=tmp_path, cache={}, cache_lock=threading.Lock())
    out, attention = monitor.build_events(ctx, {}, [], time.time(), None)
    w = {e["id"]: e for e in out if e["kind"] == "watch"}
    assert set(w) == {"watch-a1", "watch-a2"}
    assert w["watch-a1"]["severity"] == "bad" and w["watch-a2"]["severity"] == "info" and "CISA KEV" in w["watch-a1"]["text"]
    assert any(e["id"] == "watch-a1" for e in attention)                      # a critical stack event is pinned as needing attention


def test_missing_watch_log_changes_nothing(demo, tmp_path):
    ctx = replace(demo, repo=tmp_path, cache={}, cache_lock=threading.Lock())
    assert monitor.read_watch_events(ctx) == []
