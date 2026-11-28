"""The optional narrative writer: a registry model, off by default, never the model under test.

Enable it by writing reviews-out/writer.json: {"writer": "<name in sandbox models.yaml>"}. Nothing in the console
calls it; only `python -m reviews writeup --narrative` does.
"""

from __future__ import annotations

import json

from sandbox.backends.registry import ModelSpec, Registry

from .sources import Sources
from .store import ReviewError


def configured_writer(src: Sources) -> str | None:
    p = src.writer_config_path
    if not p.is_file():
        return None
    name = (json.loads(p.read_text(encoding="utf-8")) or {}).get("writer")
    return name or None


def _identity(spec: ModelSpec) -> tuple:
    return (spec.backend, spec.model or spec.script)


def check_independent(writer: str, under_test: set[str], registry: Registry) -> ModelSpec:
    """The writer must be in the registry and must not be (or serve the same model as) any model under test."""
    if writer not in registry.models:
        raise ReviewError(f"writer {writer!r} is not in {registry.source.name}")
    spec = registry.models[writer]
    for name in under_test:
        if name == writer:
            raise ReviewError(f"the writer {writer!r} is the model under test; choose a different writer")
        other = registry.models.get(name)
        if other and _identity(other) == _identity(spec):
            raise ReviewError(f"the writer {writer!r} serves the same model as {name!r}, which is under test")
    return spec
