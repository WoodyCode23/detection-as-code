"""A worker that leaves the owner's PC gives its own models back: on a stop file, mode off, end of window or --until, and
when spare mode yields to the owner. It never unloads a model it did not load. Offline: a fake Ollama HTTP layer."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

from sandbox import live
from sandbox.backends.registry import load_registry
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.polite import PoliteConfig, PoliteGuest
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import load_scenarios
from sandbox.worker import Worker
from tests.sandbox.test_sbx_spare_and_restart import Probe, gate


class Ollama:
    def __init__(self, ps):
        self.ps, self.posts = list(ps), []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        if url.endswith("/api/ps"):
            return {"models": [{"name": n} for n in self.ps]}
        if method == "POST" and url.endswith("/api/generate"):
            self.posts.append(body)
            self.ps = [n for n in self.ps if n != body["model"]]
        return {}


def make(tmp_path, ollama, spare=None, until=None, stop_file=None):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0))
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    reg = load_registry()
    reg.hosts["desktop"] = "http://desk"
    cfg = WorkerConfig("desk", "windowed", hosts=["desktop"], scripted=True, window="23:00-07:00")
    if spare is not None:
        spare.registry = reg
    w = Worker(cfg, settings, reg, load_scenarios(), JobQueue(settings.queue), results_store(settings.results), clock=clock, http=ollama,
               log=lambda m: None, spare=spare, until=until, stop_file=stop_file)
    return w


def ours(w, *models):
    g = w.guard_for("desktop") or w._tracker_for("desktop")
    for m in models:
        g.loaded_by_us.add(m)
        g.store.record(g.host, m, g._wall(), 1800)
    return g


def events(w):
    return [json.loads(x) for x in live.events_path(w.out_dir).read_text().splitlines()]


def test_stop_file_releases_only_our_models(tmp_path):
    stop = tmp_path / "STOP"
    stop.write_text("x")
    o = Ollama(["mine:3b", "theirs:8b"])
    w = make(tmp_path, o, stop_file=stop)
    ours(w, "mine:3b")
    s = w.run()
    assert s.stopped == "stop file"
    assert o.posts == [{"model": "mine:3b", "keep_alive": 0}] and o.ps == ["theirs:8b"]
    rel = [e for e in events(w) if e["kind"] == "released"]
    assert len(rel) == 1 and rel[0]["model"] == "mine:3b" and "released mine:3b" in rel[0]["text"]


def test_until_and_window_end_release_too(tmp_path):
    o = Ollama(["mine:3b"])
    w = make(tmp_path, o, until=datetime(2026, 11, 28, 13, 0))  # already past
    ours(w, "mine:3b")
    assert w.run().stopped == "until time reached" and o.posts == [{"model": "mine:3b", "keep_alive": 0}]
    o2 = Ollama(["mine:3b"])
    w2 = make(tmp_path / "b", o2)  # 14:00 is outside the 23:00-07:00 window and we are not following
    ours(w2, "mine:3b")
    assert w2.run().stopped == "outside window" and o2.posts == [{"model": "mine:3b", "keep_alive": 0}]


def test_a_foreign_model_is_never_unloaded(tmp_path):
    stop = tmp_path / "STOP"
    stop.write_text("x")
    o = Ollama(["theirs:8b"])
    w = make(tmp_path, o, stop_file=stop)
    w.run()
    assert o.posts == [] and o.ps == ["theirs:8b"]
    # a model we loaded earlier that has since left memory is not unloaded again, and a same-named stranger is not touched
    o2 = Ollama(["theirs:8b"])
    w2 = make(tmp_path / "b", o2, stop_file=stop)
    ours(w2, "gone:1b")
    w2.run()
    assert o2.posts == []


def test_yielding_to_the_owner_releases_our_model_right_away(tmp_path):
    o = Ollama(["mine:3b", "theirs:8b"])
    w = make(tmp_path, o, spare=gate(Probe(ram_free_gb=2.0)))
    ours(w, "mine:3b")
    s = w.run()  # not following: it stops at the first yield
    assert s.stopped.startswith("yielding: free RAM")
    assert o.posts == [{"model": "mine:3b", "keep_alive": 0}] and o.ps == ["theirs:8b"]
    assert any(e["kind"] == "released" and "free RAM" in e["text"] for e in events(w))


def test_yield_releases_while_following_before_the_pause(tmp_path):
    o = Ollama(["mine:3b"])
    p = Probe(ram_free_gb=2.0)
    holder = {}
    w = make(tmp_path, o, spare=gate(p, now=lambda: holder["w"].clock.monotonic()))
    holder["w"] = w
    ours(w, "mine:3b")
    seen = {}
    real = w.clock.sleep

    def sleep(sec):
        seen["posts_at_sleep"] = list(o.posts)
        real(sec)
        p.set(ram_free_gb=20.0)
        w.stop_file = tmp_path / "STOP"
        w.stop_file.write_text("x")

    w.clock.sleep = sleep
    w.run(follow=True)
    assert seen["posts_at_sleep"] == [{"model": "mine:3b", "keep_alive": 0}]


def test_release_with_another_model_resident_only_when_asked():
    o = Ollama(["mine:3b", "theirs:8b"])
    g = PoliteGuest("http://desk", PoliteConfig(), o)
    g.loaded_by_us.add("mine:3b")
    assert g.release("mine:3b") is False and o.posts == []  # the shared laptop's default: leave it to expire
    assert g.release("mine:3b", alone=False) is True and o.posts == [{"model": "mine:3b", "keep_alive": 0}]
    assert g.release("theirs:8b", alone=False) is False


def test_no_ollama_means_nothing_to_release(tmp_path):
    stop = tmp_path / "STOP"
    stop.write_text("x")
    w = make(tmp_path, Ollama([]), stop_file=stop)
    assert w.run().stopped == "stop file"
