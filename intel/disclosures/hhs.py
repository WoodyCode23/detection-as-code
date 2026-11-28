"""HHS OCR breach portal ("wall of shame"): documented stub.

The portal (ocrportal.hhs.gov/ocr/breach) lists healthcare breaches affecting 500 or
more people. As of 2026-11 it is a JavaServer Faces form: the CSV export is a
session-bound button (ViewState token) rather than a stable URL, and no documented
API exists. Scraping a ViewState form is brittle and not "structured and
authoritative" in the sense this module requires, so it is not implemented.

If HHS publishes a stable download or API, implement fetch() to return
Disclosure(level="federal", ...) rows and set `enabled: true` in sources.yaml.
"""

from __future__ import annotations

from . import Disclosure

REASON = "no stable machine-readable export found (JSF session-bound CSV button); documented stub, see intel/disclosures/hhs.py"


def fetch(client) -> list[Disclosure]:
    return []
