"""Vendor lifecycle: what each status earns.

    new, current  CVE triage for their software, plus disclosure monitoring
    watched       a pre-adoption scorecard (KEV and CVE history), plus disclosure monitoring
    past          disclosure monitoring only, until `until` + N months

Why past vendors are still monitored: they may still hold our data (a closed
account's backups, an old vault export). Their breaches are still our problem for a
while after we stop using them; the window ends when we can reasonably assume the
data is gone.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from .feeds.kev import KevEntry
from .model import Vendor
from .normalize import name_matches

DEFAULT_PAST_MONTHS = 24
SCORECARD_MONTHS = 24


def add_months(d: dt.date, months: int) -> dt.date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    days = (dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(year, month, min(d.day, days))


@dataclass(frozen=True)
class Plan:
    vendor: Vendor
    triage: bool
    scorecard: bool
    monitor: bool
    monitor_until: dt.date | None
    label: str


def plan_for(vendor: Vendor, today: dt.date, past_months: int = DEFAULT_PAST_MONTHS) -> Plan:
    s = vendor.status
    if s in ("new", "current"):
        return Plan(vendor, True, False, True, None, "CVE triage + disclosure monitoring")
    if s == "watched":
        return Plan(vendor, False, True, True, None, "pre-adoption scorecard + disclosure monitoring")
    if s == "past":
        until = add_months(vendor.until, past_months) if vendor.until else None
        active = until is not None and today <= until
        label = f"disclosure monitoring only, until {until}" if active else f"monitoring window ended {until}"
        return Plan(vendor, False, False, active, until, label)
    return Plan(vendor, False, False, False, None, f"unknown status {s}")


def find_vendor(names: list[str], vendors: list[Vendor]) -> Vendor | None:
    """The vendor entry any of these spellings belongs to (exact normalised match)."""
    for v in vendors:
        if any(name_matches(n, v.all_names()) for n in names if n):
            return v
    return None


@dataclass
class Scorecard:
    vendor: str
    kev_total: int
    kev_24m: int
    ransomware_24m: int
    cve_24m: dict[str, int | None] = field(default_factory=dict)  # product -> count (None: no cpe given)
    recent_kev: list[str] = field(default_factory=list)
    disclosures: int = 0
    signal: str = "low"


def build_scorecard(vendor: Vendor, kev: list[KevEntry], cve_counts: dict[str, int | None], disclosures: int, today: dt.date) -> Scorecard:
    cutoff = add_months(today, -SCORECARD_MONTHS)
    mine = [e for e in kev if name_matches(e.vendor, vendor.all_names())]
    recent = [e for e in mine if e.date_added and e.date_added >= cutoff]
    recent.sort(key=lambda e: e.date_added or dt.date.min, reverse=True)
    sc = Scorecard(
        vendor=vendor.name,
        kev_total=len(mine),
        kev_24m=len(recent),
        ransomware_24m=sum(e.ransomware for e in recent),
        cve_24m=cve_counts,
        recent_kev=[f"{e.cve} {e.product}: {e.name}" for e in recent[:5]],
        disclosures=disclosures,
    )
    volume = sum(n for n in cve_counts.values() if n)
    # Heuristic, stated in docs: exploitation history and a disclosed incident weigh most.
    if sc.kev_24m >= 5 or sc.ransomware_24m >= 1 or disclosures >= 1:
        sc.signal = "high"
    elif sc.kev_24m >= 1 or volume >= 100:
        sc.signal = "medium"
    return sc
