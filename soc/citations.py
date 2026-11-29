"""Resolve a cited fact. A model that judges a precondition must name a fact that really exists; code looks it up.

Reference forms (case-sensitive ids, dotted paths, list items by index or, for software, by product name):
  facts.kev.in_kev                       a path into the facts pack
  facts.affected_assets.0.version_status
  asset:wms-app-01.zone                  a path into one asset of the company profile
  asset:file-srv-01.software.samba.config.spoolss_enabled
  control:ctl-waf                        one control
  zone:dmz                               one zone
  policy.patch_sla_days.Act              the organisation section of the profile
"""

from __future__ import annotations

from company import Profile

_MISSING = object()


def _walk(node, parts: list[str]):
    for part in parts:
        if isinstance(node, dict):
            if part in node:
                node = node[part]
                continue
            return _MISSING
        if isinstance(node, list):
            if part.isdigit() and int(part) < len(node):
                node = node[int(part)]
                continue
            hit = next((i for i in node if isinstance(i, dict) and str(i.get("product", i.get("id", ""))).lower() == part.lower()), _MISSING)
            if hit is _MISSING:
                return _MISSING
            node = hit
            continue
        return _MISSING
    return node


def resolve(ref: str, facts: dict, profile: Profile):
    """(found, value). Never raises on a bad reference."""
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 200:
        return False, None
    ref = ref.strip()
    if ref.startswith("facts."):
        v = _walk(facts, ref[len("facts."):].split("."))
    elif ref.startswith("policy."):
        v = _walk(profile.organisation, ref[len("policy."):].split("."))
    elif ref.startswith(("asset:", "control:", "zone:")):
        kind, rest = ref.split(":", 1)
        ident, _, tail = rest.partition(".")
        if kind == "asset":
            base = profile.asset(ident)
        elif kind == "control":
            base = next((c for c in profile.data["controls"] if c["id"] == ident), None)
        else:
            base = next((z for z in profile.data["zones"] if z["id"] == ident), None)
        v = _MISSING if base is None else (_walk(base, tail.split(".")) if tail else base)
    else:
        return False, None
    return (False, None) if v is _MISSING else (True, v)
