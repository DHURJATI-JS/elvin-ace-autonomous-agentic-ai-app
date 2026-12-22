"""How much GPU memory is in use, read from the Windows WDDM performance counters (the numbers Task Manager shows).

On Windows, Vulkan's "free memory" figure is a budget for one process and does not count other apps. It reported
~10 GB free when 2 GB was really left. So the helper-model placement reads the adapter-wide counters instead.
``shared`` is system RAM that the GPU is using. When the total (dedicated + shared) goes above the card's size,
the card is over-full and Windows moves model memory out of VRAM while it is in use. Gemma dropped from ~37 to ~3
tokens/s when Elvin's helpers did that. Shared memory alone is no alarm: a healthy Gemma kept 1.1 GB there.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)
MIB = 2**20
_LUID = re.compile(r"luid_0x[0-9a-f]+_0x[0-9a-f]+", re.I)
_PID = re.compile(r"^pid_(\d+)_", re.I)
_DEVICE = re.compile(r"\((\d+)\s*MiB,")
_total_cache: dict[str, int] = {}


@dataclass(frozen=True)
class GpuMemory:
    total: int  # dedicated VRAM in bytes (0 = unknown)
    used: int  # dedicated VRAM in use, all processes
    shared: int  # system RAM in use by the GPU, all processes
    procs: dict[int, tuple[int, int]] = field(default_factory=dict)  # pid -> (dedicated, shared)

    @property
    def demand(self) -> int:
        """Everything the GPU holds, wherever it lives. Above ``total`` means something has spilled."""
        return self.used + self.shared

    @property
    def free(self) -> int:
        return self.total - self.demand if self.total else 0


def _counter(path: str) -> dict[str, int]:
    import win32pdh  # pywin32, Windows only

    query = win32pdh.OpenQuery()
    try:
        handle = win32pdh.AddEnglishCounter(query, path)
        win32pdh.CollectQueryData(query)
        return {k: int(v) for k, v in win32pdh.GetFormattedCounterArray(handle, win32pdh.PDH_FMT_LARGE).items()}
    finally:
        win32pdh.CloseQuery(query)


def parse(total: int, adapter_ded: dict[str, int], adapter_shared: dict[str, int], proc_ded: dict[str, int],
          proc_shared: dict[str, int]) -> GpuMemory | None:
    """Pick the busiest adapter (the discrete GPU; an integrated one sits near zero) and add up its processes."""
    if not adapter_ded:
        return None
    adapter = max(adapter_ded, key=lambda k: adapter_ded[k])
    m = _LUID.search(adapter)
    luid = m.group(0).lower() if m else ""
    procs: dict[int, list[int]] = {}
    for table, slot in ((proc_ded, 0), (proc_shared, 1)):
        for name, value in table.items():
            pm = _PID.match(name)
            if pm is None or (luid and luid not in name.lower()):
                continue
            procs.setdefault(int(pm.group(1)), [0, 0])[slot] += value
    return GpuMemory(total=total, used=adapter_ded[adapter], shared=adapter_shared.get(adapter, 0),
                     procs={pid: (v[0], v[1]) for pid, v in procs.items()})


def read(total: int = 0) -> GpuMemory | None:
    """The GPU's memory right now, or None where the counters cannot be read (not Windows, no pywin32)."""
    if sys.platform != "win32":
        return None
    try:
        return parse(total, _counter(r"\GPU Adapter Memory(*)\Dedicated Usage"),
                     _counter(r"\GPU Adapter Memory(*)\Shared Usage"),
                     _counter(r"\GPU Process Memory(*)\Dedicated Usage"),
                     _counter(r"\GPU Process Memory(*)\Shared Usage"))
    except Exception:  # counters unavailable: placement falls back to the settings alone
        logger.debug("GPU memory counters unavailable", exc_info=True)
        return None


def total_vram(exe: str, configured_mb: int = 0) -> int:
    """Dedicated VRAM in bytes. GPU_VRAM_MB when set, else the largest device that llama-server lists. Cached."""
    if configured_mb > 0:
        return configured_mb * MIB
    if exe in _total_cache:
        return _total_cache[exe]
    total = 0
    try:
        out = subprocess.run([exe, "--list-devices"], capture_output=True, text=True, timeout=30,  # noqa: S603
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        sizes = [int(v) for v in _DEVICE.findall((out.stdout or "") + (out.stderr or ""))]
        total = max(sizes) * MIB if sizes else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        total = 0
    _total_cache[exe] = total
    return total
