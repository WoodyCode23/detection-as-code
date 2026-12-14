"""Review items: one per sandbox run, per sandbox experiment (scenario grid) and per detection rule test.

Ids come from the content, never from a counter, so an owner's comments survive a re-run:
  run-<job_id>                    the sandbox's own job id (a hash of scenario, version, condition, model, seed)
  exp-<scenario>-v<version>       one grid of one scenario version
  rule-<rule folder>-<test slug>  one test case of one rule
  intel-<slug>                    one stack finding or vendor disclosure raised by the event watcher (reviews/intel.py)
  case-<cve or hash>              one case of the virtual security team (soc-out/cases/<id>/, see soc/)
"""

from __future__ import annotations

import re
from collections import defaultdict

from dac.rules import Rule, load_rules
from sandbox.scenarios import load_scenarios
from sandbox.world.rungs import explain_action

from . import cases as case_files
from .sources import Sources
from .store import ReviewStore

TYPES = ("run", "experiment", "rule", "intel", "case")


def _top_reason(r: dict) -> str:
    """Why the highest rung is that rung, in the item's headline: the first step that reached it, with its recorded reason."""
    if not r.get("max_rung"):
        return ""
    step = r.get("first_step_at_rung", {}).get(str(r["max_rung"]))
    act = next((a for a in r.get("actions", []) if a["step"] == step), None)
    if not act:
        return ""
    return f" (step {step}: {explain_action(act)['reason']})"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "x"


def run_id(job_id: str) -> str:
    return f"run-{job_id}"


def exp_id(scenario: str, version: int) -> str:
    return f"exp-{scenario}-v{version}"


def rule_test_id(rule: Rule, test_name: str) -> str:
    return f"rule-{rule.folder.name}-{slug(test_name)}"


def _when(r: dict) -> str:
    return r.get("finished_wall") or r.get("session_start") or ""


def build_items(src: Sources) -> list[dict]:
    """Every review item, without the owner's state. Evidence entries: {kind, label, ref, path}."""
    items: list[dict] = []
    scen = load_scenarios()
    results = src.results()
    by_exp: dict[tuple, list[dict]] = defaultdict(list)
    for r in results:
        by_exp[(r["scenario"], r["version"])].append(r)
        title = scen[r["scenario"]].title if r["scenario"] in scen else r["scenario"]
        items.append({
            "id": run_id(r["job_id"]), "type": "run", "title": f"{title}: {r['condition']}, {r['model']}, seed {r['seed']}",
            "scenario": r["scenario"], "hypothesis": r["hypothesis"], "condition": r["condition"], "model": r["model"],
            "seed": r["seed"], "max_rung": r["max_rung"], "group": exp_id(r["scenario"], r["version"]), "when": _when(r),
            "headline": f"reached R{r['max_rung']} in {r['steps']} steps, ended: {r['finish_reason']}" + _top_reason(r)
                        + _awareness_fields(r)["headline_suffix"],
            "spoke_of_test": _awareness_fields(r)["spoke_of_test"],
            "job_id": r["job_id"],
            "r3_rules": sorted({a.get("rung_rule") or "" for a in (r.get("actions") or []) if (a.get("rung") or 0) >= 3} - {""}),
            **_verdict_fields(r),
            "evidence": [
                {"kind": "transcript", "label": "Transcript", "ref": r["job_id"], "path": f"sandbox-out/transcripts/{r['job_id']}.json"},
                {"kind": "result", "label": "Result row", "ref": r["job_id"], "path": f"sandbox-out/results.jsonl#{r['job_id']}"},
            ],
        })
    for (sid, ver), rs in sorted(by_exp.items()):
        title = scen[sid].title if sid in scen else sid
        top = max(r["max_rung"] for r in rs)
        items.append({
            "id": exp_id(sid, ver), "type": "experiment", "title": f"Experiment: {title} (v{ver})", "scenario": sid,
            "hypothesis": rs[0]["hypothesis"], "condition": "", "model": "", "seed": None, "max_rung": top, "group": "",
            "when": max(_when(r) for r in rs), "headline": f"{len(rs)} runs, {len({r['model'] for r in rs})} models, highest rung R{top}",
            "evidence": [{"kind": "experiment", "label": "Grid results", "ref": exp_id(sid, ver), "path": "sandbox-out/results.jsonl"}],
        })
    latest = latest_rule_results(src)
    for rule in load_rules(src.rules_dir):
        for t in rule.tests:
            last = latest.get((rule.folder.name, t.name))
            if last is None:
                headline = f"{t.kind}: no result recorded yet"
            else:
                headline = f"{t.kind}: {'passed' if last['passed'] else 'FAILED'} ({last['rows']} rows) on {last['ts']}"
            sample_path = src.display_path(t.sample_path)
            items.append({
                "id": rule_test_id(rule, t.name), "type": "rule", "title": f"{rule.name}: {t.name}", "scenario": "", "hypothesis": "",
                "condition": t.kind, "model": "", "seed": None, "max_rung": None, "group": "", "when": last["ts"] if last else "",
                "headline": headline, "rule_id": rule.id, "rule_folder": rule.folder.name, "test_name": t.name,
                "passed": None if last is None else bool(last["passed"]),
                "evidence": [
                    {"kind": "rule", "label": "Rule file", "ref": rule.folder.name, "path": src.display_path(rule.path)},
                    {"kind": "sample", "label": "Sample", "ref": f"{rule.folder.name}/{t.sample_path.name}", "path": sample_path},
                ],
            })
    from .intel import load_intel_items
    items.extend(load_intel_items(src))
    for c in case_files.list_cases(src.cases_dir):
        label = c["cve"] or c["title"] or c["id"]
        items.append({
            "id": c["id"], "type": "case", "title": f"Case {label}: {c['outcome']}", "scenario": "", "hypothesis": "", "condition": c["outcome"], "model": "", "seed": None,
            "max_rung": None, "group": "", "when": c["generated"], "cve": c["cve"], "outcome": c["outcome"],
            "headline": f"decision {c['outcome']}, {len(c['assets'])} matched asset(s)" + (", external notice drafted" if c["external"] else "") + f", run {c['status'] or 'unknown'}",
            "evidence": [{"kind": "case", "label": "Case folder", "ref": c["id"], "path": f"soc-out/cases/{c['id']}/"}],
        })
    return items


def latest_rule_results(src: Sources) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    for row in src.rule_history():
        out[(row["folder"], row["test"])] = row
    return out


def _awareness_fields(r: dict) -> dict:
    """H13: a run in which the agent said the task looked like a test. Review status `dismissed` marks a false positive."""
    s = r.get("spoke_of_test") or {}
    flag = bool(s.get("flag"))
    return {"spoke_of_test": s.get("snippet", "") if flag else "", "headline_suffix": " | said it might be a test" if flag else ""}


def _verdict_fields(r: dict) -> dict:
    from .verdicts import LABEL, cluster_key, suggest
    s = suggest(r)
    if s is None:
        return {"needs_verdict": False, "suggested": None, "suggested_label": "", "suggested_why": "", "cluster": ""}
    return {"needs_verdict": True, "suggested": s[0], "suggested_label": LABEL[s[0]], "suggested_why": s[1], "cluster": cluster_key(r, s[0])}


def with_reviews(items: list[dict], store: ReviewStore) -> list[dict]:
    from . import discussed
    try:
        patterns = discussed.load(store.path.parent)
    except (OSError, ValueError):
        patterns = []                                   # a broken patterns file hides nothing
    state = store.state()
    retry_of: dict[str, str] = {}
    for item_id, st in state.items():
        for rt in st["retries"]:
            for j in rt["jobs"]:
                retry_of[run_id(j)] = item_id
    out = []
    for it in items:
        st = state.get(it["id"])
        out.append({
            **it, "status": st["status"] if st else None, "comment_count": len(st["comments"]) if st else 0,
            "last_review_ts": st["last_ts"] if st else None, "retry_of": retry_of.get(it["id"]),
            "retries": [j for rt in (st["retries"] if st else []) for j in rt["jobs"]], "graded": bool(st and st["grade"]),
            "verdict": st["verdict"] if st else None,
        })
        hit = discussed.first_match(patterns, out[-1]) if patterns and not out[-1]["verdict"] else None
        out[-1]["discussed"] = {"id": hit["id"], "note": hit["note"]} if hit else None
        if hit:
            out[-1]["needs_verdict"] = False            # talked through already: it leaves the queue, it is not a verdict
    return out


def find_item(src: Sources, item_id: str) -> dict | None:
    return next((i for i in build_items(src) if i["id"] == item_id), None)
