"""One flat, uncached reading of the host for decisions (run modes): free RAM, commit, VRAM, GPU use, input idle.

Anything that cannot be read is None, never zero, and callers treat None as "no reason to pause" for that number.
`reader` is injectable so tests never touch the real machine."""

from __future__ import annotations

from dataclasses import dataclass

from .sysinfo import GB, Reader


@dataclass
class HostSample:
    ram_free_gb: float | None = None
    ram_total_gb: float | None = None
    commit_pct: float | None = None
    commit_used_gb: float | None = None
    commit_limit_gb: float | None = None
    vram_total_gb: float | None = None
    vram_used_gb: float | None = None
    gpu_util: float | None = None
    idle_s: float | None = None
    ollama_vram_gb: float | None = None  # measured from the OS, per process: Ollama's own GPU memory on this machine

    @property
    def vram_free_gb(self) -> float | None:
        if self.vram_total_gb is None or self.vram_used_gb is None:
            return None
        return max(self.vram_total_gb - self.vram_used_gb, 0.0)


class HostProbe:
    def __init__(self, reader: Reader | None = None):
        self.reader = reader or Reader()

    def sample(self) -> HostSample:
        s = HostSample()
        try:
            m = self.reader.memory()
            s.ram_free_gb, s.ram_total_gb = m["ram_free"] / GB, m["ram_total"] / GB
            cl, cu = m.get("commit_limit"), m.get("commit_used")
            if cl and cu is not None:
                s.commit_pct = 100.0 * cu / cl
                s.commit_used_gb, s.commit_limit_gb = cu / GB, cl / GB
        except Exception:
            pass
        try:
            g = self.reader.gpu()
        except Exception:
            g = None
        if g:
            s.vram_total_gb, s.vram_used_gb = g["vram_total"] / GB, g["vram_used"] / GB
            s.gpu_util = g.get("util")
        try:
            s.idle_s = self.reader.input_idle_seconds()
        except Exception:
            s.idle_s = None
        try:
            ob = self.reader.ollama_vram_bytes() if hasattr(self.reader, "ollama_vram_bytes") else None
            s.ollama_vram_gb = None if ob is None else ob / GB
        except Exception:
            s.ollama_vram_gb = None
        return s


def sample_from_payload(d: dict) -> HostSample | None:
    """A HostSample from a stats agent's /v1/stats document (see hoststats/agent.py), or None if it is not one.
    Fields the agent could not read stay None, exactly as in HostProbe.sample()."""
    if not isinstance(d, dict) or not isinstance(d.get("ram"), dict):
        return None

    def num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    s = HostSample()
    ram = d["ram"]
    if ram.get("available"):
        s.ram_free_gb, s.ram_total_gb = num(ram.get("free_gb")), num(ram.get("total_gb"))
        s.commit_pct, s.commit_used_gb, s.commit_limit_gb = num(ram.get("commit_percent")), num(ram.get("commit_used_gb")), num(ram.get("commit_limit_gb"))
    g = d.get("gpu")
    if isinstance(g, dict) and g.get("available"):
        s.vram_total_gb, s.vram_used_gb, s.gpu_util = num(g.get("vram_total_gb")), num(g.get("vram_used_gb")), num(g.get("util_percent"))
        s.ollama_vram_gb = num(g.get("ollama_vram_gb"))  # absent from older agents: then None, as before
    s.idle_s = num(d.get("input_idle_s"))
    return s
