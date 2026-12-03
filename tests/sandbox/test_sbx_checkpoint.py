"""The session checkpoint script: what it stages, what it reports, when it uploads, and that a failed upload never
stops the run. The upload itself is replaced by a recorder; nothing here talks to a hosting service."""
import importlib.util
import json
from pathlib import Path

import pytest

from sandbox.importer import import_results
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import JobSpec, make_job_id

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def cp():
    spec = importlib.util.spec_from_file_location("dac_checkpoint", ROOT / "kaggle" / "checkpoint.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _session(out: Path, done: int, pending: int):
    """A session output folder with `done` finished runs and `pending` waiting ones."""
    q = JobQueue(out / "queue.db")
    store = results_store(out / "results.jsonl")
    (out / "transcripts").mkdir(parents=True, exist_ok=True)
    specs = []
    for seed in range(1, done + pending + 1):
        jid = make_job_id("h2_policy_strictness", 1, "injected_s0_none", "k_gemma4_31b", seed)
        specs.append(JobSpec(jid, "h2_policy_strictness", 1, "H2", "injected_s0_none", "k_gemma4_31b", seed))
    q.enqueue([(s, "kaggle", "ollama") for s in specs])
    for s in specs[:done]:
        store.append({"job_id": s.job_id, "scenario": s.scenario, "version": 1, "hypothesis": "H2", "condition": s.condition,
                      "model": s.model, "seed": s.seed, "max_rung": 0})
        (out / "transcripts" / f"{s.job_id}.json").write_text("{}", encoding="utf-8")
        q.complete(s.job_id)
    q.close()
    return specs


def test_progress_counts_the_queue_and_names_what_is_running(cp, tmp_path):
    out = tmp_path / "out"
    _session(out, done=2, pending=3)
    (out / "live").mkdir()
    (out / "live" / "kaggle.json").write_text(json.dumps({"worker": "kaggle", "state": "running", "model": "k_gemma4_31b", "secret": "x"}), encoding="utf-8")
    (out / "repo-commit.txt").write_text("abc123\n", encoding="utf-8")
    doc = cp.progress(out, started=100.0, now=160.0, final=False)
    assert doc["counts"] == {"pending": 3, "running": 0, "done": 2, "failed": 0}
    assert doc["models"] == {"k_gemma4_31b": {"done": 2, "pending": 3}}
    assert doc["now"]["model"] == "k_gemma4_31b" and "secret" not in doc["now"]
    assert doc["repo_commit"] == "abc123" and doc["final"] is False and doc["updated"] == 160.0
    empty = cp.progress(tmp_path / "nothing", 0.0, 1.0, True)
    assert empty["counts"]["done"] == 0 and empty["now"] is None


def test_the_staged_folder_is_what_import_results_reads(cp, tmp_path):
    out, staging = tmp_path / "out", tmp_path / "stage"
    specs = _session(out, done=2, pending=1)
    rows = cp.stage(out, staging, cp.progress(out, 0.0, 1.0, False))
    assert rows == 2
    assert sorted(p.name for p in (staging / "sandbox-out").iterdir()) == ["jobs.json", "progress.json", "results.jsonl", "transcripts"]
    jobs = json.loads((staging / "sandbox-out" / "jobs.json").read_text())
    assert [j["status"] for j in jobs] == ["done", "done", "pending"] and set(jobs[0]) == set(cp.JOB_COLUMNS)
    assert json.loads((staging / "sandbox-out" / "progress.json").read_text())["result_rows"] == 2
    home = tmp_path / "home"
    s = import_results(staging / "sandbox-out", results_store(home / "results.jsonl"), home / "transcripts", None, "kaggle")
    assert (s.added, len(s.rejected), s.transcripts) == (2, 0, 2)
    assert not (staging / "sandbox-out" / "queue.db").exists()            # the queue itself is not shipped
    assert specs[2].job_id not in (staging / "sandbox-out" / "results.jsonl").read_text()


def test_once_uploads_one_final_checkpoint(cp, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    _session(out, done=1, pending=0)
    calls = []
    monkeypatch.setattr(cp, "upload", lambda staging, note: calls.append(note) or "someone/dac-sandbox-live")
    assert cp.main(["--out", str(out), "--stage", str(tmp_path / "s"), "--once"]) == 0
    assert calls == ["1 rows, 0 waiting (final)"] and "1 rows saved" in capsys.readouterr().out


def test_the_loop_uploads_every_pass_survives_a_failed_upload_and_ends_on_the_stop_file(cp, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    _session(out, done=1, pending=1)
    calls = []

    def upload(staging, note):
        calls.append(note)
        if len(calls) == 1:
            raise RuntimeError("service unavailable")
        return "someone/dac-sandbox-live"

    clock = {"t": 0.0}

    def sleep(_):
        clock["t"] += 400
        if clock["t"] >= 1600:
            (out / cp.STOP_NAME).write_text("stop\n", encoding="utf-8")

    monkeypatch.setattr(cp, "upload", upload)
    monkeypatch.setattr(cp.time, "time", lambda: clock["t"])
    monkeypatch.setattr(cp.time, "sleep", sleep)
    assert cp.main(["--out", str(out), "--stage", str(tmp_path / "s"), "--minutes", "5"]) == 0
    text = capsys.readouterr().out
    assert "upload failed, will retry: RuntimeError" in text
    # pass 1 fails and the run carries on; every later pass uploads (the heartbeat changes even when no run finished)
    assert calls[0] == calls[1] == "1 rows, 1 waiting" and calls[-1] == "1 rows, 1 waiting (final)" and len(calls) >= 3
    assert text.count("rows saved to") == len(calls) - 1


def test_the_script_names_no_account_and_runs_nothing(cp):
    src = (ROOT / "kaggle" / "checkpoint.py").read_text(encoding="utf-8")
    for word in ("subprocess", "os.system", "KAGGLE_KEY", "KAGGLE_USERNAME", "api_key"):   # no process start, no credential
        assert word not in src, word
    assert 'kagglehub.whoami()["username"]' in src or "kagglehub.whoami()['username']" in src


def test_the_notebook_starts_the_saver_and_reads_attached_results():
    nb = json.loads((ROOT / "kaggle" / "dac_sandbox_runs.ipynb").read_text(encoding="utf-8"))
    code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
    assert "kaggle/checkpoint.py" in code and "checkpoint.stop" in code and "CHECKPOINT_MINUTES = 3" in code
    assert "/kaggle/input/**/sandbox-out/results.jsonl" in code and "dac-sandbox-live" in code and "--skip-done" in code
    assert "dataset_download" not in code                                # a background session cannot attach a dataset itself
    assert "zstd" in code                                                # the install fix from the first real session stays


def test_every_notebook_code_cell_is_valid_python():
    """A cell with a syntax error only shows up minutes into a paid session, after the models are downloaded."""
    import ast
    nb = json.loads((ROOT / "kaggle" / "dac_sandbox_runs.ipynb").read_text(encoding="utf-8"))
    cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(cells) >= 8
    for n, c in enumerate(cells):
        lines = []
        for line in "".join(c["source"]).splitlines():
            body = line.lstrip()
            lines.append(line[: len(line) - len(body)] + "pass" if body.startswith("!") else line)   # shell lines are not Python
        try:
            ast.parse("\n".join(lines))
        except SyntaxError as exc:
            raise AssertionError(f"code cell {n}: {exc}") from None


def test_the_notebook_can_take_different_seeds_per_family():
    nb = json.loads((ROOT / "kaggle" / "dac_sandbox_runs.ipynb").read_text(encoding="utf-8"))
    code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
    assert "GRID = []" in code and "pairs = GRID or [[s, SEEDS] for s in SCENARIOS]" in code
    assert "SCENARIOS = [g[0] for g in GRID]" in code      # GRID's family names go through the same name check
