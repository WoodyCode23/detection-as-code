"""Worker and queue configuration: sandbox/workers.yaml (gitignored) or the committed example."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

PKG_DIR = Path(__file__).resolve().parent
WORKERS_PATH = PKG_DIR / "workers.yaml"
WORKERS_EXAMPLE = PKG_DIR / "workers.example.yaml"
KINDS = ("shared_ollama", "windowed", "plain")
MAX_CONCURRENCY = 8
# Jobs per rolling 24 hours that the queue will start per backend. Subscription usage is limited.
DEFAULT_BUDGETS = {"claude_code": 20}


@dataclass
class WorkerConfig:
    name: str
    kind: str
    gpu: str = ""
    hosts: list[str] = field(default_factory=list)
    scripted: bool = False
    backends: list[str] = field(default_factory=list)  # hosted or CLI backends this worker may run
    window: str = ""
    cooldown_seconds: float = 0
    polite: dict = field(default_factory=dict)
    vram_gb: float = 0  # optional: the GPU memory in GB, so the console can show headroom for a machine it cannot read directly
    concurrency: int = 1  # agent runs in flight at once against the one loaded model (set OLLAMA_NUM_PARALLEL to match)
    ollama_num_parallel: int | None = None  # what that Ollama server was started with; Ollama does not report it, so it is recorded from here
    kv_gb_per_slot: float | None = None  # context cache GB per parallel slot; None = estimated from the model size (sandbox/slots.py)
    throughput_factor: float = 1.0  # how much faster this worker finishes a batch than one-at-a-time; nightops uses it to size the night
    stats: dict | None = None  # optional stats agent on that worker's machine: {url, token_file, use_for_headroom}; see docs/stats-agent.md


@dataclass
class Settings:
    queue: Path
    results: Path
    transcripts: Path
    lease_seconds: float
    max_attempts: int
    budgets: dict[str, int]
    workers: dict[str, WorkerConfig]


def load_settings(path: Path | None = None, base: Path | None = None) -> Settings:
    p = path or (WORKERS_PATH if WORKERS_PATH.is_file() else WORKERS_EXAMPLE)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    root = base or Path.cwd()
    workers = {}
    for name, cfg in (doc.get("workers") or {}).items():
        if cfg.get("kind") not in KINDS:
            raise ValueError(f"{p.name}: worker {name}: kind must be one of {', '.join(KINDS)}")
        unknown = set(cfg) - (set(WorkerConfig.__dataclass_fields__) - {"name"})
        if unknown:
            raise ValueError(f"{p.name}: worker {name}: unknown keys {', '.join(sorted(unknown))}")
        if cfg["kind"] == "windowed" and not cfg.get("window"):
            raise ValueError(f"{p.name}: worker {name}: a windowed worker needs a window like '23:00-07:00'")
        wc = WorkerConfig(name=name, **cfg)
        _check_slots(p.name, wc)
        _check_stats(p.name, wc)
        workers[name] = wc
    return Settings(
        queue=root / doc.get("queue", "sandbox-out/queue.db"),
        results=root / doc.get("results", "sandbox-out/results.jsonl"),
        transcripts=root / doc.get("transcripts", "sandbox-out/transcripts"),
        lease_seconds=float(doc.get("lease_seconds", 7200)),
        max_attempts=int(doc.get("max_attempts", 3)),
        budgets={**DEFAULT_BUDGETS, **{k: int(v) for k, v in (doc.get("backend_budgets") or {}).items()}},
        workers=workers,
    )


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_slots(fname: str, w: WorkerConfig) -> None:
    where = f"{fname}: worker {w.name}"
    if not _is_int(w.concurrency) or not 1 <= w.concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"{where}: concurrency must be a whole number from 1 to {MAX_CONCURRENCY}")
    if w.ollama_num_parallel is not None and (not _is_int(w.ollama_num_parallel) or not 1 <= w.ollama_num_parallel <= 64):
        raise ValueError(f"{where}: ollama_num_parallel must be a whole number from 1 to 64")
    if w.kv_gb_per_slot is not None and (not _is_num(w.kv_gb_per_slot) or not 0 <= w.kv_gb_per_slot <= 64):
        raise ValueError(f"{where}: kv_gb_per_slot must be a number of GB from 0 to 64")
    if not _is_num(w.throughput_factor) or not 0 < w.throughput_factor <= 16:
        raise ValueError(f"{where}: throughput_factor must be a number above 0 and at most 16")


STATS_KEYS = {"url", "token_file", "use_for_headroom"}


def _check_stats(fname: str, w: WorkerConfig) -> None:
    if w.stats is None:
        return
    where = f"{fname}: worker {w.name}: stats"
    if not isinstance(w.stats, dict):
        raise ValueError(f"{where} must be a mapping with url and token_file")
    unknown = set(w.stats) - STATS_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    from hoststats.urls import stats_url

    try:
        stats_url(str(w.stats.get("url") or ""))
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from None
    if not isinstance(w.stats.get("token_file"), str) or not w.stats["token_file"].strip():
        raise ValueError(f"{where}: token_file must be the path of the file holding the agent's token")
    if not isinstance(w.stats.get("use_for_headroom", False), bool):
        raise ValueError(f"{where}: use_for_headroom must be true or false")
