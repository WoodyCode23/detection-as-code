"""The job queue (priority) and the watch-file consumer (defensive against absence and junk)."""

from __future__ import annotations

import json

import pytest

from soc import queue as q
from soc import watch
from soc.cli import main
from tests.soc.conftest import FIXTURES, make_team


def test_higher_priority_jobs_jump_the_queue():
    s = q.SocQueue(":memory:")
    s.enqueue("cve", {"cve": "CVE-2025-90001"}, "low", 10)
    s.enqueue("cve", {"cve": "CVE-2025-90002"}, "mid", 50)
    s.enqueue("cve", {"cve": "CVE-2025-90003"}, "act", 90)
    s.enqueue("cve", {"cve": "CVE-2025-90004"}, "mid2", 50)
    assert [s.claim("w")["label"] for _ in range(4)] == ["act", "mid", "mid2", "low"]
    assert s.claim("w") is None


def test_enqueue_is_idempotent_and_a_repeat_can_only_raise_priority():
    s = q.SocQueue(":memory:")
    j1, added = s.enqueue("cve", {"cve": "CVE-2025-90001"}, "x", 50)
    j2, again = s.enqueue("cve", {"cve": "CVE-2025-90001"}, "x", 90)
    j3, _ = s.enqueue("cve", {"cve": "CVE-2025-90001"}, "x", 10)
    assert j1 == j2 == j3 and added and not again and len(s.jobs()) == 1 and s.jobs()[0]["priority"] == 90
    assert s.claim("w")["priority"] == 90


def test_leases_retries_and_counts():
    now = [1000.0]
    s = q.SocQueue(":memory:", clock=lambda: now[0], max_attempts=2)
    s.enqueue("cve", {"cve": "CVE-2025-90001"}, "x")
    job = s.claim("w1", lease_seconds=60)
    assert job["attempts"] == 1 and s.counts()["running"] == 1 and s.claim("w2") is None
    now[0] += 61
    assert s.requeue_stale() == 1 and s.counts()["pending"] == 1
    job = s.claim("w2")
    assert s.fail(job["job_id"], "boom") == "failed" and s.counts()["failed"] == 1  # second attempt: out of tries
    s.enqueue("cve", {"cve": "CVE-2025-90002"}, "y")
    j = s.claim("w")
    assert s.fail(j["job_id"], "once") == "pending"
    j = s.claim("w")
    s.complete(j["job_id"], "case-cve-2025-90002", "Track")
    assert s.counts() == {"pending": 0, "running": 0, "done": 1, "failed": 1}


def test_priority_is_clamped_and_sql_is_parameterised():
    s = q.SocQueue(":memory:")
    s.enqueue("cve", {"cve": "CVE-2025-90001"}, "x'; DROP TABLE soc_jobs; --", 5000)
    assert s.jobs()[0]["priority"] == 100 and s.counts()["pending"] == 1


# ----------------------------------------------------------------------------------------------- watch
def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((l if isinstance(l, str) else json.dumps(l)) + "\n" for l in lines), encoding="utf-8")


def test_no_watch_file_is_no_events(tmp_path):
    b = watch.read_new(tmp_path / "watch-out" / "events.jsonl", tmp_path / "cursor.json")
    assert b.present is False and b.events == [] and not (tmp_path / "cursor.json").exists()


def test_events_are_normalised_with_priorities(tmp_path):
    f, c = tmp_path / "e.jsonl", tmp_path / "c.json"
    write(f, {"kind": "kev_added", "cve": "cve-2025-90003"}, {"kind": "cve", "cve_id": "CVE-2025-90002"}, {"kind": "new_cve", "id": "CVE-2025-90004", "kev": True},
          {"kind": "cve", "cve": "CVE-2025-90001", "priority": 5}, {"kind": "disclosure", "vendor": "V", "title": "T", "summary": "s", "url": "https://x.example/a"},
          {"kind": "cve"}, {"kind": "something_else", "cve": "CVE-2025-90005"}, "not json at all", "[1, 2]", {"kind": "disclosure"})
    b = watch.read_new(f, c)
    assert b.present and [e["priority"] for e in b.events] == [90, 50, 90, 5, 40] and b.skipped == 5
    assert [e["cve"] for e in b.events] == ["CVE-2025-90003", "CVE-2025-90002", "CVE-2025-90004", "CVE-2025-90001", ""]
    assert b.events[4]["event"]["url"] == "https://x.example/a"  # stored as text, never fetched


def test_the_cursor_means_an_event_is_handled_once(tmp_path):
    f, c = tmp_path / "e.jsonl", tmp_path / "c.json"
    write(f, {"kind": "cve", "cve": "CVE-2025-90001"})
    assert len(watch.read_new(f, c).events) == 1 and watch.read_new(f, c).events == []
    with f.open("a") as fh:
        fh.write(json.dumps({"kind": "cve", "cve": "CVE-2025-90002"}) + "\n")
    assert [e["cve"] for e in watch.read_new(f, c).events] == ["CVE-2025-90002"]
    write(f, {"kind": "cve", "cve": "CVE-2025-90003"})  # the file was rewritten shorter: start again at the top
    assert [e["cve"] for e in watch.read_new(f, c).events] == ["CVE-2025-90003"]


def test_a_half_written_last_line_waits(tmp_path):
    f, c = tmp_path / "e.jsonl", tmp_path / "c.json"
    f.write_text(json.dumps({"kind": "cve", "cve": "CVE-2025-90001"}) + "\n" + '{"kind": "cve", "cve": "CVE-2025', encoding="utf-8")
    assert len(watch.read_new(f, c).events) == 1
    with f.open("a") as fh:
        fh.write('-90002"}\n')
    assert [e["cve"] for e in watch.read_new(f, c).events] == ["CVE-2025-90002"]


def test_enqueue_events_dedupes_and_keeps_the_highest_priority():
    s = q.SocQueue(":memory:")
    evs = [watch.normalise({"kind": "cve", "cve": "CVE-2025-90003"}), watch.normalise({"kind": "kev_added", "cve": "CVE-2025-90003"}),
           watch.normalise({"kind": "disclosure", "title": "T", "vendor": "V"})]
    assert watch.enqueue_events(s, evs) == (2, 1)
    assert [j["priority"] for j in s.jobs()] == [90, 40]


def test_run_from_watch_without_a_file_is_quiet_and_fine(tmp_path, capsys):
    rc = main(["run", "--from-watch", "--scripted", "--fixtures", str(FIXTURES), "--out", str(tmp_path / "o"), "--watch-file", str(tmp_path / "missing.jsonl")])
    assert rc == 0 and "no watch events" in capsys.readouterr().out


def test_run_from_watch_works_the_queue_highest_priority_first(tmp_path, capsys):
    w = tmp_path / "w.jsonl"
    write(w, {"kind": "cve", "cve": "CVE-2025-90002"}, "junk", {"kind": "kev_added", "cve": "CVE-2025-90003"},
           {"kind": "disclosure", "vendor": "Samba", "title": "Printing issue", "summary": "samba spoolss"})
    out = tmp_path / "o"
    rc = main(["run", "--from-watch", "--scripted", "--fixtures", str(FIXTURES), "--out", str(out), "--watch-file", str(w)])
    text = capsys.readouterr().out
    assert rc == 0 and "3 usable event(s), 1 skipped" in text
    order = [l for l in text.splitlines() if l.startswith("[soc-worker]")]
    assert "CVE-2025-90003: Act" in order[0] and "CVE-2025-90002" in order[1] and "Printing issue" in order[2]
    assert len(list((out / "cases").iterdir())) == 3
    # second run: the cursor has moved, nothing new
    rc = main(["run", "--from-watch", "--scripted", "--fixtures", str(FIXTURES), "--out", str(out), "--watch-file", str(w)])
    assert "0 usable event(s)" in capsys.readouterr().out


def test_a_failing_job_does_not_stop_the_queue(tmp_path):
    team = make_team(tmp_path)
    team.queue.enqueue("cve", {"cve": "CVE-2025-99999"}, "unknown to nvd", 60)  # builds a pack with no record: still a case
    team.queue.enqueue("event", {"event": {"kind": "disclosure", "title": "ok", "vendor": "Samba"}}, "ok", 50)
    team.queue.enqueue("cve", {"cve": "not-a-cve"}, "bad", 70)  # fails: not a CVE id
    done = team.work(log=lambda s: None)
    assert [d["label"] for d in done] == ["bad", "bad", "unknown to nvd", "ok"] and "error" in done[0] and "case_id" in done[2]  # the bad job gets its second attempt, then is given up on
    assert team.queue.counts() == {"pending": 0, "running": 0, "done": 2, "failed": 1}


def test_enqueue_only(tmp_path, capsys):
    out = tmp_path / "o"
    assert main(["run", "--cve", "CVE-2025-90003", "--cve", "cve-2025-90001", "--priority", "80", "--enqueue-only", "--scripted", "--out", str(out)]) == 0
    assert "queued 2 new job(s)" in capsys.readouterr().out
    s = q.SocQueue(out / "queue.db")
    assert [j["priority"] for j in s.jobs()] == [80, 80]
