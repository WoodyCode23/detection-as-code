"""Tamper-evident audit log: append-only JSONL where every entry carries the SHA-256 of the previous one.

    {"seq": 3, "ts": "...", "incident": "inc-1", "event": "action", "data": {...},
     "prev": "<hash of entry 2>", "hash": "<sha256 over prev + this entry>"}

Editing, deleting or reordering any line breaks the chain from that line on,
and `verify()` says which line. What a hash chain cannot detect is truncation
of the *tail* (the last entries simply vanish). `verify(expected_head=...)`
closes that: record the head hash somewhere else (the closing comment on the
Sentinel incident carries it) and pass it back in.

Defence in depth: everything is passed through `redact()` before it is written,
so a decision token that leaks into a payload never reaches the log.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .clock import Clock, iso

GENESIS = "0" * 64

# Decision tokens look like v1.<payload>.<signature>. Never keep one in a log.
TOKEN_RE = re.compile(r"\bv1\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
REDACTED_TOKEN = "v1.<token redacted>"


def redact(value):
    """Return a copy of any JSON-like value with decision tokens replaced."""
    if isinstance(value, str):
        return TOKEN_RE.sub(REDACTED_TOKEN, value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def _digest(prev: str, entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest()


@dataclass
class VerifyResult:
    ok: bool
    entries: int
    head: str
    message: str
    line: int | None = None


class AuditLog:
    def __init__(self, path: Path | str, clock: Clock):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _last(self) -> tuple[int, str]:
        if not self.path.is_file():
            return 0, GENESIS
        last = None
        with self.path.open("rb") as fh:
            for raw in fh:
                if raw.strip():
                    last = raw
        if last is None:
            return 0, GENESIS
        entry = json.loads(last)
        return entry["seq"], entry["hash"]

    def append(self, incident: str | None, event: str, data: dict | None = None) -> dict:
        seq, prev = self._last()
        entry = {
            "seq": seq + 1, "ts": iso(self.clock.now()), "incident": incident, "event": event,
            "data": redact(data or {}), "prev": prev,
        }
        entry["hash"] = _digest(prev, entry)
        line = json.dumps(entry, sort_keys=True, ensure_ascii=True)
        with self.path.open("ab") as fh:
            fh.write(line.encode("ascii") + b"\n")
            fh.flush()
        return entry

    def entries(self, incident: str | None = None) -> list[dict]:
        if not self.path.is_file():
            return []
        out = []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                e = json.loads(raw)
                if incident is None or e.get("incident") == incident:
                    out.append(e)
        return out

    @property
    def head(self) -> str:
        return self._last()[1]


def verify(path: Path | str, expected_head: str | None = None) -> VerifyResult:
    """Walk the whole chain. Pure function of the file: needs no key, no state."""
    p = Path(path)
    if not p.is_file():
        return VerifyResult(False, 0, GENESIS, f"{p} does not exist")
    prev, count = GENESIS, 0
    with p.open("rb") as fh:
        for n, raw in enumerate(fh, start=1):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
                claimed = entry["hash"]
                stated_prev = entry["prev"]
                seq = entry["seq"]
            except (ValueError, KeyError, TypeError):
                return VerifyResult(False, count, prev, f"line {n}: not a valid audit entry", n)
            if stated_prev != prev:
                return VerifyResult(False, count, prev, f"line {n}: chain broken (an earlier entry was removed or reordered)", n)
            if seq != count + 1:
                return VerifyResult(False, count, prev, f"line {n}: sequence number {seq}, expected {count + 1}", n)
            if _digest(prev, entry) != claimed:
                return VerifyResult(False, count, prev, f"line {n}: entry was modified (hash mismatch)", n)
            prev, count = claimed, count + 1
    if expected_head is not None and expected_head != prev:
        return VerifyResult(False, count, prev, "head hash differs from the expected one (log truncated or replaced)")
    return VerifyResult(True, count, prev, f"ok: {count} entries, head {prev[:16]}")
