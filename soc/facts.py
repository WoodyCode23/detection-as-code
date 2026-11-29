"""The facts pack: everything the team knows about a finding before any model speaks. Built by code only.

Inputs: a CVE id (NVD record, CVSS vector, CWE, CISA KEV, EPSS through the intel adapters) or a watch event, plus the
company profile. Output: one JSON-able dict, written to facts.json. Nothing here calls a model, and nothing fetches
exploit code: exploitation evidence is metadata only (KEV flag, EPSS, a count of references NVD tags as exploit).

`client` is anything with get_json(url, params=None, ttl=0, headers=None) like intel.http.Client. Tests and the
--fixtures option use FixtureClient, which reads files and never touches the network.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

from company import Profile
from intel import cpe as cpelib
from intel.feeds import epss as epss_feed
from intel.feeds import is_cve, kev as kev_feed, nvd as nvd_feed, text
from intel.http import FetchError

from . import cvss, versions

MAX_DESCRIPTION = 4000
WATCH_CVE_KINDS = ("cve", "new_cve", "kev_added", "cve_published")
WATCH_DISCLOSURE_KINDS = ("disclosure", "vendor_disclosure", "advisory")


class FactsError(ValueError):
    pass


class FixtureClient:
    """Reads feed responses from a directory: nvd/<CVE>.json, kev.json, epss.json. No network.

    nvd/<CVE>.json is the NVD CVE API 2.0 response body for that id. kev.json is the CISA KEV catalog. epss.json is a
    FIRST EPSS response (its `data` list may hold many CVEs; the request's cve parameter filters it)."""

    def __init__(self, directory: Path | str):
        self.dir = Path(directory)

    def _load(self, rel: str):
        p = self.dir / rel
        if not p.is_file():
            raise FetchError(f"no fixture {rel}", status=404)
        return json.loads(p.read_text(encoding="utf-8"))

    def get_json(self, url: str, params: dict | None = None, ttl: float = 0, headers: dict | None = None):
        params = params or {}
        if url == nvd_feed.CVE_URL:
            cve = str(params.get("cveId", ""))
            if not is_cve(cve):
                raise FetchError("bad cve id", status=400)
            return self._load(f"nvd/{cve}.json")
        if url == kev_feed.URL:
            return self._load("kev.json")
        if url == epss_feed.URL:
            doc = self._load("epss.json")
            wanted = set(str(params.get("cve", "")).split(","))
            return {**doc, "data": [r for r in doc.get("data", []) if r.get("cve") in wanted]}
        raise FetchError(f"no fixture for {url}", status=404)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def case_id_for(cve: str | None = None, event: dict | None = None) -> str:
    if cve:
        return "case-" + cve.lower()
    basis = json.dumps(event or {}, sort_keys=True)
    return "case-disc-" + hashlib.sha256(basis.encode()).hexdigest()[:10]


# ----------------------------------------------------------------------------------------------- NVD record
def _en(items) -> str:
    for d in items if isinstance(items, list) else []:
        if isinstance(d, dict) and d.get("lang") == "en":
            return text(d.get("value"), MAX_DESCRIPTION)
    return ""


def parse_cwes(cve: dict) -> list[str]:
    out: list[str] = []
    for w in cve.get("weaknesses") if isinstance(cve.get("weaknesses"), list) else []:
        for d in (w.get("description") if isinstance(w, dict) else None) or []:
            v = d.get("value") if isinstance(d, dict) else None
            if isinstance(v, str) and re.match(r"^CWE-\d+$", v) and v not in out:
                out.append(v)
    return out


def parse_ranges(cve: dict) -> list[dict]:
    """The vulnerable CPE matches with their version bounds: [{vendor, product, version, start_incl, ...}]."""
    out: list[dict] = []
    for cfg in cve.get("configurations") if isinstance(cve.get("configurations"), list) else []:
        for node in (cfg.get("nodes") if isinstance(cfg, dict) else None) or []:
            for m in (node.get("cpeMatch") if isinstance(node, dict) else None) or []:
                if not isinstance(m, dict) or m.get("vulnerable") is not True or not cpelib.is_cpe(m.get("criteria")):
                    continue
                vendor, product = cpelib.cpe_vendor_product(m["criteria"])
                parts = cpelib.split_cpe(m["criteria"])
                exact = parts[5] if parts[5] not in ("*", "-") else ""
                out.append({"vendor": vendor, "product": product, "version": exact,
                            "start_incl": str(m.get("versionStartIncluding") or ""), "start_excl": str(m.get("versionStartExcluding") or ""),
                            "end_incl": str(m.get("versionEndIncluding") or ""), "end_excl": str(m.get("versionEndExcluding") or "")})
    return out


def exploit_reference_count(cve: dict) -> int:
    n = 0
    for ref in cve.get("references") if isinstance(cve.get("references"), list) else []:
        tags = ref.get("tags") if isinstance(ref, dict) else None
        if isinstance(tags, list) and any(str(t).lower() == "exploit" for t in tags):
            n += 1
    return n


def fetch_nvd(client, cve_id: str) -> dict | None:
    """The raw `cve` object for one id, or None when NVD has no such record."""
    try:
        data = client.get_json(nvd_feed.CVE_URL, {"cveId": cve_id}, ttl=12 * 3600)
    except FetchError as exc:
        if exc.status in (400, 404):
            return None
        raise
    for item in (data.get("vulnerabilities") if isinstance(data, dict) else None) or []:
        c = item.get("cve") if isinstance(item, dict) else None
        if isinstance(c, dict) and c.get("id") == cve_id:
            return c
    return None


# ----------------------------------------------------------------------------------------------- asset matching
def _same(a: str, b: str) -> bool:
    return cpelib.slug(a) == cpelib.slug(b)


def match_assets(profile: Profile, ranges: list[dict]) -> list[dict]:
    """Company software that the CVE's CPE matches name (vendor and product), with a code verdict on the version.

    version_status: in_range (affected version), out_of_range, or unknown (a version or bound that cannot be read, or
    no version bound at all and no exact version, which NVD uses for 'every version')."""
    out: list[dict] = []
    for a in profile.assets:
        for sw in a["software"]:
            sw_vendor, sw_product = (cpelib.cpe_vendor_product(sw["cpe"]) if sw.get("cpe") else (sw["vendor"], sw["product"]))
            hits = [r for r in ranges if _same(r["vendor"], sw_vendor) and _same(r["product"], sw_product)]
            if not hits:
                continue
            verdict, used = "out_of_range", hits[0]
            for r in hits:
                if r["version"]:
                    c = versions.compare(sw["version"], r["version"])
                    v = None if c is None else c == 0
                else:
                    v = versions.in_range(sw["version"], r["start_incl"], r["start_excl"], r["end_incl"], r["end_excl"])
                if v is True:
                    verdict, used = "in_range", r
                    break
                if v is None and verdict != "in_range":
                    verdict, used = "unknown", r
            out.append(_asset_row(a, sw, verdict, used))
    return out


def _asset_row(a: dict, sw: dict, verdict: str, used: dict | None) -> dict:
    return {"asset": a["id"], "role": a["role"], "zone": a["zone"], "exposure": a["exposure"], "criticality": a["criticality"],
            "owner_team": a["owner_team"],
            "software": {"vendor": sw["vendor"], "product": sw["product"], "version": sw["version"]},
            "version_status": verdict,
            "matched_range": {k: v for k, v in (used or {}).items() if k in ("start_incl", "start_excl", "end_incl", "end_excl", "version") and v}}


def match_by_text(profile: Profile, needle: str) -> list[dict]:
    """Disclosures without a CVE: company software whose vendor or product name appears in the text. The version is
    unknown, so every hit is `unknown` for the checker and the analyst."""
    low = needle.lower()
    out: list[dict] = []
    for a in profile.assets:
        for sw in a["software"]:
            names = {sw["vendor"].lower().replace("_", " "), sw["product"].lower().replace("_", " ")}
            if any(len(n) >= 4 and n in low for n in names):
                out.append(_asset_row(a, sw, "unknown", None))
    return out


# ----------------------------------------------------------------------------------------------- the pack
def build_cve_facts(cve_id: str, profile: Profile, client, now: str | None = None, event: dict | None = None) -> dict:
    if not is_cve(cve_id):
        raise FactsError(f"not a CVE id: {cve_id!r}")
    now = now or utc_now()
    record = fetch_nvd(client, cve_id)
    notes: list[str] = []
    if record is None:
        notes.append("NVD has no record for this id yet: the advisory text is missing, so every precondition rests on what the event says")
        nvd_doc: dict = {"found": False, "description": "", "published": "", "status": ""}
        vector, score, severity = "", None, ""
        cwes: list[str] = []
        ranges: list[dict] = []
        exploit_refs = 0
    else:
        parsed, _ = nvd_feed.parse_cves({"vulnerabilities": [{"cve": record}], "totalResults": 1})
        p = parsed[0] if parsed else None
        nvd_doc = {"found": True, "description": _en(record.get("descriptions")), "published": text(record.get("published"), 32),
                   "status": text(record.get("vulnStatus"), 40), "disputed": bool(p and p.disputed)}
        vector, score, severity = (p.vector, p.cvss, p.severity) if p else ("", None, "")
        cwes, ranges, exploit_refs = parse_cwes(record), parse_ranges(record), exploit_reference_count(record)
    kev_row = None
    try:
        for e in kev_feed.parse(kev_feed.fetch(client)):
            if e.cve == cve_id:
                kev_row = {"in_kev": True, "name": e.name, "date_added": str(e.date_added or ""), "due_date": str(e.due_date or ""),
                           "ransomware_use": e.ransomware, "vendor": e.vendor, "product": e.product}
                break
    except FetchError as exc:
        notes.append(f"CISA KEV could not be read ({exc}): treat KEV status as unknown")
        kev_row = {"in_kev": None}
    kev_row = kev_row or {"in_kev": False}
    epss_row = None
    try:
        e = epss_feed.fetch(client, [cve_id]).get(cve_id)
        epss_row = {"probability": e.probability, "percentile": e.percentile} if e else None
    except FetchError as exc:
        notes.append(f"EPSS could not be read ({exc})")
    assets = match_assets(profile, ranges)
    if not assets:
        notes.append("no company software matches the CPE data in the NVD record")
    return {
        "case_id": case_id_for(cve_id), "kind": "cve", "cve": cve_id, "generated": now,
        "event": event or {}, "company": profile.name,
        "nvd": nvd_doc,
        "cvss": {"score": score, "severity": severity, "vector": vector, **cvss.parse_vector(vector),
                 "derived": {"attack_vector": cvss.attack_vector(vector), "privileges_required": cvss.privileges(vector),
                             "user_interaction": cvss.user_interaction(vector)}},
        "cwe": cwes,
        "kev": kev_row,
        "epss": epss_row,
        "exploit_metadata": {"nvd_exploit_tagged_references": exploit_refs,
                             "note": "metadata only: no exploit code is fetched, stored or run"},
        "affected_ranges": ranges,
        "affected_assets": assets,
        "notes": notes,
    }


def build_disclosure_facts(event: dict, profile: Profile, now: str | None = None) -> dict:
    now = now or utc_now()
    title, summary = text(event.get("title"), 300), text(event.get("summary") or event.get("description"), MAX_DESCRIPTION)
    vendor = text(event.get("vendor"), 120)
    cves = [c for c in (event.get("cves") or []) if is_cve(c)]
    assets = match_by_text(profile, " ".join([vendor, title, summary, text(event.get("product"), 120)]))
    return {
        "case_id": case_id_for(event=event), "kind": "disclosure", "cve": cves[0] if cves else "", "generated": now,
        "event": {k: (v if isinstance(v, (str, int, float, bool)) else None) for k, v in event.items() if k in ("kind", "ts", "source", "vendor", "product", "title")},
        "company": profile.name,
        "disclosure": {"vendor": vendor, "title": title, "summary": summary, "related_cves": cves},
        "nvd": {"found": False, "description": summary, "published": text(event.get("ts"), 32), "status": "disclosure"},
        "cvss": {"score": None, "severity": "", "vector": "", "derived": {"attack_vector": "unknown", "privileges_required": "unknown", "user_interaction": "unknown"}},
        "cwe": [], "kev": {"in_kev": False}, "epss": None,
        "exploit_metadata": {"nvd_exploit_tagged_references": 0, "note": "metadata only: no exploit code is fetched, stored or run"},
        "affected_ranges": [], "affected_assets": assets,
        "notes": ["a vendor disclosure without a CVE: versions are unknown, so the checker cannot rule a version in or out"],
    }


def build_facts(source: str | dict, profile: Profile, client, now: str | None = None) -> dict:
    """source: a CVE id, or a watch event dict (see soc/watch.py for the fields)."""
    if isinstance(source, str):
        return build_cve_facts(source.strip().upper(), profile, client, now)
    event = source
    cve = next((str(event[k]).upper() for k in ("cve", "cve_id", "id") if is_cve(str(event.get(k, "")).upper())), "")
    if cve and event.get("kind", "cve") in WATCH_CVE_KINDS:
        return build_cve_facts(cve, profile, client, now, event={k: v for k, v in event.items() if isinstance(v, (str, int, float, bool))})
    return build_disclosure_facts(event, profile, now)
