"""The data the pipeline moves around: incidents, entities, decisions, action results.

An Incident is the normalised form of a Sentinel incident. `from_dict` accepts
both our own flat JSON (what the examples use) and the Azure Resource Manager
shape Sentinel returns (`properties.title`, `properties.incidentNumber`, ...),
so the Function that receives a real incident does not need its own parser.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SEVERITIES = ("Informational", "Low", "Medium", "High")
PRIORITY_OF = {"High": "P1", "Medium": "P2", "Low": "P3", "Informational": "P4"}
SEVERITY_OF = {v: k for k, v in PRIORITY_OF.items()}

DECISIONS = ("contain", "monitor", "false_positive", "benign_true_positive")
CLASSIFICATIONS = ("TruePositive", "FalsePositive", "BenignPositive", "Undetermined")
# What each verdict means in Sentinel's closing vocabulary.
CLASSIFICATION_REASON = {
    "TruePositive": "SuspiciousActivity",
    "FalsePositive": "IncorrectAlertLogic",
    "BenignPositive": "SuspiciousButExpected",
    "Undetermined": None,
}

# Sentinel REST entity properties (camelCase) to the identifiers rules use (PascalCase).
_ARM_IDENTIFIERS = {
    "hostName": "HostName", "dnsDomain": "DnsDomain", "ntDomain": "NTDomain",
    "accountName": "Name", "upnSuffix": "UPNSuffix", "friendlyName": "FullName",
    "aadUserId": "AadUserId", "address": "Address", "commandLine": "CommandLine",
    "url": "Url", "name": "Name",
}
_ARM_KINDS = {"Account": "Account", "Host": "Host", "Ip": "IP", "Process": "Process",
              "File": "File", "Url": "URL", "CloudApplication": "CloudApplication"}


@dataclass
class Entity:
    type: str
    identifiers: dict[str, str]

    @property
    def key(self) -> str:
        """Stable identity used in idempotency keys and asset lookups."""
        i = self.identifiers
        if self.type == "Host":
            return f"Host:{i.get('HostName', '').lower()}"
        if self.type == "IP":
            return f"IP:{i.get('Address', '')}"
        if self.type == "Account":
            # Every identity the entity carries is part of its identity: two entities that differ in object
            # id (or on-prem GUID) are different accounts for dedup and for idempotency keys.
            parts = []
            if i.get("AadUserId"):
                parts.append(f"aad={i['AadUserId']}")
            if i.get("ObjectGuid"):
                parts.append(f"guid={i['ObjectGuid']}")
            if i.get("FullName"):
                parts.append(f"upn={i['FullName']}")
            if i.get("NTDomain") or i.get("Name"):
                parts.append(f"nt={i.get('NTDomain', '')}\\{i.get('Name', '')}")
            return "Account:" + "|".join(parts).lower()
        return f"{self.type}:{'|'.join(f'{k}={v}' for k, v in sorted(i.items()))}"

    @property
    def label(self) -> str:
        i = self.identifiers
        if self.type == "Host":
            return i.get("HostName", "?")
        if self.type == "IP":
            return i.get("Address", "?")
        if self.type == "Account":
            if i.get("FullName"):
                return i["FullName"]
            return f"{i['NTDomain']}\\{i['Name']}" if i.get("NTDomain") else i.get("Name", "?")
        return str(next(iter(i.values()), "?"))[:80]

    def to_dict(self) -> dict:
        return {"type": self.type, "identifiers": dict(self.identifiers)}

    @classmethod
    def from_dict(cls, d: dict) -> "Entity":
        return cls(type=d["type"], identifiers={k: str(v) for k, v in d["identifiers"].items() if v not in (None, "")})


@dataclass
class Alert:
    rule_id: str
    rule_name: str = ""
    table: str = ""
    time: str = ""
    rows: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"rule_id": self.rule_id, "rule_name": self.rule_name, "table": self.table,
                "time": self.time, "rows": self.rows}

    @classmethod
    def from_dict(cls, d: dict) -> "Alert":
        return cls(d.get("rule_id", ""), d.get("rule_name", ""), d.get("table", ""), d.get("time", ""),
                   list(d.get("rows") or []))


@dataclass
class Incident:
    id: str
    number: int
    title: str
    severity: str
    status: str = "New"
    rule_ids: list[str] = field(default_factory=list)
    tactics: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    entities: list[Entity] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    context: dict = field(default_factory=dict)  # filled in by the enrich stage

    @property
    def priority(self) -> str:
        return PRIORITY_OF.get(self.severity, "P4")

    def entities_of(self, entity_type: str) -> list[Entity]:
        return [e for e in self.entities if e.type == entity_type]

    def to_dict(self) -> dict:
        return {
            "id": self.id, "number": self.number, "title": self.title, "severity": self.severity,
            "status": self.status, "rule_ids": list(self.rule_ids), "tactics": list(self.tactics),
            "tables": list(self.tables), "entities": [e.to_dict() for e in self.entities],
            "alerts": [a.to_dict() for a in self.alerts], "tags": list(self.tags), "context": self.context,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Incident":
        if "properties" in d:
            return cls._from_arm(d)
        inc = cls(
            id=str(d["id"]), number=int(d.get("number", 0)), title=d["title"], severity=d["severity"],
            status=d.get("status", "New"), rule_ids=list(d.get("rule_ids") or []),
            tactics=list(d.get("tactics") or []), tables=list(d.get("tables") or []),
            entities=[Entity.from_dict(e) for e in d.get("entities") or []],
            alerts=[Alert.from_dict(a) for a in d.get("alerts") or []],
            tags=list(d.get("tags") or []), context=dict(d.get("context") or {}),
        )
        if inc.severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}, got {inc.severity!r}")
        for a in inc.alerts:
            if a.rule_id and a.rule_id not in inc.rule_ids:
                inc.rule_ids.append(a.rule_id)
            if a.table and a.table not in inc.tables:
                inc.tables.append(a.table)
        return inc

    @classmethod
    def _from_arm(cls, d: dict) -> "Incident":
        """Sentinel REST: {name, properties:{...}} plus optional `entities` and `alerts` lists
        (the results of the incident's entities and alerts calls, attached by the caller)."""
        p = d["properties"]
        entities = []
        for ent in d.get("entities") or []:
            kind = _ARM_KINDS.get(ent.get("kind", ""))
            props = ent.get("properties", {})
            ids = {_ARM_IDENTIFIERS[k]: str(v) for k, v in props.items() if k in _ARM_IDENTIFIERS and v}
            if kind and ids:
                entities.append(Entity(kind, ids))
        rule_ids = [r.rstrip("/").rsplit("/", 1)[-1] for r in p.get("relatedAnalyticRuleIds") or []]
        alerts = [Alert.from_dict(a) for a in d.get("alerts") or []]
        return cls(
            id=str(d.get("name") or p.get("incidentNumber")), number=int(p.get("incidentNumber", 0)),
            title=p["title"], severity=p["severity"], status=p.get("status", "New"), rule_ids=rule_ids,
            tactics=list((p.get("additionalData") or {}).get("tactics") or []),
            tables=sorted({a.table for a in alerts if a.table}),
            entities=entities, alerts=alerts,
            tags=[x["labelName"] for x in p.get("labels") or []],
        )


def entities_from_rows(entity_mappings: list[dict], rows: list[dict]) -> list[Entity]:
    """Apply a rule's `entity_mappings` to alert rows, the way Sentinel does.

    One entity per (mapping, row) with at least one non-empty mapped column,
    de-duplicated on identity so ten rows about one host give one Host entity.
    """
    seen: dict[str, Entity] = {}
    for row in rows:
        for mapping in entity_mappings:
            ids = {}
            for fm in mapping["field_mappings"]:
                value = row.get(fm["column"])
                if value not in (None, ""):
                    ids[fm["identifier"]] = str(value)
            if not ids:
                continue
            ent = Entity(mapping["entity_type"], ids)
            seen.setdefault(ent.key, ent)
    return list(seen.values())


@dataclass
class ActionResult:
    action: str
    target: str
    status: str  # succeeded | failed | refused
    detail: str = ""
    requests: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"action": self.action, "target": self.target, "status": self.status,
                "detail": self.detail, "requests": self.requests}
