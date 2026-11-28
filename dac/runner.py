"""Run every rule against its samples on a Kusto engine and grade the result."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from xml.sax.saxutils import escape

from .engine import KustoEngine, KustoError
from .kql import SampleError, build_test_query
from .rules import Rule, RuleTest, load_sample, load_table_schemas


@dataclass
class TestResult:
    rule: Rule
    test: RuleTest
    passed: bool
    rows: int
    message: str
    seconds: float


def grade(test: RuleTest, rows: int) -> tuple[bool, str]:
    if test.kind == "true_positive":
        if rows >= test.min_rows:
            return True, f"fired ({rows} row{'s' if rows != 1 else ''})"
        return False, f"did not fire on its true-positive sample (got {rows} rows, need {test.min_rows})"
    if test.kind == "benign":
        if rows == 0:
            return True, "quiet on benign sample"
        return False, f"fired on its benign sample ({rows} rows): false positive"
    # known_gap
    if rows == 0:
        return True, "still misses this (documented gap)"
    return False, (
        f"now fires on a documented known gap ({rows} rows). If that is intended, "
        "change the test kind to true_positive and update the rule's notes"
    )


def run_one(engine: KustoEngine, rule: Rule, test: RuleTest, schemas) -> TestResult:
    start = time.monotonic()
    try:
        csl = build_test_query(rule.query, rule.tables, schemas, load_sample(test.sample_path))
        result = engine.query(csl)
    except (SampleError, KustoError, OSError, ValueError) as exc:
        return TestResult(rule, test, False, 0, f"error: {exc}", time.monotonic() - start)

    passed, message = grade(test, len(result.rows))

    # Entity mappings must point at columns the query actually outputs,
    # or Sentinel silently drops the entity.
    mapped = {fm["column"] for em in rule.data.get("entity_mappings", []) for fm in em["field_mappings"]}
    missing = sorted(mapped - set(result.columns))
    if missing:
        passed = False
        message += f"; entity mapping columns not in output: {', '.join(missing)}"
    return TestResult(rule, test, passed, len(result.rows), message, time.monotonic() - start)


def run_all(engine: KustoEngine, rules: list[Rule], workers: int = 4) -> list[TestResult]:
    schemas = load_table_schemas()
    jobs = [(rule, test) for rule in rules for test in rule.tests]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda job: run_one(engine, job[0], job[1], schemas), jobs))


def summary_markdown(results: list[TestResult]) -> str:
    passed = sum(r.passed for r in results)
    lines = [
        f"### Detection tests: {passed}/{len(results)} passed",
        "",
        "| | Rule | Test | Kind | Rows | Result |",
        "|---|---|---|---|---:|---|",
    ]
    for r in results:
        icon = "PASS" if r.passed else "**FAIL**"
        lines.append(f"| {icon} | {r.rule.name} | {r.test.name} | {r.test.kind} | {r.rows} | {r.message} |")
    return "\n".join(lines) + "\n"


def junit_xml(results: list[TestResult]) -> str:
    failures = sum(not r.passed for r in results)
    total = sum(r.seconds for r in results)
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuite name="detections" tests="{len(results)}" failures="{failures}" time="{total:.3f}">',
    ]
    for r in results:
        attrs = f'classname="{escape(r.rule.rel_path)}" name="{escape(r.test.kind + ": " + r.test.name, {chr(34): "&quot;"})}" time="{r.seconds:.3f}"'
        if r.passed:
            out.append(f"  <testcase {attrs}/>")
        else:
            out.append(f'  <testcase {attrs}><failure message="{escape(r.message, {chr(34): "&quot;"})}"/></testcase>')
    out.append("</testsuite>")
    return "\n".join(out) + "\n"
