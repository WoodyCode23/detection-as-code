"""ATT&CK version tracking: per-rule attack_version checks and the attack-status report."""

from __future__ import annotations

from . import vocab
from .rules import Rule


def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


def vocab_version() -> str:
    return vocab.attack()["source"]["attack_version"]


def revoked_in_rule(rule: Rule) -> list[tuple[str, str, list[str]]]:
    """(technique, status, successors) for each declared technique that is revoked or deprecated in the vocab."""
    out = []
    for t in rule.data["mitre"]["techniques"]:
        status = vocab.technique_status(t)
        if status == "revoked":
            out.append((t, status, list(vocab.attack()["revoked"][t])))
        elif status == "deprecated":
            out.append((t, status, []))
    return out


def lint_attack_version(rule: Rule) -> tuple[list[str], list[str]]:
    """(errors, warnings). The vendored vocab is one ATT&CK release, so a technique is known to be revoked
    from that release on: it is an error when the rule's attack_version is that release or later."""
    where = rule.rel_path
    version = rule.data["mitre"].get("attack_version")
    if not version:
        return [], [f"{where}: mitre.attack_version is not set (vocab is ATT&CK {vocab_version()})"]
    errors = []
    if parse_version(version) >= parse_version(vocab_version()):
        # mitre.sentinel is the legacy mapping for Sentinel and may keep revoked ids; mitre.techniques may not.
        legacy = [t for t in rule.data["mitre"]["tactics"] if t not in vocab.attack_tactics()]
        if legacy:
            errors.append(
                f"{where}: mitre.tactics: {', '.join(legacy)} not in ATT&CK {vocab_version()} "
                f"(rule attack_version {version}); put Sentinel tactic names in mitre.sentinel"
            )
        for t, status, successors in revoked_in_rule(rule):
            if status == "revoked":
                errors.append(
                    f"{where}: mitre.techniques: {t} is revoked in ATT&CK {vocab_version()} (rule attack_version {version}); "
                    f"successor: {', '.join(successors)}"
                )
    return errors, []


def render_status(rules: list[Rule]) -> str:
    rows = []
    for r in sorted(rules, key=lambda r: r.rel_path):
        for t, status, successors in revoked_in_rule(r):
            rows.append((r.rel_path, t, status, ", ".join(successors) or "-", r.data["mitre"].get("attack_version") or "-"))
    header = f"ATT&CK status against vocab release {vocab_version()}"
    if not rows:
        return f"{header}\nNo revoked or deprecated technique ids in the selected rules.\n"
    cols = ("Rule", "Technique", "Status", "Successors", "Rule attack_version")
    widths = [max(len(str(x)) for x in col) for col in zip(cols, *rows)]
    def line(vals):
        return "  ".join(str(v).ljust(w) for v, w in zip(vals, widths)).rstrip()
    out = [header, line(cols), line(["-" * w for w in widths])] + [line(r) for r in rows]
    out.append(f"{len(rows)} revoked or deprecated technique ids in {len({r[0] for r in rows})} rules")
    return "\n".join(out) + "\n"
