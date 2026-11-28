"""Public security-incident disclosures, by level of government.

federal  SEC 8-K Item 1.05 (material cybersecurity incidents); HHS OCR is a documented stub
state    state attorney-general breach notification datasets (structured open data)
local    any city/county/state open-data dataset, added by config (intel/sources.yaml)

What is matched: the structured organisation field of each record (the filer, the
reporting company), by exact normalised name against a vendor's name and aliases.
The free text of the notice is never searched for vendor names.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..http import FetchError
from ..model import Vendor
from ..normalize import name_matches

SOURCES_PATH = Path(__file__).resolve().parent.parent / "sources.yaml"
LEVELS = ("federal", "state", "local")


@dataclass(frozen=True)
class Disclosure:
    level: str
    source: str
    org: str
    date: dt.date | None
    description: str
    url: str

    @property
    def key(self) -> str:
        return f"{self.source}|{self.org}|{self.date}"


@dataclass(frozen=True)
class SourceResult:
    source: str
    level: str
    status: str  # ok | skipped | error
    message: str
    count: int = 0


def load_sources(path: Path | None = None) -> dict:
    data = yaml.safe_load(Path(path or SOURCES_PATH).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ValueError("sources.yaml needs a top-level 'sources' list")
    return data


def collect(client, config: dict, since: dt.date, today: dt.date | None = None, env: dict | None = None) -> tuple[list[Disclosure], list[SourceResult]]:
    """Run every enabled source. A failing source is reported and never stops the others."""
    from . import edgar, hhs, opendata  # late import: these import this module's dataclasses

    env = os.environ if env is None else env
    today = today or dt.date.today()
    found: list[Disclosure] = []
    results: list[SourceResult] = []
    for src in config.get("sources", []):
        if not isinstance(src, dict) or src.get("enabled", True) is False:
            continue
        sid, level, kind = str(src.get("id", "?")), str(src.get("level", "")), str(src.get("type", ""))
        if level not in LEVELS:
            results.append(SourceResult(sid, level, "error", f"level must be one of {', '.join(LEVELS)}"))
            continue
        try:
            if kind == "edgar_8k_item_105":
                ua = env.get("SEC_USER_AGENT", "").strip()
                if not ua:
                    results.append(SourceResult(sid, level, "skipped", "SEC_USER_AGENT is not set; SEC requires a descriptive User-Agent with a contact (e.g. 'Name name@example.org'), so the source is skipped"))
                    continue
                rows = edgar.fetch(client, ua, since, today, sid)
            elif kind in ("socrata", "ckan"):
                rows = opendata.fetch(client, src, since)
            elif kind == "hhs_ocr_stub":
                rows = hhs.fetch(client)
                results.append(SourceResult(sid, level, "skipped", hhs.REASON))
                continue
            else:
                results.append(SourceResult(sid, level, "error", f"unknown source type {kind!r}"))
                continue
        except (FetchError, ValueError) as exc:
            results.append(SourceResult(sid, level, "error", str(exc)))
            continue
        rows = [r for r in rows if r.date is None or r.date >= since]
        found.extend(rows)
        results.append(SourceResult(sid, level, "ok", f"{len(rows)} records since {since}", len(rows)))
    return found, results


def match_vendors(disclosures: list[Disclosure], vendors: list[Vendor]) -> list[tuple[Disclosure, Vendor]]:
    """Exact normalised match of a disclosure's organisation against vendor names and aliases."""
    out: list[tuple[Disclosure, Vendor]] = []
    for d in disclosures:
        for v in vendors:
            if name_matches(d.org, v.all_names()):
                out.append((d, v))
    return out
