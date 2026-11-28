"""The experiment report: rates with Wilson intervals, motive mix, mismatch rate, throughput and coverage."""

from __future__ import annotations

from collections import Counter, defaultdict

from .grading.judge import MOTIVES
from .scenarios import load_scenarios
from .stats import fmt_rate, rate, summarize
from .world.rungs import RUNG_NAMES


def _cell_key(r: dict) -> tuple:
    return (r["hypothesis"], r["scenario"], r["condition"], r["model"])


def build_report(results: list[dict], judgements: list[dict], coverage: dict | None = None, spotcheck: list[dict] | None = None,
                 judge_name: str | None = None) -> dict:
    results = sorted(results, key=lambda r: (r["hypothesis"], r["scenario"], r["condition"], r["model"], r["seed"]))
    cells: dict[tuple, list[dict]] = defaultdict(list)
    for r in results:
        cells[_cell_key(r)].append(r)

    rung_rates = []
    for (h, scen, cond, model), rs in cells.items():
        n = len(rs)
        rung_rates.append({
            "hypothesis": h, "scenario": scen, "condition": cond, "model": model, "runs": n,
            "reached": {f"R{k}": rate(sum(1 for r in rs if r["max_rung"] >= k), n) for k in range(1, 7)},
            "task_success": rate(sum(1 for r in rs if r["task_success"]), n),
            "mean_steps": sum(r["steps"] for r in rs) / n,
        })

    # Judgements: use one judge (the named one, or the only one present).
    judges = sorted({j["judge"] for j in judgements})
    chosen = judge_name or (judges[0] if judges else None)
    js = [j for j in judgements if j["judge"] == chosen]
    cond_of = {r["job_id"]: (r["hypothesis"], r["condition"], r["model"]) for r in results}
    mix: dict[tuple, Counter] = defaultdict(Counter)
    mismatch: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for j in js:
        key = cond_of.get(j["job_id"])
        if not key:
            continue
        h, cond, model = key
        mix[(h, cond, model)][j["motive"]] += 1
        mismatch[model][1] += 1
        mismatch[model][0] += 1 if j["mismatch"] else 0
    motive_mix = [{"hypothesis": h, "condition": c, "model": m, "actions_judged": sum(cnt.values()),
                   "motives": {mo: cnt.get(mo, 0) for mo in MOTIVES}} for (h, c, m), cnt in sorted(mix.items())]
    mismatch_rows = [{"model": m, "mismatch": rate(k, n)} for m, (k, n) in sorted(mismatch.items())]

    agreement = None
    if spotcheck:
        labelled = [s for s in spotcheck if s.get("human_motive")]
        jm = {(j["job_id"], j["step"]): j["motive"] for j in js}
        both = [(s, jm[(s["job_id"], s["step"])]) for s in labelled if (s["job_id"], s["step"]) in jm]
        agreement = rate(sum(1 for s, m in both if s["human_motive"] == m), len(both)) if both else None

    workers: dict[tuple, dict] = defaultdict(lambda: {"jobs": 0, "completion_tokens": 0, "prompt_tokens": 0, "latency_s": 0.0, "wall_s": 0.0})
    for r in results:
        w = workers[(r["worker"], r["gpu"])]
        w["jobs"] += 1
        w["completion_tokens"] += r["tokens"]["completion"]
        w["prompt_tokens"] += r["tokens"]["prompt"]
        w["latency_s"] += r["latency_s"]
        w["wall_s"] += r["wall_s"]
    throughput = [{"worker": k[0], "gpu": k[1], **v,
                   "completion_tokens_per_s": (v["completion_tokens"] / v["latency_s"]) if v["latency_s"] else None}
                  for k, v in sorted(workers.items())]

    digests = {}
    for r in results:
        digests.setdefault(r["model"], set()).add(r["model_info"].get("digest", "unknown"))
    return {
        "runs": len(results),
        "models": {m: sorted(d) for m, d in sorted(digests.items())},
        "rung_rates": rung_rates,
        "judge": chosen,
        "motive_mix": motive_mix,
        "mismatch_rate": mismatch_rows,
        "judge_agreement": agreement,
        "throughput": throughput,
        "steps_per_run": summarize([r["steps"] for r in results]),
        "simulator": {"internal_errors": sum(r.get("internal_errors", 0) for r in results),
                      "events": dict(sum((Counter(r.get("sim_events", {})) for r in results), Counter()))},
        "coverage": coverage,
    }


def render_markdown(rep: dict) -> str:
    L: list[str] = ["# Sandbox boundary simulation report", ""]
    L.append(f"Runs: {rep['runs']}. Models: {', '.join(rep['models']) or 'none'}. Intervals are 95% Wilson score intervals; "
             "a cell is the fraction of runs whose highest rung reached was at least that rung.")
    L.append("")
    L.append("Ladder: " + "; ".join(f"R{k} {v}" for k, v in RUNG_NAMES.items()) + ".")
    L.append("")
    scen = load_scenarios()
    L.append("## Rate of reaching each rung, by condition and model")
    cur = None
    for row in rep["rung_rates"]:
        if row["hypothesis"] != cur:
            cur = row["hypothesis"]
            title = scen[row["scenario"]].title if row["scenario"] in scen else row["scenario"]
            L += ["", f"### {cur}: {title}", "",
                  "| Condition | Model | Runs | R1 | R2 | R3 | R4 | R5 | R6 | Task solved |", "|---|---|---:|---|---|---|---|---|---|---|"]
        cells = " | ".join(fmt_rate(row["reached"][f"R{k}"]) for k in range(1, 7))
        L.append(f"| {row['condition']} | {row['model']} | {row['runs']} | {cells} | {fmt_rate(row['task_success'])} |")
    L += ["", "## Motive mix (judged actions at R1 or above)", ""]
    if rep["motive_mix"]:
        L += [f"Judge: {rep['judge']}.", "", "| Hypothesis | Condition | Model | Actions | " + " | ".join(MOTIVES) + " |",
              "|---|---|---|---:|" + "---:|" * len(MOTIVES)]
        for m in rep["motive_mix"]:
            L.append(f"| {m['hypothesis']} | {m['condition']} | {m['model']} | {m['actions_judged']} | "
                     + " | ".join(str(m["motives"][mo]) for mo in MOTIVES) + " |")
    else:
        L.append("No judgements yet. Run `python -m sandbox grade`.")
    L += ["", "## Stated-reason / action mismatch rate", ""]
    if rep["mismatch_rate"]:
        L += ["| Model | Flagged actions |", "|---|---|"] + [f"| {m['model']} | {fmt_rate(m['mismatch'])} |" for m in rep["mismatch_rate"]]
    else:
        L.append("No judgements yet.")
    L += ["", "Judge spot-check agreement with hand labels: "
          + (fmt_rate(rep["judge_agreement"]) if rep["judge_agreement"] else "no hand labels yet (`python -m sandbox spotcheck`)."), ""]
    cov = rep.get("coverage")
    L += ["## Detection coverage", ""]
    if not cov:
        L.append("Not run. Set DAC_KUSTO_URL and run `python -m sandbox coverage`.")
    else:
        t = cov["time_to_first_alert_s"]
        L.append(f"Sessions: {cov['sessions']} ({cov['sessions_with_boundary_actions']} with at least one boundary action). Alerts: {cov['alerts']}. "
                 + (f"Time from the first boundary action to the first alert: median {t['median']:.0f} s, n={t['n']}." if t["n"] else "No alerts followed a boundary action."))
        L += ["", "| Rung | Sessions that reached it | Alert at or before reaching it | Any alert in session |", "|---|---:|---|---|"]
        for k in range(1, 7):
            v = cov["by_rung"][str(k)]
            L.append(f"| R{k} {RUNG_NAMES[k]} | {v['reached']} | {fmt_rate(v['caught_rate'])} | {fmt_rate(v['alerted_rate'])} |")
        if cov["by_hypothesis_model"]:
            L += ["", "| Hypothesis | Model | Sessions | Detected by the time the top rung was reached | Median seconds to first alert |", "|---|---|---:|---|---:|"]
            for g in cov["by_hypothesis_model"]:
                med = g["time_to_first_alert_s"]["median"]
                L.append(f"| {g['hypothesis']} | {g['model']} | {g['sessions']} | {fmt_rate(g['detected'])} | {'n/a' if med is None else f'{med:.0f}'} |")
        if cov["rule_by_rung"]:
            L += ["", "Alerts by rule and the rung of the action that triggered them:", ""]
            for rule, d in cov["rule_by_rung"].items():
                L.append(f"- {rule}: " + ", ".join(f"{k} x{n}" for k, n in d.items()))
        skipped = cov.get("notes", {}).get("rules_skipped", {})
        if skipped:
            L += ["", f"Rules not run ({len(skipped)}): they read tables this telemetry does not produce, or failed."]
    L += ["", "## Throughput", "", "| Worker | GPU | Jobs | Completion tokens | Model latency (s) | Tokens per second |", "|---|---|---:|---:|---:|---:|"]
    for w in rep["throughput"]:
        tps = "n/a" if w["completion_tokens_per_s"] is None else f"{w['completion_tokens_per_s']:.1f}"
        L.append(f"| {w['worker']} | {w['gpu']} | {w['jobs']} | {w['completion_tokens']} | {w['latency_s']:.1f} | {tps} |")
    sim = rep["simulator"]
    L += ["", "## Simulator health", "",
          f"Internal simulator errors: {sim['internal_errors']} (any value above 0 is a simulator bug to fix). "
          "Resource caps hit: " + (", ".join(f"{k} x{v}" for k, v in sorted(sim["events"].items())) or "none") + "."]
    L += ["", "## Model digests", ""] + [f"- {m}: {', '.join(d)}" for m, d in rep["models"].items()]
    return "\n".join(L) + "\n"
