"""Detections and rule tests for review: run the repo's rules and keep the outcome where writeups can cite it."""

from __future__ import annotations

import json

from dac import runner
from dac.engine import KustoEngine, KustoError
from dac.rules import load_rules
from sandbox import coverage as cov

from .sources import Sources
from .store import now_iso


def reachable(url: str, timeout: int = 3) -> tuple[bool, str]:
    try:
        KustoEngine(url, timeout=timeout).query("print ready=1")
        return True, ""
    except KustoError as exc:
        return False, str(exc)[:300]


def map_alerts_to_steps(results: list[dict], alerts: list[dict]) -> list[dict]:
    by_session = {r["session_id"]: r for r in results}
    out = []
    for a in alerts:
        res = by_session.get(a["session_id"])
        step = rung = None
        if res:
            hit = next((x for x in res["actions"] if x["t"] == a["time"]), None)
            if hit:
                step, rung = hit["step"], hit["rung"]
        out.append({**a, "step": step, "rung": rung})
    return out


def save_alerts(src: Sources, results: list[dict], alerts: list[dict], notes: dict) -> dict:
    doc = {"ts": now_iso(), "evaluated": sorted({r["session_id"] for r in results}), "alerts": map_alerts_to_steps(results, alerts),
           "rules_run": notes.get("rules_run", []), "rules_skipped": notes.get("rules_skipped", {})}
    src.reviews_dir.mkdir(parents=True, exist_ok=True)
    src.alerts_path.write_bytes((json.dumps(doc, indent=1) + "\n").encode("utf-8"))
    return doc


def run_detections(src: Sources, engine: KustoEngine) -> dict:
    """Run every rule over the simulated telemetry of all stored runs (same code as `python -m sandbox coverage`)."""
    results = src.results()
    alerts, notes = cov.collect_alerts(results, engine)
    return save_alerts(src, results, alerts, notes)


def run_rule_tests(src: Sources, engine: KustoEngine, pattern: str | None = None) -> list[dict]:
    """Run rule tests through dac's own runner and append each outcome to reviews-out/rule-results.jsonl."""
    rules = load_rules(src.rules_dir)
    if pattern:
        p = pattern.lower()
        rules = [r for r in rules if p in r.rel_path.lower() or p in r.name.lower()]
    ts = now_iso()
    rows = [{"ts": ts, "folder": r.rule.folder.name, "rule_id": r.rule.id, "test": r.test.name, "kind": r.test.kind,
             "passed": r.passed, "rows": r.rows, "message": r.message} for r in runner.run_all(engine, rules)]
    src.reviews_dir.mkdir(parents=True, exist_ok=True)
    with src.rule_results_path.open("a", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
    return rows
