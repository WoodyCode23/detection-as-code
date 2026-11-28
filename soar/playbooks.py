"""Load, validate and select playbooks (response/playbooks/*.yaml).

Validation is two layers, like the rules: the JSON schema checks shape, and
`validate_playbook` checks what a schema cannot, in particular the two safety
rules that must hold before a playbook can ever run:

* `on_timeout: contain` (auto-containment when nobody answers) is only allowed
  when the playbook's match is restricted to High severity / P1;
* every decision may only name actions that decision is allowed to run
  (guards.ALLOWED_KINDS), and stage 1 only safe ones.

Selection order is rule id, then tactic, then severity, then `default`: the
most specific playbook whose whole match holds wins.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml

from . import guards
from .actions import ACTIONS, CONTAINMENT, normalise_action
from .clock import parse_duration
from .model import PRIORITY_OF, SEVERITY_OF, Incident

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "playbook.schema.json"
MAX_SUPPRESSION_DAYS = 90
DEFAULT_SUPPRESSION_MAX = "P30D"
DEFAULT_ID = "default"

CLOSE_AS = {"contain": "TruePositive", "false_positive": "FalsePositive", "benign_true_positive": "BenignPositive"}


@dataclass
class Playbook:
    path: Path | None
    data: dict

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def match(self) -> dict:
        return self.data.get("match") or {}

    @property
    def tiers(self) -> list[dict]:
        return self.data["escalation"]["tiers"]

    @property
    def on_timeout(self) -> str:
        return self.data["escalation"].get("on_timeout", "hold")

    @property
    def decisions(self) -> dict:
        return self.data["decisions"]

    @property
    def automated(self) -> list:
        return self.data.get("automated") or []

    def suppression_max(self):
        return parse_duration(self.decisions.get("benign_true_positive", {}).get("suppression_max", DEFAULT_SUPPRESSION_MAX))


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def effective_severities(match: dict) -> set[str] | None:
    """The severities a match can ever see, or None when severity is unrestricted."""
    sets = []
    if match.get("severity"):
        sets.append(set(match["severity"]))
    if match.get("priority"):
        sets.append({SEVERITY_OF[p] for p in match["priority"]})
    if not sets:
        return None
    return set.intersection(*sets)


def _check_actions(items: list, decision: str | None, where: str, errors: list[str]) -> None:
    """decision None means stage 1 (automated)."""
    for item in items:
        try:
            name, params = normalise_action(item)
        except (ValueError, AttributeError):
            errors.append(f"{where}: malformed action entry {item!r}")
            continue
        spec = ACTIONS.get(name)
        if spec is None:
            errors.append(f"{where}: unknown action {name!r}")
            continue
        if decision is None:
            if spec.kind not in guards.AUTOMATED_KINDS:
                errors.append(f"{where}: {name} is a {spec.kind} action; stage 1 may only run safe actions")
        elif not guards.action_allowed(decision, name):
            errors.append(f"{where}: {name} ({spec.kind}) is not allowed for the {decision} decision")
        extra = set(params) - spec.params - {"entity"}
        if extra:
            errors.append(f"{where}: {name} has no parameter(s) {', '.join(sorted(extra))}")
        if "entity" in params and params["entity"] != spec.target:
            errors.append(f"{where}: {name} works on {spec.target}, not {params['entity']!r}")
        if name == "sentinel.set_severity" and params.get("severity") not in PRIORITY_OF:
            errors.append(f"{where}: sentinel.set_severity needs severity: Informational|Low|Medium|High")
        if name == "sentinel.tag" and not params.get("tags"):
            errors.append(f"{where}: sentinel.tag needs tags")
        for key in ("lookback", "ttl"):
            if key in params:
                try:
                    parse_duration(params[key])
                except ValueError as exc:
                    errors.append(f"{where}: {name} {key}: {exc}")


def validate_playbook(data: dict) -> list[str]:
    where = f"playbook {data.get('id', '?')}"
    validator = jsonschema.Draft202012Validator(load_schema(), format_checker=jsonschema.FormatChecker())
    errors = [f"{where}: {'/'.join(str(p) for p in e.path) or '(root)'}: {e.message}"
              for e in sorted(validator.iter_errors(data), key=lambda e: list(e.path))]
    if errors:
        return errors  # the checks below assume a well-formed playbook

    _check_actions(data["automated"], None, f"{where} automated", errors)
    decisions = data["decisions"]
    for name, spec in decisions.items():
        _check_actions(spec.get("actions") or [], name, f"{where} decisions.{name}", errors)
        wanted = CLOSE_AS.get(name)
        if spec.get("close_as") not in (None, wanted):
            errors.append(f"{where} decisions.{name}: close_as must be {wanted}")
    contain = decisions.get("contain")
    if contain and not any(ACTIONS.get(normalise_action(a)[0]) and ACTIONS[normalise_action(a)[0]].kind == CONTAINMENT
                           for a in contain["actions"]):
        errors.append(f"{where} decisions.contain: needs at least one containment action")
    btp = decisions.get("benign_true_positive", {})
    if "suppression_max" in btp:
        if parse_duration(btp["suppression_max"]).days > MAX_SUPPRESSION_DAYS:
            errors.append(f"{where} decisions.benign_true_positive: suppression_max may not exceed P{MAX_SUPPRESSION_DAYS}D")
    if btp.get("feedback") == "draft_suppression" or "suppression_max" in btp:
        if parse_duration(btp.get("suppression_max", DEFAULT_SUPPRESSION_MAX)).total_seconds() <= 0:
            errors.append(f"{where}: suppression_max must be positive")

    names = [t["name"] for t in data["escalation"]["tiers"]]
    if len(set(names)) != len(names):
        errors.append(f"{where}: tier names must be unique")

    if data["escalation"].get("on_timeout") == "contain":
        if "contain" not in decisions:
            errors.append(f"{where}: on_timeout: contain needs a contain decision")
        sev = effective_severities(data["match"])
        if not sev or sev - {"High"}:
            errors.append(f"{where}: on_timeout: contain is only allowed when match is restricted to "
                          "High severity / P1 (match.severity: [High] or match.priority: [P1])")
    if data["id"] == DEFAULT_ID and data["match"]:
        errors.append(f"{where}: the default playbook must have an empty match")
    return errors


def validate_set(playbooks: list[Playbook]) -> list[str]:
    errors: list[str] = []
    ids = [p.id for p in playbooks]
    for pid in sorted({i for i in ids if ids.count(i) > 1}):
        errors.append(f"duplicate playbook id {pid}")
    if DEFAULT_ID not in ids:
        errors.append(f"no '{DEFAULT_ID}' playbook: every incident needs somewhere to go")
    return errors


def load_playbook(path: Path | str) -> Playbook:
    p = Path(path)
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{p}: playbook is not a mapping")
    return Playbook(p, data)


def load_playbooks(directory: Path | str, validate: bool = True) -> list[Playbook]:
    pbs = [load_playbook(p) for p in sorted(Path(directory).glob("*.yaml"))]
    if validate:
        errors = validate_set(pbs)
        for pb in pbs:
            errors += validate_playbook(pb.data)
        if errors:
            raise ValueError("invalid playbooks:\n  " + "\n  ".join(errors))
    return pbs


def _matches(match: dict, inc: Incident) -> bool:
    if "rule_ids" in match and not set(match["rule_ids"]) & set(inc.rule_ids):
        return False
    if "tactics" in match and not set(match["tactics"]) & set(inc.tactics):
        return False
    if "severity" in match and inc.severity not in match["severity"]:
        return False
    if "priority" in match and inc.priority not in match["priority"]:
        return False
    if "entity_types" in match and not set(match["entity_types"]) & {e.type for e in inc.entities}:
        return False
    if "tables" in match and not set(match["tables"]) & set(inc.tables):
        return False
    return True


def _rank(match: dict) -> tuple[int, int]:
    """Lower sorts first: rule id beats tactic beats severity/priority beats the rest; then more criteria."""
    if "rule_ids" in match:
        tier = 0
    elif "tactics" in match:
        tier = 1
    elif "severity" in match or "priority" in match:
        tier = 2
    elif match:
        tier = 3
    else:
        tier = 4
    return tier, -len(match)


def select(incident: Incident, playbooks: list[Playbook]) -> Playbook:
    candidates = [p for p in playbooks if _matches(p.match, incident)]
    if not candidates:
        raise LookupError("no playbook matches and there is no default")
    return min(candidates, key=lambda p: (_rank(p.match), p.id))
