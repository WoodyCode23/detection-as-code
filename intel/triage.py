"""Explainable scoring of (asset, CVE) pairs.

Every point has a named reason, so the report can say "P2 because it is in KEV
(+50), EPSS 61% (+30), internet-facing (+15)" instead of showing a bare number.

Weights (maximum 140):

    in CISA KEV                    +50   dominant: exploitation is already happening
    known ransomware campaign use  +10   KEV flag, meaning data loss or outage if hit
    EPSS probability               0-30  30 * min(1, p / 0.5): half-or-better saturates
    CVSS base score                0-20  2 * score (estimated for OSV advisories)
    asset exposure                 internet +15, lan +5, isolated 0
    asset criticality 1-5          0-12  3 * (criticality - 1)
    vendor status "new"            +3    less track record and less review so far

Priority:

    P1  score >= 80, or in KEV on an internet-facing asset   fix now
    P2  score >= 55, or in KEV anywhere                      fix this week
    P3  score >= 30                                          next patch window
    P4  below 30                                             routine / accept

KEV always lands at P2 or higher by construction, because KEV is the one signal
that says "someone is already doing this".
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .feeds.epss import Epss
from .feeds.kev import KevEntry

W_KEV = 50.0
W_RANSOMWARE = 10.0
W_EPSS_MAX = 30.0
EPSS_SATURATION = 0.5
W_CVSS_PER_POINT = 2.0
W_EXPOSURE = {"internet": 15.0, "lan": 5.0, "isolated": 0.0}
W_CRIT_PER_STEP = 3.0
W_NEW_VENDOR = 3.0

P1_SCORE, P2_SCORE, P3_SCORE = 80.0, 55.0, 30.0


@dataclass
class Finding:
    asset: str
    software: str
    cve: str
    source: str  # nvd | osv | kev-name
    match: str = "version"  # version | product (version not verified)
    cvss: float | None = None
    cvss_estimated: bool = False
    severity: str = ""
    summary: str = ""
    published: str = ""
    advisory: str = ""
    fixed: tuple[str, ...] = ()


@dataclass
class Triaged:
    finding: Finding
    exposure: str
    criticality: int
    vendor_status: str
    kev: KevEntry | None
    epss: Epss | None
    score: float = 0.0
    priority: str = "P4"
    breakdown: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def score(finding: Finding, exposure: str, criticality: int, vendor_status: str, kev: KevEntry | None, epss: Epss | None) -> Triaged:
    t = Triaged(finding, exposure, criticality, vendor_status, kev, epss)
    b, why = t.breakdown, t.reasons

    if kev:
        b["kev"] = W_KEV
        due = f", due {kev.due_date}" if kev.due_date else ""
        why.append(f"in CISA KEV (+{W_KEV:g}), added {kev.date_added}{due}")
        if kev.ransomware:
            b["ransomware"] = W_RANSOMWARE
            why.append(f"known ransomware campaign use (+{W_RANSOMWARE:g})")

    if epss:
        pts = round(W_EPSS_MAX * min(1.0, epss.probability / EPSS_SATURATION), 1)
        b["epss"] = pts
        why.append(f"EPSS {epss.probability:.1%}, percentile {epss.percentile:.0%} (+{pts:g})")
    else:
        why.append("no EPSS score (+0)")

    if finding.cvss is not None:
        pts = round(W_CVSS_PER_POINT * finding.cvss, 1)
        b["cvss"] = pts
        est = " (estimated from advisory severity)" if finding.cvss_estimated else ""
        why.append(f"CVSS {finding.cvss:g}{est} (+{pts:g})")
    else:
        why.append("no CVSS score (+0)")

    pts = W_EXPOSURE.get(exposure, 0.0)
    b["exposure"] = pts
    why.append(f"asset exposure {exposure} (+{pts:g})")

    pts = W_CRIT_PER_STEP * (max(1, min(5, criticality)) - 1)
    b["criticality"] = pts
    why.append(f"asset criticality {criticality}/5 (+{pts:g})")

    if vendor_status == "new":
        b["new_vendor"] = W_NEW_VENDOR
        why.append(f"new vendor (+{W_NEW_VENDOR:g})")

    if finding.match == "product":
        why.append("version not verified: matched on vendor and product only")

    t.score = round(sum(b.values()), 1)
    t.priority = _priority(t.score, kev is not None, exposure)
    return t


def _priority(total: float, in_kev: bool, exposure: str) -> str:
    if total >= P1_SCORE or (in_kev and exposure == "internet"):
        return "P1"
    if total >= P2_SCORE or in_kev:
        return "P2"
    return "P3" if total >= P3_SCORE else "P4"


def sort_key(t: Triaged) -> tuple:
    return (t.priority, -t.score, t.finding.asset, t.finding.cve)
