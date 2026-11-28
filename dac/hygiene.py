"""Keep the repo free of real infrastructure and of anything that belongs to someone else.

Two checks:

1. Every IPv4 address in a sample must be private, loopback, link-local or one of
   the RFC 5737 documentation ranges. A public address in a sample means it was
   probably copied from a real log.
2. An optional private denylist (one term per line) is matched against every
   text file in the repo. The list itself is never committed: point DAC_DENYLIST
   at it, or keep it at ~/.dac-denylist. Use it for names that must never appear
   here (former or current employers, internal hostnames, real usernames).
"""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path

from .rules import REPO_ROOT

IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
DOC_RANGES = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "results", "node_modules"}
TEXT_SUFFIXES = {".yaml", ".yml", ".json", ".md", ".py", ".kql", ".txt", ".toml", ".cfg"}


def ip_allowed(text: str) -> bool:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return True  # version strings like 1.2.3.4 that are not valid addresses
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    return any(ip in net for net in DOC_RANGES)


def public_ips(text: str) -> list[str]:
    return sorted({m for m in IPV4.findall(text) if not ip_allowed(m)})


def load_denylist() -> list[str]:
    path = os.environ.get("DAC_DENYLIST") or str(Path.home() / ".dac-denylist")
    p = Path(path)
    if not p.is_file():
        return []
    terms = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line.lower())
    return terms


def gitignore_patterns(root: Path) -> list[str]:
    """The repo's .gitignore patterns. Ignored files are local by design (real hosts, tokens, lab data) and are
    never committed, so the denylist and IP checks only look at what could reach the public repo."""
    gi = root / ".gitignore"
    if not gi.is_file():
        return []
    return [ln.strip() for ln in gi.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]


def is_ignored(rel: str, patterns: list[str]) -> bool:
    """A small, conservative subset of gitignore matching: enough for this repo's patterns
    (directory names, root-relative paths and globs). Negations (!) are not supported and are skipped."""
    from fnmatch import fnmatch

    parts = rel.split("/")
    for pat in patterns:
        if pat.startswith("!"):
            continue
        anchored = "/" in pat.rstrip("/")
        p = pat.strip("/")
        if pat.endswith("/"):  # a directory, anywhere (or anchored when it contains a slash)
            if anchored:
                if rel.startswith(p + "/"):
                    return True
            elif any(fnmatch(part, p) for part in parts[:-1]):
                return True
            continue
        if anchored:
            if fnmatch(rel, p) or rel.startswith(p + "/"):
                return True
        elif any(fnmatch(part, p) for part in parts):
            return True
    return False


def repo_text_files(root: Path = REPO_ROOT):
    patterns = gitignore_patterns(root)
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        rel = p.relative_to(root).as_posix()
        if set(p.relative_to(root).parts) & SKIP_DIRS or is_ignored(rel, patterns):
            continue
        yield p


def check_repo(root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    denylist = load_denylist()
    for p in repo_text_files(root):
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8", errors="replace")
        if rel.startswith("detections/") and "/samples/" in rel:
            for ip in public_ips(text):
                errors.append(f"{rel}: public IP {ip} in a sample (use 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24 or private ranges)")
        low = text.lower()
        for term in denylist:
            if term in low:
                # Never echo the term itself: CI logs are public.
                errors.append(f"{rel}: contains a term from the private denylist")
    return errors
