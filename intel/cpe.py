"""CPE 2.3 formatted-string helpers.

NVD indexes vulnerabilities by CPE names, so the stack needs them. A CPE is
`cpe:2.3:part:vendor:product:version:update:edition:language:sw_edition:target_sw:target_hw:other`.
"""

from __future__ import annotations

import re

_PART = re.compile(r"[^a-z0-9._\-~]")
CPE_RE = re.compile(r"^cpe:2\.3:[aho\*\-]:")


def slug(text: object) -> str:
    """Lowercase, spaces to underscores, drop characters a CPE component cannot carry."""
    s = str(text or "").strip().lower().replace(" ", "_")
    return _PART.sub("", s)


def split_cpe(cpe: str) -> list[str]:
    """Split on unescaped colons."""
    return [p.replace("\\:", ":") for p in re.split(r"(?<!\\):", cpe)]


def is_cpe(value: object) -> bool:
    return isinstance(value, str) and bool(CPE_RE.match(value)) and len(split_cpe(value)) == 13


def make_cpe(vendor: str, product: str, version: str = "*", part: str = "a") -> str:
    v = slug(version) or "*"
    return f"cpe:2.3:{part}:{slug(vendor)}:{slug(product)}:{v}:*:*:*:*:*:*:*"


def cpe_vendor_product(cpe: str) -> tuple[str, str]:
    p = split_cpe(cpe)
    return (p[3], p[4]) if len(p) >= 5 else ("", "")


def with_version(cpe: str, version: str) -> str:
    """Pin a vendor:product CPE to a concrete version (the form NVD's cpeName= wants).

    A CPE that already names a version (or "-" for "no version", as OS release
    CPEs like windows_11_23h2 do) is left alone: the human or `intel map` chose it.
    """
    p = split_cpe(cpe)
    if len(p) != 13 or p[5] != "*" or not slug(version):
        return cpe
    p[5] = slug(version)
    return ":".join(p)


def match_string(cpe: str) -> str:
    """vendor:product prefix used for virtualMatchString/cpeMatchString lookups."""
    p = split_cpe(cpe)
    return ":".join(p[:5]) if len(p) >= 5 else cpe
