"""CISA Known Exploited Vulnerabilities catalog.

Authoritative because CISA only lists a CVE once there is evidence of active
exploitation, and federal agencies are bound to remediate by the listed due date.
That is why "in KEV" dominates the triage score.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from . import MAX_RECORDS, is_cve, text

URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"


@dataclass(frozen=True)
class KevEntry:
    cve: str
    vendor: str
    product: str
    name: str
    date_added: dt.date | None
    due_date: dt.date | None
    ransomware: bool
    description: str


def _date(value: object) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def fetch(client) -> dict:
    return client.get_json(URL, ttl=6 * 3600)


def parse(data: object) -> list[KevEntry]:
    rows = data.get("vulnerabilities") if isinstance(data, dict) else None
    out: list[KevEntry] = []
    for row in (rows if isinstance(rows, list) else [])[:MAX_RECORDS]:
        if not isinstance(row, dict) or not is_cve(row.get("cveID")):
            continue
        out.append(
            KevEntry(
                cve=row["cveID"],
                vendor=text(row.get("vendorProject"), 120),
                product=text(row.get("product"), 120),
                name=text(row.get("vulnerabilityName"), 200),
                date_added=_date(row.get("dateAdded")),
                due_date=_date(row.get("dueDate")),
                ransomware=str(row.get("knownRansomwareCampaignUse", "")).strip().lower() == "known",
                description=text(row.get("shortDescription")),
            )
        )
    return out


def by_cve(entries: list[KevEntry]) -> dict[str, KevEntry]:
    return {e.cve: e for e in entries}
