"""Android phones (the user, 2026-12-22: "Yes, do that" - build Android control through ADB).

A phone is reached through a paired computer: the Elvin agent there (1.6+) talks to it with Google's adb, by USB
debugging or wireless debugging (Android 11+). The agent's heartbeat lists the phones that are connected; these tools
pick one (the only one, or the one named), and every command goes through the same device pipeline as a computer's:
rate limits, the command history, and the AI rules - taps, swipes, typing and keys other than Home / Back / volume
need the user's approval, pairing is up to the user. Nothing here runs a shell on the phone with words from a chat:
the agent quotes every argument (agent/elvin_agent.py, ``Adb``).
"""

from __future__ import annotations

import re
from typing import Any

from app.db.session import get_sessionmaker
from app.services import devices as svc
from app.skills.device_tools import run_device_action
from app.skills.tools import ToolContext, tool

_PHONE = {"type": "string", "minLength": 1, "maxLength": 80,
          "description": "Which phone, when several are connected: its model (e.g. 'Pixel 7') or 'my phone'"}
_XY = {"type": "integer", "minimum": 0, "maximum": 10000}
NO_PHONE = ("No Android phone is connected. Turn on USB debugging on the phone (Settings → About phone: tap Build "
            "number 7 times; then Developer options → USB debugging) and plug it into a paired computer that has "
            "Android platform-tools (adb), or pair it for wireless debugging on the Devices page.")
_GENERIC = re.compile(r"^\W*(?:(?:my|the|this|that|our)\s+)?(?:android\s+)?(?:phone|mobile|smartphone|cell(?:phone)?|"
                      r"tablet|android)\W*$", re.I)


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _failure(error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "done": False, "retryable": False, "error": error, **extra}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


async def pick_phone(name: Any = None) -> dict[str, Any] | str:
    """The connected phone meant (the only ready one, or the one whose model or serial is named), or why none fits."""
    async with get_sessionmaker()() as db:
        phones = await svc.connected_phones(db)
    ready = [p for p in phones if p["state"] == "device"]
    if not ready:
        waiting = [p for p in phones if p["state"] == "unauthorized"]
        if waiting:
            return (f"{waiting[0]['model']} is connected to {waiting[0]['computer']} but has not allowed USB debugging "
                    "from it yet: accept the prompt on the phone (tick 'Always allow from this computer').")
        return NO_PHONE
    wanted = str(name or "").strip()
    if not wanted or _GENERIC.match(wanted):
        if len(ready) == 1:
            return ready[0]
        return "Several phones are connected - say which one: " + ", ".join(p["model"] for p in ready) + "."
    words = _words(wanted)
    found = [p for p in ready if p["serial"] == wanted or (words and words <= _words(p["model"]))
             or _words(p["model"]) <= words]
    if len(found) == 1:
        return found[0]
    return (f"No connected phone is called “{wanted[:40]}”. Connected: " + ", ".join(p["model"] for p in ready) + "."
            if not found else "Several phones fit - say which one: " + ", ".join(p["model"] for p in found) + ".")


async def run_on_phone(ctx: ToolContext, phone: Any, action: str, args: dict[str, Any], *, tool: str,
                       tool_args: dict[str, Any]) -> dict[str, Any]:
    chosen = await pick_phone(phone)
    if isinstance(chosen, str):
        return _failure(chosen, no_phone=True)
    result = await run_device_action(ctx, chosen["device_id"], action, {"serial": chosen["serial"], **args},
                                     tool=tool, tool_args=tool_args)
    if isinstance(result, dict):
        result.setdefault("phone", chosen["model"])
        result.setdefault("via", chosen["computer"])
    return result


@tool("phone.list", "List the Android phones connected to the paired computers (model, how it is connected, whether "
      "it allowed USB debugging). Read-only.", category="devices", risk="low", params=_schema({}, []))
async def phone_list(ctx: ToolContext) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        phones = await svc.connected_phones(db)
    if not phones:
        return {"ok": True, "phones": [], "message": NO_PHONE}
    lines = [f"{p['model']} ({'Wi-Fi' if p['transport'] == 'wifi' else 'USB'}, via {p['computer']})"
             + ("" if p["state"] == "device" else " - waiting for 'Allow USB debugging' on the phone") for p in phones]
    return {"ok": True, "phones": [{k: p[k] for k in ("model", "state", "transport", "computer")} for p in phones],
            "message": "Connected: " + "; ".join(lines) + "."}


@tool("phone.open_url", "Open a web page (http/https) on an Android phone, e.g. a YouTube video: it opens in the "
      "phone's browser or app.", category="devices", risk="low",
      params=_schema({"phone": _PHONE, "url": {"type": "string", "minLength": 4, "maxLength": 2048}}, ["url"]))
async def phone_open_url(ctx: ToolContext, url: str, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_open_url", {"url": url}, tool="phone.open_url",
                              tool_args={"phone": phone, "url": url} if phone else {"url": url})


@tool("phone.launch_app", "Open an app on an Android phone by its name (YouTube, Chrome, WhatsApp, Spotify, "
      "Settings...).", category="devices", risk="low",
      params=_schema({"phone": _PHONE, "app": {"type": "string", "minLength": 1, "maxLength": 80}}, ["app"]))
async def phone_launch_app(ctx: ToolContext, app: str, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_launch_app", {"app": app}, tool="phone.launch_app",
                              tool_args={"phone": phone, "app": app} if phone else {"app": app})


@tool("phone.screenshot", "Take a screenshot of an Android phone's screen (shown in the chat).", category="devices",
      risk="low", params=_schema({"phone": _PHONE}, []))
async def phone_screenshot(ctx: ToolContext, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_screenshot", {}, tool="phone.screenshot",
                              tool_args={"phone": phone} if phone else {})


@tool("phone.info", "Read an Android phone's model, Android version, battery level and screen size. Read-only.",
      category="devices", risk="low", params=_schema({"phone": _PHONE}, []))
async def phone_info(ctx: ToolContext, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_info", {}, tool="phone.info",
                              tool_args={"phone": phone} if phone else {})


@tool("phone.tap", "Tap a point on an Android phone's screen (pixels of its screenshot). Asks the user first.",
      category="devices", risk="medium", params=_schema({"phone": _PHONE, "x": _XY, "y": _XY}, ["x", "y"]))
async def phone_tap(ctx: ToolContext, x: int, y: int, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_tap", {"x": x, "y": y}, tool="phone.tap",
                              tool_args={"phone": phone, "x": x, "y": y} if phone else {"x": x, "y": y})


@tool("phone.swipe", "Swipe on an Android phone's screen from one point to another (scroll: bottom to top). Asks the "
      "user first.", category="devices", risk="medium",
      params=_schema({"phone": _PHONE, "x1": _XY, "y1": _XY, "x2": _XY, "y2": _XY,
                      "ms": {"type": "integer", "minimum": 50, "maximum": 3000}}, ["x1", "y1", "x2", "y2"]))
async def phone_swipe(ctx: ToolContext, x1: int, y1: int, x2: int, y2: int, ms: int = 300,
                      phone: str = "") -> dict[str, Any]:
    points = {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "ms": ms}
    return await run_on_phone(ctx, phone, "android_swipe", points, tool="phone.swipe",
                              tool_args={"phone": phone, **points} if phone else points)


@tool("phone.type", "Type text into the field that has the focus on an Android phone (no Enter: press it with "
      "phone.key). Asks the user first.", category="devices", risk="medium",
      params=_schema({"phone": _PHONE, "text": {"type": "string", "minLength": 1, "maxLength": 500}}, ["text"]))
async def phone_type(ctx: ToolContext, text: str, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_type", {"text": text}, tool="phone.type",
                              tool_args={"phone": phone, "text": text} if phone else {"text": text})


@tool("phone.key", "Press a key on an Android phone: home, back, recents, volume_up, volume_down, mute, wake, sleep, "
      "play_pause, next, previous, enter, delete, tab, escape, search, menu, power, camera. Home, back, recents, "
      "volume and media keys run at once; the others ask the user first.", category="devices", risk="low",
      params=_schema({"phone": _PHONE, "key": {"enum": list(svc.ANDROID_KEYS)}}, ["key"]))
async def phone_key(ctx: ToolContext, key: str, phone: str = "") -> dict[str, Any]:
    return await run_on_phone(ctx, phone, "android_key", {"key": key}, tool="phone.key",
                              tool_args={"phone": phone, "key": key} if phone else {"key": key})
