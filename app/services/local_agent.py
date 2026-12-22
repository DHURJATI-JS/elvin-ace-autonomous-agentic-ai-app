"""This PC: the device agent Elvin Ace runs itself on the computer it runs on (opt-in).

* **Pairing** - only after the user's approval (the "Pair this PC so Elvin can control it" card a device tool offers
  when "this device" means this PC, or the Devices page): a one-time code from the normal pairing service
  (app/services/devices.py), then ``agent/elvin_agent.py`` starts from the app's own venv as a child process without
  a console window::

      .venv/Scripts/python.exe -I -u -X utf8 agent/elvin_agent.py --server http://127.0.0.1:<PORT> --pair <code>
          --name "<hostname> (this PC)" --config data/local-agent/config.json --policy data/local-agent/policy.json
          --parent-pid <server pid>

  The agent pairs over HTTP from 127.0.0.1 like any agent, connects to ``/device`` and keeps its token in its own
  config file. Once it is online the app remembers ``local_agent.enabled`` (app settings store) and marks the
  device ``info.this_pc`` (only the server sets that marker).
* **Autostart / shutdown** - while enabled, every server start runs it again (no code: it is paired) and the server
  stops it on shutdown; ``--parent-pid`` makes it exit by itself if the server dies without a shutdown.
* **Policy** - nothing changes: the agent's own ``policy.json`` (power, Claude Code and stopping processes off by
  default) and every approval of app/services/devices.py apply exactly as for any other device.
* **Stop / Unpair** - Devices page (This PC card). Stop also turns autostart off; Unpair deletes the device (its
  token stops working) and the token in the config file.

The child gets the server's environment without the app's own settings and secrets (:func:`child_env`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import BASE_DIR, env, get_settings
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.devices import Device
from app.services import devices as svc
from app.services.activity import log_activity
from app.services.approvals import approval_executor, create_approval
from app.services.notifications import audit
from app.services.realtime import sync
from app.services.settings_store import get_setting, set_setting

logger = logging.getLogger(__name__)

__all__ = ["LOCAL_AGENT_APPROVAL", "LOCAL_AGENT_SETTING", "local_agent_argv", "local_agent_status",
           "pair_this_pc", "request_local_agent", "start_this_pc", "stop_this_pc", "unpair_this_pc"]

LOCAL_AGENT_SETTING = "local_agent"  # {"enabled": bool, "device_id": int | None, "name": str, "paired_at": iso}
LOCAL_AGENT_APPROVAL = "device.local_agent"
ONLINE_TIMEOUT_S = 45.0
STOP_WAIT_S = 6.0
LOG_MAX_BYTES = 2 * 1024 * 1024
#: The app's own settings and anything that looks like a secret never reach the agent (it needs none of them).
_SECRET_ENV = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ENCRYPTION|DATABASE_URL|CONTROL_KEY|CREDENTIAL|"
                         r"PRIVATE|_KEY$", re.I)


@dataclass
class _State:
    proc: subprocess.Popen | None = None
    adopted: int | None = None  # pid of an agent a previous server run started (found through the pid file)
    state: str = "off"  # off | starting | running | stopped | error
    error: str | None = None
    since: float = 0.0


_STATE = _State()
_LOCKS: dict[int, asyncio.Lock] = {}


def _lock() -> asyncio.Lock:
    """One pairing / start / stop at a time (per event loop: tests run several loops)."""
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(id(loop))
    if lock is None:
        _LOCKS.clear()
        lock = _LOCKS[id(loop)] = asyncio.Lock()
    return lock


# =============================================================================== paths, names, argv
def folder() -> Path:
    return get_settings().DATA_DIR / "local-agent"


def config_path() -> Path:
    return folder() / "config.json"


def policy_path() -> Path:
    return folder() / "policy.json"


def log_path() -> Path:
    return folder() / "agent.log"


def pid_path() -> Path:
    return folder() / "agent.pid"


def agent_script() -> Path:
    return BASE_DIR / "agent" / "elvin_agent.py"


def python_exe() -> str:
    """The app's own venv (it has every package the agent imports), else the interpreter running the server."""
    venv = BASE_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(venv) if venv.is_file() else sys.executable


def device_name() -> str:
    """``<hostname> (this PC)`` - a valid device name (letters, digits, spaces and . - ( ) _ only)."""
    host = re.sub(r"[^\w .\-]+", "-", socket.gethostname() or "This computer").strip(" .-")[:60] or "Computer"
    return f"{host} (this PC)"


def server_url() -> str:
    """Where the agent reaches this server: ``LOCAL_AGENT_SERVER_URL`` if set, else loopback on PORT (the host the
    server listens on when it is one specific address)."""
    configured = str(env("LOCAL_AGENT_SERVER_URL", "", str) or "").strip().rstrip("/")
    if configured:
        return configured
    s = get_settings()
    host = str(s.HOST or "").strip()
    # a server listening on every interface (or loopback) is reached on loopback - a comparison, not a bind
    if host in ("", "0.0.0.0", "::", "[::]", "localhost") or svc._is_loopback(host):  # noqa: S104, SLF001
        host = "127.0.0.1"
    host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{'https' if s.tls_enabled else 'http'}://{host}:{s.PORT}"


def local_agent_argv(code: str | None = None) -> list[str]:
    """The agent's command line: fixed arguments only (the code and the name are validated by the pairing
    service). ``-I``: no user site-packages, no environment PYTHON* variables, the script folder not on sys.path;
    ``-u -X utf8``: its log file is written at once and in UTF-8."""
    argv = [python_exe(), "-I", "-u", "-X", "utf8", str(agent_script()), "--server", server_url()]
    if code:
        argv += ["--pair", code, "--name", device_name()]
    return [*argv, "--config", str(config_path()), "--policy", str(policy_path()), "--parent-pid", str(os.getpid())]


def child_env() -> dict[str, str]:
    """The server's environment minus the app's settings (.env) and anything that looks like a secret."""
    from app.core.config import Settings

    drop = {name.upper() for name in Settings.model_fields} | {"ENV_FILE"}
    return {k: v for k, v in os.environ.items() if k.upper() not in drop and not _SECRET_ENV.search(k)}


def _spawn(argv: list[str], *, env: dict[str, str], cwd: Path, log_file: Path) -> subprocess.Popen:
    """Start the agent (test seam). No console window, output to its log file, never a shell."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with open(log_file, "ab") as log:  # the child keeps its own handle
        return subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=log,  # noqa: S603
                                stderr=subprocess.STDOUT, creationflags=flags, start_new_session=os.name != "nt")


# =============================================================================== settings + device
async def _setting() -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        value = await get_setting(db, LOCAL_AGENT_SETTING, {})
        await db.commit()
    return dict(value) if isinstance(value, dict) else {}


async def _write(fn: Any) -> Any:
    """Run ``fn(db)`` (it commits) in a fresh session, again when SQLite answers "database is locked" while the
    agent's own connection writes (app/services/devices.py ``_with_retry``; PostgreSQL never needs it)."""
    return await svc._with_retry(fn, attempts=12)  # noqa: SLF001 - the device service's own write helper


async def _save_setting(value: dict[str, Any] | None) -> None:
    async def write(db: Any) -> None:
        await set_setting(db, LOCAL_AGENT_SETTING, value)
        await db.commit()

    await _write(write)


async def _device(setting: dict[str, Any] | None = None) -> Device | None:
    """The This PC device: the one recorded in the setting, else one carrying the server's ``this_pc`` marker."""
    setting = setting if setting is not None else await _setting()
    async with get_sessionmaker()() as db:
        device = await db.get(Device, int(setting["device_id"])) if str(setting.get("device_id") or "").isdigit() \
            else None
        if device is None:
            rows = (await db.execute(select(Device).where(Device.kind == "agent"))).scalars().all()
            device = next((d for d in rows if svc.is_this_pc(d)), None)
        await db.commit()
    return device


def _config() -> dict[str, Any]:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _forget_token() -> None:
    """Drop the device token from the agent's config file (the device was removed, or is being unpaired)."""
    data = _config()
    if "token" not in data:
        return
    data.pop("token", None)
    data.pop("device_id", None)
    with contextlib.suppress(OSError):
        tmp = config_path().with_name("config.json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, config_path())


async def _mark_this_pc(device_id: int) -> None:
    async def write(db: Any) -> dict[str, Any] | None:
        row = await db.get(Device, device_id)
        if row is None or svc.is_this_pc(row):
            await db.commit()
            return None
        row.info = {**dict(row.info or {}), "this_pc": True}
        await db.commit()
        return svc.device_dict(row)

    data = await _write(write)
    if data is not None:
        await sync(None, "device", "update", device_id, data)


async def _remove_device(device_id: int) -> str | None:
    return await _write(lambda db: svc.remove_device(db, device_id))


# =============================================================================== the child process
def _alive() -> bool:
    if _STATE.proc is not None:
        return _STATE.proc.poll() is None
    if _STATE.adopted:
        return _agent_process(_STATE.adopted) is not None
    return False


def _pid() -> int | None:
    if _STATE.proc is not None and _STATE.proc.poll() is None:
        return _STATE.proc.pid
    return _STATE.adopted if _STATE.adopted and _alive() else None


def _agent_process(pid: int) -> Any:
    """``psutil.Process(pid)`` when it is THIS app's local agent (its command line names elvin_agent.py and our
    config file), else None - so a pid file never makes the server touch an unrelated process."""
    try:
        import psutil

        proc = psutil.Process(pid)
        cmd = " ".join(proc.cmdline()).replace("\\", "/").lower()
    except Exception:  # noqa: BLE001 - gone, not ours, access denied, psutil missing
        return None
    wanted = str(config_path()).replace("\\", "/").lower()
    return proc if "elvin_agent.py" in cmd and wanted in cmd else None


def _rotate_log() -> None:
    with contextlib.suppress(OSError):
        if log_path().stat().st_size > LOG_MAX_BYTES:
            os.replace(log_path(), log_path().with_name("agent.log.1"))


def log_tail(lines: int = 12) -> str:
    try:
        with open(log_path(), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 8192))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def _launch(code: str | None) -> subprocess.Popen | None:
    """Start the agent. An agent from the pid file is left running (adopted) when another live process of this
    server started it (several workers), and stopped when its server is gone. Returns None when adopted."""
    folder().mkdir(parents=True, exist_ok=True)
    other = None
    with contextlib.suppress(OSError, ValueError):
        other = _agent_process(int(pid_path().read_text(encoding="ascii").strip()))
    if other is not None:
        try:
            import psutil

            parent_alive = other.ppid() != os.getpid() and psutil.pid_exists(other.ppid())
        except Exception:  # noqa: BLE001 - cannot tell: treat it as left over
            parent_alive = False
        if parent_alive and code is None:
            _STATE.proc, _STATE.adopted, _STATE.since = None, other.pid, time.monotonic()
            return None
        with contextlib.suppress(Exception):  # left over from a server run that died
            other.terminate()
            other.wait(STOP_WAIT_S)
    _rotate_log()
    proc = _spawn(local_agent_argv(code), env=child_env(), cwd=folder(), log_file=log_path())
    _STATE.proc, _STATE.adopted, _STATE.since = proc, None, time.monotonic()
    with contextlib.suppress(OSError):
        pid_path().write_text(str(proc.pid), encoding="ascii")
    return proc


async def _wait_online(proc: subprocess.Popen | None, timeout: float, *, device_id: int | None = None,
                       name: str | None = None, since: float | None = None) -> tuple[int | None, str | None]:
    """Until the agent is connected: ``(device id, None)``, or ``(None, why)`` when it exited or timed out. The
    device id comes from the agent's config file (written right after pairing), else the new device row."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = proc.poll() if proc is not None else (None if _alive() else -1)
        if code is not None:
            tail = log_tail(6)
            return None, f"the agent exited (code {code})" + (f": {tail[-600:]}" if tail else "")
        found = device_id or _config().get("device_id")
        if not isinstance(found, int) and name:
            found = await _new_device_id(name, since)
        if isinstance(found, int):
            if svc.online_sids(found):
                return found, None
            async with get_sessionmaker()() as db:
                row = await db.get(Device, found)
                online = row is not None and svc.device_online(row)
                await db.commit()
            if online:  # connected to another worker process of this server
                return found, None
        await asyncio.sleep(0.25)
    tail = log_tail(4)
    return None, f"the agent did not come online within {int(timeout)} s" + (
        f" (last log lines: {tail[-500:]})" if tail else "")


async def _new_device_id(name: str, since: float | None) -> int | None:
    async with get_sessionmaker()() as db:
        row = (await db.execute(select(Device).where(Device.name == name, Device.kind == "agent")
                                .order_by(Device.id.desc()).limit(1))).scalars().first()
        await db.commit()
    if row is None:
        return None
    created = row.created_at
    if since is None or created is None:
        return row.id
    created = created if created.tzinfo else created.replace(tzinfo=UTC)  # SQLite returns naive UTC
    return row.id if created.timestamp() >= since - 5 else None


def _agent_children(pid: int) -> list[Any]:
    """The agent's own child processes that are agents too (a venv's python.exe can be a launcher stub that runs
    the real interpreter as its child) - checked like the pid file, so nothing else is ever touched."""
    try:
        import psutil

        children = psutil.Process(pid).children(recursive=True)
    except Exception:  # noqa: BLE001 - gone already, or psutil missing
        return []
    return [child for child in children if _agent_process(child.pid) is not None]


async def _terminate() -> bool:
    """Stop the agent this server started (or adopted from its pid file), its own agent child included. Never
    touches another process."""
    proc, adopted = _STATE.proc, _STATE.adopted
    _STATE.proc, _STATE.adopted = None, None
    stopped = False
    pid = proc.pid if proc is not None else adopted
    children = _agent_children(pid) if pid else []
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            await asyncio.to_thread(proc.wait, STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
        stopped = True
    elif adopted:
        agent = _agent_process(adopted)
        if agent is not None:
            with contextlib.suppress(Exception):
                agent.terminate()
                await asyncio.to_thread(agent.wait, STOP_WAIT_S)
            stopped = True
    for child in children:  # normally gone with its launcher already
        with contextlib.suppress(Exception):
            child.kill()
    with contextlib.suppress(OSError):
        pid_path().unlink(missing_ok=True)
    if stopped:
        await _wait_offline(3.0)
    return stopped


async def _wait_offline(timeout: float) -> None:
    """The server notices the closed socket a moment after the process died: wait for it (status stays honest)."""
    device_id = _config().get("device_id")
    if not isinstance(device_id, int):
        return
    for _ in range(max(1, int(timeout / 0.1))):  # polled: the disconnect is handled by the Socket.IO layer
        if not svc.online_sids(device_id):
            return
        await asyncio.sleep(0.1)


# =============================================================================== status + actions
def _supported() -> tuple[bool, str]:
    if not agent_script().is_file():
        return False, "agent/elvin_agent.py is missing"
    if get_settings().tls_enabled and not env("LOCAL_AGENT_SERVER_URL", "", str):
        return False, ("the app runs on https (TLS): set LOCAL_AGENT_SERVER_URL to an address whose certificate this "
                       "PC trusts")
    return True, ""


async def local_agent_status() -> dict[str, Any]:
    setting = await _setting()
    device = await _device(setting)
    running = _alive()
    online = bool(device is not None and svc.device_online(device))
    if _STATE.state == "starting":
        state = "starting"
    elif device is None:
        state = "error" if _STATE.state == "error" else "not_paired"
    elif online:
        state = "online"
    elif running:
        state = "connecting"
    elif device.blocked:
        state = "blocked"
    else:
        state = "error" if _STATE.state == "error" else "stopped"
    ok, why = _supported()
    return {"state": state, "enabled": bool(setting.get("enabled")), "paired": device is not None,
            "running": running, "online": online, "pid": _pid(), "error": _STATE.error,
            "device": svc.device_dict(device) if device is not None else None, "name": device_name(),
            "hostname": socket.gethostname(), "server": server_url(), "policy_path": str(policy_path()),
            "supported": ok, "unsupported_reason": why or None}


async def _broadcast() -> dict[str, Any]:
    data = await local_agent_status()
    await sync(None, "local_agent", "update", None, data)
    return data


def _failed(message: str) -> dict[str, Any]:
    _STATE.state, _STATE.error = "error", message[:800]
    return {"ok": False, "error": message[:800]}


async def pair_this_pc(*, by: str = "user", timeout: float = ONLINE_TIMEOUT_S) -> dict[str, Any]:
    """Pair this PC (or just start it when it is paired already) and wait until it is online. Callers have the
    user's consent: the Devices page button or an approved ``device.local_agent`` approval."""
    ok, why = _supported()
    if not ok:
        return _failed(f"This PC cannot run Elvin's agent: {why}.")
    async with _lock():
        setting = await _setting()
        device = await _device(setting)
        if device is not None and _config().get("token"):
            result = await _start_locked(setting, device, timeout=timeout)
            await _broadcast()
            return result
        if device is not None:  # the device row exists but its token is gone: pair it from scratch
            await _remove_device(device.id)
        _forget_token()
        name = device_name()
        try:
            async with get_sessionmaker()() as db:
                pairing, code = await svc.create_pairing(db, name, "agent")
        except HTTPException as exc:  # device limit (LimitExceeded), too many open codes (DeviceError) ...
            result = _failed(f"Could not create a pairing code for this PC: {exc.detail}")
            await _broadcast()
            return result
        _STATE.state, _STATE.error = "starting", None
        await _broadcast()
        await log_activity("Pairing this PC: starting Elvin's own device agent (no window)…", level="step",
                           source="devices")
        started = time.time()
        try:
            proc = _launch(code)
        except OSError as exc:
            result = _failed(f"Could not start the agent: {exc}")
            await _broadcast()
            return result
        try:
            device_id, error = await _wait_online(proc, timeout, name=name, since=started)
            if device_id is not None:
                await _mark_this_pc(device_id)
                await _save_setting({"enabled": True, "device_id": device_id, "name": name,
                                     "paired_at": datetime.now(UTC).isoformat()})
        except Exception as exc:  # the database refused a write ...: never leave a half-paired agent running
            logger.exception("pairing this PC failed")
            device_id, error = None, f"{type(exc).__name__}: {exc}"[:300]
        if device_id is None:
            await _abandon_pairing(pairing.id, name, started)
            result = _failed(f"Pairing this PC failed: {error}")
            await _broadcast()
            return result
        _STATE.state, _STATE.error = "running", None
        await audit("device.local_agent", name, {"device_id": device_id, "by": by[:40]}, actor=by[:32])
        await log_activity(f"This PC is paired and online as {name}", level="ok", source="devices")
        await _broadcast()
        return {"ok": True, "device_id": device_id, "name": name, "paired": True,
                "message": f"This PC is paired: {name} is online."}


async def _abandon_pairing(pairing_id: int, name: str, started: float) -> None:
    """A pairing that did not complete: the agent stops, the code is cancelled, a device it may have created and the
    token in its config file are removed - nothing half-paired stays behind."""
    await _terminate()
    orphan = _config().get("device_id")
    with contextlib.suppress(Exception):
        orphan = orphan if isinstance(orphan, int) else await _new_device_id(name, started)
    with contextlib.suppress(Exception):
        await _write(lambda db: svc.cancel_pairing(db, pairing_id))  # an unused code must not stay valid
    if isinstance(orphan, int):
        with contextlib.suppress(Exception):
            await _remove_device(orphan)
    _forget_token()
    with contextlib.suppress(Exception):  # this path runs only when nothing usable was paired before
        await _save_setting({"enabled": False, "device_id": None})


async def start_this_pc(*, timeout: float = 30.0) -> dict[str, Any]:
    """Start the paired agent again (Devices page, autostart, or a tool when it crashed while enabled)."""
    ok, why = _supported()
    if not ok:
        return _failed(f"This PC cannot run Elvin's agent: {why}.")
    async with _lock():
        setting = await _setting()
        device = await _device(setting)
        if device is None or not _config().get("token"):
            return {"ok": False, "error": "This PC is not paired yet - pair it first.", "needs_pairing": True}
        result = await _start_locked(setting, device, timeout=timeout)
    await _broadcast()
    return result


async def _start_locked(setting: dict[str, Any], device: Device, *, timeout: float) -> dict[str, Any]:
    if device.blocked:
        return _failed(f"{device.name} is blocked - unblock it on the Devices page first.")
    if not _alive():
        try:
            _launch(None)
        except OSError as exc:
            return _failed(f"Could not start the agent: {exc}")
    _STATE.state, _STATE.error = "starting", None
    try:
        device_id, error = await _wait_online(_STATE.proc, timeout, device_id=device.id)
        if device_id is not None and (not setting.get("enabled") or setting.get("device_id") != device.id):
            await _save_setting({**setting, "enabled": True, "device_id": device.id, "name": device.name})
    except Exception as exc:  # the database refused a write ...: stop it rather than run it unrecorded
        logger.exception("starting this PC's agent failed")
        device_id, error = None, f"{type(exc).__name__}: {exc}"[:300]
    if device_id is None:
        await _terminate()
        return _failed(f"This PC's agent did not start: {error}")
    _STATE.state, _STATE.error = "running", None
    await log_activity(f"This PC's agent is running ({device.name})", level="ok", source="devices")
    return {"ok": True, "device_id": device.id, "name": device.name, "message": f"{device.name} is running."}


async def stop_this_pc(*, disable: bool = True) -> dict[str, Any]:
    """Stop the agent. ``disable``: also no autostart until the user starts it again (Devices page)."""
    async with _lock():
        stopped = await _terminate()
        _STATE.state, _STATE.error = "stopped", None
        if disable:
            setting = await _setting()
            if setting.get("enabled"):
                await _save_setting({**setting, "enabled": False})
    if stopped:
        await log_activity("This PC's agent was stopped", level="warn", source="devices")
    await _broadcast()
    return {"ok": True, "stopped": stopped}


async def unpair_this_pc(*, by: str = "user") -> dict[str, Any]:
    """Stop the agent, delete the device (its token stops working) and forget the token in its config file."""
    async with _lock():
        await _terminate()
        device = await _device()
        name = None
        if device is not None:
            name = await _remove_device(device.id)
            await sync(None, "device", "delete", device.id)
        _forget_token()
        await _save_setting({"enabled": False, "device_id": None})
        _STATE.state, _STATE.error = "off", None
    if name:
        await audit("device.remove", name, {"device_id": device.id, "this_pc": True, "by": by[:40]}, actor=by[:32])
        await log_activity(f"This PC ({name}) was unpaired", level="warn", source="devices")
    await _broadcast()
    return {"ok": True, "unpaired": bool(name)}


async def forget_removed_device(device_id: int) -> None:
    """The This PC device was removed on the Devices page: stop its agent, clear the setting (no autostart)."""
    setting = await _setting()
    if setting.get("device_id") != device_id:
        return
    async with _lock():
        await _terminate()
        _forget_token()
        await _save_setting({"enabled": False, "device_id": None})
        _STATE.state, _STATE.error = "off", None
    await _broadcast()


async def ensure_running(timeout: float = 25.0) -> bool:
    """A tool needs This PC while it is enabled but its process is gone (crash): start it again. A user who
    stopped it (not enabled) decides on the Devices page."""
    setting = await _setting()
    if not setting.get("enabled") or _alive():
        return False
    result = await start_this_pc(timeout=timeout)
    return bool(result.get("ok"))


# =============================================================================== approval (tools)
async def request_local_agent(ctx: Any, *, then: dict[str, Any] | None = None, reason: str = "") -> dict[str, Any]:
    """The pairing (or start) offer a device tool returns when "this device" is this PC without a running agent:
    an approval card - never pairing by itself. ``then`` = the tool call to run once the agent is online."""
    status = await local_agent_status()
    if not status["supported"]:
        return {"ok": False, "done": False, "retryable": False,
                "error": f"This PC cannot run Elvin's agent: {status['unsupported_reason']}."}
    op = "start" if status["paired"] else "pair"
    if op == "start" and status["device"] and status["device"]["blocked"]:
        return {"ok": False, "done": False, "retryable": False,
                "error": f"{status['name']} is blocked - unblock it on the Devices page first."}
    chat_id = getattr(ctx, "chat_id", None)
    user_id = getattr(ctx, "user_id", None)
    existing = await _pending_request(chat_id)
    host = socket.gethostname()
    what = _describe_then(then)
    if existing is not None:  # the card already shown: it runs what it was asked for first
        appr = existing
        what = _describe_then((existing.payload or {}).get("then"))
    else:
        title = ("Pair this PC so Elvin can control it" if op == "pair" else
                 "Start Elvin's agent on this PC so it can control it")
        summary = (
            f"{reason + ' ' if reason else ''}Elvin Ace will {'pair and ' if op == 'pair' else ''}start its own device "
            f"agent on **{host}**, the PC it runs on - in the background, without a window - so it can work on this "
            "PC like on any paired device."
            + (f"\n\nOnce it is online it will: **{what}**." if what else "")
            + "\n\nThe agent's own policy applies: power actions, Claude Code and stopping processes stay off, "
            "terminals and command boxes are refused, and every approval rule for devices still applies. Stop or "
            "unpair it any time on the Devices page (This PC).")
        payload = {"op": op, "then": then if isinstance(then, dict) else None, "chat_id": chat_id,
                   "user_id": user_id, "requested_by": "ai"}
        appr = await create_approval(LOCAL_AGENT_APPROVAL, title, summary, payload=payload,
                                     preview={"items": [f"Device: {device_name()}", f"Agent: {agent_script().name} "
                                                        "(this app's own copy)", f"Policy file: {policy_path()}",
                                                        *([f"Then: {what}"] if what else [])]},
                                     risk="high", job_id=None, chat_id=chat_id, skill=getattr(ctx, "skill", None),
                                     user_id=user_id, ttl_s=svc.APPROVAL_WAIT_S)
    with contextlib.suppress(Exception):
        await ctx.say(f"Waiting for your approval: {appr.title}")
    where = ("is not paired yet - no Elvin agent runs there" if op == "pair" else
             "is offline - Elvin's agent there was stopped")
    message = (f"This PC ({host}) {where}. Asked for your approval (“{appr.title}”) - nothing has been done yet."
               + (f" Once it is online it will: {what}." if what else ""))
    return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": appr.id, "device": device_name(),
            "message": message, "summary": message}


async def _pending_request(chat_id: int | None) -> Approval | None:
    """An undecided offer for the same chat (asking twice must not stack cards)."""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as db:
        stmt = select(Approval).where(Approval.kind == LOCAL_AGENT_APPROVAL, Approval.status == "pending")
        rows = (await db.execute(stmt.order_by(Approval.id.desc()).limit(10))).scalars().all()
        await db.commit()
    for row in rows:
        expires = row.expires_at if row.expires_at is None or row.expires_at.tzinfo else \
            row.expires_at.replace(tzinfo=UTC)
        if row.chat_id == chat_id and (expires is None or expires > now):
            return row
    return None


def _describe_then(then: dict[str, Any] | None) -> str:
    if not isinstance(then, dict) or not then.get("tool"):
        return ""
    args = then.get("args") if isinstance(then.get("args"), dict) else {}
    tool = str(then["tool"])
    if tool == "device.network_info":
        return "show this PC's network configuration (ipconfig /all, read-only)"
    if tool == "device.launch_app":
        return f"launch {' '.join([str(args.get('app') or ''), *(args.get('args') or [])]).strip()[:80]}"
    if tool == "device.open_url":
        return f"open {str(args.get('url') or '')[:120]}"
    if tool == "device.type":
        return "type hidden text" if args.get("secret") else f"type “{str(args.get('text') or '')[:80]}”"
    if tool == "device.click_text":
        return f"click “{str(args.get('text') or '')[:60]}” on the screen"
    shown = {k: v for k, v in args.items() if k != "device"}
    return f"run {tool} {json.dumps(shown, ensure_ascii=False, default=str)[:160]}".strip()


@approval_executor(LOCAL_AGENT_APPROVAL)
async def _execute_local_agent(db: Any, appr: Approval) -> dict[str, Any]:
    """Approved: pair / start in the background (the approval request returns at once); the outcome is written to
    the approval and posted in the chat, followed by the result of the request that needed this PC."""
    from app.services.bg import spawn

    spawn(_after_approval(appr.id, dict(appr.payload or {}), appr.chat_id), "local-agent-pair")
    return {"ok": True, "status": "starting",
            "message": "Starting Elvin's own agent on this PC - the result appears in the chat in a few seconds."}


async def _after_approval(approval_id: int, payload: dict[str, Any], chat_id: int | None) -> None:
    try:
        result = await pair_this_pc(by="approval")
    except Exception as exc:  # the outcome is always reported (approval + chat), whatever went wrong
        logger.exception("pairing this PC after approval %s failed", approval_id)
        result = _failed(f"Pairing this PC failed: {type(exc).__name__}: {exc}"[:300])
    then = payload.get("then") if isinstance(payload.get("then"), dict) else None
    outcome: dict[str, Any] | None = None
    if result.get("ok") and then and isinstance(then.get("tool"), str):
        outcome = await _run_then(then, chat_id, payload.get("user_id"), result.get("device_id"))
    async with get_sessionmaker()() as db:
        row = await db.get(Approval, approval_id)
        if row is not None:
            row.status = "executed" if result.get("ok") else "failed"
            row.result = {k: v for k, v in result.items() if k in ("ok", "error", "message", "device_id", "name")}
            await db.commit()
            await sync(None, "approval", "update", approval_id, {"id": approval_id, "status": row.status})
    if chat_id:
        await _post_chat(chat_id, approval_id, _report(result, then, outcome))


async def _run_then(then: dict[str, Any], chat_id: int | None, user_id: Any, device_id: Any) -> dict[str, Any]:
    """The request that needed this PC, now on the paired agent - every approval rule applies as usual."""
    from app.skills.tools import ToolContext, ToolError, call

    args = dict(then.get("args") or {})
    if isinstance(device_id, int) and (args.get("device") in (None, "") or svc.is_self_ref(args.get("device"))):
        args["device"] = device_id  # "this device" = the agent that was just paired
    ctx = ToolContext(chat_id=chat_id, user_id=user_id if isinstance(user_id, int) else None,
                      extra={"local_agent_followup": True})
    try:
        return await call(str(then["tool"]), ctx, args)
    except ToolError as exc:
        return {"ok": False, "error": str(exc)[:500]}
    except Exception as exc:  # the follow-up must never break the approval
        logger.exception("local agent follow-up %s failed", then.get("tool"))
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}


def _report(result: dict[str, Any], then: dict[str, Any] | None, outcome: dict[str, Any] | None) -> str:
    if not result.get("ok"):
        return (f"❌ **Could not set up Elvin's agent on this PC:** {result.get('error') or 'unknown error'}\n\n"
                "Nothing else was done.")
    lines = [f"✅ **This PC is ready:** {result.get('name') or device_name()} is online. Its own policy applies "
             "(power, Claude Code and stopping processes stay off); stop or unpair it on the Devices page."]
    if outcome is None:
        return "\n".join(lines)
    if outcome.get("status") == "awaiting_approval":
        lines.append(f"\n⏳ {outcome.get('message') or 'The next step waits for your approval.'}")
    elif outcome.get("ok") and outcome.get("action") == "network_info":
        lines.append(f"\n**Network configuration of {outcome.get('device')}**\n\n{outcome.get('summary') or ''}")
        text = str(outcome.get("text") or "").strip()
        if text:
            shown = text if len(text) <= 6000 else text[:6000].rsplit("\n", 1)[0] + "\n… (truncated)"
            lines.append(f"\n```text\n{shown.replace('```', '`‵`')}\n```")
    elif outcome.get("ok"):
        lines.append(f"\n✅ {outcome.get('summary') or outcome.get('message') or 'Done.'}")
    else:
        lines.append(f"\n❌ {_describe_then(then) or 'The requested action'} failed: {outcome.get('error')}")
    return "\n".join(lines)


async def _post_chat(chat_id: int, approval_id: int, text: str) -> None:
    from app.models.chat import Chat
    from app.services import chat_service

    try:
        async with get_sessionmaker()() as db:
            chat = await db.get(Chat, chat_id)
            if chat is None:
                return
            msg = await chat_service.add_message(db, chat, "assistant", text, status="done",
                                                 meta={"approval_id": approval_id, "local_agent": True})
            await db.commit()
            data, chat_data = chat_service.message_dict(msg), chat_service.chat_dict(chat)
        await sync(None, "message", "create", data["id"], data)
        await sync(None, "chat", "update", chat_id, chat_data)
    except Exception:  # a full chat must not break the approval
        logger.warning("could not post the This PC result in chat %s", chat_id, exc_info=True)


# =============================================================================== startup / shutdown
async def autostart(delay: float = 3.0) -> dict[str, Any] | None:
    """Server start: run the agent again when the user enabled it (it is paired: no code, no approval needed).
    ``delay``: after the device upkeep marked every device offline, while the server starts listening."""
    await asyncio.sleep(delay)
    setting = await _setting()
    if not setting.get("enabled"):
        return None
    if await _device(setting) is None or not _config().get("token"):
        await _save_setting({**setting, "enabled": False})
        await log_activity("This PC's agent was not started: it is no longer paired", level="warn", source="devices")
        return {"ok": False, "error": "not paired any more"}
    result = await start_this_pc()
    if not result.get("ok"):
        logger.warning("This PC's agent did not start: %s", result.get("error"))
    return result


async def shutdown_local_agent() -> bool:
    """Server shutdown: stop the agent this server started (only that one)."""
    if _STATE.proc is None and not _STATE.adopted:
        return False
    stopped = await _terminate()
    _STATE.state = "stopped"
    return stopped


def _register_hooks() -> None:
    from app.services.startup import on_shutdown, on_startup, spawn

    @on_startup
    async def _local_agent_autostart(settings: Any) -> None:
        if not settings.is_test:  # tests never start a real agent (it would control the real desktop)
            spawn(autostart(), "local-agent-autostart")

    @on_shutdown
    async def _local_agent_shutdown() -> None:
        await shutdown_local_agent()


_register_hooks()
