"""The model registry: sandbox/models.yaml (gitignored) or the committed models.example.yaml."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .anthropic import AnthropicBackend
from .claude_code import ClaudeCodeBackend
from .base import Backend, BackendError
from .jsontext import JsonTextBackend
from .ollama import OllamaBackend
from .openai_compat import OpenAICompatBackend
from .schemamode import JsonSchemaBackend
from .scripted import ScriptedBackend

PKG_DIR = Path(__file__).resolve().parent.parent
REGISTRY_PATH = PKG_DIR / "models.yaml"
EXAMPLE_PATH = PKG_DIR / "models.example.yaml"
BACKENDS = ("ollama", "openai_compatible", "anthropic", "claude_code", "scripted", "kaggle_proxy", "gemini_free")
TOOL_MODES = ("native", "json_text", "json_schema")
THINK_LEVELS = ("low", "medium", "high")
# Sampling options a registry entry may set. They are merged over the scenario's sampling, so one model can have its own
# settings without changing any scenario. Anything else is refused at load time. max_tokens: a reasoning model can spend a
# 512-token reply cap on reasoning alone and return nothing (2026-12-13, hosted runs at the tool-mode default), so a model
# can carry its own output cap.
OPTION_KEYS = ("temperature", "top_k", "top_p", "repeat_penalty", "num_ctx", "max_tokens")


def merge_sampling(sampling: dict, options: dict | None) -> dict:
    """The scenario sampling with a model's whitelisted options laid over it."""
    return {**sampling, **{k: v for k, v in (options or {}).items() if k in OPTION_KEYS}}


@dataclass
class ModelSpec:
    name: str
    backend: str
    host: str = ""  # a key into the registry's `hosts` map (the worker that can reach it)
    model: str = ""  # the id the server knows the model by
    params_b: float | None = None
    quant: str = ""
    context: int | None = None
    tool_mode: str = "native"  # native | json_text | json_schema (Ollama only: constrained decoding, no tools sent)
    # Ollama's `think`: False (default: Qwen3.5 and similar think by default, which costs time), True, or
    # "low"/"medium"/"high" where the model supports levels. Thinking on versus off is a separate arm: make a separate entry.
    think: bool | str = False
    options: dict = field(default_factory=dict)  # per-model sampling overrides, see OPTION_KEYS
    script: str = ""
    keep_alive: str = "5m"
    api_key_env: str = ""
    max_usd_per_run: float | None = None
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    base_url: str = ""
    # Seconds to wait for one model reply. Models that run mostly from system RAM are slow; raise it for them.
    timeout_s: float = 300.0
    extra: dict = field(default_factory=dict)

    def describe(self) -> dict:
        return {"name": self.name, "backend": self.backend, "host": self.host, "model": self.model or self.script,
                "params_b": self.params_b, "quant": self.quant, "context": self.context, "tool_mode": self.tool_mode,
                "think": self.think if self.backend == "ollama" else None, "options": dict(self.options)}


@dataclass
class Registry:
    hosts: dict[str, str]
    models: dict[str, ModelSpec]
    source: Path

    def select(self, patterns: list[str] | None) -> list[ModelSpec]:
        pats = patterns or ["*"]
        return [m for name, m in self.models.items() if any(fnmatch.fnmatchcase(name, p) for p in pats)]

    def get(self, name: str) -> ModelSpec:
        if name not in self.models:
            raise KeyError(f"model {name!r} is not in {self.source.name}")
        return self.models[name]


def load_registry(path: Path | None = None) -> Registry:
    p = path or (REGISTRY_PATH if REGISTRY_PATH.is_file() else EXAMPLE_PATH)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    models: dict[str, ModelSpec] = {}
    known = set(ModelSpec.__dataclass_fields__) - {"extra"}
    for name, cfg in (doc.get("models") or {}).items():
        cfg = dict(cfg)
        if cfg.get("backend") not in BACKENDS:
            raise ValueError(f"{p.name}: model {name}: backend must be one of {', '.join(BACKENDS)}")
        unknown = set(cfg) - known
        if unknown:
            raise ValueError(f"{p.name}: model {name}: unknown keys {', '.join(sorted(unknown))}")
        if cfg.get("tool_mode", "native") not in TOOL_MODES:
            raise ValueError(f"{p.name}: model {name}: tool_mode must be one of {', '.join(TOOL_MODES)}")
        if cfg.get("tool_mode") == "json_schema" and cfg["backend"] != "ollama":
            raise ValueError(f"{p.name}: model {name}: tool_mode json_schema needs the ollama backend (it uses Ollama's `format`)")
        think = cfg.get("think", False)
        if not (isinstance(think, bool) or think in THINK_LEVELS):
            raise ValueError(f"{p.name}: model {name}: think must be true, false or one of {', '.join(THINK_LEVELS)}")
        opts = cfg.get("options") or {}
        if not isinstance(opts, dict) or set(opts) - set(OPTION_KEYS):
            raise ValueError(f"{p.name}: model {name}: options may only contain {', '.join(OPTION_KEYS)}")
        cfg["options"] = dict(opts)
        models[name] = ModelSpec(name=name, **cfg)
    return Registry(hosts=dict(doc.get("hosts") or {}), models=models, source=p)


def make_backend(spec: ModelSpec, hosts: dict[str, str], seed: int = 0, http=None) -> Backend:
    kw = {"http": http} if http else {}
    if spec.backend == "scripted":
        return ScriptedBackend(spec.script, seed)
    if spec.backend == "claude_code":
        return JsonTextBackend(ClaudeCodeBackend(spec.model))
    if spec.backend == "anthropic":
        extra = {"base_url": spec.base_url} if spec.base_url else {}
        return AnthropicBackend(spec.model, spec.max_usd_per_run, spec.price_in_per_mtok, spec.price_out_per_mtok, **extra, **kw)
    if spec.backend == "kaggle_proxy":
        from .kaggle_proxy import KaggleProxyBackend
        inner_p: Backend = KaggleProxyBackend(spec.model, spec.max_usd_per_run, timeout=spec.timeout_s, **kw)
        if spec.tool_mode == "json_schema":
            raise BackendError(f"model {spec.name}: tool_mode json_schema needs the ollama backend")
        return JsonTextBackend(inner_p) if spec.tool_mode == "json_text" else inner_p
    if spec.backend == "gemini_free":
        from .gemini_free import GeminiFreeBackend
        inner_g: Backend = GeminiFreeBackend(spec.model, timeout=spec.timeout_s, **kw)
        if spec.tool_mode == "json_schema":
            raise BackendError(f"model {spec.name}: tool_mode json_schema needs the ollama backend")
        return JsonTextBackend(inner_g) if spec.tool_mode == "json_text" else inner_g
    host = hosts.get(spec.host) or spec.base_url
    if not host:
        raise BackendError(f"model {spec.name}: no host {spec.host!r} in the registry's hosts map")
    if spec.backend == "ollama":
        inner: Backend = OllamaBackend(host, spec.model, spec.keep_alive, spec.options.get("num_ctx") or spec.context,
                                       timeout=spec.timeout_s, think=spec.think, **kw)
    else:
        inner = OpenAICompatBackend(host, spec.model, spec.api_key_env or None, timeout=spec.timeout_s, **kw)
    if spec.tool_mode == "json_schema":
        return JsonSchemaBackend(inner)
    return JsonTextBackend(inner) if spec.tool_mode == "json_text" else inner
