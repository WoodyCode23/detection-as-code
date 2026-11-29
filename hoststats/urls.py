"""Validation of a stats agent URL (shared by the agent's clients: the console, the spare gate and the polite guard)."""

from __future__ import annotations

from urllib.parse import urlsplit

ROUTE = "/v1/stats"


def stats_url(url: str) -> str:
    """The full stats URL for a configured value: http(s) with a host, no credentials, query or fragment. A bare
    address gets the route appended. Raises ValueError for anything else."""
    parts = urlsplit(str(url).strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("stats url must be http(s)://host[:port] with no credentials, query or fragment")
    path = parts.path.rstrip("/")
    if path not in ("", ROUTE):
        raise ValueError(f"stats url path must be empty or {ROUTE}")
    return f"{parts.scheme}://{parts.netloc}{ROUTE}"
