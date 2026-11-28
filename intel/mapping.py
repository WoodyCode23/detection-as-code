"""Automated stack mapping: inventory JSON from the collectors into a stack file.

Pipeline per inventory (one host):

1. Normalise each installed package: publisher to canonical vendor, name to a
   vendor:product via the alias table (intel/aliases.yaml).
2. Propose a CPE 2.3 string. Alias-table hits are trusted. Otherwise ask the NVD CPE
   dictionary (cpeMatchString, then keywordSearch), cached on disk, within a lookup
   budget so a laptop with 300 programs does not need 30 minutes of rate-limited calls.
3. Merge into the stack file. Entries from earlier inventory runs are replaced; entries
   a human wrote (source: manual) and the asset's exposure/criticality are kept.
4. Anything not matched is kept with a `review:` note so a human decides, instead of
   being silently dropped or silently guessed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import cpe as cpelib
from .feeds.nvd import Nvd
from .http import FetchError
from .model import Asset, Software
from .normalize import Aliases, clean_version, norm_name

MAX_PACKAGES = 20000
NOISE_WORDS = frozenset({"x64", "x86", "amd64", "bit", "64bit", "32bit", "edition", "version", "setup", "installer"})
SCHEMA = "intel-inventory/1"

# Windows build -> NVD OS product. Builds not listed are marked for review.
WINDOWS_BUILDS = {
    "19045": ("windows_10_22h2", "Windows 10 22H2"),
    "22000": ("windows_11_21h2", "Windows 11 21H2"),
    "22621": ("windows_11_22h2", "Windows 11 22H2"),
    "22631": ("windows_11_23h2", "Windows 11 23H2"),
    "26100": ("windows_11_24h2", "Windows 11 24H2"),
    "26200": ("windows_11_25h2", "Windows 11 25H2"),
}


class InventoryError(ValueError):
    pass


def load_inventory(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"{path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise InventoryError(f"{path}: not an {SCHEMA} file (run the collectors in intel/collectors/)")
    host = data.get("host")
    if not isinstance(host, str) or not host.strip() or len(host) > 120:
        raise InventoryError(f"{path}: missing host")
    sw = data.get("software")
    if not isinstance(sw, list):
        raise InventoryError(f"{path}: software must be a list")
    data["software"] = [s for s in sw[:MAX_PACKAGES] if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip()]
    return data


def os_software(inv: dict) -> tuple[str, Software | None]:
    """(os label, OS software entry with a CPE when we can name one)."""
    os_info = inv.get("os") if isinstance(inv.get("os"), dict) else {}
    family = str(os_info.get("family", "")).lower()
    name = str(os_info.get("name", "") or family)[:80]
    if family == "windows":
        build = str(os_info.get("build", "")).split(".")[0]
        if build in WINDOWS_BUILDS:
            prod, label = WINDOWS_BUILDS[build]
            return label, Software("microsoft", prod, str(os_info.get("version", "")), cpelib.make_cpe("microsoft", prod, "-", "o"), source="inventory")
        return name, Software("microsoft", name or "windows", str(os_info.get("version", "")), None, source="inventory", review=f"unknown Windows build {build!r}: add the NVD OS CPE by hand")
    ident, ver = str(os_info.get("id", "")).lower(), str(os_info.get("version_id", ""))
    table = {"ubuntu": ("canonical", "ubuntu_linux"), "debian": ("debian", "debian_linux")}
    if ident in table and ver:
        vendor, prod = table[ident]
        return f"{name}", Software(vendor, prod, ver, cpelib.make_cpe(vendor, prod, ver, "o"), source="inventory")
    return name, None


@dataclass
class MapStats:
    total: int = 0
    alias_hits: int = 0
    nvd_hits: int = 0
    review: int = 0
    dropped: int = 0
    lookups: int = 0


class Mapper:
    def __init__(self, aliases: Aliases, nvd: Nvd | None, lookup_limit: int = 25):
        self.aliases, self.nvd, self.limit = aliases, nvd, lookup_limit
        self.stats = MapStats()

    def propose_cpe(self, vendor: str, product: str) -> str | None:
        """vendor:product CPE (version wildcard) from the NVD dictionary, or None.

        Publishers rarely match the CPE vendor exactly ("Adobe Systems Incorporated" is
        `adobe`), so a hit may come from the whole canonical vendor or from its first
        word. The product is searched by its cleaned name, never by free text.
        """
        if not self.nvd or self.stats.lookups >= self.limit:
            return None
        words = [w for w in norm_name(product).split() if not w.isdigit() and w not in NOISE_WORDS]
        if not words:
            return None
        vendor_slugs = {cpelib.slug(vendor), cpelib.slug(vendor.split("_")[0])} - {""}
        self.stats.lookups += 1
        try:
            for v in sorted(vendor_slugs):
                p = "_".join(words)
                if self.nvd.find_cpes(match=f"cpe:2.3:a:{v}:{p}:*", limit=1):
                    return cpelib.make_cpe(v, p)
            if self.stats.lookups >= self.limit:
                return None
            self.stats.lookups += 1
            hits = self.nvd.find_cpes(keyword=" ".join(words), limit=40)
        except FetchError:
            return None
        counts: dict[tuple[str, str], int] = {}
        for h in hits:
            hv, hp = cpelib.cpe_vendor_product(h.cpe_name)
            if hv in vendor_slugs:
                counts[(hv, hp)] = counts.get((hv, hp), 0) + 1
        if not counts:
            return None
        hv, hp = max(counts, key=counts.get)
        return cpelib.make_cpe(hv, hp)

    def software(self, item: dict, is_linux: bool, include_unmatched: bool) -> Software | None:
        self.stats.total += 1
        name = str(item["name"])[:200]
        publisher = str(item.get("publisher") or "")[:200]
        raw_version = str(item.get("version") or "")
        version = clean_version(raw_version) if is_linux else raw_version.strip()[:80]
        rule = self.aliases.match_product(name)
        if rule:
            self.stats.alias_hits += 1
            # For an ecosystem rule, `product` is the package name OSV is asked about.
            return Software(rule.vendor, rule.product, version,
                            None if rule.ecosystem else cpelib.make_cpe(rule.vendor, rule.product),
                            rule.ecosystem, rule.product if rule.ecosystem else None, "inventory")
        if is_linux and not include_unmatched:
            self.stats.dropped += 1
            return None
        vendor = self.aliases.canonical_vendor(publisher) if publisher else ""
        cpe = self.propose_cpe(vendor, name) if vendor else None
        if cpe:
            self.stats.nvd_hits += 1
            return Software(vendor, name, version, cpe, source="inventory")
        self.stats.review += 1
        return Software(vendor, name, version, None, source="inventory", review="no CPE match: add one by hand, or delete this entry if it is not worth tracking")


def inventory_to_asset(inv: dict, mapper: Mapper, include_unmatched: bool = False) -> Asset:
    os_info = inv.get("os") if isinstance(inv.get("os"), dict) else {}
    is_linux = str(os_info.get("family", "")).lower() == "linux"
    label, os_sw = os_software(inv)
    asset = Asset(name=str(inv["host"]).strip(), kind="server" if is_linux else "workstation", os=label)
    if os_sw:
        asset.software.append(os_sw)
    for item in inv["software"]:
        sw = mapper.software(item, is_linux, include_unmatched)
        if sw:
            asset.software.append(sw)
    return asset


def merge(existing: list[Asset], new: Asset) -> list[Asset]:
    """Replace the inventory-sourced software of a known asset; keep everything a human set."""
    for a in existing:
        if a.name.lower() == new.name.lower():
            a.os = new.os or a.os
            manual = [s for s in a.software if s.source != "inventory"]
            a.software = manual + new.software
            return existing
    return existing + [new]


def dump_stack(assets: list[Asset]) -> str:
    def sw_dict(s: Software) -> dict:
        d = {"vendor": s.vendor, "product": s.product, "version": s.version, "cpe": s.cpe, "ecosystem": s.ecosystem,
             "package": s.package, "source": s.source if s.source != "manual" else None, "review": s.review}
        return {k: v for k, v in d.items() if v not in (None, "")}

    doc = {"assets": [
        {"name": a.name, "kind": a.kind, "os": a.os, "exposure": a.exposure, "criticality": a.criticality,
         "software": [sw_dict(s) for s in a.software]}
        for a in assets
    ]}
    header = "# Written by `python -m intel map`. Comments are not preserved on re-map.\n# Set exposure and criticality by hand; entries with `review:` need a decision.\n"
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120)
