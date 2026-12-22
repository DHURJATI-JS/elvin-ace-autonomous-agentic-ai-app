"""Server side of the browser extension protocol (Chrome / Edge / Brave / Firefox), over the ``/device`` namespace.

The devices module owns the ``/device`` namespace (token auth on connect, room ``device:<id>``, online state).
This module sends commands to a connected extension and awaits the answers:

    server -> extension   "ext.command"   {"id": <correlation id>, "action": <action>, "args": {...}, "t": <unix s>,
                                           "timeout": <s>}
    extension -> server   "ext.result"    {"id": <same id>, "ok": true|false, "result": {...}, "error": "..."}
    extension -> server   "ext.summarize" {"url", "title", "text", "action"?, "question"?, "language"?}
                          -> ack {"ok": true, "summary": "..."} (runs the "browser.page_ai" job)

``send_command`` refuses unknown actions, checks arguments, returns ``{"ok": False, "offline": True}`` at once when
the device has no live socket, and times out cleanly. The devices module routes every ``ext.*`` event of an
authenticated extension to :func:`handle_device_event` (``ext.result`` -> :func:`deliver_result`, which resolves the
waiting call thread/loop-safely; ``ext.summarize`` -> the page-AI job). Protocol details: ``extension/README.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from app.services.realtime import emit_device, sio

logger = logging.getLogger(__name__)

NAMESPACE = "/device"
ACTIONS: dict[str, str] = {
    "ping": "check the connection",
    "tabs.list": "list the open tabs",
    "tab.open": "open a URL in a new tab {url, active?}",
    "tab.navigate": "navigate a tab {url, tab_id?}",
    "tab.activate": "focus a tab {tab_id}",
    "tab.close": "close a tab {tab_id}",
    "page.scan": "regex + DOM scan of clickables {tab_id?, query?}",
    "page.screenshot": "JPEG of the visible tab {tab_id?, quality?}",
    "page.click": "click {element_id | x,y | text, tab_id?}",
    "page.type": "type text {text, element_id? | selector?, clear?, submit?, tab_id?}",
    "page.press": "press a key {key, tab_id?}",
    "page.scroll": "scroll {dy, dx?, tab_id?}",
    "page.read": "reader text of the page {tab_id?, max_chars?}",
    "page.summarize": "summarize the page via the app {tab_id?}",
}
MAX_TEXT = 20000
_PENDING: dict[str, tuple[int, asyncio.Future, asyncio.AbstractEventLoop]] = {}
_SCANS: dict[tuple[int, str], list[dict[str, Any]]] = {}


class ExtensionError(ValueError):
    pass


def device_room(device_id: int) -> str:
    return f"device:{int(device_id)}"


def device_online(device_id: int) -> bool:
    try:
        return any(True for _ in sio.manager.get_participants(NAMESPACE, device_room(device_id)))
    except (KeyError, ValueError, AttributeError):
        return False


def _check_url(url: Any) -> str:
    url = str(url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise ExtensionError("only http(s) URLs can be opened")
    if len(url) > 2000:
        raise ExtensionError("URL too long")
    return url


# ------------------------------------------------------------------------------------------ the app's own origin
_LOCAL_CACHE: dict[str, Any] = {"t": 0.0, "ips": set()}
APP_ORIGIN_REFUSED = ("The browser extension may not open Elvin Ace itself: the app's own pages (vault, settings, "
                      "approvals...) are never driven by browser automation. Open them yourself.")


def _local_ips() -> set[str]:
    """IP addresses of this machine (cached for a minute)."""
    if time.monotonic() - _LOCAL_CACHE["t"] < 60:
        return set(_LOCAL_CACHE["ips"])
    found: set[str] = set()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.add(str(info[4][0]).split("%", 1)[0])
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # TEST-NET: no packet is sent, only the outgoing interface is looked up
        found.add(probe.getsockname()[0])
    _LOCAL_CACHE.update(t=time.monotonic(), ips=found)
    return found


def _ip_of(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:  # browsers also accept 127.1, 2130706433, 0x7f.0.0.1 ...
            ip = ipaddress.IPv4Address(socket.inet_aton(host)) if host and host[0].isdigit() else None
        except (OSError, ValueError):
            return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_app_origin(url: str) -> bool:
    """Does ``url`` point at this Elvin Ace server? Loopback, this machine's names and IP addresses (LAN) on the
    app's PORT, the configured device server URL, and the host names the app serves (ALLOWED_HOSTS) on any port."""
    from app.core.config import env, get_settings

    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return True  # unparsable: refuse rather than guess
    host = (parts.hostname or "").lower().strip("[]").rstrip(".")
    if not host:
        return False
    port = port or (443 if parts.scheme.lower() == "https" else 80)
    settings = get_settings()
    configured = str(env("DEVICES_SERVER_URL", "", str) or "").strip()
    if configured:
        with contextlib.suppress(ValueError):
            ref = urlsplit(configured)
            ref_port = ref.port or (443 if ref.scheme.lower() == "https" else 80)
            if (ref.hostname or "").lower().rstrip(".") == host and ref_port == port:
                return True
    for allowed in settings.ALLOWED_HOSTS or []:
        name = str(allowed or "").lower().strip().rstrip(".")
        if not name or name == "*" or name in ("localhost", "127.0.0.1", "::1"):
            continue
        if name == host or (name.startswith("*.") and host.endswith(name[1:])):
            return True
    if port != int(settings.PORT):
        return False
    machine = socket.gethostname().lower()
    if host in ("localhost", machine, f"{machine}.local", str(settings.HOST or "").lower()) \
            or host.endswith(".localhost"):
        return True
    ip = _ip_of(host)
    return ip is not None and (ip.is_loopback or ip.is_unspecified or str(ip) in _local_ips())


def validate(action: str, args: dict[str, Any] | None) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ExtensionError(f"unknown extension action {action!r} (allowed: {', '.join(sorted(ACTIONS))})")
    args = dict(args or {})
    if action in ("tab.open", "tab.navigate"):
        args["url"] = _check_url(args.get("url"))
        if is_app_origin(args["url"]):
            raise ExtensionError(APP_ORIGIN_REFUSED)
    if action == "page.type":
        text = str(args.get("text", ""))
        if len(text) > MAX_TEXT:
            raise ExtensionError("text too long")
        args["text"] = text
    if action == "page.press" and not str(args.get("key", "")).strip():
        raise ExtensionError("key is required")
    for key in ("x", "y", "dx", "dy"):
        if key in args:
            args[key] = max(-100000.0, min(100000.0, float(args[key])))
    return args


async def send_command(device_id: int, action: str, args: dict[str, Any] | None = None, *,
                       timeout: float = 30.0) -> dict[str, Any]:
    """Send one command to the extension device and wait for its ``ext.result``."""
    args = validate(action, args)
    if not device_online(device_id):
        return {"ok": False, "offline": True, "error": "The browser extension is not connected (open its popup "
                                                       "and check the server URL and token)."}
    cid = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _PENDING[cid] = (int(device_id), fut, loop)
    try:
        await emit_device(int(device_id), "ext.command", {"id": cid, "request_id": cid, "action": action,
                                                          "args": args, "t": time.time(), "timeout": timeout})
        result = await asyncio.wait_for(fut, timeout=timeout)
    except TimeoutError:
        return {"ok": False, "timeout": True, "error": f"No answer from the extension within {timeout:.0f}s."}
    finally:
        _PENDING.pop(cid, None)
    if action == "page.scan" and result.get("ok") and isinstance(result.get("result"), dict):
        elements = result["result"].get("elements") or []
        _SCANS[(int(device_id), str(args.get("tab_id") or "active"))] = elements[:600]
        if len(_SCANS) > 50:
            _SCANS.pop(next(iter(_SCANS)))
    return result


def cached_element(device_id: int, tab_id: Any, element_id: int) -> dict[str, Any] | None:
    for e in _SCANS.get((int(device_id), str(tab_id or "active")), []):
        if e.get("id") == element_id:
            return e
    return None


def deliver_result(payload: Any, *, device_id: int | None = None) -> bool:
    """Resolve a pending command. Call from the ``/device`` ``ext.result`` handler (any thread/loop)."""
    if not isinstance(payload, dict):
        return False
    cid = str(payload.get("id") or payload.get("request_id") or "")
    entry = _PENDING.get(cid)
    if entry is None:
        return False
    expected, fut, loop = entry
    if device_id is not None and int(device_id) != expected:
        logger.warning("ext.result for command %s came from device %s, expected %s - ignored", cid, device_id,
                       expected)
        return False
    result: dict[str, Any] = {"ok": bool(payload.get("ok"))}
    if payload.get("error"):
        result["error"] = str(payload["error"])[:500]
    if "result" in payload:
        result["result"] = payload["result"]

    def _set() -> None:
        if not fut.done():
            fut.set_result(result)

    if loop.is_closed():
        return False
    loop.call_soon_threadsafe(_set)
    return True


async def device_of_sid(sid: str) -> int | None:
    """The device id of an authenticated /device socket (it joined ``device:<id>``), else None."""
    try:
        rooms = sio.rooms(sid, namespace=NAMESPACE)
    except (KeyError, ValueError):
        return None
    for room in rooms or []:
        if isinstance(room, str) and room.startswith("device:"):
            try:
                return int(room.split(":", 1)[1])
            except ValueError:
                continue
    return None


async def resolve_device(ref: Any) -> dict[str, Any]:
    """An extension device by id or (case-insensitive) name."""
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async with get_sessionmaker()() as db:
        stmt = select(Device).where(Device.kind == "extension", Device.blocked.is_(False))
        if isinstance(ref, int) or (isinstance(ref, str) and ref.strip().isdigit()):
            stmt = stmt.where(Device.id == int(ref))
        elif ref:
            stmt = stmt.where(func.lower(Device.name) == str(ref).strip().lower())
        device = (await db.execute(stmt.order_by(Device.id).limit(1))).scalar_one_or_none()
    if device is None:
        raise ExtensionError(f"No paired browser extension called {ref!r} (pair one on the Devices page).")
    return {"id": device.id, "name": device.name, "online": device_online(device.id)}


# ------------------------------------------------------------------------------------------ event routing
async def handle_device_event(device_id: int, event: str, data: Any) -> dict[str, Any]:
    """Entry point for ``ext.*`` events of an authenticated extension (called by the devices module's ``/device``
    namespace handlers: app/services/devices.py ``route_extension_event``). The return value is the Socket.IO ack."""
    if event == "ext.result":
        return {"ok": deliver_result(data, device_id=device_id)}
    if event == "ext.summarize":
        if not isinstance(data, dict):
            return {"ok": False, "error": "bad request"}
        return await summarize_for_device(device_id, data)
    if event == "ext.hello":
        return {"ok": True, "actions": sorted(ACTIONS)}
    if event == "ext.event":
        return {"ok": True}
    return {"ok": False, "error": f"unknown extension event {event[:40]!r}"}


async def summarize_for_device(device_id: int, data: dict[str, Any], *, wait_s: float = 180.0) -> dict[str, Any]:
    from fastapi import HTTPException

    from app.core.guards import incr_window
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services.queue import QueueFull, enqueue

    if await incr_window(f"elvin-ace:ext-sum:{device_id}", 60) > 6:
        return {"ok": False, "error": "Slow down: at most 6 page summaries per minute."}
    text = str(data.get("text") or "")[:MAX_TEXT]
    if len(text.strip()) < 20:
        return {"ok": False, "error": "This page has no readable text."}
    action = data.get("action") if data.get("action") in ("summarize", "translate", "ask") else "summarize"
    try:
        job_id = await enqueue("browser.page_ai", {"action": action, "text": text,
                                                   "title": str(data.get("title") or "")[:300],
                                                   "url": str(data.get("url") or "")[:800],
                                                   "question": str(data.get("question") or "")[:800],
                                                   "language": str(data.get("language") or "")[:40],
                                                   "source": f"extension:{device_id}"},
                               title="Summarize a page (browser extension)")
    except (QueueFull, HTTPException) as exc:
        return {"ok": False, "error": getattr(exc, "detail", str(exc))}
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        await asyncio.sleep(0.7)
        async with get_sessionmaker()() as db:
            job = await db.get(Job, job_id)
            if job is None:
                return {"ok": False, "error": "the job disappeared"}
            if job.status in ("succeeded", "failed", "cancelled", "dead"):
                if job.status != "succeeded":
                    return {"ok": False, "error": job.error or job.status, "job_id": job_id}
                return {"ok": True, "summary": (job.result or {}).get("text", ""), "job_id": job_id}
    return {"ok": False, "error": "still working - the answer will appear in the app", "job_id": job_id}
