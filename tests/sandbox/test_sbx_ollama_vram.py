"""Ollama's /api/ps under-reports some models (gemma4:e4b: 0.52 GB listed, about 5 GB really held by its runner). The
guards must count the GPU memory Ollama's own processes hold as ours, or they yield on their own model forever."""

from __future__ import annotations

from hoststats.probe import HostProbe, HostSample
from sandbox.spare import SpareConfig, SpareGate
from tests.sandbox.test_sbx_stats_headroom import GIB, guard, ours

GEMMA = [{"name": "gemma4:e4b", "size": int(0.52 * GIB), "size_vram": int(0.52 * GIB)}]


def test_polite_guard_counts_ollama_process_memory_as_ours():
    # 6.4 GB used, /api/ps claims 0.52, Ollama's runner really holds 5.15: other programs hold about 1.2 GB
    g = guard(lambda: HostSample(vram_used_gb=6.4, gpu_util=10.0, ollama_vram_gb=5.15), GEMMA)
    ours(g, "gemma4:e4b")
    assert g.blocker("gemma4:e4b") == ""


def test_without_the_process_number_the_old_misreading_still_shows():
    g = guard(lambda: HostSample(vram_used_gb=6.4, gpu_util=10.0), GEMMA)
    ours(g, "gemma4:e4b")
    assert "another program is using 5.9 GB" in g.blocker("gemma4:e4b")


def test_a_real_other_program_still_blocks():
    g = guard(lambda: HostSample(vram_used_gb=8.0, gpu_util=10.0, ollama_vram_gb=2.0), GEMMA)
    ours(g, "gemma4:e4b")
    assert "another program is using 6.0 GB" in g.blocker("gemma4:e4b")


class _Probe:
    def __init__(self, s):
        self.s = s

    def sample(self):
        return self.s


def _gate(s):
    gate = SpareGate(SpareConfig(), _Probe(s))
    gate.resident = lambda: (0.52, ["gemma4:e4b"])
    return gate


def test_spare_gate_counts_ollama_process_memory_as_ours():
    base = dict(ram_free_gb=20.0, ram_total_gb=32.0, commit_pct=50.0, vram_total_gb=8.0, vram_used_gb=6.4, gpu_util=10.0, idle_s=9999.0)
    assert _gate(HostSample(**base, ollama_vram_gb=5.15)).blocker() == ""
    assert "another program" in _gate(HostSample(**base)).blocker()


class _Reader:
    def memory(self):
        return {"ram_total": 32 * GIB, "ram_free": 20 * GIB}

    def gpu(self):
        return None

    def input_idle_seconds(self):
        return None

    def ollama_vram_bytes(self):
        return 5 * GIB


def test_probe_carries_the_measured_number_and_none_when_unknown():
    assert HostProbe(_Reader()).sample().ollama_vram_gb == 5.0
    r = _Reader()
    r.ollama_vram_bytes = lambda: None
    assert HostProbe(r).sample().ollama_vram_gb is None
