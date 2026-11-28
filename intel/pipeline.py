"""Orchestration: stack + vendors + feeds in, triaged findings and vendor intel out.

Every network step is guarded: a feed that is down becomes a line in the report's
"sources" table and the run continues with what it has. A report that silently
omits a failed feed would be worse than no report, so failures are always shown.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from . import cpe as cpelib
from . import lifecycle
from .disclosures import Disclosure, SourceResult, collect, load_sources, match_vendors
from .feeds import csaf, epss, kev, osv
from .feeds.csaf import Advisory
from .feeds.nvd import Nvd
from .http import FetchError
from .model import Asset, Software, Vendor
from .normalize import Aliases, name_matches
from .triage import Finding, Triaged, score, sort_key

ALL_SOURCES = ("kev", "nvd", "epss", "osv", "csaf", "disclosures")


@dataclass
class Options:
    sources: frozenset = frozenset(ALL_SOURCES)
    past_months: int = lifecycle.DEFAULT_PAST_MONTHS
    today: dt.date = field(default_factory=dt.date.today)
    scorecard_volume: bool = True
    sources_path: object = None


@dataclass
class RunResult:
    today: dt.date
    findings: list[Triaged] = field(default_factory=list)
    plans: list[lifecycle.Plan] = field(default_factory=list)
    scorecards: list[lifecycle.Scorecard] = field(default_factory=list)
    disclosures: list[tuple[Disclosure, Vendor]] = field(default_factory=list)
    advisories: list[tuple[Advisory, str]] = field(default_factory=list)
    source_status: list[SourceResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    kev_added_recent: int = 0


def _label(sw: Software) -> str:
    return f"{sw.product} {sw.version}".strip()


def software_vendor(sw: Software, vendors: list[Vendor], aliases: Aliases) -> Vendor | None:
    names = [sw.vendor, aliases.canonical_vendor(sw.vendor)]
    return lifecycle.find_vendor(names, vendors)


def _nvd_findings(asset: Asset, sw: Software, nvd: Nvd, notes: list[str]) -> list[Finding]:
    pinned = cpelib.with_version(sw.cpe, sw.version)
    if cpelib.split_cpe(pinned)[5] == "*":
        notes.append(f"{asset.name}: {_label(sw)} has a CPE but no version, so NVD cannot be asked version-specific questions; skipped")
        return []
    try:
        cves = nvd.cves_for_cpe(pinned)
    except FetchError as exc:
        notes.append(f"{asset.name}: NVD query for {_label(sw)} failed: {exc}")
        return []
    return [
        Finding(asset.name, _label(sw), c.cve, "nvd", "version", c.cvss, False, c.severity, c.description, c.published)
        for c in cves
        if not c.disputed
    ]


def _osv_findings(todo: list[tuple[Asset, Software]], client, notes: list[str]) -> list[Finding]:
    queries = [(sw.ecosystem, sw.package, sw.version) for _, sw in todo]
    try:
        ids_per = osv.query_batch(client, queries)
        details = osv.fetch_vulns(client, [i for ids in ids_per for i in ids])
    except FetchError as exc:
        notes.append(f"OSV query failed: {exc}")
        return []
    out: list[Finding] = []
    for (asset, sw), ids in zip(todo, ids_per):
        for vid in ids:
            v = details.get(vid)
            if not v:
                continue
            for cve in v.cves or (v.osv_id,):
                out.append(Finding(asset.name, _label(sw), cve, "osv", "version", v.cvss, v.cvss_estimated, v.severity, v.summary, v.published, v.osv_id, v.fixed))
    return out


def _kev_name_findings(asset: Asset, sw: Software, kev_entries: list[kev.KevEntry]) -> list[Finding]:
    out = []
    for e in kev_entries:
        if name_matches(e.vendor, [sw.vendor]) and name_matches(e.product, [sw.product]):
            out.append(Finding(asset.name, _label(sw), e.cve, "kev-name", "product", None, False, "", e.description, str(e.date_added or "")))
    return out


def run(assets: list[Asset], vendors: list[Vendor], client, aliases: Aliases, opts: Options) -> RunResult:
    res = RunResult(today=opts.today)
    want = opts.sources
    res.plans = [lifecycle.plan_for(v, opts.today, opts.past_months) for v in vendors]

    kev_entries: list[kev.KevEntry] = []
    if "kev" in want:
        try:
            kev_entries = kev.parse(kev.fetch(client))
            res.source_status.append(SourceResult("cisa-kev", "federal", "ok", f"{len(kev_entries)} entries", len(kev_entries)))
        except FetchError as exc:
            res.source_status.append(SourceResult("cisa-kev", "federal", "error", str(exc)))
    kev_map = kev.by_cve(kev_entries)
    res.kev_added_recent = sum(1 for e in kev_entries if e.date_added and (opts.today - e.date_added).days <= 30)

    nvd = Nvd(client)
    raw: list[tuple[Asset, Software, Vendor | None, Finding]] = []
    osv_todo: list[tuple[Asset, Software]] = []
    nvd_notes: list[str] = []
    for asset in assets:
        for sw in asset.software:
            v = software_vendor(sw, vendors, aliases)
            if v is not None and v.status in ("watched", "past"):
                res.notes.append(f"{asset.name}: {_label(sw)} belongs to {v.status} vendor {v.name}; not triaged")
                continue
            found: list[Finding] = []
            if sw.ecosystem and sw.package:
                if sw.version and "osv" in want:
                    osv_todo.append((asset, sw))
                elif not sw.version:
                    res.notes.append(f"{asset.name}: {sw.package} has no version; skipped")
            elif sw.cpe:
                if "nvd" in want:
                    found = _nvd_findings(asset, sw, nvd, nvd_notes)
            else:
                found = _kev_name_findings(asset, sw, kev_entries)
            raw.extend((asset, sw, v, f) for f in found)
    res.notes.extend(nvd_notes)
    if "nvd" in want:
        failed = sum("NVD query" in n for n in nvd_notes)
        res.source_status.append(SourceResult("nvd-cve-2.0", "federal", "error" if failed else "ok", f"{failed} queries failed" if failed else "queried by CPE", 0))
    if osv_todo:
        by_key = {(a.name, _label(s)): (a, s) for a, s in osv_todo}
        for f in _osv_findings(osv_todo, client, res.notes):
            a, s = by_key[(f.asset, f.software)]
            raw.append((a, s, software_vendor(s, vendors, aliases), f))
        res.source_status.append(SourceResult("osv-dev", "federal", "ok", f"{len(osv_todo)} packages queried", len(osv_todo)))

    # De-duplicate (asset, software, cve); NVD and OSV win over product-level KEV matches.
    seen: dict[tuple, int] = {}
    unique: list[tuple[Asset, Software, Vendor | None, Finding]] = []
    for item in sorted(raw, key=lambda r: r[3].source == "kev-name"):
        k = (item[0].name, item[3].software, item[3].cve)
        if k not in seen:
            seen[k] = 1
            unique.append(item)

    epss_map = {}
    if "epss" in want and unique:
        try:
            epss_map = epss.fetch(client, [f.cve for _, _, _, f in unique])
            res.source_status.append(SourceResult("first-epss", "federal", "ok", f"{len(epss_map)} scores", len(epss_map)))
        except FetchError as exc:
            res.source_status.append(SourceResult("first-epss", "federal", "error", str(exc)))

    for asset, sw, v, f in unique:
        res.findings.append(score(f, asset.exposure, asset.criticality, v.status if v else "current", kev_map.get(f.cve), epss_map.get(f.cve)))
    res.findings.sort(key=sort_key)

    monitored = [p.vendor for p in res.plans if p.monitor]
    disc_counts: dict[str, int] = {}
    if "disclosures" in want:
        cfg = load_sources(opts.sources_path)
        since = opts.today - dt.timedelta(days=int(cfg.get("lookback_days", 180)))
        rows, statuses = collect(client, cfg, since, opts.today)
        res.source_status.extend(statuses)
        res.disclosures = sorted(match_vendors(rows, monitored), key=lambda p: p[0].date or dt.date.min, reverse=True)
        for _, v in res.disclosures:
            disc_counts[v.name] = disc_counts.get(v.name, 0) + 1

    if "csaf" in want:
        try:
            advisories = csaf.fetch(client)
            res.source_status.append(SourceResult("cisa-csaf", "federal", "ok", f"{len(advisories)} advisories read", len(advisories)))
            known = list(monitored)
            for a in advisories:
                for v in known:
                    if any(name_matches(av, v.all_names()) for av in a.vendors):
                        res.advisories.append((a, v.name))
        except FetchError as exc:
            res.source_status.append(SourceResult("cisa-csaf", "federal", "error", str(exc)))

    for p in res.plans:
        if p.scorecard:
            counts: dict[str, int | None] = {}
            for prod in p.vendor.products:
                if "nvd" not in want or not opts.scorecard_volume or not prod.get("cpe"):
                    counts[prod["name"]] = None
                    continue
                try:
                    counts[prod["name"]] = nvd.count_published(cpelib.match_string(prod["cpe"]), lifecycle.add_months(opts.today, -lifecycle.SCORECARD_MONTHS), opts.today)
                except FetchError as exc:
                    counts[prod["name"]] = None
                    res.notes.append(f"{p.vendor.name}: CVE volume for {prod['name']} failed: {exc}")
            res.scorecards.append(lifecycle.build_scorecard(p.vendor, kev_entries, counts, disc_counts.get(p.vendor.name, 0), opts.today))
    return res
