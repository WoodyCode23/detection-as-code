"""Stack and vendor models, loaded from YAML and validated.

Two files describe "my stack":

* stack.yaml: assets (machines, services) and the software on each.
* vendors.yaml: the companies behind that software, with a lifecycle status.

The real files are git-ignored; only the *.example.yaml files are committed. The
loader reports every problem at once so a typo in a 200-line file is one fix.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import cpe as cpelib

STACK_DIR = Path(__file__).parent / "stack"
EXPOSURES = ("internet", "lan", "isolated")
STATUSES = ("new", "current", "watched", "past")
ECOSYSTEMS = ("npm", "PyPI", "Go", "crates.io", "Maven", "RubyGems", "NuGet", "Packagist")


class ModelError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Software:
    vendor: str
    product: str
    version: str = ""
    cpe: str | None = None
    ecosystem: str | None = None
    package: str | None = None
    source: str = "manual"  # "manual" or "inventory" (replaced on re-map)
    review: str | None = None  # why a human should look (set by `intel map`)


@dataclass
class Asset:
    name: str
    kind: str = "host"
    os: str = ""
    exposure: str = "lan"
    criticality: int = 3
    software: list[Software] = field(default_factory=list)


@dataclass
class Vendor:
    name: str
    aliases: list[str] = field(default_factory=list)
    status: str = "current"
    since: dt.date | None = None
    until: dt.date | None = None
    products: list[dict] = field(default_factory=list)  # {name, cpe?}
    data_shared: list[str] = field(default_factory=list)
    criticality: int = 3
    notes: str = ""

    def all_names(self) -> list[str]:
        return [self.name, *self.aliases]


def parse_date(value: Any, where: str, problems: list[str]) -> dt.date | None:
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        problems.append(f"{where}: bad date {value!r} (use YYYY-MM-DD)")
        return None


def _as_int(value: Any, where: str, problems: list[str], default: int = 3) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
        problems.append(f"{where}: criticality must be an integer 1-5, got {value!r}")
        return default
    return value


def _str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _load_yaml(path: Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ModelError([f"{path}: top level must be a mapping"])
    return data


def parse_stack(data: dict) -> list[Asset]:
    problems: list[str] = []
    assets: list[Asset] = []
    seen: set[str] = set()
    for i, raw in enumerate(data.get("assets") or []):
        where = f"assets[{i}]"
        if not isinstance(raw, dict) or not _str(raw.get("name")):
            problems.append(f"{where}: needs a name")
            continue
        name = _str(raw["name"])
        where = f"asset {name}"
        if name.lower() in seen:
            problems.append(f"{where}: duplicate asset name")
        seen.add(name.lower())
        exposure = _str(raw.get("exposure")) or "lan"
        if exposure not in EXPOSURES:
            problems.append(f"{where}: exposure must be one of {', '.join(EXPOSURES)}, got {exposure!r}")
        asset = Asset(
            name=name,
            kind=_str(raw.get("kind")) or "host",
            os=_str(raw.get("os")),
            exposure=exposure,
            criticality=_as_int(raw.get("criticality"), where, problems),
        )
        for j, sw in enumerate(raw.get("software") or []):
            swhere = f"{where} software[{j}]"
            if not isinstance(sw, dict) or not (_str(sw.get("product")) or _str(sw.get("package"))):
                problems.append(f"{swhere}: needs a product (or package)")
                continue
            eco, pkg, cpe = _str(sw.get("ecosystem")) or None, _str(sw.get("package")) or None, _str(sw.get("cpe")) or None
            if eco and eco not in ECOSYSTEMS:
                problems.append(f"{swhere}: ecosystem must be one of {', '.join(ECOSYSTEMS)}, got {eco!r}")
            if bool(eco) != bool(pkg):
                problems.append(f"{swhere}: ecosystem and package go together")
            if cpe and not cpelib.is_cpe(cpe):
                problems.append(f"{swhere}: not a CPE 2.3 string: {cpe!r}")
            asset.software.append(
                Software(
                    vendor=_str(sw.get("vendor")),
                    product=_str(sw.get("product")) or (pkg or ""),
                    version=_str(sw.get("version")),
                    cpe=cpe,
                    ecosystem=eco,
                    package=pkg,
                    source=_str(sw.get("source")) or "manual",
                    review=_str(sw.get("review")) or None,
                )
            )
        assets.append(asset)
    if problems:
        raise ModelError(problems)
    return assets


def parse_vendors(data: dict) -> list[Vendor]:
    problems: list[str] = []
    vendors: list[Vendor] = []
    for i, raw in enumerate(data.get("vendors") or []):
        if not isinstance(raw, dict) or not _str(raw.get("name")):
            problems.append(f"vendors[{i}]: needs a name")
            continue
        name = _str(raw["name"])
        where = f"vendor {name}"
        status = _str(raw.get("status")) or "current"
        if status not in STATUSES:
            problems.append(f"{where}: status must be one of {', '.join(STATUSES)}, got {status!r}")
        products: list[dict] = []
        for p in raw.get("products") or []:
            if isinstance(p, str):
                products.append({"name": p})
            elif isinstance(p, dict) and _str(p.get("name")):
                cpe = _str(p.get("cpe")) or None
                if cpe and not cpelib.is_cpe(cpe):
                    problems.append(f"{where}: product cpe is not CPE 2.3: {cpe!r}")
                products.append({"name": _str(p["name"]), "cpe": cpe})
            else:
                problems.append(f"{where}: bad product entry {p!r}")
        v = Vendor(
            name=name,
            aliases=[_str(a) for a in raw.get("aliases") or [] if _str(a)],
            status=status,
            since=parse_date(raw.get("since"), where, problems),
            until=parse_date(raw.get("until"), where, problems),
            products=products,
            data_shared=[_str(d) for d in raw.get("data_shared") or [] if _str(d)],
            criticality=_as_int(raw.get("criticality"), where, problems),
            notes=_str(raw.get("notes")),
        )
        if status == "past" and not v.until:
            problems.append(f"{where}: a past vendor needs an until date")
        vendors.append(v)
    if problems:
        raise ModelError(problems)
    return vendors


def load_stack(path: Path) -> list[Asset]:
    return parse_stack(_load_yaml(path))


def load_vendors(path: Path) -> list[Vendor]:
    return parse_vendors(_load_yaml(path))


def resolve(explicit: str | None, real: str, example: str) -> tuple[Path, bool]:
    """Pick the stack/vendors file. Returns (path, is_real). Explicit wins, then real, then example."""
    if explicit:
        p = Path(explicit)
        return p, ".example." not in p.name
    r = STACK_DIR / real
    if r.is_file():
        return r, True
    return STACK_DIR / example, False
