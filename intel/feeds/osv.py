"""OSV.dev: vulnerabilities by package ecosystem and version (npm, PyPI, ...).

NVD indexes products by CPE, which is a poor fit for npm and PyPI packages. OSV
aggregates the GitHub Advisory Database, PyPA, RustSec and others, keyed by
ecosystem + package + version, so it answers "is the MCP server I installed
affected" directly. Advisories usually carry a CVE alias, which lets KEV and EPSS
apply to them too.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import MAX_RECORDS, cvss, is_cve, text
from ..http import FetchError

BATCH_URL = "https://api.osv.dev/v1/querybatch"
VULN_URL = "https://api.osv.dev/v1/vulns/"
BATCH = 500
MAX_DETAIL = 400

# When an advisory has no scoreable CVSS v3 vector, only a coarse label (GitHub's
# severity). These midpoints are used only to rank, and the report marks them estimated.
SEVERITY_ESTIMATE = {"CRITICAL": 9.5, "HIGH": 8.0, "MODERATE": 5.5, "MEDIUM": 5.5, "LOW": 2.5}


@dataclass(frozen=True)
class OsvVuln:
    osv_id: str
    cves: tuple[str, ...]
    summary: str
    severity: str
    cvss: float | None
    cvss_estimated: bool
    published: str
    fixed: tuple[str, ...] = field(default=())


def parse_batch(data: object, n_queries: int) -> list[list[str]]:
    """One list of vulnerability ids per query, positionally aligned with the request."""
    results = data.get("results") if isinstance(data, dict) else None
    out: list[list[str]] = []
    for r in (results if isinstance(results, list) else [])[:n_queries]:
        vulns = r.get("vulns") if isinstance(r, dict) else None
        ids = [v["id"] for v in (vulns if isinstance(vulns, list) else []) if isinstance(v, dict) and isinstance(v.get("id"), str)]
        out.append([i[:60] for i in ids[:200]])
    out.extend([] for _ in range(n_queries - len(out)))
    return out


def parse_vuln(data: object) -> OsvVuln | None:
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        return None
    aliases = [a for a in (data.get("aliases") if isinstance(data.get("aliases"), list) else []) if is_cve(a)]
    if is_cve(data["id"]):
        aliases.append(data["id"])
    dbs = data.get("database_specific") if isinstance(data.get("database_specific"), dict) else {}
    sev = text(dbs.get("severity"), 20).upper()
    fixed: list[str] = []
    for aff in data.get("affected") if isinstance(data.get("affected"), list) else []:
        for rng in (aff.get("ranges") if isinstance(aff, dict) and isinstance(aff.get("ranges"), list) else []):
            for ev in rng.get("events") if isinstance(rng, dict) and isinstance(rng.get("events"), list) else []:
                if isinstance(ev, dict) and isinstance(ev.get("fixed"), str):
                    fixed.append(ev["fixed"][:40])
    score = next((cvss.base_score(x.get("score")) for x in (data.get("severity") if isinstance(data.get("severity"), list) else []) if isinstance(x, dict) and x.get("type") in ("CVSS_V3", "CVSS_V31")), None)
    estimated = score is None
    if score is None:
        score = SEVERITY_ESTIMATE.get(sev)
    return OsvVuln(
        osv_id=data["id"][:60],
        cves=tuple(sorted(set(aliases))),
        summary=text(data.get("summary"), 300),
        severity=sev,
        cvss=score,
        cvss_estimated=estimated and score is not None,
        published=text(data.get("published"), 32),
        fixed=tuple(sorted(set(fixed)))[:5],
    )


def query_batch(client, packages: list[tuple[str, str, str]]) -> list[list[str]]:
    """packages: (ecosystem, name, version). Returns vuln ids per package."""
    out: list[list[str]] = []
    for i in range(0, len(packages), BATCH):
        chunk = packages[i : i + BATCH]
        body = {"queries": [{"package": {"name": n, "ecosystem": e}, "version": v} for e, n, v in chunk]}
        out.extend(parse_batch(client.post_json(BATCH_URL, body, ttl=6 * 3600), len(chunk)))
    return out


def fetch_vulns(client, ids: list[str]) -> dict[str, OsvVuln]:
    out: dict[str, OsvVuln] = {}
    for vid in sorted(set(ids))[:MAX_DETAIL]:
        try:
            v = parse_vuln(client.get_json(VULN_URL + vid, ttl=24 * 3600))
        except FetchError:
            continue
        if v:
            out[vid] = v
    return out
