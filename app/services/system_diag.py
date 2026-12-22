"""System assistant: plain, numbers-backed answers about the PC Elvin Ace runs on. **Read-only.**

    "why is it busy?"          :func:`busy_report`         top processes by CPU, memory and disk over a short sample,
                                                           Elvin's own jobs and model servers, and the likely cause
    "who is using the GPU?"    :func:`gpu_report`          GPU memory and GPU engine time per process
    "how many devices?"        :func:`devices_report`      browsers signed in / online, device agents, this PC
    "what can't it reach?"     :func:`connections_report`  internet, DNS, the AI gateway, Docker Model Runner, Postgres,
                                                           Redis, ClamAV, the model helpers, the device agents

The same answers come from the terminal (``elvin --system "..."``, ``manage.py system "..."``, the in-app ``system``
command), from the chat (the ``system.*`` tools, app/skills/system_tools.py) and from the System page. :func:`answer`
picks the reports for a question; no AI model is needed, so it also works while the model is down.

It never starts, stops or re-prioritises a process and never changes a setting: psutil, the Windows GPU counters and
short health checks only. Repairs live in app/services/self_heal.py.

``live=False`` (the command line: a separate process) reads what only the running app knows from the database (which
browsers were seen in the last minutes) and from its pid files (which process is which model server).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import socket
import ssl
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import env, get_settings
from app.services import gpu_memory
from app.skills import routing

logger = logging.getLogger(__name__)

SAMPLE_S = 1.0  # how long processes and GPU engines are watched for one answer
CHECK_TIMEOUT_S = 4.0  # one connection check (Windows needs ~2 s to report a refused local port)
SEEN_ONLINE_S = 180  # command line: a browser seen this recently counts as online (the app notes it every minute)
TOP = 3  # programs listed per line
GIB = 1024**3
MIB = 1024**2
#: Public servers (address:port) that show whether the internet works: a connection is opened and closed, no data sent.
INTERNET_HOSTS: list[str] = env("DIAG_INTERNET_HOSTS", ["1.1.1.1:443", "8.8.8.8:443", "9.9.9.9:443"], list)
DNS_NAME: str = env("DIAG_DNS_NAME", "one.one.one.one", str)

RUNTIME_LABELS = {"embed": "embeddings helper", "rerank": "reranker helper", "flux": "FLUX image model",
                  "acestep": "ACE-Step music model", "voice": "voice + Whisper server", "qwen_gpu": "Qwen3-Coder (GPU)"}
GEMMA = "Gemma (gateway)"
GATEWAY = "AI gateway"
APP = "Elvin Ace (this app)"
AGENT = "Elvin's agent for this PC"
#: Programs people do not know by their file name (lower case, without ".exe").
FRIENDLY = {
    "vmmem": "virtual machine (WSL / Docker)", "vmmemwsl": "virtual machine (WSL / Docker)",
    "com.docker.backend": "Docker Desktop", "docker desktop": "Docker Desktop", "com.docker.build": "Docker Desktop",
    "com.docker.llama-server": "Docker Model Runner", "llama-server": "a local AI model (llama-server)",
    "ollama": "Ollama", "sd-server": "FLUX image model", "msmpeng": "Windows Defender", "mpdefendercoreservice":
    "Windows Defender", "searchindexer": "Windows Search", "searchprotocolhost": "Windows Search", "tiworker":
    "Windows Update", "trustedinstaller": "Windows Update", "system": "Windows itself (kernel and drivers)",
    "memcompression": "compressed memory (Windows)", "memory compression": "compressed memory (Windows)",
    "dwm": "Windows desktop", "csrss": "Windows desktop", "explorer": "Windows Explorer",
    "svchost": "Windows services", "chrome": "Google Chrome", "msedge": "Microsoft Edge", "msedgewebview2":
    "Edge WebView (app windows)", "firefox": "Firefox", "brave": "Brave", "code": "VS Code", "claude": "Claude",
    "node": "Node.js", "python": "Python", "pythonw": "Python", "steamwebhelper": "Steam", "discord": "Discord",
}
#: Why a program is busy when it is at the top ("..., which is scanning files").
DOING = {"Windows Defender": "which is scanning files", "Windows Update": "which is installing an update",
         "Windows Search": "which is indexing files", RUNTIME_LABELS["embed"]: "which is reading documents for search",
         GEMMA: "which is writing an answer", RUNTIME_LABELS["flux"]: "which is making an image",
         RUNTIME_LABELS["acestep"]: "which is making music", RUNTIME_LABELS["qwen_gpu"]: "which is writing code"}


# =============================================================================== questions
TOPICS = ("busy", "gpu", "devices", "connections")

# Which messages are questions for these tools: the routing of the skill system-debugger (intent "diagnose").
# The words that choose a report are there too ("phrases"); "--system why is it busy?", as typed in a terminal, works in
# the chat as well.


def classify(question: str) -> list[str]:
    """The reports a question needs, e.g. ``["gpu"]``; plus ``"troubleshoot"`` when it asks for a repair; ``[]`` when
    the question is about something else."""
    asks = routing.rules("system-debugger").phrases
    text = asks["terminal_prefix"].sub("", " ".join((question or "").split())).strip(" \"'")
    if not text:
        return list(TOPICS)
    found: list[str] = []
    rest = asks["gpu"].sub(" ", text)
    if rest != text:
        found.append("gpu")
    devices = bool(asks["devices"].search(rest))
    if devices:
        found.append("devices")
    if asks["connections"].search(rest) or (not devices and asks["connected"].search(rest)):
        found.append("connections")
    busy = asks["busy"].search(rest)
    if "gpu" in found:  # "is my gpu busy?" is about the GPU alone, "is the gpu or the cpu busy?" is not
        busy = asks["busy_besides_gpu"].search(rest)
    if busy:
        found.insert(0, "busy")
    if asks["repair"].search(rest):
        found = [t for t in found if t != "connections"] + ["troubleshoot"]
    if not found and asks["everything"].search(rest):
        return list(TOPICS)
    return found


def plan_tools(question: str) -> list[tuple[str, str]]:
    """``[(tool, why), ...]``: the ``system.*`` tools that answer a chat question (rule-based plan)."""
    topics = classify(question) or ["busy"]
    if "troubleshoot" in topics:
        return [("system.troubleshoot", "check every connection and repair Elvin's own parts")]
    if len(topics) >= 3:
        topics = ["busy", "devices", "connections"]  # the first one covers the GPU
    names = {"busy": ("system.diagnose", "see what keeps the PC busy"), "gpu": ("system.gpu", "see who uses the GPU"),
             "devices": ("system.devices", "count the devices"),
             "connections": ("system.connections", "check every connection")}
    return [names[t] for t in topics]


def plan_steps(question: str) -> list[tuple[str, dict[str, Any], str]]:
    """:func:`plan_tools` as quick steps for the planner (app/skills/routing.py ``HOOKS``)."""
    return [(tool, {}, why) for tool, why in plan_tools(question)]


# =============================================================================== small helpers
def gb(n: float | None) -> str:
    n = float(n or 0)
    return f"{n / GIB:.1f} GB" if n >= GIB else f"{n / MIB:.0f} MB"


def rate(n: float | None) -> str:
    n = float(n or 0)
    return f"{n / MIB:.1f} MB/s" if n >= MIB / 10 else f"{n / 1024:.0f} KB/s"


def ago(when: datetime | None) -> str:
    if when is None:
        return "never"
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    s = max(0, int((datetime.now(UTC) - when).total_seconds()))
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= size:
            n = round(s / size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1] if parts else ""


# =============================================================================== which process is what
def _pid_files() -> dict[int, str]:
    """Processes Elvin started, from the pid files the model manager and the This PC agent write."""
    from app.services import model_manager

    out: dict[int, str] = {}
    files = [(model_manager.RUN_DIR / f"{name}.pid", label) for name, label in RUNTIME_LABELS.items()]
    files.append((get_settings().DATA_DIR / "local-agent" / "agent.pid", AGENT))
    for path, label in files:
        with contextlib.suppress(OSError, ValueError):
            out[int(path.read_text(encoding="ascii").strip())] = label
    return out


def _local_port(url: str) -> int | None:
    with contextlib.suppress(ValueError):
        parts = urlsplit(url or "")
        if parts.hostname in ("127.0.0.1", "localhost", "::1"):
            return parts.port or (443 if parts.scheme == "https" else 80)
    return None


def _port_owners() -> dict[int, int]:
    """Listening TCP port -> process id."""
    import psutil

    with contextlib.suppress(Exception):
        return {c.laddr.port: c.pid for c in psutil.net_connections(kind="tcp")
                if c.status == psutil.CONN_LISTEN and c.pid}
    return {}


def known_processes(gateway: dict[str, Any] | None = None) -> dict[int, str]:
    """pid -> name for the parts of Elvin and the AI servers ("Gemma (gateway)", "embeddings helper", ...)."""
    s = get_settings()
    known = dict(_pid_files())
    owners = _port_owners()
    ports = {_local_port(s.GATEWAY_BASE_URL): GATEWAY, _local_port(s.GATEWAY_CONTROL_URL): GATEWAY, s.PORT: APP}
    for b in (gateway or {}).get("backends") or []:
        if isinstance(b, dict):
            ports[_local_port(str(b.get("url") or ""))] = GEMMA
    for port, label in ports.items():
        if port in owners:
            known[owners[port]] = label
    with contextlib.suppress(Exception):  # in the app: the model servers it holds right now
        from app.services.model_manager import get_manager

        for rt in get_manager().runtimes.values():
            if rt.proc is not None and rt.proc.poll() is None:
                known[rt.proc.pid] = RUNTIME_LABELS.get(rt.name, rt.label)
    return known


def program(name: str) -> str:
    base = re.sub(r"\.exe$", "", (name or "").strip(), flags=re.I)
    return FRIENDLY.get(base.lower(), base or "unknown program")


async def gateway_state() -> dict[str, Any] | None:
    from app.services.llm_router import get_router

    with contextlib.suppress(Exception):
        return await asyncio.wait_for(get_router().gateway_status(), timeout=CHECK_TIMEOUT_S)
    return None


# =============================================================================== processes
@dataclass
class Group:
    """One program: all of its processes together ("Google Chrome (32 processes)")."""

    label: str
    mine: bool = False  # a part of Elvin or one of the AI servers
    count: int = 0
    cpu: float = 0.0  # % of the whole computer
    rss: int = 0
    io: float = 0.0  # bytes per second read + written

    def public(self) -> dict[str, Any]:
        return {"name": self.label, "elvin": self.mine, "processes": self.count, "cpu_percent": round(self.cpu, 1),
                "ram_mb": self.rss // MIB, "io_mb_s": round(self.io / MIB, 1)}


def _read_process(p: Any) -> tuple[float, int, int] | None:
    try:
        with p.oneshot():
            t = p.cpu_times()
            rss = p.memory_info().rss
            moved = 0
            with contextlib.suppress(Exception):  # not available everywhere
                io = p.io_counters()
                moved = io.read_bytes + io.write_bytes
        return t.user + t.system, rss, moved
    except Exception:  # noqa: BLE001 - it ended or may not be read
        return None


def _machine(psutil: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    with contextlib.suppress(Exception):
        t = psutil.cpu_times()
        total = sum(t) - getattr(t, "guest", 0.0) - getattr(t, "guest_nice", 0.0)
        out.update(cpu_total=total, cpu_busy=total - t.idle - getattr(t, "iowait", 0.0))
    with contextlib.suppress(Exception):
        d = psutil.disk_io_counters()
        out.update(disk_read=d.read_bytes, disk_write=d.write_bytes)
    with contextlib.suppress(Exception):
        st = psutil.cpu_stats()
        out.update(switches=st.ctx_switches, interrupts=st.interrupts)
    return out


#: {pid: (program file name, CPU % of one core, memory in bytes, bytes read + written per second)}
Processes = dict[int, tuple[str, float, float, float]]


def parse_processes(cpu: dict[str, float], ram: dict[str, float], io: dict[str, float]) -> Processes:
    """The "Process V2" counters ("chrome:1234" -> value) by process id, without the total and the idle process."""
    out: Processes = {}
    for key, value in cpu.items():
        name, _, pid = key.rpartition(":")
        if name and pid.isdigit() and int(pid) > 0:
            out[int(pid)] = (name, value, ram.get(key, 0.0), io.get(key, 0.0))
    return out


def _windows_processes(interval: float) -> Processes | None:
    """One cheap Windows counter query for all processes (opening 400 processes twice took ~4 s of CPU time, on a PC
    that is busy already). None where the counters cannot be read."""
    if sys.platform != "win32":
        return None
    try:
        import win32pdh

        query = win32pdh.OpenQuery()
        try:
            handles = [win32pdh.AddEnglishCounter(query, "\\Process V2(*)\\" + c)
                       for c in ("% Processor Time", "Working Set", "IO Data Bytes/sec")]
            win32pdh.CollectQueryData(query)
            time.sleep(interval)
            win32pdh.CollectQueryData(query)
            fmt = win32pdh.PDH_FMT_DOUBLE | win32pdh.PDH_FMT_NOCAP100
            cpu, ram, io = (dict(win32pdh.GetFormattedCounterArray(h, fmt)) for h in handles)
        finally:
            win32pdh.CloseQuery(query)
        return parse_processes(cpu, ram, io) or None
    except Exception:  # no such counters (older Windows): psutil reads every process instead
        logger.debug("process counters unavailable", exc_info=True)
        return None


def _psutil_processes(interval: float) -> Processes:
    import psutil

    started = time.monotonic()
    first: dict[int, tuple[Any, float, tuple[float, int, int]]] = {}
    for p in psutil.process_iter():
        got = _read_process(p) if p.pid != 0 else None  # 0 = the idle process
        if got is not None:
            first[p.pid] = (p, time.monotonic(), got)
    time.sleep(max(0.0, interval - (time.monotonic() - started)))
    out: Processes = {}
    for pid, (p, at, before) in first.items():
        after, dt = _read_process(p), max(time.monotonic() - at, 0.001)
        if after is not None:
            with contextlib.suppress(Exception):  # it ended meanwhile
                out[pid] = (p.name(), max(0.0, after[0] - before[0]) / dt * 100, after[1],
                            max(0, after[2] - before[2]) / dt)
    return out


def sample_processes(known: dict[int, str] | None = None, interval: float = SAMPLE_S) -> dict[str, Any]:
    """Watch every process for a moment (runs in a thread) and add up the processes of each program."""
    import psutil

    known = known or {}
    cores = psutil.cpu_count() or 1
    started, before = time.monotonic(), _machine(psutil)
    procs = _windows_processes(interval) or _psutil_processes(interval)
    after, took = _machine(psutil), max(time.monotonic() - started, 0.001)
    if os.getpid() not in known:  # the command line: this command itself is not the reason
        procs.pop(os.getpid(), None)
    groups: dict[str, Group] = {}
    for pid, (name, cpu, ram, io) in procs.items():
        label = known.get(pid) or program(name)
        g = groups.setdefault(label, Group(label, pid in known))
        g.count += 1
        g.cpu += cpu / cores
        g.rss += int(ram)
        g.io += io
    out: dict[str, Any] = {"groups": list(groups.values()), "processes": len(procs), "cores": cores}

    def per_second(key: str) -> float | None:
        return max(0.0, after[key] - before[key]) / took if key in after and key in before else None

    if after.get("cpu_total", 0) > before.get("cpu_total", 0):
        out["cpu_percent"] = round(100 * (after["cpu_busy"] - before["cpu_busy"])
                                   / (after["cpu_total"] - before["cpu_total"]), 1)
    out.update(disk_read=per_second("disk_read"), disk_write=per_second("disk_write"),
               switches=per_second("switches"), interrupts=per_second("interrupts"))
    with contextlib.suppress(Exception):
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        out.update(ram_percent=vm.percent, ram_used=vm.total - vm.available, ram_total=vm.total,
                   swap_percent=sw.percent)
    with contextlib.suppress(Exception):
        out["boot_time"] = psutil.boot_time()
    with contextlib.suppress(Exception):
        usage = psutil.disk_usage(str(get_settings().DATA_DIR.anchor or "/"))
        out.update(disk_free=usage.free, disk_total=usage.total)
    return out


def _top(groups: list[Group], key: str, floor: float) -> list[Group]:
    ranked = sorted(groups, key=lambda g: getattr(g, key), reverse=True)
    return [g for g in ranked[:TOP] if getattr(g, key) >= floor]


async def app_jobs() -> dict[str, Any]:
    """Elvin's own work right now (the jobs table): running and waiting jobs with their titles."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.jobs import Job

    async def read() -> dict[str, Any]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Job).where(Job.status.in_(("running", "queued")))
                                     .order_by(Job.created_at).limit(100))).scalars().all()
            titles = [(j.title or j.kind).strip()[:60] for j in rows if j.status == "running"]
            waiting = sum(1 for j in rows if j.status == "queued")
            return {"running": len(titles), "queued": waiting, "titles": titles[:5]}

    try:
        return await asyncio.wait_for(read(), timeout=CHECK_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - the database is down: the rest is still answered
        return {"running": None, "queued": None, "titles": [], "error": explain(exc)[1]}


# =============================================================================== GPU
_ENGINE = re.compile(r"^pid_(\d+)_(luid_0x[0-9a-f]+_0x[0-9a-f]+_phys_\d+_eng_\d+)_engtype_(.*)$", re.I)


def _engine_counter(interval: float) -> dict[str, float]:
    """``\\GPU Engine(*)\\Utilization Percentage`` over ``interval`` seconds (what Task Manager shows)."""
    import win32pdh  # pywin32, Windows only

    query = win32pdh.OpenQuery()
    try:
        handle = win32pdh.AddEnglishCounter(query, r"\GPU Engine(*)\Utilization Percentage")
        win32pdh.CollectQueryData(query)
        time.sleep(interval)
        win32pdh.CollectQueryData(query)
        return dict(win32pdh.GetFormattedCounterArray(handle, win32pdh.PDH_FMT_DOUBLE))
    finally:
        win32pdh.CloseQuery(query)


def parse_engines(rows: dict[str, float]) -> tuple[float, dict[int, float]]:
    """``(GPU busy %, {pid: busy %})``: like Task Manager, the busiest engine counts (3D, compute, copy, video)."""
    engines: dict[str, float] = {}
    procs: dict[int, dict[str, float]] = {}
    for name, value in rows.items():
        m = _ENGINE.match(name)
        if m is None or value <= 0:
            continue
        engines[m.group(2).lower()] = engines.get(m.group(2).lower(), 0.0) + value
        per = procs.setdefault(int(m.group(1)), {})
        per[m.group(2).lower()] = per.get(m.group(2).lower(), 0.0) + value
    total = min(100.0, max(engines.values(), default=0.0))
    return total, {pid: min(100.0, max(v.values())) for pid, v in procs.items()}


def gpu_engines(interval: float = SAMPLE_S) -> tuple[float, dict[int, float]] | None:
    if sys.platform != "win32":
        return None
    try:
        return parse_engines(_engine_counter(interval))
    except Exception:  # counters unavailable (no pywin32, no GPU)
        logger.debug("GPU engine counters unavailable", exc_info=True)
        return None


def graphics_cards() -> list[dict[str, Any]]:
    """Name and memory of the graphics cards from the Windows driver registry (read only), biggest first."""
    if sys.platform != "win32":
        return []
    import winreg

    found: dict[str, int] = {}
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    for i in range(16):
        with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\{i:04d}") as key:
            size = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0]
            name = str(winreg.QueryValueEx(key, "DriverDesc")[0])
            if isinstance(size, int):
                found[name] = max(size, found.get(name, 0))
    return [{"name": n, "total": t} for n, t in sorted(found.items(), key=lambda kv: -kv[1])]


def _vram_total(cards: list[dict[str, Any]]) -> int:
    with contextlib.suppress(Exception):
        from app.services.model_manager import get_manager

        if get_manager().vram_total:
            return int(get_manager().vram_total)
    return get_settings().GPU_VRAM_MB * MIB or (int(cards[0]["total"]) if cards else 0)


def _names(pids: Iterable[int], known: dict[int, str]) -> dict[int, str]:
    import psutil

    out = {}
    for pid in pids:
        out[pid] = known.get(pid, "")
        if not out[pid]:
            with contextlib.suppress(Exception):  # it ended meanwhile, or is protected
                out[pid] = program(psutil.Process(pid).name())
        out[pid] = out[pid] or "a program that just ended"
    return out


def _gpu_lender() -> str | None:
    with contextlib.suppress(Exception):
        from app.services.model_manager import get_manager

        owner = get_manager().gpu_owner
        return RUNTIME_LABELS.get(owner, owner) if owner else None
    return None


async def gpu_report(known: dict[int, str] | None = None) -> dict[str, Any]:
    """Who is using the GPU: memory (Windows counters) and engine time per program, the total, and who it is lent to."""
    cards = await asyncio.to_thread(graphics_cards)
    total = _vram_total(cards)
    if known is None:
        known = await asyncio.to_thread(known_processes, await gateway_state())
    mem, engines = await asyncio.gather(asyncio.to_thread(gpu_memory.read, total), asyncio.to_thread(gpu_engines))
    busy, use = engines if engines is not None else (None, {})
    procs = dict(mem.procs) if mem is not None else {}
    pids = {p for p, v in procs.items() if v[0] >= 32 * MIB} | {p for p, v in use.items() if v >= 1}
    names = await asyncio.to_thread(_names, pids, known)
    rows: dict[str, dict[str, Any]] = {}
    for pid in pids:
        row = rows.setdefault(names[pid], {"name": names[pid], "elvin": pid in known, "memory": 0, "busy_percent": 0.0})
        row["memory"] += procs.get(pid, (0, 0))[0]
        row["busy_percent"] = min(100.0, row["busy_percent"] + use.get(pid, 0.0))
    users = sorted(rows.values(), key=lambda r: (-r["memory"], -r["busy_percent"]))
    for row in users:
        row["busy_percent"] = round(row["busy_percent"], 1)
    spill = max(0, mem.demand - mem.total) if mem is not None and mem.total else 0
    out = {"ok": mem is not None or engines is not None, "topic": "gpu", "card": cards[0]["name"] if cards else None,
           "busy_percent": round(busy, 1) if busy is not None else None, "memory_used": mem.used if mem else None,
           "memory_total": total or None, "memory_shared": mem.shared if mem else None, "memory_spill": spill,
           "lent_to": _gpu_lender(), "programs": users}
    out["summary"], out["lines"] = _gpu_text(out)
    return out


def _gpu_text(r: dict[str, Any]) -> tuple[str, list[str]]:
    if not r["ok"]:
        text = ("I can't see who uses the GPU on this computer: that needs the Windows GPU counters.")
        return text, [text]
    users = r["programs"]
    used = f"{gb(r['memory_used'])} of {gb(r['memory_total'])}" if r["memory_total"] else gb(r["memory_used"])
    parts = []
    if r["memory_used"] is not None:
        parts.append(f"{used} of GPU memory is in use")
    if r["busy_percent"] is not None:
        parts.insert(0, f"The GPU is {r['busy_percent']:.0f}% busy")
    text = " and ".join(parts) + "."
    text = text[0].upper() + text[1:]
    holders = [f"{u['name']} with {gb(u['memory'])}" for u in users[:TOP] if u["memory"] >= 32 * MIB]
    if holders:
        text += f" Most of it belongs to {_join(holders)}."
    worker = max(users, key=lambda u: u["busy_percent"], default=None)
    if worker and worker["busy_percent"] >= 10:
        text += f" {worker['name']} is doing the work right now ({worker['busy_percent']:.0f}%)."
    if r["memory_spill"] >= 200 * MIB:
        text += (f" It is over-full: {gb(r['memory_spill'])} spilled into normal memory, which makes AI answers many "
                 "times slower.")
    if r["lent_to"]:
        text += f" The gateway lent the GPU to the {r['lent_to']}; Gemma comes back when it is done."
    lines = [text, ""]
    if r["card"]:
        lines.append(f"  {'Graphics card':<15} {r['card']}")
    for u in users[:8]:
        lines.append(f"  {u['name'][:32]:<33} {gb(u['memory']):>8}   {u['busy_percent']:>3.0f}% busy")
    if sum(u["memory"] for u in users) > (r["memory_used"] or 0):
        lines.append("  Programs share some GPU memory, so together they can show more than is in use.")
    return text, lines


# =============================================================================== why is it busy
def likely_cause(m: dict[str, Any], gpu: dict[str, Any] | None, jobs: dict[str, Any]) -> tuple[str, str]:
    """``(level, one plain sentence)``: the most likely reason the PC is busy, worst first."""
    groups: list[Group] = m.get("groups") or []

    def name(key: str, floor: float, show: Callable[[Group], str]) -> str:
        top = _top(groups, key, floor)
        if not top:
            return ""
        doing = DOING.get(top[0].label, "")
        return f", mostly because of {top[0].label} with {show(top[0])}" + (f", {doing}" if doing else "")

    cpu, ram = m.get("cpu_percent"), m.get("ram_percent")
    disk = (m.get("disk_read") or 0) + (m.get("disk_write") or 0)
    if gpu and gpu.get("memory_spill", 0) >= 500 * MIB:
        top = next((u["name"] for u in gpu["programs"]), "the AI models")
        return "busy", (f"The GPU's memory is over-full ({gb(gpu['memory_spill'])} too much), so AI answers are many "
                        f"times slower. The biggest user is {top}.")
    if ram is not None and ram >= 90:
        return "busy", f"Memory is almost full ({ram:.0f}% in use)" + name("rss", GIB, lambda g: gb(g.rss)) + "."
    if cpu is not None and cpu >= 70:
        return "busy", f"The processor is at {cpu:.0f}%" + name("cpu", 5, lambda g: f"{g.cpu:.0f}%") + "."
    if disk >= 150 * MIB:
        return "busy", f"The disk is busy ({rate(disk)})" + name("io", 20 * MIB, lambda g: rate(g.io)) + "."
    if gpu and (gpu.get("busy_percent") or 0) >= 70:
        worker = max(gpu["programs"], key=lambda u: u["busy_percent"], default=None)
        who = worker["name"] if worker else "an AI model"
        return "busy", f"The GPU is {gpu['busy_percent']:.0f}% busy with {who}" + (
            f", {DOING[who]}." if who in DOING else ".")
    if jobs.get("running"):
        what = f" (“{jobs['titles'][0]}”)" if jobs.get("titles") else ""
        return "working", (f"Elvin is working on {plural(jobs['running'], 'job')}{what}; the PC itself has room to "
                           "spare.")
    if cpu is not None and cpu >= 40:
        return "working", f"The PC is moderately busy: the processor is at {cpu:.0f}%" + name(
            "cpu", 5, lambda g: f"{g.cpu:.0f}%") + "."
    return "calm", ("The PC is not busy right now" + (f": the processor is at {cpu:.0f}%" if cpu is not None else "")
                    + (f" and {ram:.0f}% of memory is in use" if ram is not None else "") + ".")


async def busy_report() -> dict[str, Any]:
    """Why is it busy: the load, the top programs, Elvin's own jobs and model servers, and the likely cause."""
    known = await asyncio.to_thread(known_processes, await gateway_state())
    machine, gpu, jobs = await asyncio.gather(asyncio.to_thread(sample_processes, known), gpu_report(known), app_jobs())
    level, cause = likely_cause(machine, gpu, jobs)
    groups: list[Group] = machine.pop("groups")
    out = {"ok": True, "topic": "busy", "level": level, "cause": cause, **{k: v for k, v in machine.items()},
           "top_cpu": [g.public() for g in _top(groups, "cpu", 1)],
           "top_ram": [g.public() for g in _top(groups, "rss", MIB)],
           "top_disk": [g.public() for g in _top(groups, "io", MIB / 10)], "jobs": jobs,
           "gpu": {k: gpu[k] for k in ("busy_percent", "memory_used", "memory_total", "memory_spill", "lent_to")},
           "models": [g.public() for g in groups if g.mine and g.label != APP]}
    out["summary"], out["lines"] = _busy_text(out)
    return out


def _busy_text(r: dict[str, Any]) -> tuple[str, list[str]]:
    def listed(rows: list[dict[str, Any]], show: Callable[[dict[str, Any]], str]) -> str:
        def count(x: dict[str, Any]) -> str:
            return f" ({x['processes']} processes)" if x["processes"] > 1 else ""

        return " · ".join(f"{x['name']}{count(x)} {show(x)}" for x in rows) or "nothing stands out"

    g, jobs = r["gpu"], r["jobs"]
    load = []
    if r.get("cpu_percent") is not None:
        load.append(f"CPU {r['cpu_percent']:.0f}% of {r['cores']} threads")
    if r.get("ram_percent") is not None:
        load.append(f"memory {r['ram_percent']:.0f}% ({gb(r['ram_used'])} of {gb(r['ram_total'])})")
    if r.get("swap_percent"):
        load.append(f"page file {r['swap_percent']:.0f}%")
    disk = (f"reading {rate(r['disk_read'])}, writing {rate(r['disk_write'])}" if r.get("disk_read") is not None
            else "not measured") + (f", {gb(r['disk_free'])} free" if r.get("disk_free") else "")
    kernel = [f"{r['processes']} processes"]
    if r.get("switches") is not None:
        kernel.append(f"{r['switches']:,.0f} task switches/s")
    if r.get("interrupts") is not None:
        kernel.append(f"{r['interrupts']:,.0f} interrupts/s")
    if r.get("boot_time"):
        kernel.append(f"started {ago(datetime.fromtimestamp(r['boot_time'], UTC))}")
    gpu = [f"{g['busy_percent']:.0f}% busy"] if g["busy_percent"] is not None else []
    if g["memory_used"] is not None:
        total = f" of {gb(g['memory_total'])}" if g["memory_total"] else ""
        gpu.append(f"{gb(g['memory_used'])}{total} in use")
    if jobs.get("error"):
        work = f"cannot be read: {jobs['error']}"
    else:
        work = f"{jobs['running']} running, {jobs['queued']} waiting" + (
            ": " + ", ".join(f"“{t}”" for t in jobs["titles"]) if jobs["titles"] else "")
    rows = [("Load", " · ".join(load)), ("Disk", disk), ("GPU", " · ".join(gpu) or "not measured"),
            ("Most CPU", listed(r["top_cpu"], lambda x: f"{x['cpu_percent']:.0f}%")),
            ("Most memory", listed(r["top_ram"], lambda x: gb(x["ram_mb"] * MIB))),
            ("Most disk", listed(r["top_disk"], lambda x: rate(x["io_mb_s"] * MIB))),
            ("Model servers", listed(r["models"], lambda x: f"{x['cpu_percent']:.0f}% CPU, {gb(x['ram_mb'] * MIB)}")
             if r["models"] else "none running on this PC"),
            ("Elvin's jobs", work), ("Windows", " · ".join(kernel))]
    top = listed(r["top_cpu"][:2], lambda x: f"{x['cpu_percent']:.0f}%")
    summary = f"{r['cause']} Load: {', '.join(load) or 'not measured'}. Top programs by CPU: {top}."
    return summary, [r["cause"], "", *(f"  {k:<15} {v}" for k, v in rows)]


# =============================================================================== devices
async def devices_report(live: bool = True) -> dict[str, Any]:
    """How many devices: browsers signed in and online, device agents and their state, this PC."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.models.user_session import UserSession
    from app.services import devices as svc

    now = datetime.now(UTC)

    async def read() -> tuple[list[Any], list[Any]]:
        async with get_sessionmaker()() as db:
            sessions = (await db.execute(select(UserSession).where(UserSession.expires_at > now))).scalars().all()
            rows = (await db.execute(select(Device).order_by(Device.online.desc(), Device.name))).scalars().all()
            return list(sessions), list(rows)

    try:
        sessions, rows = await asyncio.wait_for(read(), timeout=CHECK_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - the database is down
        text = f"The list of devices cannot be read: {explain(exc)[1]}."
        return {"ok": False, "topic": "devices", "error": text, "summary": text, "lines": [text]}

    def seen(s: Any) -> datetime:
        when = s.last_seen_at or s.created_at or now
        return when if when.tzinfo else when.replace(tzinfo=UTC)

    latest: dict[str, Any] = {}
    for s in sessions:  # one browser can have several logins: its newest counts
        key = s.client_id or s.id
        if key not in latest or seen(s) > seen(latest[key]):
            latest[key] = s
    if live:
        from app.services.monitor import browsers_online

        online = {b.get("client_id") or f"#{n}": b["label"] for n, b in enumerate(browsers_online())}
    else:
        online = {k: (s.device_label or "a browser") for k, s in latest.items()
                  if (now - seen(s)).total_seconds() <= SEEN_ONLINE_S}
    running = live or await app_running()
    if not running:  # the "online" marks in the database are left over from its last run
        online = {}

    def state(d: Any) -> str:
        return "blocked" if d.blocked else "online" if d.online and running else "offline"

    agents = [{"name": d.name, "kind": "browser extension" if d.kind == "extension" else "device agent",
               "this_pc": svc.is_this_pc(d), "state": state(d), "last_seen": ago(d.last_seen_at)} for d in rows]
    out = {"ok": True, "topic": "devices", "browsers_signed_in": max(len(latest), len(online)),
           "browsers_online": len(online), "online_browsers": sorted(online.values()), "agents": agents,
           "agents_online": sum(1 for a in agents if a["state"] == "online"), "exact": live, "app_running": running}
    out["summary"], out["lines"] = _devices_text(out)
    return out


def _devices_text(r: dict[str, Any]) -> tuple[str, list[str]]:
    agents = r["agents"]
    names = _join(r["online_browsers"][:6])
    text = "" if r["app_running"] else "Elvin Ace is not running, so no device is connected. "
    text += (f"{plural(r['browsers_signed_in'], 'browser')} signed in, {r['browsers_online']} online"
             + (f" ({names})" if names else "") + ". ")
    if agents:
        text += f"{plural(len(agents), 'device')} paired with an Elvin agent, {r['agents_online']} online."
    else:
        text += "No device is paired with an Elvin agent."
    this_pc = next((a for a in agents if a["this_pc"]), None)
    text += (f" This PC's agent is {this_pc['state']}." if this_pc else
             " This PC has no agent (pair it on the Devices page to let Elvin control it).")
    lines = [text, ""]
    for a in agents:
        mark = " (this PC)" if a["this_pc"] and "this pc" not in a["name"].lower() else ""
        when = "" if a["state"] == "online" else f", last seen {a['last_seen']}"
        lines.append(f"  {(a['name'] + mark)[:36]:<37} {a['kind']:<18} {a['state']}{when}")
    if not r["exact"] and r["app_running"]:
        lines.append(f"  Browsers count as online when the app saw them in the last {SEEN_ONLINE_S // 60} minutes.")
    return text, lines


# =============================================================================== connections
@dataclass
class Check:
    key: str
    name: str
    ok: bool | None = None  # None = not used, or nothing to worry about
    latency_ms: int | None = None
    detail: str = ""
    cause: str = ""  # refused | timeout | dns | auth | not_ready | unreachable | error
    hint: str = ""  # what to do about it
    facts: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {"key": self.key, "name": self.name, "ok": self.ok, "latency_ms": self.latency_ms, "detail": self.detail,
                "cause": self.cause, "hint": self.hint}


class CheckFailed(Exception):
    """A check that knows its reason: ``CheckFailed("not_ready", "it is still starting")``."""

    def __init__(self, cause: str, words: str) -> None:
        super().__init__(words)
        self.cause = cause


_AUTH = re.compile(r"password|authenticat|authoriz|NOAUTH|WRONGPASS|invalid.*(?:key|user)", re.I)


def explain(exc: BaseException) -> tuple[str, str]:
    """``(cause, plain words)`` for a failed check. Never shows the raw error: it can hold addresses and logins."""
    if isinstance(exc, CheckFailed):
        return exc.cause, str(exc)
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain and len(chain) < 8:
        chain.append(current)
        current = current.__cause__ or current.__context__
    names = {type(e).__name__ for e in chain}
    if any("Authentication" in n or "InvalidPassword" in n or "Authorization" in n for n in names) \
            or _AUTH.search(str(exc)):
        return "auth", "it refused the login"
    if any(isinstance(e, socket.gaierror) for e in chain):
        return "dns", "its name cannot be looked up (DNS)"
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused", "nothing is running at its address"
    if any(isinstance(e, (TimeoutError, httpx.TimeoutException)) for e in chain):
        return "timeout", "it did not answer in time"
    if any(isinstance(e, (ConnectionError, OSError, httpx.ConnectError)) for e in chain) or "ConnectionError" in names:
        return "unreachable", "it cannot be reached"
    return "error", f"the check failed ({type(exc).__name__})"


async def check(key: str, name: str, probe: Callable[[], Awaitable[tuple[bool | None, str]]],
                timeout: float = CHECK_TIMEOUT_S) -> Check:
    """Run one probe with a timeout; a failure becomes a plain reason, never an exception."""
    started = time.monotonic()
    try:
        ok, detail = await asyncio.wait_for(probe(), timeout=timeout)
        cause = "" if ok is not False else "error"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a check reports, it never raises
        ok = False
        cause, detail = explain(exc)
    ms = int((time.monotonic() - started) * 1000) if ok else None
    return Check(key, name, ok, ms, detail, cause)


async def _open(host: str, port: int) -> None:
    _reader, writer = await asyncio.open_connection(host, port)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def app_running() -> bool:
    """For the command line: does Elvin Ace itself listen on its port?"""
    try:
        await asyncio.wait_for(_open("127.0.0.1", get_settings().PORT), timeout=CHECK_TIMEOUT_S)
        return True
    except (OSError, TimeoutError):
        return False


async def _app() -> tuple[bool | None, str]:
    if not await app_running():
        raise CheckFailed("refused", "it is not running")
    return True, f"runs on port {get_settings().PORT}"


async def _internet() -> tuple[bool | None, str]:
    targets = [h.rsplit(":", 1) for h in INTERNET_HOSTS if ":" in h]
    if not targets:
        return None, "not checked (DIAG_INTERNET_HOSTS is empty)"
    tasks = [asyncio.ensure_future(_open(host, int(port))) for host, port in targets]
    try:
        for done in asyncio.as_completed(tasks, timeout=CHECK_TIMEOUT_S - 0.5):
            with contextlib.suppress(OSError):  # this server did not answer: wait for the next one
                await done
                return True, "public servers answer"
    except TimeoutError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    raise CheckFailed("unreachable", "no public server answers, so this PC is offline")


async def _dns() -> tuple[bool | None, str]:
    await asyncio.get_running_loop().getaddrinfo(DNS_NAME, 443, type=socket.SOCK_STREAM)
    return True, "names are looked up correctly"


@lru_cache(maxsize=1)
def _tls() -> ssl.SSLContext:
    return ssl.create_default_context()  # loading the certificates for every check would cost more than the check


async def _get(url: str, key: Any = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(CHECK_TIMEOUT_S), trust_env=False, verify=_tls()) as client:
        response = await client.get(url, headers=headers)
    if response.status_code in (401, 403):
        raise CheckFailed("auth", "it refused Elvin's key")
    if response.status_code >= 500:
        raise CheckFailed("not_ready", f"it answers, but is not ready (HTTP {response.status_code})")
    return response


async def _gateway() -> tuple[bool | None, str]:
    s = get_settings()
    if not s.GATEWAY_BASE_URL:
        return None, "not configured"
    await _get(s.GATEWAY_BASE_URL.rstrip("/") + "/models", s.GATEWAY_API_KEY)
    return True, f"answers with the model {s.GATEWAY_MODEL}"


async def _model_runner() -> tuple[bool | None, str]:
    s = get_settings()
    if not s.DMR_BASE_URL:
        return None, "not configured"
    await _get(s.DMR_BASE_URL.rstrip("/") + "/models")
    return True, "ready as the fallback for Gemma"


async def _postgres() -> tuple[bool | None, str]:
    from sqlalchemy import text

    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        await db.execute(text("SELECT 1"))
    return True, "answers"


async def _redis() -> tuple[bool | None, str]:
    from redis.asyncio import Redis

    from app.services.redis_client import get_redis

    s = get_settings()
    if not s.REDIS_ENABLED:
        return None, "switched off (REDIS_ENABLED=false)"
    shared = get_redis()
    client = shared or Redis.from_url(s.REDIS_URL, socket_connect_timeout=CHECK_TIMEOUT_S)
    try:
        await client.ping()
    finally:
        if shared is None:
            await client.aclose()
    return True, "answers"


async def _clamav() -> tuple[bool | None, str]:
    from app.services.clamav import get_clamav

    s = get_settings()
    if not s.CLAMAV_ENABLED:
        return None, "switched off (CLAMAV_ENABLED=false), so uploads are refused"
    if not s.CLAMAV_UNIX_SOCKET:
        await _open(s.CLAMAV_HOST, s.CLAMAV_PORT)  # a clear reason when nothing listens there
    if not await get_clamav().ping():
        raise CheckFailed("not_ready", "it is starting or busy, so uploads are refused until it answers")
    return True, "ready to scan files"


async def _helper(name: str, base: str) -> tuple[bool | None, str]:
    """A model helper (embeddings, reranker): its /health answers 503 while the model loads."""
    from app.services.model_manager import configured, get_manager

    s = get_settings()
    if name == "embed" and (not s.EMBEDDINGS_ENABLED or s.EMBEDDINGS_BACKEND == "hash"):
        return None, "not used (no embedding server is configured)"
    ok, why = configured(name)
    if not ok:
        return None, f"not used: {why}"
    rt = get_manager().runtimes.get(name)
    if rt is not None and rt.state == "starting":
        return None, "is loading its model"
    await _get(base + "/health")
    return True, f"answers{' (on the ' + rt.device.upper() + ')' if rt is not None and rt.proc is not None else ''}"


async def _agents(live: bool) -> tuple[bool | None, str]:
    report = await devices_report(live)
    if not report["ok"]:
        return None, "not checked, because the list of devices is in the database"
    agents = [a for a in report["agents"] if a["state"] != "blocked"]
    if not agents:
        return None, "no device is paired"
    away = [f"{a['name']} (last seen {a['last_seen']})" for a in agents if a["state"] == "offline"]
    if not away:
        return True, f"{plural(len(agents), 'device')} connected"
    this_pc = any(a["this_pc"] and a["state"] == "offline" for a in agents)
    text = f"{report['agents_online']} of {len(agents)} connected; offline: {', '.join(away[:4])}"
    if this_pc and live:
        from app.services.local_agent import local_agent_status

        if (await local_agent_status())["enabled"]:
            raise CheckFailed("unreachable", text)
    return None, text  # a device that is switched off is nothing to worry about


def _base(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def docker_running() -> bool | None:
    """Is Docker itself running? (Its Windows named pipe / Linux socket exists.) None = cannot tell."""
    try:
        if sys.platform == "win32":
            return any(n.lower() in ("docker_engine", "dockerdesktoplinuxengine") for n in os.listdir(r"\\.\pipe"))
        return os.path.exists("/var/run/docker.sock")
    except OSError:
        return None


CONTAINERS = {"postgres": "db", "redis": "redis", "clamav": "clamav"}  # check -> service in docker-compose.yml


def add_hints(checks: list[Check], docker: bool | None) -> None:
    """What to do about each failure, in plain words."""
    by = {c.key: c for c in checks}
    offline = by.get("internet") is not None and by["internet"].ok is False
    for c in checks:
        if c.ok is not False:
            continue
        if c.key == "app":
            c.hint = "start it with scripts\\elvin.ps1 start (or Start-ElvinAce.bat)"
        elif c.key == "internet":
            c.hint = "check the Wi-Fi or network cable and the router; Elvin's local models keep working without it"
        elif c.key == "dns":
            c.hint = ("names cannot be looked up because the internet is down" if offline else
                      "the internet works but names do not: clearing the DNS cache or restarting the router helps")
        elif c.key == "gateway":
            c.hint = {"auth": "check GATEWAY_API_KEY in .env",
                      "not_ready": "its model is loading or its GPU is lent out; it comes back by itself",
                      "refused": "start your AI gateway with its own start file; Docker's Gemma answers meanwhile",
                      }.get(c.cause, "it may be overloaded; Docker's Gemma answers meanwhile")
        elif c.key in CONTAINERS or c.key == "model_runner":
            if c.cause == "auth":
                c.hint = "its password in .env does not match"
            elif docker is False:
                c.hint = "Docker is not running: start Docker Desktop, its services start with it"
            elif c.key in CONTAINERS and c.cause in ("refused", "unreachable"):
                c.hint = f"its Docker container looks stopped (docker compose start {CONTAINERS[c.key]})"
            elif c.cause == "refused":
                c.hint = "Docker's Model Runner is switched off: turn it on in the settings of Docker Desktop"
            else:
                c.hint = "it may still be starting; try again in a minute"
        elif c.key in ("embeddings", "reranker"):
            c.hint = "the running app starts it again by itself; search still works by keywords"
        elif c.key == "agents":
            c.hint = "the running app starts this PC's agent again by itself"


async def run_checks(live: bool = True, keys: Iterable[str] | None = None) -> list[Check]:
    """Every connection check (or only ``keys``), at the same time."""
    s = get_settings()
    probes: dict[str, tuple[str, Callable[[], Awaitable[tuple[bool | None, str]]]]] = {
        "internet": ("Internet", _internet),
        "dns": ("DNS (name lookup)", _dns),
        "gateway": ("AI gateway", _gateway),
        "model_runner": ("Docker Model Runner", _model_runner),
        "postgres": ("Postgres (database)", _postgres),
        "redis": ("Redis (job queue)", _redis),
        "clamav": ("ClamAV (virus scan)", _clamav),
        "embeddings": ("Embeddings helper", lambda: _helper("embed", _base(s.llm_base_url))),
        "reranker": ("Reranker helper", lambda: _helper("rerank", f"http://127.0.0.1:{s.RERANK_PORT}")),
        "agents": ("Device agents", lambda: _agents(live)),
    }
    if not live:  # asked from the command line: the app itself may be the part that is down
        probes = {"app": ("Elvin Ace", _app), **probes}
    wanted = [k for k in probes if keys is None or k in set(keys)]
    checks = list(await asyncio.gather(*(check(k, *probes[k]) for k in wanted)))
    add_hints(checks, docker_running() if any(c.ok is False for c in checks) else None)
    return checks


async def connections_report(live: bool = True) -> dict[str, Any]:
    checks = await run_checks(live)
    out = {"ok": True, "topic": "connections", "checks": [c.public() for c in checks],
           "failing": [c.name for c in checks if c.ok is False]}
    out["summary"], out["lines"] = _connections_text(checks)
    return out


def _connections_text(checks: list[Check]) -> tuple[str, list[str]]:
    bad = [c for c in checks if c.ok is False]
    used = [c for c in checks if c.ok is not None]
    if not bad:
        text = f"All {len(used)} connections work."
    else:
        text = f"{len(bad)} of {len(used)} connections do not work: " + "; ".join(
            f"{c.name}: {c.detail}" for c in bad[:3]) + "."
        if bad[0].hint:
            text += f" What helps: {bad[0].hint}."
    lines = [text, ""]
    for c in checks:
        state = "OK" if c.ok else "--" if c.ok is None else "DOWN"
        speed = f" ({c.latency_ms} ms)" if c.ok and c.latency_ms is not None else ""
        lines.append(f"  {state:<5} {c.name:<21} {c.detail}{speed}")
        if c.hint:
            lines.append(f"  {'':<27} -> {c.hint}")
    return text, lines


# =============================================================================== the answer
HEADINGS = {"busy": "Why is it busy?", "gpu": "Who is using the GPU?", "devices": "How many devices?",
            "connections": "Connections", "troubleshoot": "Troubleshooting"}
HELP = ('I can answer: "why is it busy?", "who is using the GPU?", "how many devices?", "are all connections working?" '
        'and "troubleshoot". Ask anything else in the chat.')


async def report(topic: str, *, live: bool = True) -> dict[str, Any]:
    """One report; a failure inside it is told in plain words (never raises)."""
    makers: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
        "busy": busy_report, "gpu": gpu_report, "devices": lambda: devices_report(live),
        "connections": lambda: connections_report(live)}
    try:
        return await asyncio.wait_for(makers[topic](), timeout=30)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("system report %s failed", topic, exc_info=True)
        text = f"This could not be measured: {explain(exc)[1]}."
        return {"ok": False, "topic": topic, "error": text, "summary": text, "lines": [text]}


async def answer(question: str = "", *, live: bool = True,
                 troubleshoot: Callable[[], Awaitable[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """The reports for a question: ``{"known", "topics", "reports", "lines", "summary"}``. No question = all four.
    ``troubleshoot`` runs for "fix my connection": self_heal.py in the app, :func:`recheck` on the command line."""
    topics = classify(question)
    known = bool(topics)
    topics = topics or list(TOPICS)
    reports, lines = [], []
    if not known:
        lines += [HELP, ""]
    for topic in topics:
        if topic == "troubleshoot":
            r = await (troubleshoot() if troubleshoot is not None else recheck(live))
        else:
            r = await report(topic, live=live)
        reports.append(r)
        lines += ([HEADINGS[topic]] if len(topics) > 1 else []) + r["lines"] + [""]
    return {"known": known, "topics": topics, "reports": reports, "lines": lines[:-1],
            "summary": " ".join(r["summary"] for r in reports)}


async def recheck(live: bool = False, waits: tuple[float, ...] = (2, 5),
                  sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
    """The command line's "troubleshoot": check, and try failing connections again a few times. It repairs nothing
    itself: the model servers, pools and agents belong to the running app, which repairs them on its own."""
    checks = await run_checks(live)
    tried = 1
    for wait in waits:
        failing = {c.key for c in checks if c.ok is False}
        if not failing:
            break
        await sleep(wait)
        tried += 1
        again = {c.key: c for c in await run_checks(live, failing)}
        checks = [again.get(c.key, c) for c in checks]
    summary, lines = _connections_text(checks)
    if any(c.ok is False for c in checks):
        lines += ["", f"Tried {tried} times. The running app keeps trying and repairs its own parts by itself; type "
                      "`system troubleshoot` in its terminal, or ask in the chat, to do it now."]
    return {"ok": True, "topic": "troubleshoot", "checks": [c.public() for c in checks], "tried": tried,
            "failing": [c.name for c in checks if c.ok is False], "summary": summary, "lines": lines}
