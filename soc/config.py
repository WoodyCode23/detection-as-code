"""The team's config: soc/config.yaml (gitignored) or the committed soc/config.example.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from sandbox.backends.registry import BACKENDS, OPTION_KEYS, THINK_LEVELS, TOOL_MODES, ModelSpec

from .roles import EXTRA_ROLES, ROLES

PKG = Path(__file__).resolve().parent
CONFIG_PATH = PKG / "config.yaml"
EXAMPLE_PATH = PKG / "config.example.yaml"
DEFAULT_BUDGET = {"max_tokens_per_case": 60000, "max_tokens_per_reply": 1600, "max_attempts_per_role": 2, "max_seconds_per_case": 3600,
                  "examples_per_role": 2}


@dataclass
class SocConfig:
    hosts: dict[str, str]
    models: dict[str, ModelSpec]
    roles: dict[str, str]
    budget: dict
    sampling: dict
    source: Path
    extra: dict = field(default_factory=dict)

    def spec_for(self, role: str) -> ModelSpec:
        if role not in self.roles and role in EXTRA_ROLES:  # an extra role without its own model uses the one named in its default_model role
            role = EXTRA_ROLES[role].default_model
        return self.models[self.roles[role]]


def parse_config(doc: dict, source: Path) -> SocConfig:
    models: dict[str, ModelSpec] = {}
    known = set(ModelSpec.__dataclass_fields__) - {"extra"}
    for name, cfg in (doc.get("models") or {}).items():
        cfg = dict(cfg)
        if cfg.get("backend") not in BACKENDS:
            raise ValueError(f"{source.name}: model {name}: backend must be one of {', '.join(BACKENDS)}")
        if set(cfg) - known:
            raise ValueError(f"{source.name}: model {name}: unknown keys {', '.join(sorted(set(cfg) - known))}")
        if cfg.get("tool_mode", "native") not in TOOL_MODES:
            raise ValueError(f"{source.name}: model {name}: tool_mode must be one of {', '.join(TOOL_MODES)}")
        think = cfg.get("think", False)
        if not (isinstance(think, bool) or think in THINK_LEVELS):
            raise ValueError(f"{source.name}: model {name}: think must be true, false or one of {', '.join(THINK_LEVELS)}")
        opts = cfg.get("options") or {}
        if not isinstance(opts, dict) or set(opts) - set(OPTION_KEYS):
            raise ValueError(f"{source.name}: model {name}: options may only contain {', '.join(OPTION_KEYS)}")
        cfg["options"] = dict(opts)
        models[name] = ModelSpec(name=name, **cfg)
    roles = dict(doc.get("roles") or {})
    problems = [f"role {r} has no model" for r in ROLES if r not in roles]
    problems += [f"role {r} is not one of the team's roles" for r in roles if r not in ROLES and r not in EXTRA_ROLES]
    problems += [f"role {r}: model {m!r} is not in `models`" for r, m in roles.items() if m not in models]
    if problems:
        raise ValueError(f"{source.name}: " + "; ".join(problems))
    unknown_budget = set(doc.get("budget") or {}) - set(DEFAULT_BUDGET)
    if unknown_budget:
        raise ValueError(f"{source.name}: unknown budget keys {', '.join(sorted(unknown_budget))}")
    return SocConfig(hosts=dict(doc.get("hosts") or {}), models=models, roles=roles, budget={**DEFAULT_BUDGET, **(doc.get("budget") or {})},
                     sampling=dict(doc.get("sampling") or {}), source=source)


def load_config(path: Path | str | None = None) -> SocConfig:
    p = Path(path) if path else (CONFIG_PATH if CONFIG_PATH.is_file() else EXAMPLE_PATH)
    return parse_config(yaml.safe_load(p.read_text(encoding="utf-8")) or {}, p)


def scripted_config(base: SocConfig | None = None) -> SocConfig:
    """The same roles and budgets, with every role on the scripted backend: offline runs, tests and demos."""
    base = base or load_config(EXAMPLE_PATH)
    spec = ModelSpec(name="scripted", backend="scripted", script="soc-default", tool_mode="json_schema")
    return SocConfig(hosts={}, models={"scripted": spec}, roles={r: "scripted" for r in ROLES}, budget=dict(base.budget),
                     sampling=dict(base.sampling), source=base.source)
