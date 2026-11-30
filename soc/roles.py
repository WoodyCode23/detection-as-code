"""The eight roles of the virtual security team, their tasks and where their prompt files live."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
ADOPTED_PATH = PROMPTS_DIR / "adopted.yaml"


@dataclass(frozen=True)
class Role:
    id: str
    title: str
    stance: str
    tasks: tuple[str, ...]
    default_model: str  # a key in the config's models map


ROLES: dict[str, Role] = {r.id: r for r in (
    Role("vulnerability_analyst", "Vulnerability analyst", "Risk-forward", ("preconditions", "rebuttal"), "extractor"),
    Role("threat_intel_analyst", "Threat intel analyst", "Evidence-only", ("evidence",), "extractor"),
    Role("cloud_architect", "Cloud architect", "Skeptical, change-averse", ("challenge",), "reasoner"),
    Role("soc_lead", "SOC lead", "Adjudicator", ("decision",), "reasoner"),
    Role("detection_engineer", "Detection engineer", "Coverage", ("coverage",), "extractor"),
    Role("incident_responder", "Incident responder", "Containment", ("response",), "extractor"),
    Role("comms_internal", "Communications (internal)", "Clear, calm", ("notice",), "writer"),
    Role("comms_external", "Communications (external)", "Careful, factual", ("advisory",), "writer"),
)}
ROLE_ORDER = tuple(ROLES)

# The alert-facing role (python -m soc alerts). It is not one of the eight CVE-case roles: it has no place in a case's debate, a
# config need not name a model for it (it falls back to the incident responder's), and the eight-role checks stay as they were.
EXTRA_ROLES: dict[str, Role] = {"alert_triage": Role("alert_triage", "Alert triage analyst", "Classify, then recommend", ("classify",), "incident_responder")}
ALL_ROLES: dict[str, Role] = {**ROLES, **EXTRA_ROLES}


def adopted_versions(path: Path | None = None) -> dict[str, str]:
    p = path or ADOPTED_PATH
    if not p.is_file():
        return {}
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {str(k): str(v) for k, v in (doc.get("adopted") or {}).items()}


def prompt_path(role: str, version: str, directory: Path | None = None) -> Path:
    return (directory or PROMPTS_DIR) / f"{role}.{version}.md"


def available_versions(role: str, directory: Path | None = None) -> list[str]:
    d = directory or PROMPTS_DIR
    found = [m.group(1) for p in d.glob(f"{role}.v*.md") if (m := re.match(rf"^{re.escape(role)}\.(v\d+)\.md$", p.name))]
    return sorted(found, key=lambda v: int(v[1:]))


def load_prompt(role: str, task: str, version: str | None = None, directory: Path | None = None) -> tuple[str, dict]:
    """(text, info). The text is the shared part of the file plus the section `## Task: <task>`. info records the version
    and a hash of the whole file, so a case can say exactly which prompt it ran."""
    if role not in ALL_ROLES:
        raise KeyError(f"no such role: {role}")
    version = version or adopted_versions().get(role) or "v1"
    p = prompt_path(role, version, directory)
    if not p.is_file():
        raise FileNotFoundError(f"missing prompt file {p.name}")
    raw = p.read_text(encoding="utf-8")
    parts = re.split(r"(?m)^## Task: ", raw)
    shared, tasks = parts[0].strip(), {}
    for chunk in parts[1:]:
        name, _, body = chunk.partition("\n")
        tasks[name.strip()] = body.strip()
    if task not in tasks:
        raise KeyError(f"{p.name} has no '## Task: {task}' section")
    text = f"{shared}\n\n## Your task now: {task}\n\n{tasks[task]}"
    return text, {"version": version, "file": p.name, "sha256": hashlib.sha256(raw.encode()).hexdigest()[:16]}
