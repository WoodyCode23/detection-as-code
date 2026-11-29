"""Actions. Each takes the events it applies to and an Env, and returns a result dict.

A result with "retry": True leaves the event pending for the next run. The watcher never launches a process: `ci` writes a
request file that the nightops controller acts on (nightops/procs.py holds the only allowlisted command)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Env:
    cfg: dict
    root: Path                          # repo root (intel-out/, reviews-out/, sandbox/, nightops-out/ live under it)
    out: Path                           # watch-out/
    state: object
    index: object                       # StackIndex
    client: object
    aliases: object
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    stack_meta: dict = field(default_factory=dict)
    sources_path: object = None
    intel_out: Path | None = None
    reviews_dir: Path | None = None
    nightops_out: Path | None = None
    lineup_path: Path | None = None
    registry_path: Path | None = None
    queue_path: Path | None = None
    ha_factory: object = None           # (env) -> object with notify(service, message) -> bool, plus .service; None: build from nightops config
    pull_fn: object = None              # (ollama_url, model, timeout) -> (ok, message); None: the real local Ollama API
    manifest_fn: object = None          # (family, tag) -> (digest, size_gb) | None; None: the registry manifest via client
    run_counts: dict = field(default_factory=dict)

    def __post_init__(self):
        self.intel_out = self.intel_out or self.root / "intel-out"
        self.reviews_dir = self.reviews_dir or self.root / "reviews-out"
        self.nightops_out = self.nightops_out or self.root / "nightops-out"
        self.lineup_path = self.lineup_path or self.root / "sandbox" / "model-lineup.yaml"
        self.stamp = self.now.strftime("%Y%m%dT%H%M%SZ")
