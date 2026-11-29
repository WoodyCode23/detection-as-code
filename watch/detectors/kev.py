"""CISA KEV: a CVE newly added to the catalog. In the stack: kev_stack (high, critical with ransomware use). Otherwise kev_new (info).

Authoritative because CISA lists a CVE only on evidence of active exploitation."""

from __future__ import annotations

from intel.feeds import kev as kevfeed

from ..events import Event, clean
from . import Context

NAME = "kev"
MAX_SEEN = 30000


def fetch(client):
    return kevfeed.fetch(client)


def parse(raw) -> list:
    return kevfeed.parse(raw)


def diff(entries, st: dict, index) -> list[Event]:
    """New entries versus st['seen']. The first look only records what exists (no events)."""
    ids = [e.cve for e in entries]
    if not st.get("initialized"):
        if ids:
            st["seen"] = sorted(ids)[-MAX_SEEN:]
            st["initialized"] = True
        return []
    seen = set(st.get("seen", []))
    events: list[Event] = []
    for e in entries:
        if e.cve in seen:
            continue
        assets = index.kev_assets(e.vendor, e.product)
        detail = {"cve": e.cve, "vendor": e.vendor, "product": e.product, "added": str(e.date_added or ""), "due": str(e.due_date or ""),
                  "ransomware": e.ransomware, "name": e.name}
        if assets:
            sev = "critical" if e.ransomware else "high"
            title = f"{e.cve} is now in CISA KEV and affects {', '.join(assets[:3])}: {clean(e.vendor, 60)} {clean(e.product, 60)}"
            events.append(Event("kev_stack", e.cve, sev, title, tuple(assets), clean(e.vendor, 120), detail))
        else:
            events.append(Event("kev_new", e.cve, "info", f"{e.cve} added to CISA KEV: {clean(e.vendor, 60)} {clean(e.product, 60)}", (), clean(e.vendor, 120), detail))
    st["seen"] = sorted(seen | set(ids))[-MAX_SEEN:]
    return events


def detect(ctx: Context) -> list[Event]:
    events = diff(parse(fetch(ctx.client)), ctx.state.detector(NAME), ctx.index)
    for e in events:
        if e.kind == "kev_stack":
            ctx.remember_cve(e.detail["cve"], e.assets)
    return events
