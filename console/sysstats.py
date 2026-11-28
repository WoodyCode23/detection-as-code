"""The console's name for the host numbers. The code lives in hoststats/sysinfo.py (the one place that measures the
host, and the only ctypes user besides nightops); this module only re-exports it so the console never imports ctypes."""

from hoststats.sysinfo import (GB, GPU_UNAVAILABLE, HISTORY_POINTS, HISTORY_SECONDS, SAMPLE_EVERY_S, Nvml, Reader, SysStats,  # noqa: F401
                               default_models_dir, gb, linux_cpu_times, linux_memory, load_nvml, windows_cpu_times, windows_memory)
