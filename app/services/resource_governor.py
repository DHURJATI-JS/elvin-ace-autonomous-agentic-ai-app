"""Resource governor: watches the PC and the GPU and tells the job queue when new AI work would make answers slow or
wrong (several AI jobs on one 16 GB card, VRAM spilling into system RAM, a saturated CPU or RAM).

**Read-only.** It samples and decides; it never kills, suspends or re-prioritises a process and never moves a model
(``model_manager`` owns placement and GPU hand-overs). The queue asks :meth:`ResourceGovernor.decide` before a worker
starts an AI job (``app/services/queue.py``); jobs that are not AI-bound are never held.

Every ~2 s (``LIMIT_GOVERNOR_SAMPLE_S``) it reads
* psutil: CPU %, available RAM %, page file / swap %, and the CPU and RSS of the model-server processes;
* the GPU's memory from the Windows WDDM counters (``gpu_memory``): dedicated, shared and the spill (everything the
  GPU holds beyond the card's size - Windows then moves model memory into system RAM and Gemma drops from ~37 to
  ~3 tokens/s);
* every ~10 s: the main model's recent speed (tokens/s of the last replies in ``ai_usage``) against its usual speed,
  whether the router's circuit breaker has it switched off, and the queue depth.

Levels (smoothed: a higher level applies after it held for ``governor_raise_s``, the level steps down one at a time
after the cause stayed away for ``governor_calm_s``)
* ``normal``     - no limit.
* ``busy``       - at most ``governor_busy_ai_jobs`` AI jobs at once, interactive first; background AI work waits.
* ``overloaded`` - new AI jobs wait ("Waiting for resources: GPU memory is full - keeps answers fast and accurate").
  A held interactive job starts anyway after ``governor_max_wait_s`` (with a warning step), a background one after
  ``governor_background_max_wait_s``.

Signals (defaults): GPU spill >= 500 MB overloaded, >= 200 MB busy; available RAM < 10 % overloaded, < 15 % busy; page
file >= 90 % busy; CPU >= 90 % for 60 s overloaded, for 10 s busy; the main model under 50 % of its usual speed busy
(``governor_very_slow_pct`` makes a very slow model "overloaded" - off by default, because time spent waiting for a free
model slot reads as slow too); the main model's circuit breaker open busy.

Every threshold is a ``LIMIT_GOVERNOR_*`` setting in ``.env`` (``app/core/limits.py``); a threshold of 0 turns its
check off, ``LIMIT_GOVERNOR_ENABLED=0`` stops all holding (the level is still shown).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.limits import LIMITS
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

NORMAL, BUSY, OVERLOADED = 0, 1, 2
LEVELS = ("normal", "busy", "overloaded")
MIB = 2**20
MAIN_PROVIDER = "gateway"  # the router's main model (the gateway's Gemma)
PROC_REFRESH_S = 30.0  # how often the list of model-server processes is rebuilt
SLOW_TICK_S = 10.0  # model speed, breaker and queue depth: sampled less often (database reads)
#: Process names of local model servers (llama.cpp, stable-diffusion.cpp, Docker Model Runner, Ollama...).
MODEL_PROC_NAMES = ("llama-server", "sd-server", "com.docker.llama", "ollama", "koboldcpp", "whisper-server")

# --------------------------------------------------------------------------- which jobs are AI-bound
#: Job kinds that need the local models (LLM, vision, embeddings, FLUX, ACE-Step). Other kinds are never held.
AI_KINDS: set[str] = {
    "browser.page_ai", "mail.ai_draft", "market.advice", "products.ask", "scam.check", "viz.ask", "mood.today",
    "data.analyze_sheet", "data.chart_from_image", "estimate.from_drawing", "receipts.to_sheet",
    "guard.review", "guard.review_social", "social.scan", "code.task.step", "code.bughunt", "devices.diagnose",
    "files.index",  # file indexing = embeddings
}
#: Whole families: chat turns, the planner, office generation, media, skill builds, embedding work, insight summaries.
AI_PREFIXES: tuple[str, ...] = ("chat.", "planner.", "office.", "media.", "skills.", "embed", "insights.")


#: The user has just approved it and looks at the screen: it runs at once, also when answers wait for the model. (An
#: approved click in the Calculator waited 17 seconds behind other answers; live, 2026-12-20.)
NEVER_HELD = frozenset({"planner.continue"})


def is_ai_kind(kind: str) -> bool:
    return kind not in NEVER_HELD and (kind in AI_KINDS or kind.startswith(AI_PREFIXES))


def register_ai_kind(kind: str) -> None:
    """Mark another job kind as AI-bound (a feature module whose handler calls the models)."""
    AI_KINDS.add(kind)


def _mapped_bytes() -> int:
    """Pages of a model file that count as used but can be dropped at any time (the code model on the processor)."""
    try:
        from app.services.model_manager import get_manager

        return get_manager().mapped_bytes()
    except Exception:  # noqa: BLE001 - then the plain number counts
        return 0


def _limit(name: str) -> int:
    return int(LIMITS.get(name, 0) or 0)


# --------------------------------------------------------------------------- samples and signals
@dataclass
class Sample:
    """One reading. ``None`` = could not be measured here (that check then stays quiet)."""

    cpu_percent: float | None = None
    ram_available_percent: float | None = None
    ram_available_mb: int | None = None
    swap_percent: float | None = None
    vram_total_mb: int | None = None
    vram_used_mb: int | None = None
    vram_shared_mb: int | None = None
    vram_spill_mb: int | None = None
    llm_tps: float | None = None  # the main model's recent speed (median of the last replies)
    llm_baseline_tps: float | None = None  # its usual speed
    llm_down: bool = False  # the router's circuit breaker has the main model switched off
    llm_failures: int = 0
    queue_running: int | None = None
    queue_queued: int | None = None
    model_processes: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Reason:
    signal: str  # gpu_spill | ram | swap | cpu | llm_speed | llm_down
    level: int
    short: str  # "GPU memory is full" - for step lines
    text: str  # the full sentence - for the chip's title and the System page

    def public(self) -> dict[str, Any]:
        return {"signal": self.signal, "level": LEVELS[self.level], "short": self.short, "text": self.text}


@dataclass(frozen=True)
class Decision:
    run: bool
    reason: str = ""  # plain language, for the job's step log
    forced: bool = False  # starts after its maximum wait although resources are still short (warning step)
    level: str = "normal"


def _gb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB"


def evaluate(s: Sample, cpu_high_s: float) -> tuple[int, list[Reason]]:
    """The raw level of one sample (before smoothing) and its plain-language reasons, worst first.
    ``cpu_high_s`` = for how long the CPU has been above ``governor_cpu_pct`` without a break."""
    reasons: list[Reason] = []
    spill_hi, spill_lo = _limit("governor_spill_mb"), _limit("governor_spill_busy_mb")
    if s.vram_spill_mb is not None:
        spill = s.vram_spill_mb
        if spill_hi and spill >= spill_hi:
            reasons.append(Reason("gpu_spill", OVERLOADED, "GPU memory is full",
                                  f"GPU memory is full: {_gb(spill)} spilled into system RAM, which makes the model "
                                  "many times slower"))
        elif spill_lo and spill >= spill_lo:
            reasons.append(Reason("gpu_spill", BUSY, "GPU memory is nearly full",
                                  f"GPU memory is nearly full: {spill} MB spilled into system RAM"))
    ram_hi, ram_lo = _limit("governor_ram_free_pct"), _limit("governor_ram_busy_pct")
    if s.ram_available_percent is not None:
        free = s.ram_available_percent
        free_txt = f"{free:.0f}% of RAM is free" + (f" ({_gb(s.ram_available_mb)})" if s.ram_available_mb else "")
        if ram_hi and free < ram_hi:
            reasons.append(Reason("ram", OVERLOADED, "the PC is almost out of memory",
                                  f"The PC is almost out of memory: only {free_txt}"))
        elif ram_lo and free < ram_lo:
            reasons.append(Reason("ram", BUSY, "memory is running low", f"Memory is running low: {free_txt}"))
    swap_lo = _limit("governor_swap_busy_pct")
    if s.swap_percent is not None and swap_lo and s.swap_percent >= swap_lo:
        reasons.append(Reason("swap", BUSY, "the page file is almost full",
                              f"The page file is almost full ({s.swap_percent:.0f}% in use)"))
    cpu_pct, cpu_lo = _limit("governor_cpu_pct"), _limit("governor_cpu_busy_s")
    cpu_hi = _limit("governor_cpu_overload_s")
    if cpu_pct and s.cpu_percent is not None and s.cpu_percent >= cpu_pct:
        held = int(cpu_high_s)
        if cpu_hi and cpu_high_s >= cpu_hi:
            reasons.append(Reason("cpu", OVERLOADED, "the processor is saturated",
                                  f"The processor has been above {cpu_pct}% for {held} s"))
        elif cpu_high_s >= cpu_lo:
            reasons.append(Reason("cpu", BUSY, "the processor is very busy",
                                  f"The processor has been above {cpu_pct}% for {held} s"))
    slow, very_slow = _limit("governor_slow_pct"), _limit("governor_very_slow_pct")
    if s.llm_tps is not None and s.llm_baseline_tps:
        share = 100.0 * s.llm_tps / s.llm_baseline_tps
        speed = f"the main model answers at {s.llm_tps:.0f} tokens/s (usually {s.llm_baseline_tps:.0f})"
        if very_slow and share < very_slow:
            reasons.append(Reason("llm_speed", OVERLOADED, "the main model is running very slowly",
                                  speed[0].upper() + speed[1:]))
        elif slow and share < slow:
            reasons.append(Reason("llm_speed", BUSY, "the main model is running slowly", speed[0].upper() + speed[1:]))
    if s.llm_down:
        reasons.append(Reason("llm_down", BUSY, "the main model is not answering",
                              f"The main model failed {s.llm_failures} times in a row; replies use the slower "
                              "fallback until it answers again"))
    reasons.sort(key=lambda r: -r.level)
    return (reasons[0].level if reasons else NORMAL), reasons


def speed_stats(rows: Iterable[tuple[int, int, int, int | None, datetime | None]], now: datetime, *,
                window_s: float, samples: int, baseline: float = 0.0,
                prompt_per_token: int = 0) -> tuple[float | None, float | None, int]:
    """The main model's recent and usual speed from ``ai_usage`` rows (tokens_out, tokens_in, latency_ms, ttft_ms,
    created_at), newest first. Recent = median of the last ``samples`` replies inside ``window_s`` (None with fewer);
    usual = ``baseline`` when set, else the 75th percentile of the day's replies (None with fewer than 8).

    The router's latency includes reading the prompt, so a long prompt with a short answer would look slow: with
    ``prompt_per_token`` > 0, that many prompt tokens count as one generated token (prompt reading is much faster)."""
    speeds: list[tuple[float, datetime | None]] = []
    for tokens, tokens_in, latency_ms, ttft_ms, created in rows:
        gen_ms = max(1, int(latency_ms or 0) - (int(ttft_ms) if ttft_ms and ttft_ms < (latency_ms or 0) else 0))
        if tokens and latency_ms:
            if created is not None and created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            work = tokens + ((tokens_in or 0) / prompt_per_token if prompt_per_token > 0 and not ttft_ms else 0)
            speeds.append((work * 1000.0 / gen_ms, created))
    since = now - timedelta(seconds=window_s)
    recent = [v for v, t in speeds if t is None or t >= since][:max(1, samples)]
    recent_tps = statistics.median(recent) if len(recent) >= max(1, samples) else None
    if baseline > 0:
        usual: float | None = float(baseline)
    elif len(speeds) >= 8:
        ordered = sorted(v for v, _t in speeds)
        usual = ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))]
    else:
        usual = None
    return recent_tps, usual, len(recent)


# --------------------------------------------------------------------------- the governor
class ResourceGovernor:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.level = NORMAL
        self.reasons: list[Reason] = []
        self.raw_level = NORMAL
        self.sample = Sample()
        self.since = time.time()
        self.updated: float | None = None
        self._up_since: float | None = None
        self._down_since: float | None = None
        self._cpu_high_since: float | None = None
        self._cpu_last: tuple[float, float] | None = None
        self._procs: dict[int, Any] = {}
        self._procs_at = -1e9
        self._slow_at = -1e9
        self._slow: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []  # the last level changes (System page / tests)

    # ------------------------------------------------------------------ smoothing
    def observe(self, s: Sample, now: float | None = None) -> bool:
        """Take one sample; returns True when the (smoothed) level changed."""
        now = self._clock() if now is None else now
        cpu_pct = _limit("governor_cpu_pct")
        if cpu_pct and s.cpu_percent is not None and s.cpu_percent >= cpu_pct:
            if self._cpu_high_since is None:
                self._cpu_high_since = now
        elif s.cpu_percent is not None:
            self._cpu_high_since = None
        cpu_high_s = now - self._cpu_high_since if self._cpu_high_since is not None else 0.0
        raw, reasons = evaluate(s, cpu_high_s)
        self.sample, self.raw_level, self.updated = s, raw, time.time()
        before = self.level
        if raw > self.level:
            self._down_since = None
            if self._up_since is None:
                self._up_since = now
            if now - self._up_since >= _limit("governor_raise_s"):
                self.level, self._up_since = raw, None
        elif raw < self.level:
            self._up_since = None
            if self._down_since is None:
                self._down_since = now
            if now - self._down_since >= _limit("governor_calm_s"):
                self.level -= 1
                self._down_since = now if raw < self.level else None
        else:
            self._up_since = self._down_since = None
        if raw >= self.level or not self.reasons:
            self.reasons = reasons  # while it calms down, the reasons that raised the level stay visible
        if self.level != before:
            self.since = time.time()
            self.history.append({"t": self.since, "level": LEVELS[self.level], "from": LEVELS[before],
                                 "reason": self.summary()})
            del self.history[:-50]
            return True
        return False

    def summary(self) -> str:
        """The main reason in a few words ("GPU memory is full"), empty while normal."""
        if self.level == NORMAL or not self.reasons:
            return ""
        return self.reasons[0].short

    # ------------------------------------------------------------------ admission
    def decide(self, kind: str, lane: str, *, waited_s: float, running_ai: int, ahead: int = 0) -> Decision:
        """May a job of ``kind`` start now? ``waited_s`` = how long it has been due, ``running_ai`` = AI jobs running,
        ``ahead`` = held AI jobs that come before it (interactive first, then oldest first)."""
        level = LEVELS[self.level]
        if not is_ai_kind(kind) or not _limit("governor_enabled") or self.level == NORMAL:
            return Decision(True, level=level)
        interactive = lane == "interactive"
        cap = max(1, _limit("governor_busy_ai_jobs"))
        if self.level == BUSY and interactive and running_ai + ahead < cap:
            return Decision(True, level=level)
        what = self.summary() or "the PC is busy"
        max_wait = _limit("governor_max_wait_s" if interactive else "governor_background_max_wait_s")
        if waited_s >= max_wait:
            return Decision(True, what, forced=True, level=level)
        if self.level == BUSY:
            why = (f"{what}, so {cap} AI task{'s' if cap != 1 else ''} run at a time" if interactive
                   else f"{what}; background AI work is paused")
        else:
            why = what
        return Decision(False, why, level=level)

    @staticmethod
    def hold_text(reason: str) -> str:
        return f"Waiting for resources: {reason} — keeps answers fast and accurate"

    @staticmethod
    def forced_text(reason: str, waited_s: float) -> str:
        when = f"after waiting {int(waited_s)} s" if waited_s >= 1 else "now"
        what = reason if reason[:2].isupper() else reason[:1].lower() + reason[1:]  # "GPU ..." keeps its capitals
        return f"Starting {when} although {what} — this answer may be slower than usual"

    # ------------------------------------------------------------------ what devices see
    def metrics(self) -> dict[str, Any]:
        m = asdict(self.sample)
        m["cpu_high_s"] = round(self._clock() - self._cpu_high_since) if self._cpu_high_since is not None else 0
        for key in ("cpu_percent", "ram_available_percent", "swap_percent", "llm_tps", "llm_baseline_tps"):
            if m.get(key) is not None:
                m[key] = round(float(m[key]), 1)
        return m

    def gpu_text(self) -> str:
        s = self.sample
        if s.vram_used_mb is None:
            return "GPU memory: not measured on this PC"
        total = f" of {_gb(s.vram_total_mb)}" if s.vram_total_mb else ""
        spill = (f", {_gb(s.vram_spill_mb)} spilled into system RAM" if s.vram_spill_mb
                 else ", nothing spilled" if s.vram_spill_mb is not None else "")
        return f"GPU memory: {_gb(s.vram_used_mb)}{total} in use, {_gb(s.vram_shared_mb or 0)} shared{spill}"

    def title(self) -> str:
        """A descriptive tooltip for the top bar's queue chip."""
        s = self.sample
        lines = [f"Resources: {LEVELS[self.level]}" + (f" — {self.summary()}" if self.summary() else "")]
        if self.level == BUSY:
            cap = max(1, _limit("governor_busy_ai_jobs"))
            lines.append(f"At most {cap} AI task{'s' if cap != 1 else ''} run at once; background AI work waits.")
        elif self.level == OVERLOADED:
            lines.append(f"New AI tasks wait (up to {_limit('governor_max_wait_s')} s) so answers stay fast and "
                         "accurate.")
        lines.extend(r.text for r in self.reasons[:3] if self.level != NORMAL)
        parts = []
        if s.cpu_percent is not None:
            parts.append(f"CPU {s.cpu_percent:.0f}%")
        if s.ram_available_percent is not None:
            parts.append(f"RAM {s.ram_available_percent:.0f}% free")
        if s.vram_used_mb is not None:
            spill = f" (+{_gb(s.vram_spill_mb)} spilled)" if s.vram_spill_mb else ""
            parts.append(f"GPU {_gb(s.vram_used_mb)}" + (f"/{_gb(s.vram_total_mb)}" if s.vram_total_mb else "") + spill)
        if s.llm_tps is not None:
            usual = f" (usual {s.llm_baseline_tps:.0f})" if s.llm_baseline_tps else ""
            parts.append(f"Gemma {s.llm_tps:.0f} tok/s{usual}")
        if parts:
            lines.append(" · ".join(parts))
        if not _limit("governor_enabled"):
            lines.append("Holding AI tasks is switched off (LIMIT_GOVERNOR_ENABLED=0).")
        return "\n".join(lines)

    def public(self) -> dict[str, Any]:
        return {"level": LEVELS[self.level], "raw_level": LEVELS[self.raw_level], "summary": self.summary(),
                "reasons": [r.public() for r in self.reasons] if self.level != NORMAL else [],
                "enabled": bool(_limit("governor_enabled")), "title": self.title(), "gpu_title": self.gpu_text(),
                "metrics": self.metrics(), "since": self.since, "updated": self.updated}

    # ------------------------------------------------------------------ sampling (real machine)
    def _cpu_percent(self, psutil: Any) -> float | None:
        t = psutil.cpu_times()
        total = sum(t) - getattr(t, "guest", 0.0) - getattr(t, "guest_nice", 0.0)  # Linux: guest is in user
        busy = total - t.idle - getattr(t, "iowait", 0.0)
        last, self._cpu_last = self._cpu_last, (busy, total)
        if last is None or total <= last[1]:
            return None
        return max(0.0, min(100.0, 100.0 * (busy - last[0]) / (total - last[1])))

    def _model_procs(self, psutil: Any, gpu_procs: dict[int, tuple[int, int]]) -> list[dict[str, Any]]:
        now = self._clock()
        if now - self._procs_at >= PROC_REFRESH_S:
            self._procs_at = now
            found: dict[int, Any] = {}
            with contextlib.suppress(Exception):
                for p in psutil.process_iter(["name"]):
                    name = (p.info.get("name") or "").lower()
                    if any(tag in name for tag in MODEL_PROC_NAMES):
                        found[p.pid] = self._procs.get(p.pid) or p
            with contextlib.suppress(Exception):  # runtimes Elvin started (voice server, ACE-Step...): read only
                from app.services.model_manager import get_manager

                for rt in get_manager().runtimes.values():
                    proc = getattr(rt, "proc", None)
                    if proc is not None and proc.poll() is None and proc.pid not in found:
                        found[proc.pid] = self._procs.get(proc.pid) or psutil.Process(proc.pid)
            self._procs = found
        cores = psutil.cpu_count() or 1
        out = []
        for pid, p in list(self._procs.items()):
            try:
                with p.oneshot():
                    cpu = p.cpu_percent(None) / cores  # the first reading primes the counter
                    rss = p.memory_info().rss
                    name = p.name()
            except Exception:  # noqa: BLE001 - the process ended: drop it
                self._procs.pop(pid, None)
                continue
            ded, shared = gpu_procs.get(pid, (0, 0))
            out.append({"pid": pid, "name": name, "cpu_percent": round(cpu, 1), "rss_mb": rss // MIB,
                        "gpu_mb": (ded + shared) // MIB})
        return sorted(out, key=lambda r: -r["rss_mb"])[:8]

    def _vram_total(self) -> int:
        with contextlib.suppress(Exception):
            from app.services.model_manager import get_manager

            if get_manager().vram_total:
                return int(get_manager().vram_total)
        with contextlib.suppress(Exception):
            from app.core.config import get_settings

            return int(get_settings().GPU_VRAM_MB or 0) * MIB
        return 0

    def _collect_sync(self, total_vram: int) -> Sample:
        """psutil + WDDM counters (runs in a thread: the GPU counters take ~0.1-0.3 s)."""
        import psutil

        from app.services import gpu_memory

        s = Sample()
        with contextlib.suppress(Exception):
            s.cpu_percent = self._cpu_percent(psutil)
        with contextlib.suppress(Exception):
            vm = psutil.virtual_memory()
            available = min(vm.total, vm.available + _mapped_bytes())
            s.ram_available_percent = 100.0 * available / vm.total if vm.total else None
            s.ram_available_mb = int(available // MIB)
        with contextlib.suppress(Exception):
            s.swap_percent = float(psutil.swap_memory().percent)
        mem = None
        with contextlib.suppress(Exception):
            mem = gpu_memory.read(total_vram)
        if mem is not None:
            s.vram_used_mb, s.vram_shared_mb = mem.used // MIB, mem.shared // MIB
            if mem.total:
                s.vram_total_mb = mem.total // MIB
                s.vram_spill_mb = max(0, mem.demand - mem.total) // MIB
        with contextlib.suppress(Exception):
            s.model_processes = self._model_procs(psutil, mem.procs if mem is not None else {})
        return s

    async def _collect_slow(self) -> dict[str, Any]:
        """Model speed (``ai_usage``), the main model's breaker and the queue depth - every SLOW_TICK_S."""
        out: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            from sqlalchemy import select

            from app.db.session import get_sessionmaker
            from app.models.system import AiUsage

            now = datetime.now(UTC)
            async with get_sessionmaker()() as db:
                rows = (await db.execute(
                    select(AiUsage.tokens_out, AiUsage.tokens_in, AiUsage.latency_ms, AiUsage.ttft_ms,
                           AiUsage.created_at)
                    .where(AiUsage.provider == MAIN_PROVIDER, AiUsage.kind == "chat", AiUsage.ok.is_(True),
                           AiUsage.tokens_out >= max(1, _limit("governor_min_tokens")), AiUsage.latency_ms > 0,
                           AiUsage.created_at >= now - timedelta(hours=24))
                    .order_by(AiUsage.id.desc()).limit(200))).all()
            out["llm_tps"], out["llm_baseline_tps"], _n = speed_stats(
                [tuple(r) for r in rows], now, window_s=_limit("governor_speed_window_s"),
                samples=max(1, _limit("governor_speed_samples")), baseline=_limit("governor_baseline_tps"),
                prompt_per_token=_limit("governor_prompt_per_token"))
        with contextlib.suppress(Exception):
            from app.services.llm_router import get_router

            p = get_router().providers.get(MAIN_PROVIDER)
            if p is not None and p.enabled:
                out["llm_down"] = not p.available()
                out["llm_failures"] = int(p.failures)
        with contextlib.suppress(Exception):
            from app.services.queue import queue_stats

            q = await queue_stats()
            out["queue_running"], out["queue_queued"] = q["running"], q["queued"]
        return out

    async def sample_once(self) -> bool:
        s = await asyncio.to_thread(self._collect_sync, self._vram_total())
        if self._clock() - self._slow_at >= SLOW_TICK_S:
            self._slow_at = self._clock()
            self._slow = await self._collect_slow()
        for key, value in self._slow.items():
            setattr(s, key, value)
        changed = self.observe(s)
        if changed:
            await self._announce()
        return changed

    async def _announce(self) -> None:
        from app.services.activity import log_activity
        from app.services.queue import broadcast_stats

        if self.level == NORMAL:
            msg, lvl = "Resources are back to normal - AI tasks run at full speed again", "ok"
        elif self.level == BUSY:
            msg, lvl = f"Resources busy: {self.summary()} - fewer AI tasks at once, background AI work waits", "warn"
        else:
            msg, lvl = f"Resources overloaded: {self.summary()} - new AI tasks wait so answers stay fast", "warn"
        with contextlib.suppress(Exception):
            await log_activity(msg, level=lvl, source="resources")
        with contextlib.suppress(Exception):
            await broadcast_stats()

    async def run(self) -> None:
        while True:
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("resource sample failed", exc_info=True)
            await asyncio.sleep(max(1, _limit("governor_sample_s")))


_GOVERNOR: ResourceGovernor | None = None


def get_governor() -> ResourceGovernor:
    global _GOVERNOR
    if _GOVERNOR is None:
        _GOVERNOR = ResourceGovernor()
    return _GOVERNOR


def background_ai_paused() -> bool:
    """For background AI loops that are not queue jobs (the embedding backfill): skip a round while this is True.
    Like a held background job, it stops pausing after ``governor_background_max_wait_s``."""
    gov = get_governor()
    return (bool(_limit("governor_enabled")) and gov.level >= BUSY
            and time.time() - gov.since < _limit("governor_background_max_wait_s"))


@on_startup
async def _start_governor(settings: Any) -> None:
    spawn(get_governor().run(), "resource-governor")
