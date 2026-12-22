"""How Elvin recognises your devices right now: the read-only model behind the top bar's devices panel
(app/static/js/devices-panel.js, ``GET /api/devices/recognition`` in app/routers/devices_panel.py).

* **The origin.** A chat message records where it was sent from (``meta.origin``: ip, client id, "<browser> on
  <os>"; app/routers/chat.py ``message_origin``). The device tools read it back normalised
  (app/skills/device_tools.py ``chat_origin``). :func:`planner_origin` normalises the origin of the panel's own
  request the same way, so the panel asks the resolver with exactly what a message typed in this browser carries.
* **Nothing re-implemented.** Every answer comes from the real resolver in app/services/devices.py
  (``resolve_device(..., origin=)``, ``is_self_ref``, ``ensure_ready``) and from the This PC status of
  app/services/local_agent.py. The panel therefore shows what the planner's device tools will do: the device
  "this device" means, "Which device?", or the offer to pair This PC. That offer is an approval card; it is only
  described here, never created.
* **Read-only.** No approvals, no pairing codes or cards, no writes (not even a session's "last seen"): nothing
  here commits, and the request's session is rolled back when it closes.

Outcome of one phrase (:func:`recognise`)::

    {"outcome": "device" | "pair" | "ask" | "none",
     "device": {"id", "name", "kind", "os", "online", "blocked", "this_pc"} | None,
     "ready": bool,            # the device can run commands right now
     "message": str | None,    # the resolver's / readiness check's own words ("Which device? ...", "... is offline")
     "offer": {"kind": "pair" | "start" | "auto" | "unsupported" | "blocked", "title": str | None,
               "approval": bool, "text": str} | None}
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.guards import norm_ip
from app.models.devices import Device
from app.models.user_session import UserSession
from app.services import devices as svc
from app.services import local_agent
from app.services.realtime import presence_list

__all__ = ["PAIR_TITLE", "PROBES", "SELF_PHRASES", "START_TITLE", "planner_origin", "recognise", "sessions",
           "snapshot"]

#: The phrases the panel explains for the browser it is open in.
SELF_PHRASES = ("this device", "my device", "my PC", "here")
#: More "this device" aliases: listed as "same for ..." when the resolver answers them exactly alike.
MORE_ALIASES = ("this PC", "this computer", "my computer", "my machine", "localhost")
#: Phrases tried against every paired computer besides its own names; the resolver decides what each one picks.
PROBES = ("this PC", "my laptop", "my desktop", "the Mac", "my Windows PC", "the Linux box")
#: The approval cards the device tools show (app/services/local_agent.py ``request_local_agent``); the tests check
#: that these titles still match the cards the tools really create.
PAIR_TITLE = "Pair this PC so Elvin can control it"
START_TITLE = "Start Elvin's agent on this PC so it can control it"
_EXTENSIONS_NOTE = ("A paired browser extension: Elvin's browser tools use it by its name (Browser page). “This "
                    "device” never means it.")


def planner_origin(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """``meta.origin`` as the device tools read it back from a chat message (app/skills/device_tools.py
    ``chat_origin``); None without an address, like a message that recorded none."""
    if not isinstance(raw, dict) or not raw.get("ip"):
        return None
    return {"ip": norm_ip(str(raw["ip"]))[:64], "client_id": str(raw.get("client_id") or "")[:80] or None,
            "label": str(raw.get("label") or "")[:80] or None}


def _brief(device: Device) -> dict[str, Any]:
    return {"id": device.id, "name": device.name, "kind": device.kind, "os": device.os or None,
            "online": svc.device_online(device), "blocked": bool(device.blocked), "this_pc": svc.is_this_pc(device)}


def _not_ready(device: Device) -> str | None:
    """Why ``device`` cannot run anything right now, in the device tools' own words (``ensure_ready``)."""
    if svc.device_online(device):
        return None
    try:
        svc.ensure_ready(device, "screenshot")  # an offline / blocked device is refused before any capability check
    except svc.DeviceError as exc:
        return str(exc.detail)
    return None


def _pair_offer(status: dict[str, Any]) -> dict[str, Any]:
    """What the device tools answer when "this device" needs This PC's agent (``LocalAgentNeeded``): the card
    ``local_agent.request_local_agent`` would show, or why it cannot. Described only: nothing is created."""
    if not status["supported"]:
        return {"kind": "unsupported", "title": None, "approval": False,
                "text": f"This PC cannot run Elvin's agent: {status['unsupported_reason']}."}
    paired = bool(status["paired"])
    if paired and (status.get("device") or {}).get("blocked"):
        return {"kind": "blocked", "title": None, "approval": False,
                "text": f"{status['name']} is blocked - unblock it on the Devices page first."}
    if paired:
        return {"kind": "start", "title": START_TITLE, "approval": True,
                "text": (f"Its agent on {status['hostname']} is not running. Elvin asks before it starts it; you can "
                         "also press Start on the Devices page (This PC).")}
    return {"kind": "pair", "title": PAIR_TITLE, "approval": True,
            "text": (f"Elvin asks before it pairs {status['hostname']}, the PC it runs on: nothing is paired without "
                     "your approval. You can also pair it yourself on the Devices page (This PC).")}


def _start_offer(device: Device, status: dict[str, Any]) -> dict[str, Any] | None:
    """This PC chosen while its agent is not connected (device_tools ``_this_pc_offer``): with autostart on the
    tools start it again themselves, otherwise they ask first. None for every other device."""
    if not svc.is_this_pc(device) or svc.device_online(device) or device.blocked:
        return None
    if status["enabled"] or status["online"]:
        return {"kind": "auto", "title": None, "approval": False,
                "text": "Autostart is on: Elvin starts its own agent here again when you ask it to do something."}
    return {"kind": "start", "title": START_TITLE, "approval": True,
            "text": "Its agent was stopped. Elvin asks before it starts it again (or press Start on the Devices page)."}


async def recognise(db: AsyncSession, ref: str, origin: dict[str, Any] | None,
                    status: dict[str, Any]) -> dict[str, Any]:
    """``ref`` through the device tools' resolver (``svc.resolve_device(db, ref, origin=origin)``, agents only),
    as the outcome dict of the module docstring. ``status`` = ``local_agent.local_agent_status()``."""
    try:
        device = await svc.resolve_device(db, ref, origin=origin)
    except svc.LocalAgentNeeded as exc:
        return {"outcome": "pair", "device": None, "ready": False, "message": str(exc.detail),
                "offer": _pair_offer(status)}
    except svc.DeviceError as exc:
        return {"outcome": "ask" if exc.status_code == 409 else "none", "device": None, "ready": False,
                "message": str(exc.detail), "offer": None}
    return {"outcome": "device", "device": _brief(device), "ready": svc.device_online(device),
            "message": _not_ready(device), "offer": _start_offer(device, status)}


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same answer (the resolver's message may quote the phrase itself: “my pc” is the PC Elvin Ace runs on ...)."""
    return (a["outcome"], (a["device"] or {}).get("id"), (a["offer"] or {}).get("kind")) == \
        (b["outcome"], (b["device"] or {}).get("id"), (b["offer"] or {}).get("kind"))


def _agent(device: Device) -> dict[str, Any]:
    data = svc.device_dict(device)
    info = data.pop("info") or {}
    data.pop("capabilities", None)
    return {**data, "addresses": list(info.get("addresses") or []), "version": info.get("version")}


async def _current_session(db: AsyncSession, user_id: int, session_id: str | None) -> dict[str, Any] | None:
    """This browser's login, as the Devices page lists it (``svc.list_sessions`` puts the current one first)."""
    if not session_id:
        return None
    items, _ = await svc.list_sessions(db, user_id, current_id=session_id, offset=0, limit=1)
    return items[0] if items and items[0]["current"] else None


async def snapshot(db: AsyncSession, user_id: int, *, origin: dict[str, Any] | None,
                   session_id: str | None) -> dict[str, Any]:
    """Everything the panel shows except the (paged) browser list: this browser, what "this device" / "my device" /
    "my PC" / "here" mean from it, the paired computers with the phrases that pick each one, and the counts.
    ``origin`` = ``message_origin(request)`` of the panel's request; ``session_id`` = its ``UserSession.id``."""
    here = planner_origin(origin)
    status = await local_agent.local_agent_status()
    rows = list((await db.execute(select(Device).order_by(Device.blocked, Device.online.desc(), Device.name,
                                                          Device.id))).scalars().all())
    agents = [d for d in rows if d.kind == "agent"]
    answers: dict[str, dict[str, Any]] = {}

    async def ask(ref: str) -> dict[str, Any]:
        if ref not in answers:
            answers[ref] = await recognise(db, ref, here, status)
        return answers[ref]

    phrases = [{"phrase": p, "self_ref": svc.is_self_ref(p), **await ask(p)} for p in SELF_PHRASES]
    also = [p for p in MORE_ALIASES if svc.is_self_ref(p) and _same(await ask(p), phrases[0])]
    probes = list(dict.fromkeys([*SELF_PHRASES, *PROBES]))
    agent_items = []
    for device in agents:
        names = [n for n in dict.fromkeys([device.name, device.hostname or ""]) if n]
        picks: list[str] = []
        for phrase in [*names, *probes]:
            answer = await ask(phrase)
            if answer["outcome"] == "device" and answer["device"]["id"] == device.id and phrase not in picks:
                picks.append(phrase)
        agent_items.append({**_agent(device), "phrases": picks, "message": _not_ready(device),
                            "this_device_here": any(p["outcome"] == "device" and p["device"]["id"] == device.id
                                                    for p in phrases)})
    now = datetime.now(UTC)
    signed_in = int((await db.execute(select(func.count()).select_from(UserSession).where(
        UserSession.user_id == user_id, UserSession.expires_at > now))).scalar_one())
    this_browser = await _current_session(db, user_id, session_id)
    ip = (here or {}).get("ip")
    return {
        "origin": {"ip": ip, "label": (here or {}).get("label"), "this_pc": bool(ip) and svc.is_host_ip(ip)},
        "this_browser": this_browser,
        "this_device": {"phrases": phrases, "also": also},
        "agents": agent_items,
        "extensions": [{"id": d.id, "name": d.name, "online": svc.device_online(d), "blocked": bool(d.blocked),
                        "last_seen_at": svc.device_dict(d)["last_seen_at"]} for d in rows if d.kind != "agent"],
        "this_pc": {k: status[k] for k in ("state", "paired", "online", "enabled", "supported",
                                           "unsupported_reason", "name", "hostname")},
        "counts": {"browsers_online": len(presence_list(user_id)), "sessions": signed_in, "agents": len(agents),
                   "agents_online": sum(1 for d in agents if svc.device_online(d)),
                   "extensions": len(rows) - len(agents)},
        "notes": {"browsers": svc.NOT_DEVICES, "extensions": _EXTENSIONS_NOTE},
        "links": {"devices": "/devices"},
    }


async def sessions(db: AsyncSession, user_id: int, *, origin: dict[str, Any] | None, session_id: str | None,
                   offset: int = 0, limit: int = 20) -> tuple[list[dict[str, Any]], bool]:
    """One page of signed-in browsers (``svc.list_sessions``: this browser first), each with ``this_device``: what
    "this device" means when the user chats from that browser - from its live address while it is online (presence),
    else from the address it signed in from. ``live_ip`` is that live address (None while offline)."""
    items, more = await svc.list_sessions(db, user_id, current_id=session_id, offset=offset, limit=limit)
    status = await local_agent.local_agent_status()
    here = planner_origin(origin)
    live = {p["client_id"]: p["ip"] for p in presence_list(user_id) if p.get("client_id")}
    ids = [item["id"] for item in items]
    clients: dict[str, str | None] = {
        sid: cid for sid, cid in (await db.execute(select(UserSession.id, UserSession.client_id)
                                                   .where(UserSession.id.in_(ids)))).all()} if ids else {}
    answers: dict[tuple[Any, Any], dict[str, Any]] = {}
    for item in items:
        cid = clients.get(item["id"])
        live_ip = live.get(cid) if cid and item["online"] else None
        browser = here if item["current"] else planner_origin(
            {"ip": live_ip or item["ip"], "client_id": cid, "label": item["label"]})
        key = ((browser or {}).get("ip"), (browser or {}).get("label"))
        if key not in answers:
            answers[key] = await recognise(db, "this device", browser, status)
        item["live_ip"] = (here or {}).get("ip") if item["current"] else (norm_ip(live_ip) if live_ip else None)
        item["this_device"] = answers[key]
    return items, more
