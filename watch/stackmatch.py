"""What the stack contains, indexed for the detectors. Reuses the intel model, CPE helpers and name matching."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from intel import cpe as cpelib
from intel import lifecycle
from intel.model import Asset, Vendor
from intel.normalize import Aliases, name_matches

from .events import clean


@dataclass
class StackIndex:
    assets: list[Asset]
    vendors: list[Vendor]
    aliases: Aliases
    today: dt.date = field(default_factory=dt.date.today)

    def cpes(self) -> dict[str, list[str]]:
        """Version-pinned CPE name -> asset names. Software without a concrete version is left out (NVD cannot match it)."""
        out: dict[str, list[str]] = {}
        for a in self.assets:
            for sw in a.software:
                if not sw.cpe or sw.ecosystem:
                    continue
                pinned = cpelib.with_version(sw.cpe, sw.version)
                if cpelib.split_cpe(pinned)[5] == "*":
                    continue
                out.setdefault(pinned, [])
                if a.name not in out[pinned]:
                    out[pinned].append(a.name)
        return out

    def packages(self, ecosystems) -> dict[tuple[str, str, str], list[str]]:
        out: dict[tuple[str, str, str], list[str]] = {}
        for a in self.assets:
            for sw in a.software:
                if sw.ecosystem in ecosystems and sw.package and sw.version:
                    lst = out.setdefault((sw.ecosystem, sw.package, sw.version), [])
                    if a.name not in lst:
                        lst.append(a.name)
        return out

    def kev_assets(self, vendor: str, product: str) -> list[str]:
        """Assets whose software matches a KEV vendorProject and product by exact normalised name (never a substring)."""
        hit: list[str] = []
        for a in self.assets:
            for sw in a.software:
                vnames = [sw.vendor, self.aliases.canonical_vendor(sw.vendor)]
                pnames = [sw.product]
                if sw.cpe:
                    cv, cp = cpelib.cpe_vendor_product(sw.cpe)
                    vnames.append(cv.replace("_", " "))
                    pnames.append(cp.replace("_", " "))
                if name_matches(vendor, [v for v in vnames if v]) and name_matches(product, [p for p in pnames if p]):
                    if a.name not in hit:
                        hit.append(a.name)
        return hit

    def monitored_vendors(self) -> list[Vendor]:
        return [p.vendor for p in (lifecycle.plan_for(v, self.today) for v in self.vendors) if p.monitor]

    def assets_named(self, names) -> list[Asset]:
        want = {clean(n, 80).lower() for n in names}
        return [a for a in self.assets if a.name.lower() in want]
