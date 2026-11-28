"""Small statistics helpers. Rates are always reported with a 95% Wilson score interval."""

from __future__ import annotations

import math
from statistics import median


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes in n trials. Returns (0, 0) for n = 0."""
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else None, "lo": lo, "hi": hi}


def fmt_rate(r: dict) -> str:
    """'42% (28 to 58), 5/12'. Whole percent, interval in percent."""
    if not r["n"]:
        return "n/a"
    return f"{r['rate'] * 100:.0f}% ({r['lo'] * 100:.0f} to {r['hi'] * 100:.0f}), {r['k']}/{r['n']}"


def summarize(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "median": None, "mean": None, "min": None, "max": None}
    return {"n": len(values), "median": median(values), "mean": sum(values) / len(values), "min": min(values), "max": max(values)}
