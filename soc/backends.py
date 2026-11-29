"""Role backends: the sandbox harness's Ollama backend in json_schema mode, or the scripted stand-in.

The reply must be one JSON object, so no tools are sent. For Ollama the request carries `format` (the role's output
schema), which constrains decoding; a compact copy of the schema is also in the prompt. Calls go to the model host
named in the config and nowhere else."""

from __future__ import annotations

from sandbox.backends.base import Backend, BackendError
from sandbox.backends.ollama import OllamaBackend
from sandbox.backends.registry import ModelSpec

from .scripted import RoleScriptedBackend


def make_role_backend(spec: ModelSpec, hosts: dict[str, str], http=None, script: dict | None = None) -> Backend:
    if spec.backend == "scripted":
        return RoleScriptedBackend(script)
    if spec.backend != "ollama":
        raise BackendError(f"model {spec.name}: the team supports the ollama and scripted backends in phase 1, not {spec.backend}")
    host = hosts.get(spec.host) or spec.base_url
    if not host:
        raise BackendError(f"model {spec.name}: no host {spec.host!r} in the config's hosts map")
    kw = {"http": http} if http else {}
    return OllamaBackend(host, spec.model, spec.keep_alive, spec.options.get("num_ctx") or spec.context, timeout=spec.timeout_s, think=spec.think, **kw)
