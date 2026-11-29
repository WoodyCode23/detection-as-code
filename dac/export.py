"""Export rules as Microsoft Sentinel scheduled analytics rules (ARM templates).

python -m dac export  writes, under build/sentinel/:
  <rule-folder-name>.json   one deployable template per rule
  all-rules.json            every rule in a single deployment template

Both take one parameter, workspaceName (the Log Analytics workspace with
Sentinel enabled). Output is deterministic: same rules in, same bytes out.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import vocab
from .rules import REPO_ROOT, Rule

# Newest SecurityInsights API version that has the `subTechniques` property.
# No GA (stable) version has it yet (checked against the Azure REST API specs:
# stable 2025-09-01 does not, 2025-10-01-preview does), so the default is a
# preview. Pass --api-version with a GA version to fold sub-techniques into
# `techniques` instead (see GA_VERSIONS).
API_VERSION = "2025-10-01-preview"
GA_VERSIONS = {"2023-11-01", "2024-03-01", "2024-09-01", "2025-03-01", "2025-06-01", "2025-09-01"}

RESOURCE_TYPE = "Microsoft.OperationalInsights/workspaces/providers/alertRules"
TEMPLATE_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
DEFAULT_OUT = REPO_ROOT / "build" / "sentinel"


def split_techniques(techniques: list[str]) -> tuple[list[str], list[str]]:
    """T1003.001 -> parent T1003 in techniques, T1003.001 in subTechniques.

    A parent listed on its own (T1003) is kept. Both lists are de-duplicated
    and sorted so the output does not depend on the order in rule.yaml.
    """
    parents: set[str] = set()
    subs: set[str] = set()
    for t in techniques:
        parents.add(t.split(".")[0])
        if "." in t:
            subs.add(t)
    return sorted(parents), sorted(subs)


def _arm_text(value: str) -> str:
    """ARM treats a string starting with '[' as an expression; '[[' escapes it."""
    return "[" + value if value.startswith("[") else value


def _entity_mappings(rule: Rule) -> list[dict]:
    return [
        {
            "entityType": m["entity_type"],
            "fieldMappings": [
                {"identifier": f["identifier"], "columnName": f["column"]} for f in m["field_mappings"]
            ],
        }
        for m in rule.data["entity_mappings"]
    ]


def sentinel_mapping(rule: Rule) -> tuple[list[str], list[str]]:
    """(tactics, techniques) to send to Sentinel: mitre.sentinel when present, otherwise mitre itself.

    Sentinel does not accept the ATT&CK 20 tactics (Stealth, DefenseImpairment) yet, so a rule that uses them
    must carry a mitre.sentinel block with the legacy mapping.
    """
    mitre = rule.data["mitre"]
    block = mitre.get("sentinel") or mitre
    tactics = list(block["tactics"])
    unsupported = [t for t in tactics if t not in vocab.SENTINEL_TACTICS]
    if unsupported:
        raise ValueError(
            f"{rule.rel_path}: tactics {unsupported} are not Sentinel tactic names; add a mitre.sentinel block"
        )
    return tactics, list(block["techniques"])


def rule_resource(rule: Rule, api_version: str = API_VERSION) -> dict:
    d = rule.data
    sched = d["schedule"]
    sentinel_tactics, sentinel_techniques = sentinel_mapping(rule)
    techniques, sub_techniques = split_techniques(sentinel_techniques)
    properties = {
        "displayName": _arm_text(d["name"]),
        "description": _arm_text(d["description"].strip()),
        "severity": d["severity"],
        "enabled": d["status"] != "deprecated",
        "query": _arm_text(d["query"].rstrip("\n")),
        "queryFrequency": sched["query_frequency"],
        "queryPeriod": sched["query_period"],
        "triggerOperator": sched["trigger_operator"],
        "triggerThreshold": sched["trigger_threshold"],
        "tactics": sentinel_tactics,
        "techniques": techniques,
        "entityMappings": _entity_mappings(rule),
        "incidentConfiguration": {
            "createIncident": True,
            "groupingConfiguration": {
                "enabled": True,
                "matchingMethod": "AllEntities",
                "lookbackDuration": "PT5H",
                "reopenClosedIncident": False,
            },
        },
        "suppressionEnabled": False,
        "suppressionDuration": "PT5H",
    }
    if api_version in GA_VERSIONS:
        # GA schemas have no subTechniques property; keep the specific ids visible.
        properties["techniques"] = sorted(set(techniques) | set(sub_techniques))
    else:
        properties["subTechniques"] = sub_techniques
    return {
        "type": RESOURCE_TYPE,
        "apiVersion": api_version,
        "name": f"[format('{{0}}/Microsoft.SecurityInsights/{{1}}', parameters('workspaceName'), '{d['id']}')]",
        "kind": "Scheduled",
        "properties": properties,
    }


def template(resources: list[dict]) -> dict:
    return {
        "$schema": TEMPLATE_SCHEMA,
        "contentVersion": "1.0.0.0",
        "parameters": {
            "workspaceName": {
                "type": "string",
                "metadata": {"description": "Name of the Log Analytics workspace that has Microsoft Sentinel enabled."},
            }
        },
        "resources": resources,
    }


def _dump(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def export_rules(rules: list[Rule], out_dir: Path = DEFAULT_OUT, api_version: str = API_VERSION) -> list[Path]:
    """Write per-rule templates and all-rules.json; returns the paths written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rules, key=lambda r: (r.folder.name, r.id))
    names = [r.folder.name for r in ordered]
    if len(set(names)) != len(names):
        raise ValueError("rule folder names must be unique to export one file per rule")
    ids = [r.id for r in ordered]
    if len(set(ids)) != len(ids):
        raise ValueError("rule ids must be unique")
    written: list[Path] = []
    resources = []
    for rule in ordered:
        res = rule_resource(rule, api_version)
        resources.append(res)
        path = out_dir / f"{rule.folder.name}.json"
        path.write_bytes(_dump(template([res])))
        written.append(path)
    combined = out_dir / "all-rules.json"
    combined.write_bytes(_dump(template(resources)))
    written.append(combined)
    return written
