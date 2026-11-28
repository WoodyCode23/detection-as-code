"""Name normalisation and the editable alias table.

Vendor names arrive as "Microsoft Corporation" (registry publisher), "microsoft"
(CISA KEV), "Microsoft Corp." (SEC) and "Microsoft" (our vendor file). Matching
is exact on the normalised form, never a substring search, so "Oracle" does not
match "Oracle Credit Union" and "Go" does not match "Google".

Subsidiaries and rebrands are handled by aliases (in the vendors file, and in the
alias table below), not by fuzzy matching: an alias is a decision a human made.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ALIASES_PATH = Path(__file__).with_name("aliases.yaml")

# Legal-form words that carry no identity. "group" is deliberately NOT here:
# "Vanguard Group" and "Vanguard" differ unless a human says they are the same.
LEGAL_TOKENS = frozenset(
    {"inc", "incorporated", "llc", "llp", "lp", "ltd", "limited", "corp", "corporation", "co",
     "company", "plc", "gmbh", "ag", "sa", "nv", "bv", "oy", "ab", "holdings", "holding", "the"}
)
MAX_NAME_LEN = 300

_PAREN = re.compile(r"\([^)]*\)")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def norm_name(text: object) -> str:
    """Lowercase, ASCII-fold, drop (parentheticals) and legal suffixes; tokens joined by a space."""
    if not isinstance(text, str):
        return ""
    s = unicodedata.normalize("NFKD", text[:MAX_NAME_LEN]).encode("ascii", "ignore").decode("ascii").lower()
    s = _PAREN.sub(" ", s).replace("&", " and ")
    tokens = [t for t in _NON_ALNUM.split(s) if t]
    tokens = [t for t in tokens if t not in LEGAL_TOKENS]
    return " ".join(tokens)


def name_matches(org: object, names: list[str] | set[str]) -> bool:
    """True when the organisation, normalised, equals any normalised name. Exact token match only."""
    n = norm_name(org)
    return bool(n) and any(n == norm_name(x) for x in names)


@dataclass
class ProductRule:
    pattern: re.Pattern
    vendor: str
    product: str
    ecosystem: str | None = None


@dataclass
class Aliases:
    """Editable table: publisher spellings to one canonical vendor, product names to CPE vendor:product."""

    vendors: dict[str, str] = field(default_factory=dict)  # normalised spelling -> canonical vendor key
    products: list[ProductRule] = field(default_factory=list)

    def canonical_vendor(self, name: object) -> str:
        n = norm_name(name)
        if not n:
            return ""
        return self.vendors.get(n) or n.replace(" ", "_")

    def match_product(self, name: object) -> ProductRule | None:
        n = norm_name(name)
        for rule in self.products:
            if rule.pattern.search(n):
                return rule
        return None


def load_aliases(path: Path | None = None) -> Aliases:
    p = Path(path) if path else ALIASES_PATH
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out = Aliases()
    for canonical, spellings in (data.get("vendors") or {}).items():
        out.vendors[norm_name(canonical)] = str(canonical)
        for sp in spellings or []:
            out.vendors[norm_name(sp)] = str(canonical)
    for rule in data.get("products") or []:
        try:
            out.products.append(
                ProductRule(re.compile(str(rule["match"])), str(rule["vendor"]), str(rule["product"]), rule.get("ecosystem"))
            )
        except (KeyError, re.error) as exc:
            raise ValueError(f"bad product rule in {p}: {rule!r}: {exc}") from exc
    return out


_VERSION_JUNK = re.compile(r"^\d+:")  # Debian epoch


def clean_version(raw: object) -> str:
    """Upstream version from a package manager version: '1:9.6p1-3ubuntu13.5' -> '9.6p1'."""
    if not isinstance(raw, str):
        return ""
    v = _VERSION_JUNK.sub("", raw.strip()[:80])
    v = re.split(r"[-+~]", v, maxsplit=1)[0] if re.match(r"^\d", v) else v
    return v.strip()
