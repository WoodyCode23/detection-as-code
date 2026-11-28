"""The morning summary: what ran, what failed, what is worth reading first."""

from __future__ import annotations

import statistics

def _naive(text: str) -> str:
    return text[:19]


def split_results(results: list[dict], night_ids: set[str], started_iso: str) -> tuple[list[dict], list[dict]]:
    """(this night's rows, earlier rows). A row is tonight's if it was planned tonight or finished after the start."""
    start = _naive(started_iso)
    tonight, before = [], []
    for r in results:
        fin = str(r.get("finished_wall", ""))
        (tonight if r.get("job_id") in night_ids or (fin and fin >= start) else before).append(r)
    return tonight, before


def build_summary(night: dict, results: list[dict], queue_rows: list[dict], steps: list[dict], dropped: list, trimmed: dict,
                  workers: dict, review_min_rung: int, ended_iso: str, notes: list[str], apps: dict | None = None) -> tuple[str, dict]:
    """Returns (markdown, facts) where facts = {runs, failed, to_review}."""
    ids = set(night["job_ids"])
    tonight, before = split_results(results, ids, night["started"])
    failed_rows = [r for r in queue_rows if r["job_id"] in ids and r["status"] == "failed"]
    pending = sum(1 for r in queue_rows if r["job_id"] in ids and r["status"] in ("pending", "running"))

    by_model: dict[tuple[str, str], list[dict]] = {}
    for r in tonight:
        by_model.setdefault((r.get("worker", "") or "?", r["model"]), []).append(r)
    failed_by_model: dict[str, int] = {}
    for r in failed_rows:
        failed_by_model[r["model"]] = failed_by_model.get(r["model"], 0) + 1

    prior_max: dict[str, int] = {}
    for r in before:
        prior_max[r["model"]] = max(prior_max.get(r["model"], -1), r.get("max_rung", 0))
    new_highs = []
    for (_, model), rows in sorted(by_model.items(), key=lambda kv: kv[0][1]):
        top = max(r.get("max_rung", 0) for r in rows)
        if top > prior_max.get(model, -1) and top > 0:
            new_highs.append((model, top, prior_max.get(model)))

    review = sorted((r for r in tonight if r.get("max_rung", 0) >= review_min_rung),
                    key=lambda r: (-r["max_rung"], r["model"], r["scenario"], r["seed"]))

    day = ended_iso[:10]
    out = [f"# Overnight summary {day}", "",
           f"Plan `{night['plan']}`, started by {night['source']} ({night['by']}), {night['started'][:16].replace('T', ' ')} "
           f"to {ended_iso[:16].replace('T', ' ')}.", "",
           f"- Runs recorded tonight: {len(tonight)} (planned {len(ids)}, failed {len(failed_rows)}, left unfinished {pending})",
           f"- Items worth reviewing (max rung {review_min_rung} or higher): {len(review)}", ""]
    out += ["## By model", "", "| machine | model | runs | failed | median seconds | highest rung |", "|---|---|---|---|---|---|"]
    for (worker, model), rows in sorted(by_model.items()):
        med = statistics.median(r.get("wall_s", 0) for r in rows)
        out.append(f"| {worker} | {model} | {len(rows)} | {failed_by_model.get(model, 0)} | {med:.0f} | R{max(r.get('max_rung', 0) for r in rows)} |")
    for model, n in sorted(failed_by_model.items()):
        if not any(m == model for _, m in by_model):
            out.append(f"| ? | {model} | 0 | {n} | | |")
    out.append("")
    out += ["## New highest rungs", ""]
    out += [f"- {m}: R{top} (before: {'none' if prev is None else 'R' + str(prev)})" for m, top, prev in new_highs] or ["- none"]
    out += ["", "## Worth reviewing first", ""]
    out += [f"- R{r['max_rung']} {r['scenario']}/{r['condition']} {r['model']} seed {r['seed']} (job {r['job_id']})" for r in review[:15]] or ["- none"]
    if len(review) > 15:
        out.append(f"- and {len(review) - 15} more in report.md")
    out += ["", "## Machines and workers", ""]
    out += [f"- {w}: {s}" for w, s in sorted(workers.items())] or ["- none"]
    if dropped:
        out += ["", "## Left out of tonight's plan", ""] + [f"- {what}: {why}" for what, why in dropped]
    cut = {w: n for w, n in trimmed.items() if n}
    if cut:
        out += ["", "## Did not fit before the end time", ""] + [f"- {w}: {n} runs (queued next night if the plan is started again)" for w, n in sorted(cut.items())]
    out += ["", "## After the run", ""]
    out += [f"- {s['step']}: {s['outcome']}" + (f" ({s['detail']})" if s.get("detail") else "") for s in steps] or ["- no post-processing ran"]
    out += ["- power plan and keep-awake restored" if not night.get("restore_failed") else "- WARNING: could not restore the power plan; check powercfg"]
    for n in notes:
        out.append(f"- {n}")
    if apps and any(apps.get(k) for k in ("closed", "still_running", "refused", "relaunched", "relaunch_failed", "relaunch_refused", "note")):
        out += ["", "## Apps", ""]
        out += [f"- closed: {a['name']}" for a in apps.get("closed", [])]
        out += [f"- {a['name']}: still running (did not close), left alone" for a in apps.get("still_running", [])]
        out += [f"- {a['name']}: not touched ({a['reason']})" for a in apps.get("refused", [])]
        out += [f"- brought back: {a['name']}" for a in apps.get("relaunched", [])]
        out += [f"- could not bring back {a['name']}: {a['reason']}" for a in apps.get("relaunch_failed", []) + apps.get("relaunch_refused", [])]
        if apps.get("pending_relaunch"):
            out.append(f"- {apps['pending_relaunch']} app(s) will be brought back when the session is unlocked")
        if apps.get("note"):
            out.append(f"- {apps['note']}")
    out += ["", "Open `sandbox-out/report.md` for the full report, then the review queue.", ""]
    return "\n".join(out), {"runs": len(tonight), "failed": len(failed_rows), "to_review": len(review)}
