"""Generic open-data adapter for breach / security-incident datasets (Socrata and CKAN).

State attorneys general and many cities publish notification datasets on Socrata
(`data.<state>.gov/resource/<id>.json`) or CKAN (`/api/3/action/datastore_search`).
Instead of one adapter per dataset, a source in intel/sources.yaml maps that
dataset's column names to ours:

    org_field          column holding the organisation name (matched against vendors)
    date_field         column holding the notice/filing date (also used to filter by age)
    description_fields columns joined into a one-line description (optional)
    url_field          column holding a link, plain text or a {url: ...} object (optional)
    url                static link used when there is no url_field (dataset page)

Config is trusted-ish (it is yours) but is still validated, because field names end up
in a query string. Data coming back is untrusted and capped.
"""

from __future__ import annotations

import datetime as dt
import re

from . import Disclosure
from ..feeds import text

FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,120}[a-z0-9])?$")
DATASET_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MAX_ROWS = 5000


def _check(cfg: dict) -> None:
    kind = cfg.get("type")
    if kind not in ("socrata", "ckan"):
        raise ValueError(f"source {cfg.get('id')}: type must be socrata or ckan")
    if not HOST_RE.match(str(cfg.get("domain", ""))):
        raise ValueError(f"source {cfg.get('id')}: bad domain")
    if not DATASET_RE.match(str(cfg.get("dataset", ""))):
        raise ValueError(f"source {cfg.get('id')}: bad dataset id")
    for key in ("org_field", "date_field", "url_field"):
        if cfg.get(key) is not None and not FIELD_RE.match(str(cfg[key])):
            raise ValueError(f"source {cfg.get('id')}: bad {key}")
    for f in cfg.get("description_fields") or []:
        if not FIELD_RE.match(str(f)):
            raise ValueError(f"source {cfg.get('id')}: bad description field {f!r}")
    if not cfg.get("org_field") or not cfg.get("date_field"):
        raise ValueError(f"source {cfg.get('id')}: org_field and date_field are required")


def _date(value: object) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse(rows: object, cfg: dict) -> list[Disclosure]:
    out: list[Disclosure] = []
    for row in (rows if isinstance(rows, list) else [])[:MAX_ROWS]:
        if not isinstance(row, dict):
            continue
        org = text(row.get(cfg["org_field"]), 200)
        if not org:
            continue
        parts = []
        for f in cfg.get("description_fields") or []:
            v = text(row.get(f), 120)
            if v:
                parts.append(f"{f}: {v}")
        url = str(cfg.get("url") or "")
        uf = cfg.get("url_field")
        if uf:
            raw = row.get(uf)
            raw = raw.get("url") if isinstance(raw, dict) else raw
            if isinstance(raw, str) and raw.startswith("https://"):
                url = text(raw, 400)
        out.append(Disclosure(str(cfg.get("level", "state")), str(cfg["id"]), org, _date(row.get(cfg["date_field"])), "; ".join(parts), url))
    return out


def fetch(client, cfg: dict, since: dt.date, limit: int = 2000) -> list[Disclosure]:
    _check(cfg)
    domain, dataset, date_field = cfg["domain"], cfg["dataset"], cfg["date_field"]
    if cfg["type"] == "socrata":
        params = {"$where": f"{date_field} >= '{since.isoformat()}T00:00:00'", "$order": f"{date_field} DESC", "$limit": limit}
        rows = client.get_json(f"https://{domain}/resource/{dataset}.json", params, ttl=6 * 3600)
    else:
        params = {"resource_id": dataset, "sort": f"{date_field} desc", "limit": limit}
        data = client.get_json(f"https://{domain}/api/3/action/datastore_search", params, ttl=6 * 3600)
        result = data.get("result") if isinstance(data, dict) else None
        rows = result.get("records") if isinstance(result, dict) else []
    return parse(rows, cfg)
