"""FIRST EPSS: probability a CVE will be exploited in the next 30 days.

Published by FIRST.org (the incident-response standards body) from a documented,
public model. It complements KEV: KEV is "exploited already", EPSS is "likely to be".
"""

from __future__ import annotations

from dataclasses import dataclass

from . import as_float, is_cve

URL = "https://api.first.org/data/v1/epss"
BATCH = 50  # CVE ids per request keeps the URL short


@dataclass(frozen=True)
class Epss:
    cve: str
    probability: float
    percentile: float


def parse(data: object) -> dict[str, Epss]:
    rows = data.get("data") if isinstance(data, dict) else None
    out: dict[str, Epss] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not is_cve(row.get("cve")):
            continue
        p, pct = as_float(row.get("epss")), as_float(row.get("percentile"))
        if p is None or pct is None or not (0 <= p <= 1 and 0 <= pct <= 1):
            continue
        out[row["cve"]] = Epss(row["cve"], p, pct)
    return out


def fetch(client, cves: list[str]) -> dict[str, Epss]:
    ids = sorted({c for c in cves if is_cve(c)})
    out: dict[str, Epss] = {}
    for i in range(0, len(ids), BATCH):
        chunk = ids[i : i + BATCH]
        out.update(parse(client.get_json(URL, {"cve": ",".join(chunk)}, ttl=12 * 3600)))
    return out
