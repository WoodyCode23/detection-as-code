"""watch-out/state.json: what has been seen, which events still await actions. Written atomically."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

MAX_DONE = 5000


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {"detectors": {}, "pending": {}, "done": {}, "meta": {}}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                for k in self.data:
                    if isinstance(doc.get(k), dict):
                        self.data[k] = doc[k]
        except (OSError, ValueError):
            pass          # no state yet, or a damaged file: start clean (detectors then baseline silently)

    def detector(self, name: str) -> dict:
        return self.data["detectors"].setdefault(name, {})

    @property
    def pending(self) -> dict:
        return self.data["pending"]

    @property
    def done(self) -> dict:
        return self.data["done"]

    @property
    def meta(self) -> dict:
        return self.data["meta"]

    def save(self) -> None:
        done = self.data["done"]
        if len(done) > MAX_DONE:
            for k in sorted(done, key=lambda k: done[k])[: len(done) - MAX_DONE]:
                del done[k]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(self.data, fh, indent=1, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def cap_list(items, limit: int) -> list:
    """Keep the newest `limit` entries of an append-ordered list."""
    items = list(items)
    return items[-limit:] if len(items) > limit else items
