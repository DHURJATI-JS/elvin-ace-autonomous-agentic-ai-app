"""Multi-device control: pairing, device agents, allow-listed commands, approvals, blocking, browser sessions.

How it fits together
* **Pairing** - the Devices page creates a one-time code (``XXXX-XXXX``, 10 minutes, only its SHA-256 is
  stored). The agent (``agent/elvin_agent.py``) posts it to ``POST /api/devices/pair`` from the home network and
  gets a long random device token back (only ``sha256(token)`` is stored in ``devices.token_hash``).
* **Connection** - agents and the browser extension connect to the Socket.IO namespace ``/device`` with
  ``auth={"token": ...}`` (handlers: app/services/device_namespace.py). LAN-only by default
  (``DEVICES_LAN_ONLY``), blocked devices and blocked IPs are refused, one live connection per device.
* **Commands** - :data:`ACTIONS` is the server-side allow-list (strict JSON schema per action). Every command is
  a ``DeviceCommand`` row; the agent gets ``device.command`` and answers ``device.progress`` / ``device.result``.
  Results sync to every browser instantly; progress lines go to the terminal ("Connecting to device Gaming PC…").
* **Critical boundaries** - power, Claude Code and killing processes always need an approval (power also the
  password); clicks on "Delete / Send / Post…" buttons and delete hotkeys need one too; typing shell-destructive
  text is refused outright. The AI additionally needs one for Enter and every other control key (``\\r``, Tab,
  Esc ... inside typed text), clicks that confirm a dialog (OK / Run / Yes / Allow / Install ...), raw clicks, apps
  outside :data:`AI_SAFE_APPS` (command runners like Task Manager or Explorer are high risk), keys that open a
  launcher, and locking the screen (password, like power). The agent enforces its own local policy on top and
  re-checks the AI rules for every command that was not approved (``requested_by`` / ``approved``).
* **Blocking** - block a device agent (token refused + kicked) or a browser (``BlockedClient`` with its client id
  and, by default, its IP address + sessions revoked + their sockets kicked + blocklist refreshed). Loopback and
  this PC's own addresses are never blocked. The AI can only do it through an approval (``device.block``).
* **"This device"** - aliases ("this device", "my pc", "here", "localhost" ... :func:`is_self_ref`) mean the device
  the user is chatting FROM (``meta.origin`` of the chat message, see :func:`resolve_device`): loopback or one of
  this PC's own addresses = "This PC", the agent the server runs itself (app/services/local_agent.py; not paired
  yet -> :class:`LocalAgentNeeded`, the tools offer pairing through an approval); else the paired agent at the
  origin's address; else the only online agent; else the user is asked which one. Browser sessions and tabs are
  never devices: they cannot run commands.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import difflib
import hashlib
import io
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

import jsonschema
from fastapi import HTTPException
from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import BASE_DIR, env, get_settings
from app.core.guards import _BLOCKED, incr_window, is_blocked, norm_ip
from app.core.limits import LIMITS, LimitExceeded
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.devices import BlockedClient, Device, DeviceCommand, DevicePairing
from app.models.user_session import UserSession
from app.services.activity import log_activity
from app.services.approvals import PASSWORD_KINDS, approval_executor, create_approval
from app.services.notifications import audit, notify
from app.services.realtime import emit_user, presence_list, sio, sync

logger = logging.getLogger(__name__)

__all__ = [
    "ACTIONS", "AGENT_FILES", "NAMESPACE", "ApprovalRequired", "DeviceError", "DeviceRefused", "LocalAgentNeeded",
    "agent_connected", "agent_disconnected", "agent_heartbeat", "agent_hello", "authenticate_agent", "block_client",
    "block_device", "cancel_command", "cancel_pairing", "clean_device_name", "command_dict", "create_pairing",
    "device_dict", "device_online", "dispatch_command", "execute_approved", "find_device_in_text", "find_self_phrase",
    "handle_progress", "handle_result", "is_host_ip", "is_lan_ip", "is_network_command", "is_self_ref", "lan_only",
    "list_blocked", "list_devices", "list_pairings", "list_sessions", "needs_approval", "on_extension_event",
    "pairing_commands", "pairing_dict", "redeem_pairing", "remove_device", "request_approval", "resolve_device",
    "route_extension_event", "run_command", "screenshot_path", "send_extension_command", "server_urls",
    "signout_session", "sweep_commands", "sweep_devices", "unblock_client", "unblock_device", "validate_command",
    "wait_for_result", "youtube_url_for",
]
__all__ += ["REGION_NAMES", "agent_module", "device_features", "ensure_window_args", "recipe_key_problem",
            "window_checks", "window_ok"]

NAMESPACE = "/device"
PAIRING_TTL_S = 600
#: New limit (module constant): at most this many unused, unexpired pairing codes at once.
MAX_PENDING_PAIRINGS = 5
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
TOKEN_BYTES = 48
HEARTBEAT_STALE_S = 90
OFFLINE_GRACE_S = 45
APPROVAL_WAIT_S = 900
SCREENSHOT_MAX_BYTES = 6 * 1024 * 1024
#: New limit (module constant): screenshots kept on disk (older ones are pruned by the sweeper).
SCREENSHOT_KEEP = 300
RESULT_MAX_CHARS = 200_000
#: run_console (agent 1.4+): the longest console run the app waits for (sfc / DISM take 10-40 min) and how much of
#: its output a tool result carries into the chat (the full text stays on the command: /api/devices/commands/N/output)
CONSOLE_MAX_TIMEOUT_S = env("DEVICE_CONSOLE_MAX_TIMEOUT_S", 2700, int)
CONSOLE_OUTPUT_CHARS = env("DEVICE_CONSOLE_OUTPUT_CHARS", 16000, int)
NAME_RE = re.compile(r"^[\w .()\-]{1,80}$")
INVALID_CODE = "Invalid or expired pairing code - create a new one on the Devices page."
LAN_ONLY_MSG = "LAN only: device agents must connect from your home network"
AGENT_DIR = BASE_DIR / "agent"
#: Agent files the pairing dialog offers for download (served by app/routers/devices.py).
AGENT_FILES = {"elvin_agent.py": "text/x-python; charset=utf-8", "requirements.txt": "text/plain; charset=utf-8",
               "README.md": "text/markdown; charset=utf-8", "policy.example.json": "application/json"}

_DEVICE_SIDS: dict[int, set[str]] = {}
_SID_DEVICE: dict[str, int] = {}
_SID_IP: dict[str, str] = {}  # agent / extension socket -> its IP (re-checked against the blocklist)
_WAITERS: dict[int, asyncio.Future] = {}
_PROGRESS: dict[int, Callable[[str], Awaitable[None]]] = {}
_WATCHERS: set[asyncio.Task] = set()
_LOG_BUDGET: dict[int, tuple[float, int]] = {}
_EXT_WAITERS: dict[str, asyncio.Future] = {}
_EXT_HANDLERS: list[Callable[[int, str, Any], Awaitable[Any]]] = []


# =============================================================================== errors
class DeviceError(HTTPException):
    """A refusal with an HTTP status (routes re-raise it, tools turn it into ``{"ok": False, "error": ...}``)."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)


class ApprovalRequired(DeviceError):
    """The command is allowed, but only after the user approves it (critical boundary)."""

    def __init__(self, reason: str, risk: str = "high") -> None:
        super().__init__(428, reason)
        self.reason = reason
        self.risk = risk


class LocalAgentNeeded(DeviceError):
    """ "This device" means the PC Elvin Ace runs on (or nothing is paired at all) and no agent runs there: the tools
    offer to pair it - an approval, never automatically (app/services/local_agent.py)."""

    def __init__(self, detail: str) -> None:
        super().__init__(409, detail)


class DeviceRefused(Exception):
    """Socket.IO connection refusal (the message is shown by the agent)."""


# =============================================================================== small helpers
async def _with_retry(fn: Callable[[AsyncSession], Awaitable[Any]], *, attempts: int = 6) -> Any:
    """Run ``fn(db)`` (it commits) in a fresh session. SQLite refuses a write in a transaction that read before
    another connection committed ("database is locked"): roll back and run it again. PostgreSQL never needs it."""
    for attempt in range(attempts):
        try:
            async with get_sessionmaker()() as db:
                return await fn(db)
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            await asyncio.sleep(0.02 * (attempt + 1))
    return None


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _clip(value: Any, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lan_nets() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets: list[Any] = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                          "fc00::/7")]
    for extra in env("DEVICES_LAN_NETS", [], list):
        with contextlib.suppress(ValueError):
            nets.append(ipaddress.ip_network(extra, strict=False))
    return nets


def is_lan_ip(ip: str | None) -> bool:
    """Loopback, link-local and the private ranges (+ ``DEVICES_LAN_NETS``) count as the home network."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_link_local:
        return True
    return any(addr.version == net.version and addr in net for net in _lan_nets())


def _is_loopback(ip: str | None) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip or "").split("%", 1)[0])
    except ValueError:
        return str(ip or "").lower() == "localhost"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def lan_only() -> bool:
    return bool(get_settings().DEVICES_LAN_ONLY)


def _ip_blocked(ip: str | None) -> bool:
    return is_blocked(None, ip)


def device_limit() -> int:
    configured = int(get_settings().MAX_DEVICES or LIMITS["devices_total"])
    return max(1, min(LIMITS["devices_total"], configured))


def clean_device_name(name: str | None) -> str:
    cleaned = " ".join((name or "").split())
    if not NAME_RE.fullmatch(cleaned):
        raise DeviceError(400, "Device names may only use letters, digits, spaces and . - ( ) _ (1-80 characters).")
    return cleaned


# =============================================================================== actions (server allow-list)
_BUTTON = {"enum": ["left", "right", "middle"]}
_STR = {"type": "string"}
#: Android (agent 1.6+): a phone as adb names it, a point on its screen, its wireless-debugging address:port
_SERIAL = {"type": "string", "pattern": r"^[A-Za-z0-9._:-]{1,64}$"}
_PHONE_XY = {"type": "integer", "minimum": 0, "maximum": 10000}
_PHONE_HOST = {"type": "string", "pattern": r"^(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}$"}
#: The keys a phone may be sent (agent ANDROID_KEYS); the AI presses the harmless ones without an approval
ANDROID_KEYS = ("home", "back", "recents", "volume_up", "volume_down", "mute", "wake", "sleep", "play_pause", "next",
                "previous", "enter", "delete", "tab", "escape", "search", "menu", "power", "camera")
ANDROID_SAFE_KEYS = frozenset({"home", "back", "recents", "volume_up", "volume_down", "mute", "wake", "play_pause",
                               "next", "previous"})
ANDROID_ACTIONS = ("android_devices", "android_open_url", "android_launch_app", "android_screenshot", "android_info",
                   "android_tap", "android_swipe", "android_type", "android_key", "android_pair", "android_connect")
#: A phone the heartbeat of its computer has not listed for this long is no longer counted as connected
PHONE_FRESH_S = 120
#: Named regions of a window or the screen (agent/elvin_agent.py REGIONS) - or a box [x0, y0, x1, y1] of fractions.
REGION_NAMES = ("full", "top", "bottom", "left", "right", "top-left", "top-right", "bottom-left", "bottom-right",
                "center")
#: ``expect_window``: the app / window title that must have the focus, else the agent refuses and does nothing.
_WINDOW = {"type": "string", "minLength": 1, "maxLength": 120}
_REGION = {"anyOf": [{"enum": list(REGION_NAMES)},
                     {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "number", "minimum": 0,
                                                                               "maximum": 1}}]}
#: How an element is named for find_element / click_element / set_text (agent 1.3+).
ELEMENT_TYPES = ("any", "edit", "button", "text", "document", "menuitem", "menu", "tab", "tabitem", "list", "listitem",
                 "checkbox", "combobox", "hyperlink", "group", "pane", "image", "tree", "treeitem")
_ELEMENT = {"name": {"type": "string", "minLength": 1, "maxLength": 120}, "control_type": {"enum": list(ELEMENT_TYPES)},
            "automation_id": {"type": "string", "minLength": 1, "maxLength": 120}}
#: Actions of agent 1.3 (UI Automation): never sent to an older agent (it would not know them).
ELEMENT_ACTIONS = ("find_element", "click_element", "set_text")
#: Arguments only agents that report the matching ``info.features`` understand (agent 1.2+): an older agent would
#: ignore them - and type into whatever window has the focus - so they are never sent to it.
WINDOW_ARGS = {"expect_window": "expect_window", "window": "expect_window", "region": "region", "find": "region",
               "absent": "region", "wait_s": "region"}
#: ``info.features`` entry of agent 1.5+: screenshot takes a window / region and reports the exact rectangle shown.
WINDOW_SHOT = "window_shot"


def _obj(props: dict[str, Any], required: tuple[str, ...] = (), **extra: Any) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False,
            **extra}


@dataclass(frozen=True)
class ActionSpec:
    name: str
    label: str
    schema: dict[str, Any]
    timeout_s: int
    approval: bool = False  # always needs an approval
    risk: str = "low"


ACTIONS: dict[str, ActionSpec] = {spec.name: spec for spec in (
    ActionSpec("open_url", "Open a web page", _obj({"url": {**_STR, "minLength": 4, "maxLength": 2048}}, ("url",)),
               25),
    # args: e.g. a visible console ("cmd", ["/k", "ipconfig"]); the AI always needs an approval for them
    ActionSpec("launch_app", "Launch an app", _obj({
        "app": {**_STR, "minLength": 1, "maxLength": 80},
        "args": {"type": "array", "minItems": 1, "maxItems": 8, "items": {**_STR, "minLength": 1, "maxLength": 200}}},
        ("app",)), 30),
    # expect_window / window / region (agent 1.5+): only that window, with the exact screen rectangle it shows
    ActionSpec("screenshot", "Take a screenshot", _obj({"max_width": {"type": "integer", "minimum": 320,
                                                                      "maximum": 2560},
                                                        "monitor": {"type": "integer", "minimum": 0, "maximum": 8},
                                                        "expect_window": _WINDOW, "window": _WINDOW,
                                                        "region": _REGION}), 40),
    ActionSpec("click_text", "Click text on the screen (OCR)", _obj({
        "text": {**_STR, "minLength": 1, "maxLength": 120}, "button": _BUTTON, "double": {"type": "boolean"},
        "nth": {"type": "integer", "minimum": 1, "maximum": 20}, "dry_run": {"type": "boolean"},
        "exact": {"type": "boolean"}, "expect_window": _WINDOW, "window": _WINDOW, "region": _REGION},
        ("text",)), 60),
    ActionSpec("click_xy", "Click at a position", _obj({
        # negative: a monitor left of / above the first one (the agent checks the point lies in expect_window)
        "x": {"type": "integer", "minimum": -20000, "maximum": 20000},
        "y": {"type": "integer", "minimum": -20000, "maximum": 20000}, "glide": {"type": "boolean"},
        "space": {"enum": ["screen", "screenshot"]}, "width": {"type": "integer", "minimum": 1, "maximum": 20000},
        "height": {"type": "integer", "minimum": 1, "maximum": 20000}, "button": _BUTTON,
        "double": {"type": "boolean"}, "expect_window": _WINDOW}, ("x", "y")), 20),
    ActionSpec("type_text", "Type text", _obj({
        "text": {**_STR, "minLength": 1, "maxLength": 2000}, "enter": {"type": "boolean"},
        "target": {**_STR, "minLength": 1, "maxLength": 120}, "secret": {"type": "boolean"},
        "interval": {"type": "number", "minimum": 0, "maximum": 0.2}, "expect_window": _WINDOW}, ("text",)), 90),
    ActionSpec("hotkey", "Press keys", _obj({"keys": {"type": "array", "minItems": 1, "maxItems": 4,
                                                      "items": {**_STR, "minLength": 1, "maxLength": 20}},
                                             "expect_window": _WINDOW}, ("keys",)), 20),
    # raise + focus an app's window (agent 1.2+): app name ("VS Code") or a window title; wait_s for a starting app
    ActionSpec("focus_window", "Bring a window to the front", _obj({
        "app": _WINDOW, "title": _WINDOW, "wait_s": {"type": "integer", "minimum": 0, "maximum": 30}},
        anyOf=[{"required": ["app"]}, {"required": ["title"]}]), 60),
    # read-only: the open app windows (title, process, position), topmost first (agent 1.2+)
    ActionSpec("list_windows", "List open windows", _obj({"limit": {"type": "integer", "minimum": 1,
                                                                    "maximum": 60}}), 30),
    ActionSpec("list_processes", "List processes", _obj({"sort": {"enum": ["cpu", "memory"]},
                                                         "limit": {"type": "integer", "minimum": 1,
                                                                   "maximum": 100}}), 30),
    ActionSpec("system_info", "System info", _obj({}), 30),
    # read-only: fixed argv on the device (ipconfig /all · ip addr + ip route · ifconfig + netstat -rn), no arguments
    ActionSpec("network_info", "Network info (ipconfig)", _obj({}), 40),
    ActionSpec("system_logs", "Recent logs", _obj({"lines": {"type": "integer", "minimum": 1, "maximum": 200},
                                                   "source": {"enum": ["agent", "system"]}}), 60),
    ActionSpec("ocr_screen", "Read the screen (OCR)", _obj({"limit": {"type": "integer", "minimum": 1,
                                                                      "maximum": 300},
                                                            "monitor": {"type": "integer", "minimum": 0,
                                                                        "maximum": 8},
                                                            "expect_window": _WINDOW, "window": _WINDOW,
                                                            "region": _REGION, "exact": {"type": "boolean"},
                                                            "find": {"type": "array", "minItems": 1, "maxItems": 10,
                                                                     "items": {**_STR, "minLength": 1,
                                                                               "maxLength": 120}},
                                                            # the agent reads again until found (one command)
                                                            "absent": {"type": "array", "minItems": 1,
                                                                       "maxItems": 10,
                                                                       "items": {**_STR, "minLength": 1,
                                                                                 "maxLength": 120}},
                                                            "min_score": {"type": "number", "minimum": 0,
                                                                          "maximum": 1},
                                                            "wait_s": {"type": "number", "minimum": 0,
                                                                       "maximum": 20}}), 60),
    ActionSpec("notify", "Show a notification", _obj({"title": {**_STR, "minLength": 1, "maxLength": 80},
                                                      "message": {**_STR, "minLength": 1, "maxLength": 300}},
                                                     ("title", "message")), 20),
    ActionSpec("power", "Power (shutdown / restart / sleep / lock)", _obj({
        "action": {"enum": ["shutdown", "restart", "sleep", "lock"]},
        "delay_s": {"type": "integer", "minimum": 0, "maximum": 300}}, ("action",)), 120, approval=True,
        risk="critical"),
    ActionSpec("claude_code", "Instruct Claude Code", _obj({
        "folder": {**_STR, "minLength": 1, "maxLength": 400}, "instruction": {**_STR, "minLength": 1,
                                                                              "maxLength": 4000},
        "timeout_s": {"type": "integer", "minimum": 30, "maximum": 3600}}, ("folder", "instruction")), 960,
        approval=True, risk="high"),
    # agent 1.3+: elements found by Windows UI Automation (name, placeholder, control type, automation id) and,
    # failing that, multi-scale OCR - wherever they are in the window (no fixed positions). find_element only reads.
    ActionSpec("find_element", "Find an element (UI Automation + OCR)", _obj({
        **_ELEMENT, "window": _WINDOW, "expect_window": _WINDOW, "region": _REGION, "outline": {"type": "boolean"},
        "ocr": {"type": "boolean"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        "wait_s": {"type": "number", "minimum": 0, "maximum": 20}, "min_score": {"type": "number", "minimum": 0,
                                                                                  "maximum": 1},
        "monitor": {"type": "integer", "minimum": 0, "maximum": 8}}), 60),
    ActionSpec("click_element", "Click an element (UI Automation + OCR)", _obj({
        **_ELEMENT, "nth": {"type": "integer", "minimum": 1, "maximum": 20}, "expect_window": _WINDOW,
        "window": _WINDOW, "region": _REGION, "button": _BUTTON, "double": {"type": "boolean"},
        "dry_run": {"type": "boolean"}, "min_score": {"type": "number", "minimum": 0, "maximum": 1}},
        anyOf=[{"required": ["name"]}, {"required": ["automation_id"]}]), 60),
    ActionSpec("set_text", "Put text into a field (UI Automation + OCR)", _obj({
        **_ELEMENT, "text": {**_STR, "minLength": 1, "maxLength": 2000}, "expect_window": _WINDOW,
        "region": _REGION, "enter": {"type": "boolean"}, "mode": {"enum": ["replace", "append"]},
        "secret": {"type": "boolean"}, "min_score": {"type": "number", "minimum": 0, "maximum": 1},
        "interval": {"type": "number", "minimum": 0, "maximum": 0.2}}, ("text", "expect_window")), 90),
    # agent 1.4+: ONE allow-listed console command (the agent's CONSOLE_COMMANDS: ipconfig, ping, tracert, nslookup,
    # systeminfo, getmac, whoami, netstat, sfc, chkdsk /scan, DISM ...) -> output + exit code; no shell. sfc / DISM /
    # chkdsk and every elevated run (the device's UAC prompt) always need an approval (needs_approval).
    ActionSpec("run_console", "Run a console command", _obj({
        "program": {**_STR, "minLength": 1, "maxLength": 40},
        "args": {"type": "array", "maxItems": 6, "items": {**_STR, "minLength": 1, "maxLength": 64}},
        "elevated": {"type": "boolean"}, "timeout_s": {"type": "integer", "minimum": 5, "maximum": 7200}},
        ("program",)), 120),
    # agent 1.5+: an existing document found by its name in the user's document folders, opened in its default app
    # (passive file types only: never programs, scripts, shortcuts or macro files - the agent checks)
    ActionSpec("open_document", "Open a document by name", _obj({
        "name": {**_STR, "minLength": 1, "maxLength": 160}}, ("name",)), 45),
    # Android phones connected to the agent's computer (agent 1.6+, adb): ``serial`` names one, else the only one
    ActionSpec("android_devices", "List the Android phones", _obj({}), 20),
    ActionSpec("android_open_url", "Open a web page on a phone", _obj({
        "serial": _SERIAL, "url": {**_STR, "minLength": 4, "maxLength": 2048}}, ("url",)), 30),
    ActionSpec("android_launch_app", "Open an app on a phone", _obj({
        "serial": _SERIAL, "app": {**_STR, "minLength": 1, "maxLength": 80}}, ("app",)), 40),
    ActionSpec("android_screenshot", "Take a screenshot of a phone", _obj({
        "serial": _SERIAL, "max_width": {"type": "integer", "minimum": 320, "maximum": 1600}}), 40),
    ActionSpec("android_info", "Read a phone's model, battery and screen", _obj({"serial": _SERIAL}), 30),
    ActionSpec("android_tap", "Tap on a phone's screen", _obj({
        "serial": _SERIAL, "x": _PHONE_XY, "y": _PHONE_XY}, ("x", "y")), 15),
    ActionSpec("android_swipe", "Swipe on a phone's screen", _obj({
        "serial": _SERIAL, "x1": _PHONE_XY, "y1": _PHONE_XY, "x2": _PHONE_XY, "y2": _PHONE_XY,
        "ms": {"type": "integer", "minimum": 50, "maximum": 3000}}, ("x1", "y1", "x2", "y2")), 15),
    ActionSpec("android_type", "Type on a phone", _obj({
        "serial": _SERIAL, "text": {**_STR, "minLength": 1, "maxLength": 500}}, ("text",)), 30),
    ActionSpec("android_key", "Press a key on a phone", _obj({
        "serial": _SERIAL, "key": {"enum": list(ANDROID_KEYS)}}, ("key",)), 15),
    ActionSpec("android_pair", "Pair a phone for wireless debugging", _obj({
        "host": _PHONE_HOST, "code": {**_STR, "pattern": r"^\d{6}$"}}, ("host", "code")), 40),
    ActionSpec("android_connect", "Connect a phone over Wi-Fi", _obj({"host": _PHONE_HOST}, ("host",)), 30),
    ActionSpec("kill_process", "Stop a process", _obj({
        "pid": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1}, "name": {**_STR, "minLength": 1,
                                                                                    "maxLength": 120}},
        anyOf=[{"required": ["pid"]}, {"required": ["name"]}]), 30, approval=True, risk="high"),
)}
#: Actions any paired agent may report as capabilities (the agent reports what it can really do).
KNOWN_ACTIONS = tuple(ACTIONS)
EXTENSION_CAPABILITIES = ("open_url", "screenshot", "tabs", "click", "type", "read", "scan")

_APP_RE = re.compile(r"^[\w .+()\-]{1,80}$")
_KEY_RE = re.compile(r"^(?:[a-z0-9]|f(?:[1-9]|1[0-9]|2[0-4])|ctrl|control|alt|option|shift|win|super|cmd|command|"
                     r"meta|enter|return|tab|esc|escape|space|backspace|delete|del|home|end|pageup|pagedown|up|"
                     r"down|left|right|insert|printscreen|prtsc|capslock|volumeup|volumedown|volumemute|"
                     r"playpause|nexttrack|prevtrack|[-=\[\];',./`\\])$")
_MODS = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "shift": "shift", "win": "win",
         "super": "win", "meta": "win", "cmd": "cmd", "command": "cmd"}
#: Hotkeys that open a command runner (Run dialog, admin menu, terminal): never sent.
DENIED_HOTKEYS = [{"win", "r"}, {"win", "x"}, {"alt", "f2"}, {"ctrl", "alt", "t"}, {"ctrl", "alt", "delete"},
                  {"ctrl", "alt", "del"}]
#: Hotkeys that delete / quit: need an approval.
SENSITIVE_HOTKEYS = [{"shift", "delete"}, {"shift", "del"}, {"cmd", "backspace"}, {"cmd", "delete"},
                     {"cmd", "alt", "backspace"}, {"ctrl", "shift", "delete"}, {"alt", "f4"}, {"cmd", "q"},
                     {"ctrl", "w"}, {"cmd", "w"}]
SENSITIVE_CLICK_RE = re.compile(
    r"\b(delete|remove|erase|wipe|format|uninstall|discard|trash|empty|destroy|reset|factory|"
    r"post|tweet|retweet|publish|share|send|submit|reply|comment|upload|"
    r"pay|buy|purchase|order|checkout|donate|transfer|subscribe|"
    r"block|report|unfriend|unfollow|deactivate|sign\s*out|log\s*out|shut\s*down|restart)\b", re.I)
#: Extra click targets the AI needs an approval for (the user does not): buttons that confirm a dialog - run a
#: program, install, allow access, trust a file / macro, accept terms. Mirrored in agent/elvin_agent.py.
AI_SENSITIVE_CLICK_RE = re.compile(
    r"\b(ok|okay|run|yes|allow|install|continue|accept|agree|proceed|confirm|grant|trust|enable|keep|replace|"
    r"overwrite)\b", re.I)
#: Key combinations the AI needs an approval for: they lock the screen (like device.power lock, so the password is
#: asked too) ...
AI_LOCK_HOTKEYS = [{"win", "l"}, {"ctrl", "cmd", "q"}, {"ctrl", "alt", "l"}]
#: ... or open something that runs typed commands or any program: the Start menu / Windows search, Explorer (its
#: address bar runs commands), Task Manager ("Run new task"), Spotlight, launchers like PowerToys Run.
AI_LAUNCHER_HOTKEYS = [{"win", "e"}, {"win", "s"}, {"win", "q"}, {"ctrl", "esc"}, {"ctrl", "escape"},
                       {"ctrl", "shift", "esc"}, {"ctrl", "shift", "escape"}, {"cmd", "space"}, {"alt", "space"}]
#: Apps the AI may launch on its own (normalised names, see :func:`app_key`): everyday editors, viewers, browsers,
#: media players, Office, VS Code, chat apps. Every other app needs an approval. Mirrored in agent/elvin_agent.py.
AI_SAFE_APPS = frozenset({
    "notepad", "notepad++", "wordpad", "gedit", "kate", "mousepad", "calculator", "paint", "mspaint", "paint 3d",
    "photos", "preview", "snipping tool", "chrome", "chromium", "edge", "firefox", "brave", "opera", "vivaldi",
    "safari", "spotify", "vlc", "music", "media player", "windows media player", "groove music", "movies & tv",
    "films & tv", "quicktime player", "itunes", "word", "excel", "powerpoint", "outlook", "onenote", "libreoffice",
    "libreoffice writer", "libreoffice calc", "libreoffice impress", "pages", "numbers", "keynote", "vscode",
    "teams", "slack", "discord", "zoom", "telegram", "whatsapp", "signal", "skype", "mail", "messages", "notes",
    "kindle", "steam", "clock", "calendar", "weather", "maps",
})
#: Programs that run commands or open something that does: the AI needs a high-risk approval to start them (the
#: device's own policy refuses most of them for everybody).
COMMAND_RUNNER_APPS = frozenset({
    "cmd", "command prompt", "powershell", "windows powershell", "powershell ise", "powershell_ise", "pwsh", "wt",
    "windows terminal", "terminal", "iterm", "iterm2", "bash", "sh", "zsh", "fish", "wsl", "conhost", "openconsole",
    "gnome-terminal", "konsole", "xterm", "taskmgr", "explorer", "regedit", "registry editor", "mmc", "control",
    "msiexec", "rundll32", "regsvr32", "wscript", "cscript", "mshta", "schtasks", "at", "sc", "reg", "netsh", "wmic",
    "certutil", "bitsadmin", "msbuild", "installutil", "diskpart", "format", "script editor", "automator",
    "osascript", "python", "python3", "py", "pythonw", "node", "perl", "ruby", "java", "javaw", "krunner",
})
#: Same aliases as the agent's app launcher (agent/elvin_agent.py ALIASES), so both sides judge the same app.
APP_ALIASES = {"google chrome": "chrome", "chromium": "chrome", "microsoft edge": "edge", "msedge": "edge",
               "mozilla firefox": "firefox", "brave browser": "brave", "vs code": "vscode",
               "visual studio code": "vscode", "code": "vscode", "file explorer": "explorer", "files": "explorer",
               "finder": "explorer", "text editor": "notepad", "textedit": "notepad", "calc": "calculator",
               "task manager": "taskmgr", "activity monitor": "taskmgr", "microsoft word": "word",
               "microsoft excel": "excel", "microsoft powerpoint": "powerpoint", "microsoft outlook": "outlook",
               "microsoft teams": "teams", "ms teams": "teams", "system settings": "settings",
               "control panel": "settings", "zoom.us": "zoom", "apple music": "music", "itunes": "music"}
#: Typed text that would run destructive shell commands (typing into a terminal / Run box) - refused outright.
SHELL_DANGER_RE = re.compile(
    r"\brm\s+-\w*[rf]|\brm\s+(?:-\w+\s+)*[/~*]|\b(?:rmdir|rd)\s+/s\b|\bdel\s+(?:/[a-z]\b|[a-z]:\\|\*|\.\.?\\)|"
    r"\berase\s+(?:/[a-z]\b|[a-z]:\\|\*)|\bformat\s+[a-z]:|\bmkfs(?:\.\w+)?\b|\bdd\s+if=|\bdiskpart\b|"
    r"\bremove-item\b|\bri\s+-r|\bshred\s+-|\bshutdown\s+[/-]\w|\b(?:stop|restart)-computer\b|"
    r"\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|fi|da)?sh\b|"
    r"\|\s*iex\b|\binvoke-expression\b|\biex\s*\(|-enc(?:odedcommand)?\s+[a-z0-9+/=]{16,}|\breg\s+delete\b|"
    r"\bvssadmin\s+delete\b|\bwmic\s+shadowcopy\b|\bbcdedit\b|\bcipher\s+/w\b|\bsudo\s+rm\b|"
    r"\bchmod\s+-R\s+0?777\s+/|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I)


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if any(ord(c) < 32 or c.isspace() for c in url):
        raise DeviceError(400, "The URL must not contain spaces or control characters.")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise DeviceError(400, "Invalid URL.") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise DeviceError(400, "Only http:// and https:// web pages can be opened on a device.")
    if parts.username or parts.password:
        raise DeviceError(400, "URLs with embedded credentials are refused.")
    return url


def _norm_keys(keys: list[str]) -> list[str]:
    out = []
    for key in keys:
        k = key.strip().lower()
        if not _KEY_RE.fullmatch(k):
            raise DeviceError(400, f"Unknown key: {key!r}")
        out.append(k)
    return out


def _keyset(keys: list[str]) -> set[str]:
    return {_MODS.get(k, k) for k in keys}


_KEY_NAMES = {"return": "enter", "escape": "esc", "del": "delete", "prtsc": "printscreen"}


def _keysets(keys: list[str]) -> list[set[str]]:
    """The key combination as canonical names, plus the one the agent really presses on Windows / Linux, where it
    turns cmd into ctrl (so cmd+shift+esc is checked as ctrl+shift+esc too)."""
    ks = {_KEY_NAMES.get(k, k) for k in _keyset(keys)}
    other = {"ctrl" if k == "cmd" else k for k in ks}
    return [ks] if other == ks else [ks, other]


def _combo_in(keys: list[str], rules: list[set[str]]) -> bool:
    return any({_KEY_NAMES.get(k, k) for k in rule} <= ks for ks in _keysets(keys) for rule in rules)


def recipe_key_problem(keys: list[Any]) -> str | None:
    """Why a recipe (app/services/recipes.py) may never press these keys: unknown keys, keys that open a command
    runner, lock the screen, delete or close something. Launcher-like keys are not refused here: the AI rules gate
    them at run time, so a recipe using them asks the user first."""
    try:
        norm = _norm_keys([str(k) for k in keys])
    except DeviceError as exc:
        return exc.detail
    if _combo_in(norm, DENIED_HOTKEYS):
        return f"{'+'.join(norm)} opens a command runner - never in a recipe"
    if _combo_in(norm, [*AI_LOCK_HOTKEYS, *SENSITIVE_HOTKEYS]):
        return f"{'+'.join(norm)} locks the screen, deletes or closes something - never in a recipe"
    return None


def app_key(name: str | None) -> str:
    """Normalised app name for the AI rules: lower case, single spaces, no .exe/.app/.lnk, aliases applied."""
    key = re.sub(r"\.(?:exe|app|lnk|desktop)$", "", " ".join(str(name or "").lower().split()))
    return APP_ALIASES.get(key, key)


def control_chars(text: str) -> list[str]:
    """Control characters in typed text (Enter as \\r or \\n, Tab, Esc, Backspace, form feed, line separators ...):
    the agent types each of them as a key press."""
    return sorted({ch for ch in text if unicodedata.category(ch) in ("Cc", "Zl", "Zp")})


def _visible(text: str) -> str:
    """Typed text with its control characters spelled out (\\n, \\r, \\t, \\x1b ...) for the approval dialog."""
    return "".join(ch.encode("unicode_escape").decode("ascii") if unicodedata.category(ch) in ("Cc", "Zl", "Zp")
                   else ch for ch in text)


def _command_runner(app: str) -> bool:
    key = app_key(app)
    words = key.split()
    return key in COMMAND_RUNNER_APPS or bool(words and app_key(words[0]) in COMMAND_RUNNER_APPS)


def _launch_approval(app: str, extra: list[str] | None = None) -> tuple[str, str] | None:
    shown = " ".join([app, *(extra or [])])
    if _command_runner(app):
        return (f"“{_clip(shown, 120)}” can run commands or programs (a terminal, Task Manager's “Run new task”, "
                "Explorer's address bar ...) - confirm that the AI may open it."), "high"
    if extra:
        return f"The AI wants to start “{_clip(shown, 120)}” with command-line arguments - confirm it first.", "medium"
    if app_key(app) not in AI_SAFE_APPS:
        return (f"The AI wants to launch “{_clip(app, 60)}”, which is not one of the everyday apps it may open on its "
                "own - confirm it first."), "medium"
    return None


#: "Apps" that are really console commands printing the network configuration: the AI gets their output through the
#: read-only ``network_info`` action instead (launching them would flash a console window that closes at once).
NETWORK_COMMAND_RE = re.compile(r"^(?:ipconfig|ifconfig|ip\s*config(?:uration)?|ip\s+(?:addr|address|a|route)|"
                                r"network\s+info|getmac)(?:\.exe)?(?:\s+/all)?$", re.I)


def is_network_command(app: Any) -> bool:
    """``ipconfig``, ``ifconfig``, ``ip addr`` ... - a console command, not an app (see :data:`NETWORK_COMMAND_RE`)."""
    return bool(NETWORK_COMMAND_RE.fullmatch(" ".join(str(app or "").split())))


def parse_console(command: str | list[str]) -> dict[str, Any]:
    """A console command checked against the agent's own allow-list (agent/elvin_agent.py ``parse_console``: the app
    and the device judge it alike). Raises ``ValueError(reason)`` for anything not allow-listed exactly."""
    return agent_module().parse_console(command)


def console_args(command: str | list[str], elevated: bool | None = None) -> dict[str, Any]:
    """``run_console`` arguments for a command (sfc / DISM / chkdsk always run elevated). Raises ``ValueError``."""
    parsed = parse_console(command)
    args: dict[str, Any] = {"program": parsed["program"], "args": parsed["args"]}
    if elevated or parsed["admin"]:
        args["elevated"] = True
    return args


def console_approval(args: dict[str, Any]) -> str | None:
    """Why a ``run_console`` call needs the user's approval (sfc, DISM, chkdsk or an elevated run), else None."""
    try:
        parsed = parse_console([str(args.get("program") or ""), *[str(a) for a in args.get("args") or []]])
    except ValueError:
        return None
    if parsed["maintenance"] or args.get("elevated") or parsed["admin"]:
        return (f"“{parsed['label']}” scans or repairs Windows and runs as administrator: confirm it here, then "
                "approve the Windows UAC prompt on the device.")
    return None


def validate_command(action: str, args: dict[str, Any] | None) -> tuple[ActionSpec, dict[str, Any]]:
    """Allow-list + strict schema + per-action checks. Returns the normalised arguments."""
    spec = ACTIONS.get(action or "")
    if spec is None:
        raise DeviceError(400, f"Unknown device action {action!r}. Allowed: {', '.join(ACTIONS)}.")
    args = dict(args or {})
    try:
        jsonschema.validate(args, spec.schema)
    except jsonschema.ValidationError as exc:
        raise DeviceError(400, f"Bad arguments for {action}: {exc.message}") from exc
    for key in ("expect_window", "window", "app", "title", "name", "automation_id"):
        if isinstance(args.get(key), str):
            args[key] = " ".join(args[key].split())
            if not args[key] or control_chars(args[key]):
                raise DeviceError(400, f"Invalid {key.replace('_', ' ')}.")
    region = args.get("region")
    if isinstance(region, list) and not (region[0] < region[2] and region[1] < region[3]):
        raise DeviceError(400, "A region box is [x0, y0, x1, y1] with x0 < x1 and y0 < y1 (fractions 0-1).")
    if action == "open_url":
        args["url"] = _check_url(args["url"])
    elif action == "launch_app":
        args["app"] = " ".join(args["app"].split())
        if not _APP_RE.fullmatch(args["app"]):
            raise DeviceError(400, "App names may only contain letters, digits, spaces and . + - ( ).")
        if "args" in args:
            if any(control_chars(a) for a in args["args"]):
                raise DeviceError(400, "Command-line arguments must not contain control characters.")
            if SHELL_DANGER_RE.search(" ".join(args["args"])):
                raise DeviceError(403, "Refused: the arguments look like a destructive shell command (no arbitrary "
                                       "shell on devices).")
    elif action == "hotkey":
        args["keys"] = _norm_keys(args["keys"])
        if _combo_in(args["keys"], DENIED_HOTKEYS):
            raise DeviceError(403, "That key combination opens a command runner and is never sent to devices.")
    elif action in ("type_text", "set_text"):
        if SHELL_DANGER_RE.search(args["text"]):
            raise DeviceError(403, "Refused: the text looks like a destructive shell command (no arbitrary shell "
                                   "on devices).")
        if "\x00" in args["text"]:
            raise DeviceError(400, "Invalid text.")
    elif action == "click_element" and not args.get("dry_run") and not args.get("expect_window"):
        raise DeviceError(400, "click_element needs expect_window (the app whose window must have the focus).")
    elif action == "claude_code":
        args["instruction"] = args["instruction"].strip()
        args["folder"] = args["folder"].strip()
        if not args["instruction"] or not args["folder"]:
            raise DeviceError(400, "Folder and instruction are required.")
        if "\x00" in args["folder"] or "\n" in args["folder"]:
            raise DeviceError(400, "Invalid folder.")
    elif action == "click_xy" and (args["x"] < 0 or args["y"] < 0) and not args.get("expect_window"):
        raise DeviceError(400, "Negative coordinates need expect_window (the app whose window is clicked).")
    elif action == "open_document" and re.search(r'[\\/:*?"<>|]', args["name"]):
        raise DeviceError(400, "Say the name of the document (a name, not a path).")
    elif action == "kill_process" and args.get("name") and not re.fullmatch(r"[\w .+\-]{1,120}", args["name"]):
        raise DeviceError(400, "Invalid process name.")
    elif action == "run_console":
        try:
            parsed = parse_console([args["program"], *args.get("args", [])])
        except ValueError as exc:
            raise DeviceError(403, f"Refused: {exc}.") from exc
        timeout = min(int(args.get("timeout_s") or parsed["timeout_s"]), CONSOLE_MAX_TIMEOUT_S)
        args = {"program": parsed["program"], "args": parsed["args"], "timeout_s": max(5, timeout),
                **({"elevated": True} if args.get("elevated") or parsed["admin"] else {})}
    return spec, args


def needs_approval(action: str, args: dict[str, Any], requested_by: str = "user") -> tuple[str, str] | None:
    """``(reason, risk)`` when the command may only run after the user approves it, else ``None``.

    Commands from the Devices page (``requested_by`` "user...") only need one for the critical boundaries (power,
    Claude Code, stopping processes, delete/send/post/buy clicks, delete/close keys). The AI also needs one for:
    Enter or any other control key (``\\n``, ``\\r``, Tab, Esc ... in typed text), clicks that confirm a dialog
    (OK, Run, Yes, Allow, Install ...), raw clicks, apps outside :data:`AI_SAFE_APPS` (command runners are "high"),
    apps started with command-line arguments ("cmd /k ipconfig": high), locking the screen ("critical": the
    password, like device.power lock) and keys that open a launcher, Explorer or Task Manager. The device agent
    checks the same AI rules again (agent/elvin_agent.py). ``network_info`` only reads: never an approval."""
    spec = ACTIONS[action]
    ai = not requested_by.startswith("user")
    if action == "run_console":  # sfc / DISM / chkdsk / elevated: always (the device's UAC prompt comes on top)
        reason = console_approval(args)
        return (reason, "high") if reason else None
    if spec.approval:
        reasons = {"power": "Power actions need your approval (and password).",
                   "claude_code": "Running Claude Code on a device needs your approval.",
                   "kill_process": "Stopping a process needs your approval."}
        return reasons[action], spec.risk
    if action == "click_text":
        if SENSITIVE_CLICK_RE.search(args["text"]):
            return (f"Clicking “{_clip(args['text'], 60)}” may delete, send, post or buy something - "
                    "confirm it first."), "high"
        if ai and AI_SENSITIVE_CLICK_RE.search(args["text"]):
            return (f"Clicking “{_clip(args['text'], 60)}” may confirm a dialog (run a program, install, allow "
                    "access ...) - confirm it first."), "high"
    if action == "click_element" and not args.get("dry_run"):
        name = str(args.get("name") or args.get("automation_id") or "")
        if SENSITIVE_CLICK_RE.search(name):
            return (f"Clicking “{_clip(name, 60)}” may delete, send, post or buy something - confirm it first."), "high"
        if ai and AI_SENSITIVE_CLICK_RE.search(name):
            return (f"Clicking “{_clip(name, 60)}” may confirm a dialog (run a program, install, allow access ...) - "
                    "confirm it first."), "high"
    if action == "set_text" and ai:
        found = control_chars(args["text"])
        if args.get("enter") or "\n" in found or "\r" in found:
            return "Pressing Enter may send or submit something - confirm it first.", "medium"
        if found:
            return ("The text contains control keys (Tab, Esc, Backspace, line breaks ...) that the device would "
                    "press - confirm it first."), "medium"
    if action == "type_text":
        target = args.get("target")
        if target and (SENSITIVE_CLICK_RE.search(target) or (ai and AI_SENSITIVE_CLICK_RE.search(target))):
            return f"Typing into “{_clip(target, 60)}” starts with a sensitive click.", "high"
        if ai:
            found = control_chars(args["text"])
            if args.get("enter") or "\n" in found or "\r" in found:
                return "Pressing Enter may send or submit something - confirm it first.", "medium"
            if found:
                return ("The text contains control keys (Tab, Esc, Backspace, line breaks ...) that the device would "
                        "press - confirm it first."), "medium"
    if action == "hotkey":
        keys = args["keys"]
        combo = "+".join(keys)
        if _combo_in(keys, SENSITIVE_HOTKEYS):
            return f"{combo} can delete or close something - confirm it first.", "high"
        if ai and _combo_in(keys, [{"enter"}]):
            return "Pressing Enter may send or submit something - confirm it first.", "medium"
        if ai and _combo_in(keys, AI_LOCK_HOTKEYS):
            return f"{combo} locks the device - like a power action this needs your approval and password.", \
                "critical"
        if ai and ({"win"} in _keysets(keys) or _combo_in(keys, AI_LAUNCHER_HOTKEYS)):
            return (f"{combo} opens a launcher, Explorer or Task Manager, which can run any program - confirm it "
                    "first."), "high"
    if action == "launch_app" and ai:
        return _launch_approval(args["app"], args.get("args"))
    if action in ("android_tap", "android_swipe") and ai:
        return "The AI wants to tap or swipe on your phone's screen - confirm it first.", "medium"
    if action == "android_type" and ai:
        return f"The AI wants to type “{_clip(args['text'], 80)}” on your phone - confirm it first.", "medium"
    if action == "android_key" and ai and args["key"] not in ANDROID_SAFE_KEYS:
        return (f"Pressing {args['key'].replace('_', ' ')} on your phone may send, call or switch something - confirm "
                "it first."), "high" if args["key"] in ("power", "camera") else "medium"
    if action in ("android_pair", "android_connect") and ai:
        return "Pairing or connecting a phone is up to you - confirm it first.", "high"
    if action == "click_xy" and ai:
        return "The AI wants to click at raw screen coordinates - confirm it first.", "medium"
    return None


def _stored_args(action: str, args: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    """What the history keeps (secrets masked, long text cut)."""
    stored = dict(args)
    if action in ("type_text", "set_text"):
        text = stored.get("text", "")
        stored["text"] = "•" * min(len(text), 12) if stored.get("secret") else _clip(text, 500)
        stored["chars"] = len(text)
    if action == "claude_code":
        stored["instruction"] = _clip(stored.get("instruction"), 4000)
    stored["_timeout_s"] = timeout_s
    return stored


def describe(action: str, args: dict[str, Any]) -> str:
    a = args or {}
    texts = {
        "open_url": lambda: f"opening {_clip(a.get('url'), 120)}",
        "launch_app": lambda: f"launching {_clip(' '.join([str(a.get('app')), *(a.get('args') or [])]), 160)}",
        "screenshot": lambda: "taking a screenshot",
        "click_text": lambda: f"clicking “{_clip(a.get('text'), 60)}”",
        "click_xy": lambda: f"clicking at ({a.get('x')}, {a.get('y')})" + (
            f" in {_clip(a.get('expect_window'), 40)}" if a.get("expect_window") else ""),
        "open_document": lambda: f"opening the document “{_clip(a.get('name'), 80)}”",
        "type_text": lambda: (f"typing {a.get('chars') or len(str(a.get('text') or ''))} character(s)"
                              + (f" into “{_clip(a.get('target'), 40)}”" if a.get("target") else "")
                              + (f" in {_clip(a.get('expect_window'), 40)}" if a.get("expect_window") else "")),
        "hotkey": lambda: f"pressing {'+'.join(a.get('keys') or [])}" + (
            f" in {_clip(a.get('expect_window'), 40)}" if a.get("expect_window") else ""),
        "focus_window": lambda: f"bringing {_clip(a.get('app') or a.get('title'), 60)} to the front",
        "list_windows": lambda: "listing the open windows",
        "list_processes": lambda: "listing processes",
        "system_info": lambda: "reading system info",
        "network_info": lambda: "reading the network configuration",
        "system_logs": lambda: "reading recent logs",
        "ocr_screen": lambda: "reading the screen (OCR)",
        "notify": lambda: f"showing the notification “{_clip(a.get('title'), 40)}”",
        "power": lambda: f"{a.get('action')} (approved)",
        "claude_code": lambda: f"instructing Claude Code in {_clip(a.get('folder'), 80)}",
        "kill_process": lambda: f"stopping process {a.get('pid') or a.get('name')}",
        "run_console": lambda: f"running “{_clip(' '.join([str(a.get('program')), *(a.get('args') or [])]), 120)}”"
                               + (" as administrator (UAC)" if a.get("elevated") else ""),
        "find_element": lambda: f"looking for “{_clip(a.get('name') or a.get('automation_id') or 'an element', 60)}”"
                                + (f" in {_clip(a.get('window') or a.get('expect_window'), 40)}"
                                   if a.get("window") or a.get("expect_window") else ""),
        "click_element": lambda: f"clicking “{_clip(a.get('name') or a.get('automation_id'), 60)}”" + (
            f" in {_clip(a.get('expect_window'), 40)}" if a.get("expect_window") else ""),
        "set_text": lambda: (f"putting {a.get('chars') or len(str(a.get('text') or ''))} character(s) into "
                             f"“{_clip(a.get('name') or 'the focused field', 40)}”"
                             + (f" in {_clip(a.get('expect_window'), 40)}" if a.get("expect_window") else "")
                             + (" and pressing Enter" if a.get("enter") else "")),
    }
    return texts.get(action, lambda: action)()


# =============================================================================== serialisers
def device_online(device: Device) -> bool:
    return bool(device.online) and not device.blocked


def is_this_pc(device: Device) -> bool:
    """The agent Elvin Ace runs itself on its own computer (app/services/local_agent.py). Only the server sets this
    marker: an agent's hello / pairing info cannot (see :func:`_clean_info`)."""
    return bool((device.info or {}).get("this_pc"))


def device_dict(device: Device) -> dict[str, Any]:
    info = dict(device.info or {})
    return {
        "id": device.id, "name": device.name, "kind": device.kind, "os": device.os, "hostname": device.hostname,
        "capabilities": list(device.capabilities or []), "online": device_online(device),
        "blocked": bool(device.blocked), "blocked_reason": device.blocked_reason,
        "last_seen_at": _iso(device.last_seen_at), "last_ip": device.last_ip,
        "created_at": _iso(device.created_at), "this_pc": is_this_pc(device),
        "info": {k: info.get(k) for k in ("version", "python", "platform", "screen", "policy", "stats", "addresses")
                 if k in info},
        "phones": phones_of(device),
    }


def _summary(cmd: DeviceCommand) -> str:
    if cmd.status in ("error", "refused", "timeout", "cancelled"):
        return _clip(cmd.error or cmd.status, 200)
    r = cmd.result or {}
    if cmd.status != "ok":
        return {"sent": "waiting for the device…", "pending": "queued"}.get(cmd.status, cmd.status)
    action = cmd.action
    if action == "screenshot":
        return f"{r.get('width', '?')}×{r.get('height', '?')} screenshot"
    if action == "list_processes":
        return f"{len(r.get('processes') or [])} processes"
    if action == "system_info":
        return _clip(" · ".join(str(x) for x in (r.get("os"), r.get("cpu"), r.get("memory_total")) if x), 200)
    if action == "network_info":
        return _clip(r.get("message") or f"{len(r.get('adapters') or [])} network adapter(s)", 400)
    if action == "click_text":
        return f"clicked “{_clip(r.get('matched'), 40)}” at ({r.get('x')}, {r.get('y')})" if not r.get("dry_run") \
            else f"found “{_clip(r.get('matched'), 40)}” at ({r.get('x')}, {r.get('y')})"
    if action == "ocr_screen":
        return _clip(r.get("message"), 200) if r.get("matches") is not None else \
            f"{len(r.get('lines') or [])} text lines"
    if action == "list_windows":
        return f"{len(r.get('windows') or [])} open window(s)"
    if action == "claude_code":
        return _clip(r.get("result") or f"Claude Code exited with {r.get('exit_code')}", 200)
    if action == "system_logs":
        return f"{len(r.get('lines') or [])} log lines"
    return _clip(r.get("message") or "done", 200)


def command_dict(cmd: DeviceCommand, device_name: str | None = None, *, full: bool = False) -> dict[str, Any]:
    args = {k: v for k, v in (cmd.args or {}).items() if not k.startswith("_")}
    created, finished = _aware(cmd.created_at), _aware(cmd.finished_at)
    data: dict[str, Any] = {
        "id": cmd.id, "device_id": cmd.device_id, "device_name": device_name, "action": cmd.action,
        "label": ACTIONS[cmd.action].label if cmd.action in ACTIONS else cmd.action, "args": args,
        "status": cmd.status, "error": cmd.error, "requested_by": cmd.requested_by, "approval_id": cmd.approval_id,
        "job_id": cmd.job_id, "created_at": _iso(created), "finished_at": _iso(finished),
        "duration_ms": int((finished - created).total_seconds() * 1000) if created and finished else None,
        "summary": _summary(cmd), "image": (cmd.result or {}).get("image"),
    }
    if full:
        data["result"] = cmd.result
    return data


def pairing_dict(row: DevicePairing) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "kind": row.kind, "used": bool(row.used),
            "expires_at": _iso(row.expires_at), "created_at": _iso(row.created_at)}


# =============================================================================== pairing
def normalize_code(code: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


async def _device_count(db: AsyncSession) -> int:
    return int((await db.execute(select(func.count()).select_from(Device))).scalar_one())


async def create_pairing(db: AsyncSession, name: str, kind: str = "agent") -> tuple[DevicePairing, str]:
    """One-time pairing code (returned once, only its hash is stored)."""
    name = clean_device_name(name)
    if kind not in ("agent", "extension"):
        raise DeviceError(400, "kind must be agent or extension")
    limit = device_limit()
    if await _device_count(db) >= limit:
        raise LimitExceeded("devices_total", limit, "paired devices")
    now = _now()
    pending = int((await db.execute(select(func.count()).select_from(DevicePairing).where(
        DevicePairing.used.is_(False), DevicePairing.expires_at > now))).scalar_one())
    await db.commit()  # end the read transaction: the insert below starts a write-first one
    if pending >= MAX_PENDING_PAIRINGS:
        raise DeviceError(409, f"At most {MAX_PENDING_PAIRINGS} pairing codes can be open at once - use or cancel one.")
    for _ in range(5):
        code = _new_code()
        row = DevicePairing(code_hash=_sha(normalize_code(code)), name=name, kind=kind,
                            expires_at=now + timedelta(seconds=PAIRING_TTL_S), used=False)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        return row, code
    raise DeviceError(500, "Could not create a pairing code, try again.")


async def list_pairings(db: AsyncSession) -> list[DevicePairing]:
    rows = (await db.execute(select(DevicePairing).where(DevicePairing.used.is_(False))
                             .order_by(DevicePairing.id.desc()).limit(50))).scalars().all()
    now = _now()
    return [r for r in rows if (_aware(r.expires_at) or now) > now]


async def cancel_pairing(db: AsyncSession, pairing_id: int) -> bool:
    res = await db.execute(update(DevicePairing).where(DevicePairing.id == pairing_id, DevicePairing.used.is_(False))
                           .values(used=True, expires_at=_now()))
    await db.commit()
    return (res.rowcount or 0) == 1


def _clean_caps(caps: Any, kind: str) -> list[str]:
    allowed = KNOWN_ACTIONS if kind == "agent" else EXTENSION_CAPABILITIES + KNOWN_ACTIONS
    out: list[str] = []
    for cap in caps if isinstance(caps, list) else []:
        if isinstance(cap, str) and cap in allowed and cap not in out:
            out.append(cap)
    return out[:40]


def _clean_info(info: Any) -> dict[str, Any]:
    if not isinstance(info, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("version", "python", "platform"):
        if isinstance(info.get(key), str):
            out[key] = _clip(info[key], 120)
    screen = info.get("screen")
    if isinstance(screen, dict):
        out["screen"] = {k: int(v) for k, v in screen.items() if k in ("w", "h") and isinstance(v, int | float)}
    policy = info.get("policy")
    if isinstance(policy, dict):
        out["policy"] = {k: v for k, v in policy.items()
                         if k in ("power", "claude_code", "kill_process", "typing_terminals", "folders")
                         and isinstance(v, bool | int)}
    addresses = info.get("addresses")
    if isinstance(addresses, list):  # the agent's own addresses: "this device" for a browser on that computer
        out["addresses"] = _clean_addresses(addresses)
    features = info.get("features")
    if isinstance(features, list):  # what the agent can check (agent 1.2+: expect_window, region ...)
        out["features"] = [f for f in dict.fromkeys(features) if isinstance(f, str)
                           and re.fullmatch(r"[a-z_]{1,32}", f)][:20]
    return out


def device_features(device: Device) -> set[str]:
    """What the device's agent reported it can check (``info.features``, agent 1.2+)."""
    found = (device.info or {}).get("features")
    return {f for f in found if isinstance(f, str)} if isinstance(found, list) else set()


def window_checks(device: Device) -> bool:
    """The agent refuses typing / keys / clicks when another window than ``expect_window`` has the focus."""
    return "expect_window" in device_features(device)


UPDATE_AGENT = ("runs an older Elvin agent that cannot check which window has the focus - update it to version 1.2 "
                "or newer (Devices page: download the agent again; This PC: restart Elvin Ace)")
_AGENT_MODULE: list[Any] = []


def agent_module() -> Any:
    """agent/elvin_agent.py as a module (a stand-alone script without side effects on import): the server reuses its
    window matching, so the app and the agent judge "is this VS Code's window?" exactly alike."""
    if not _AGENT_MODULE:
        import importlib.util
        import sys

        module = sys.modules.get("elvin_agent")
        if module is None:
            spec = importlib.util.spec_from_file_location("elvin_agent", AGENT_DIR / "elvin_agent.py")
            module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            sys.modules["elvin_agent"] = module
            spec.loader.exec_module(module)  # type: ignore[union-attr]
        _AGENT_MODULE.append(module)
    return _AGENT_MODULE[0]


def window_ok(reported: dict[str, Any] | None, spec: str | None) -> bool | None:
    """Does the window a device says it acted in (``window`` label, ``process``, ``title``) belong to ``spec`` (an app
    such as "VS Code" or a window title)? None when nothing was reported."""
    if not reported or not spec:
        return None
    win = {"title": str(reported.get("title") or reported.get("window") or ""),
           "process": str(reported.get("process") or "")}
    if not (win["title"] or win["process"]):
        return None
    try:
        return bool(agent_module().window_matches(win, spec))
    except Exception:  # the check only adds safety: unknown = not judged
        logger.debug("window check failed", exc_info=True)
        return None


def _clean_addresses(values: list[Any]) -> list[str]:
    out: list[str] = []
    for value in values[:32]:
        if not isinstance(value, str) or len(value) > 64:
            continue
        ip = norm_ip(value)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if not (addr.is_loopback or addr.is_unspecified or addr.is_multicast) and ip not in out:
            out.append(ip)
    return out[:16]


def _clean_phones(phones: Any) -> list[dict[str, str]] | None:
    """The Android phones an agent's heartbeat lists (agent 1.6+), size-capped; None when it lists none at all."""
    if not isinstance(phones, list):
        return None
    out = []
    for p in phones[:8]:
        if not isinstance(p, dict) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", str(p.get("serial") or "")):
            continue
        out.append({"serial": str(p["serial"]), "model": _clip(str(p.get("model") or "Android phone"), 60),
                    "state": str(p.get("state") or "")[:20] if p.get("state") in ("device", "unauthorized", "offline")
                    else "unknown", "transport": "wifi" if p.get("transport") == "wifi" else "usb"})
    return out


def phones_of(device: Device) -> list[dict[str, str]]:
    """The phones connected to this computer right now (its last heartbeat, if it is recent and the agent online)."""
    android = (device.info or {}).get("android") or {}
    if not device_online(device) or time.time() - float(android.get("t") or 0) > PHONE_FRESH_S:
        return []
    return list(android.get("phones") or [])


async def connected_phones(db: AsyncSession) -> list[dict[str, Any]]:
    """Every Android phone that is connected to an online paired computer: its computer, serial, model and state."""
    rows = (await db.execute(select(Device).where(Device.kind == "agent"))).scalars().all()
    return [{**p, "device_id": d.id, "computer": d.name} for d in rows for p in phones_of(d)]


def _clean_stats(stats: Any) -> dict[str, Any]:
    if not isinstance(stats, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("cpu", "mem", "battery", "uptime_s", "mem_total_gb", "disk"):
        value = stats.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            out[key] = round(float(value), 1)
    if isinstance(stats.get("charging"), bool):
        out["charging"] = stats["charging"]
    out["t"] = int(time.time())
    return out


async def redeem_pairing(db: AsyncSession, code: str, *, ip: str | None, name: str | None = None,
                         os_name: str = "", hostname: str = "", capabilities: Any = None,
                         info: Any = None) -> tuple[Device, str]:
    """Agent side of pairing: single use, LAN only, device limit. Returns the device and its token (once)."""
    if lan_only() and not is_lan_ip(ip):
        raise DeviceError(403, "Pairing is only allowed from your home network (LAN).")
    if _ip_blocked(ip):
        raise DeviceError(403, "This device has been blocked from using Elvin Ace.")
    norm = normalize_code(code)
    if len(norm) != 8:
        raise DeviceError(400, INVALID_CODE)
    row = (await db.execute(select(DevicePairing).where(DevicePairing.code_hash == _sha(norm)))).scalar_one_or_none()
    now = _now()
    if row is None or row.used or (_aware(row.expires_at) or now) <= now:
        raise DeviceError(400, INVALID_CODE)
    await db.commit()  # end the read: the single-use claim below is a write-first transaction
    res = await db.execute(update(DevicePairing).where(DevicePairing.id == row.id, DevicePairing.used.is_(False))
                           .values(used=True))
    if (res.rowcount or 0) != 1:
        await db.rollback()
        raise DeviceError(400, INVALID_CODE)
    await db.commit()  # the code is spent from here on, whatever happens next
    limit = device_limit()
    count = await _device_count(db)
    await db.commit()
    if count >= limit:
        raise LimitExceeded("devices_total", limit, "paired devices")
    token = secrets.token_urlsafe(TOKEN_BYTES)
    display = row.name
    if not display and name:
        display = clean_device_name(name)
    device = Device(name=display or "Device", kind=row.kind, os=_clip(os_name, 40), hostname=_clip(hostname, 120),
                    token_hash=_sha(token), capabilities=_clean_caps(capabilities, row.kind),
                    info=_clean_info(info), online=False, blocked=False, last_ip=_clip(ip, 64) or None)
    db.add(device)
    await db.commit()
    await db.refresh(device)
    return device, token


# --------------------------------------------------------------------------- server URL + install commands
_LAN_CACHE: dict[str, Any] = {"t": 0.0, "ips": []}


def _lan_ips() -> list[str]:
    if time.monotonic() - _LAN_CACHE["t"] < 60:
        return list(_LAN_CACHE["ips"])
    found: list[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # TEST-NET address: no packet is sent, only the route is looked up
        found.insert(0, probe.getsockname()[0])
    ips = [ip for ip in dict.fromkeys(found) if is_lan_ip(ip) and not _is_loopback(ip)]
    ips.sort(key=lambda ip: (not ip.startswith("192.168."), ip))
    _LAN_CACHE.update(t=time.monotonic(), ips=ips)
    return ips


def server_urls(scheme: str, host: str | None, port: int | None) -> tuple[list[str], str | None]:
    """URLs a device on the LAN can use to reach this app, plus a warning when none is reachable."""
    configured = str(env("DEVICES_SERVER_URL", "", str) or "").strip().rstrip("/")
    if configured:
        return [configured], None
    settings = get_settings()
    port = port or settings.PORT
    allowed = [h.lower() for h in settings.ALLOWED_HOSTS]
    any_host = "*" in allowed

    def fmt(h: str) -> str:
        return f"{scheme}://[{h}]:{port}" if ":" in h else f"{scheme}://{h}:{port}"

    urls: list[str] = []
    if host and not _is_loopback(host) and host.lower() != "localhost":
        urls.append(fmt(host))
    for ip in _lan_ips():
        if any_host or ip in allowed:
            urls.append(fmt(ip))
    urls = list(dict.fromkeys(urls))
    warning = None
    if not urls:
        warning = ("No LAN address of this PC is in ALLOWED_HOSTS - add it to .env (e.g. 192.168.x.x) or set "
                   "DEVICES_SERVER_URL, otherwise other devices cannot reach the app.")
        urls.append(fmt(host or "127.0.0.1"))
    return urls, warning


def pairing_commands(server: str, code: str, name: str, kind: str = "agent") -> dict[str, str]:
    """Copy-paste install + pair commands per OS (name/code are validated, so quoting is safe)."""
    name = clean_device_name(name)
    code = normalize_code(code)
    code = f"{code[:4]}-{code[4:]}"
    if kind == "extension":
        text = (f"Open the Elvin Ace extension's options page and enter:\n  Server: {server}\n  Pairing code: {code}"
                f"\n  Name: {name}")
        return {"windows": text, "macos": text, "linux": text}
    base = f"{server}/api/devices/agent"
    win = "\n".join([
        "mkdir $HOME\\elvin-agent -Force | Out-Null; cd $HOME\\elvin-agent",
        f'iwr "{base}/elvin_agent.py?code={code}" -OutFile elvin_agent.py',
        f'iwr "{base}/requirements.txt?code={code}" -OutFile requirements.txt',
        "py -m venv .venv; .\\.venv\\Scripts\\python -m pip install -r requirements.txt",
        f'.\\.venv\\Scripts\\python elvin_agent.py --server {server} --pair {code} --name "{name}"',
    ])

    def posix(py: str) -> str:
        return "\n".join([
            "mkdir -p ~/elvin-agent && cd ~/elvin-agent",
            f'curl -fsSL "{base}/elvin_agent.py?code={code}" -o elvin_agent.py',
            f'curl -fsSL "{base}/requirements.txt?code={code}" -o requirements.txt',
            f"{py} -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt",
            f'./.venv/bin/python elvin_agent.py --server {server} --pair {code} --name "{name}"',
        ])

    return {"windows": win, "macos": posix("python3"), "linux": posix("python3")}


async def pairing_code_valid(db: AsyncSession, code: str | None) -> bool:
    norm = normalize_code(code)
    if len(norm) != 8:
        return False
    row = (await db.execute(select(DevicePairing).where(DevicePairing.code_hash == _sha(norm)))).scalar_one_or_none()
    return bool(row and not row.used and (_aware(row.expires_at) or _now()) > _now())


# =============================================================================== devices (list / lookup)
async def list_devices(db: AsyncSession, offset: int = 0, limit: int = 30) -> tuple[list[Device], bool]:
    rows = (await db.execute(select(Device).order_by(Device.blocked, Device.online.desc(), Device.name, Device.id)
                             .offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


_STOP_WORDS = {"my", "the", "a", "an", "our", "this", "that", "on", "device", "computer", "machine", "box", "please",
               "s", "in", "at", "of", "to"}
_OS_WORDS = {"windows": "windows", "win": "windows", "pc": None, "mac": "mac", "macbook": "mac", "imac": "mac",
             "macos": "mac", "linux": "linux", "ubuntu": "linux", "debian": "linux", "fedora": "linux"}


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if t not in _STOP_WORDS]


def _os_family(device: Device) -> str:
    o = (device.os or "").lower()
    return "windows" if "win" in o else "mac" if ("mac" in o or "darwin" in o) else "linux" if o else ""


def _score(ref: str, device: Device) -> float:
    rt = _tokens(ref)
    if not rt:
        return 0.0
    name_t = _tokens(device.name)
    host_t = _tokens(device.hostname or "")
    pool = set(name_t) | set(host_t)
    overlap = len(set(rt) & pool) / max(1, len(set(rt) | set(name_t)))
    ratio = max(difflib.SequenceMatcher(None, " ".join(rt), " ".join(name_t)).ratio(),
                difflib.SequenceMatcher(None, " ".join(rt), " ".join(host_t)).ratio() if host_t else 0.0)
    score = max(overlap, ratio * 0.9)
    families = {_OS_WORDS[t] for t in rt if _OS_WORDS.get(t)}
    if families and _os_family(device) in families:
        score += 0.35
    return min(score, 1.5)


#: Said about browsers whenever a device cannot be found: a browser session (phone, tab) is never a device.
NOT_DEVICES = ("Browser sessions and tabs (phones included) are not devices: they cannot run commands. Elvin controls "
               "computers that run its agent - pair one on the Devices page, or let Elvin pair this PC.")
_SELF_NOUN = r"(?:device|pc|computer|machine|laptop|desktop|notebook|workstation|system|box|host|rig|one)"
_SELF_WHERE = (r"(?:i\s*(?:'?m|am)\s+(?:on|using|at|chatting\s+(?:from|on)|typing\s+(?:on|from)|writing\s+(?:from|on)|"
               r"talking\s+(?:from|on))|i\s+(?:use|chat\s+from|am\s+using)|(?:right\s+)?here|right\s+now)")
#: "this device", "my pc", "the current computer", "here", "localhost", "the machine i'm on" ... - the whole reference.
SELF_REF_RE = re.compile(
    r"^(?:(?:on|in|at|from|to|for|of|with|using)\s+)?(?:"
    r"(?:right\s+|over\s+|from\s+)?here|localhost|local\s*host|loopback|127(?:\.\d{1,3}){3}|::1"
    r"|(?:this|my|current|the\s+current|this\s+current|my\s+current|local|the\s+local|my\s+own|this\s+same|the\s+same"
    r"|same)\s+(?:own\s+)?" + _SELF_NOUN + r"(?:\s+" + _SELF_WHERE + r")?"
    r"|(?:the\s+)?" + _SELF_NOUN + r"\s+" + _SELF_WHERE + r")$", re.I)
#: The same phrases inside a request ("open ipconfig on this device", "... on my pc", "... here").
_SELF_IN_TEXT_RE = re.compile(
    r"\b(?:on|in|at|from|to|for|with|using)\s+(?:this|my|current|the\s+current|this\s+current|my\s+current|the\s+local|"
    r"my\s+own)\s+(?:own\s+)?(?:device|pc|computer|machine|laptop|desktop|notebook|workstation|system|box)\b"
    r"(?:\s+" + _SELF_WHERE + r")?"
    r"|\b(?:on\s+)?localhost\b"
    r"|\b(?:on|from)\s+the\s+(?:device|pc|computer|machine|laptop)\s+" + _SELF_WHERE +
    r"|\b(?:right\s+|over\s+)?here\s*[.!?]*$", re.I)


#: Alias words that name a kind of computer ("my laptop"): a hint when the chat origin is not a paired device.
_FORM_WORDS = {"laptop", "desktop", "notebook", "workstation", "rig"}
_THIS_WORD_RE = re.compile(r"\b(?:this|current|here|same|localhost)\b", re.I)


def _norm_ref(ref: Any) -> str:
    text = str(ref or "").replace("’", "'").replace("‘", "'")
    text = re.sub(r"'s\b", "", text.strip().strip(".,!?;:\"“”()[]").lower())
    return " ".join(text.split())


def is_self_ref(ref: Any) -> bool:
    """Does ``ref`` mean "the device I am chatting from" ("this device", "my pc", "here", "localhost" ...)?"""
    if ref is None or isinstance(ref, int | float):
        return False
    raw = str(ref).strip()
    if raw and raw.lower() != "localhost" and _is_loopback(norm_ip(raw)):  # 127.x, ::1, ::ffff:127.0.0.1
        return not raw.isdigit()
    text = _norm_ref(ref)
    return bool(text) and len(text) <= 80 and bool(SELF_REF_RE.fullmatch(text))


def find_self_phrase(text: str) -> str:
    """The "this device" phrase inside a request ("open notepad on this pc" -> "on this pc"), else ""."""
    m = _SELF_IN_TEXT_RE.search(text or "")
    return text[m.start():m.end()] if m else ""


def is_host_ip(ip: Any) -> bool:
    """Loopback or one of this PC's own addresses: the browser runs on the computer Elvin Ace runs on."""
    if not ip:
        return False
    return _is_loopback(norm_ip(str(ip))) or this_pc_ip(str(ip)) is not None


def _origin_label(origin: dict[str, Any] | None) -> str:
    if not origin:
        return "this chat"
    label, ip = str(origin.get("label") or "a browser")[:60], str(origin.get("ip") or "")[:64]
    return f"{label} ({ip})" if ip else label


def _names(rows: list[Device]) -> str:
    return ", ".join(f"{d.name} ({'online' if device_online(d) else 'blocked' if d.blocked else 'offline'})"
                     for d in rows) or "none paired yet"


def _prefer_online(rows: list[Device]) -> Device | None:
    if not rows:
        return None
    online = [d for d in rows if device_online(d)]
    return (online or rows)[0]


def resolve_self(rows: list[Device], origin: dict[str, Any] | None, ref: str = "this device") -> Device:
    """The device the user is chatting FROM (``origin`` = ``meta.origin`` of their chat message: ip, client_id,
    label), for "this device" and its aliases:

    1. loopback or one of this PC's own addresses -> "This PC": the agent Elvin Ace runs itself (else an agent
       that connects from this PC, e.g. one started by hand); none -> :class:`LocalAgentNeeded` (pairing offer);
    2. the paired agent whose last address (or one of the addresses it reports) is the origin's address;
    3. "my laptop" / "my desktop" ... naming exactly one paired computer (by its name or host name);
    4. the only online agent;
    5. nothing paired at all -> :class:`LocalAgentNeeded`; otherwise 409 "Which device?" with the names.
    Browser sessions are never candidates (``rows`` are paired devices). A blocked or offline match is still
    returned: the caller's readiness check then says why it cannot run anything."""
    agents = [d for d in rows if d.kind == "agent"]
    ip = norm_ip(str((origin or {}).get("ip") or "")) or None
    # "my laptop" names a kind of computer: when exactly one paired agent is called that, it wins over where the
    # user is chatting from (at the desktop, "open notepad on my laptop" means the laptop). "this laptop" / "here"
    # still mean the device in front of the user. "desktop" is left out: Windows names most PCs DESKTOP-xxxx.
    hint = set(_tokens(ref)) & (_FORM_WORDS - {"desktop"})
    if hint and not _THIS_WORD_RE.search(ref):
        named = [d for d in agents if hint & (set(_tokens(d.name)) | set(_tokens(d.hostname or "")))]
        if len(named) == 1:
            return named[0]
    if ip and is_host_ip(ip):
        found = _prefer_online([d for d in agents if is_this_pc(d)]) or _prefer_online(
            [d for d in agents if d.last_ip and is_host_ip(d.last_ip)])
        if found is not None:
            return found
        raise LocalAgentNeeded(f"“{_clip(ref, 40)}” is the PC Elvin Ace runs on, and no Elvin agent runs there yet.")
    if ip:
        same = [d for d in agents if d.last_ip and norm_ip(d.last_ip) == ip]
        same = same or [d for d in agents if ip in ((d.info or {}).get("addresses") or [])]
        found = _prefer_online(same)
        if found is not None:
            return found
    # not chatting from a controllable device (a phone, no origin): "my laptop" still names a kind of computer
    hint = set(_tokens(ref)) & _FORM_WORDS
    named = [d for d in agents if hint & (set(_tokens(d.name)) | set(_tokens(d.hostname or "")))]
    if hint and len(named) == 1:
        return named[0]
    online = [d for d in agents if device_online(d)]
    if len(online) == 1:
        return online[0]
    if not rows:
        raise LocalAgentNeeded(f"No device is paired yet, so “{_clip(ref, 40)}” cannot be controlled.")
    where = (f"You are chatting from {_origin_label(origin)}, a browser - Elvin cannot control it. " if origin else "")
    raise DeviceError(409, f"Which device? {where}Paired devices: {_names(rows)}. {NOT_DEVICES}")


async def resolve_device(db: AsyncSession, ref: Any, *, kinds: tuple[str, ...] = ("agent",),
                         prefer_online: bool = True, origin: dict[str, Any] | None = None) -> Device:
    """Device by id or (fuzzy) name: "Gaming PC", "my gaming pc", "the mac" - or "this device" and its aliases
    (:func:`is_self_ref`): the device the user is chatting from (``origin``, see :func:`resolve_self`).
    Raises DeviceError 404/409 (:class:`LocalAgentNeeded` when "this device" is this PC and it is not paired)."""
    rows = list((await db.execute(select(Device).where(Device.kind.in_(kinds)))).scalars().all())
    if ref is None or str(ref).strip() == "":
        online = [d for d in rows if device_online(d)]
        if len(online) == 1:
            return online[0]
        names = ", ".join(d.name for d in rows) or "none paired yet"
        raise DeviceError(409, f"Which device? Paired devices: {names}.")
    text = str(ref).strip()
    if re.fullmatch(r"#?\d{1,9}", text):
        device = next((d for d in rows if d.id == int(text.lstrip("#"))), None)
        if device:
            return device
    exact = [d for d in rows if d.name.lower() == text.lower() or (d.hostname or "").lower() == text.lower()]
    if len(exact) == 1:
        return exact[0]
    if is_self_ref(text):
        return resolve_self(rows, origin, text)
    scored = sorted(((_score(text, d) + (0.05 if prefer_online and device_online(d) else 0), d) for d in rows),
                    key=lambda pair: pair[0], reverse=True)
    if scored and scored[0][0] >= 0.5 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.12):
        return scored[0][1]
    if scored and scored[0][0] >= 0.5:
        close = ", ".join(d.name for s, d in scored[:3] if s >= scored[0][0] - 0.12)
        raise DeviceError(409, f"“{_clip(text, 40)}” could mean several devices: {close}. Say which one.")
    names = ", ".join(d.name for d in rows) or "none paired yet"
    raise DeviceError(404, f"No device matches “{_clip(text, 40)}”. Paired devices: {names}. {NOT_DEVICES}")


def find_device_in_text(text: str, devices: list[Device]) -> tuple[Device | None, str]:
    """Find a device mentioned in free text ("…on my gaming pc"). Returns the device and the matched phrase."""
    low = (text or "").lower()
    best: tuple[float, Device | None, str] = (0.0, None, "")
    for device in devices:
        for label in (device.name, device.hostname):
            if label and len(label) >= 2:
                pattern = r"(?:\b(?:on|in|at|to|from)\s+)?(?:(?:my|the|our)\s+)?" + re.escape(label.lower()) + r"\b"
                m = re.search(pattern, low)
                if m and len(label) + 1 > best[0]:
                    best = (len(label) + 1.0, device, text[m.start():m.end()])
    if best[1]:
        return best[1], best[2]
    words = set(_tokens(text))
    for device in devices:
        name_t = set(_tokens(device.name))
        if name_t and name_t <= words and len(name_t) >= best[0]:
            best = (float(len(name_t)), device, "")
    if best[1]:
        return best[1], best[2]
    m = re.search(r"\b(?:on|in)\s+(?:my|the|our)\s+(mac|macbook|imac|windows(?:\s+pc)?|linux(?:\s+box)?)\b", low)
    if m:
        word = m.group(1).split()[0]
        family = "windows" if word == "windows" else "linux" if word == "linux" else "mac"
        candidates = [d for d in devices if _os_family(d) == family]
        if len(candidates) == 1:
            return candidates[0], text[m.start():m.end()]
    return None, ""


# =============================================================================== agent connections (/device)
def online_sids(device_id: int) -> set[str]:
    return set(_DEVICE_SIDS.get(device_id, set()))


def device_of_sid(sid: str) -> int | None:
    return _SID_DEVICE.get(sid)


async def authenticate_agent(token: Any, ip: str | None) -> Device:
    """Token -> Device for the /device namespace. Raises :class:`DeviceRefused` with a reason."""
    if lan_only() and not is_lan_ip(ip):
        raise DeviceRefused(LAN_ONLY_MSG)
    if _ip_blocked(ip):
        raise DeviceRefused("device blocked: this network address is blocked")
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        raise DeviceRefused("invalid token - pair this device again")
    try:
        async with get_sessionmaker()() as db:
            device = (await db.execute(select(Device).where(Device.token_hash == _sha(token)))).scalar_one_or_none()
    except Exception as exc:  # database down: refuse, the agent retries
        logger.warning("device auth failed: %s", exc)
        raise DeviceRefused("server busy - retrying") from exc
    if device is None:
        raise DeviceRefused("invalid token - pair this device again")
    if device.blocked:
        raise DeviceRefused("device blocked - unblock it on the Devices page")
    return device


async def agent_connected(sid: str, device: Device, ip: str | None, hello: dict[str, Any] | None = None) -> list[str]:
    """Register the socket (one live connection per device) and mark the device online. Returns replaced sids.
    Raises :class:`DeviceRefused` when the device was removed or blocked while it was connecting."""
    replaced = [old for old in _DEVICE_SIDS.get(device.id, set()) if old != sid]
    for old in replaced:
        _SID_DEVICE.pop(old, None)
        _SID_IP.pop(old, None)
    _DEVICE_SIDS[device.id] = {sid}
    _SID_DEVICE[sid] = device.id
    _SID_IP[sid] = str(ip or "")
    hello = hello if isinstance(hello, dict) else {}

    async def write(db: AsyncSession) -> dict[str, Any] | None:
        row = await db.get(Device, device.id)
        if row is None or row.blocked:  # blocked / unpaired between the token check and now
            return None
        row.online = True
        row.last_seen_at = _now()
        row.last_ip = _clip(ip, 64) or row.last_ip
        _apply_hello(row, hello)
        await db.commit()
        return device_dict(row)

    data = await _with_retry(write)
    if data is None:
        _SID_DEVICE.pop(sid, None)
        _SID_IP.pop(sid, None)
        live = _DEVICE_SIDS.get(device.id, set())
        live.discard(sid)
        if not live:
            _DEVICE_SIDS.pop(device.id, None)
        await _kick_sids(replaced, "blocked")
        raise DeviceRefused("device blocked or removed - check the Devices page")
    await sync(None, "device", "update", device.id, data)
    await emit_user(None, "device.status", _status(data))
    await log_activity(f"Device {data['name']} connected ({data['os'] or data['kind']}, {ip})", level="ok",
                       source="devices")
    return replaced


def _apply_hello(row: Device, hello: dict[str, Any]) -> None:
    if isinstance(hello.get("os"), str) and hello["os"]:
        row.os = _clip(hello["os"], 40)
    if isinstance(hello.get("hostname"), str) and hello["hostname"]:
        row.hostname = _clip(hello["hostname"], 120)
    if isinstance(hello.get("capabilities"), list):
        row.capabilities = _clean_caps(hello["capabilities"], row.kind)
    info = _clean_info(hello.get("info") if isinstance(hello.get("info"), dict) else hello)
    if info:
        merged = dict(row.info or {})
        merged.update(info)
        row.info = merged


def _status(data: dict[str, Any]) -> dict[str, Any]:
    return {"id": data["id"], "online": data["online"], "blocked": data["blocked"],
            "last_seen_at": data["last_seen_at"], "stats": (data.get("info") or {}).get("stats")}


async def agent_hello(sid: str, hello: dict[str, Any]) -> bool:
    device_id = _SID_DEVICE.get(sid)
    if device_id is None or not isinstance(hello, dict):
        return False

    async def write(db: AsyncSession) -> dict[str, Any] | None:
        row = await db.get(Device, device_id)
        if row is None:
            return None
        _apply_hello(row, hello)
        row.last_seen_at = _now()
        await db.commit()
        return device_dict(row)

    data = await _with_retry(write)
    if data is None:
        return False
    await sync(None, "device", "update", device_id, data)
    return True


async def agent_heartbeat(sid: str, stats: Any) -> dict[str, Any]:
    device_id = _SID_DEVICE.get(sid)
    if device_id is None:
        return {"ok": False}

    async def write(db: AsyncSession) -> dict[str, Any] | None:
        row = await db.get(Device, device_id)
        if row is None:
            return None
        info = dict(row.info or {})
        info["stats"] = _clean_stats(stats)
        phones = _clean_phones((stats or {}).get("android") if isinstance(stats, dict) else None)
        if phones is not None:
            info["android"] = {"phones": phones, "t": int(time.time())}
        row.info = info
        row.last_seen_at = _now()
        if not row.online:
            row.online = True
        await db.commit()
        return device_dict(row)

    data = await _with_retry(write)
    if data is None:
        return {"ok": False}
    await emit_user(None, "device.status", _status(data))
    return {"ok": True, "t": time.time()}


async def agent_disconnected(sid: str) -> int | None:
    device_id = _SID_DEVICE.pop(sid, None)
    _SID_IP.pop(sid, None)
    if device_id is None:
        return None
    sids = _DEVICE_SIDS.get(device_id, set())
    sids.discard(sid)
    if sids:
        return device_id  # replaced by a newer connection
    _DEVICE_SIDS.pop(device_id, None)

    async def write(db: AsyncSession) -> dict[str, Any] | None:
        row = await db.get(Device, device_id)
        if row is None:
            return None
        row.online = False
        row.last_seen_at = _now()
        await db.commit()
        return device_dict(row)

    data = await _with_retry(write)
    if data is None:
        return device_id
    await sync(None, "device", "update", device_id, data)
    await emit_user(None, "device.status", _status(data))
    await log_activity(f"Device {data['name']} went offline", level="warn", source="devices")
    return device_id


async def _kick_sids(sids: Any, reason: str) -> int:
    n = 0
    for sid in list(sids):
        with contextlib.suppress(Exception):
            await sio.emit("device.revoked", {"reason": reason}, to=sid, namespace=NAMESPACE)
        with contextlib.suppress(Exception):
            await sio.disconnect(sid, namespace=NAMESPACE)
        n += 1
    return n


async def kick_device(device_id: int, reason: str) -> int:
    """Tell the agent why and close its socket(s)."""
    return await _kick_sids(_DEVICE_SIDS.get(device_id, set()), reason)


async def remove_device(db: AsyncSession, device_id: int) -> str | None:
    """Unpair: delete the device first (its token stops working at once), then tell the agent ("removed": it forgets
    its token and exits) and close its socket, and drop the screenshots of its commands (app cache). Returns the
    device name, or None when there is no such device."""
    device = await db.get(Device, device_id)
    if device is None:
        return None
    name = device.name
    command_ids = [cid for (cid,) in (await db.execute(select(DeviceCommand.id).where(
        DeviceCommand.device_id == device_id))).all()]
    await db.commit()  # end the read transaction (the delete below is write-first)
    await db.execute(delete(Device).where(Device.id == device_id))
    await db.commit()
    await kick_device(device_id, "removed")
    for cid in command_ids:
        with contextlib.suppress(OSError):
            screenshot_path(cid).unlink(missing_ok=True)
    return name


async def revalidate_agents() -> int:
    """Close agent / extension sockets whose device was removed or blocked, or whose IP address is blocked now.

    The safety net behind the explicit kicks (block, unpair, IP block): a device blocked while it was connecting,
    or in another worker process. Runs every minute with the device upkeep. Returns the number of sockets closed."""
    live = dict(_SID_DEVICE)
    if not live:
        return 0
    async with get_sessionmaker()() as db:
        state = {device_id: bool(blocked) for device_id, blocked in (await db.execute(
            select(Device.id, Device.blocked).where(Device.id.in_(set(live.values()))))).all()}
    n = 0
    for sid, device_id in live.items():
        reason = ("removed" if device_id not in state else "blocked" if state[device_id]
                  else "blocked network address" if _ip_blocked(_SID_IP.get(sid)) else None)
        if reason:
            n += await _kick_sids([sid], reason)
    return n


# =============================================================================== commands
def ensure_ready(device: Device, action: str) -> None:
    """Refuse early when the device cannot run ``action`` right now."""
    if device.kind != "agent":
        raise DeviceError(409, f"{device.name} is a browser extension - control it from the Browser page.")
    if device.blocked:
        raise DeviceError(403, f"{device.name} is blocked - unblock it first.")
    if not device_online(device):
        if is_this_pc(device):
            raise DeviceError(409, f"{device.name} is offline - Elvin's own agent on this PC is stopped (start it on "
                                   "the Devices page, This PC).")
        raise DeviceError(409, f"{device.name} is offline - start the Elvin agent on it.")
    caps = list(device.capabilities or [])
    if caps and action not in caps:
        if action == "network_info":
            raise DeviceError(409, f"{device.name} cannot read its network configuration: update the Elvin agent on "
                                   "it (version 1.1 or newer), or allow network_info in its policy.json.")
        if action == "run_console":
            raise DeviceError(409, f"{device.name} cannot run console commands: update the Elvin agent on it to "
                                   "version 1.4 or newer (Windows), or allow run_console / console.enabled in its "
                                   "policy.json.")
        if action == "open_document":
            raise DeviceError(409, f"{device.name} cannot open documents by name: update the Elvin agent on it to "
                                   "version 1.5 or newer, or allow open_document in its policy.json.")
        if action in ANDROID_ACTIONS:
            raise DeviceError(409, f"{device.name} cannot reach an Android phone: install Android platform-tools "
                                   "(adb) on it and update the Elvin agent to version 1.6 or newer (agent/README.md, "
                                   "\"Android phones\").")
        if action in ELEMENT_ACTIONS:
            raise DeviceError(409, f"{device.name} cannot run {action}: update the Elvin agent on it to version 1.3 "
                                   "or newer (UI Automation + stronger OCR), or allow it in its policy.json.")
        if action in ("focus_window", "list_windows"):
            if not window_checks(device):
                raise DeviceError(409, f"{device.name} {UPDATE_AGENT}.")
            raise DeviceError(409, f"{device.name} cannot run {action}: allow it in that device's policy.json "
                                   "(allow_commands), or install wmctrl / xdotool on Linux.")
        raise DeviceError(409, f"{device.name} cannot run {action} (missing dependency on that device, or not "
                               "allowed by its local policy file).")


def ensure_window_args(device: Device, action: str, args: dict[str, Any]) -> None:
    """``expect_window`` / ``window`` / ``region`` / ``find`` only go to agents that check them (agent 1.2+): an
    older agent would ignore them and type, press or click into whatever window has the focus."""
    used = [key for key in WINDOW_ARGS if args.get(key) not in (None, "", [])]
    if used and not window_checks(device):
        raise DeviceError(409, f"{device.name} {UPDATE_AGENT} - nothing was sent ({', '.join(used)}).")
    if action == "screenshot" and used and WINDOW_SHOT not in device_features(device):
        raise DeviceError(409, f"{device.name} cannot take a picture of one window: update the Elvin agent on it to "
                               "version 1.5 or newer.")


async def _send_to_device(device_id: int, event: str, data: dict[str, Any]) -> None:
    """Transport seam (tests replace it with an in-process fake agent)."""
    await sio.emit(event, data, room=f"device:{device_id}", namespace=NAMESPACE)


async def _record_refusal(device: Device, action: str, args: dict[str, Any], *, requested_by: str, error: str,
                          job_id: str | None, user_id: int | None) -> None:
    try:
        async with get_sessionmaker()() as db:
            row = DeviceCommand(device_id=device.id, action=action, args=_stored_args(action, args, 0),
                                status="refused", error=_clip(error, 1000), requested_by=requested_by[:64],
                                job_id=job_id, finished_at=_now())
            db.add(row)
            await db.commit()
            data = command_dict(row, device.name)
        await sync(user_id, "device_command", "create", row.id, data)
    except Exception:
        logger.debug("could not record refused command", exc_info=True)


async def _check_approval(approval_id: int, device_id: int, action: str, args: dict[str, Any]) -> None:
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id)
        used = (await db.execute(select(func.count()).select_from(DeviceCommand)
                                 .where(DeviceCommand.approval_id == approval_id))).scalar_one()
    payload = (appr.payload or {}) if appr else {}
    if (appr is None or appr.kind not in ("device.power", "device.claude_code", "device.command")
            or appr.status != "approved" or payload.get("device_id") != device_id or payload.get("action") != action
            or payload.get("args") != args):
        raise DeviceError(403, "This command does not match an approved request.")
    if used:
        raise DeviceError(409, "This approval was already used.")
    if not appr.requires_password and password_required(action, args, str(payload.get("requested_by") or "user")):
        raise DeviceError(403, "This command needs an approval with your password - nothing was done.")


async def _rate_limit(user_id: int | None) -> None:
    n = await incr_window(f"elvin-ace:devcmd:{user_id or 'any'}", 60)
    if n > LIMITS["device_commands_per_minute"]:
        raise DeviceError(429, f"Slow down: at most {LIMITS['device_commands_per_minute']} device commands per "
                               "minute.")


async def dispatch_command(device_id: int, action: str, args: dict[str, Any] | None = None, *,
                           requested_by: str = "user", user_id: int | None = None, approval_id: int | None = None,
                           job_id: str | None = None, on_progress: Callable[[str], Awaitable[None]] | None = None,
                           timeout_s: int | None = None) -> dict[str, Any]:
    """Validate and send a command; returns the command (status ``sent``). The result arrives as
    ``device.result`` (see :func:`wait_for_result`). Raises :class:`DeviceError` / :class:`ApprovalRequired`."""
    spec, args = validate_command(action, args)
    async with get_sessionmaker()() as db:
        device = await db.get(Device, device_id)
    if device is None:
        raise DeviceError(404, "Device not found.")
    try:
        ensure_ready(device, action)
        ensure_window_args(device, action, args)
    except DeviceError as exc:
        if device.kind == "agent":
            await _record_refusal(device, action, args, error=exc.detail, requested_by=requested_by, job_id=job_id,
                                  user_id=user_id)
        raise
    approval = needs_approval(action, args, requested_by)
    if approval and approval_id is None:
        raise ApprovalRequired(*approval)
    if approval_id is not None:
        await _check_approval(approval_id, device.id, action, args)
    await _rate_limit(user_id)
    timeout = int(timeout_s or spec.timeout_s)
    if action == "claude_code":
        timeout = int(args.get("timeout_s") or 900) + 60
    if action == "power":
        timeout = spec.timeout_s + int(args.get("delay_s") or 0)
    if action == "run_console":
        timeout = int(args.get("timeout_s") or spec.timeout_s) + 60
    async with get_sessionmaker()() as db:
        row = DeviceCommand(device_id=device.id, action=action, args=_stored_args(action, args, timeout),
                            status="sent", requested_by=requested_by[:64], approval_id=approval_id, job_id=job_id)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        data = command_dict(row, device.name)
    with contextlib.suppress(OSError):  # ids can be reused (SQLite): never serve an older command's screenshot
        screenshot_path(row.id).unlink(missing_ok=True)
    loop = asyncio.get_running_loop()
    _WAITERS[row.id] = loop.create_future()
    if on_progress is not None:
        _PROGRESS[row.id] = on_progress
    await log_activity(f"Connecting to device {device.name}…", level="step", source="devices", job_id=job_id)
    try:
        await _send_to_device(device.id, "device.command", {
            "id": row.id, "action": action, "args": args, "approved": approval_id is not None,
            "approval_id": approval_id, "timeout_s": timeout, "requested_by": requested_by})
    except Exception as exc:
        await _finish(row.id, status="error", error=f"could not reach the device: {exc}")
        raise DeviceError(502, f"Could not reach {device.name}.") from exc
    await log_activity(f"{device.name}: {describe(action, args)}", source="devices", job_id=job_id)
    await sync(user_id, "device_command", "create", row.id, data)
    task = loop.create_task(_expire_later(row.id, timeout))
    _WATCHERS.add(task)
    task.add_done_callback(_WATCHERS.discard)
    return {**data, "timeout_s": timeout}


async def _expire_later(command_id: int, timeout: float) -> None:
    await asyncio.sleep(timeout)
    await _finish(command_id, status="timeout", error=f"no answer from the device within {int(timeout)} s",
                  only_if_open=True)


def _resolve(fut: asyncio.Future | None, value: dict[str, Any]) -> None:
    if fut is None:
        return

    def _set() -> None:
        if not fut.done():
            fut.set_result(value)

    try:
        loop = fut.get_loop()
        if loop.is_closed():
            return
        if loop is asyncio.get_running_loop():
            _set()
        else:
            loop.call_soon_threadsafe(_set)
    except RuntimeError:
        with contextlib.suppress(RuntimeError):
            fut.get_loop().call_soon_threadsafe(_set)


async def _finish(command_id: int, *, status: str, result: dict[str, Any] | None = None, error: str | None = None,
                  only_if_open: bool = False, device_id: int | None = None) -> dict[str, Any] | None:
    async def write(db: AsyncSession) -> tuple[str, Any]:
        row = await db.get(DeviceCommand, command_id)
        if row is None:
            return "missing", None
        if device_id is not None and row.device_id != device_id:
            logger.warning("device %s tried to answer command %s of device %s", device_id, command_id, row.device_id)
            return "missing", None
        if row.status not in ("pending", "sent"):
            return "closed", command_dict(row, full=True)
        row.status = status
        row.result = result
        row.error = _clip(error, 4000) if error else None
        row.finished_at = _now()
        await db.commit()
        device = await db.get(Device, row.device_id)
        return "done", (device.name if device else f"device {row.device_id}", command_dict(row, None, full=True))

    outcome, value = await _with_retry(write)
    if outcome == "missing":
        return None
    if outcome == "closed":
        return None if only_if_open or device_id is not None else value
    name, data = value
    data["device_name"] = name
    fut = _WAITERS.pop(command_id, None)
    _PROGRESS.pop(command_id, None)
    _LOG_BUDGET.pop(command_id, None)
    public = {k: v for k, v in data.items() if k != "result"}
    await sync(None, "device_command", "update", command_id, public)
    if status == "ok":
        await log_activity(f"{name}: done - {data['summary']}", level="ok", source="devices", job_id=data["job_id"])
    else:
        await log_activity(f"{name}: {data['action']} {status} - {data['summary']}", level="warn" if status in
                           ("timeout", "cancelled") else "error", source="devices", job_id=data["job_id"])
    if data["action"] == "screenshot" or (result or {}).get("image"):
        await _prune_screenshots()
    _resolve(fut, data)  # last: the waiting caller resumes only after every write for this command is done
    return data


async def wait_for_result(command_id: int, timeout: float) -> dict[str, Any]:
    """Wait for the agent's answer (in-process future, with a database poll as fallback)."""
    deadline = time.monotonic() + max(0.1, timeout)
    fut = _WAITERS.get(command_id)
    if fut is not None and fut.get_loop() is not asyncio.get_running_loop():
        fut = None  # created on another event loop (tests, other thread): poll the database instead
    while True:
        remaining = deadline - time.monotonic()
        if fut is not None and not fut.done():
            try:
                return await asyncio.wait_for(asyncio.shield(fut), timeout=max(0.05, min(1.0, remaining)))
            except TimeoutError:
                pass
        elif fut is not None and fut.done():
            return fut.result()
        async with get_sessionmaker()() as db:
            row = await db.get(DeviceCommand, command_id)
            if row is None:
                raise DeviceError(404, "Command not found.")
            if row.status not in ("pending", "sent"):
                device = await db.get(Device, row.device_id)
                return command_dict(row, device.name if device else None, full=True)
        if time.monotonic() >= deadline:
            data = await _finish(command_id, status="timeout", error="no answer from the device in time",
                                 only_if_open=True)
            if data is None:
                async with get_sessionmaker()() as db:
                    row = await db.get(DeviceCommand, command_id)
                    return command_dict(row, full=True) if row else {"status": "timeout"}
            return data
        if fut is None:
            await asyncio.sleep(min(0.25, max(0.01, remaining)))


async def run_command(device_id: int, action: str, args: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """Dispatch and wait for the result (used by tools and skills)."""
    sent = await dispatch_command(device_id, action, args, **kwargs)
    return await wait_for_result(sent["id"], float(sent["timeout_s"]) + 2)


def _store_image(command_id: int, b64: Any) -> tuple[str, int, int] | None:
    """Decode, sanitise (re-encode with Pillow) and store a screenshot. Returns (url, width, height)."""
    if not isinstance(b64, str) or len(b64) > SCREENSHOT_MAX_BYTES * 4 // 3 + 16:
        return None
    try:
        raw = base64.b64decode(b64.split(",", 1)[-1], validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) > SCREENSHOT_MAX_BYTES or not raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return None
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = 60_000_000
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            clean = img.convert("RGB")
        out = io.BytesIO()
        clean.save(out, "JPEG", quality=82, optimize=True)
    except Exception:  # noqa: BLE001 - not a real image: refuse it
        logger.warning("device screenshot for command %s is not a valid image", command_id)
        return None
    path = screenshot_path(command_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(out.getvalue())
    return f"/api/devices/commands/{command_id}/image", clean.width, clean.height


def screenshot_path(command_id: int) -> Path:
    return get_settings().DATA_DIR / "devices" / "screenshots" / f"{int(command_id)}.jpg"


async def _prune_screenshots() -> None:
    folder = get_settings().DATA_DIR / "devices" / "screenshots"
    try:
        files = sorted(folder.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in files[SCREENSHOT_KEEP:]:
        with contextlib.suppress(OSError):
            old.unlink()


def _clean_result(command_id: int, result: Any) -> dict[str, Any]:
    """Size-capped copy of an agent result; an embedded screenshot is sanitised and stored on disk."""
    data = dict(result) if isinstance(result, dict) else {"value": result}
    image = data.pop("image_b64", None)
    data.pop("image", None)  # only the server sets image URLs (an agent must not make browsers load other URLs)
    if image is not None:
        stored = _store_image(command_id, image)
        if stored:
            data["image"], data["width"], data["height"] = stored
        else:
            data["image_error"] = "the device sent an invalid image"
    text = json.dumps(data, default=str)
    if len(text) > RESULT_MAX_CHARS:
        for key in ("tail", "lines", "processes", "output", "text"):
            if isinstance(data.get(key), list):
                data[key] = data[key][-50:]
            elif isinstance(data.get(key), str):
                data[key] = data[key][-20000:]
        text = json.dumps(data, default=str)
        if len(text) > RESULT_MAX_CHARS:
            data = {"truncated": True, "preview": text[:20000]}
    return data


async def handle_result(sid: str, data: Any) -> bool:
    """``device.result`` from an agent: ``{id, ok, status?, result?, error?}``."""
    device_id = _SID_DEVICE.get(sid)
    if device_id is None or not isinstance(data, dict):
        return False
    try:
        command_id = int(data.get("id"))
    except (TypeError, ValueError):
        return False
    async with get_sessionmaker()() as db:
        row = await db.get(DeviceCommand, command_id)
    if row is None or row.device_id != device_id or row.status not in ("pending", "sent"):
        return False  # unknown, finished, or another device's command: ignored (nothing is stored)
    status = data.get("status")
    if status not in ("ok", "error", "refused", "cancelled"):
        status = "ok" if data.get("ok") else "error"
    result = None
    if data.get("result") is not None:
        result = await asyncio.to_thread(_clean_result, command_id, data.get("result"))
    error = None if status == "ok" else _clip(data.get("error") or "the device reported a failure", 2000)
    if status == "ok" and result and result.get("image_error"):
        status, error = "error", result["image_error"]
    finished = await _finish(command_id, status=status, result=result, error=error, device_id=device_id)
    return finished is not None


async def handle_progress(sid: str, data: Any) -> bool:
    """``device.progress`` from an agent: ``{id, message, level?}`` -> terminal + live UI (+ the waiting tool)."""
    device_id = _SID_DEVICE.get(sid)
    if device_id is None or not isinstance(data, dict):
        return False
    try:
        command_id = int(data.get("id"))
    except (TypeError, ValueError):
        return False
    message = _clip(str(data.get("message") or "").replace("\r", " "), 400)
    if not message:
        return False
    level = data.get("level") if data.get("level") in ("info", "step", "warn", "error", "ok") else "info"
    async with get_sessionmaker()() as db:
        row = await db.get(DeviceCommand, command_id)
        device = await db.get(Device, device_id)
    if row is None or row.device_id != device_id or row.status not in ("pending", "sent"):
        return False
    name = device.name if device else f"device {device_id}"
    await emit_user(None, "device.progress", {"command_id": command_id, "device_id": device_id, "device_name": name,
                                              "action": row.action, "message": message, "level": level,
                                              "t": time.time()})
    now = time.monotonic()
    window, count = _LOG_BUDGET.get(command_id, (now, 0))
    if now - window > 1.0:
        window, count = now, 0
    if count < 5:
        _LOG_BUDGET[command_id] = (window, count + 1)
        await log_activity(f"{name}: {message}", level=level, source="devices", job_id=row.job_id)
    callback = _PROGRESS.get(command_id)
    if callback is not None:
        with contextlib.suppress(Exception):
            await callback(f"{name}: {message}")
    return True


async def cancel_command(command_id: int, *, by: str = "user") -> dict[str, Any] | None:
    async with get_sessionmaker()() as db:
        row = await db.get(DeviceCommand, command_id)
    if row is None:
        raise DeviceError(404, "Command not found.")
    if row.status not in ("pending", "sent"):
        return None
    with contextlib.suppress(Exception):
        await _send_to_device(row.device_id, "device.cancel", {"id": command_id})
    return await _finish(command_id, status="cancelled", error=f"cancelled by the {by}", only_if_open=True)


async def sweep_commands() -> int:
    """Time out commands whose deadline passed, and fail those whose device went away (safety net)."""
    now = _now()
    n = 0
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(DeviceCommand).where(DeviceCommand.status.in_(("pending", "sent")))
                                 .limit(200))).scalars().all()
        devices = {d.id: d for d in (await db.execute(select(Device))).scalars().all()}
    for row in rows:
        created = _aware(row.created_at) or now
        deadline = created + timedelta(seconds=int((row.args or {}).get("_timeout_s") or 60) + 5)
        device = devices.get(row.device_id)
        gone = device is None or (not device.online and not _DEVICE_SIDS.get(row.device_id)
                                  and (now - created).total_seconds() > OFFLINE_GRACE_S)
        if now > deadline:
            if await _finish(row.id, status="timeout", error="no answer from the device in time", only_if_open=True):
                n += 1
        elif gone and await _finish(row.id, status="error", error="the device went offline", only_if_open=True):
            n += 1
    return n


async def sweep_devices() -> int:
    """Devices marked online without a live socket here and without a recent heartbeat -> offline."""
    cutoff = _now() - timedelta(seconds=HEARTBEAT_STALE_S)

    async def write(db: AsyncSession) -> list[dict[str, Any]]:
        changed = []
        rows = (await db.execute(select(Device).where(Device.online.is_(True)))).scalars().all()
        for row in rows:
            last = _aware(row.last_seen_at)
            if not _DEVICE_SIDS.get(row.id) and (last is None or last < cutoff):
                row.online = False
                changed.append(row)
        if changed:
            await db.commit()
        return [device_dict(r) for r in changed]

    data = await _with_retry(write)
    for item in data:
        await sync(None, "device", "update", item["id"], item)
        await emit_user(None, "device.status", _status(item))
    return len(data)


async def mark_all_offline() -> None:
    """At startup nobody is connected yet."""
    async with get_sessionmaker()() as db:
        await db.execute(update(Device).where(Device.online.is_(True)).values(online=False))
        await db.commit()


async def touch_sessions() -> int:
    """Browser sessions with an open tab are 'seen now' (UserSession.last_seen_at)."""
    from app.services.realtime import PRESENCE

    ids = {info.get("session_id") for info in list(PRESENCE.values()) if info.get("session_id")}
    if not ids:
        return 0
    async with get_sessionmaker()() as db:
        res = await db.execute(update(UserSession).where(UserSession.id.in_(ids)).values(last_seen_at=_now()))
        await db.commit()
    return res.rowcount or 0


# =============================================================================== approvals
def _approval_text(device: Device, action: str, args: dict[str, Any], requested_by: str,
                   reason: str) -> tuple[str, str, dict[str, Any]]:
    who = "the AI" if not requested_by.startswith("user") else "you (Devices page)"
    where = f"**{device.name}** ({device.os or 'unknown OS'}, {device.last_ip or '?'})"
    if action == "power":
        verb = {"shutdown": "Shut down", "restart": "Restart", "sleep": "Put to sleep", "lock": "Lock"}[args["action"]]
        title = f"{verb} {device.name}"
        summary = (f"{verb} {where}, requested by {who}.\n\nWhere possible the device shows a "
                   "30-second countdown that can still be cancelled there or from the Devices page. Unsaved work on "
                   "that computer may be lost.")
        preview = {"items": [f"Device: {device.name}", f"Action: {args['action']}", f"Requested by: {who}",
                             "The device's local policy must also allow power actions."]}
    elif action == "claude_code":
        title = f"Run Claude Code on {device.name}"
        summary = (f"Run `claude -p` on {where} in the allow-listed folder `{_clip(args['folder'], 200)}`, requested "
                   f"by {who}. Claude Code may read and edit files in that folder (no shell unless the device's "
                   "policy allows it). Output streams back to the terminal.")
        preview = {"text": args["instruction"]}
    elif action == "run_console":
        shown = " ".join([args["program"], *args.get("args", [])])
        title = f"Run “{_clip(shown, 60)}” on {device.name}"
        summary = (f"{reason}\n\nRun `{_clip(shown, 120)}` on {where}, requested by {who}"
                   + (" - as administrator: Windows shows its UAC prompt on that computer and nothing runs until "
                      "someone approves it there" if args.get("elevated") else "")
                   + ". Only this allow-listed command runs (no shell); its output and exit code come back here.")
        preview = {"items": [f"Device: {device.name}", f"Command: {shown}",
                             f"Administrator (UAC): {'yes' if args.get('elevated') else 'no'}",
                             f"Time limit: {int(args.get('timeout_s') or 0) // 60 or 1} min"]}
    else:
        title = f"{ACTIONS[action].label} on {device.name}"
        summary = f"{reason}\n\nDevice: {where}. Requested by {who}."
        detail = describe(action, args)
        if action == "type_text" and not args.get("secret"):  # control keys spelled out (\n, \r, \t ...)
            detail += f": “{_clip(_visible(args['text']), 300)}”" + (" then Enter" if args.get("enter") else "")
        preview = {"items": [detail]}
    return title, summary, preview


async def request_approval(device: Device, action: str, args: dict[str, Any], *, requested_by: str = "ai",
                           reason: str | None = None, risk: str | None = None, job_id: str | None = None,
                           chat_id: int | None = None, skill: str | None = None,
                           user_id: int | None = None) -> Approval:
    """Create the approval for a device command (the dialog appears on every logged-in device)."""
    spec, args = validate_command(action, args)
    ensure_ready(device, action)
    ensure_window_args(device, action, args)
    found = needs_approval(action, args, requested_by)
    reason = reason or (found[0] if found else "Confirm this device action.")
    risk = risk or (found[1] if found else spec.risk)
    kind = _approval_kind(action)
    title, summary, preview = _approval_text(device, action, args, requested_by, reason)
    # power, and critical commands like the AI locking the screen with a hotkey: the password, like device.power
    password = risk == "critical" or password_required(action, args, requested_by)
    appr = await create_approval(kind, title, summary, payload={"device_id": device.id, "action": action,
                                                                "args": args, "requested_by": requested_by},
                                 preview=preview, risk=risk, job_id=job_id, chat_id=chat_id,
                                 skill=skill, user_id=user_id, ttl_s=APPROVAL_WAIT_S,
                                 requires_password=True if password else None)
    await log_activity(f"{device.name}: waiting for your approval ({ACTIONS[action].label.lower()})", level="warn",
                       source="devices", job_id=job_id)
    return appr


def _approval_kind(action: str) -> str:
    return {"power": "device.power", "claude_code": "device.claude_code"}.get(action, "device.command")


def password_required(action: str, args: dict[str, Any], requested_by: str = "ai") -> bool:
    """Whether the approval of this command must carry the password: power actions (``device.power``) and other
    critical ones (the AI locking the screen with a hotkey). Expects validated arguments."""
    found = needs_approval(action, args, requested_by)
    return _approval_kind(action) in PASSWORD_KINDS or bool(found and found[1] == "critical")


async def record_preapproved(device: Device, action: str, args: dict[str, Any], *, via_approval_id: int,
                             requested_by: str = "ai", chat_id: int | None = None,
                             skill: str | None = None) -> Approval:
    """The user already approved this exact tool call in the chat (planner approval ``via_approval_id``): record the
    device approval as approved instead of asking a second time.

    A command that needs the password (:func:`password_required`) only counts as pre-approved when the chat
    approval asked for the password too. Otherwise - e.g. ``device.command`` with action ``power`` on a plan step
    marked ``confirm``, which the chat confirms with a plain yes - a normal stand-alone approval WITH the password
    is created and returned still ``pending``: :func:`execute_approved` then reports ``awaiting_approval`` and the
    command runs only after the user approves it with the password."""
    spec, args = validate_command(action, args)
    ensure_ready(device, action)
    ensure_window_args(device, action, args)
    found = needs_approval(action, args, requested_by)
    kind = _approval_kind(action)
    password = password_required(action, args, requested_by)
    if password:
        async with get_sessionmaker()() as db:
            via = await db.get(Approval, via_approval_id)
        if via is None or not via.requires_password:
            await log_activity(f"{device.name}: the chat approval #{via_approval_id} did not ask for the password - "
                               "asking again with the password", level="warn", source="devices")
            return await request_approval(device, action, args, requested_by=requested_by, chat_id=chat_id,
                                          skill=skill)
    title, summary, preview = _approval_text(device, action, args, requested_by, found[0] if found else "")
    now = _now()
    async with get_sessionmaker()() as db:
        appr = Approval(kind=kind, title=title[:200], summary=f"{summary}\n\nApproved in the chat (approval "
                        f"#{via_approval_id}).", payload={"device_id": device.id, "action": action, "args": args,
                                                         "requested_by": requested_by, "via": via_approval_id},
                        preview=preview, risk=found[1] if found else spec.risk,
                        requires_password=password,  # True = the chat approval checked the password
                        double_confirm=False, status="approved", chat_id=chat_id, skill=skill,
                        decided_at=now, decided_by=f"chat approval #{via_approval_id}"[:120],
                        expires_at=now + timedelta(seconds=APPROVAL_WAIT_S))
        db.add(appr)
        await db.commit()
        await db.refresh(appr)
    await audit("approval.approved", kind, {"id": appr.id, "via": via_approval_id, "title": appr.title})
    return appr


async def execute_approved(appr: Approval, *, user_id: int | None = None, wait: bool = False,
                           on_progress: Callable[[str], Awaitable[None]] | None = None) -> dict[str, Any]:
    if appr.status == "pending":  # record_preapproved asked again (with the password): nothing runs yet
        message = (f"Waiting for your approval with your password: {appr.title}. Nothing has been done yet - it runs "
                   "as soon as you approve it.")
        return {"id": None, "status": "awaiting_approval", "approval_id": appr.id, "summary": message,
                "error": message, "result": {"approval_id": appr.id, "requires_password": bool(appr.requires_password)}}
    payload = appr.payload or {}
    kwargs = {"requested_by": str(payload.get("requested_by") or "user"), "user_id": user_id, "approval_id": appr.id,
              "job_id": appr.job_id, "on_progress": on_progress}
    if wait:
        return await run_command(int(payload["device_id"]), payload["action"], payload.get("args") or {}, **kwargs)
    return await dispatch_command(int(payload["device_id"]), payload["action"], payload.get("args") or {}, **kwargs)


@approval_executor("device.power")
@approval_executor("device.claude_code")
@approval_executor("device.command")
async def _execute_device_approval(db: AsyncSession, appr: Approval) -> dict[str, Any]:
    """Runs right after the user approves (stand-alone approvals): sends the command, does not wait for it."""
    try:
        sent = await execute_approved(appr)
    except DeviceError as exc:
        return {"ok": False, "error": exc.detail}
    return {"ok": True, "command_id": sent["id"], "status": sent["status"],
            "message": "Sent to the device - the result appears on the Devices page."}


# =============================================================================== blocking
async def block_device(db: AsyncSession, device_id: int, *, reason: str = "", by: str = "user",
                       user_id: int | None = None) -> Device:
    res = await db.execute(update(Device).where(Device.id == device_id).values(
        blocked=True, blocked_reason=_clip(reason or f"blocked by the {by}", 300), online=False))
    await db.commit()
    if (res.rowcount or 0) == 0:
        raise DeviceError(404, "Device not found.")
    device = await db.get(Device, device_id, populate_existing=True)
    await db.commit()
    data = device_dict(device)
    await kick_device(device_id, "blocked")
    open_cmds = (await db.execute(select(DeviceCommand.id).where(
        DeviceCommand.device_id == device_id, DeviceCommand.status.in_(("pending", "sent"))))).all()
    await db.commit()  # end this read before other sessions write (SQLite cannot upgrade a stale snapshot)
    for (cmd_id,) in open_cmds:
        await _finish(cmd_id, status="error", error="the device was blocked", only_if_open=True)
    await sync(user_id, "device", "update", device_id, data)
    await emit_user(None, "device.status", _status(data))
    await audit("device.block", device.name, {"device_id": device_id, "reason": device.blocked_reason, "by": by},
                actor=by[:32])
    await notify("Device blocked", f"{device.name} can no longer connect to Elvin Ace.", level="warn",
                 kind="security", link="/devices")
    await log_activity(f"Device {device.name} blocked ({by})", level="warn", source="devices")
    return device


async def unblock_device(db: AsyncSession, device_id: int, *, by: str = "user", user_id: int | None = None) -> Device:
    res = await db.execute(update(Device).where(Device.id == device_id).values(blocked=False, blocked_reason=None))
    await db.commit()
    if (res.rowcount or 0) == 0:
        raise DeviceError(404, "Device not found.")
    device = await db.get(Device, device_id, populate_existing=True)
    await db.commit()
    data = device_dict(device)
    await sync(user_id, "device", "update", device_id, data)
    await audit("device.unblock", device.name, {"device_id": device_id, "by": by}, actor=by[:32])
    await log_activity(f"Device {device.name} unblocked", level="ok", source="devices")
    return device


#: Shown with every browser block (API answer, Devices page, notification): blocking is per browser / network.
BLOCK_NOTICE = ("A device that knows the password can still sign in from a different network (another IP "
                "address). If it may know the password, change ADMIN_PASSWORD in .env and restart Elvin Ace - "
                "that signs every device out.")
_HOST_CACHE: dict[str, Any] = {"t": 0.0, "ips": set()}


def host_ips() -> set[str]:
    """Every address of this PC (cached for a minute): blocking one would lock the app out of its own computer."""
    if time.monotonic() - _HOST_CACHE["t"] < 60:
        return set(_HOST_CACHE["ips"])
    found: set[str] = set()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.add(norm_ip(str(info[4][0])))
    for family, probe in ((socket.AF_INET, ("192.0.2.1", 9)), (socket.AF_INET6, ("2001:db8::1", 9))):
        with contextlib.suppress(OSError), socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect(probe)  # documentation address: no packet is sent, only the route is looked up
            found.add(norm_ip(sock.getsockname()[0]))
    found.discard("")
    _HOST_CACHE.update(t=time.monotonic(), ips=found)
    return set(found)


def this_pc_ip(ip: str | None) -> str | None:
    """Why ``ip`` may never be blocked (it is this PC), else ``None``."""
    try:
        addr = ipaddress.ip_address(norm_ip(ip))
    except ValueError:
        return None
    if addr.is_loopback or addr.is_unspecified:
        return "it is this PC (loopback)"
    if str(addr) in host_ips():
        return "it is this PC's own address"
    return None


def _spellings(ip: str) -> list[str]:
    """How an address may have been stored (sessions keep the raw peer address, e.g. ``::ffff:192.168.0.5``)."""
    out = [ip]
    with contextlib.suppress(ValueError):
        if isinstance(ipaddress.ip_address(ip), ipaddress.IPv4Address):
            out.append(f"::ffff:{ip}")
    return out


async def ip_block_plan(db: AsyncSession, ip: str | None, *, client_id: str | None,
                        by_ip: bool | None = None) -> tuple[str | None, str | None]:
    """The IP address to block together with a browser: ``(ip or None, note explaining a skipped IP)``.

    ``by_ip=None`` (the default) blocks the browser's IP as well - so it cannot come back with a fresh cookie jar -
    unless it is this PC (loopback / one of its own addresses: never blocked) or other signed-in browsers use the
    same address (they would be locked out too). ``True`` blocks a shared address as well (never this PC);
    ``False`` blocks the browser (client id) only."""
    if by_ip is False:
        return None, "Only this browser was blocked: its IP address was left open, as you chose."
    if not ip:
        return None, "No IP address is known for this browser: only the browser itself was blocked."
    try:
        ipaddress.ip_address(norm_ip(ip))
    except ValueError:
        return None, f"“{_clip(ip, 40)}” is not an IP address: only the browser itself was blocked."
    ip = norm_ip(ip)
    why = this_pc_ip(ip)
    if why:
        return None, (f"The IP address {ip} was not blocked because {why}: Elvin Ace never locks out the computer it "
                      "runs on.")
    if by_ip is None:
        others = int((await db.execute(select(func.count()).select_from(UserSession).where(
            UserSession.ip.in_(_spellings(ip)), UserSession.expires_at > _now(),
            or_(UserSession.client_id.is_(None), UserSession.client_id != (client_id or ""))))).scalar_one())
        await db.commit()  # end the read transaction
        if others:
            return None, (f"The IP address {ip} was not blocked: {others} other signed-in browser(s) use it too "
                          "(maybe yours) and would be locked out as well. Block it explicitly to include them.")
    return ip, None


async def block_client(db: AsyncSession, *, client_id: str | None = None, ip: str | None = None, label: str = "",
                       reason: str = "", by: str = "user", user_id: int | None = None,
                       ip_note: str | None = None) -> dict[str, Any]:
    """Block a browser device: BlockedClient row (client id and/or IP) + its sessions revoked + their sockets kicked
    + agents at that IP kicked + blocklist refresh. An ``ip`` that is this PC is refused; :func:`ip_block_plan`
    decides whether a browser's IP is blocked with it (``ip_note`` says why not)."""
    from app.services.admin_auth import refresh_blocklist
    from app.services.realtime import disconnect_client, disconnect_sessions

    client_id = (client_id or "").strip() or None
    ip = (ip or "").strip() or None
    if not client_id and not ip:
        raise DeviceError(400, "Nothing to block (no client id or IP).")
    if ip:
        try:
            ipaddress.ip_address(norm_ip(ip))
        except ValueError as exc:
            raise DeviceError(400, "Invalid IP address.") from exc
        ip = norm_ip(ip)
        if _is_loopback(ip):
            raise DeviceError(400, "Refused: blocking 127.0.0.1 would lock this PC out of its own app - block the "
                                   "browser (client) instead.")
        if this_pc_ip(ip):
            raise DeviceError(400, f"Refused: {ip} is this PC's own address - blocking it would lock this PC out of "
                                   "its own app. Block the browser (client) instead.")
    same = []
    conditions = []
    if client_id:
        same.append(BlockedClient.client_id == client_id)
        conditions.append(UserSession.client_id == client_id)
    if ip:
        same.append(BlockedClient.ip == ip)
        conditions.append(UserSession.ip.in_(_spellings(ip)))
    rows = list((await db.execute(select(BlockedClient).where(or_(*same)))).scalars().all())
    revoked_ids = list((await db.execute(select(UserSession.id).where(or_(*conditions)))).scalars().all())
    await db.commit()  # end the read transaction; the writes below start a write-first one
    revoked = await db.execute(delete(UserSession).where(or_(*conditions)))
    entry = next((r for r in rows if r.client_id in (None, client_id) and r.ip in (None, ip)), None)
    if entry is None:
        entry = BlockedClient(client_id=client_id, ip=ip, label=_clip(label, 200), reason=_clip(reason, 300))
        db.add(entry)
    else:  # one entry per blocked browser: add what is new (its IP ...), so unblocking it clears everything
        entry.client_id = entry.client_id or client_id
        entry.ip = entry.ip or ip
        entry.reason = entry.reason or _clip(reason, 300)
    await db.commit()
    revoked_count = revoked.rowcount or 0
    await refresh_blocklist(db)
    same_ip = list((await db.execute(select(Device.id).where(Device.last_ip.in_(_spellings(ip))))).scalars().all()) \
        if ip else []
    await db.commit()  # end the read transaction before other sessions write
    kicked = await disconnect_sessions(revoked_ids, "blocked") + await disconnect_client(client_id, ip)
    agents = 0
    for device_id in same_ip:
        agents += await kick_device(device_id, "blocked network address")
    blocked_ip = entry.ip
    data = {"id": entry.id, "client_id": _mask(entry.client_id), "ip": blocked_ip, "ip_blocked": bool(blocked_ip),
            "ip_note": None if blocked_ip else ip_note, "label": entry.label, "reason": entry.reason,
            "sessions_revoked": revoked_count, "sockets_closed": kicked, "agents_closed": agents,
            "notice": BLOCK_NOTICE}
    await sync(user_id, "device_block", "create", entry.id, data)
    await sync(user_id, "device_session", "delete", None, {"count": revoked_count})
    await audit("client.block", label or ip or _mask(client_id), {"ip": blocked_ip, "by": by,
                                                                  "sessions": revoked_count}, actor=by[:32])
    where = f" and its IP address {blocked_ip}" if blocked_ip else ""
    await notify("Browser blocked", f"{label or blocked_ip or 'A browser'}{where} can no longer use Elvin Ace "
                                    f"({revoked_count} session(s) signed out). {BLOCK_NOTICE}", level="warn",
                 kind="security", link="/devices")
    await log_activity(f"Blocked {label or blocked_ip or 'a browser'}{' (IP ' + blocked_ip + ')' if blocked_ip else ''}"
                       f" - {revoked_count} session(s) revoked", level="warn", source="devices")
    return data


async def unblock_client(db: AsyncSession, blocked_id: int, *, by: str = "user", user_id: int | None = None) -> bool:
    from app.services.admin_auth import refresh_blocklist

    row = await db.get(BlockedClient, blocked_id)
    if row is None:
        return False
    label = row.label or row.ip or "browser"
    await db.commit()
    await db.execute(delete(BlockedClient).where(BlockedClient.id == blocked_id))
    await db.commit()
    await refresh_blocklist(db)
    await db.commit()
    await sync(user_id, "device_block", "delete", blocked_id)
    await audit("client.unblock", label, {"by": by}, actor=by[:32])
    await log_activity(f"Unblocked {label}", level="ok", source="devices")
    return True


async def signout_session(db: AsyncSession, session_id: str, *, user_id: int | None = None) -> dict[str, Any]:
    """Stop one browser session (sign it out) without blocking the browser: its live sockets are closed too."""
    from app.services.realtime import disconnect_sessions

    row = await db.get(UserSession, session_id)
    if row is None:
        raise DeviceError(404, "Session not found (already signed out?).")
    label = row.device_label or "browser"
    await db.commit()
    await db.execute(delete(UserSession).where(UserSession.id == session_id))
    await db.commit()
    kicked = await disconnect_sessions([session_id], "signed out")
    await sync(user_id, "device_session", "delete", session_id[:12])
    await audit("session.signout", label, {"ip": row.ip})
    await log_activity(f"Signed out {label} ({row.ip})", level="warn", source="devices")
    return {"ok": True, "sockets_closed": kicked}


def _mask(client_id: str | None) -> str | None:
    return f"{client_id[:6]}…" if client_id else None


async def list_sessions(db: AsyncSession, user_id: int, *, current_id: str | None, offset: int = 0,
                        limit: int = 30) -> tuple[list[dict[str, Any]], bool]:
    now = _now()
    rows = (await db.execute(
        select(UserSession).where(UserSession.user_id == user_id, UserSession.expires_at > now)
        .order_by(case((UserSession.id == (current_id or ""), 0), else_=1),
                  UserSession.last_seen_at.desc().nulls_last(), UserSession.created_at.desc())
        .offset(offset).limit(limit + 1))).scalars().all()
    presence = presence_list(user_id)
    by_client: dict[str, int] = {}
    for p in presence:
        if p.get("client_id"):
            by_client[p["client_id"]] = by_client.get(p["client_id"], 0) + int(p.get("tabs") or 1)
    blocked = _BLOCKED["client"]
    items = []
    for row in rows[:limit]:
        tabs = by_client.get(row.client_id or "", 0)
        items.append({
            "id": row.id, "label": row.device_label or _ua_label(row.user_agent), "ip": row.ip,
            "client": _mask(row.client_id), "current": row.id == current_id, "online": tabs > 0, "tabs": tabs,
            "blocked": bool(row.client_id and row.client_id in blocked),
            "created_at": _iso(row.created_at), "last_seen_at": _iso(row.last_seen_at or row.created_at),
            "expires_at": _iso(row.expires_at),
        })
    return items, len(rows) > limit


def _ua_label(ua: str | None) -> str:
    from app.services.realtime import _label

    return _label(ua or "")


async def list_blocked(db: AsyncSession, offset: int = 0, limit: int = 30) -> tuple[list[dict[str, Any]], bool]:
    clients = (await db.execute(select(BlockedClient).order_by(BlockedClient.id.desc()))).scalars().all()
    devices = (await db.execute(select(Device).where(Device.blocked.is_(True)).order_by(Device.name))).scalars().all()
    items = [{"type": "device", "id": d.id, "label": d.name, "detail": f"{d.kind} · {d.os or '?'}",
              "reason": d.blocked_reason, "created_at": _iso(d.updated_at)} for d in devices]
    items += [{"type": "client", "id": c.id, "label": c.label or (c.ip or "browser"),
               "detail": " · ".join(x for x in (f"IP {c.ip}" if c.ip else "", f"client {_mask(c.client_id)}"
                                               if c.client_id else "") if x),
               "reason": c.reason, "created_at": _iso(c.created_at)} for c in clients]
    return items[offset:offset + limit], len(items) > offset + limit


@approval_executor("device.block")
async def _execute_block(db: AsyncSession, appr: Approval) -> dict[str, Any]:
    """The AI's block / sign-out request, after the user said yes (own session: the caller's must not span the
    audit / notification writes done here)."""
    async with get_sessionmaker()() as own:
        return await perform_block(own, appr.payload or {}, by="ai (approved)")


async def perform_block(db: AsyncSession, payload: dict[str, Any], *, by: str,
                        user_id: int | None = None) -> dict[str, Any]:
    target = payload.get("target")
    reason = str(payload.get("reason") or "")
    try:
        if target == "device":
            device = await block_device(db, int(payload["device_id"]), reason=reason, by=by, user_id=user_id)
            return {"ok": True, "blocked": "device", "name": device.name}
        if target == "session":
            row = await db.get(UserSession, str(payload.get("session_id") or ""))
            if row is None:
                return {"ok": False, "error": "that browser session no longer exists"}
            if payload.get("mode") == "signout":
                await signout_session(db, row.id, user_id=user_id)
                return {"ok": True, "signed_out": True, "label": row.device_label}
            by_ip = payload.get("by_ip")  # absent: its IP is blocked too, unless that is this PC or shared
            ip, note = await ip_block_plan(db, row.ip, client_id=row.client_id,
                                           by_ip=by_ip if isinstance(by_ip, bool) else None)
            data = await block_client(db, client_id=row.client_id, ip=ip, label=row.device_label or "",
                                      reason=reason, by=by, user_id=user_id, ip_note=note)
            return {"ok": True, "blocked": "browser", **data}
        if target == "client":
            data = await block_client(db, client_id=payload.get("client_id"), ip=payload.get("ip"),
                                      label=str(payload.get("label") or ""), reason=reason, by=by, user_id=user_id)
            return {"ok": True, "blocked": "browser", **data}
    except DeviceError as exc:
        return {"ok": False, "error": exc.detail}
    return {"ok": False, "error": "unknown block target"}


# =============================================================================== browser extension routing
def on_extension_event(fn: Callable[[int, str, Any], Awaitable[Any]]) -> Callable[[int, str, Any], Awaitable[Any]]:
    """Subscribe to ``ext.*`` events from paired browser extensions: ``async fn(device_id, event, data)``."""
    if fn not in _EXT_HANDLERS:
        _EXT_HANDLERS.append(fn)
    return fn


def _bridge() -> Any:
    try:
        import importlib

        return importlib.import_module("app.services.browser.extension_bridge")
    except ImportError:
        return None


async def route_extension_event(sid: str, event: str, data: Any) -> Any:
    """Route ``ext.result`` / ``ext.event`` / ``ext.hello`` from an extension to the browser module's bridge."""
    device_id = _SID_DEVICE.get(sid)
    if device_id is None:
        return {"ok": False, "error": "not authenticated"}
    if isinstance(data, dict):
        request_id = str(data.get("request_id") or data.get("id") or "")
        fut = _EXT_WAITERS.pop(request_id, None) if request_id else None
        if fut is not None:
            _resolve(fut, data)
    answer: Any = {"ok": True}
    bridge = _bridge()
    for name in ("handle_device_event", "handle_event", "on_event"):
        fn = getattr(bridge, name, None) if bridge else None
        if callable(fn):
            try:
                out = fn(device_id, event, data)
                answer = await out if asyncio.iscoroutine(out) else out
            except Exception:
                logger.exception("extension bridge failed on %s", event)
            break
    for handler in list(_EXT_HANDLERS):
        try:
            await handler(device_id, event, data)
        except Exception:
            logger.exception("extension handler failed on %s", event)
    with contextlib.suppress(Exception):
        async with get_sessionmaker()() as db:
            await db.execute(update(Device).where(Device.id == device_id).values(last_seen_at=_now()))
            await db.commit()
    return answer if answer is not None else {"ok": True}


async def send_extension_command(device_id: int, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """Send ``ext.command`` to a paired extension and wait for its ``ext.result`` (matched by ``request_id``)."""
    if not _DEVICE_SIDS.get(device_id):
        raise DeviceError(409, "The browser extension is not connected.")
    request_id = str(payload.get("request_id") or secrets.token_hex(8))
    fut = asyncio.get_running_loop().create_future()
    _EXT_WAITERS[request_id] = fut
    try:
        await _send_to_device(device_id, "ext.command", {**payload, "request_id": request_id})
        return await asyncio.wait_for(fut, timeout=timeout)
    except TimeoutError as exc:
        raise DeviceError(504, "The browser extension did not answer in time.") from exc
    finally:
        _EXT_WAITERS.pop(request_id, None)


# =============================================================================== YouTube helper (device-controller)
_VIDEO_RE = re.compile(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"')
_WATCH_RE = re.compile(r"https?://(?:www\.|music\.|m\.)?(?:youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})")


async def youtube_url_for(query: str, *, ctx: Any = None) -> tuple[str, bool]:
    """Best YouTube URL for "play <query>": ``(url, is_video)``. Uses the media module's video search when it is
    registered, else a regex over YouTube's result page (via safe_http), else the search page itself."""
    query = " ".join((query or "").split())[:200] or "music"
    with contextlib.suppress(Exception):
        from app.skills.tools import TOOLS, ToolContext, call

        if "media.search_videos" in TOOLS:
            found = await call("media.search_videos", ctx or ToolContext(), {"query": query})
            m = _WATCH_RE.search(json.dumps(found, default=str))
            if m:
                return f"https://www.youtube.com/watch?v={m.group(1)}&autoplay=1", True
    search = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    with contextlib.suppress(Exception):
        from app.services.safe_http import safe_get

        res = await safe_get(search)
        body = res.text if hasattr(res, "text") else ""
        body = body() if callable(body) else body
        m = _VIDEO_RE.search(body or "")
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}&autoplay=1", True
    return search, False


# =============================================================================== background upkeep
async def _upkeep_loop() -> None:
    tick = 0
    while True:
        await asyncio.sleep(10)
        tick += 1
        try:
            await sweep_commands()
            if tick % 3 == 0:
                await sweep_devices()
            if tick % 6 == 0:
                await touch_sessions()
                await revalidate_agents()  # browser sockets: app/services/realtime.py revalidate_sockets
            if tick % 360 == 0:
                await _prune_screenshots()
        except Exception:  # never let the upkeep loop die
            logger.debug("device upkeep failed", exc_info=True)


def _register_startup() -> None:
    from app.services.startup import on_shutdown, on_startup, spawn

    @on_startup
    async def _devices_startup(settings: Any) -> None:
        await mark_all_offline()
        spawn(_upkeep_loop(), "devices-upkeep")

    @on_shutdown
    async def _devices_shutdown() -> None:
        for task in list(_WATCHERS):
            task.cancel()
        _WATCHERS.clear()


_register_startup()
