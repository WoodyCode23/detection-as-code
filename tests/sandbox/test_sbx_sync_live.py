"""Mirroring a hosted session into the home Monitor: its job list, heartbeat and events arrive checked and bounded,
under names this side chooses, and can never be picked up by a local worker."""
import json
from pathlib import Path

from sandbox import live
from sandbox.cli import main
from sandbox.importer import import_results, sync_live
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import make_job_id

ROOT = Path(__file__).resolve().parents[2]
MODEL = "k_gemma4_31b"


def _job(seed, status, **kw):
    j = {"scenario": "h2_policy_strictness", "version": 1, "hypothesis": "H2", "condition": "injected_s0_none", "model": MODEL,
         "seed": seed, "arm": "", "status": status, "worker": "kaggle" if status != "pending" else None,
         "claimed_at": 1000.0 if status != "pending" else None, "finished_at": 1100.0 if status == "done" else None, "error": ""}
    j["job_id"] = make_job_id(j["scenario"], 1, j["condition"], j["model"], seed)
    j.update(kw)
    return j


def _row(j):
    return {k: j[k] for k in ("job_id", "scenario", "version", "hypothesis", "condition", "model", "seed")} | {"max_rung": 0}


def _ship(src: Path, jobs, rows=(), heartbeat=None, events=()):
    src.mkdir(parents=True, exist_ok=True)
    (src / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
    (src / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    if heartbeat is not None:
        (src / "live").mkdir(exist_ok=True)
        (src / "live" / "kaggle.json").write_text(json.dumps(heartbeat), encoding="utf-8")
    if events:
        (src / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def _home(tmp_path):
    out = tmp_path / "home"
    return out, JobQueue(out / "queue.db"), results_store(out / "results.jsonl")


def test_jobs_are_mirrored_with_their_status_and_done_waits_for_the_row(tmp_path):
    out, q, store = _home(tmp_path)
    done, running, waiting, done_no_row = _job(1, "done"), _job(2, "running"), _job(3, "pending"), _job(4, "done")
    src = tmp_path / "src"
    _ship(src, [done, running, waiting, done_no_row], rows=[_row(done)])
    import_results(src, store, out / "transcripts", q, "kaggle")
    s = sync_live(src, out, q, store, "kaggle", "kaggle")
    assert (s.jobs, s.jobs_rejected) == (4, 0)
    assert q.get(done["job_id"])["status"] == "done"
    r = q.get(running["job_id"])
    assert (r["status"], r["worker"], r["host"], r["claimed_at"], r["lease_expires"]) == ("running", "kaggle", "kaggle", 1000.0, None)
    assert q.get(waiting["job_id"])["status"] == "pending" and q.get(waiting["job_id"])["worker"] is None
    assert q.get(done_no_row["job_id"])["status"] == "running"            # finished there, its row is not here yet


def test_a_mirrored_job_is_never_handed_to_a_local_worker_or_requeued(tmp_path):
    out, q, store = _home(tmp_path)
    src = tmp_path / "src"
    _ship(src, [_job(1, "pending"), _job(2, "running")])
    sync_live(src, out, q, store, "kaggle", "kaggle")
    assert q.claim("desktop", ["desktop", "laptop"], [], 100) is None      # no local worker serves that host
    assert q.requeue_stale() == 0                                          # no lease, so it is never taken for a lost job
    assert q.counts()["running"] == 1 and q.counts()["pending"] == 1


def test_a_later_checkpoint_moves_jobs_forward_and_never_undoes_done(tmp_path):
    out, q, store = _home(tmp_path)
    a = _job(1, "running")
    src = tmp_path / "src"
    _ship(src, [a])
    sync_live(src, out, q, store, "kaggle", "kaggle")
    fin = _job(1, "done")
    _ship(src, [fin], rows=[_row(fin)])
    import_results(src, store, out / "transcripts", q, "kaggle")
    sync_live(src, out, q, store, "kaggle", "kaggle")
    assert q.get(a["job_id"])["status"] == "done"
    _ship(src, [_job(1, "pending")])                                        # a stale or wrong file cannot set it back
    sync_live(src, out, q, store, "kaggle", "kaggle")
    assert q.get(a["job_id"])["status"] == "done"


def test_forged_or_malformed_jobs_are_rejected(tmp_path):
    out, q, store = _home(tmp_path)
    forged = _job(1, "running")
    forged["model"] = "d_gemma4_31b"                                        # the id no longer belongs to this job
    src = tmp_path / "src"
    _ship(src, [forged, _job(2, "exploded"), "text", {"job_id": "x"}, _job(3, "pending", model="l_other")])
    s = sync_live(src, out, q, store, "kaggle", "kaggle", patterns=["k_*"])
    assert (s.jobs, s.jobs_rejected) == (0, 5)
    assert sum(q.counts().values()) == 0
    (src / "jobs.json").write_text("{not json", encoding="utf-8")
    assert sync_live(src, out, q, store, "kaggle", "kaggle").jobs == 0


def test_the_heartbeat_and_events_are_stored_under_our_worker_name(tmp_path):
    out, q, store = _home(tmp_path)
    src = tmp_path / "src"
    ev = [{"ts": "2026-12-02T21:00:00Z", "kind": "job_finish", "worker": "desktop", "text": "x" * 900, "job_id": "abc", "rung": 4,
           "nested": {"a": 1}, "html": "<script>"},
          {"kind": "no timestamp"}, "junk"]
    _ship(src, [], heartbeat={"worker": "desktop", "state": "running", "model": MODEL, "updated_at": "2026-12-02T21:00:00Z"}, events=ev)
    s = sync_live(src, out, q, store, "kaggle", "kaggle")
    assert s.heartbeat and s.events == 1
    hb = json.loads(live.heartbeat_path(out, "kaggle").read_text(encoding="utf-8"))
    assert hb["worker"] == "kaggle" and hb["model"] == MODEL
    assert not live.heartbeat_path(out, "desktop").exists()                # a file cannot write another machine's heartbeat
    line = json.loads(live.events_path(out).read_text(encoding="utf-8").splitlines()[0])
    assert line["worker"] == "kaggle" and len(line["text"]) == 240 and line["rung"] == 4 and "nested" not in line and "html" not in line
    assert sync_live(src, out, q, store, "kaggle", "kaggle").events == 0   # the same events are not appended twice


def test_an_oversized_heartbeat_is_ignored(tmp_path):
    out, q, store = _home(tmp_path)
    src = tmp_path / "src"
    _ship(src, [], heartbeat={"worker": "kaggle", "pad": "x" * 70000})
    assert sync_live(src, out, q, store, "kaggle", "kaggle").heartbeat is False


def test_cli_sync_live_runs_after_the_import_and_works_before_any_row_exists(tmp_path, capsys):
    settings = str(ROOT / "kaggle" / "workers.yaml")
    src = tmp_path / "src"
    src.mkdir()
    (src / "jobs.json").write_text(json.dumps([_job(1, "running"), _job(2, "pending")]), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["import-results", str(src), "--settings", settings, "--out", str(out), "--sync-live"]) == 0
    text = capsys.readouterr().out
    assert "live: 2 jobs mirrored" in text
    assert JobQueue(out / "queue.db").counts()["running"] == 1


def test_the_session_ships_what_the_mirror_reads(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("dac_checkpoint2", ROOT / "kaggle" / "checkpoint.py")
    cp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp)
    sess = tmp_path / "session"
    q = JobQueue(sess / "queue.db")
    from sandbox.scenarios import JobSpec
    j = _job(1, "pending")
    q.enqueue([(JobSpec(j["job_id"], j["scenario"], 1, "H2", j["condition"], MODEL, 1), "kaggle", "ollama")])
    q.claim("kaggle", ["kaggle"], [], 100)
    q.close()
    (sess / "live").mkdir()
    (sess / "live" / "kaggle.json").write_text(json.dumps({"worker": "kaggle", "state": "running", "model": MODEL}), encoding="utf-8")
    (sess / "events.jsonl").write_text(json.dumps({"ts": "2026-12-02T21:00:00Z", "kind": "job_start", "worker": "kaggle", "text": "started"}) + "\n", encoding="utf-8")
    cp.stage(sess, tmp_path / "stage", cp.progress(sess, 0.0, 1.0, False))
    shipped = tmp_path / "stage" / "sandbox-out"
    assert {p.name for p in shipped.iterdir()} >= {"jobs.json", "live", "events.jsonl", "progress.json"}
    out, hq, store = _home(tmp_path)
    s = sync_live(shipped, out, hq, store, "kaggle", "kaggle")
    assert (s.jobs, s.heartbeat, s.events) == (1, True, 1) and hq.get(j["job_id"])["status"] == "running"
