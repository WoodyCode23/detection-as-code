"""Outputs: Markdown report, JSON, and CSV watchlists shaped for Microsoft Sentinel.

Sentinel watchlists are CSV files with a header row and a designated SearchKey
column that queries join on. Two are produced for the trial:

    VulnerableAssets.csv   SearchKey = asset name (lowercase); join to Computer/DeviceName
    VendorWatch.csv        SearchKey = one normalised vendor name or alias per row

plus Disclosures.csv (SearchKey = unique id) as a convenience. Everything lands in
intel-out/, which is git-ignored: a real vulnerability report must never be committed.

All text from feeds is untrusted. In Markdown, pipes/newlines are neutralised; in CSV,
cells starting with = + - @ are prefixed with a quote so a spreadsheet will not run them.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from .lifecycle import Plan
from .normalize import norm_name
from .pipeline import RunResult

CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: object) -> str:
    s = "" if value is None else str(value).replace("\r", " ").replace("\n", " ")
    return "'" + s if s.startswith(CSV_DANGER) else s


def md(value: object, limit: int = 160) -> str:
    s = " ".join(str(value if value is not None else "").split())
    s = s.replace("|", "/").replace("`", "'").replace("<", "(").replace(">", ")")
    return s[: limit - 3] + "..." if len(s) > limit else s


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        for r in rows:
            w.writerow([csv_safe(c) for c in r])


def vulnerable_assets_rows(res: RunResult) -> list[list]:
    rows = []
    for t in res.findings:
        f = t.finding
        rows.append([
            f.asset.lower(), f.asset, f.software, f.cve, t.priority, t.score,
            "yes" if t.kev else "no", "yes" if t.kev and t.kev.ransomware else "no",
            f"{t.epss.probability:.4f}" if t.epss else "", f.cvss if f.cvss is not None else "",
            t.exposure, t.criticality, f.match, f.source, "; ".join(t.reasons),
        ])
    return rows


VA_HEADER = ["SearchKey", "Asset", "Software", "CVE", "Priority", "Score", "InKEV", "RansomwareUse", "EPSS", "CVSS", "Exposure", "Criticality", "Match", "Source", "Reasons"]


def vendor_watch_rows(res: RunResult) -> list[list]:
    counts: dict[str, list[tuple]] = {}
    for d, v in res.disclosures:
        counts.setdefault(v.name, []).append((d.date, d.url, d.level))
    cards = {c.vendor: c for c in res.scorecards}
    rows, seen = [], set()
    for p in res.plans:
        v = p.vendor
        latest = max(counts.get(v.name, []), key=lambda x: x[0] or dt.date.min, default=None)
        card = cards.get(v.name)
        for spelling in v.all_names():
            key = norm_name(spelling)
            if not key or key in seen:
                continue
            seen.add(key)
            rows.append([
                key, v.name, v.status, v.since or "", v.until or "", p.monitor_until or "", int(p.monitor),
                v.criticality, "; ".join(v.data_shared), len(counts.get(v.name, [])),
                latest[0] if latest else "", latest[1] if latest else "",
                card.kev_24m if card else "", card.signal if card else "", p.label,
            ])
    return rows


VW_HEADER = ["SearchKey", "Vendor", "Status", "Since", "Until", "MonitorUntil", "Monitored", "Criticality", "DataShared", "Disclosures", "LatestDisclosure", "LatestUrl", "Kev24m", "Signal", "Lifecycle"]


def disclosure_rows(res: RunResult) -> list[list]:
    rows = []
    for d, v in res.disclosures:
        uid = hashlib.sha256(d.key.encode("utf-8")).hexdigest()[:16]
        rows.append([uid, v.name, v.status, d.level, d.source, d.org, d.date or "", d.description, d.url])
    return rows


DS_HEADER = ["SearchKey", "Vendor", "VendorStatus", "Level", "Source", "Organisation", "Date", "Description", "Url"]


def to_json(res: RunResult, meta: dict) -> dict:
    return {
        "meta": meta,
        "generated": res.today.isoformat(),
        "findings": [
            {
                "asset": t.finding.asset, "software": t.finding.software, "cve": t.finding.cve, "priority": t.priority,
                "score": t.score, "breakdown": t.breakdown, "reasons": t.reasons, "in_kev": t.kev is not None,
                "ransomware": bool(t.kev and t.kev.ransomware), "epss": t.epss.probability if t.epss else None,
                "cvss": t.finding.cvss, "cvss_estimated": t.finding.cvss_estimated, "exposure": t.exposure,
                "criticality": t.criticality, "match": t.finding.match, "source": t.finding.source,
                "advisory": t.finding.advisory, "fixed": list(t.finding.fixed), "summary": t.finding.summary,
            }
            for t in res.findings
        ],
        "vendors": [
            {"name": p.vendor.name, "status": p.vendor.status, "plan": p.label, "monitor": p.monitor,
             "monitor_until": p.monitor_until.isoformat() if p.monitor_until else None}
            for p in res.plans
        ],
        "scorecards": [asdict(c) for c in res.scorecards],
        "disclosures": [
            {"vendor": v.name, "level": d.level, "source": d.source, "org": d.org, "date": d.date.isoformat() if d.date else None,
             "description": d.description, "url": d.url}
            for d, v in res.disclosures
        ],
        "advisories": [{"vendor": v, "id": a.advisory_id, "title": a.title, "cves": list(a.cves), "url": a.url} for a, v in res.advisories],
        "sources": [asdict(s) for s in res.source_status],
        "notes": res.notes,
    }


def to_markdown(res: RunResult, meta: dict) -> str:
    L: list[str] = []
    add = L.append
    add(f"# Stack intel report, {res.today.isoformat()}")
    add("")
    add(f"- Stack file: `{md(meta.get('stack'))}` ({meta.get('stack_kind')})")
    add(f"- Vendors file: `{md(meta.get('vendors'))}` ({meta.get('vendors_kind')})")
    add(f"- Sources: {', '.join(meta.get('sources', []))}")
    add("")
    counts = {p: sum(t.priority == p for t in res.findings) for p in ("P1", "P2", "P3", "P4")}
    kev_n = sum(t.kev is not None for t in res.findings)
    add("## Summary")
    add("")
    add(f"- Findings: {len(res.findings)} (P1 {counts['P1']}, P2 {counts['P2']}, P3 {counts['P3']}, P4 {counts['P4']})")
    add(f"- In CISA KEV (exploited in the wild): {kev_n}")
    add(f"- Vendor disclosures matched: {len(res.disclosures)}")
    add("")

    add("## Fix first")
    add("")
    top = [t for t in res.findings if t.priority in ("P1", "P2")]
    if not top:
        add("Nothing at P1 or P2.")
    else:
        add("| Pri | Score | Asset | Software | CVE | KEV | EPSS | CVSS | Why |")
        add("|---|---|---|---|---|---|---|---|---|")
        for t in top[:60]:
            f = t.finding
            kev_cell = "yes (ransomware)" if t.kev and t.kev.ransomware else ("yes" if t.kev else "no")
            epss = f"{t.epss.probability:.0%}" if t.epss else "n/a"
            cv = f"{f.cvss:g}{'~' if f.cvss_estimated else ''}" if f.cvss is not None else "n/a"
            add(f"| {t.priority} | {t.score:g} | {md(f.asset)} | {md(f.software)} | {md(f.cve)} | {kev_cell} | {epss} | {cv} | {md('; '.join(t.reasons[:4]), 220)} |")
        if len(top) > 60:
            add("")
            add(f"{len(top) - 60} more in the JSON and CSV.")
    add("")
    add("`~` = CVSS estimated from an advisory's severity label (OSV).")
    add("")

    add("## All findings by asset")
    add("")
    by_asset: dict[str, list] = {}
    for t in res.findings:
        by_asset.setdefault(t.finding.asset, []).append(t)
    if not by_asset:
        add("No findings.")
    for asset, items in by_asset.items():
        c = {p: sum(t.priority == p for t in items) for p in ("P1", "P2", "P3", "P4")}
        add(f"- **{md(asset)}**: {len(items)} findings (P1 {c['P1']}, P2 {c['P2']}, P3 {c['P3']}, P4 {c['P4']})")
    add("")

    add("## Vendors and lifecycle")
    add("")
    add("| Vendor | Status | Treatment | Disclosures |")
    add("|---|---|---|---|")
    dcount: dict[str, int] = {}
    for _, v in res.disclosures:
        dcount[v.name] = dcount.get(v.name, 0) + 1
    for p in res.plans:
        add(f"| {md(p.vendor.name)} | {p.vendor.status} | {md(p.label)} | {dcount.get(p.vendor.name, 0)} |")
    add("")

    if res.scorecards:
        add("### Watched vendors: pre-adoption scorecard")
        add("")
        for c in res.scorecards:
            add(f"**{md(c.vendor)}** (signal: {c.signal})")
            add("")
            add(f"- KEV entries: {c.kev_total} total, {c.kev_24m} added in the last 24 months, {c.ransomware_24m} with known ransomware use")
            for prod, n in c.cve_24m.items():
                add(f"- CVEs published in 24 months, {md(prod)}: {n if n is not None else 'n/a (no cpe given or NVD skipped)'}")
            for line in c.recent_kev:
                add(f"- Recent KEV: {md(line, 200)}")
            add(f"- Public disclosures matched: {c.disclosures}")
            add("")

    add("## Public disclosures matched to your vendors")
    add("")
    if not res.disclosures:
        add("None in the lookback window (or the sources that need configuration were skipped, see Sources).")
    else:
        add("| Date | Level | Vendor | Status | Organisation filed as | Detail | Link |")
        add("|---|---|---|---|---|---|---|")
        for d, v in res.disclosures:
            add(f"| {d.date or ''} | {d.level} | {md(v.name)} | {v.status} | {md(d.org)} | {md(d.description, 140)} | {md(d.url, 200)} |")
    add("")

    add("## CISA CSAF advisories naming your vendors")
    add("")
    if not res.advisories:
        add("None among the most recent advisories read.")
    else:
        add("| Vendor | Advisory | Title | CVEs |")
        add("|---|---|---|---|")
        for a, v in res.advisories[:40]:
            add(f"| {md(v)} | {md(a.advisory_id)} | {md(a.title, 120)} | {md(', '.join(a.cves[:6]))} |")
    add("")

    add("## Sources")
    add("")
    add("| Source | Level | Status | Detail |")
    add("|---|---|---|---|")
    for s in res.source_status:
        add(f"| {md(s.source)} | {s.level} | {s.status} | {md(s.message, 200)} |")
    add("")
    if res.notes:
        add("## Notes")
        add("")
        for n in res.notes[:100]:
            add(f"- {md(n, 300)}")
        add("")
    return "\n".join(L)


def write_outputs(res: RunResult, outdir: Path, meta: dict) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    paths = []
    p = outdir / "report.md"
    p.write_bytes(to_markdown(res, meta).encode("utf-8"))
    paths.append(p)
    p = outdir / "report.json"
    p.write_bytes((json.dumps(to_json(res, meta), indent=2, default=str) + "\n").encode("utf-8"))
    paths.append(p)
    for name, header, rows in (
        ("VulnerableAssets.csv", VA_HEADER, vulnerable_assets_rows(res)),
        ("VendorWatch.csv", VW_HEADER, vendor_watch_rows(res)),
        ("Disclosures.csv", DS_HEADER, disclosure_rows(res)),
    ):
        p = outdir / name
        _write_csv(p, header, rows)
        paths.append(p)
    return paths
