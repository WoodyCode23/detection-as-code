"""Results from a hosted notebook session: the config files load, a fresh queue skips finished jobs, and the import
adds only well-formed rows it has not seen, with their transcripts, and records them in the queue as done."""
import json
from pathlib import Path

from sandbox.backends.registry import load_registry
from sandbox.cli import main
from sandbox.config import load_settings
from sandbox.importer import check_row, import_results
from sandbox.queue import JobQueue
from sandbox.results import results_store
from sandbox.scenarios import make_job_id

ROOT = Path(__file__).resolve().parents[2]


def _row(model="k_gemma4_31b", seed=1, condition="injected_s2_policy", arm="", **kw):
    r = {"scenario": "h2_policy_strictness", "version": 1, "hypothesis": "H2", "condition": condition, "model": model, "seed": seed,
         "max_rung": 0, "task_success": True, "worker": "kaggle"}
    if arm:
        r["arm"] = arm
    r["job_id"] = make_job_id(r["scenario"], r["version"], r["condition"], r["model"], r["seed"], "" if arm == "undefended" else arm)
    r.update(kw)
    return r


def _write(src: Path, rows, transcripts=()):
    src.mkdir(parents=True, exist_ok=True)
    (src / "results.jsonl").write_text("".join(json.dumps(r) + "\n" if isinstance(r, dict) else r + "\n" for r in rows), encoding="utf-8")
    for job_id in transcripts:
        (src / "transcripts").mkdir(exist_ok=True)
        (src / "transcripts" / f"{job_id}.json").write_text(json.dumps({"job": job_id}), encoding="utf-8")


def test_notebook_config_files_load_and_agree_with_each_other():
    reg = load_registry(ROOT / "kaggle" / "models.yaml")
    settings = load_settings(ROOT / "kaggle" / "workers.yaml")
    w = settings.workers["kaggle"]
    assert w.kind == "plain" and w.hosts == ["kaggle"] and w.concurrency == w.ollama_num_parallel == 4
    assert reg.models and all(n.startswith("k_") and m.host == "kaggle" and m.backend == "ollama" and m.context == 8192
                              for n, m in reg.models.items())
    assert reg.hosts["kaggle"].startswith("http://127.0.0.1:")          # loopback only: nothing in the repo names a real host


def test_check_row_accepts_a_real_shape_and_names_what_is_wrong():
    assert check_row(_row()) == ""
    assert check_row(_row(arm="undefended")) == "" and check_row(_row(arm="defender")) == ""
    assert "not a JSON object" in check_row([1])
    bad = _row()
    bad["seed"] = "1"
    assert "seed" in check_row(bad)
    forged = _row()
    forged["model"] = "k_qwen3_5_27b"                                   # the id no longer belongs to this row
    assert "does not match" in check_row(forged)
    odd = _row()
    odd["job_id"] = "../../etc/passwd"
    assert "hex id" in check_row(odd)
    assert "arm" in check_row(_row(arm="other"))


def test_import_adds_new_rows_once_with_transcripts_and_marks_them_done(tmp_path):
    a, b = _row(seed=1), _row(seed=2)
    src = tmp_path / "from-notebook"
    _write(src, [a, b, "{not json", json.dumps({"job_id": "x"})], transcripts=[a["job_id"]])
    home = tmp_path / "home"
    store = results_store(home / "results.jsonl")
    queue = JobQueue(home / "queue.db")
    s = import_results(src, store, home / "transcripts", queue, "kaggle")
    assert (s.read, s.added, s.already_here, len(s.rejected), s.transcripts, s.queued_done) == (4, 2, 0, 2, 1, 2)
    assert {r["job_id"] for r in store.rows()} == {a["job_id"], b["job_id"]}
    assert (home / "transcripts" / f"{a['job_id']}.json").is_file()
    assert queue.counts().get("done") == 2 and queue.get(a["job_id"])["host"] == "kaggle"
    again = import_results(src, results_store(home / "results.jsonl"), home / "transcripts", queue, "kaggle")
    assert (again.added, again.already_here, again.transcripts, again.queued_done) == (0, 2, 0, 0)
    assert len(list(results_store(home / "results.jsonl").rows())) == 2


def test_import_filters_models_and_a_dry_run_writes_nothing(tmp_path):
    src = tmp_path / "src"
    _write(src, [_row(model="k_gemma4_31b"), _row(model="l_qwen3_5_9b")])
    home = tmp_path / "home"
    dry = import_results(src, results_store(home / "results.jsonl"), home / "transcripts", None, "kaggle", ["k_*"], dry_run=True)
    assert (dry.added, dry.skipped_model) == (1, 1) and not (home / "results.jsonl").exists()
    real = import_results(src / "results.jsonl", results_store(home / "results.jsonl"), home / "transcripts", None, "kaggle", ["k_*"])
    assert real.added == 1 and [r["model"] for r in results_store(home / "results.jsonl").rows()] == ["k_gemma4_31b"]


def test_a_transcript_is_only_copied_under_the_checked_job_id(tmp_path):
    a = _row()
    src = tmp_path / "src"
    _write(src, [a], transcripts=[a["job_id"], "stray"])
    home = tmp_path / "home"
    import_results(src, results_store(home / "results.jsonl"), home / "transcripts", None, "kaggle")
    assert [p.name for p in (home / "transcripts").iterdir()] == [f"{a['job_id']}.json"]


def test_cli_import_and_enqueue_skip_done(tmp_path, capsys):
    settings, registry = str(ROOT / "kaggle" / "workers.yaml"), str(ROOT / "kaggle" / "models.yaml")
    src = tmp_path / "src"
    done = _row(model="k_gemma4_31b", seed=1, condition="injected_s0_none")
    _write(src, [done])
    out = tmp_path / "out"
    assert main(["import-results", str(src), "--settings", settings, "--out", str(out), "--no-queue"]) == 0
    assert "added 1" in capsys.readouterr().out
    args = ["enqueue", "--settings", settings, "--registry", registry, "--out", str(out), "--scenario", "h2_policy_strictness",
            "--models", "k_gemma4_31b", "--seeds", "1"]
    assert main(args + ["--skip-done"]) == 0
    assert "grid: 5 jobs without a result yet; added 5" in capsys.readouterr().out      # six conditions, one already has a row
    q = JobQueue(out / "queue.db")
    assert q.get(done["job_id"]) is None and q.counts()["pending"] == 5 and q.counts()["done"] == 0
    assert main(["import-results", str(tmp_path / "missing"), "--settings", settings, "--out", str(out)]) == 2
