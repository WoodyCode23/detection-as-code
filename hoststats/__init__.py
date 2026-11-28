"""Host measurement (RAM, commit, CPU, NVML GPU, input idle) shared by the console, the sandbox and nightops.

sysinfo.py does the reading (the only ctypes here); probe.py turns it into one flat sample for decisions."""
