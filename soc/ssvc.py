"""CISA SSVC (Stakeholder-Specific Vulnerability Categorization) as code.

The model only supplies decision-point values, each with its evidence. This module turns the values into the outcome
(Track, Track*, Attend or Act), so the decision is reproducible and every path is testable.

Decision points
  exploitation        none | poc | active
  automatable         yes | no
  technical_impact    partial | total
  mission_wellbeing   low | medium | high     (the deployer's mission and public well-being impact)
  exposure            small | controlled | open   (deployer system exposure; the checker can supply it from the profile)

The tree has two layers, following the shape of the CISA guidance:
  1. the base tree over exploitation, automatable and technical impact (the public CISA coordinator tree), then
  2. the deployer layer: mission and well-being moves the outcome one step up (high) or down (low), and a "small"
     exposure (not reachable by an attacker) moves it one step down. Act needs active exploitation: without it the
     outcome stops at Attend.
The tables below are written out in full so a reader can compare them with the published CISA tree.
"""

from __future__ import annotations

from dataclasses import dataclass, field

OUTCOMES = ("Track", "Track*", "Attend", "Act")
POINTS = {
    "exploitation": ("none", "poc", "active"),
    "automatable": ("yes", "no"),
    "technical_impact": ("partial", "total"),
    "mission_wellbeing": ("low", "medium", "high"),
    "exposure": ("small", "controlled", "open"),
}

# (exploitation, automatable, technical_impact) -> outcome
BASE_TREE = {
    ("none", "no", "partial"): "Track",
    ("none", "no", "total"): "Track",
    ("none", "yes", "partial"): "Track",
    ("none", "yes", "total"): "Track*",
    ("poc", "no", "partial"): "Track",
    ("poc", "no", "total"): "Track*",
    ("poc", "yes", "partial"): "Track*",
    ("poc", "yes", "total"): "Attend",
    ("active", "no", "partial"): "Attend",
    ("active", "no", "total"): "Attend",
    ("active", "yes", "partial"): "Attend",
    ("active", "yes", "total"): "Act",
}


class SsvcError(ValueError):
    pass


@dataclass
class Result:
    outcome: str
    path: list[str] = field(default_factory=list)  # human-readable steps, one per decision made


def _shift(outcome: str, step: int) -> str:
    return OUTCOMES[max(0, min(len(OUTCOMES) - 1, OUTCOMES.index(outcome) + step))]


def decide(exploitation: str, automatable: str, technical_impact: str, mission_wellbeing: str, exposure: str = "open") -> Result:
    values = {"exploitation": exploitation, "automatable": automatable, "technical_impact": technical_impact,
              "mission_wellbeing": mission_wellbeing, "exposure": exposure}
    for name, v in values.items():
        if v not in POINTS[name]:
            raise SsvcError(f"{name} must be one of {', '.join(POINTS[name])}, got {v!r}")
    out = BASE_TREE[(exploitation, automatable, technical_impact)]
    path = [f"base tree: exploitation {exploitation}, automatable {automatable}, technical impact {technical_impact} -> {out}"]
    step = {"high": 1, "medium": 0, "low": -1}[mission_wellbeing]
    if step:
        moved = _shift(out, step)
        path.append(f"mission and well-being {mission_wellbeing}: {'up' if step > 0 else 'down'} one step -> {moved}")
        out = moved
    else:
        path.append("mission and well-being medium: no change")
    if exposure == "small":
        moved = _shift(out, -1)
        path.append(f"exposure small (not reachable by an attacker today): down one step -> {moved}")
        out = moved
    else:
        path.append(f"exposure {exposure}: no change")
    if exploitation != "active" and out == "Act":
        out = "Attend"
        path.append("Act needs active exploitation: capped at Attend")
    return Result(out, path)
