"""CVSS v3.0/3.1 base score from a vector string.

Why compute it: OSV advisories (npm, PyPI) carry a CVSS vector but not always a score,
and asking NVD for every CVE alias would cost one rate-limited call each. The formulas
are the published FIRST specification, and the unit tests pin the well-known values
(AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H = 9.8).
"""

from __future__ import annotations

import math
import re

_AV = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}
_AC = {"L": 0.77, "H": 0.44}
_UI = {"N": 0.85, "R": 0.62}
_CIA = {"H": 0.56, "L": 0.22, "N": 0.0}
_PR_U = {"N": 0.85, "L": 0.62, "H": 0.27}
_PR_C = {"N": 0.85, "L": 0.68, "H": 0.5}
_VEC = re.compile(r"^CVSS:3\.[01]/(?:[A-Z]+:[A-Z]+/?)+$")


def _roundup(x: float) -> float:
    i = round(x * 100000)
    return i / 100000.0 if i % 10000 == 0 else (math.floor(i / 10000) + 1) / 10.0


def base_score(vector: object) -> float | None:
    """Base score 0-10 for a CVSS:3.x vector, or None if it is not one we can score."""
    if not isinstance(vector, str) or len(vector) > 200 or not _VEC.match(vector):
        return None
    try:
        m = dict(p.split(":", 1) for p in vector.split("/")[1:])
        scope_changed = m["S"] == "C"
        iss = 1 - (1 - _CIA[m["C"]]) * (1 - _CIA[m["I"]]) * (1 - _CIA[m["A"]])
        impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15 if scope_changed else 6.42 * iss
        pr = (_PR_C if scope_changed else _PR_U)[m["PR"]]
        expl = 8.22 * _AV[m["AV"]] * _AC[m["AC"]] * pr * _UI[m["UI"]]
    except (KeyError, ValueError):
        return None
    if impact <= 0:
        return 0.0
    total = 1.08 * (impact + expl) if scope_changed else impact + expl
    return _roundup(min(total, 10.0))
