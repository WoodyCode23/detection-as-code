"""Grades for the virtual security team's cases: the owner's labels, stored as `grade` events in reviews.jsonl.

A grade says whether the owner agrees with the decision (and what the right SSVC outcome was), which preconditions the
team got wrong, and how useful each role's output was. They are the training signal: soc/bank.py turns them into
examples for role prompts, soc/evaluation.py into a golden set, soc/export.py into chat-format JSONL.

  {"decision": "agree" | "disagree",
   "correct_outcome": "" | "Track" | "Track*" | "Attend" | "Act",
   "correct_vex": {"<asset id>": "affected" | "not_affected" | "fixed" | "under_investigation"},
   "wrong_preconditions": [{"id": "p2", "correct": "met" | "not_met"}],
   "roles": {"<role id>": {"rating": "useful" | "wrong" | "missed_something", "comment": "..."}},
   "comment": "..."}
"""

from __future__ import annotations

from .store import MAX_TEXT, ReviewError

OUTCOMES = ("Track", "Track*", "Attend", "Act")
VEX_STATUSES = ("affected", "not_affected", "fixed", "under_investigation")
RATINGS = ("useful", "wrong", "missed_something")
ROLES = ("vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "soc_lead", "detection_engineer", "incident_responder", "comms_internal", "comms_external")


def validate_grade(g: object) -> dict:
    """The normalised grade, or ReviewError. Unknown keys are refused, so a typo is not silently lost."""
    if not isinstance(g, dict):
        raise ReviewError("a grade must be an object")
    extra = set(g) - {"decision", "correct_outcome", "correct_vex", "wrong_preconditions", "roles", "comment"}
    if extra:
        raise ReviewError(f"unknown grade fields: {', '.join(sorted(extra))}")
    if g.get("decision") not in ("agree", "disagree"):
        raise ReviewError("decision must be agree or disagree")
    outcome = g.get("correct_outcome") or ""
    if outcome and outcome not in OUTCOMES:
        raise ReviewError(f"correct_outcome must be one of {', '.join(OUTCOMES)}")
    vex = g.get("correct_vex") or {}
    if not isinstance(vex, dict) or any(not isinstance(k, str) or v not in VEX_STATUSES for k, v in vex.items()) or len(vex) > 40:
        raise ReviewError(f"correct_vex maps asset ids to one of {', '.join(VEX_STATUSES)}")
    wrong = g.get("wrong_preconditions") or []
    if not isinstance(wrong, list) or len(wrong) > 20 or any(not isinstance(w, dict) or not isinstance(w.get("id"), str) or w.get("correct") not in ("met", "not_met") for w in wrong):
        raise ReviewError("wrong_preconditions is a list of {id, correct: met or not_met}")
    roles = g.get("roles") or {}
    if not isinstance(roles, dict):
        raise ReviewError("roles must be an object")
    out_roles = {}
    for role, r in roles.items():
        if role not in ROLES or not isinstance(r, dict) or r.get("rating") not in RATINGS:
            raise ReviewError(f"roles.{role}: needs a rating of {', '.join(RATINGS)}")
        out_roles[role] = {"rating": r["rating"], "comment": _text(r.get("comment"))}
    if g["decision"] == "disagree" and not (outcome or vex or wrong):
        raise ReviewError("when you disagree, say what was right: the correct outcome, the correct VEX status or the wrong preconditions")
    return {"decision": g["decision"], "correct_outcome": outcome, "correct_vex": dict(vex), "wrong_preconditions": [{"id": w["id"], "correct": w["correct"]} for w in wrong],
            "roles": out_roles, "comment": _text(g.get("comment"))}


def _text(v) -> str:
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > MAX_TEXT:
        raise ReviewError(f"text fields must be strings of at most {MAX_TEXT} characters")
    return v.strip()


def check_against_case(grade: dict, case: dict) -> None:
    """The ids in a grade must exist in the case it grades."""
    ids = {c["id"] for c in (case.get("preconditions") or {}).get("checked", [])}
    assets = set((case.get("decision") or {}).get("assets") or {})
    bad = [w["id"] for w in grade["wrong_preconditions"] if w["id"] not in ids]
    if bad:
        raise ReviewError(f"no such precondition in this case: {', '.join(bad)}")
    bad = [a for a in grade["correct_vex"] if a not in assets]
    if bad:
        raise ReviewError(f"no such asset in this case: {', '.join(bad)}")
    usable = {r for r, d in (case.get("roles") or {}).items() if not d.get("skipped") and d.get("tasks")}
    bad = [r for r in grade["roles"] if r not in usable]
    if bad:
        raise ReviewError(f"no output from these roles in this case: {', '.join(bad)}")
    if grade["decision"] == "agree" and grade["correct_outcome"] not in ("", (case.get("decision") or {}).get("outcome")):
        raise ReviewError("you agree with the decision but name a different correct outcome")
