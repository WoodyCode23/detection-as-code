"""Official MITRE vocabularies (ATT&CK techniques and data components, ATLAS techniques).

The lists are vendored under schemas/vocab/ so lint works offline and CI is deterministic. Each file
records where it came from (URL, release, licence). `scripts/refresh_vocab.py` rebuilds them from the
official data; the build_* functions here do the parsing so they can be tested with tiny fixtures.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache

from .rules import SCHEMAS_DIR

VOCAB_DIR = SCHEMAS_DIR / "vocab"
ATTACK_ID = re.compile(r"^T\d{4}(\.\d{3})?$")
ATLAS_ID = re.compile(r"^AML\.T\d{4}(\.\d{3})?$")


def _load(name: str) -> dict:
    with (VOCAB_DIR / name).open(encoding="utf-8") as fh:
        return json.load(fh)


@lru_cache(maxsize=1)
def attack() -> dict:
    return _load("attack.json")


@lru_cache(maxsize=1)
def atlas() -> dict:
    return _load("atlas.json")


def atlas_ids() -> dict[str, str]:
    """ATLAS technique id -> name."""
    return {t["id"]: t["name"] for t in atlas()["techniques"]}


def data_component_names() -> set[str]:
    return {c["name"] for c in attack()["data_components"]}


# Tactic names Microsoft Sentinel accepts in `tactics` (the pre-20 ATT&CK set, no spaces). Sentinel has not
# adopted the ATT&CK 20 tactics (Stealth, Defense Impairment) yet.
SENTINEL_TACTICS = (
    "Reconnaissance", "ResourceDevelopment", "InitialAccess", "Execution", "Persistence", "PrivilegeEscalation",
    "DefenseEvasion", "CredentialAccess", "Discovery", "LateralMovement", "Collection", "CommandAndControl",
    "Exfiltration", "Impact",
)


def tactic_id(name: str) -> str:
    """'Defense Impairment' -> 'DefenseImpairment' (the spelling used in rule.yaml)."""
    return "".join(w[:1].upper() + w[1:] for w in name.split())


def attack_tactics() -> tuple[str, ...]:
    """Tactic names of the vendored ATT&CK release, in rule.yaml spelling."""
    return tuple(sorted(tactic_id(n) for n in attack()["tactics"].values()))


def technique_tactics(technique_id: str) -> list[str]:
    """Tactics (rule.yaml spelling) the technique belongs to in the vendored release; [] when unknown."""
    a = attack()
    names = a["tactics"]
    return sorted(tactic_id(names[s]) for s in a["technique_tactics"].get(technique_id, []))


def technique_status(technique_id: str) -> str:
    """'active', 'revoked' (replaced by something else), 'deprecated' (retired, no replacement) or 'unknown'."""
    a = attack()
    if technique_id in a["techniques"]:
        return "active"
    if technique_id in a["revoked"]:
        return "revoked"
    if technique_id in a["deprecated"]:
        return "deprecated"
    return "unknown"


# --- builders used by scripts/refresh_vocab.py (and by tests, on small fixtures) ---------------------------


def _external_id(obj: dict) -> str | None:
    for ref in obj.get("external_references", []):
        if ref.get("source_name") == "mitre-attack":
            return ref.get("external_id")
    return None


def build_attack_vocab(bundle: dict, source_url: str, retrieved: str) -> dict:
    """Reduce an ATT&CK STIX bundle (attack-stix-data enterprise-attack.json) to what this repo validates against."""
    objects = bundle["objects"]
    by_id = {o["id"]: o for o in objects}
    collection = next(o for o in objects if o["type"] == "x-mitre-collection")

    techniques: dict[str, str] = {}
    technique_tactics: dict[str, list[str]] = {}
    revoked: dict[str, list[str]] = {}
    deprecated: list[str] = []
    tactics = {
        o["x_mitre_shortname"]: o["name"]
        for o in objects
        if o["type"] == "x-mitre-tactic" and not o.get("revoked") and not o.get("x_mitre_deprecated")
    }
    for o in objects:
        if o["type"] != "attack-pattern":
            continue
        ext = _external_id(o)
        if not ext:
            continue
        if o.get("revoked"):
            revoked[ext] = []
        elif o.get("x_mitre_deprecated"):
            deprecated.append(ext)
        else:
            techniques[ext] = o["name"]
            phases = sorted({p["phase_name"] for p in o.get("kill_chain_phases", []) if p.get("kill_chain_name") == "mitre-attack"})
            if phases:
                technique_tactics[ext] = phases
    for rel in objects:
        if rel["type"] == "relationship" and rel["relationship_type"] == "revoked-by":
            src, dst = by_id.get(rel["source_ref"]), by_id.get(rel["target_ref"])
            if src and dst and src["type"] == "attack-pattern" and dst["type"] == "attack-pattern":
                old, new = _external_id(src), _external_id(dst)
                if old in revoked and new:
                    revoked[old].append(new)
    components = sorted(
        (
            {"id": _external_id(o), "name": o["name"]}
            for o in objects
            if o["type"] == "x-mitre-data-component" and not o.get("revoked") and not o.get("x_mitre_deprecated")
        ),
        key=lambda c: c["id"],
    )
    # A revoked technique with no revoked-by link is really just retired.
    for old in [k for k, v in revoked.items() if not v]:
        del revoked[old]
        deprecated.append(old)
    return {
        "source": {
            "name": "MITRE ATT&CK Enterprise (attack-stix-data)",
            "url": source_url,
            "attack_version": collection.get("x_mitre_version"),
            "licence": "ATT&CK Terms of Use: royalty-free licence, MITRE copyright notice must be kept. https://attack.mitre.org/resources/legal-and-branding/terms-of-use/",
            "copyright": "(c) The MITRE Corporation. This work is reproduced and distributed with the permission of The MITRE Corporation.",
            "retrieved": retrieved,
        },
        "tactics": dict(sorted(tactics.items())),
        "techniques": dict(sorted(techniques.items())),
        "technique_tactics": dict(sorted(technique_tactics.items())),
        "revoked": dict(sorted(revoked.items())),
        "deprecated": sorted(set(deprecated)),
        "data_components": components,
    }


def build_atlas_vocab(raw: dict, source_url: str, retrieved: str) -> dict:
    """Reduce an ATLAS v6 release (dist/v6/ATLAS-<release>.yaml, already parsed) to id and name."""
    techniques = [
        {"id": t["id"], "name": t["name"]} for t in raw["techniques"].values() if not t.get("deprecated")
    ]
    techniques.sort(key=lambda t: t["id"])
    coll = raw["collection"]
    return {
        "source": {
            "name": "MITRE ATLAS (atlas-data)",
            "url": source_url,
            "release": coll["version"],
            "format_version": raw["format-version"],
            "licence": "Apache-2.0 (https://github.com/mitre-atlas/atlas-data/blob/main/LICENSE)",
            "copyright": "Copyright 2021-2026 MITRE",
            "retrieved": retrieved,
        },
        "techniques": techniques,
    }
