"""Devices page + APIs: paired agents/extensions, pairing, allow-listed commands, approvals for power / Claude Code,
command history, browser sessions, blocking, and "This PC" (the agent the server runs itself, app/services/
local_agent.py: pair / start / stop / unpair from the page). The ``/device`` Socket.IO namespace is in
app/services/device_namespace.py, the logic in app/services/devices.py."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.core.guards import client_id, client_ip, page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.rate_limit import limiter
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser, OptionalUser
from app.decorators.csrf import csrf_exempt
from app.models.devices import Device, DeviceCommand
from app.models.user_session import UserSession
from app.services import devices as svc
from app.services import local_agent
from app.services.activity import log_activity
from app.services.approvals import serialize as approval_dict
from app.services.auth_sessions import SESSION_TOKEN_KEY
from app.services.notifications import audit, notify
from app.services.realtime import presence_list, sync

router = APIRouter(tags=["devices"])
ROUTER_ORDER = 60
NAV = [{"label": "Devices", "href": "/devices", "icon": "devices", "order": 10, "group": "Control"}]


def _current_session_id(request: Request) -> str | None:
    session = request.scope.get("session") or {}
    token = session.get(SESSION_TOKEN_KEY)
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None


async def _device_or_404(db: Any, device_id: int) -> Device:
    device = await db.get(Device, device_id)
    if device is None:
        raise HTTPException(404, "Device not found.")
    return device


# =============================================================================== page
@router.get("/devices", response_class=HTMLResponse, name="devices_page")
async def devices_page(request: Request, user: CurrentUser) -> Response:
    actions = [{"name": s.name, "label": s.label, "approval": s.approval} for s in svc.ACTIONS.values()]
    return render("devices/index.html", {
        "title": "Devices", "actions": actions, "lan_only": svc.lan_only(),
        "limits": {"devices": svc.device_limit(), "per_minute": LIMITS["device_commands_per_minute"],
                   "sessions": LIMITS["sessions_total"], "pairing_minutes": svc.PAIRING_TTL_S // 60},
    })


# =============================================================================== devices
class DevicePatch(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class BlockBody(BaseModel):
    reason: str = Field(default="", max_length=300)
    confirm_self: bool = False
    #: None (default): block the browser's IP address too, unless it is this PC or other signed-in browsers use it;
    #: True: block it even when shared (never this PC); False: block the browser (client id) only.
    by_ip: bool | None = None


@router.get("/api/devices/overview")
async def api_overview(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    total = (await db.execute(select(func.count()).select_from(Device))).scalar_one()
    online = (await db.execute(select(func.count()).select_from(Device).where(
        Device.online.is_(True), Device.blocked.is_(False)))).scalar_one()
    blocked = (await db.execute(select(func.count()).select_from(Device).where(Device.blocked.is_(True)))).scalar_one()
    return {"devices": int(total), "online": int(online), "blocked": int(blocked), "limit": svc.device_limit(),
            "browsers_online": len(presence_list(user.id)), "lan_only": svc.lan_only(),
            "commands_per_minute": LIMITS["device_commands_per_minute"]}


@router.get("/api/devices")
async def api_devices(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows, more = await svc.list_devices(db, off, lim)
    return page([svc.device_dict(d) for d in rows], off, lim, more)


@router.get("/api/devices/{device_id:int}")
async def api_device(device_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return svc.device_dict(await _device_or_404(db, device_id))


@router.patch("/api/devices/{device_id:int}")
async def api_rename(device_id: int, body: DevicePatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    name = svc.clean_device_name(body.name)
    res = await db.execute(update(Device).where(Device.id == device_id).values(name=name))
    await db.commit()
    if (res.rowcount or 0) == 0:
        raise HTTPException(404, "Device not found.")
    data = svc.device_dict(await db.get(Device, device_id, populate_existing=True))
    await db.commit()
    await sync(user.id, "device", "update", device_id, data)
    return data


@router.delete("/api/devices/{device_id:int}")
async def api_remove(device_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Unpair (the UI asks in a dialog first): the token stops working, the agent is told and disconnected."""
    name = await svc.remove_device(db, device_id)  # deletes first: the token is dead before the agent is told
    if name is None:
        raise HTTPException(404, "Device not found.")
    await local_agent.forget_removed_device(device_id)  # This PC: its child process stops, no autostart
    await sync(user.id, "device", "delete", device_id)
    await audit("device.remove", name, {"device_id": device_id}, ip=client_ip(request))
    await log_activity(f"Device {name} removed (unpaired)", level="warn", source="devices")
    return {"ok": True}


@router.post("/api/devices/{device_id:int}/block")
async def api_block_device(device_id: int, body: BlockBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    device = await svc.block_device(db, device_id, reason=body.reason, by="user", user_id=user.id)
    return svc.device_dict(device)


@router.post("/api/devices/{device_id:int}/unblock")
async def api_unblock_device(device_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    device = await svc.unblock_device(db, device_id, by="user", user_id=user.id)
    return svc.device_dict(device)


# =============================================================================== commands
class CommandBody(BaseModel):
    action: str = Field(min_length=1, max_length=48)
    args: dict[str, Any] = Field(default_factory=dict)


class PowerBody(BaseModel):
    action: Literal["shutdown", "restart", "sleep", "lock"]
    delay_s: int | None = Field(default=None, ge=0, le=300)


class ClaudeBody(BaseModel):
    folder: str = Field(min_length=1, max_length=400)
    instruction: str = Field(min_length=1, max_length=4000)
    timeout_s: int = Field(default=900, ge=30, le=3600)


class DiagnoseBody(BaseModel):
    focus: str = Field(default="", max_length=500)


async def _approval_for(db: Any, device_id: int, action: str, args: dict[str, Any], user_id: int,
                        reason: str | None = None, risk: str | None = None) -> dict[str, Any]:
    device = await _device_or_404(db, device_id)
    appr = await svc.request_approval(device, action, args, requested_by="user", reason=reason, risk=risk,
                                      user_id=user_id)
    return {"approval": approval_dict(appr),
            "message": "Waiting for your approval - the dialog is shown on every signed-in device."}


@router.post("/api/devices/{device_id:int}/commands")
async def api_command(device_id: int, body: CommandBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if len(json.dumps(body.args, default=str)) > 12_000:
        raise HTTPException(413, "Command arguments are too large.")
    try:
        sent = await svc.dispatch_command(device_id, body.action, body.args, requested_by="user", user_id=user.id)
    except svc.ApprovalRequired as exc:
        return await _approval_for(db, device_id, body.action, body.args, user.id, exc.reason, exc.risk)
    return {"command": sent}


class YouTubeBody(BaseModel):
    query: str = Field(min_length=1, max_length=200)


@router.post("/api/devices/{device_id:int}/youtube")
async def api_youtube(device_id: int, body: YouTubeBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """"Play <query> on YouTube" on a device: pick a video (media module / YouTube results) and open it there."""
    device = await _device_or_404(db, device_id)
    svc.ensure_ready(device, "open_url")
    url, is_video = await svc.youtube_url_for(body.query)
    sent = await svc.dispatch_command(device_id, "open_url", {"url": url}, requested_by="user", user_id=user.id)
    return {"command": sent, "url": url, "video": is_video}


@router.post("/api/devices/{device_id:int}/power")
async def api_power(device_id: int, body: PowerBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    args: dict[str, Any] = {"action": body.action}
    if body.delay_s is not None:
        args["delay_s"] = body.delay_s
    return await _approval_for(db, device_id, "power", args, user.id)


@router.post("/api/devices/{device_id:int}/claude-code")
async def api_claude_code(device_id: int, body: ClaudeBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await spam_guard(user.id, f"claude:{device_id}:{body.instruction}")
    return await _approval_for(db, device_id, "claude_code", {"folder": body.folder, "instruction": body.instruction,
                                                              "timeout_s": body.timeout_s}, user.id)


@router.post("/api/devices/{device_id:int}/diagnose")
async def api_diagnose(device_id: int, body: DiagnoseBody, request: Request, user: CurrentUser,
                       db: DbSession) -> dict[str, Any]:
    """AI system check of a device (system-debugger skill) as a queued job; progress shows in the terminal."""
    device = await _device_or_404(db, device_id)
    svc.ensure_ready(device, "system_info")
    from app.services.queue import enqueue

    try:
        job_id = await enqueue("devices.diagnose", {"device_id": device.id, "focus": body.focus.strip()},
                               title=f"Diagnose {device.name}", user_id=user.id,
                               idempotency_key=request.headers.get("x-idempotency-key") or None)
    except ValueError as exc:  # the system-debugger handler is not loaded
        raise HTTPException(503, "The system-debugger skill is not available.") from exc
    return {"job_id": job_id}


@router.get("/api/devices/commands")
async def api_commands(user: CurrentUser, db: DbSession, device_id: int | None = None, status: str = "",
                       offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20)
    stmt = select(DeviceCommand, Device.name).join(Device, Device.id == DeviceCommand.device_id, isouter=True)
    if device_id:
        stmt = stmt.where(DeviceCommand.device_id == device_id)
    if status:
        stmt = stmt.where(DeviceCommand.status.in_([s for s in status.split(",") if s][:8]))
    rows = (await db.execute(stmt.order_by(DeviceCommand.id.desc()).offset(off).limit(lim + 1))).all()
    return page([svc.command_dict(cmd, name) for cmd, name in rows[:lim]], off, lim, len(rows) > lim)


@router.get("/api/devices/commands/{command_id:int}")
async def api_command_detail(command_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    cmd = await db.get(DeviceCommand, command_id)
    if cmd is None:
        raise HTTPException(404, "Command not found.")
    device = await db.get(Device, cmd.device_id)
    return svc.command_dict(cmd, device.name if device else None, full=True)


@router.get("/api/devices/commands/{command_id:int}/image")
async def api_command_image(command_id: int, user: CurrentUser, db: DbSession) -> Response:
    cmd = await db.get(DeviceCommand, command_id)
    path = svc.screenshot_path(command_id)
    if cmd is None or not (cmd.result or {}).get("image") or not path.is_file():
        raise HTTPException(404, "No screenshot for this command.")
    return Response(path.read_bytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


@router.get("/api/devices/commands/{command_id:int}/output")
async def api_command_output(command_id: int, user: CurrentUser, db: DbSession) -> Response:
    """The text a command printed (network_info: ipconfig /all ...; system_logs) as plain text - the chat links to
    it under the reply."""
    cmd = await db.get(DeviceCommand, command_id)
    result = (cmd.result or {}) if cmd is not None else {}
    text = result.get("text") if isinstance(result.get("text"), str) else None
    if text is None and isinstance(result.get("lines"), list):
        text = "\n".join(str(line.get("text") if isinstance(line, dict) else line) for line in result["lines"])
    if cmd is None or text is None:
        raise HTTPException(404, "No text output for this command.")
    return Response(text, media_type="text/plain; charset=utf-8",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Disposition": f'inline; filename="{cmd.action}-{command_id}.txt"'})


@router.post("/api/devices/commands/{command_id:int}/cancel")
async def api_cancel(command_id: int, user: CurrentUser) -> dict[str, Any]:
    done = await svc.cancel_command(command_id)
    return {"ok": done is not None, "command": {k: v for k, v in (done or {}).items() if k != "result"} or None}


# =============================================================================== pairing
class PairingBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["agent", "extension"] = "agent"


class PairBody(BaseModel):
    code: str = Field(min_length=4, max_length=20)
    name: str | None = Field(default=None, max_length=80)
    os: str = Field(default="", max_length=80)
    hostname: str = Field(default="", max_length=200)
    capabilities: list[str] = Field(default_factory=list, max_length=60)
    info: dict[str, Any] = Field(default_factory=dict)
    version: str = Field(default="", max_length=40)


@router.get("/api/devices/pairings")
async def api_pairings(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    rows = await svc.list_pairings(db)
    return page([svc.pairing_dict(r) for r in rows], 0, len(rows) or 1, False)


@router.post("/api/devices/pairings")
async def api_create_pairing(body: PairingBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row, code = await svc.create_pairing(db, body.name, body.kind)
    urls, warning = svc.server_urls(request.url.scheme, request.url.hostname, request.url.port)
    data = svc.pairing_dict(row)
    await sync(user.id, "device_pairing", "create", row.id, data)
    await audit("device.pairing", row.name, {"kind": row.kind}, ip=client_ip(request))
    return {**data, "code": code, "server_urls": urls, "warning": warning,
            "commands": svc.pairing_commands(urls[0], code, row.name, row.kind),
            "commands_by_url": {u: svc.pairing_commands(u, code, row.name, row.kind) for u in urls[:4]}}


@router.delete("/api/devices/pairings/{pairing_id:int}")
async def api_cancel_pairing(pairing_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    ok = await svc.cancel_pairing(db, pairing_id)
    if ok:
        await sync(user.id, "device_pairing", "delete", pairing_id)
    return {"ok": ok}


@router.post("/api/devices/pair")
@csrf_exempt
@limiter.limit("10/minute")
async def api_pair(request: Request, body: PairBody, db: DbSession) -> dict[str, Any]:
    """Called by the device agent / browser extension (no session): the one-time code is the credential."""
    if len(json.dumps(body.info, default=str)) > 8000:
        raise HTTPException(413, "info is too large")
    ip = client_ip(request)
    device, token = await svc.redeem_pairing(db, body.code, ip=ip, name=body.name, os_name=body.os,
                                             hostname=body.hostname, capabilities=body.capabilities,
                                             info={**body.info, "version": body.version} if body.version else body.info)
    data = svc.device_dict(device)
    await sync(None, "device", "create", device.id, data)
    await sync(None, "device_pairing", "used", None)
    await audit("device.paired", device.name, {"device_id": device.id, "kind": device.kind}, actor="device", ip=ip)
    await notify("Device paired", f"{device.name} ({device.os or device.kind}, {ip}) was paired with Elvin Ace.",
                 level="info", kind="security", link="/devices")
    await log_activity(f"Device {device.name} paired from {ip}", level="ok", source="devices")
    return {"ok": True, "device_id": device.id, "name": device.name, "kind": device.kind, "token": token,
            "namespace": svc.NAMESPACE, "socketio_path": "/socket.io", "heartbeat_s": 25}


@router.get("/api/devices/agent/{filename}")
@limiter.limit("30/minute")
async def api_agent_file(request: Request, filename: str, db: DbSession, user: OptionalUser,
                         code: str = "") -> Response:
    """The agent's files: for signed-in browsers, or for a device holding a valid (unused) pairing code."""
    media_type = svc.AGENT_FILES.get(filename)
    if media_type is None:
        raise HTTPException(404, "Not found")
    if user is None:
        if svc.lan_only() and not svc.is_lan_ip(client_ip(request)):
            raise HTTPException(403, "Only available on your home network.")
        if not await svc.pairing_code_valid(db, code):
            raise HTTPException(401, "Sign in, or use the download link of a valid pairing code.")
    path = svc.AGENT_DIR / filename
    if not path.is_file():
        raise HTTPException(404, "Agent file missing on the server.")
    return Response(path.read_bytes(), media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff"})


# =============================================================================== This PC (the server's own agent)
@router.get("/api/devices/local")
async def api_local_status(user: CurrentUser) -> dict[str, Any]:
    return await local_agent.local_agent_status()


class LocalPairBody(BaseModel):
    password: str = Field(default="", max_length=256)


@router.post("/api/devices/local/pair")
async def api_local_pair(request: Request, user: CurrentUser, db: DbSession, body: LocalPairBody) -> dict[str, Any]:
    """The user clicked "Pair this PC" and typed the account password: pair and start the agent, wait until it is
    online (a few seconds). Pairing lets Elvin control this PC's desktop, so it needs the password like the chat
    approval (``device.local_agent``) and power actions. Starting an already paired agent works the same way; a
    second click waits for the first (one pairing at a time)."""
    from app.services.admin_auth import password_ok

    if not await password_ok(db, user.id, body.password):
        raise HTTPException(403, "Wrong password - this PC was not paired.")
    result = await local_agent.pair_this_pc(by=f"user ({client_ip(request)})")
    return {**result, "status": await local_agent.local_agent_status()}


@router.post("/api/devices/local/start")
async def api_local_start(user: CurrentUser) -> dict[str, Any]:
    result = await local_agent.start_this_pc()
    return {**result, "status": await local_agent.local_agent_status()}


@router.post("/api/devices/local/stop")
async def api_local_stop(user: CurrentUser) -> dict[str, Any]:
    """Stop the agent and its autostart (paired: Start brings it back without a new pairing)."""
    result = await local_agent.stop_this_pc(disable=True)
    return {**result, "status": await local_agent.local_agent_status()}


@router.delete("/api/devices/local")
async def api_local_unpair(request: Request, user: CurrentUser) -> dict[str, Any]:
    result = await local_agent.unpair_this_pc(by=f"user ({client_ip(request)})")
    return {**result, "status": await local_agent.local_agent_status()}


# =============================================================================== browser sessions + blocking
@router.get("/api/devices/sessions")
async def api_sessions(request: Request, user: CurrentUser, db: DbSession, offset: int = 0,
                       limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    current = _current_session_id(request)
    if current:  # this request is activity of the current session
        await db.execute(update(UserSession).where(UserSession.id == current).values(last_seen_at=datetime.now(UTC)))
        await db.commit()
    items, more = await svc.list_sessions(db, user.id, current_id=current, offset=off, limit=lim)
    return page(items, off, lim, more)


async def _session_for(db: Any, session_id: str, user_id: int) -> UserSession:
    row = await db.get(UserSession, session_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(404, "Session not found (already signed out?).")
    return row


def _is_self(request: Request, row: UserSession, by_ip: bool) -> bool:
    return (row.id == _current_session_id(request) or bool(row.client_id and row.client_id == client_id(request))
            or (by_ip and row.ip == client_ip(request)))


SELF_WARNING = ("This is the device you are using right now. Blocking it signs you out here immediately and this "
                "browser cannot sign in again until you unblock it from another device.")


@router.post("/api/devices/sessions/{session_id}/signout")
async def api_signout_session(session_id: str, body: BlockBody, request: Request, user: CurrentUser,
                              db: DbSession) -> dict[str, Any]:
    row = await _session_for(db, session_id, user.id)
    if _is_self(request, row, False) and not body.confirm_self:
        raise HTTPException(409, "This is the session you are using right now - use Sign out instead, or confirm.")
    return await svc.signout_session(db, row.id, user_id=user.id)


@router.post("/api/devices/sessions/{session_id}/block")
async def api_block_session(session_id: str, body: BlockBody, request: Request, user: CurrentUser,
                            db: DbSession) -> dict[str, Any]:
    """Block a browser: its client id, and by default its IP address too (a fresh cookie jar does not get it back
    in). The answer says whether the IP was blocked (``ip_blocked`` / ``ip_note``) and, in ``notice``, that a
    device which knows the password can still sign in from another network until ADMIN_PASSWORD is changed."""
    row = await _session_for(db, session_id, user.id)
    if _is_self(request, row, body.by_ip is True) and not body.confirm_self:
        raise HTTPException(409, SELF_WARNING)
    ip, note = await svc.ip_block_plan(db, row.ip, client_id=row.client_id, by_ip=body.by_ip)
    data = await svc.block_client(db, client_id=row.client_id, ip=ip, label=row.device_label or "",
                                  reason=body.reason, by="user", user_id=user.id, ip_note=note)
    return {"ok": True, **data}


@router.get("/api/devices/blocked")
async def api_blocked(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    items, more = await svc.list_blocked(db, off, lim)
    return page(items, off, lim, more)


@router.delete("/api/devices/blocked/{blocked_id:int}")
async def api_unblock_client(blocked_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if not await svc.unblock_client(db, blocked_id, by="user", user_id=user.id):
        raise HTTPException(404, "Not blocked.")
    return {"ok": True}
