"""Loads / unloads local model runtimes on demand and arbitrates the single GPU.

Runtimes (all optional except embeddings; a missing one only disables its feature, with the reason shown):

    name        feature      gpu         how
    embed       embeddings   none/shared llama-server --embeddings (Qwen3-Embedding / EmbeddingGemma)
    rerank      rerank       none        llama-server --reranking (optional)
    flux        image        EXCLUSIVE   stable-diffusion.cpp sd-server (FLUX.2)
    acestep     music        EXCLUSIVE   ACE-Step 1.5 REST API server
    qwen_gpu    code_gpu     EXCLUSIVE   llama-server with Qwen3-Coder 30B on the GPU
    voice       voice, stt   shared      scripts/voice_server.py (Chatterbox turbo clone + Whisper large-v3-turbo)

EXCLUSIVE means the whole GPU: the user's LLM gateway is asked to hand its GPU over (lease renewed every 30 s,
``/control/gpu/release``) before the runtime starts; when no exclusive runtime has been used for its idle time
(and GPU_HOLD_S), it is stopped and the gateway gets the GPU back (``/control/gpu/restore``). Only one
exclusive runtime runs at a time; a request for another one waits for the current one to finish its work.
Docker Model Runner models are unloaded after DMR_IDLE_UNLOAD_S without use.

The gateway can confirm the hand-over while its Gemma keeps running. Two large models on one card are slow both, and
Gemma stays at a tenth of its speed for minutes afterwards. So the app looks: when Gemma is still there, the code model
runs on the processor instead (:data:`CPU_CAPABLE`; about as fast as on the shared card) and the GPU goes back at once.

The helpers (embed, rerank) share the GPU with the gateway's Gemma only while the measured free VRAM allows it
(app.services.gpu_memory). Every 30 s the watcher moves a helper back to the CPU if the card is over-full, because
then Windows spills Gemma into system RAM and replies get ~10x slower.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shlex
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.core.config import BASE_DIR, env, get_settings
from app.core.limits import LIMITS
from app.services import gpu_memory

logger = logging.getLogger(__name__)
LOG_DIR = BASE_DIR / "data" / "logs"
RUN_DIR = BASE_DIR / "data" / "run"
NEEDS_FILE = RUN_DIR / "gpu_needs.json"  # VRAM each helper took last time on the GPU (MiB), by model + layers
AUX_PLACE_ORDER = ("rerank", "embed")  # onto the GPU: the reranker first (small, gains the most)
DMR_FALLBACK_IDLE_S = 60  # the Docker Gemma fallback is unloaded this long after its last use once the gateway is back
#: Exclusive models that can also run on the processor. Measured with Qwen3-Coder 30B (2026-12-20): alone on the GPU
#: 20-27 tokens/s, next to a Gemma that did not make way 8-10, on the processor 9-13, and Gemma keeps its full speed.
CPU_CAPABLE = frozenset({"qwen_gpu"})
HANDOVER_CHECK_S = 12.0  # how long the gateway's model server may take to stop
HANDOVER_RETRY_S = 900.0  # after a failed hand-over the next one is tried after this time
CPU_SPARE_RAM = 1536 * gpu_memory.MIB
CPU_IDLE_S = 20.0  # on the processor it fills 17 GB of memory and loads again in 7 s: unloaded right after its work
HELPERS_STAY_OFF_S = 3600.0  # a helper had to leave the GPU because Gemma got slow: no new attempt for an hour
#: Gemma runs at full speed with about 1.1 GB in shared memory. More means that Windows has moved part of it out.
GEMMA_SHARED_OK = 1400 * gpu_memory.MIB


class FeatureUnavailable(RuntimeError):
    """The runtime behind a feature is not installed / configured / able to start."""


@dataclass
class Runtime:
    name: str
    label: str
    feature: str
    gpu: str  # none | shared | exclusive
    port: int
    idle_s: int
    ready_path: str = "/health"
    key: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    proc: subprocess.Popen | None = None
    inflight: int = 0
    last_used: float = 0.0
    started_at: float = 0.0
    last_error: str = ""
    state: str = "stopped"  # stopped | starting | running | stopping | error
    external: bool = False  # someone else runs it (external URL): we only probe
    device: str = "cpu"  # where an auxiliary runtime (embed/rerank) currently runs: gpu | cpu
    pin_device: str | None = None  # a move decided by rebalance_aux(): the next start uses this device

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def holds_gpu(self) -> bool:
        """Takes the whole GPU while it is loaded (the code model can also run on the processor)."""
        return self.gpu == "exclusive" and self.device != "cpu"

    def public(self) -> dict[str, Any]:
        ok, why = configured(self.name)
        return {"name": self.name, "label": self.label, "feature": self.feature, "gpu": self.gpu, "port": self.port,
                "state": self.state, "inflight": self.inflight, "configured": ok, "reason": why, "device": self.device,
                "idle_s": self.idle_s, "last_error": self.last_error,
                "last_used_ago_s": round(time.monotonic() - self.last_used) if self.last_used else None,
                "uptime_s": round(time.monotonic() - self.started_at) if self.state == "running" else 0}


def _exists(path: str) -> bool:
    return bool(path) and Path(path).is_file()


def configured(name: str) -> tuple[bool, str]:
    s = get_settings()
    if name == "embed":
        if not s.EMBED_MANAGED:
            return True, "external embedding server"
        if not _exists(s.EMBED_SERVER_EXE):
            return False, f"llama-server not found at {s.EMBED_SERVER_EXE}"
        if not _exists(s.EMBED_MODEL_PATH):
            return False, f"embedding model not found at {s.EMBED_MODEL_PATH}"
        return True, ""
    if name == "rerank":
        if not s.RERANK_MODEL_PATH:
            return False, "no reranker configured (RERANK_MODEL_PATH)"
        return (_exists(s.RERANK_MODEL_PATH), "" if _exists(s.RERANK_MODEL_PATH) else "reranker model missing")
    if name == "flux":
        if not s.FLUX_ENABLED:
            return False, "FLUX is switched off (FLUX_ENABLED=false)"
        missing = [k for k, v in {"FLUX_SERVER_EXE": s.FLUX_SERVER_EXE, "FLUX_MODEL": s.FLUX_MODEL,
                                  "FLUX_LLM": s.FLUX_LLM, "FLUX_VAE": s.FLUX_VAE}.items() if not _exists(v)]
        return (not missing, "" if not missing else "FLUX is not installed: missing " + ", ".join(missing))
    if name == "acestep":
        if not s.ACESTEP_ENABLED:
            return False, "music generation is switched off (ACESTEP_ENABLED=false)"
        if not s.ACESTEP_LAUNCH:
            return True, "external ACE-Step server (ACESTEP_URL)"
        try:
            argv = json.loads(s.ACESTEP_LAUNCH)
        except ValueError:
            return False, "ACESTEP_LAUNCH must be a JSON list"
        if not argv or not Path(argv[0]).exists():
            return False, "ACE-Step is not installed (see scripts/setup_acestep.ps1)"
        return True, ""
    if name == "voice":
        if not s.VOICE_ENABLED:
            return False, "voice cloning is switched off (VOICE_ENABLED=false)"
        script = BASE_DIR / "scripts" / "voice_server.py"
        if not _exists(s.VOICE_PYTHON):
            return False, "voice runtime not installed (VOICE_PYTHON is not set to a Python with Chatterbox)"
        if not script.is_file():
            return False, "scripts/voice_server.py is missing"
        return True, ""
    if name == "qwen_gpu":
        if not s.QWEN_GPU_ENABLED:
            return False, "GPU Qwen is switched off"
        if not _exists(s.QWEN_GPU_MODEL_PATH):
            return False, "Qwen3-Coder GGUF not found (QWEN_GPU_MODEL_PATH)"
        if not _exists(s.QWEN_GPU_EXE):
            return False, "llama-server not found (QWEN_GPU_EXE)"
        return True, ""
    return False, "unknown runtime"


def _aux_gpu(rt: Runtime) -> bool:
    """Start this helper on the GPU? A move decided by rebalance_aux() wins; otherwise ask the manager."""
    if rt.pin_device:
        return rt.pin_device == "gpu"
    return MANAGER.aux_on_gpu(rt.name)


def _need_key(name: str) -> str:
    s = get_settings()
    if name == "embed":
        return f"embed|{s.EMBED_MODEL_PATH}|{s.EMBED_GPU_LAYERS}|{s.EMBED_CTX}"
    return f"rerank|{s.RERANK_MODEL_PATH}"


def _estimate_need_mb(name: str) -> int:
    """VRAM a helper will take before it has run once: the offloaded share of its model file plus compute
    buffers. On the safe side: Qwen3-Embedding-8B at 18 layers estimates 3.4 GB, measured 3.1 GB."""
    s = get_settings()
    path = s.EMBED_MODEL_PATH if name == "embed" else s.RERANK_MODEL_PATH
    try:
        size_mb = Path(path).stat().st_size // gpu_memory.MIB
    except OSError:
        return 1024
    if name == "embed":
        share = 1.0 if s.EMBED_GPU_LAYERS >= 99 else min(1.0, s.EMBED_GPU_LAYERS / 32)
        return int(size_mb * share) + 768
    return size_mb + 512


def _take_models_lock() -> Any:
    """Only one Elvin process on this PC may run the local model servers: they share ports and pid files, and two
    managers kill and restart each other's helpers every 10 s (found live, when a second app instance started
    with the project's .env). Returns the open lock file (kept for the process lifetime; the OS frees the lock if
    the process dies) or None when another process holds it."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(RUN_DIR / "models.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _load_needs() -> dict[str, int]:
    try:
        data = json.loads(NEEDS_FILE.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _argv(rt: Runtime) -> tuple[list[str], dict[str, str], str | None]:
    s = get_settings()
    env = {k: v for k, v in os.environ.items()
           if not any(m in k.upper() for m in ("PASSWORD", "SECRET", "TOKEN", "API_KEY", "ENCRYPTION", "DATABASE_URL",
                                               "CONTROL_KEY"))}
    if rt.name == "embed":
        # one slot: an input may use the whole EMBED_CTX. llama-server's default (4 slots) left 2048 tokens per
        # input and longer notes / chunks were refused with HTTP 400 (live, 2026-12-17); on the CPU parallel slots
        # gain little anyway.
        argv = [s.EMBED_SERVER_EXE, "-m", s.EMBED_MODEL_PATH, "--embeddings", "--host", "127.0.0.1", "--port",
                str(rt.port), "-c", str(s.EMBED_CTX), "-ub", str(s.EMBED_CTX), "-b", str(s.EMBED_CTX), "-np", "1"]
        if rt.key:
            argv += ["--api-key", rt.key]
        gpu = _aux_gpu(rt)
        rt.device = "gpu" if gpu else "cpu"
        argv += ["-ngl", str(s.EMBED_GPU_LAYERS)] if gpu else ["--device", "none"]
        argv += shlex.split(s.EMBED_EXTRA_ARGS, posix=True)
        return argv, env, None
    if rt.name == "rerank":
        gpu = _aux_gpu(rt)
        rt.device = "gpu" if gpu else "cpu"
        return ([s.EMBED_SERVER_EXE, "-m", s.RERANK_MODEL_PATH, "--reranking", "--host", "127.0.0.1", "--port",
                 str(rt.port), "-c", "4096", "-ub", "1024", "-b", "1024", "--no-webui", "--api-key", rt.key,
                 *(["-ngl", "99"] if gpu else ["--device", "none"])], env, None)
    if rt.name == "flux":
        exe = Path(s.FLUX_SERVER_EXE)
        extra = [str(exe.parent)] + [d.strip() for d in s.FLUX_DLL_DIRS.split(";") if d.strip()]
        env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
        argv = [str(exe), "--diffusion-model", s.FLUX_MODEL, "--llm", s.FLUX_LLM, "--vae", s.FLUX_VAE,
                "--listen-ip", "127.0.0.1", "--listen-port", str(rt.port), "--api-key", rt.key,
                "--max-pending-jobs", "8", "--steps", str(s.FLUX_STEPS), "--cfg-scale", "1.0",
                "--sampling-method", "euler", "--log-level", "warn", *shlex.split(s.FLUX_EXTRA_ARGS, posix=True)]
        return argv, env, str(exe.parent)
    if rt.name == "acestep":
        argv = json.loads(s.ACESTEP_LAUNCH)
        key = s.ACESTEP_API_KEY.get_secret_value() if s.ACESTEP_API_KEY else rt.key
        rt.key = key
        env["ACESTEP_API_KEY"] = key
        return [str(a) for a in argv], env, s.ACESTEP_CWD or None
    if rt.name == "voice":
        env.update({"ELVIN_VOICE_KEY": rt.key, "ELVIN_VOICE_HOME": s.VOICE_HOME or str(BASE_DIR / "data" / "voices"),
                    "ELVIN_VOICE_MODEL": s.VOICE_MODEL, "ELVIN_VOICE_PORT": str(rt.port)})
        # -I: isolated mode (no user site-packages, cwd not on sys.path); --parent-pid: exits when the app dies.
        return ([s.VOICE_PYTHON, "-I", str(BASE_DIR / "scripts" / "voice_server.py"), "--parent-pid", str(os.getpid())],
                env, str(BASE_DIR))
    if rt.name == "qwen_gpu":
        return ([s.QWEN_GPU_EXE, "-m", s.QWEN_GPU_MODEL_PATH, "--host", "127.0.0.1", "--port", str(rt.port),
                 *(["-ngl", "99"] if rt.holds_gpu else ["--device", "none"]), "-c", str(s.QWEN_GPU_CTX), "--jinja",
                 "--no-webui", "--alias", "qwen-coder", "--api-key", rt.key], env, None)
    raise FeatureUnavailable(rt.name)


class ModelManager:
    def __init__(self) -> None:
        s = get_settings()
        from urllib.parse import urlsplit

        embed_port = urlsplit(s.LLM_BASE_URL).port or 18091
        ace_port = urlsplit(s.ACESTEP_URL).port or 18601
        self.runtimes: dict[str, Runtime] = {
            "embed": Runtime("embed", "Embeddings (llama-server)", "embeddings", "shared" if s.EMBED_GPU else "none",
                             embed_port, 0),
            "rerank": Runtime("rerank", "Reranker (llama-server)", "rerank", "none", s.RERANK_PORT, 1800),
            "flux": Runtime("flux", "FLUX image model", "image", "exclusive", s.FLUX_PORT, s.FLUX_IDLE_S,
                            "/sdapi/v1/sd-models"),
            "acestep": Runtime("acestep", "ACE-Step 1.5 music", "music", "exclusive", ace_port, s.ACESTEP_IDLE_S),
            "qwen_gpu": Runtime("qwen_gpu", "Qwen3-Coder (GPU)", "code_gpu", "exclusive", s.QWEN_GPU_PORT,
                                s.QWEN_GPU_IDLE_S),
            "voice": Runtime("voice", "Voice clone + Whisper turbo", "voice",
                             "exclusive" if s.VOICE_EXCLUSIVE_GPU else "shared", s.VOICE_PORT, s.VOICE_IDLE_S),
        }
        # The embedding client (app.services.llm) sends LLM_API_KEY: the managed server must expect exactly that.
        self.runtimes["embed"].key = s.LLM_API_KEY.get_secret_value() if s.LLM_API_KEY else ""
        self.runtimes["acestep"].external = not bool(s.ACESTEP_LAUNCH)
        for rt in self.runtimes.values():
            if rt.gpu == "exclusive":
                rt.device = "gpu"
        if not s.EMBED_MANAGED:
            self.runtimes["embed"].external = True
        self.gpu_owner: str | None = None
        self.gpu_released = False
        #: requests of this app to the gateway's Gemma that are not answered yet (llm_router._at_work): a hand-over
        #: lets them finish first (:meth:`_wait_gateway_answers`)
        self.gateway_work: set[int] = set()
        # True while SOMEONE ELSE (another app/agent) has the gateway's GPU handed over: we then keep our helper
        # models on the CPU too, so we never take VRAM they rely on.
        self.external_handover = False
        self._warned_shared_gpu = False  # "GPU hand-over incomplete" is said once per start
        self.handover_failed_at = 0.0  # the gateway said "released", but its Gemma kept running
        self._promote_later = False  # helpers wait until Gemma is whole again
        self._helpers_off_until = 0.0  # ... and after an attempt that made Gemma slow, this long
        self._gateway_proc: tuple[int, int] | None = None  # (port, pid) of the gateway's model server
        self._gateway_url = ""
        self._verify_task: asyncio.Task | None = None
        # Is the gateway's own model server on this PC loaded? While it is not, room is kept for it. None = unknown.
        self.gateway_model_up: bool | None = None
        self.vram_total = 0  # bytes; 0 = not measured (not Windows): placement follows the settings alone
        self._needs: dict[str, int] = _load_needs()
        # When this process last gave the GPU back to the gateway: its model server then needs ~10-60 s to load.
        self.restored_at = 0.0
        self.stale_handover = False
        # Another Elvin process runs the model servers: this one only uses them (no starts, kills or hand-overs).
        self.follower = False
        # MODELS_MANAGE=false: never take the models lock, so this process is a follower even while no other one runs,
        # and it never unloads Docker Model Runner models. For a throwaway instance next to the live app
        # (scripts/demo_instance.py).
        self.manage = bool(env("MODELS_MANAGE", True, bool))
        self._lock_fd: Any = None
        self._transition = asyncio.Lock()
        self._aux_lock = asyncio.Lock()
        #: when each helper last had to be started again after it stopped by itself (crash-loop brake)
        self._aux_respawns: dict[str, list[float]] = {}
        self._renew_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._dmr_last_used: dict[str, float] = {}
        self.events: list[dict[str, Any]] = []
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0), trust_env=False)

    # ------------------------------------------------------------------ status
    def exclusive_active(self) -> bool:
        return any(rt.holds_gpu and rt.state in ("starting", "running") for rt in self.runtimes.values())

    def aux_gpu_allowed(self) -> bool:
        """May the small helper models (embeddings, reranker) use the GPU right now? Not while an exclusive model
        owns it, not while the gateway has handed it over, and not while the voice server needs the room."""
        voice = self.runtimes["voice"]
        return not (self.exclusive_active() or self.gpu_released or self.external_handover
                    or voice.state in ("starting", "running"))

    async def refresh_gateway_state(self) -> bool:
        """Poll the gateway's /status; returns True when the external hand-over state changed."""
        s = get_settings()
        try:
            r = await self._http.get(f"{s.GATEWAY_CONTROL_URL.rstrip('/')}/status", timeout=4.0)
            handover = (r.json() or {}).get("gpu_handover", {}) if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return False
        by = str(handover.get("by") or "")
        external = handover.get("state") in ("released", "restoring") and not by.startswith("elvin-ace:")
        # Released by "elvin-ace:..." while this process holds nothing: a previous run (stopped mid-image) left the
        # lease behind, and Gemma stays off until it expires (2 min of 503s after a restart). start() gives it back.
        self.stale_handover = handover.get("state") == "released" and by.startswith("elvin-ace:") \
            and not self.gpu_released and self.gpu_owner is None
        changed = external != self.external_handover
        self.external_handover = external
        if changed:
            self._event("The gateway's GPU is handed over to " + (by or "another app") if external
                        else "The gateway has its GPU back")
        return changed

    def _aux_need(self, name: str) -> int:
        """Bytes this helper takes on the GPU: what it took last time there, else an estimate."""
        mb = self._needs.get(_need_key(name)) or _estimate_need_mb(name)
        return mb * gpu_memory.MIB

    def aux_fits_gpu(self, name: str, mem: gpu_memory.GpuMemory | None = None) -> bool:
        """Is there room for this helper on the GPU without pushing anything out into system RAM? Free memory is
        measured, and a helper already on the GPU counts its own share as free. While the gateway's model is not
        loaded, its room is kept free (chat comes first). A placed helper keeps its place down to half the headroom,
        so small changes in other apps' usage do not bounce it between GPU and CPU."""
        s = get_settings()
        if mem is None:
            mem = gpu_memory.read(self.vram_total)
        if mem is None or not mem.total:
            return True  # cannot measure here: the settings alone decide, as before
        rt = self.runtimes[name]
        own = (0, 0)
        if rt.device == "gpu" and rt.proc is not None and rt.proc.poll() is None:
            own = mem.procs.get(rt.proc.pid, (0, 0))
        held = own[0] + own[1]
        need = max(self._aux_need(name), held)
        reserve = s.GPU_GATEWAY_RESERVE_MB * gpu_memory.MIB if self.gateway_model_up is False else 0
        headroom = s.GPU_HEADROOM_MB * gpu_memory.MIB // (2 if held else 1)
        return mem.free + held - need - reserve >= headroom

    def aux_on_gpu(self, name: str) -> bool:
        s = get_settings()
        enabled = s.EMBED_GPU if name == "embed" else s.RERANK_GPU
        if not (enabled and self.aux_gpu_allowed() and self.aux_fits_gpu(name)):
            return False
        if time.monotonic() >= self._helpers_off_until and self.gemma_is_whole():
            return True
        self._promote_later = True
        return False

    async def rebalance_aux(self, promote: bool = True) -> None:
        """Move embed/rerank between the GPU and the CPU so they never compete with a heavy model for VRAM. They
        move off while an exclusive model or the voice server needs the GPU, or when its memory is over-full: then
        Windows spills Gemma into system RAM, ~10x slower. They move back (``promote``) when there is measured room.
        The embedding model moves off first because it frees the most; the reranker goes back on first."""
        s = get_settings()
        async with self._aux_lock:
            await self.refresh_gateway_model()
            allowed = self.aux_gpu_allowed()
            whole = await asyncio.to_thread(self.gemma_is_whole)
            enabled = {"embed": s.EMBED_GPU, "rerank": s.RERANK_GPU}
            for name in reversed(AUX_PLACE_ORDER):
                rt = self.runtimes[name]
                if rt.external or rt.state != "running" or rt.device != "gpu":
                    continue
                if enabled[name] and allowed and whole and self.aux_fits_gpu(name):
                    continue
                why = "" if not (enabled[name] and allowed) else ": the GPU's memory is full" if whole else \
                    ": Gemma got slow next to it"
                if not whole and allowed:  # the counters said that there was room, and there was not enough
                    self._helpers_off_until = time.monotonic() + HELPERS_STAY_OFF_S
                self._event(f"Moving {rt.label} to the CPU{why}")
                await self._restart(name, device="cpu")
            if not (promote and allowed):
                return
            if not whole or time.monotonic() < self._helpers_off_until:
                self._promote_later = True  # the watcher moves them once it is (check_gpu_memory)
                return
            self._promote_later = False
            for name in AUX_PLACE_ORDER:
                rt = self.runtimes[name]
                if rt.external or rt.state != "running" or rt.device != "cpu" or not enabled[name]:
                    continue
                if self.aux_fits_gpu(name):
                    self._event(f"Moving {rt.label} to the GPU")
                    await self._restart(name, device="gpu")

    async def check_gpu_memory(self) -> None:
        """Watcher tick: learn what the helpers really take and move them off an over-full GPU. (Shared memory alone
        is no alarm: a healthy Gemma kept 1.1 GB there at full speed. Total demand over the card's size is.)"""
        mem = await asyncio.to_thread(gpu_memory.read, self.vram_total)
        if mem is None or not mem.total:
            return
        self._learn_needs(mem)
        on_gpu = [n for n in AUX_PLACE_ORDER if self.runtimes[n].device == "gpu"
                  and self.runtimes[n].state == "running" and not self.runtimes[n].external]
        whole = await asyncio.to_thread(self.gemma_is_whole, mem)
        if on_gpu and not (whole and all(self.aux_fits_gpu(n, mem) for n in on_gpu)):
            await self.rebalance_aux(promote=False)
        elif self._promote_later and whole and time.monotonic() >= self._helpers_off_until:
            await self.rebalance_aux()

    def _gateway_server_pid(self) -> int | None:
        """The process of the gateway's model server on this PC, found by the port it listens on."""
        try:
            import psutil

            port = self._gateway_port
            if not port:
                return None
            if self._gateway_proc and self._gateway_proc[0] == port and psutil.pid_exists(self._gateway_proc[1]):
                return self._gateway_proc[1]
            pid = next((c.pid for c in psutil.net_connections(kind="tcp")
                        if c.laddr and c.laddr.port == port and c.status == psutil.CONN_LISTEN and c.pid), None)
            self._gateway_proc = (port, pid) if pid else None
            return pid
        except Exception:  # noqa: BLE001 - then nobody knows, and the settings decide
            return None

    def gemma_is_whole(self, mem: gpu_memory.GpuMemory | None = None) -> bool:
        """Has the gateway's Gemma all its memory on the card again? After a hand-over that did not stop it, Windows
        brings it back within minutes. A helper that moved onto the GPU at once took that room, and Gemma stayed at
        3 tokens/s (measured 2026-12-20). True when it cannot be told, or when it answers at its usual speed."""
        pid = self._gateway_server_pid()
        mem = (mem or gpu_memory.read(self.vram_total)) if pid else None
        if mem is None or mem.procs.get(pid or 0, (0, 0))[1] <= GEMMA_SHARED_OK:
            return True
        from app.services.resource_governor import get_governor

        now = get_governor().sample
        return bool(now.llm_tps and now.llm_baseline_tps and now.llm_tps >= 0.7 * now.llm_baseline_tps)

    def _learn_needs(self, mem: gpu_memory.GpuMemory) -> None:
        changed = False
        for name in AUX_PLACE_ORDER:
            rt = self.runtimes[name]
            if rt.device != "gpu" or rt.state != "running" or rt.proc is None or rt.proc.poll() is not None:
                continue
            mb = sum(mem.procs.get(rt.proc.pid, (0, 0))) // gpu_memory.MIB
            key = _need_key(name)
            if mb >= 64 and abs(mb - self._needs.get(key, 0)) >= 64:
                self._needs[key] = mb
                changed = True
        if changed:
            with contextlib.suppress(OSError):
                RUN_DIR.mkdir(parents=True, exist_ok=True)
                NEEDS_FILE.write_text(json.dumps(self._needs, indent=1), encoding="utf-8")

    async def _gateway_local_backend(self) -> dict[str, Any] | None:
        """The gateway's entry for its model server on this PC (from /status): url, online, handed_over ..."""
        s = get_settings()
        r = await self._http.get(f"{s.GATEWAY_CONTROL_URL.rstrip('/')}/status", timeout=4.0)
        backends = (r.json() or {}).get("backends") or [] if r.status_code == 200 else []
        local = next((b for b in backends if isinstance(b, dict) and str(b.get("url", "")).startswith(
            ("http://127.0.0.1", "http://localhost"))), None)
        self._gateway_url = str(local.get("url") or "") if local else self._gateway_url
        return local

    async def _gateway_local_url(self) -> str | None:
        """The gateway's model server on this PC (from its /status), e.g. http://127.0.0.1:8080."""
        local = await self._gateway_local_backend()
        return str(local["url"]).rstrip("/") if local else None

    @property
    def _gateway_port(self) -> int | None:
        from urllib.parse import urlsplit

        with contextlib.suppress(ValueError):
            return urlsplit(self._gateway_url).port
        return None

    async def refresh_gateway_model(self) -> bool | None:
        """Is the gateway's model server on this PC loaded? While it is not, the helpers keep its room free.
        The gateway's own "online" flag comes first: it routes by it, and it lags the model server's /health by up
        to one health check (5 s) - a reply retried in that gap got "No model server is available" (live check)."""
        try:
            local = await self._gateway_local_backend()
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            local = None
        if local is None:
            self.gateway_model_up = None
            return None
        if "online" in local:
            self.gateway_model_up = bool(local.get("online")) and not local.get("handed_over")
            return self.gateway_model_up
        url = str(local.get("url") or "").rstrip("/")
        try:
            h = await self._http.get(f"{url}/health", timeout=3.0)
            self.gateway_model_up = h.status_code == 200  # 503 while it loads
        except httpx.ConnectError:
            self.gateway_model_up = False
        except httpx.HTTPError:
            self.gateway_model_up = None
        return self.gateway_model_up

    def feature_status(self) -> dict[str, dict[str, Any]]:
        out = {}
        for rt in self.runtimes.values():
            ok, why = configured(rt.name)
            out[rt.feature] = {"available": ok, "reason": why, "state": rt.state, "runtime": rt.name}
        out["stt"] = dict(out["voice"])
        return out

    def status(self) -> dict[str, Any]:
        return {"gpu_owner": self.gpu_owner, "gpu_released": self.gpu_released, "follower": self.follower,
                "runtimes": [rt.public() for rt in self.runtimes.values()], "events": self.events[-30:]}

    def _event(self, message: str) -> None:
        self.events.append({"t": time.time(), "message": message})
        del self.events[:-200]
        logger.info("models: %s", message)
        from app.services.bg import spawn

        spawn(_terminal(message), "models-terminal")

    # ------------------------------------------------------------------ GPU hand-over
    async def _control(self, action: str, body: dict[str, Any]) -> bool:
        s = get_settings()
        key = s.GATEWAY_CONTROL_KEY.get_secret_value() if s.GATEWAY_CONTROL_KEY else ""
        if not key:
            return False
        try:
            r = await self._http.post(f"{s.GATEWAY_CONTROL_URL.rstrip('/')}/control/gpu/{action}", json=body,
                                      headers={"Authorization": f"Bearer {key}"}, timeout=60.0)
            return r.status_code < 400
        except httpx.HTTPError as exc:
            logger.warning("gateway GPU %s failed: %s", action, exc)
            return False

    async def _release_gpu(self, by: str) -> None:
        ok = await self._control("release", {"lease_s": 120, "by": f"elvin-ace:{by}"})
        self.gpu_released = ok
        self._event(f"GPU handed over to {by}" + ("" if ok else " (gateway did not confirm - continuing)"))
        if ok and (self._renew_task is None or self._renew_task.done()):
            self._renew_task = asyncio.create_task(self._renew_loop())
        if ok:
            self._verify_task = asyncio.create_task(self._verify_released(by))
        await self.unload_dmr_idle(min_idle_s=0)  # Docker Model Runner may hold VRAM too
        await self.rebalance_aux()

    async def _gemma_still_runs(self) -> bool:
        """Does the gateway's own model server on this PC still answer? False when it cannot be told."""
        try:
            url = await self._gateway_local_url()
            return bool(url) and (await self._http.get(f"{url}/health", timeout=3.0)).status_code < 500
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            return False

    async def _gpu_is_free(self, wait_s: float = HANDOVER_CHECK_S) -> bool:
        """After a confirmed hand-over: has the gateway's model server really stopped? It gets some time for it."""
        deadline = time.monotonic() + wait_s
        while await self._gemma_still_runs():
            if time.monotonic() >= deadline:
                self.handover_failed_at = time.monotonic()
                return False
            await asyncio.sleep(1.0)
        self.handover_failed_at = 0.0
        return True

    async def _verify_released(self, by: str, wait_s: float = 15.0) -> bool:
        """The gateway confirmed the hand-over: check that its own model server really stopped. If it is still
        answering, the GPU is shared between Gemma and ``by`` - everything gets slow (VRAM spills into system RAM).
        That is the gateway's side, so Elvin only says so - once per start - on the System page and as a notice."""
        await asyncio.sleep(wait_s)
        if not self.gpu_released or not await self._gemma_still_runs():
            return True
        await self._say_handover_incomplete(by, "so both share the GPU's memory and everything gets slow")
        return False

    async def _say_handover_incomplete(self, by: str, effect: str) -> None:
        message = (f"The AI Server confirmed the GPU hand-over to {by}, but its Gemma model server is still "
                   f"running, {effect}. Restart the AI Server's model server (2_start_server.bat) or check why it "
                   "could not be stopped.")
        self._event(message)
        if not self._warned_shared_gpu:
            self._warned_shared_gpu = True
            with contextlib.suppress(Exception):
                from app.services.notifications import notify

                await notify("GPU hand-over incomplete", message, level="warn", kind="system", link="/system")

    async def _renew_loop(self) -> None:
        while self.gpu_released:
            await asyncio.sleep(30)
            if self.gpu_released and self.gpu_owner:
                await self._control("release", {"lease_s": 120, "by": f"elvin-ace:{self.gpu_owner}"})

    async def _restore_gpu(self) -> None:
        if not self.gpu_released:
            return
        # Docker Model Runner may have put its fallback model on the GPU meanwhile: free it first, so the gateway's
        # Gemma gets its full VRAM back (otherwise it spills into system RAM and becomes slow).
        await self.unload_dmr_idle(min_idle_s=0)
        self.gpu_released = False
        self.restored_at = time.monotonic()
        ok = await self._control("restore", {"by": "elvin-ace"})
        self._event("GPU given back to the gateway (Gemma)" + ("" if ok else " - restore failed"))
        await asyncio.sleep(1.0)
        await self.rebalance_aux()

    # ------------------------------------------------------------------ process control
    async def _ready(self, rt: Runtime) -> bool:
        try:
            r = await self._http.get(rt.base + rt.ready_path, headers={"Authorization": f"Bearer {rt.key}"},
                                     timeout=3.0)
            return r.status_code < 500
        except httpx.HTTPError:
            return False

    async def _start(self, rt: Runtime) -> None:
        if rt.external:
            if await self._ready(rt):
                rt.state = "running"
                return
            rt.state = "error"
            raise FeatureUnavailable(f"{rt.label} is not reachable at {rt.base}")
        ok, why = configured(rt.name)
        if not ok:
            raise FeatureUnavailable(why)
        argv, env, cwd = _argv(rt)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        _kill_stale(rt.name)
        rt.state = "starting"
        self._event(f"Loading {rt.label}…" if rt.name not in CPU_CAPABLE or rt.holds_gpu else
                    f"Loading {rt.label} on the processor…")
        try:
            rt.proc = await asyncio.to_thread(_spawn_process, argv, cwd, env, LOG_DIR / f"{rt.name}.log",
                                              rt.name in (*AUX_PLACE_ORDER, *CPU_CAPABLE) and rt.device == "cpu")
        except OSError as exc:
            rt.state = "error"
            rt.last_error = str(exc)
            raise FeatureUnavailable(f"{rt.label} could not start: {exc}") from exc
        (RUN_DIR / f"{rt.name}.pid").write_text(str(rt.proc.pid), encoding="ascii")
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if rt.proc.poll() is not None:
                rt.state = "error"
                rt.last_error = f"exited with code {rt.proc.returncode} (see data/logs/{rt.name}.log)"
                rt.proc = None
                raise FeatureUnavailable(f"{rt.label} {rt.last_error}")
            if await self._ready(rt):
                rt.state = "running"
                rt.started_at = time.monotonic()
                rt.last_used = time.monotonic()
                self._event(f"{rt.label} ready")
                return
            await asyncio.sleep(1.0)
        await self._stop(rt)
        rt.state = "error"
        rt.last_error = "did not become ready within 5 minutes"
        raise FeatureUnavailable(f"{rt.label} {rt.last_error}")

    async def _stop(self, rt: Runtime) -> None:
        proc, rt.proc = rt.proc, None
        if rt.external:
            rt.state = "stopped"
            return
        rt.state = "stopping"
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(proc.wait, 20)
            if proc.poll() is None:
                proc.kill()
        with contextlib.suppress(FileNotFoundError):
            (RUN_DIR / f"{rt.name}.pid").unlink()
        rt.state = "stopped"
        self._event(f"Unloaded {rt.label}")
        if rt.name == "voice":
            from app.services.bg import spawn

            spawn(self.rebalance_aux(), "models-rebalance")

    async def restart_aux(self, name: str) -> None:
        """Restart a search helper that runs but no longer answers (app/services/self_heal.py), on the device it
        was on. Nothing else may be restarted this way."""
        if name not in ("embed", "rerank") or self.follower or self.runtimes[name].external:
            raise FeatureUnavailable(f"{name} is not a helper this process runs")
        async with self._aux_lock:
            await self._restart(name, device="gpu" if self.aux_on_gpu(name) else "cpu")

    def _may_respawn(self, name: str) -> bool:
        """At most 4 automatic starts of a crashing helper in 10 minutes; after that a pause, with one notice."""
        now = time.monotonic()
        times = [t for t in self._aux_respawns.get(name, []) if now - t < 600]
        if len(times) >= 4:
            if len(times) == 4:  # say it once, then stay quiet until the window moves on
                self._event(f"{self.runtimes[name].label} keeps stopping: pausing its automatic restarts for a few "
                            "minutes (search works by keywords meanwhile)")
                self._aux_respawns[name] = [*times, now]
            else:
                self._aux_respawns[name] = times
            return False
        self._aux_respawns[name] = [*times, now]
        return True

    async def _restart(self, name: str, device: str | None = None) -> None:
        rt = self.runtimes[name]
        await self._stop(rt)
        rt.pin_device = device
        try:
            with contextlib.suppress(FeatureUnavailable):
                await self._start(rt)
        finally:
            rt.pin_device = None

    async def ensure(self, name: str) -> Runtime:
        rt = self.runtimes[name]
        if rt.state == "running" and (rt.external or (rt.proc is not None and rt.proc.poll() is None)):
            rt.last_used = time.monotonic()
            return rt
        if self.follower and rt.gpu == "exclusive":
            raise FeatureUnavailable(f"{rt.label} runs only in the main Elvin process on this PC")
        async with self._transition:
            if rt.state == "running" and (rt.external or (rt.proc is not None and rt.proc.poll() is None)):
                return rt
            if rt.gpu == "exclusive":
                # Another exclusive model holds the GPU: wait for its work, then unload it.
                for other in self.runtimes.values():
                    if other is not rt and other.gpu == "exclusive" and other.state == "running":
                        if not other.holds_gpu and other.inflight > 0:
                            continue  # it works on the processor: both can run
                        waited = 0.0
                        while other.inflight > 0 and waited < 900:
                            await asyncio.sleep(0.5)
                            waited += 0.5
                        await self._stop(other)
                await self._make_room(rt)
            if name == "voice":
                rt.state = "starting"  # makes aux_gpu_allowed() false before the helpers are moved
                await self.rebalance_aux()
            try:
                await self._start(rt)
            except FeatureUnavailable:
                if rt.holds_gpu:
                    self.gpu_owner = None
                    await self._restore_gpu()
                if name == "voice":
                    rt.state = "error"
                    await self.rebalance_aux()
                raise
        return rt

    async def _make_room(self, rt: Runtime) -> None:
        """Get the whole GPU for an exclusive model. When the gateway's Gemma does not make way, a model that can do
        without the GPU runs on the processor, and the gateway goes on at once."""
        can_do_without = rt.name in CPU_CAPABLE
        failed = bool(self.handover_failed_at) and time.monotonic() - self.handover_failed_at < HANDOVER_RETRY_S
        rt.device = "gpu"
        if can_do_without and failed and not self.gpu_released:
            self._use_processor(rt)
            return
        if not self.gpu_released:
            await self._wait_gateway_answers(rt.label)
        self.gpu_owner = rt.name
        if not self.gpu_released:
            await self._release_gpu(rt.name)
            await asyncio.sleep(2.0)  # let the gateway free the VRAM
        if can_do_without and not await self._gpu_is_free():
            if self._verify_task is not None:
                self._verify_task.cancel()  # said here, with what it means now
            await self._say_handover_incomplete(rt.name, "so the code model runs on the processor for now")
            self.gpu_owner = None
            await self._restore_gpu()
            self._use_processor(rt)

    async def _wait_gateway_answers(self, by: str) -> None:
        """The answers the gateway's Gemma is writing for this app right now are finished before it gives up the GPU:
        the trip planner's plan broke off in the middle when Qwen took the GPU (training, 2026-12-22). Answers asked
        for after this moment are not waited for, and ``LIMIT_GPU_HANDOVER_WAIT_S`` caps the wait."""
        running = set(self.gateway_work)
        if not running:
            return
        self._event(f"{by} waits until {len(running)} AI answer(s) in progress are finished")
        deadline = time.monotonic() + max(0, int(LIMITS["gpu_handover_wait_s"]))
        while running & self.gateway_work and time.monotonic() < deadline:  # noqa: ASYNC110 - a plain set
            await asyncio.sleep(0.5)

    def _use_processor(self, rt: Runtime) -> None:
        import psutil

        rt.device = "cpu"
        path = get_settings().QWEN_GPU_MODEL_PATH
        need = (Path(path).stat().st_size if _exists(path) else 0) + CPU_SPARE_RAM
        free = psutil.virtual_memory().available
        if free < need:  # then the next model of the chain answers (Gemma), instead of a PC that swaps to the disk
            raise FeatureUnavailable(f"{rt.label} needs the GPU, which is not free, or {need / 2**30:.0f} GB of free "
                                     f"memory ({free / 2**30:.0f} GB are)")

    async def yield_gpu_for_llm(self, wait_s: float = 60.0) -> bool:
        """An AI answer is waiting while an *idle* exclusive model (FLUX, ACE-Step, GPU Qwen...) still holds the GPU
        only because of its idle timeout: unload it now, give the GPU back to the gateway and wait until the gateway
        says it has it again - chat has priority over a warm image/music model (e.g. the answer written right after
        an image step). Never interrupts a model that is working. True when the gateway got the GPU back."""
        if not self.gpu_released or self.external_handover:
            return False
        if any(rt.holds_gpu and rt.inflight > 0 for rt in self.runtimes.values()):
            return False  # busy: the answer falls back to another model or waits for the next turn
        async with self._transition:
            for rt in list(self.runtimes.values()):
                if rt.holds_gpu and rt.state == "running" and rt.inflight == 0:
                    await self._stop(rt)
            if self.exclusive_active() or not self.gpu_released:
                return not self.gpu_released
            self.gpu_owner = None
            await self._restore_gpu()
        self._event("GPU given back to the gateway early: an AI answer was waiting")
        s = get_settings()
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                r = await self._http.get(f"{s.GATEWAY_CONTROL_URL.rstrip('/')}/status", timeout=4.0)
                state = ((r.json() or {}).get("gpu_handover") or {}).get("state") if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                state = None
            if state is not None and state not in ("released", "restoring"):
                return True
            await asyncio.sleep(1.0)
        return True  # restored; the gateway may still be warming up - the router's retries cover that

    def exclusive_busy(self) -> bool:
        return any(rt.holds_gpu and rt.state in ("starting", "running") and rt.inflight > 0
                   for rt in self.runtimes.values())

    async def wait_exclusive_idle(self, max_s: float = 180.0) -> bool:
        """An image / music / GPU-code job is using the GPU: wait (bounded) until it is done. Falling back to Docker
        Model Runner meanwhile loaded a second Gemma (12B) onto the GPU next to it (AI soak test): 14.8 GB on a 16 GB
        card, everything at 3 tokens/s, and the copy stayed loaded after the job. True when the GPU is free."""
        deadline = time.monotonic() + max_s
        while self.exclusive_busy() and time.monotonic() < deadline:  # noqa: ASYNC110 - inflight is a plain counter
            await asyncio.sleep(1.0)
        return not self.exclusive_busy()

    def mapped_bytes(self) -> int:
        """Memory a model on the processor takes for its file. Windows counts it as used, but these pages are only a
        copy of the file and can go at any time, so it is no shortage (app/services/resource_governor.py)."""
        total = 0
        for name in CPU_CAPABLE:
            rt = self.runtimes[name]
            if rt.state in ("starting", "running") and not rt.holds_gpu and rt.proc is not None:
                with contextlib.suppress(Exception):
                    import psutil

                    mem = psutil.Process(rt.proc.pid).memory_info()
                    total += max(0, mem.rss - getattr(mem, "private", mem.rss))
        return total

    def gateway_warming(self) -> bool:
        """Did this process give the GPU back to the gateway in the last 3 minutes (its model is still loading)?"""
        return bool(self.restored_at) and time.monotonic() - self.restored_at < 180

    async def wait_gateway_model(self, max_s: float = 90.0) -> bool:
        """Wait until the gateway's own model server answers /health after a hand-back. True when it does; stops early
        when its state cannot be read."""
        deadline = time.monotonic() + max_s
        while time.monotonic() < deadline:
            state = await self.refresh_gateway_model()
            if state is not False:
                return state is True
            await asyncio.sleep(2.0)
        return False

    @contextlib.asynccontextmanager
    async def use(self, name: str) -> AsyncIterator[Runtime]:
        rt = await self.ensure(name)
        rt.inflight += 1
        try:
            yield rt
        finally:
            rt.inflight -= 1
            rt.last_used = time.monotonic()

    def touch_dmr(self, model: str) -> None:
        if self.manage:  # MODELS_MANAGE=false: this process never unloads them, so it does not track them
            self._dmr_last_used[model] = time.monotonic()

    async def unload_dmr_idle(self, min_idle_s: float = 20.0) -> int:
        """Unload Docker Model Runner models not used for ``min_idle_s`` (REST /engines/unload)."""
        s = get_settings()
        root = s.DMR_BASE_URL.rstrip("/")
        root = root[: -len("/engines/v1")] if root.endswith("/engines/v1") else root
        try:
            r = await self._http.get(f"{root}/engines/ps", timeout=5.0)
            running = [m.get("model_name") or m.get("model") for m in (r.json() or []) if isinstance(m, dict)]
        except (httpx.HTTPError, ValueError):
            return 0
        now = time.monotonic()
        idle = [m for m in running if m and now - self._dmr_last_used.get(m, 0) >= min_idle_s]
        if not idle:
            return 0
        try:
            await self._http.post(f"{root}/engines/unload", json={"models": idle}, timeout=30.0)
            self._event(f"Unloaded {', '.join(idle)} from Docker Model Runner")
        except httpx.HTTPError:
            return 0
        return len(idle)

    # ------------------------------------------------------------------ idle watcher
    async def _watch(self) -> None:
        s = get_settings()
        tick = 0
        while True:
            await asyncio.sleep(10)
            tick += 1
            try:
                if tick % 2 == 0 and await self.refresh_gateway_state():
                    await self.rebalance_aux()
                now = time.monotonic()
                for rt in self.runtimes.values():
                    if rt.name in ("embed", "rerank") or rt.external or rt.state != "running" or rt.inflight > 0:
                        continue
                    idle = max(rt.idle_s, s.GPU_HOLD_S if rt.holds_gpu else 0)
                    if rt.name in CPU_CAPABLE and not rt.holds_gpu:
                        idle = CPU_IDLE_S
                    if idle and now - rt.last_used > idle:
                        async with self._transition:
                            if rt.inflight == 0 and rt.state == "running":
                                await self._stop(rt)
                if self.gpu_released and not self.exclusive_active():
                    async with self._transition:
                        if not self.exclusive_active():
                            self.gpu_owner = None
                            await self._restore_gpu()
                for aux in AUX_PLACE_ORDER:
                    art = self.runtimes[aux]
                    died = art.proc is not None and art.proc.poll() is not None
                    if not art.external and configured(aux)[0] and (art.state in ("stopped", "error") or died) \
                            and self._may_respawn(aux):
                        async with self._aux_lock:
                            with contextlib.suppress(FeatureUnavailable):
                                await self._start(art)
                if tick % 3 == 0:
                    await self.check_gpu_memory()
                if self.exclusive_active() and self.gpu_owner:
                    # An image / music / GPU-code model has the GPU: a Docker model a reply loaded meanwhile (a request
                    # already running when the hand-over began) sits next to it - unload it once it is done.
                    for dmr in [m for m, used in self._dmr_last_used.items() if now - used > 20]:
                        if await _dmr_unload(dmr) is not False:
                            self._dmr_last_used.pop(dmr, None)
                            self._event(f"Unloaded {dmr}: the GPU is lent to {self.gpu_owner}")
                if tick % 3 == 0 and self.gateway_model_up and not self.exclusive_active():
                    # Docker Model Runner models are fallbacks and run on the GPU here: once the gateway's own model
                    # answers again, one still loaded only takes VRAM from it (a 30B Qwen held 28 GB of a 16 GB card).
                    for fallback in [m for m, used in self._dmr_last_used.items() if now - used > DMR_FALLBACK_IDLE_S]:
                        if await _dmr_unload(fallback) is False:
                            continue  # still computing: the next round tries again
                        self._dmr_last_used.pop(fallback, None)
                        self._event(f"Unloaded the fallback {fallback} - the gateway's Gemma is back")
                        await self.rebalance_aux()  # helpers moved off the full GPU can go back now
                for model, used in list(self._dmr_last_used.items()):
                    if now - used > s.DMR_IDLE_UNLOAD_S and await _dmr_unload(model) is not False:
                        self._dmr_last_used.pop(model, None)
                        self._event(f"Unloaded {model} from Docker Model Runner (idle)")
            except Exception:
                logger.debug("model watcher error", exc_info=True)

    async def start(self) -> None:
        s = get_settings()
        if self._lock_fd is None and self.manage:
            self._lock_fd = _take_models_lock()
        if self._lock_fd is None:
            self.follower = True
            for rt in self.runtimes.values():
                rt.external = True
            self._event("Another Elvin process on this PC runs the local model servers: this one only uses them"
                        if self.manage else "MODELS_MANAGE=false: this process only uses the local model servers")
        if not self.follower:
            # A model server outlives an app that was killed. The old code model kept its port and 15 GB, the new one
            # could not start, and a model twice as large was loaded in Docker instead (training, 2026-12-20).
            for name, rt in self.runtimes.items():
                if not rt.external:
                    await asyncio.to_thread(_kill_stale, name)
        await self.refresh_gateway_state()
        if not self.follower and self.stale_handover:
            ok = await self._control("restore", {"by": "elvin-ace"})
            self.restored_at = time.monotonic()
            self.stale_handover = False
            self._event("Gave the GPU back to the gateway: a previous run had left it handed over"
                        + ("" if ok else " (restore failed)"))
        if await self.refresh_gateway_model() is False:
            self.restored_at = time.monotonic()  # the gateway's Gemma is loading (e.g. just given back): replies wait
        if not self.follower and (s.EMBED_GPU or s.RERANK_GPU):
            for aux in AUX_PLACE_ORDER:
                _kill_stale(aux)  # helpers left by a killed run still hold VRAM: free it before measuring
            await asyncio.sleep(1.0)
            self.vram_total = await asyncio.to_thread(gpu_memory.total_vram, s.EMBED_SERVER_EXE, s.GPU_VRAM_MB)
            await self.refresh_gateway_model()
        for aux in AUX_PLACE_ORDER:
            if configured(aux)[0]:
                try:
                    await self.ensure(aux)
                except FeatureUnavailable as exc:
                    logger.warning("%s unavailable: %s", aux, exc)
        self._watch_task = asyncio.create_task(self._watch(), name="model-watch")

    async def shutdown(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
        for rt in self.runtimes.values():
            if rt.state in ("running", "starting"):
                with contextlib.suppress(Exception):
                    await self._stop(rt)
        self.gpu_owner = None
        with contextlib.suppress(Exception):
            await self._restore_gpu()
        await self._http.aclose()
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._lock_fd)
            self._lock_fd = None


def _spawn_process(argv: list[str], cwd: str | None, env: dict[str, str], log_path: Path,
                   background: bool = False) -> subprocess.Popen:
    """Start a runtime with fixed argv (never a shell); output goes to its log file (never an unread pipe).
    ``background``: a helper on the CPU runs below normal priority. Indexing on all cores slowed the gateway's Gemma
    from 36 to 25 tokens/s, and it made the app itself sluggish."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    if background and os.name == "nt":
        flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    with contextlib.suppress(OSError):  # the reranker alone wrote 10 MB on a busy day; one older log is kept
        if log_path.stat().st_size > LIMITS["model_log_mb"] * 2**20:
            os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    with open(log_path, "ab") as log:  # the child keeps its own handle
        return subprocess.Popen(argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,  # noqa: S603
                                creationflags=flags)


def _kill_stale(name: str) -> None:
    pid_file = RUN_DIR / f"{name}.pid"
    if not pid_file.is_file():
        return
    try:
        import psutil

        pid = int(pid_file.read_text(encoding="ascii").strip())
        proc = psutil.Process(pid)
        cmd = " ".join(proc.cmdline()).lower()
        if any(tag in cmd for tag in ("llama-server", "sd-server", "voice_server.py", "acestep")):
            proc.kill()
    except Exception:  # noqa: BLE001,S110 - failsafe: never break the caller
        pass
    with contextlib.suppress(FileNotFoundError):
        pid_file.unlink()


async def _dmr_unload(model: str) -> bool:
    """Ask Docker to unload a model. False while it is still there: Docker goes on with an answer that nobody waits for
    any more, and does not unload the model before it is written (found live, 2026-12-20)."""
    with contextlib.suppress(Exception):
        proc = await asyncio.create_subprocess_exec("docker", "model", "unload", model,
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=30)
    name = model.rsplit("/", 1)[-1].lower()
    return not any(name in row["model"].lower() for row in await dmr_ps())


async def dmr_ps() -> list[dict[str, str]]:
    try:
        proc = await asyncio.create_subprocess_exec("docker", "model", "ps", stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
    except Exception:  # noqa: BLE001 - failsafe: never break the caller
        return []
    lines = [ln for ln in out.decode("utf-8", "replace").splitlines() if ln.strip()]
    rows = []
    for ln in lines[1:]:
        parts = ln.split()
        if parts:
            rows.append({"model": parts[0], "detail": " ".join(parts[1:])})
    return rows


async def _terminal(message: str) -> None:
    with contextlib.suppress(Exception):
        from app.services.activity import log_activity

        await log_activity(message, source="models", level="info")


MANAGER = ModelManager()


def get_manager() -> ModelManager:
    return MANAGER
