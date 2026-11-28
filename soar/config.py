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
    """Asset criticality, `protected` tags and intel watchlists, from response/stack.yaml."""

    def __init__(self, doc: dict | None = None, default_criticality: int = 2):
        doc = doc or {}
        self.default = default_criticality
        self._assets = {
            "Host": {k.lower(): v for k, v in (doc.get("hosts") or {}).items()},
            "Account": {k.lower(): v for k, v in (doc.get("accounts") or {}).items()},
            "IP": {self._canon_ip(k): v for k, v in (doc.get("ips") or {}).items()},
        }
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

    def _names(self, entity: Entity) -> list[str]:
        i = entity.identifiers
        if entity.type == "Host":
            return [i.get("HostName", "")]
        if entity.type == "IP":
            return [self._canon_ip(i.get("Address", ""))]
        if entity.type == "Account":
            names = [i.get("FullName", ""), i.get("Name", ""), i.get("AadUserId", "")]
            if i.get("NTDomain") and i.get("Name"):
                names.append(f"{i['NTDomain']}\\{i['Name']}")
            if i.get("UPNSuffix") and i.get("Name"):
                names.append(f"{i['Name']}@{i['UPNSuffix']}")
            return names
        return []

    def lookup(self, entity: Entity) -> AssetInfo:
        table = self._assets.get(entity.type, {})
        best = None
        for n in self._names(entity):
            spec = table.get(n.lower()) if n else None
            if spec is not None:
                tags = tuple(spec.get("tags") or ())
                info = AssetInfo(int(spec.get("criticality", self.default)), "protected" in tags, tags, True, spec.get("upn"))
                # An account can match under several names; keep the most restrictive reading.
                if best is None or info.protected or info.criticality > best.criticality:
                    best = AssetInfo(info.criticality, info.protected, info.tags, True, info.upn or (best.upn if best else None))
        return best or AssetInfo(self.default, False, (), False)
