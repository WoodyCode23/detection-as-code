"""SEC EDGAR: Form 8-K Item 1.05, "Material Cybersecurity Incidents".

Since December 2023 US public companies must file Item 1.05 within four business
days of deciding an incident is material. It is the federal, legally mandated
disclosure channel for listed vendors. The filing's `items` field is structured, so
we filter on it rather than reading the text. The phrase in `q` only narrows the
candidate set the search index returns.

SEC fair-access rules require a descriptive User-Agent that identifies the caller
with a contact address. We read it from the SEC_USER_AGENT environment variable and
never ship one in the code.
"""

from __future__ import annotations

import datetime as dt

from . import Disclosure
from ..feeds import text

URL = "https://efts.sec.gov/LATEST/search-index"
FORMS = ("8-K", "8-K/A")  # queried separately: a comma list returns only the last form
ARCHIVE = "https://www.sec.gov/Archives/edgar/data"
PAGE = 100
MAX_PAGES = 5


def _display_name(names: object) -> str:
    if isinstance(names, list) and names and isinstance(names[0], str):
        return text(names[0], 200)
    return ""


def parse(data: object, source: str = "sec-edgar-8k-1-05") -> list[Disclosure]:
    hits = (data.get("hits") or {}).get("hits") if isinstance(data, dict) and isinstance(data.get("hits"), dict) else None
    out: list[Disclosure] = []
    for h in hits if isinstance(hits, list) else []:
        src = h.get("_source") if isinstance(h, dict) else None
        if not isinstance(src, dict):
            continue
        items = src.get("items")
        if not isinstance(items, list) or "1.05" not in [str(i) for i in items]:
            continue
        org = _display_name(src.get("display_names"))
        if not org:
            continue
        try:
            date = dt.date.fromisoformat(str(src.get("file_date"))[:10])
        except ValueError:
            date = None
        url = ""
        ciks, adsh, doc_id = src.get("ciks"), src.get("adsh"), str(h.get("_id", ""))
        if isinstance(ciks, list) and ciks and isinstance(adsh, str) and ":" in doc_id:
            fname = doc_id.split(":", 1)[1]
            if all(c.isalnum() or c in "-_." for c in fname) and str(ciks[0]).isdigit():
                url = f"{ARCHIVE}/{int(ciks[0])}/{adsh.replace('-', '')}/{fname}"
        out.append(
            Disclosure(
                level="federal",
                source=source,
                org=org,
                date=date,
                description=f"Form {text(src.get('form'), 10)} Item 1.05 material cybersecurity incident (accession {text(adsh, 30)})",
                url=url,
            )
        )
    return out


def fetch(client, user_agent: str, start: dt.date, end: dt.date, source: str = "sec-edgar-8k-1-05") -> list[Disclosure]:
    out: list[Disclosure] = []
    for form in FORMS:
        for page in range(MAX_PAGES):
            params = {"q": '"Item 1.05"', "forms": form, "dateRange": "custom", "startdt": start.isoformat(), "enddt": end.isoformat(), "from": page * PAGE}
            data = client.get_json(URL, params, ttl=6 * 3600, headers={"User-Agent": user_agent})
            out.extend(parse(data, source))
            hits = (data.get("hits") or {}).get("hits") if isinstance(data, dict) and isinstance(data.get("hits"), dict) else []
            if not isinstance(hits, list) or len(hits) < PAGE:
                break
    return out
