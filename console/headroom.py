"""Headroom maths for the Machines panel: will the next model fit, and is memory running low?

Pure functions over numbers in GB, so they are easy to test. The words they return are what the page shows.
A loaded Ollama model counts as freeable: Ollama swaps it out when the next model needs the room, so the pool a new
model can use is the free memory plus what Ollama's own loaded models hold.
"""

from __future__ import annotations

from sandbox.slots import kv_total_gb

RAM_LOW_GB = 4.0  # below this much free RAM a worker has been killed before, and it is also the reserve kept after a load
COMMIT_LOW_PCT = 90.0
OVERHEAD_GB = 0.5  # context cache and runtime buffers on top of the model file


def ram_low(free_gb: float | None, commit_percent: float | None) -> dict:
    reasons = []
    if free_gb is not None and free_gb < RAM_LOW_GB:
        reasons.append(f"only {free_gb:.1f} GB RAM free (below {RAM_LOW_GB:.0f} GB)")
    if commit_percent is not None and commit_percent > COMMIT_LOW_PCT:
        reasons.append(f"commit charge at {commit_percent:.0f}% (above {COMMIT_LOW_PCT:.0f}%)")
    return {"flag": bool(reasons), "reasons": reasons}


def _gb(x: float) -> str:
    return f"{x:.1f} GB"


def fit(model: str, model_gb: float | None, vram_free_gb: float | None, ram_free_gb: float | None, loaded: bool = False,
        slots: int = 1, kv_gb: float = 0.0) -> dict:
    """Verdict for loading `model` next at `slots` parallel slots, each needing `kv_gb` of context cache on top of the model.
    When it does not fit at that many slots the answer also says how many do (`slots_fit`, 0 when not even one).
    verdict: loaded | fits_vram | split | tight | no | unknown."""
    out = _fit_at(model, model_gb, vram_free_gb, ram_free_gb, loaded, slots, kv_gb)
    out["slots"], out["slots_fit"] = slots, slots
    if slots > 1 and out["verdict"] in ("tight", "no"):
        for n in range(slots - 1, 0, -1):
            alt = _fit_at(model, model_gb, vram_free_gb, ram_free_gb, loaded, n, kv_gb)
            if alt["verdict"] in ("fits_vram", "split"):
                out["slots_fit"] = n
                out["text"] += f" {n} of {slots} slots would fit."
                break
        else:
            out["slots_fit"] = 0
    return out


def _fit_at(model: str, model_gb: float | None, vram_free_gb: float | None, ram_free_gb: float | None, loaded: bool, slots: int, kv_gb: float) -> dict:
    base = {"model": model, "model_gb": model_gb, "vram_free_gb": vram_free_gb, "ram_free_gb": ram_free_gb, "ram_after_gb": None, "shortfall_gb": None}
    if loaded:
        return {**base, "verdict": "loaded", "text": f"{model} is already loaded."}
    if model_gb is None:
        return {**base, "verdict": "unknown", "text": f"Size of {model} is not known, so the fit cannot be checked."}
    cache = kv_total_gb(kv_gb, slots)
    need = model_gb + OVERHEAD_GB + cache
    if cache:
        base["kv_gb"] = round(cache, 2)
        model = f"{model} with {slots} slots ({_gb(cache)} of context cache)"
    if vram_free_gb is None:
        if ram_free_gb is not None and need <= ram_free_gb - RAM_LOW_GB:
            return {**base, "verdict": "unknown", "text": f"{model} needs about {_gb(need)}. VRAM is not known here; RAM has room."}
        return {**base, "verdict": "unknown", "text": f"{model} needs about {_gb(need)}. Free VRAM is not known for this machine."}
    if need <= vram_free_gb:
        return {**base, "verdict": "fits_vram", "text": f"{model} fits in free VRAM, {_gb(vram_free_gb - need)} to spare."}
    spill = need - max(vram_free_gb, 0.0)
    if ram_free_gb is None:
        return {**base, "verdict": "unknown", "text": f"{model} needs about {_gb(spill)} beyond VRAM. RAM is not reported for this machine."}
    after = ram_free_gb - spill
    base["ram_after_gb"] = round(after, 2)
    if after >= RAM_LOW_GB:
        return {**base, "verdict": "split", "text": f"{model} needs VRAM plus {_gb(spill)} of RAM, leaving {_gb(after)} RAM free."}
    if after >= 0:
        return {**base, "verdict": "tight", "text": f"{model} needs VRAM plus {_gb(spill)} of RAM, leaving only {_gb(after)} RAM free (reserve is {RAM_LOW_GB:.0f} GB)."}
    short = -after
    base["shortfall_gb"] = round(short, 2)
    return {**base, "verdict": "no", "text": f"{model} does not fit: short by {_gb(short)} of memory."}
