"""Vulnerability feeds. Each module has fetch(client, ...) for the network and parse(data) as a pure function."""

import re

CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,7}$")
MAX_RECORDS = 50000


def is_cve(value: object) -> bool:
    return isinstance(value, str) and bool(CVE_RE.match(value))


def text(value: object, limit: int = 600) -> str:
    """Untrusted free text: coerce to str, collapse whitespace, cap length."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def as_float(value: object) -> float | None:
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN
