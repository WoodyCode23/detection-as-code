"""CISA CSAF advisories (github.com/cisagov/CSAF).

CSAF is the OASIS standard for machine-readable security advisories. CISA publishes
ICS advisories (OT) and vulnerability/KEV-derived advisories (IT). Each carries a
product tree whose branches have an explicit `vendor` category and product names,
so matching is on structured fields, never on advisory prose.

The repo's changes.csv lists each advisory with its last update, newest first.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from . import is_cve, text
from ..http import FetchError

BASE = "https://raw.githubusercontent.com/cisagov/CSAF/develop/csaf_files"
FEEDS = ("IT", "OT")
MAX_DEPTH = 8


@dataclass(frozen=True)
class Advisory:
    advisory_id: str
    title: str
    updated: str
    vendors: tuple[str, ...]
    products: tuple[str, ...]
    cves: tuple[str, ...]
    url: str


def parse_changes(csv_text: str, limit: int) -> list[tuple[str, str]]:
    """(relative path, timestamp) rows, newest first, restricted to well-formed .json paths."""
    rows: list[tuple[str, str]] = []
    for rec in csv.reader(io.StringIO(csv_text)):
        if len(rec) >= 2 and rec[0].endswith(".json") and ".." not in rec[0] and not rec[0].startswith("/"):
            rows.append((rec[0], rec[1]))
        if len(rows) >= limit:
            break
    return rows


def _walk(branches: object, vendor: str, vendors: set, products: set, depth: int) -> None:
    if depth > MAX_DEPTH or not isinstance(branches, list):
        return
    for b in branches:
        if not isinstance(b, dict):
            continue
        cat, name = b.get("category"), text(b.get("name"), 160)
        v = vendor
        if cat == "vendor" and name:
            v = name
            vendors.add(name)
        elif cat == "product_name" and name:
            products.add(name)
        _walk(b.get("branches"), v, vendors, products, depth + 1)


def parse_advisory(data: object, url: str = "") -> Advisory | None:
    if not isinstance(data, dict) or not isinstance(data.get("document"), dict):
        return None
    doc = data["document"]
    track = doc.get("tracking") if isinstance(doc.get("tracking"), dict) else {}
    vendors: set[str] = set()
    products: set[str] = set()
    tree = data.get("product_tree")
    _walk(tree.get("branches") if isinstance(tree, dict) else None, "", vendors, products, 0)
    cves = sorted({v["cve"] for v in (data.get("vulnerabilities") if isinstance(data.get("vulnerabilities"), list) else []) if isinstance(v, dict) and is_cve(v.get("cve"))})
    adv_id = text(track.get("id"), 40)
    if not adv_id:
        return None
    return Advisory(
        advisory_id=adv_id,
        title=text(doc.get("title"), 200),
        updated=text(track.get("current_release_date"), 32),
        vendors=tuple(sorted(vendors))[:50],
        products=tuple(sorted(products))[:100],
        cves=tuple(cves)[:200],
        url=url,
    )


def fetch(client, per_feed: int = 60) -> list[Advisory]:
    out: list[Advisory] = []
    for feed in FEEDS:
        try:
            changes = client.get_text(f"{BASE}/{feed}/white/changes.csv", ttl=6 * 3600)
        except FetchError:
            continue
        for rel, _ in parse_changes(changes, per_feed):
            url = f"{BASE}/{feed}/white/{rel}"
            try:
                adv = parse_advisory(client.get_json(url, ttl=24 * 3600, max_bytes=5 * 1024 * 1024), url)
            except FetchError:
                continue
            if adv:
                out.append(adv)
    return out
