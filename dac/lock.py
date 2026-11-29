"""Rule lock file (rules/lock.json): the released version and a content hash for every rule.

Modelled on the version.lock.json file in Elastic detection-rules, which stores a sha256 per rule so a
content change without a version bump is caught. Here the lock is the baseline: lint compares each rule
to it. `python -m dac lock` rewrites it from the current rules.
"""

from __future__ import annotations

import hashlib
import json
import re

from .rules import REPO_ROOT, Rule

LOCK_PATH = REPO_ROOT / "rules" / "lock.json"
HASHED_FIELDS = ("query", "mitre", "data_sources", "schedule", "entity_mappings", "severity")


def normalise_query(query: str) -> str:
    return re.sub(r"\s+", " ", query).strip()


def canonical_content(data: dict) -> str:
    content = {k: data.get(k) for k in HASHED_FIELDS}
    content["query"] = normalise_query(content["query"] or "")
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(data: dict) -> str:
    return hashlib.sha256(canonical_content(data).encode("utf-8")).hexdigest()


def build_lock(rules: list[Rule]) -> dict:
    entries = {r.id: {"version": r.data["version"], "content_hash": content_hash(r.data)} for r in rules}
    return dict(sorted(entries.items()))


def render_lock(lock: dict) -> str:
    return json.dumps(lock, indent=2, sort_keys=True) + "\n"


def load_lock(path=LOCK_PATH) -> dict | None:
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def semver(text: str) -> tuple[int, int, int]:
    major, minor, patch = (int(p) for p in text.split("."))
    return major, minor, patch


def check_lock(rules: list[Rule], lock: dict | None, complete: bool = True) -> list[str]:
    """Errors for rules that disagree with the lock. `complete` is False when only some rules were selected,
    which skips the check for lock entries without a rule."""
    if lock is None:
        return ["rules/lock.json is missing: run `python -m dac lock` and commit it"]
    errors: list[str] = []
    for r in rules:
        entry = lock.get(r.id)
        if entry is None:
            errors.append(f"{r.rel_path}: rule {r.id} is not in rules/lock.json: run `python -m dac lock`")
            continue
        version = r.data["version"]
        try:
            locked, current = semver(entry["version"]), semver(version)
        except (ValueError, KeyError):
            errors.append(f"{r.rel_path}: rules/lock.json entry is malformed: run `python -m dac lock`")
            continue
        if current < locked:
            errors.append(
                f"{r.rel_path}: version {version} is lower than locked version {entry['version']}; the lock is stale or the version was lowered"
            )
        elif content_hash(r.data) != entry.get("content_hash") and current == locked:
            errors.append(
                f"{r.rel_path}: content changed but version is still {version}; bump `version` (then run `python -m dac lock`)"
            )
    if complete:
        known = {r.id for r in rules}
        for rid in sorted(set(lock) - known):
            errors.append(f"rules/lock.json: entry {rid} has no rule: lock is stale, run `python -m dac lock`")
    return errors
