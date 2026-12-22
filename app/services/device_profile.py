"""What this PC can do, and the media limits that follow from it.

:func:`probe` reads the device: RAM, CPU cores and threads and free disk space (psutil), and dedicated VRAM
(``GPU_VRAM_MB`` when set, else the size the model manager found, else the display adapter's size in the Windows
registry). The media limits are formulas over those numbers, written in ``.env`` (see ``.env.example``, section
"Media limits")::

    MEDIA_VIDEO_MAX_MINUTES="clamp(vram_gb * 2 + ram_gb * 0.25, 2, 60)"
    MEDIA_AUDIO_MAX_MINUTES="clamp(ram_gb * 2 + cpu_cores, 5, 180)"

Variables: ``ram_gb``, ``vram_gb``, ``cpu_cores``, ``cpu_threads``, ``disk_free_gb``, ``gpu`` (1 or 0). Functions:
``min``, ``max``, ``clamp``, ``round``, ``floor``, ``ceil``. A plain number works too. Formulas are evaluated by
app/services/safe_formula.py (an ``ast`` whitelist, never ``eval``); a broken one falls back to the default with a
logged warning. :class:`MediaLimits` (one instance per process) computes them at startup;
``GET /api/media-understanding/limits`` shows the result.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import threading
from dataclasses import asdict, dataclass
from typing import Any

from app.services.safe_formula import FormulaError, evaluate_or
from app.services.startup import on_startup

logger = logging.getLogger(__name__)
GIB = 2**30

#: setting -> (default formula, unit, what it limits). Each is read from the environment / .env.
MEDIA_FORMULAS: dict[str, tuple[str, str, str]] = {
    "MEDIA_VIDEO_MAX_MINUTES": ("clamp(vram_gb * 2 + ram_gb * 0.25, 2, 60)", "minutes",
                                "longest video Elvin reads (frames + transcript)"),
    "MEDIA_AUDIO_MAX_MINUTES": ("clamp(ram_gb * 2 + cpu_cores, 5, 180)", "minutes",
                                "longest audio file Elvin transcribes"),
    "MEDIA_VIDEO_MAX_FRAMES": ("clamp(8 + vram_gb, 8, 32)", "frames", "most keyframes described per video"),
    "MEDIA_FRAME_EVERY_S": ("10", "seconds", "a keyframe at least this often when the scene does not change"),
    "MEDIA_VISION_BATCH": ("clamp(round(vram_gb / 4), 1, 4)", "frames", "frames sent to the vision model at once"),
}
#: The smallest sensible value of each limit (a formula that gives less is raised to it).
MINIMUMS = {"MEDIA_VIDEO_MAX_MINUTES": 0.5, "MEDIA_AUDIO_MAX_MINUTES": 0.5, "MEDIA_VIDEO_MAX_FRAMES": 1,
            "MEDIA_FRAME_EVERY_S": 1, "MEDIA_VISION_BATCH": 1}


@dataclass(frozen=True)
class DeviceProfile:
    ram_gb: float
    vram_gb: float
    cpu_cores: int
    cpu_threads: int
    disk_free_gb: float
    gpu: int
    vram_source: str = ""

    def variables(self) -> dict[str, float]:
        return {"ram_gb": self.ram_gb, "vram_gb": self.vram_gb, "cpu_cores": float(self.cpu_cores),
                "cpu_threads": float(self.cpu_threads), "disk_free_gb": self.disk_free_gb, "gpu": float(self.gpu)}


def _registry_vram() -> int:
    """The largest display adapter memory Windows records (``HardwareInformation.qwMemorySize``); 0 if unknown."""
    if sys.platform != "win32":
        return 0
    import winreg

    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    best = 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as key:
            for i in range(64):
                try:
                    sub = winreg.EnumKey(key, i)
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                for value_name in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                    try:
                        with winreg.OpenKey(key, sub) as adapter:
                            raw, _kind = winreg.QueryValueEx(adapter, value_name)
                    except OSError:
                        continue
                    size = int.from_bytes(raw[:8], "little") if isinstance(raw, bytes) else int(raw or 0)
                    best = max(best, size)
                    break
    except OSError:
        return 0
    return best


def vram_bytes() -> tuple[int, str]:
    """Dedicated VRAM in bytes and where the figure came from."""
    try:
        from app.core.config import get_settings

        configured = int(get_settings().GPU_VRAM_MB or 0)
    except Exception:  # noqa: BLE001 - settings unavailable (tools): probe instead
        configured = 0
    if configured > 0:
        return configured * 2**20, "GPU_VRAM_MB"
    try:
        from app.services.model_manager import get_manager

        found = int(getattr(get_manager(), "vram_total", 0) or 0)
        if found > 0:
            return found, "llama-server --list-devices"
    except Exception:
        logger.debug("model manager VRAM unknown", exc_info=True)
    try:
        found = _registry_vram()
    except Exception:  # noqa: BLE001 - registry unreadable
        found = 0
    return (found, "Windows display adapter") if found > 0 else (0, "no GPU found")


def probe(path: str | os.PathLike[str] | None = None) -> DeviceProfile:
    """Read this device now (blocking: call it in a thread from async code)."""
    import psutil

    from app.core.config import BASE_DIR

    try:
        disk_free = shutil.disk_usage(str(path or BASE_DIR)).free
    except OSError:
        disk_free = 0
    vram, source = vram_bytes()
    threads = psutil.cpu_count(logical=True) or 1
    return DeviceProfile(ram_gb=round(psutil.virtual_memory().total / GIB, 2), vram_gb=round(vram / GIB, 2),
                         cpu_cores=psutil.cpu_count(logical=False) or threads, cpu_threads=threads,
                         disk_free_gb=round(disk_free / GIB, 1), gpu=1 if vram > 0 else 0, vram_source=source)


class MediaLimits:
    """The media limits of this device (one instance per process: ``MediaLimits() is MediaLimits()``).
    :meth:`compute` evaluates every formula in :data:`MEDIA_FORMULAS` from the environment for a device profile."""

    _instance: MediaLimits | None = None
    _guard = threading.Lock()
    profile: DeviceProfile | None
    values: dict[str, float]
    details: dict[str, dict[str, Any]]

    def __new__(cls) -> MediaLimits:
        with cls._guard:
            if cls._instance is None:
                inst = super().__new__(cls)
                inst.profile, inst.values, inst.details = None, {}, {}
                cls._instance = inst
            return cls._instance

    def compute(self, profile: DeviceProfile | None = None, *, reload_env: bool = False) -> dict[str, float]:
        if reload_env:
            try:
                from app.core.config import load_env_file

                load_env_file()
            except Exception:
                logger.debug(".env not reloaded", exc_info=True)
        profile = profile or probe()
        variables = profile.variables()
        values: dict[str, float] = {}
        details: dict[str, dict[str, Any]] = {}
        for name, (default, unit, what) in MEDIA_FORMULAS.items():
            raw = os.environ.get(name)
            try:
                value, used, error = evaluate_or(raw, default, variables)
            except FormulaError as exc:  # the default itself failed: should never happen
                logger.error("media limit %s: the default formula failed (%s)", name, exc)
                value, used, error = MINIMUMS[name], str(MINIMUMS[name]), str(exc)
            if error:
                logger.warning("%s=%r is not a valid formula (%s) - using the default %r", name, raw, error, default)
            value = max(float(MINIMUMS[name]), value)
            value = round(value, 1) if unit in ("minutes", "seconds") else float(round(value))
            values[name] = value
            details[name] = {"value": value, "unit": unit, "what": what, "formula": used, "default": default,
                             "configured": raw.strip() if raw and raw.strip() else None, "error": error or None}
        self.profile, self.values, self.details = profile, values, details
        return values

    def ensure(self) -> MediaLimits:
        if not self.values:
            self.compute()
        return self

    def get(self, name: str) -> float:
        return self.ensure().values[name]

    def as_dict(self) -> dict[str, Any]:
        self.ensure()
        return {"device": asdict(self.profile) if self.profile else None, "limits": self.details,
                "video_max_minutes": self.values["MEDIA_VIDEO_MAX_MINUTES"],
                "audio_max_minutes": self.values["MEDIA_AUDIO_MAX_MINUTES"],
                "help": "Set these in .env as a number or a formula over ram_gb, vram_gb, cpu_cores, cpu_threads, "
                        "disk_free_gb and gpu (functions: min, max, clamp, round, floor, ceil), then restart Elvin."}

    def settings_view(self) -> dict[str, float]:
        """The limits as the Settings page lists them (``media_video_max_minutes`` -> 43.8 ...)."""
        return {name.lower(): value for name, value in self.ensure().values.items()}


def media_limits() -> MediaLimits:
    return MediaLimits()


@on_startup
async def _compute_media_limits(settings: Any) -> None:
    """Computed at startup in the background (the first use computes them otherwise)."""
    values = await asyncio.to_thread(media_limits().compute)
    logger.info("media limits for this device: %s", values)
