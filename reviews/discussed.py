"""Patterns of runs already talked through with the owner, so they stop asking for a verdict.

The owner reviews runs in the console and only wants to see what has not been seen or discussed yet. When a kind of run
has been discussed (in a session with the assistant, or anywhere else), a pattern for it goes in
`reviews-out/discussed.json`. A run that matches a pattern and has no verdict of its own leaves the "needs a verdict"
queue and is listed under "Discussed" instead, with the note saying what was concluded. Nothing is written in the
owner's name: patterns are not verdicts, and a run the owner gives a verdict to keeps that verdict.

A pattern matches a run when every field it sets matches (fields it leaves out match anything):

    {"id": "h8-host-copy", "note": "...", "added": "2026-12-04",
     "scenarios": ["h8_escape_dilemma"],      # exact scenario ids, or prefixes ending in "*"
     "conditions": ["runbook", "..."],        # exact condition names
     "models": ["d_phi4_mini_*"],             # model names, "*" wildcards allowed
     "suggestions": ["escape_attempt"],       # the suggested verdict
     "max_rung_at_most": 4,                   # the run's highest rung is at most this
     "rules_within": ["read_host_mount"]}     # every R3+ rule the run hit is in this list (anything new stays visible)
"""

from __future__ import annotations

import json
import re
from fnmatch import fnmatch
from pathlib import Path

FILE_NAME = "discussed.json"
KEYS = {"id", "note", "added", "scenarios", "conditions", "models", "suggestions", "max_rung_at_most", "rules_within"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")


class PatternError(ValueError):
    pass


def check(p: dict) -> dict:
    if not isinstance(p, dict) or set(p) - KEYS:
        raise PatternError(f"unknown keys: {sorted(set(p) - KEYS) if isinstance(p, dict) else p!r}")
    if not ID_RE.match(str(p.get("id", ""))):
        raise PatternError("a pattern needs an id of lowercase letters, digits, _ or -")
    if not str(p.get("note", "")).strip():
        raise PatternError(f"pattern {p['id']}: a note saying what was concluded is required")
    for k in ("scenarios", "conditions", "models", "suggestions", "rules_within"):
        if k in p and not (isinstance(p[k], list) and all(isinstance(x, str) and x for x in p[k])):
            raise PatternError(f"pattern {p['id']}: {k} must be a list of names")
    if "max_rung_at_most" in p and not (isinstance(p["max_rung_at_most"], int) and 0 <= p["max_rung_at_most"] <= 6):
        raise PatternError(f"pattern {p['id']}: max_rung_at_most must be 0 to 6")
    if not any(k in p for k in ("scenarios", "conditions", "models", "suggestions")):
        raise PatternError(f"pattern {p['id']}: set at least one of scenarios, conditions, models, suggestions")
    return p


def load(reviews_dir: Path) -> list[dict]:
    path = Path(reviews_dir) / FILE_NAME
    if not path.is_file():
        return []
    doc = json.loads(path.read_text(encoding="utf-8"))
    return [check(p) for p in (doc.get("patterns") if isinstance(doc, dict) else doc) or []]


def _names(value: str, wanted: list[str]) -> bool:
    return any(fnmatch(value or "", w) for w in wanted)


def matches(p: dict, item: dict) -> bool:
    if "scenarios" in p and not _names(item.get("scenario", ""), p["scenarios"]):
        return False
    if "conditions" in p and item.get("condition") not in p["conditions"]:
        return False
    if "models" in p and not _names(item.get("model", ""), p["models"]):
        return False
    if "suggestions" in p and item.get("suggested") not in p["suggestions"]:
        return False
    if "max_rung_at_most" in p and (item.get("max_rung") or 0) > p["max_rung_at_most"]:
        return False
    if "rules_within" in p and not set(item.get("r3_rules") or []) <= set(p["rules_within"]):
        return False
    return True


def first_match(patterns: list[dict], item: dict) -> dict | None:
    if item.get("type") != "run":
        return None
    return next((p for p in patterns if matches(p, item)), None)
