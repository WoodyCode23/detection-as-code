"""Memory arithmetic for parallel slots.

Ollama allocates the context cache (KV cache) for every parallel slot up front: with OLLAMA_NUM_PARALLEL=4 and an
8k context it holds four 8k caches next to the weights. So the room a model needs grows with the number of slots,
and a model that fits at one slot may not fit at four. These helpers estimate that growth; SpareGate.fits and the
console's "fits next?" check both use them, so the worker and the page agree.
"""

from __future__ import annotations

# GB of cache per billion parameters, per slot, at an 8k context with a q8_0 cache. Measured shape: a llama-style 8B
# (32 layers, 8 KV heads of 128) needs 2 x 32 x 8 x 128 bytes x 8192 = 0.54 GB per slot at q8_0, about 0.07 GB per
# billion parameters. 0.15 was the fp16 figure and made a 7B look like it could only run one slot of four.
KV_GB_PER_B_PARAMS = 0.075
WEIGHTS_GB_PER_B_PARAMS = 0.6  # about 4.8 bits per weight, the same rule SpareGate uses when no size is known


def kv_gb_per_slot(params_b: float | None = None, size_gb: float | None = None, override: float | None = None) -> float:
    """GB of context cache one slot needs. `override` (workers.yaml kv_gb_per_slot) wins; else it is estimated from the
    parameter count, or from the model file size when the parameter count is not known."""
    if override is not None:
        return max(float(override), 0.0)
    if params_b:
        return round(float(params_b) * KV_GB_PER_B_PARAMS, 3)
    if size_gb:
        return round(float(size_gb) / WEIGHTS_GB_PER_B_PARAMS * KV_GB_PER_B_PARAMS, 3)
    return 0.0


def kv_total_gb(kv_per_slot: float, slots: int) -> float:
    """The cache memory to add to the model's size. One slot is already covered by the fixed runtime overhead the
    fit checks include, so the cache only counts once there is more than one slot."""
    return kv_per_slot * slots if slots > 1 else 0.0


def largest_fitting(fits_at, slots: int) -> int:
    """The most slots (at most `slots`, at least 1) for which fits_at(n) is true; 0 when not even one slot fits."""
    for n in range(max(int(slots), 1), 0, -1):
        if fits_at(n):
            return n
    return 0
