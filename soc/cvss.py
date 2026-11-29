"""Parse a CVSS vector into named fields (v2, v3.x and v4.0 base metrics). Pure code."""

from __future__ import annotations

NAMES_V3 = {
    "AV": ("attack_vector", {"N": "network", "A": "adjacent", "L": "local", "P": "physical"}),
    "AC": ("attack_complexity", {"L": "low", "H": "high"}),
    "PR": ("privileges_required", {"N": "none", "L": "low", "H": "high"}),
    "UI": ("user_interaction", {"N": "none", "R": "required", "P": "passive", "A": "active"}),
    "S": ("scope", {"U": "unchanged", "C": "changed"}),
    "C": ("confidentiality", {"N": "none", "L": "low", "H": "high"}),
    "I": ("integrity", {"N": "none", "L": "low", "H": "high"}),
    "A": ("availability", {"N": "none", "L": "low", "H": "high"}),
    "AT": ("attack_requirements", {"N": "none", "P": "present"}),
    "VC": ("vuln_confidentiality", {"N": "none", "L": "low", "H": "high"}),
    "VI": ("vuln_integrity", {"N": "none", "L": "low", "H": "high"}),
    "VA": ("vuln_availability", {"N": "none", "L": "low", "H": "high"}),
}
NAMES_V2 = {
    "AV": ("attack_vector", {"N": "network", "A": "adjacent", "L": "local"}),
    "AC": ("attack_complexity", {"L": "low", "M": "medium", "H": "high"}),
    "Au": ("authentication", {"N": "none", "S": "single", "M": "multiple"}),
    "C": ("confidentiality", {"N": "none", "P": "partial", "C": "complete"}),
    "I": ("integrity", {"N": "none", "P": "partial", "C": "complete"}),
    "A": ("availability", {"N": "none", "P": "partial", "C": "complete"}),
}


def parse_vector(vector: str) -> dict:
    """{version, fields: {name: word}, raw: {abbr: value}} or {} when the vector is not readable."""
    if not isinstance(vector, str) or not vector or len(vector) > 300:
        return {}
    parts = vector.strip().split("/")
    version = "2.0"
    if parts and parts[0].startswith("CVSS:"):
        version = parts[0][5:]
        parts = parts[1:]
    names = NAMES_V2 if version == "2.0" else NAMES_V3
    raw: dict[str, str] = {}
    for p in parts:
        if ":" not in p:
            return {}
        k, v = p.split(":", 1)
        raw[k] = v
    if not raw:
        return {}
    fields: dict[str, str] = {}
    for k, v in raw.items():
        if k in names:
            label, mapping = names[k]
            fields[label] = mapping.get(v, v)
    if not fields:
        return {}
    return {"version": version, "fields": fields, "raw": raw}


def attack_vector(vector: str) -> str:
    return parse_vector(vector).get("fields", {}).get("attack_vector", "unknown")


def privileges(vector: str) -> str:
    f = parse_vector(vector).get("fields", {})
    if "privileges_required" in f:
        return f["privileges_required"]
    return {"none": "none", "single": "low", "multiple": "high"}.get(f.get("authentication", ""), "unknown")


def user_interaction(vector: str) -> str:
    f = parse_vector(vector).get("fields", {})
    ui = f.get("user_interaction")
    if ui is None:
        return "unknown"
    return "none" if ui == "none" else "required"
