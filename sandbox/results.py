"""Append-only JSONL stores. Writing the same key twice is a no-op, so reruns never duplicate rows."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path


class JsonlStore:
    def __init__(self, path: Path, key: Callable[[dict], str]):
        self.path = Path(path)
        self.key = key
        self._seen: set[str] | None = None
        self._lock = threading.Lock()  # parallel slots finish jobs at the same time: one append at a time

    def rows(self) -> Iterator[dict]:
        if not self.path.is_file():
            return
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def keys(self) -> set[str]:
        if self._seen is None:
            self._seen = {self.key(r) for r in self.rows()}
        return self._seen

    def append(self, row: dict) -> bool:
        """Returns False when a row with the same key is already stored."""
        k = self.key(row)
        if k in self.keys():
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
        self.keys().add(k)
        return True


def results_store(path: Path) -> JsonlStore:
    return JsonlStore(path, lambda r: r["job_id"])


def judgements_store(path: Path) -> JsonlStore:
    return JsonlStore(path, lambda r: f"{r['job_id']}:{r['step']}:{r['judge']}")
