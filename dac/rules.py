"""Load rules, their samples and the table schemas from disk."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DETECTIONS_DIR = REPO_ROOT / "detections"
SCHEMAS_DIR = REPO_ROOT / "schemas"

# Expected outcome for each test kind.
EXPECT_MATCH = {"true_positive": True, "benign": False, "known_gap": False}


@dataclass
class RuleTest:
    name: str
    kind: str
    sample_path: Path
    min_rows: int = 1
    notes: str = ""

    @property
    def expect_match(self) -> bool:
        return EXPECT_MATCH[self.kind]


@dataclass
class Rule:
    path: Path  # the rule.yaml file
    data: dict
    tests: list[RuleTest] = field(default_factory=list)

    @property
    def folder(self) -> Path:
        return self.path.parent

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def name(self) -> str:
        return self.data["name"]

    @property
    def query(self) -> str:
        return self.data["query"]

    @property
    def tables(self) -> list[str]:
        return [d["table"] for d in self.data["data_sources"]]

    @property
    def rel_path(self) -> str:
        return self.folder.relative_to(REPO_ROOT).as_posix()


def find_rule_files(root: Path = DETECTIONS_DIR) -> list[Path]:
    return sorted(root.rglob("rule.yaml"))


def load_rule(path: Path) -> Rule:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: rule file is not a mapping")
    # YAML turns 2026-11-27 into a date object; the schema wants the string.
    for key in ("created", "modified"):
        if isinstance(data.get(key), (date, datetime)):
            data[key] = data[key].isoformat()
    rule = Rule(path=path, data=data)
    for t in data.get("tests") or []:
        rule.tests.append(
            RuleTest(
                name=t.get("name", "?"),
                kind=t.get("kind", "?"),
                sample_path=path.parent / t.get("sample", ""),
                min_rows=t.get("min_rows", 1),
                notes=t.get("notes", ""),
            )
        )
    return rule


def load_rules(root: Path = DETECTIONS_DIR) -> list[Rule]:
    return [load_rule(p) for p in find_rule_files(root)]


def load_sample(path: Path) -> dict:
    """A sample is {"description", "provenance", "tables": {TableName: [row, ...]}}."""
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def load_table_schemas(root: Path = SCHEMAS_DIR / "tables") -> dict[str, dict[str, str]]:
    schemas: dict[str, dict[str, str]] = {}
    for p in sorted(root.glob("*.yaml")):
        with p.open(encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        schemas[doc["table"]] = dict(doc["columns"])
    return schemas


def load_rule_json_schema() -> dict:
    with (SCHEMAS_DIR / "rule.schema.json").open(encoding="utf-8") as fh:
        return json.load(fh)
