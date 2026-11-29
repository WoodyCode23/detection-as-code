"""OSV.dev: advisories newly published for the npm/PyPI packages in the stack (MCP server packages included).

A package seen for the first time only records its current advisories; after that a new advisory id is an event."""

from __future__ import annotations

from intel.feeds import osv as osvfeed

from ..events import Event, clean
from . import Context

NAME = "osv"
MAX_PACKAGES = 300


def diff(pkgs: dict, ids_per: list[list[str]], details: dict, st: dict) -> list[Event]:
    """pkgs: {(eco, name, version): assets} in the same order as ids_per. Ids with no fetched detail are not marked seen."""
    seen: dict = st.setdefault("pkgs", {})
    events: list[Event] = []
    for (key, assets), ids in zip(pkgs.items(), ids_per):
        k = "|".join(key)
        if k not in seen:
            seen[k] = sorted(ids)[:500]          # first sight of this package: baseline
            continue
        known = set(seen[k])
        for vid in sorted(set(ids) - known):
            v = details.get(vid)
            if v is None:
                continue
            known.add(vid)
            sev = "high" if (v.cvss or 0) >= 7.0 else "medium"
            events.append(Event("osv_stack", f"{vid}|{key[0]}|{key[1]}", sev,
                                f"New advisory {vid} for {key[1]} {key[2]} ({key[0]}): {clean(v.summary, 120)}",
                                tuple(assets), "", {"osv_id": vid, "cves": list(v.cves), "cvss": v.cvss, "package": key[1], "version": key[2],
                                                    "ecosystem": key[0], "fixed": list(v.fixed)}))
        seen[k] = sorted(known)[:500]
    return events


def detect(ctx: Context) -> list[Event]:
    pkgs = dict(list(ctx.index.packages(set(ctx.cfg["osv"]["ecosystems"])).items())[:MAX_PACKAGES])
    if not pkgs:
        return []
    st = ctx.state.detector(NAME)
    ids_per = osvfeed.query_batch(ctx.client, list(pkgs))
    seen = st.get("pkgs", {})
    fresh = sorted({i for (key, _), ids in zip(pkgs.items(), ids_per) if "|".join(key) in seen for i in ids if i not in set(seen["|".join(key)])})
    details = osvfeed.fetch_vulns(ctx.client, fresh)
    events = diff(pkgs, ids_per, details, st)
    for e in events:
        for cve in e.detail["cves"]:
            ctx.remember_cve(cve, e.assets)
    return events
