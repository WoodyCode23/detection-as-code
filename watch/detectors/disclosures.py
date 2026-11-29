"""Public disclosures (SEC 8-K Item 1.05, state breach datasets, config-added local datasets) that name one of your vendors.

Reuses intel.disclosures: the organisation field is compared with the vendor's name and aliases as an exact normalised
match, never a text search. Vendors in status new, current, watched, or past (inside the monitoring window) count."""

from __future__ import annotations

import datetime as dt

from intel.disclosures import collect, load_sources, match_vendors

from ..events import Event, clean
from . import Context

NAME = "disclosures"
MAX_SEEN = 5000


def diff(pairs, st: dict) -> list[Event]:
    """pairs: [(Disclosure, Vendor)]. The first look records existing matches without events."""
    seen = set(st.get("seen", []))
    first = not st.get("initialized")
    events: list[Event] = []
    keys = []
    for d, v in pairs:
        key = f"{d.key}|{v.name}"
        keys.append(key)
        if key in seen or first:
            continue
        sev = "high" if v.status in ("new", "current") else "medium"
        events.append(Event("disclosure_vendor", key, sev,
                            f"{clean(v.name, 60)} ({v.status} vendor) appears in a {d.level} disclosure from {clean(d.source, 40)} filed by {clean(d.org, 80)}",
                            (), v.name, {"vendor": v.name, "vendor_status": v.status, "level": d.level, "source": d.source, "org": clean(d.org, 120),
                                         "date": str(d.date or ""), "url": clean(d.url, 300), "description": clean(d.description, 300)}))
    st["seen"] = sorted(seen | set(keys))[-MAX_SEEN:]
    st["initialized"] = True
    return events


def detect(ctx: Context) -> list[Event]:
    cfg = load_sources(ctx.sources_path)
    today = ctx.now.date()
    since = today - dt.timedelta(days=int(ctx.cfg["disclosures"]["lookback_days"]))
    rows, statuses = collect(ctx.client, cfg, since, today, ctx.env if ctx.env is not None else None)
    if not any(s.status == "ok" for s in statuses):
        from intel.http import FetchError
        raise FetchError("no disclosure source answered: " + "; ".join(f"{s.source} {s.status}" for s in statuses)[:200])
    ctx.state.meta["disclosure_sources"] = [{"source": s.source, "status": s.status, "message": clean(s.message, 160)} for s in statuses]
    pairs = match_vendors(rows, ctx.index.monitored_vendors())
    return diff(pairs, ctx.state.detector(NAME))
