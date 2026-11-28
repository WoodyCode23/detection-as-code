"""Configuration and the "stack file": what we know about our own assets.

Nothing secret lives in any of these files. Connector modes say `dry_run` or
`live`; credentials and webhook URLs are only ever read from environment
variables (the config names the variable, never holds the value).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import yaml

from .clock import parse_duration
from .model import Entity

RESPONSE_DIR = Path(__file__).resolve().parent.parent / "response"
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


@dataclass
class Policy:
    max_containment_per_hour: int = 10
    token_ttl: timedelta = timedelta(hours=4)
    decision_base_url: str = "https://soar.lab.test/decide"
    default_criticality: int = 2
    # Automatic (no-human) containment of an asset that is not in the stack file. Off by default:
    # an incomplete stack file must never let automation isolate an unrecorded critical server.
    auto_contain_unknown_assets: bool = False


@dataclass
class Config:
    connectors: dict = field(default_factory=dict)
    policy: Policy = field(default_factory=Policy)
    stack_path: Path = RESPONSE_DIR / "stack.yaml"
    approvers_path: Path = RESPONSE_DIR / "approvers.yaml"
    playbooks_dir: Path = RESPONSE_DIR / "playbooks"


class ConfigError(ValueError):
    pass


def load_config(path: Path | str | None = None) -> Config:
    """No file means all-dry-run defaults, which is the safe answer."""
    cfg = Config()
    if path is None:
        return cfg
    p = Path(path)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    pol = doc.get("policy") or {}
    cfg.policy = Policy(
        max_containment_per_hour=int(pol.get("max_containment_per_hour", 10)),
        token_ttl=parse_duration(pol.get("token_ttl", "PT4H")),
        decision_base_url=pol.get("decision_base_url", Policy.decision_base_url),
        default_criticality=int(pol.get("default_criticality", 2)),
        auto_contain_unknown_assets=pol.get("auto_contain_unknown_assets", False) is True,
    )
    if cfg.policy.max_containment_per_hour < 1:
        raise ConfigError("policy.max_containment_per_hour must be at least 1")
    cfg.connectors = doc.get("connectors") or {}
    for name, c in cfg.connectors.items():
        for chan, spec in ((c or {}).get("channels") or {}).items():
            env = (spec or {}).get("env", "")
            if not ENV_NAME.match(env):
                raise ConfigError(
                    f"connectors.{name}.channels.{chan}.env must be the NAME of an environment variable "
                    "(webhook URLs are secrets and never go in a file)")
        for k, v in (c or {}).items():
            if isinstance(v, str) and re.match(r"https?://", v.strip(), re.I):
                raise ConfigError(f"connectors.{name}.{k} is a URL; endpoints that carry secrets come from environment variables")
    for attr in ("stack", "approvers", "playbooks"):
        key = f"{attr}_{'dir' if attr == 'playbooks' else 'path'}"
        if attr in (doc.get("paths") or {}):
            setattr(cfg, key, (p.parent / doc["paths"][attr]).resolve())
    return cfg


@dataclass(frozen=True)
class AssetInfo:
    criticality: int
    protected: bool
    tags: tuple[str, ...] = ()
    known: bool = False
    upn: str | None = None   # the Entra identity of an account, when the incident only carries a domain name


class Stack:
    """Asset criticality, `protected` tags and intel watchlists, from response/stack.yaml.

    Guards must evaluate the exact object an API call will act on, whatever form the
    incident, the stack file and the API use for it. So every identity is expanded to
    a set of canonical forms (lower-case):

        Host     the host name as given, its first DNS label, HostName.DnsDomain
        Account  UPN (FullName / Name@UPNSuffix), DOMAIN-backslash-name, Name, AadUserId / ObjectGuid
        IP       the address in canonical spelling

    and the same expansion is applied to each stack entry (its key, plus the `upn` and
    `object_id` it records, plus the first label of a host key). An entity matches an
    entry if ANY form matches, and when several entries match the MOST restrictive
    reading wins: protected if any is protected, the highest criticality, all tags.
    Ambiguity therefore only ever tightens a guard.
    """

    def __init__(self, doc: dict | None = None, default_criticality: int = 2):
        doc = doc or {}
        self.default = default_criticality
        self._index: dict[str, dict[str, list[dict]]] = {"Host": {}, "Account": {}, "IP": {}}
        for etype, section in (("Host", "hosts"), ("Account", "accounts"), ("IP", "ips")):
            for key, spec in (doc.get(section) or {}).items():
                spec = spec or {}
                for form in self._entry_forms(etype, str(key), spec):
                    self._index[etype].setdefault(form, []).append(spec)
        self.watchlists = {name: [str(x).lower() for x in vals] for name, vals in (doc.get("watchlists") or {}).items()}

    @staticmethod
    def _canon_ip(text) -> str:
        """Compare addresses by value, not spelling (IPv6 forms, IPv4-mapped)."""
        try:
            ip = ipaddress.ip_address(str(text).strip())
            return str(getattr(ip, "ipv4_mapped", None) or ip)
        except ValueError:
            return str(text).strip().lower()

    @classmethod
    def load(cls, path: Path | str | None, default_criticality: int = 2) -> "Stack":
        if path is None or not Path(path).is_file():
            return cls({}, default_criticality)
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")), default_criticality)

    # identity forms -------------------------------------------------------
    @classmethod
    def host_forms(cls, name: str, dns_domain: str = "") -> set[str]:
        name = name.strip().lower().rstrip(".")
        if not name:
            return set()
        forms = {name, name.split(".")[0]}
        if dns_domain and "." not in name:
            forms.add(f"{name}.{dns_domain.strip().lower().strip('.')}")
        return forms

    @classmethod
    def _entry_forms(cls, etype: str, key: str, spec: dict) -> set[str]:
        if etype == "Host":
            return cls.host_forms(key)
        if etype == "IP":
            return {cls._canon_ip(key)}
        forms = {key.lower()}
        for extra in ("upn", "object_id"):
            if spec.get(extra):
                forms.add(str(spec[extra]).lower())
        return forms

    def entity_forms(self, entity: Entity) -> set[str]:
        i = entity.identifiers
        if entity.type == "Host":
            return self.host_forms(i.get("HostName", ""), i.get("DnsDomain", ""))
        if entity.type == "IP":
            return {self._canon_ip(i["Address"])} if i.get("Address") else set()
        if entity.type == "Account":
            forms = {i.get(k, "").lower() for k in ("FullName", "Name", "AadUserId", "ObjectGuid")}
            if i.get("NTDomain") and i.get("Name"):
                forms.add((i["NTDomain"] + chr(92) + i["Name"]).lower())
            if i.get("UPNSuffix") and i.get("Name"):
                forms.add(f"{i['Name']}@{i['UPNSuffix']}".lower())
            return forms - {""}
        return set()

    # lookups ----------------------------------------------------------------
    def lookup_forms(self, etype: str, forms) -> AssetInfo:
        table = self._index.get(etype, {})
        matched: list[dict] = []
        for f in forms:
            for spec in table.get(f.lower() if etype != "IP" else self._canon_ip(f), []):
                if not any(spec is m for m in matched):
                    matched.append(spec)
        if not matched:
            return AssetInfo(self.default, False, (), False)
        tags = tuple(sorted({t for m in matched for t in (m.get("tags") or ())}))
        return AssetInfo(max(int(m.get("criticality", self.default)) for m in matched), "protected" in tags, tags, True,
                         next((m["upn"] for m in matched if m.get("upn")), None))

    def lookup(self, entity: Entity) -> AssetInfo:
        return self.lookup_forms(entity.type, self.entity_forms(entity))

    def upns_for_form(self, form: str) -> list[str | None]:
        """The `upn` recorded by every stack account entry that matches this one identity form
        (None for an entry that records none). Empty list: no entry matches at all."""
        return [spec.get("upn") for spec in self._index["Account"].get(form.lower(), [])]

    def upn_for_object_id(self, object_id: str) -> str | None:
        for specs in self._index["Account"].get(object_id.lower(), []):
            if specs.get("upn"):
                return specs["upn"]
        return None
