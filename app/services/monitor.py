"""System monitor: provider latency probes, live metrics, AI-usage statistics and service health (System page).

* ``_probe_loop`` (started at app startup) probes every enabled LLM provider every MONITOR_PROBE_S (60 s) with
  ``get_router().probe(name)``: a GET of the provider's ``/models`` list, which never loads, wakes or generates
  with a model. Managed GPU runtimes that are not running are skipped (probing them could only fail), and the
  optional cloud provider is probed at most every CLOUD_PROBE_S. The router stores every probe as an ``ai_usage``
  row (kind="probe"), which feeds the latency charts next to the real chat calls (kind="chat").
* ``_metrics_loop`` emits the Socket.IO event ``system.metrics`` every MONITOR_METRICS_S (12 s) while a browser
  is connected: queue, providers, runtimes, GPU owner, host/process load and devices online.
* ``latency_stats`` turns ``ai_usage`` rows into p50/p95 latency, success rate and token totals per provider, plus
  time-bucketed series for the charts. Latency percentiles use successful calls only; failures count in the
  success rate.
* ``service_health`` measures PostgreSQL, Redis, ClamAV, the embedding server, Kokoro and the data/ disk usage.
* The "Gemma source" switch (``set_gemma_source``) sets ``get_router().gemma_source`` and persists it.
* Registers the ``system.status`` tool (docs/TOOLS.md) for the planner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psutil
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env, get_settings
from app.db.session import get_sessionmaker
from app.models.devices import Device
from app.models.skills import Skill
from app.models.system import AiUsage
from app.services import gpu_memory
from app.services.llm_router import get_router
from app.services.model_manager import dmr_ps, get_manager
from app.services.realtime import emit_user
from app.services.settings_store import get_setting, set_setting
from app.services.startup import on_startup, spawn
from app.skills.tools import ToolContext, tool

logger = logging.getLogger(__name__)

PROBE_INTERVAL_S: int = max(15, env("MONITOR_PROBE_S", 60, int))
METRICS_INTERVAL_S: int = max(5, env("MONITOR_METRICS_S", 12, int))
CLOUD_PROBE_S: int = 300
PROBE_RETENTION_DAYS: int = max(1, env("MONITOR_PROBE_RETENTION_DAYS", 14, int))
#: Display order of the providers on the System page.
PROVIDER_ORDER = ("gateway", "docker_gemma", "docker_qwen", "gpu_qwen", "claude")
GEMMA_SOURCES = ("auto", "docker")
GEMMA_SOURCE_KEY = "llm.gemma_source"
USAGE_KINDS = ("chat", "probe", "api", "all")
MAX_STAT_ROWS = 60000

_PROC = psutil.Process(os.getpid())
with contextlib.suppress(Exception):  # the first cpu_percent() call only primes the counters
    _PROC.cpu_percent(None)
    psutil.cpu_percent(None)

LAST_PROBES: dict[str, dict[str, Any]] = {}
_last_cloud_probe: dict[str, float] = {}
_cache: dict[str, tuple[float, Any]] = {}
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0), trust_env=False)
    return _http


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


async def _cached(key: str, ttl: float, producer: Any) -> Any:
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = await producer()
    _cache[key] = (time.monotonic(), value)
    return value


# --------------------------------------------------------------------------- probes
def _runtime_running(name: str) -> bool:
    rt = get_manager().runtimes.get(name)
    return bool(rt and rt.state == "running")


async def probe_all(*, force: bool = False) -> list[dict[str, Any]]:
    """Probe every provider's ``/models`` endpoint (never a generation, never a model load)."""
    router = get_router()
    results: list[dict[str, Any]] = []
    for name in PROVIDER_ORDER:
        p = router.providers.get(name)
        if p is None:
            continue
        if not p.enabled:
            res: dict[str, Any] = {"name": name, "ok": None, "skipped": "disabled", "latency_ms": None}
        elif p.managed and not _runtime_running(p.managed):
            res = {"name": name, "ok": None, "latency_ms": None,
                   "skipped": "not loaded - it starts on demand (probing would not wake it)"}
        elif (p.kind == "anthropic" and not force
              and time.monotonic() - _last_cloud_probe.get(name, -1e9) < CLOUD_PROBE_S):
            continue  # keep the previous cloud result: probed at most every CLOUD_PROBE_S
        else:
            if p.kind == "anthropic":
                _last_cloud_probe[name] = time.monotonic()
            try:
                res = await router.probe(name)
            except Exception as exc:  # noqa: BLE001 - the monitor must never die because of one provider
                res = {"name": name, "ok": False, "latency_ms": None, "detail": type(exc).__name__}
        res["t"] = time.time()
        LAST_PROBES[name] = res
        results.append(res)
    return results


async def prune_probe_rows() -> int:
    cutoff = datetime.now(UTC) - timedelta(days=PROBE_RETENTION_DAYS)
    async with get_sessionmaker()() as db:
        res = await db.execute(delete(AiUsage).where(AiUsage.kind == "probe", AiUsage.created_at < cutoff))
        await db.commit()
    return int(res.rowcount or 0)


async def _probe_loop(sleep: Any = asyncio.sleep) -> None:
    await sleep(5)
    last_prune = float("-inf")  # the first round prunes: monotonic() counts from boot on Windows
    while True:
        try:
            await probe_all()
            await broadcast_metrics()
            if time.monotonic() - last_prune > 3600:
                last_prune = time.monotonic()
                await prune_probe_rows()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("monitor probe round failed", exc_info=True)
        await sleep(PROBE_INTERVAL_S)


async def _metrics_loop(sleep: Any = asyncio.sleep) -> None:
    from app.services.realtime import PRESENCE

    await sleep(3)
    while True:
        try:
            if PRESENCE:  # nobody is looking: nothing to send
                await broadcast_metrics()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("metrics broadcast failed", exc_info=True)
        await sleep(METRICS_INTERVAL_S)


@on_startup
async def _start_monitor(settings: Any) -> None:
    try:
        async with get_sessionmaker()() as db:
            source = await get_setting(db, GEMMA_SOURCE_KEY, None)
        if source in GEMMA_SOURCES:
            get_router().gemma_source = source
    except Exception:
        logger.warning("could not restore the Gemma source setting", exc_info=True)
    spawn(_probe_loop(), "monitor-probes")
    spawn(_metrics_loop(), "monitor-metrics")


# --------------------------------------------------------------------------- gemma source
async def set_gemma_source(db: AsyncSession, source: str) -> str:
    if source not in GEMMA_SOURCES:
        raise ValueError(f"source must be one of {', '.join(GEMMA_SOURCES)}")
    get_router().gemma_source = source
    await set_setting(db, GEMMA_SOURCE_KEY, source)
    await db.commit()
    return source


# --------------------------------------------------------------------------- live metrics
def host_metrics() -> dict[str, Any]:
    out: dict[str, Any] = {"uptime_s": int(time.time() - _PROC.create_time())}
    with contextlib.suppress(Exception):
        vm = psutil.virtual_memory()
        out.update(cpu_percent=psutil.cpu_percent(None), ram_percent=vm.percent, ram_used=vm.used,
                   ram_total=vm.total, proc_rss=_PROC.memory_info().rss, proc_cpu=_PROC.cpu_percent(None),
                   threads=_PROC.num_threads(), boot_time=psutil.boot_time())
    with contextlib.suppress(Exception):
        du = shutil.disk_usage(get_settings().DATA_DIR)
        out.update(disk_total=du.total, disk_used=du.used, disk_free=du.free)
    return out


def browsers_online() -> list[dict[str, Any]]:
    from app.services.realtime import PRESENCE, presence_list

    out: list[dict[str, Any]] = []
    for user_id in sorted({info["user_id"] for info in list(PRESENCE.values())}):
        out.extend(presence_list(user_id))
    return out


def provider_rows() -> list[dict[str, Any]]:
    router = get_router()
    rows = []
    for name in PROVIDER_ORDER:
        p = router.providers.get(name)
        if p is None:
            continue
        pub = p.public()
        probe = LAST_PROBES.get(name) or {}
        rows.append({"name": name, "label": p.label, "model": p.model, "enabled": p.enabled,
                     "available": pub["available"], "cpu": p.cpu, "vision": p.vision, "managed": p.managed,
                     "latency_ms": p.last_latency_ms, "failures": p.failures, "open_for_s": pub["open_for_s"],
                     "last_ok": p.last_ok or None, "last_error": (p.last_error or "")[:200],
                     "probe": {"ok": probe.get("ok"), "latency_ms": probe.get("latency_ms"),
                               "detail": probe.get("detail") or probe.get("skipped") or "", "t": probe.get("t")}})
    return rows


async def agents_online(db: AsyncSession) -> int:
    return int((await db.execute(select(func.count()).select_from(Device).where(
        Device.online.is_(True), Device.blocked.is_(False)))).scalar_one())


async def collect_metrics() -> dict[str, Any]:
    from app.services.queue import queue_stats

    mgr = get_manager()
    try:
        queue = await queue_stats()
    except Exception:  # noqa: BLE001 - database down: the metrics still report the rest
        queue = None
    try:
        async with get_sessionmaker()() as db:
            agents = await agents_online(db)
    except Exception:  # noqa: BLE001 - same
        agents = None
    return {
        "t": time.time(),
        "queue": queue,
        "providers": provider_rows(),
        "gemma_source": get_router().gemma_source,
        "gpu_owner": mgr.gpu_owner,
        "gpu_released": mgr.gpu_released,
        "runtimes": [{"name": r["name"], "label": r["label"], "state": r["state"], "inflight": r["inflight"],
                      "gpu": r["gpu"]} for r in mgr.status()["runtimes"]],
        "host": host_metrics(),
        "browsers_online": len(browsers_online()),
        "agents_online": agents,
    }


async def broadcast_metrics() -> dict[str, Any]:
    payload = await collect_metrics()
    await emit_user(None, "system.metrics", payload)
    return payload


# --------------------------------------------------------------------------- usage statistics
def percentile(sorted_values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile (like numpy's default) of an already sorted list."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


def _summary(rows: list[tuple[bool, int, int | None, int, int]]) -> dict[str, Any]:
    oks = sorted(float(lat) for ok, lat, _t, _i, _o in rows if ok)
    ttfts = sorted(float(t) for ok, _lat, t, _i, _o in rows if ok and t is not None)
    n = len(rows)
    n_ok = sum(1 for r in rows if r[0])
    return {
        "count": n,
        "ok": n_ok,
        "failed": n - n_ok,
        "success_rate": round(n_ok / n, 4) if n else None,
        "p50_ms": percentile(oks, 0.5),
        "p95_ms": percentile(oks, 0.95),
        "p99_ms": percentile(oks, 0.99),
        "avg_ms": round(sum(oks) / len(oks), 1) if oks else None,
        "max_ms": max(oks) if oks else None,
        "ttft_p50_ms": percentile(ttfts, 0.5),
        "tokens_in": sum(r[3] or 0 for r in rows),
        "tokens_out": sum(r[4] or 0 for r in rows),
    }


async def latency_stats(db: AsyncSession, *, hours: float = 24, kind: str = "chat", buckets: int = 24,
                        now: datetime | None = None) -> dict[str, Any]:
    """Per-provider p50/p95 latency, success rate and tokens over the last ``hours`` + bucketed series."""
    if kind not in USAGE_KINDS:
        raise ValueError(f"kind must be one of {', '.join(USAGE_KINDS)}")
    hours = max(0.25, min(float(hours), 24 * 31))
    buckets = max(4, min(int(buckets), 120))
    now = now or datetime.now(UTC)
    since = now - timedelta(hours=hours)
    stmt = select(AiUsage.provider, AiUsage.ok, AiUsage.latency_ms, AiUsage.ttft_ms, AiUsage.tokens_in,
                  AiUsage.tokens_out, AiUsage.created_at, AiUsage.error).where(AiUsage.created_at >= since,
                                                                               AiUsage.created_at <= now)
    if kind != "all":
        stmt = stmt.where(AiUsage.kind == kind)
    rows = (await db.execute(stmt.order_by(AiUsage.created_at.desc()).limit(MAX_STAT_ROWS))).all()
    bucket_s = hours * 3600 / buckets
    since_ts = since.timestamp()
    per: dict[str, list[tuple[bool, int, int | None, int, int]]] = {}
    per_bucket: dict[str, list[list[tuple[bool, int, int | None, int, int]]]] = {}
    last_error: dict[str, tuple[float, str]] = {}
    last_at: dict[str, float] = {}
    for provider, ok, lat, ttft, t_in, t_out, created, error in rows:
        ts = (_aware(created) or now).timestamp()
        item = (bool(ok), int(lat or 0), ttft, int(t_in or 0), int(t_out or 0))
        per.setdefault(provider, []).append(item)
        idx = min(buckets - 1, max(0, int((ts - since_ts) // bucket_s)))
        per_bucket.setdefault(provider, [[] for _ in range(buckets)])[idx].append(item)
        last_at[provider] = max(last_at.get(provider, 0.0), ts)
        if not ok and error and ts > last_error.get(provider, (0.0, ""))[0]:
            last_error[provider] = (ts, error[:200])
    labels = [datetime.fromtimestamp(since_ts + (i + 1) * bucket_s, UTC).isoformat() for i in range(buckets)]
    router = get_router()
    names = [n for n in PROVIDER_ORDER if n in per or n in router.providers]
    names += sorted(n for n in per if n not in names)
    providers: dict[str, Any] = {}
    for name in names:
        items = per.get(name, [])
        series: dict[str, list[Any]] = {"p50": [], "p95": [], "count": [], "success": [], "tokens": []}
        for bucket in per_bucket.get(name, [[] for _ in range(buckets)]):
            s = _summary(bucket)
            series["p50"].append(s["p50_ms"])
            series["p95"].append(s["p95_ms"])
            series["count"].append(s["count"])
            series["success"].append(s["success_rate"])
            series["tokens"].append(s["tokens_in"] + s["tokens_out"])
        p = router.providers.get(name)
        providers[name] = {"label": p.label if p else name, **_summary(items), "series": series,
                           "last_at": (datetime.fromtimestamp(last_at[name], UTC).isoformat()
                                       if name in last_at else None),
                           "last_error": last_error.get(name, (0, None))[1]}
    total = _summary([r for items in per.values() for r in items])
    return {"hours": hours, "kind": kind, "since": since.isoformat(), "until": now.isoformat(),
            "bucket_s": bucket_s, "labels": labels, "providers": providers, "total": total,
            "truncated": len(rows) >= MAX_STAT_ROWS}


# --------------------------------------------------------------------------- skills / devices / jobs
async def skill_counts(db: AsyncSession) -> dict[str, Any]:
    rows = (await db.execute(select(Skill.status, Skill.builtin, func.count())
                             .group_by(Skill.status, Skill.builtin))).all()
    by_status: dict[str, int] = {}
    builtin = 0
    for status, is_builtin, n in rows:
        by_status[status] = by_status.get(status, 0) + int(n)
        if is_builtin:
            builtin += int(n)
    total = sum(by_status.values())
    return {"total": total, "loaded": by_status.get("loaded", 0), "unloaded": by_status.get("unloaded", 0),
            "invalid": by_status.get("invalid", 0) + by_status.get("tampered", 0),
            "tampered": by_status.get("tampered", 0), "pending": by_status.get("pending", 0),
            "builtin": builtin, "custom": total - builtin, "by_status": by_status}


def skill_dict(s: Skill) -> dict[str, Any]:
    return {"id": s.id, "name": s.name, "title": s.title, "version": s.version, "category": s.category,
            "builtin": s.builtin, "status": s.status, "enabled": s.enabled, "usage_count": s.usage_count,
            "success_count": s.success_count, "verify_error": (s.verify_error or "")[:300],
            "last_used_at": _iso(s.last_used_at), "last_verified_at": _iso(s.last_verified_at)}


async def devices_overview(db: AsyncSession) -> dict[str, Any]:
    rows = (await db.execute(select(Device).order_by(Device.online.desc(), Device.last_seen_at.desc().nulls_last())
                             .limit(50))).scalars().all()
    agents = [{"id": d.id, "name": d.name, "kind": d.kind, "os": d.os, "hostname": d.hostname, "online": d.online,
               "blocked": d.blocked, "last_seen_at": _iso(d.last_seen_at), "capabilities": d.capabilities or []}
              for d in rows]
    browsers = browsers_online()
    return {"browsers": browsers, "agents": agents, "browsers_online": len(browsers),
            "agents_online": sum(1 for a in agents if a["online"] and not a["blocked"])}


# --------------------------------------------------------------------------- gateway / runtimes / gpu
def _slots(value: Any) -> tuple[int, int]:
    try:
        busy, total = str(value).split("/", 1)
        return int(busy), int(total)
    except (ValueError, AttributeError):
        return 0, 0


async def gateway_overview() -> dict[str, Any]:
    raw = await get_router().gateway_status()
    if not isinstance(raw, dict):
        return {"reachable": False, "control_url": get_settings().GATEWAY_CONTROL_URL}
    backends = [b for b in (raw.get("backends") or []) if isinstance(b, dict)]
    busy = total = 0
    rows = []
    for b in backends:
        b_busy, b_total = _slots(b.get("busy_slots"))
        if b.get("online"):
            busy += b_busy
            total += b_total
        rows.append({"name": str(b.get("name", "?"))[:60], "url": str(b.get("url", ""))[:120],
                     "online": bool(b.get("online")), "busy_slots": str(b.get("busy_slots", "")),
                     "overloaded": bool(b.get("overloaded")), "handed_over": bool(b.get("handed_over"))})
    handover = raw.get("gpu_handover") if isinstance(raw.get("gpu_handover"), dict) else {}
    return {"reachable": True, "control_url": get_settings().GATEWAY_CONTROL_URL,
            "pcs_online": sum(1 for b in rows if b["online"]), "pcs_total": len(rows), "slots_busy": busy,
            "slots_total": total, "backends": rows, "cpu_percent": raw.get("this_pc_cpu_percent"),
            "gpu_handover": {"state": str(handover.get("state", "unknown")), "by": str(handover.get("by", "") or "")}}


async def dmr_models(force: bool = False) -> list[dict[str, str]]:
    if force:
        _cache.pop("dmr", None)
    return await _cached("dmr", 20, dmr_ps)


async def _nvidia_smi() -> list[dict[str, Any]] | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:  # fixed arguments only - never user input
        proc = await asyncio.create_subprocess_exec(
            exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
            "--format=csv,noheader,nounits", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=flags)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=6)
    except Exception:  # noqa: BLE001 - no NVIDIA driver / tool: simply no GPU details
        return None
    gpus = []
    for line in out.decode("utf-8", "replace").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue

        def num(v: str) -> float | None:
            try:
                return float(v)
            except ValueError:
                return None

        gpus.append({"name": parts[0], "util_percent": num(parts[1]), "mem_used_mb": num(parts[2]),
                     "mem_total_mb": num(parts[3]), "temp_c": num(parts[4]), "power_w": num(parts[5])})
    return gpus


async def gpu_overview(force: bool = False) -> dict[str, Any]:
    if force:
        _cache.pop("gpu", None)
    mgr = get_manager()
    devices = await _cached("gpu", 5, _nvidia_smi)
    exclusive = [r for r in mgr.runtimes.values() if r.gpu == "exclusive"]
    return {"owner": mgr.gpu_owner or "gateway (Gemma)", "released": mgr.gpu_released,
            "exclusive_runtimes": [{"name": r.name, "label": r.label, "state": r.state} for r in exclusive],
            "devices": devices, "memory": await asyncio.to_thread(gpu_memory_overview, mgr.vram_total)}


def gpu_memory_overview(total: int = 0) -> dict[str, int | None] | None:
    """VRAM in MB from the Windows GPU counters (any GPU vendor). ``shared_mb`` is system RAM the GPU is using.
    None where the counters cannot be read."""
    mem = gpu_memory.read(total)
    if mem is None:
        return None
    mb = gpu_memory.MIB
    return {"total_mb": mem.total // mb if mem.total else None, "used_mb": mem.used // mb,
            "shared_mb": mem.shared // mb, "free_mb": mem.free // mb if mem.total else None}


# --------------------------------------------------------------------------- service health
async def _timed(name: str, check: Any, timeout: float = 4.0) -> dict[str, Any]:
    started = time.monotonic()
    try:
        ok, detail = await asyncio.wait_for(check(), timeout=timeout)
    except TimeoutError:
        ok, detail = False, f"no answer within {timeout:.0f}s"
    except Exception as exc:  # noqa: BLE001 - a health check reports, it never raises
        ok, detail = False, f"{type(exc).__name__}: {str(exc)[:120]}"
    latency = int((time.monotonic() - started) * 1000) if ok is not None else None
    return {"name": name, "ok": ok, "latency_ms": latency, "detail": detail}


async def _check_db() -> tuple[bool, str]:
    async with get_sessionmaker()() as db:
        await db.execute(text("SELECT 1"))
        dialect = db.bind.dialect.name if db.bind is not None else "?"
        if dialect == "postgresql":
            size = (await db.execute(text("SELECT pg_size_pretty(pg_database_size(current_database()))"))).scalar()
            version = (await db.execute(text("SHOW server_version"))).scalar()
            return True, f"PostgreSQL {version} · {size}"
        return True, dialect


async def _check_redis() -> tuple[bool | None, str]:
    from app.services.redis_client import get_redis

    if not get_settings().REDIS_ENABLED:
        return None, "disabled (REDIS_ENABLED=false) - queue runs in-process"
    client = get_redis()
    if client is None:
        return False, "not initialised"
    await client.ping()
    detail = ""
    with contextlib.suppress(Exception):
        info = await client.info("memory")
        detail = f"memory {info.get('used_memory_human', '?')}"
        detail += f" · {await client.dbsize()} keys"
    return True, detail


async def _check_clamav() -> tuple[bool | None, str]:
    from app.services.clamav import get_clamav

    if not get_settings().CLAMAV_ENABLED:
        return None, "disabled (CLAMAV_ENABLED=false) - uploads are refused (fail closed)"
    client = get_clamav()
    if not await client.ping():
        return False, "clamd does not answer PING - uploads are refused until it is back"
    version = ""
    with contextlib.suppress(Exception):
        version = await client.version()
    return True, version[:120]


async def _check_embeddings() -> tuple[bool | None, str]:
    from app.services.llm import get_llm

    s = get_settings()
    if not s.EMBEDDINGS_ENABLED:
        return None, "disabled"
    if s.EMBEDDINGS_BACKEND == "hash":
        return True, "hash backend (tests/offline)"
    rt = get_manager().runtimes.get("embed")
    state = f" · runtime {rt.state}" if rt and not rt.external else ""
    ok = await get_llm().ping()
    return ok, f"{s.LLM_EMBEDDING_MODEL} ({s.EMBEDDING_DIM} dims){state}" + ("" if ok else " - searches fall back to "
                                                                              "keyword ranking")


async def _check_kokoro() -> tuple[bool | None, str]:
    base = (env("KOKORO_BASE_URL", "") or "").rstrip("/")
    if not base:
        return None, "not configured - browser speech is used"
    r = await _client().get(f"{base}/models", timeout=3.0)
    if r.status_code >= 400:
        return False, f"HTTP {r.status_code}"
    return True, f"voice {env('KOKORO_DEFAULT_VOICE', 'af_heart')}"


def _dir_size(path: Path, cap: int = 200_000) -> tuple[int, int, bool]:
    total = files = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                            if files >= cap:
                                return total, files, True
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files, False


def _data_usage_sync() -> dict[str, Any]:
    root = get_settings().DATA_DIR
    folders = []
    total = 0
    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.is_dir():
                size, files, capped = _dir_size(entry)
            else:
                try:
                    size, files, capped = entry.stat().st_size, 1, False
                except OSError:
                    continue
            total += size
            folders.append({"name": entry.name, "bytes": size, "files": files, "capped": capped})
    folders.sort(key=lambda f: f["bytes"], reverse=True)
    out: dict[str, Any] = {"path": str(root), "bytes": total, "folders": folders[:20], "computed_at": time.time()}
    with contextlib.suppress(Exception):
        du = shutil.disk_usage(root)
        out["disk"] = {"total": du.total, "used": du.used, "free": du.free}
    return out


async def data_usage(force: bool = False) -> dict[str, Any]:
    if force:
        _cache.pop("data_usage", None)
    return await _cached("data_usage", 300, lambda: asyncio.to_thread(_data_usage_sync))


async def service_health(force: bool = False) -> dict[str, Any]:
    async def produce() -> dict[str, Any]:
        checks = await asyncio.gather(
            _timed("PostgreSQL" if not get_settings().is_sqlite else "Database", _check_db),
            _timed("Redis", _check_redis),
            _timed("ClamAV", _check_clamav, timeout=6.0),
            _timed("Embeddings", _check_embeddings),
            _timed("Kokoro TTS", _check_kokoro),
        )
        return {"services": list(checks), "checked_at": time.time()}

    if force:
        _cache.pop("services", None)
    result = dict(await _cached("services", 10, produce))
    result["disk"] = await data_usage()
    return result


# --------------------------------------------------------------------------- overview / tool
async def overview(db: AsyncSession) -> dict[str, Any]:
    """Everything the System page needs that costs no network call (fast)."""
    from app.services.queue import handlers, queue_stats, workers_alive

    mgr = get_manager()
    st = mgr.status()
    return {
        "t": time.time(),
        "providers": provider_rows(),
        "chains": get_router().chains,
        "gemma_source": get_router().gemma_source,
        "gemma_sources": list(GEMMA_SOURCES),
        "queue": await queue_stats(),
        "workers_alive": workers_alive(),
        "job_kinds": sorted(handlers()),
        "runtimes": st["runtimes"],
        "gpu_owner": st["gpu_owner"],
        "gpu_released": st["gpu_released"],
        "model_events": list(reversed(st["events"]))[:30],
        "features": mgr.feature_status(),
        "skills": await skill_counts(db),
        "devices": await devices_overview(db),
        "host": host_metrics(),
        "probe_interval_s": PROBE_INTERVAL_S,
        "metrics_interval_s": METRICS_INTERVAL_S,
    }


async def quick_status() -> dict[str, Any]:
    from app.services.queue import queue_stats

    mgr = get_manager()
    async with get_sessionmaker()() as db:
        skills = await skill_counts(db)
    return {
        "providers": [{"name": p["name"], "label": p["label"], "available": p["available"] and p["enabled"],
                       "latency_ms": p["latency_ms"], "last_error": p["last_error"][:120]} for p in provider_rows()],
        "gemma_source": get_router().gemma_source,
        "queue": await queue_stats(),
        "gpu_owner": mgr.gpu_owner or "gateway (Gemma)",
        "runtimes": [{"name": r.name, "state": r.state} for r in mgr.runtimes.values()],
        "skills": {k: skills[k] for k in ("total", "loaded", "unloaded", "invalid", "pending")},
        "uptime_s": host_metrics()["uptime_s"],
    }


@tool("system.status", "Current health of Elvin Ace: AI providers and their latency, the work queue, model runtimes "
      "and GPU owner, and skill counts. Read-only.", category="system")
async def system_status_tool(ctx: ToolContext) -> dict[str, Any]:
    return {"ok": True, **await quick_status()}
