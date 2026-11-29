"""NVD CVE API 2.0 and CPE API 2.0.

NVD (NIST) is the canonical enrichment source: CVSS scores and the CPE
applicability statements that say which versions are affected. Asking NVD for
`cpeName=<exact version>` makes NVD do the version-range maths, so we do not
reimplement it (and get it wrong).

Rate limits: 5 requests per 30 seconds without a key, 50 with one. Set NVD_API_KEY
(free from NVD) to go faster; the client spaces requests either way.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass

from . import MAX_RECORDS, as_float, is_cve, text
from .. import cpe as cpelib
from ..http import FetchError

HOST = "services.nvd.nist.gov"
CVE_URL = f"https://{HOST}/rest/json/cves/2.0"
CPE_URL = f"https://{HOST}/rest/json/cpes/2.0"
PAGE = 200
MAX_CVES_PER_QUERY = 600
WINDOW_DAYS = 119  # NVD rejects publication-date ranges longer than 120 days


@dataclass(frozen=True)
class NvdCve:
    cve: str
    published: str
    description: str
    cvss: float | None
    severity: str
    vector: str
    status: str
    disputed: bool = False
    last_modified: str = ""


@dataclass(frozen=True)
class CpeProduct:
    cpe_name: str
    title: str
    deprecated: bool


def _best_metric(metrics: object) -> tuple[float | None, str, str]:
    """Newest CVSS version available, preferring NVD's primary score over the CNA's."""
    if not isinstance(metrics, dict):
        return None, "", ""
    for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
        items = metrics.get(key)
        if not isinstance(items, list) or not items:
            continue
        ordered = sorted((m for m in items if isinstance(m, dict)), key=lambda m: m.get("type") != "Primary")
        for m in ordered:
            data = m.get("cvssData")
            if not isinstance(data, dict):
                continue
            score = as_float(data.get("baseScore"))
            if score is not None and 0 <= score <= 10:
                sev = data.get("baseSeverity") or m.get("baseSeverity") or ""
                return score, text(sev, 20).upper(), text(data.get("vectorString"), 120)
    return None, "", ""


def parse_cves(data: object) -> tuple[list[NvdCve], int]:
    """Returns (cves, totalResults). Rejected CVEs are dropped."""
    if not isinstance(data, dict):
        return [], 0
    total = data.get("totalResults")
    out: list[NvdCve] = []
    for item in (data.get("vulnerabilities") if isinstance(data.get("vulnerabilities"), list) else [])[:MAX_RECORDS]:
        cve = item.get("cve") if isinstance(item, dict) else None
        if not isinstance(cve, dict) or not is_cve(cve.get("id")):
            continue
        status = text(cve.get("vulnStatus"), 40)
        if status.lower() == "rejected":
            continue
        desc = ""
        for d in cve.get("descriptions") if isinstance(cve.get("descriptions"), list) else []:
            if isinstance(d, dict) and d.get("lang") == "en":
                desc = text(d.get("value"))
                break
        score, sev, vec = _best_metric(cve.get("metrics"))
        tags = cve.get("cveTags") if isinstance(cve.get("cveTags"), list) else []
        out.append(
            NvdCve(
                cve=cve["id"],
                published=text(cve.get("published"), 32),
                description=desc,
                cvss=score,
                severity=sev,
                vector=vec,
                status=status,
                disputed="disputed" in [str(t).lower() for t in tags],
                last_modified=text(cve.get("lastModified"), 32),
            )
        )
    return out, total if isinstance(total, int) else len(out)


def parse_cpes(data: object) -> tuple[list[CpeProduct], int]:
    if not isinstance(data, dict):
        return [], 0
    out: list[CpeProduct] = []
    for item in (data.get("products") if isinstance(data.get("products"), list) else [])[:MAX_RECORDS]:
        c = item.get("cpe") if isinstance(item, dict) else None
        if not isinstance(c, dict) or not cpelib.is_cpe(c.get("cpeName")):
            continue
        title = ""
        for t in c.get("titles") if isinstance(c.get("titles"), list) else []:
            if isinstance(t, dict) and t.get("lang") == "en":
                title = text(t.get("title"), 200)
                break
        out.append(CpeProduct(c["cpeName"], title, bool(c.get("deprecated"))))
    total = data.get("totalResults")
    return out, total if isinstance(total, int) else len(out)


class Nvd:
    """Thin wrapper holding the client, the optional API key and the rate limit."""

    def __init__(self, client, api_key: str | None = None):
        self.client = client
        self.api_key = api_key if api_key is not None else os.environ.get("NVD_API_KEY")
        if hasattr(client, "set_interval"):
            client.set_interval(HOST, 0.7 if self.api_key else 6.5)

    @property
    def headers(self) -> dict[str, str]:
        return {"apiKey": self.api_key} if self.api_key else {}

    def _get(self, url: str, params: dict, ttl: float):
        return self.client.get_json(url, params, ttl=ttl, headers=self.headers)

    def cves(self, *, cpe_name: str | None = None, virtual_match: str | None = None, pub_start: str | None = None, pub_end: str | None = None, limit: int = MAX_CVES_PER_QUERY) -> list[NvdCve]:
        out: list[NvdCve] = []
        start = 0
        while len(out) < limit:
            params = {"cpeName": cpe_name, "virtualMatchString": virtual_match, "pubStartDate": pub_start, "pubEndDate": pub_end, "resultsPerPage": PAGE, "startIndex": start}
            page, total = parse_cves(self._get(CVE_URL, params, 12 * 3600))
            out.extend(page)
            start += PAGE
            if start >= total or not page:
                break
        return out[:limit]

    def cves_for_cpe(self, cpe_name: str) -> list[NvdCve]:
        """CVEs affecting this exact CPE. Falls back to virtualMatchString if NVD does not know the name."""
        try:
            return self.cves(cpe_name=cpe_name)
        except FetchError as exc:
            if exc.status in (400, 404):
                return self.cves(virtual_match=cpe_name)
            raise

    def cves_modified(self, cpe_name: str, start: str, end: str, limit: int = MAX_CVES_PER_QUERY) -> list[NvdCve]:
        """CVEs for this exact CPE created or changed between two timestamps (NVD lastModStartDate/EndDate, at most 120 days apart).
        Falls back to virtualMatchString if NVD does not know the CPE name, like cves_for_cpe."""
        def run(match: dict) -> list[NvdCve]:
            out: list[NvdCve] = []
            idx = 0
            while len(out) < limit:
                params = {**match, "lastModStartDate": start, "lastModEndDate": end, "resultsPerPage": PAGE, "startIndex": idx}
                page, total = parse_cves(self._get(CVE_URL, params, 0))
                out.extend(page)
                idx += PAGE
                if idx >= total or not page:
                    break
            return out[:limit]
        try:
            return run({"cpeName": cpe_name})
        except FetchError as exc:
            if exc.status in (400, 404):
                return run({"virtualMatchString": cpe_name})
            raise

    def count_published(self, match: str, start: dt.date, end: dt.date) -> int:
        """CVE count for a vendor:product over a date span, in <=120 day windows (an NVD API rule)."""
        total = 0
        cur = start
        while cur < end:
            nxt = min(cur + dt.timedelta(days=WINDOW_DAYS), end)
            params = {
                "virtualMatchString": match,
                "pubStartDate": f"{cur.isoformat()}T00:00:00.000",
                "pubEndDate": f"{nxt.isoformat()}T23:59:59.999",
                "resultsPerPage": 1,
            }
            _, n = parse_cves(self._get(CVE_URL, params, 24 * 3600))
            total += n
            cur = nxt + dt.timedelta(days=1)
        return total

    def find_cpes(self, *, match: str | None = None, keyword: str | None = None, limit: int = 20) -> list[CpeProduct]:
        params = {"cpeMatchString": match, "keywordSearch": keyword, "resultsPerPage": limit}
        products, _ = parse_cpes(self._get(CPE_URL, params, 7 * 24 * 3600))
        return [p for p in products if not p.deprecated]
