"""The golden set and `python -m soc eval`.

Freeze: every graded case becomes a golden case: its facts pack plus the labels the owner's grade implies (the right SSVC
outcome, the right VEX status per asset, the right status of each precondition kind). Eval reruns the whole team on the
frozen facts (no network) and scores three things: SSVC agreement, precondition accuracy and VEX agreement.

Prompt adoption: a candidate prompt version is adopted only when its scores are at least the baseline's on every metric
that has labels. The example bank leaves the case under test out, so a case never sees its own grade."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import yaml

from reviews import cases as case_files
from reviews.store import ReviewStore

from . import roles as roles_mod

METRICS = ("ssvc_agreement", "precondition_accuracy", "vex_agreement")


def labels_for(case: dict, grade: dict) -> dict:
    """What the owner's grade says the right answers were."""
    dec = case["decision"]
    outcome = grade["correct_outcome"] or (dec["outcome"] if grade["decision"] == "agree" else "")
    vex_now = {s["products"][0]["@id"].split("asset=")[-1]: s["status"] for s in case["openvex"].get("statements", [])}
    asset_of = {r["asset"]: r["asset"] for r in case["facts"].get("affected_assets", [])}
    vex: dict[str, str] = {}
    for a in asset_of:
        key = a.lower()
        if a in grade["correct_vex"]:
            vex[a] = grade["correct_vex"][a]
        elif grade["decision"] == "agree" and key in vex_now:
            vex[a] = vex_now[key]
    wrong = {w["id"]: w["correct"] for w in grade["wrong_preconditions"]}
    pre = []
    for c in (case["preconditions"] or {}).get("checked", []):
        if c["id"] in wrong:
            pre.append({"kind": c["kind"], "status": wrong[c["id"]]})
        elif c["status"] in ("met", "not_met") and grade["decision"] == "agree":
            pre.append({"kind": c["kind"], "status": c["status"]})
    return {"outcome": outcome, "vex": vex, "preconditions": pre}


def freeze(cases_dir: Path, store: ReviewStore, golden_dir: Path, now: str) -> list[str]:
    golden_dir.mkdir(parents=True, exist_ok=True)
    written = []
    state = store.state()
    for c in case_files.list_cases(cases_dir):
        st = state.get(c["id"])
        if not st or not st["grade"]:
            continue
        case = case_files.load_case(cases_dir, c["id"])
        doc = {"case_id": c["id"], "frozen": now, "facts": case["facts"], "expected": labels_for(case, st["grade"])}
        (golden_dir / f"{c['id']}.json").write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
        written.append(c["id"])
    return written


def load_golden(golden_dir: Path) -> list[dict]:
    if not golden_dir.is_dir():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(golden_dir.glob("case-*.json"))]


def score_case(g: dict, result: dict) -> dict:
    exp, dec = g["expected"], result["decision"] or {}
    got_vex = {s["products"][0]["@id"].split("asset=")[-1]: s["status"] for s in (result["openvex"] or {}).get("statements", [])}
    out: dict = {"case_id": g["case_id"]}
    out["ssvc"] = None if not exp["outcome"] else {"expected": exp["outcome"], "got": dec.get("outcome", ""), "ok": dec.get("outcome") == exp["outcome"]}
    pre = []
    for e in exp["preconditions"]:
        have = {c["status"] for c in result["checked"] if c["kind"] == e["kind"]}
        pre.append({"kind": e["kind"], "expected": e["status"], "got": sorted(have), "ok": e["status"] in have})
    out["preconditions"] = pre
    out["vex"] = [{"asset": a, "expected": s, "got": got_vex.get(a.lower(), ""), "ok": got_vex.get(a.lower()) == s} for a, s in exp["vex"].items()]
    return out


def aggregate(scores: list[dict]) -> dict:
    def rate(items):
        return round(sum(1 for i in items if i["ok"]) / len(items), 4) if items else None
    return {"ssvc_agreement": rate([s["ssvc"] for s in scores if s["ssvc"]]),
            "precondition_accuracy": rate([p for s in scores for p in s["preconditions"]]),
            "vex_agreement": rate([v for s in scores for v in s["vex"]]),
            "cases": len(scores), "labels": {"ssvc": sum(1 for s in scores if s["ssvc"]), "preconditions": sum(len(s["preconditions"]) for s in scores), "vex": sum(len(s["vex"]) for s in scores)}}


def run_eval(golden: list[dict], make_runner: Callable[[str, dict], object], versions: dict[str, str]) -> dict:
    """make_runner(case_id, versions) -> a CaseRunner whose output goes to a scratch directory."""
    scores, errors = [], []
    for g in golden:
        try:
            result = make_runner(g["case_id"], versions).run(g["facts"])
        except Exception as exc:  # a case that cannot run scores as failed, it does not stop the evaluation
            errors.append({"case_id": g["case_id"], "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        if result["decision"] is None:
            errors.append({"case_id": g["case_id"], "error": "the case failed: " + result["meta"]["note"][:200]})
            continue
        scores.append(score_case(g, result))
    return {"versions": dict(versions), "scores": aggregate(scores), "cases": scores, "errors": errors}


def regressions(base: dict, cand: dict) -> list[str]:
    out = []
    for m in METRICS:
        b, c = base[m], cand[m]
        if b is not None and (c is None or c < b):
            out.append(f"{m}: {b} -> {c}")
    return out


def compare_and_adopt(golden: list[dict], make_runner, baseline: dict[str, str], candidate: dict[str, str], adopt: bool, adopted_path: Path | None = None) -> dict:
    """Run baseline and candidate on the golden set. Adopt the candidate only when nothing regresses."""
    base = run_eval(golden, make_runner, baseline)
    merged = {**baseline, **candidate}
    cand = run_eval(golden, make_runner, merged)
    bad = regressions(base["scores"], cand["scores"])
    errs = []
    if not golden:
        errs.append("the golden set is empty: grade some cases and run `python -m soc eval --freeze` first")
    if len(cand["errors"]) > len(base["errors"]):
        errs.append("the candidate failed on more cases than the baseline")
    ok = not bad and not errs
    adopted = False
    if adopt and ok:
        p = adopted_path or roles_mod.ADOPTED_PATH
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {}
        doc = doc or {}
        doc["adopted"] = {**(doc.get("adopted") or {}), **candidate}
        p.write_text("# The prompt version each role runs. Changed by `python -m soc eval --adopt` only when the evaluation does not regress.\n" + yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")
        adopted = True
    return {"baseline": base, "candidate": cand, "regressions": bad, "problems": errs, "adoptable": ok, "adopted": adopted}
