"""Where the team reads and writes. Everything lives under soc-out/ (gitignored) except the watch file it only reads."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from dac.rules import REPO_ROOT


@dataclass(frozen=True)
class SocPaths:
    root: Path = REPO_ROOT / "soc-out"
    watch_file: Path = REPO_ROOT / "watch-out" / "events.jsonl"  # written by the event watcher (another branch); may not exist

    @property
    def cases_dir(self) -> Path:
        return self.root / "cases"

    @property
    def queue_path(self) -> Path:
        return self.root / "queue.db"

    @property
    def golden_dir(self) -> Path:
        return self.root / "golden"

    @property
    def eval_dir(self) -> Path:
        return self.root / "eval"

    @property
    def export_dir(self) -> Path:
        return self.root / "export"

    @property
    def cursor_path(self) -> Path:
        return self.root / "watch-cursor.json"

    @property
    def cache_dir(self) -> Path:
        return self.root / "feed-cache"
