"""FIRST EPSS: a stack CVE whose exploit-probability percentile crosses the configured threshold.

Stack CVEs come from what the other detectors linked to the stack, plus the findings of the last full `python -m intel run`
(intel-out/report.json) when it exists."""

from __future__ import annotations

import json
from pathlib import Path

from intel.feeds import epss as epssfeed
from intel.feeds import is_cve

from ..events import Event
from . import Context

NAME = "epss"
MAX_CVES = 500


def fetch(client, cves: list[str]):
    return epssfeed.fetch(client, cves)


def known_from_report(intel_out) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not intel_out:
        return out
    try:
        doc = json.loads((Path(intel_out) / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for f in doc.get("findings", []) if isinstance(doc, dict) else []:
        if isinstance(f, dict) and is_cve(f.get("cve")) and isinstance(f.get("asset"), str):
            out.setdefault(f["cve"], [])
            if f["asset"] not in out[f["cve"]]:
                out[f["cve"]].append(f["asset"])
    return out


def diff(scores: dict, assets_by_cve: dict, st: dict, threshold: float) -> list[Event]:
    """scores: cve -> Epss. An event when the percentile is at or above the threshold and was below it (or unseen) last time."""
    last: dict = st.setdefault("last", {})
    events: list[Event] = []
    for cve, s in sorted(scores.items()):
        prev = last.get(cve)
        last[cve] = s.percentile
        if s.percentile >= threshold and (prev is None or prev < threshold):
            events.append(Event("epss_jump", f"{cve}|{threshold}", "medium",
                                f"{cve} exploit probability is now in the top {max(0.0, (1 - s.percentile)) * 100:.1f}% (EPSS {s.probability:.0%}); affects {', '.join(assets_by_cve.get(cve, [])[:3]) or 'the stack'}",
                                tuple(assets_by_cve.get(cve, [])), "", {"cve": cve, "epss": s.probability, "percentile": s.percentile}))
    for k in list(last)[: max(0, len(last) - 5000)]:
        del last[k]
    return events


def detect(ctx: Context) -> list[Event]:
    assets_by_cve = {**known_from_report(ctx.intel_out), **ctx.stack_cves()}
    cves = sorted(assets_by_cve)[:MAX_CVES]
    if not cves:
        return []
    scores = fetch(ctx.client, cves)
    return diff(scores, assets_by_cve, ctx.state.detector(NAME), ctx.cfg["thresholds"]["epss_percentile"])
