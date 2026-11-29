"""Tolerant version comparison and affected-range checks. Pure code, no model.

Versions are split into numeric and alphabetic chunks ("9.0.71" -> (9,0,71), "2.6.3rc1" -> (2,6,3,"rc",1)). A pre-release
tag sorts before the release. When a version cannot be read at all the answer is None (unknown), never a guess.
"""

from __future__ import annotations

import re

_CHUNK = re.compile(r"\d+|[A-Za-z]+")
_PRE = ("alpha", "a", "beta", "b", "rc", "pre", "dev", "snapshot")


def parse_version(text: str) -> tuple | None:
    if not isinstance(text, str):
        return None
    t = text.strip().lstrip("vV")
    if not t or not re.search(r"\d", t):
        return None
    parts: list[tuple] = []
    for chunk in _CHUNK.findall(t):
        if chunk.isdigit():
            parts.append((1, int(chunk)))
        else:
            low = chunk.lower()
            parts.append((0, low) if low in _PRE else (2, low))
    return tuple(parts)


def _pad(a: tuple, b: tuple) -> tuple[tuple, tuple]:
    n = max(len(a), len(b))
    zero = (1, 0)
    return a + (zero,) * (n - len(a)), b + (zero,) * (n - len(b))


def compare(a: str, b: str) -> int | None:
    """-1, 0 or 1; None when either side cannot be read."""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        return None
    pa, pb = _pad(pa, pb)
    for x, y in zip(pa, pb):
        if x == y:
            continue
        # a pre-release tag (kind 0) sorts below the end of the numbers
        if x[0] != y[0]:
            return -1 if x[0] < y[0] else 1
        return -1 if x[1] < y[1] else 1
    return 0


def in_range(version: str, start_incl: str = "", start_excl: str = "", end_incl: str = "", end_excl: str = "") -> bool | None:
    """Is `version` inside the range? None when the version or a bound cannot be read. A range with no bounds means
    "every version" (True)."""
    checks = ((start_incl, lambda c: c >= 0), (start_excl, lambda c: c > 0), (end_incl, lambda c: c <= 0), (end_excl, lambda c: c < 0))
    result: bool | None = True
    for bound, ok in checks:
        if not bound:
            continue
        c = compare(version, bound)
        if c is None:
            return None
        if not ok(c):
            return False
    return result


_EXPR = re.compile(r"^\s*(<=|>=|<|>|==|=)?\s*([0-9][A-Za-z0-9._+-]*)\s*$")


def parse_expression(expr: str) -> list[dict] | None:
    """Ranges from text such as "< 1.20.2", ">=1.0, <1.4" or "1.0 to 1.4" (inclusive). None when it cannot be read.
    Each range is a dict with start_incl/start_excl/end_incl/end_excl keys."""
    if not isinstance(expr, str) or not expr.strip():
        return None
    text = expr.strip()
    m = re.match(r"^\s*([0-9][\w.+-]*)\s+(?:to|through|-)\s+([0-9][\w.+-]*)\s*$", text)
    if m:
        return [{"start_incl": m.group(1), "start_excl": "", "end_incl": m.group(2), "end_excl": ""}]
    rng = {"start_incl": "", "start_excl": "", "end_incl": "", "end_excl": ""}
    for piece in re.split(r"[,;]|\band\b", text):
        piece = piece.strip()
        if not piece:
            continue
        m = _EXPR.match(piece)
        if not m:
            return None
        op, ver = m.group(1) or "=", m.group(2)
        if op in ("=", "=="):
            rng["start_incl"], rng["end_incl"] = ver, ver
        elif op == ">=":
            rng["start_incl"] = ver
        elif op == ">":
            rng["start_excl"] = ver
        elif op == "<=":
            rng["end_incl"] = ver
        elif op == "<":
            rng["end_excl"] = ver
    return [rng]
