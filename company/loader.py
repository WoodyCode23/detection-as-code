"""Load and validate the company profile.

validate_profile() reports every problem at once (schema errors first, then cross-reference errors), so a typo in a
long file is one fix. The loader never reads anything but the profile file and its schema.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml

from intel import model as intel_model

HERE = Path(__file__).resolve().parent
PROFILE_PATH = HERE / "profile.yaml"
SCHEMA_PATH = HERE / "schema.json"
OUTCOMES = ("Track", "Track*", "Attend", "Act")
SERVICE_CONTROLS = ("edr", "waf", "mfa", "segmentation", "egress_filtering", "logging")


class CompanyError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def profile_problems(data: object) -> list[str]:
    """Every problem with a profile document: schema first, then references between sections."""
    if not isinstance(data, dict):
        return ["the profile must be a mapping"]
    validator = jsonschema.Draft202012Validator(_schema())
    problems = [f"{'/'.join(str(p) for p in e.absolute_path) or '(top)'}: {e.message}" for e in sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))]
    if problems:
        return problems
    zones = {z["id"] for z in data["zones"]}
    teams = {t["id"] for t in data["teams"]}
    people = {p["id"] for p in data["people"]}
    assets = {a["id"] for a in data["assets"]}
    for required in ("internet", "internet_edge", "dmz", "corporate", "production", "management"):
        if required not in zones:
            problems.append(f"zones: missing the {required} zone")
    for label, items in (("zone", data["zones"]), ("team", data["teams"]), ("person", data["people"]), ("asset", data["assets"]), ("control", data["controls"])):
        ids = [i["id"] for i in items]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            problems.append(f"duplicate {label} id {dup}")
    for r in data["reachability"]:
        for end in ("from", "to"):
            if r[end] not in zones:
                problems.append(f"reachability: unknown zone {r[end]}")
    for t in data["teams"]:
        if t["lead"] not in people:
            problems.append(f"team {t['id']}: unknown lead {t['lead']}")
        problems += [f"team {t['id']}: unknown zone {z}" for z in t.get("covers", []) if z not in zones]
    for p in data["people"]:
        if p["team"] not in teams:
            problems.append(f"person {p['id']}: unknown team {p['team']}")
    for w in data["organisation"]["change_windows"]:
        problems += [f"change window {w['name']}: unknown zone {z}" for z in w["applies_to"] if z not in zones]
    for a in data["assets"]:
        if a["zone"] not in zones:
            problems.append(f"asset {a['id']}: unknown zone {a['zone']}")
        if a["owner_team"] not in teams:
            problems.append(f"asset {a['id']}: unknown owner team {a['owner_team']}")
        if a["exposure"] == "internet" and a["zone"] not in ("internet_edge", "dmz"):
            problems.append(f"asset {a['id']}: internet exposure only fits the internet_edge and dmz zones")
    for c in data["controls"]:
        problems += [f"control {c['id']}: unknown asset {x}" for x in c["covers"] if x not in assets]
    try:
        intel_model.parse_stack({"assets": [_intel_asset(a) for a in data["assets"]]})
    except intel_model.ModelError as exc:
        problems += [f"intel stack model: {p}" for p in exc.problems]
    return problems


def _intel_asset(a: dict) -> dict:
    """An asset in the intel stack model's own shape (name, kind, os, exposure, criticality, software)."""
    sw = [{k: s[k] for k in ("vendor", "product", "version", "cpe", "ecosystem", "package") if k in s} for s in a["software"]]
    return {"name": a["id"], "kind": a["kind"], "os": a.get("os", ""), "exposure": a["exposure"], "criticality": a["criticality"], "software": sw}


def validate_profile(data: object) -> None:
    problems = profile_problems(data)
    if problems:
        raise CompanyError(problems)


@dataclass
class Profile:
    data: dict

    @property
    def name(self) -> str:
        return self.data["organisation"]["name"]

    @property
    def organisation(self) -> dict:
        return self.data["organisation"]

    @property
    def assets(self) -> list[dict]:
        return self.data["assets"]

    def asset(self, asset_id: str) -> dict | None:
        return next((a for a in self.assets if a["id"] == asset_id), None)

    def team(self, team_id: str) -> dict | None:
        return next((t for t in self.data["teams"] if t["id"] == team_id), None)

    def person(self, person_id: str) -> dict | None:
        return next((p for p in self.data["people"] if p["id"] == person_id), None)

    def zone_ids(self) -> list[str]:
        return [z["id"] for z in self.data["zones"]]

    def sla_days(self, outcome: str) -> int:
        return self.organisation["patch_sla_days"][outcome]

    def controls_for(self, asset_id: str) -> list[dict]:
        return [c for c in self.data["controls"] if asset_id in c["covers"]]

    def reachable_from(self, source: str, target: str) -> dict:
        """Can `source` zone reach `target` zone, directly or through intermediate zones? Returns {reachable, path, services}.
        The path is the shortest chain of zones; the services are those allowed on its last hop. A zone reaches itself."""
        if source == target:
            return {"reachable": True, "path": [source], "services": ["any"]}
        edges: dict[str, list[dict]] = {}
        for r in self.data["reachability"]:
            edges.setdefault(r["from"], []).append(r)
        seen = {source}
        queue = [(source, [source], [])]
        while queue:
            zone, path, svc = queue.pop(0)
            for r in edges.get(zone, []):
                if r["to"] in seen:
                    continue
                seen.add(r["to"])
                nxt = (r["to"], path + [r["to"]], r["services"])
                if r["to"] == target:
                    return {"reachable": True, "path": nxt[1], "services": nxt[2]}
                queue.append(nxt)
        return {"reachable": False, "path": [], "services": []}

    def direct_services(self, source: str, target: str) -> list[str]:
        out: list[str] = []
        for r in self.data["reachability"]:
            if r["from"] == source and r["to"] == target:
                out += r["services"]
        return out

    def intel_assets(self) -> list[intel_model.Asset]:
        """The assets as the intel stack model (so the intel pipeline can run on the same machines)."""
        return intel_model.parse_stack({"assets": [_intel_asset(a) for a in self.assets]})


def load_profile(path: Path | str | None = None) -> Profile:
    p = Path(path) if path else PROFILE_PATH
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    validate_profile(data)
    return Profile(data)
