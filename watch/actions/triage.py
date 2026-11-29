"""triage: run the intel pipeline in-process for the affected assets or vendors, write the report, raise review items.

Reports go to intel-out/watch/<stamp>-<assets|vendors>/ so the weekly full report in intel-out/ is never overwritten.
Review items (through the reviews package) are raised for P1 and P2 findings that belong to this batch's CVEs, and for
vendor disclosures, each with a plain-English summary as its first note."""

from __future__ import annotations

import hashlib

from intel import pipeline, report
from reviews.intel import add_intel_item, intel_id
from reviews.sources import Sources
from reviews.store import ReviewStore

from ..events import Event, clean
from . import Env

ASSET_SOURCES = frozenset({"kev", "nvd", "epss", "osv"})
VENDOR_SOURCES = frozenset({"kev", "disclosures"})
EXPOSURE_WORDS = {"internet": "internet-facing", "lan": "reachable on the local network", "isolated": "isolated"}


def event_cves(events: list[Event]) -> set[str]:
    out = set()
    for e in events:
        d = e.detail
        if isinstance(d.get("cve"), str):
            out.add(d["cve"])
        for c in d.get("cves", []) if isinstance(d.get("cves"), list) else []:
            if isinstance(c, str):
                out.add(c)
    return out


def plain_summary(t) -> str:
    """One paragraph a non-specialist can act on. Every feed-derived string is cleaned and capped."""
    f = t.finding
    parts = [f"{clean(f.asset, 60)} runs {clean(f.software, 80)}, which is affected by {f.cve}."]
    if t.kev:
        parts.append("It is on CISA's list of vulnerabilities attackers are already using" + (", including in ransomware attacks." if t.kev.ransomware else "."))
    elif t.epss and t.epss.probability >= 0.1:
        parts.append(f"There is a {t.epss.probability:.0%} chance it is exploited in the next 30 days.")
    parts.append(f"The machine is {EXPOSURE_WORDS.get(t.exposure, t.exposure)} and rated {t.criticality} of 5 in importance, so this is priority {t.priority} (score {t.score:g}).")
    if f.fixed:
        parts.append("Fixed in " + ", ".join(clean(x, 30) for x in f.fixed[:3]) + ".")
    else:
        parts.append("Check the vendor for a patch or a mitigation.")
    if f.summary:
        parts.append("What it is: " + clean(f.summary, 160))
    return clean(" ".join(parts), 1200)


def disclosure_summary(d, v) -> str:
    return clean(f"{clean(v.name, 60)}, a {v.status} vendor of yours, appears in a {d.level} disclosure ({clean(d.source, 40)}) filed by {clean(d.org, 80)}"
                 f"{' on ' + str(d.date) if d.date else ''}. {clean(d.description, 200)} Check whether your data or accounts were involved and whether the vendor has told you to act. {clean(d.url, 200)}", 1200)


def _write(res, env: Env, tag: str, meta_sources) -> str:
    out = env.intel_out / "watch" / f"{env.stamp}-{tag}"
    meta = {**env.stack_meta, "sources": sorted(meta_sources)}
    report.write_outputs(res, out, meta)
    return out.relative_to(env.root).as_posix() if out.is_relative_to(env.root) else out.as_posix()


def run(events: list[Event], env: Env) -> dict:
    src = Sources(repo=env.root, reviews_dir=env.reviews_dir)
    store = ReviewStore(src.reviews_path)
    result = {"reports": [], "items_created": 0, "p1": 0, "p2": 0, "disclosures": 0}
    asset_names = sorted({a for e in events if e.kind != "disclosure_vendor" for a in e.assets})
    vendor_names = sorted({e.vendor for e in events if e.kind == "disclosure_vendor" and e.vendor})
    today = env.now.date()

    assets = env.index.assets_named(asset_names)
    if assets:
        opts = pipeline.Options(sources=ASSET_SOURCES, today=today, scorecard_volume=False)
        res = pipeline.run(assets, env.index.vendors, env.client, env.aliases, opts)
        rel = _write(res, env, "assets", ASSET_SOURCES)
        result["reports"].append(rel)
        cves = event_cves(events)
        for t in res.findings:
            if t.priority not in ("P1", "P2") or t.finding.cve not in cves:
                continue
            result["p1" if t.priority == "P1" else "p2"] += 1
            f = t.finding
            created = add_intel_item(src, store, intel_id(f.cve, f.asset), f"{f.cve} on {f.asset} ({t.priority})",
                                     f"{t.priority}: {f.cve} in {f.software}, score {t.score:g}", plain_summary(t), rel,
                                     status="investigate" if t.priority == "P1" else "finding")
            result["items_created"] += int(created)

    vendors = [v for v in env.index.vendors if v.name in vendor_names]
    if vendors:
        opts = pipeline.Options(sources=VENDOR_SOURCES, today=today, scorecard_volume=False, sources_path=env.sources_path)
        res = pipeline.run([], vendors, env.client, env.aliases, opts)
        rel = _write(res, env, "vendors", VENDOR_SOURCES)
        result["reports"].append(rel)
        wanted = {e.key for e in events if e.kind == "disclosure_vendor"}
        for d, v in res.disclosures:
            key = f"{d.key}|{v.name}"
            if key not in wanted:
                continue
            result["disclosures"] += 1
            created = add_intel_item(src, store, intel_id("disclosure", v.name, hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:10]),
                                     f"Disclosure: {v.name} ({v.status} vendor)", f"{d.level} disclosure filed by {clean(d.org, 60)}",
                                     disclosure_summary(d, v), rel, status="investigate" if v.status in ("new", "current") else "finding")
            result["items_created"] += int(created)
    result["outcome"] = "ok" if result["reports"] else "nothing_to_triage"
    return result
