"""Offline checks. No query engine needed, so this runs first in CI and in a pre-commit."""

from __future__ import annotations

import re
from collections import Counter

import jsonschema

from . import attack_status, vocab
from .kql import SampleError, build_test_query
from .rules import Rule, load_rule_json_schema, load_sample, load_table_schemas

TIME_FILTER = re.compile(r"\b(ago|now)\s*\(", re.IGNORECASE)


def lint_rules(rules: list[Rule]) -> list[str]:
    errors: list[str] = []
    validator = jsonschema.Draft202012Validator(load_rule_json_schema(), format_checker=jsonschema.FormatChecker())
    schemas = load_table_schemas()

    for field in ("id", "name"):
        counts = Counter(r.data.get(field) for r in rules)
        for value, n in counts.items():
            if n > 1:
                errors.append(f"duplicate rule {field} {value!r} used by {n} rules")

    for rule in rules:
        where = rule.rel_path
        schema_errors = sorted(validator.iter_errors(rule.data), key=lambda e: list(e.path))
        for e in schema_errors:
            loc = "/".join(str(p) for p in e.path) or "(root)"
            errors.append(f"{where}: {loc}: {e.message}")
        if schema_errors:
            continue  # the checks below assume a well-formed rule

        query = rule.query
        if TIME_FILTER.search(query):
            errors.append(f"{where}: query uses ago()/now(); let schedule.query_period do the time filtering")
        if query.strip().endswith(";"):
            errors.append(f"{where}: query must end with a tabular expression, not ';'")
        for table in rule.tables:
            if table not in schemas:
                errors.append(f"{where}: no column schema for {table} in schemas/tables/")

        errors.extend(_lint_vocab(rule))
        errors.extend(attack_status.lint_attack_version(rule)[0])

        kinds = Counter(t.kind for t in rule.tests)
        if not kinds["true_positive"]:
            errors.append(f"{where}: needs at least one true_positive test")
        if not kinds["benign"]:
            errors.append(f"{where}: needs at least one benign test")

        for test in rule.tests:
            label = f"{where}: test {test.name!r}"
            if test.kind != "true_positive" and test.min_rows != 1:
                errors.append(f"{label}: min_rows only applies to true_positive tests")
            if not test.sample_path.is_file():
                errors.append(f"{label}: sample {test.sample_path.name} not found")
                continue
            try:
                sample = load_sample(test.sample_path)
            except ValueError as exc:
                errors.append(f"{label}: sample is not valid JSON: {exc}")
                continue
            if not sample.get("provenance"):
                errors.append(f"{label}: sample needs a 'provenance' (synthetic, otrf:..., or lab:...)")
            try:
                build_test_query(query, rule.tables, schemas, sample)
            except SampleError as exc:
                errors.append(f"{label}: {exc}")
    return errors


def lint_warnings(rules: list[Rule]) -> list[str]:
    """Findings that do not fail lint."""
    return [w for r in rules if "mitre" in r.data for w in attack_status.lint_attack_version(r)[1]]


def _lint_vocab(rule: Rule) -> list[str]:
    """Technique, ATLAS and data component ids must exist in the vendored official MITRE lists."""
    where = rule.rel_path
    errors: list[str] = []
    for t in rule.data["mitre"]["techniques"]:
        if vocab.technique_status(t) == "unknown":
            errors.append(f"{where}: mitre.techniques: {t} is not an ATT&CK technique id (schemas/vocab/attack.json)")
    for t in rule.data["mitre"].get("sentinel", {}).get("techniques", []):
        if vocab.technique_status(t) == "unknown":
            errors.append(f"{where}: mitre.sentinel.techniques: {t} is not an ATT&CK technique id (schemas/vocab/attack.json)")
    known_atlas = vocab.atlas_ids()
    for a in rule.data.get("atlas", []):
        if a not in known_atlas:
            errors.append(f"{where}: atlas: {a} is not an ATLAS technique id (schemas/vocab/atlas.json)")
    known_components = vocab.data_component_names()
    for ds in rule.data["data_sources"]:
        for c in ds.get("data_components", []):
            if c not in known_components:
                errors.append(f"{where}: data_sources[{ds['table']}].data_components: {c!r} is not an ATT&CK data component")
    return errors
