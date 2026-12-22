"""Socket.IO namespace ``/device``: device agents (agent/elvin_agent.py) and the paired browser extension.

The handlers are registered on the shared server ``app.services.realtime.sio``; the logic lives in
app/services/devices.py.

Agent -> server
    connect   auth={"token", "os", "hostname", "capabilities", "info"}  - refused (with the reason) for an
              unknown/revoked token, a blocked device, a blocked IP, or (DEVICES_LAN_ONLY) a non-LAN address.
              A device token is its own credential (no browser session): blocking / unpairing the device or
              blocking its IP closes the socket at once, and ``devices.revalidate_agents`` re-checks every live
              socket each minute (blocked meanwhile, other worker processes)
    hello     {os, hostname, capabilities, info}            -> ack {"ok": true}
    heartbeat {cpu, mem, battery, uptime_s, ...}            -> ack {"ok": true, "t": ...}
    device.progress {id, message, level?}                   -> terminal + live UI ("Typing into Notepad…")
    device.result   {id, ok, status?, result?, error?}      -> DeviceCommand finished, synced to every browser
    device.log      {message, level?}                       -> terminal
    ext.result / ext.event / ext.hello / ext.*              -> browser extension, routed to the browser module
Server -> agent
    device.command {id, action, args, approved, approval_id, timeout_s, requested_by}
    device.cancel  {id}
    device.revoked {reason}                                 -> the agent stops (removed / blocked)
    ext.command    {..., request_id}                        -> browser extension
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import Any

from socketio.exceptions import ConnectionRefusedError as SocketRefused

from app.services import devices as svc
from app.services.activity import log_activity
from app.services.realtime import sio

logger = logging.getLogger(__name__)

__all__ = ["NS", "client_ip"]

NS = svc.NAMESPACE
_REFUSAL_LOG: dict[str, float] = {}
_LOG_LINES: dict[int, tuple[float, int]] = {}


def client_ip(environ: dict[str, Any]) -> str:
    """The peer address (uvicorn applies trusted proxy headers to the ASGI scope)."""
    scope = environ.get("asgi.scope") or {}
    client = scope.get("client") or ()
    return str((client[0] if client else environ.get("REMOTE_ADDR")) or "")


async def _log_refusal(ip: str, reason: str) -> None:
    key = f"{ip}|{reason}"
    now = time.monotonic()
    if now - _REFUSAL_LOG.get(key, 0.0) < 60:
        return
    _REFUSAL_LOG[key] = now
    if len(_REFUSAL_LOG) > 500:
        _REFUSAL_LOG.clear()
    await log_activity(f"Refused a device connection from {ip or '?'}: {reason}", level="warn", source="devices")


@sio.on("connect", namespace=NS)
async def device_connect(sid: str, environ: dict[str, Any], auth: Any = None) -> bool:
    ip = client_ip(environ)
    hello = auth if isinstance(auth, dict) else {}
    try:
        device = await svc.authenticate_agent(hello.get("token"), ip)
        await sio.enter_room(sid, f"device:{device.id}", namespace=NS)
        # re-checks the device row: it may have been blocked / removed while connecting
        replaced = await svc.agent_connected(sid, device, ip, {k: v for k, v in hello.items() if k != "token"})
    except svc.DeviceRefused as exc:
        await _log_refusal(ip, str(exc))
        raise SocketRefused(str(exc)) from None
    for old in replaced:  # one live connection per device: the newest wins
        with contextlib.suppress(Exception):
            await sio.emit("device.revoked", {"reason": "replaced by a newer connection"}, to=old, namespace=NS)
            await sio.disconnect(old, namespace=NS)
    return True


@sio.on("disconnect", namespace=NS)
async def device_disconnect(sid: str, *args: Any) -> None:
    await svc.agent_disconnected(sid)


@sio.on("hello", namespace=NS)
async def device_hello(sid: str, data: Any = None) -> dict[str, Any]:
    return {"ok": await svc.agent_hello(sid, data if isinstance(data, dict) else {})}


@sio.on("heartbeat", namespace=NS)
async def device_heartbeat(sid: str, data: Any = None) -> dict[str, Any]:
    return await svc.agent_heartbeat(sid, data)


@sio.on("device.result", namespace=NS)
async def device_result(sid: str, data: Any = None) -> dict[str, Any]:
    return {"ok": await svc.handle_result(sid, data)}


@sio.on("device.progress", namespace=NS)
async def device_progress(sid: str, data: Any = None) -> dict[str, Any]:
    return {"ok": await svc.handle_progress(sid, data)}


@sio.on("device.log", namespace=NS)
async def device_log(sid: str, data: Any = None) -> dict[str, Any]:
    device_id = svc.device_of_sid(sid)
    if device_id is None or not isinstance(data, dict) or not data.get("message"):
        return {"ok": False}
    now = time.monotonic()
    window, count = _LOG_LINES.get(device_id, (now, 0))
    if now - window > 10:
        window, count = now, 0
    if count >= 20:  # a chatty agent cannot flood the terminal
        return {"ok": False, "throttled": True}
    _LOG_LINES[device_id] = (window, count + 1)
    level = data.get("level") if data.get("level") in ("info", "warn", "error", "ok") else "info"
    await log_activity(f"device #{device_id}: {str(data['message'])[:300]}", level=level, source="devices")
    return {"ok": True}


async def _ext(sid: str, event: str, data: Any) -> Any:
    return await svc.route_extension_event(sid, event, data)


@sio.on("ext.result", namespace=NS)
async def ext_result(sid: str, data: Any = None) -> Any:
    return await _ext(sid, "ext.result", data)


@sio.on("ext.event", namespace=NS)
async def ext_event(sid: str, data: Any = None) -> Any:
    return await _ext(sid, "ext.event", data)


@sio.on("ext.hello", namespace=NS)
async def ext_hello(sid: str, data: Any = None) -> Any:
    if isinstance(data, dict):
        await svc.agent_hello(sid, data)
    return await _ext(sid, "ext.hello", data)


@sio.on("*", namespace=NS)
async def device_any(event: str, sid: str, data: Any = None) -> Any:
    """Other ``ext.*`` events of the extension go to the browser module; anything else is ignored."""
    if isinstance(event, str) and event.startswith("ext.") and len(event) <= 48:
        return await _ext(sid, event, data)
    return {"ok": False, "error": "unknown event"}
