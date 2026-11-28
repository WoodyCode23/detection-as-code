"""Worker and queue configuration: sandbox/workers.yaml (gitignored) or the committed example."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

PKG_DIR = Path(__file__).resolve().parent
WORKERS_PATH = PKG_DIR / "workers.yaml"
WORKERS_EXAMPLE = PKG_DIR / "workers.example.yaml"
KINDS = ("shared_ollama", "windowed", "plain")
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
        workers[name] = WorkerConfig(name=name, **cfg)
    return Settings(
        queue=root / doc.get("queue", "sandbox-out/queue.db"),
        results=root / doc.get("results", "sandbox-out/results.jsonl"),
        transcripts=root / doc.get("transcripts", "sandbox-out/transcripts"),
        lease_seconds=float(doc.get("lease_seconds", 7200)),
        max_attempts=int(doc.get("max_attempts", 3)),
        budgets={**DEFAULT_BUDGETS, **{k: int(v) for k, v in (doc.get("backend_budgets") or {}).items()}},
        workers=workers,
    )
