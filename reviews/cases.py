"""Read-only access to the virtual security team's case folders (soc-out/cases/<case-id>/).

The reviews package only reads these files; soc/ writes them. A case folder holds facts.json, one JSON per role,
preconditions.json, decision.json, openvex.json, case.json (run metadata), comms/*.md and summary.md."""

from __future__ import annotations

import json
import re
from pathlib import Path

CASE_ID = re.compile(r"^case-[a-z0-9-]{3,60}$")
ROLE_FILES = ("vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "soc_lead", "detection_engineer", "incident_responder",
              "comms_internal", "comms_external")


def _read(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def case_dirs(cases_dir: Path) -> list[Path]:
    if not cases_dir.is_dir():
        return []
    return sorted(p for p in cases_dir.iterdir() if p.is_dir() and CASE_ID.match(p.name) and (p / "decision.json").is_file())


def load_case(cases_dir: Path, case_id: str) -> dict | None:
    """Everything about one case, or None. The id is checked against the folder listing, never joined blindly."""
    if not CASE_ID.match(case_id or ""):
        return None
    d = next((p for p in case_dirs(cases_dir) if p.name == case_id), None)
    if d is None:
        return None
    comms = {}
    cd = d / "comms"
    if cd.is_dir():
        for p in sorted(cd.glob("*.md")):
            comms[p.stem] = p.read_text(encoding="utf-8")
    return {"id": case_id, "facts": _read(d / "facts.json") or {}, "decision": _read(d / "decision.json") or {}, "openvex": _read(d / "openvex.json") or {},
            "preconditions": _read(d / "preconditions.json") or {}, "meta": _read(d / "case.json") or {},
            "roles": {r: doc for r in ROLE_FILES if (doc := _read(d / f"{r}.json")) is not None}, "comms": comms,
            "summary": (d / "summary.md").read_text(encoding="utf-8") if (d / "summary.md").is_file() else ""}


def list_cases(cases_dir: Path) -> list[dict]:
    """Light rows for lists and review items."""
    out = []
    for d in case_dirs(cases_dir):
        dec, meta, facts = _read(d / "decision.json") or {}, _read(d / "case.json") or {}, _read(d / "facts.json") or {}
        out.append({"id": d.name, "cve": dec.get("cve") or facts.get("cve", ""), "kind": facts.get("kind", "cve"), "outcome": dec.get("outcome", ""),
                    "generated": meta.get("finished") or facts.get("generated", ""), "status": meta.get("status", ""),
                    "assets": sorted((dec.get("assets") or {}).keys()), "external": bool((dec.get("external_impact") or {}).get("flag")),
                    "cwe": facts.get("cwe", []), "title": (facts.get("disclosure") or {}).get("title", "")})
    return out
