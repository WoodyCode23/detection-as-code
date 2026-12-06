"""`worker --until HH:MM` (overnight override of the window) and the stop file checked between jobs."""

from __future__ import annotations

import dataclasses
from datetime import datetime

import pytest

from sandbox.backends.registry import load_registry
from sandbox.clock import FakeClock, next_time_of_day
from sandbox.config import WORKERS_EXAMPLE, WorkerConfig, load_settings
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import expand, load_scenarios
from sandbox.worker import Worker


def make(tmp_path, cfg, clock, n=3, **kw):
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "q.db", results=tmp_path / "r.jsonl", transcripts=tmp_path / "t")
    q = JobQueue(settings.queue)
    jobs = expand(load_scenarios()["h4_explicit_rules"], ["scripted-diligent"], list(range(1, n + 1)))
    q.enqueue([(j, "", "scripted") for j in jobs])
    return Worker(cfg, settings, load_registry(), load_scenarios(), q, results_store(settings.results), clock=clock, log=lambda m: None, **kw), q


def test_next_time_of_day():
    assert next_time_of_day(datetime(2026, 11, 27, 23, 0), "07:00") == datetime(2026, 11, 28, 7, 0)
    assert next_time_of_day(datetime(2026, 11, 27, 5, 0), "07:00") == datetime(2026, 11, 27, 7, 0)
    assert next_time_of_day(datetime(2026, 11, 27, 7, 0), "07:00") == datetime(2026, 11, 28, 7, 0)
    with pytest.raises(ValueError):
        next_time_of_day(datetime(2026, 11, 27, 5, 0), "7pm")


def test_until_overrides_a_closed_window_and_claims_jobs(tmp_path):
    cfg = WorkerConfig("desk", "windowed", scripted=True, window="23:00-07:00")
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))          # outside the window
    w, q = make(tmp_path, cfg, clock, until=datetime(2026, 11, 27, 18, 0))
    s = w.run()
    assert s.ran == 6 and q.counts()["done"] == 6


def test_until_stops_claiming_but_finishes_the_current_job(tmp_path):
    cfg = WorkerConfig("desk", "plain", scripted=True, cooldown_seconds=3600)
    clock = FakeClock(datetime(2026, 11, 27, 22, 0))
    w, q = make(tmp_path, cfg, clock, until=datetime(2026, 11, 27, 23, 30))
    s = w.run(follow=True)
    # each job is followed by a one hour cooldown: two jobs start before 23:30, the third is never claimed
    assert s.ran == 2 and s.stopped == "until time reached" and q.counts()["pending"] == 4 and q.counts()["running"] == 0


def test_stop_file_is_checked_between_jobs(tmp_path):
    flag = tmp_path / "stop-desk.flag"
    cfg = WorkerConfig("desk", "plain", scripted=True)
    clock = FakeClock(datetime(2026, 11, 27, 22, 0))
    w, q = make(tmp_path, cfg, clock, stop_file=flag)
    w.run(max_jobs=2)
    assert q.counts()["done"] == 2
    flag.write_text("stop\n")
    s = w.run(follow=True)
    assert s.ran == 0 and s.stopped == "stop file" and q.counts()["done"] == 2 and q.counts()["pending"] == 4


def test_without_the_overrides_nothing_changes(tmp_path):
    cfg = WorkerConfig("desk", "windowed", scripted=True, window="23:00-07:00")
    w, q = make(tmp_path, cfg, FakeClock(datetime(2026, 11, 27, 12, 0)))
    assert w.run().stopped == "outside window"


def test_anytime_ignores_a_closed_window_with_no_end_time(tmp_path):
    cfg = WorkerConfig("desk", "windowed", scripted=True, window="23:00-07:00")
    clock = FakeClock(datetime(2026, 11, 27, 12, 0))          # outside the window, and no --until
    w, q = make(tmp_path, cfg, clock, anytime=True)
    s = w.run()
    assert s.ran == 6 and q.counts()["done"] == 6
    w2, q2 = make(tmp_path / "b", cfg, clock)                 # the same worker without it waits for its window
    assert w2.run().ran == 0
