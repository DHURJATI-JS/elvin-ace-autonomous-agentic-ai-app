"""``device.*`` tools (docs/TOOLS.md "devices" row): control paired device agents and stop/block devices.

* ``device`` arguments take an id or a (fuzzy) name: "Gaming PC", "my gaming pc", "the mac" - or "this device" and
  its aliases ("my pc", "here", "localhost" ... ``svc.is_self_ref``): the device the user is chatting FROM, found
  from ``meta.origin`` (ip, client_id, label) of their chat message (:func:`chat_origin`, ``svc.resolve_self``).
  When that is the PC Elvin Ace runs on and no agent runs there, the tool returns an approval card "Pair this PC so
  Elvin can control it" (app/services/local_agent.py) - never pairing by itself - and the request runs once the
  agent is online.
* Browser sessions and tabs are never devices: ``device.list`` lists them only so they can be signed out / blocked.
* ``device.network_info`` reads the network configuration (ipconfig /all, ip addr, ifconfig) - read-only, no
  approval. "Launching" ipconfig / ifconfig becomes that read (a console command is not an app).
* Every command goes through the server allow-list (app/services/devices.py) and the device's own local policy.
* Tools never claim success they did not achieve: the result is what the agent reported (``status`` ok / error /
  refused / timeout). Failures another try cannot fix (no such device, not paired, offline, refused) carry
  ``retryable: False``: the planner then answers at once instead of reflecting.
* Approvals: the planner gates device.power / device.claude_code / device.block (and any device step its data-flow
  or reflection rules stop) with its own dialog and re-runs the step with ``ctx.extra = {"approved": True,
  "approval_id": ...}`` - a decided ``planner.step`` approval that showed exactly these arguments counts
  (``app.skills.tools.planner_preapproval``, shared by every gated tool), so the user is not asked twice. Every
  other approval-gated action (sensitive clicks, Enter, raw clicks, power through device.command...) creates a
  stand-alone approval and returns ``status: awaiting_approval`` at once (no worker ever waits on a person); the
  command runs when the user approves.
* The right window: typing, keys and clicks take ``expect_window`` (the agent refuses when another window has the
  focus and names it - nothing lands in the wrong app). When a call names no window but this turn launched or
  focused an app on that device, that app is expected (:func:`intended_window`); ``device.launch_app`` brings the new
  window to the front. An agent older than 1.2 cannot check: its result is compared with the intended app, and a
  different window makes the call fail honestly ("this went into Brave, not VS Code").
* ``device.run_recipe`` runs a tested procedure from ``training/recipes`` (app/services/recipes.py) step by step;
  one that sends something or instructs an AI agent asks first, showing the exact text. A failed step hands over to
  the adaptive loop with the same approval and scope.
* ``device.operate`` (app/services/ui_operate.py) operates an app adaptively - elements by name (UI Automation,
  OCR), the app started when needed, one model-chosen action at a time inside the approved scope - and asks the user
  to show the steps when it cannot find something (teach mode, app/services/procedures.py).
* ``device.click_on`` clicks ONE described thing ("the gear icon at the top right"): by its name when it has one,
  else by looking at the app's window with a grid (app/services/vision_grid.py) - the marked screenshot comes back as
  a chat image. ``device.open_document`` opens an existing document by name: one of this app's documents in its editor
  (in the device's browser), else a file in the device's Documents / Desktop / Downloads folders.
* All of it can be scheduled (app/services/scheduled_tasks.py): the approval is given when the task is saved and states
  the device, app, exact text and Enter (:func:`explain_step`); at its time each step has a recorded pre-approval for
  exactly that call, accepted by :func:`preapproval` - another text, app or device is not covered.
* ``device.launch_app`` with the name of a website ("YouTube", "Gmail") opens it in the device's default browser.
* "tell / ask / say ... to Claude Code" is the Claude Code panel in VS Code: ``device.claude_code`` (a headless
  ``claude -p`` run in a named folder) hands such requests to the panel recipe.
"""

from __future__ import annotations

import json
import logging
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from app.core.guards import norm_ip
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Message
from app.models.devices import BlockedClient, Device
from app.models.user_session import UserSession
from app.services import device_intents, local_agent, ui_operate
from app.services import devices as svc
from app.services import recipes as recipes_svc
from app.services.approvals import create_approval
from app.services.block_reason import reason_for
from app.services.realtime import presence_list
from app.skills.tools import (
    ToolContext,
    ask_approval,
    planner_preapproval,
    preapproval,
    register_call_executors,
    tool,
    user_text,
)

logger = logging.getLogger(__name__)

__all__ = ["approve_and_run", "chat_origin", "intended_window", "pick_device", "planner_preapproval",
           "remember_target", "request_text", "run_device_action"]

_DEVICE = {"type": ["string", "integer"],
           "description": "Device id or name (fuzzy, e.g. 'my gaming pc'); 'this device' / 'my pc' / 'here' = the "
                          "device the user is chatting from. Browser sessions are not devices."}
#: The tool context of the device skill handler that is running (set by :func:`request_text`, which every handler
#: calls first): :func:`pick_device` reads the chat origin through it.
_SKILL_CTX: ContextVar[ToolContext | None] = ContextVar("device_skill_ctx", default=None)
#: HTTP-like status of a DeviceError that another try may fix (device unreachable, slow, rate limit).
_RETRYABLE_STATUS = {429, 502, 503, 504}
#: Input actions that must land in the intended window (``expect_window``).
INPUT_ACTIONS = frozenset({"type_text", "hotkey", "click_text", "click_xy"})
#: The app this turn last launched or focused on a device: ``(turn, device id) -> (app, time)``.
_INTENDED: dict[tuple[str, int], tuple[str, float]] = {}
INTENDED_TTL_S = 15 * 60
_WINDOW = {"type": "string", "minLength": 1, "maxLength": 120,
           "description": "App or window title that must have the focus (e.g. 'VS Code', 'Notepad'); the device "
                          "refuses and does nothing when another window has it."}
_REGION = {"anyOf": [{"enum": list(svc.REGION_NAMES)},
                     {"type": "array", "minItems": 4, "maxItems": 4,
                      "items": {"type": "number", "minimum": 0, "maximum": 1}}],
           "description": "Part of the window to look in: bottom-right, top, left ... or [x0, y0, x1, y1] fractions."}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


async def _say(ctx: ToolContext, message: str) -> None:
    try:
        await ctx.say(message)
    except Exception:  # progress must never break a tool
        logger.debug("progress callback failed", exc_info=True)


def _failure(error: str, *, status: int | None = None, **extra: Any) -> dict[str, Any]:
    """A failed device tool call; ``retryable`` tells the planner whether reflecting on it can help."""
    return {"ok": False, "done": False, **extra, "error": error,
            "retryable": status in _RETRYABLE_STATUS if status is not None else False}


async def chat_origin(ctx: ToolContext | None) -> dict[str, Any] | None:
    """Where the user is chatting from: ``meta.origin`` (ip, client_id, label) of the chat message this call answers
    - the reply's ``reply_to``, else the latest user message of ``ctx.chat_id``. None without a chat or origin."""
    chat_id = getattr(ctx, "chat_id", None) if ctx is not None else None
    if not chat_id:
        return None
    extra = ctx.extra if isinstance(ctx.extra, dict) else {}
    assistant_id = extra.get("assistant_id") if isinstance(extra.get("assistant_id"), int) else None
    try:
        async with get_sessionmaker()() as db:
            msg = None
            if assistant_id:
                reply = await db.get(Message, assistant_id)
                ref = (reply.meta or {}).get("reply_to") if reply is not None else None
                if str(ref or "").isdigit():
                    found = await db.get(Message, int(ref))
                    msg = found if found is not None and found.chat_id == chat_id and found.role == "user" else None
            if msg is None:
                stmt = select(Message).where(Message.chat_id == chat_id, Message.role == "user")
                if assistant_id:
                    stmt = stmt.where(Message.id < assistant_id)
                msg = (await db.execute(stmt.order_by(Message.id.desc()).limit(1))).scalars().first()
            await db.commit()
    except Exception:  # the origin only refines the choice: never break the tool
        logger.debug("chat origin lookup failed", exc_info=True)
        return None
    origin = (msg.meta or {}).get("origin") if msg is not None else None
    if not isinstance(origin, dict) or not origin.get("ip"):
        return None
    return {"ip": norm_ip(str(origin["ip"]))[:64], "client_id": str(origin.get("client_id") or "")[:80] or None,
            "label": str(origin.get("label") or "")[:80] or None}


async def _resolve(ref: Any, kinds: tuple[str, ...] = ("agent",), ctx: ToolContext | None = None) -> Device:
    origin = await chat_origin(ctx) if svc.is_self_ref(ref) else None
    async with get_sessionmaker()() as db:
        return await svc.resolve_device(db, ref, kinds=kinds, origin=origin)


async def _this_pc_offer(ctx: ToolContext, device: Device, then: dict[str, Any]) -> dict[str, Any] | None:
    """This PC chosen while its agent is not connected: started again at once when it is enabled (it crashed);
    when the user stopped it, an approval card offers to start it - never silently. None = go ahead."""
    if not svc.is_this_pc(device) or svc.device_online(device) or device.blocked:
        return None
    if await local_agent.ensure_running():
        return None
    status = await local_agent.local_agent_status()
    if status["enabled"] or status["online"]:  # enabled but it did not come up: the readiness check says why
        return None
    return await local_agent.request_local_agent(ctx, then=then, reason="This PC's agent was stopped.")


def _compact(value: Any, depth: int = 0) -> Any:
    """Keep tool results small (8K-context models): long lists/strings are cut."""
    if isinstance(value, dict):
        return {k: _compact(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        limit = 25 if depth else 40
        items = [_compact(v, depth + 1) for v in value[:limit]]
        return [*items, f"... {len(value) - limit} more"] if len(value) > limit else items
    if isinstance(value, str) and len(value) > 1500:
        return value[:1500] + "…"
    return value


def _turn_key(ctx: ToolContext | None) -> str | None:
    """The chat turn a call belongs to (the reply being written, else the job)."""
    if ctx is None:
        return None
    extra = ctx.extra if isinstance(ctx.extra, dict) else {}
    assistant_id = extra.get("assistant_id")
    if isinstance(assistant_id, int) and not isinstance(assistant_id, bool):
        return f"a{assistant_id}"
    return f"j{ctx.job_id}" if ctx.job_id else None


def remember_target(ctx: ToolContext | None, device_id: int, app: Any) -> None:
    """This turn launched / focused ``app`` on the device: its later typing, keys and clicks expect that window."""
    key = _turn_key(ctx)
    name = " ".join(str(app or "").split())[:120]
    if not key or not name:
        return
    now = time.monotonic()
    for old, (_app, at) in list(_INTENDED.items()):
        if now - at > INTENDED_TTL_S:
            _INTENDED.pop(old, None)
    _INTENDED[(key, int(device_id))] = (name, now)


def intended_window(ctx: ToolContext | None, device_id: int) -> str | None:
    key = _turn_key(ctx)
    found = _INTENDED.get((key, int(device_id))) if key else None
    return found[0] if found and time.monotonic() - found[1] <= INTENDED_TTL_S else None


def _tool_result(device: Device, action: str, cmd: dict[str, Any]) -> dict[str, Any]:
    status = cmd.get("status")
    if action == "network_info" and status == "ok":
        return _network_result(device, cmd)
    if action == "run_console" and status == "ok":
        return _console_result(device, cmd)
    out: dict[str, Any] = {"ok": status == "ok", "done": status == "ok", "device": device.name,
                           "device_id": device.id, "action": action, "command_id": cmd.get("id"), "status": status,
                           "summary": cmd.get("summary")}
    if status != "ok":
        out["error"] = cmd.get("error") or status
        if status == "refused":  # the device's policy or the AI rules said no: retrying cannot change that
            out["retryable"] = False
    data = dict(cmd.get("result") or {})
    if data.get("window_mismatch"):  # nothing was done: another window had the focus (the agent says which)
        out["window_mismatch"] = True
        out["focused_window"] = (data.get("focused") or {}).get("app")
        out["expected_window"] = data.get("expected")
    image = data.get("image") or cmd.get("image")
    if image:
        out["image"] = image
        out["artifacts"] = [{"type": "image", "url": image, "title": f"Screenshot of {device.name}"}]
    if data:
        out["data"] = _compact(data)
    return out


def _network_result(device: Device, cmd: dict[str, Any]) -> dict[str, Any]:
    """network_info: the one-line digest first (the planner shows the model only the start of a result), the
    adapters, the full text (capped, secrets redacted by the agent) and a link to it under the reply."""
    data = dict(cmd.get("result") or {})
    adapters = [{k: a.get(k) for k in ("name", "status", "ipv4", "ipv6", "gateway", "dns", "mac") if a.get(k)}
                for a in (data.get("adapters") or [])[:12] if isinstance(a, dict)]
    out: dict[str, Any] = {"ok": True, "done": True, "device": device.name,
                           "summary": data.get("message") or cmd.get("summary"), "adapters": adapters,
                           "hostname": data.get("hostname"), "command": data.get("command"),
                           "device_id": device.id, "action": "network_info", "command_id": cmd.get("id"),
                           "status": "ok", "text": str(data.get("text") or "")[:16000]}
    if cmd.get("id"):
        out["artifacts"] = [{"type": "link", "url": f"/api/devices/commands/{int(cmd['id'])}/output",
                             "title": f"Full output of {data.get('command') or 'ipconfig'} on {device.name}"}]
    return out


def _console_result(device: Device, cmd: dict[str, Any]) -> dict[str, Any]:
    """run_console: the output (capped by DEVICE_CONSOLE_OUTPUT_CHARS, code-block friendly), the exit code and a link
    to the full text. ``ok`` means the command ran; a non-zero exit code is reported, not hidden."""
    data = dict(cmd.get("result") or {})
    command = str(data.get("command") or "the command")
    code = data.get("exit_code")
    text = str(data.get("text") or "").replace("```", "'''")
    limit = max(500, int(svc.CONSOLE_OUTPUT_CHARS))
    shown = text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n… (cut - full output linked below)"
    out: dict[str, Any] = {"ok": True, "done": True, "device": device.name, "device_id": device.id,
                           "action": "run_console", "command_id": cmd.get("id"), "status": "ok", "command": command,
                           "exit_code": code, "elevated": bool(data.get("elevated")),
                           "summary": f"{command} finished on {device.name} with exit code {code}"
                                      + (" (as administrator)" if data.get("elevated") else ""),
                           "text": shown or "(no output)"}
    if cmd.get("id"):
        out["artifacts"] = [{"type": "link", "url": f"/api/devices/commands/{int(cmd['id'])}/output",
                             "title": f"Full output of {command} on {device.name}"}]
    return out


async def _mark_executed(approval_id: int, result: dict[str, Any]) -> None:
    summary = {k: v for k, v in result.items() if k in ("ok", "status", "summary", "error", "command_id")}
    async with get_sessionmaker()() as db:
        await db.execute(update(Approval).where(Approval.id == approval_id, Approval.status == "approved")
                         .values(status="executed" if result.get("ok") else "failed", result=summary))
        await db.commit()


async def approve_and_run(ctx: ToolContext, device: Device, action: str, args: dict[str, Any], *,
                          reason: str | None = None, risk: str | None = None, tool: str | None = None,
                          tool_args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run an approval-gated command: at once when the chat already approved this exact call, otherwise ask the
    user (dialog on every device) and return ``awaiting_approval`` - the command runs when they approve."""
    via = await planner_preapproval(ctx, tool, tool_args)
    if via is not None:
        try:
            appr = await svc.record_preapproved(device, action, args, via_approval_id=via, chat_id=ctx.chat_id,
                                                skill=ctx.skill)
            await _say(ctx, f"Approved - connecting to device {device.name}…")
            cmd = await svc.execute_approved(appr, user_id=ctx.user_id, wait=True,
                                             on_progress=ctx.say if ctx.step else None)
        except svc.DeviceError as exc:
            return _failure(exc.detail, status=exc.status_code, device=device.name, action=action)
        result = _tool_result(device, action, cmd)
        result["approval_ref"] = appr.id  # not "approval_id": the planner reads that key as "still pending"
        await _mark_executed(appr.id, result)
        return result
    try:  # stand-alone (no job id): the approval's executor sends the command when the user says yes
        appr = await svc.request_approval(device, action, args, requested_by="ai", reason=reason, risk=risk,
                                          job_id=None, chat_id=ctx.chat_id, skill=ctx.skill, user_id=ctx.user_id)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, device=device.name, action=action)
    await _say(ctx, f"Waiting for your approval: {appr.title}")
    return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": appr.id,
            "device": device.name, "action": action,
            "message": f"Asked for your approval ({appr.title}). Nothing has been done yet - it runs on "
                       f"{device.name} as soon as you approve it (result on the Devices page and in the terminal)."}


async def run_device_action(ctx: ToolContext, device_ref: Any, action: str, args: dict[str, Any], *,
                            tool: str | None = None, tool_args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the device, run one allow-listed action and report exactly what happened. "This device" on this PC
    without a running agent returns the pairing offer (an approval card) instead."""
    note = None
    if action == "launch_app" and not args.get("args") and svc.is_network_command(args.get("app")):
        note = (f"“{args.get('app')}” is a console command, not an app: its output (the network configuration) is "
                "read instead - read-only.")
        action, args = "network_info", {}
        tool, tool_args = "device.network_info", {"device": device_ref}
    elif action == "launch_app" and not args.get("args") and device_intents.site_url(args.get("app")):
        note = f"“{args.get('app')}” is a website, not an app: it is opened in the default browser."
        action, args = "open_url", {"url": device_intents.site_url(args.get("app"))}
        tool, tool_args = "device.open_url", {"device": device_ref, **args}
    # the request to run once This PC is online, when it has to be paired / started first (with the user's approval)
    then = {"tool": tool or "device.command",
            "args": dict(tool_args) if tool and tool_args is not None else
            {"device": device_ref, "action": action, "args": args}}
    try:
        device = await _resolve(device_ref, ctx=ctx)
    except svc.LocalAgentNeeded as exc:
        return await local_agent.request_local_agent(ctx, then=then, reason=exc.detail)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code)
    offer = await _this_pc_offer(ctx, device, then)
    if offer is not None:
        return offer
    inferred = None
    if action in INPUT_ACTIONS and not args.get("expect_window") and not args.get("window") \
            and not args.get("dry_run"):
        inferred = intended_window(ctx, device.id)  # this turn launched / focused that app: type there, nowhere else
        if inferred and svc.window_checks(device):
            args = {**args, "expect_window": inferred}
    await _say(ctx, f"Connecting to device {device.name}…")
    try:
        cmd = await svc.run_command(device.id, action, args, requested_by="ai", user_id=ctx.user_id,
                                    job_id=ctx.job_id, on_progress=ctx.say if ctx.step else None)
    except svc.ApprovalRequired as exc:
        return await approve_and_run(ctx, device, action, args, reason=exc.reason, risk=exc.risk, tool=tool,
                                     tool_args=tool_args)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, device=device.name, action=action)
    result = _tool_result(device, action, cmd)
    if inferred and result.get("ok") and not svc.window_checks(device):
        reported = cmd.get("result") if isinstance(cmd.get("result"), dict) else {}
        if svc.window_ok(reported, inferred) is False:  # an old agent acted in whatever window had the focus
            where = reported.get("window") or "another window"
            result.update(ok=False, done=False, status="wrong_window", retryable=False, window_mismatch=True,
                          focused_window=where, expected_window=inferred,
                          error=f"This went into {where}, not {inferred}: the Elvin agent on {device.name} is older "
                                "than 1.2 and cannot check the window first - update it.")
    if result.get("ok") and action in ("launch_app", "focus_window"):
        target = args.get("app") or args.get("title")
        remember_target(ctx, device.id, target)
        if action == "launch_app" and svc.window_checks(device) and "focus_window" in (device.capabilities or []):
            result.update(await _bring_to_front(ctx, device, str(target)))
    if note:
        result["note"] = note
    return result


async def _bring_to_front(ctx: ToolContext, device: Device, app: str) -> dict[str, Any]:
    """After a launch: wait for the app's window and focus it, so the next typing goes there (Windows keeps the
    old window in front when a background program starts an app)."""
    try:
        cmd = await svc.run_command(device.id, "focus_window", {"app": app, "wait_s": 10}, requested_by="ai",
                                    user_id=ctx.user_id, job_id=ctx.job_id)
    except svc.DeviceError as exc:
        return {"focused": False, "note": f"{app} was started, but its window could not be brought to the front: "
                                          f"{exc.detail}"}
    if cmd.get("status") == "ok":
        window = ((cmd.get("result") or {}).get("window") or {}).get("app") or app
        return {"focused": True, "window": window}
    return {"focused": False, "note": f"{app} was started, but its window did not come to the front: "
                                      f"{cmd.get('error') or cmd.get('status')}"}


# =============================================================================== shared by the device skills
TEXT_KEYS = ("request", "symptom", "query", "goal", "prompt", "message", "user_text", "instruction", "text")


def _asked(ctx: ToolContext | None) -> str:
    """The user's message a call answers, to notice a text that is the request itself. A scheduled action has none: its
    exact text was shown and approved when it was scheduled (its title is the request, possibly cut)."""
    extra = ctx.extra if ctx is not None and isinstance(ctx.extra, dict) else {}
    return "" if extra.get("scheduled_task_id") else str(extra.get("user_text") or "")


def schedulable_step(step: dict[str, Any], request: str) -> dict[str, Any]:
    """"In 10 minutes tell Claude Code to run the tests" planned as a headless ``device.claude_code`` run: that tool
    hands such a request to the Claude Code panel's procedure when it runs, which asks for its own approval - too late
    for a scheduled action. So the procedure, with the exact message, is what gets scheduled and approved."""
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if step.get("tool") != "device.claude_code" or not request:
        return step
    panel = recipes_svc.redirect_for("device.claude_code", request)
    if panel is None:
        return step
    return {"tool": "device.run_recipe", "args": {"recipe": panel.recipe.id, "inputs": panel.inputs,
                                                  "device": args.get("device") or "this device"}}


def _quoted_block(text: str) -> str:
    """The exact text in a code block that nothing inside it can close."""
    fence = "~~~"
    while fence in text:
        fence += "~"
    return f"\n\n{fence}text\n{text}\n{fence}\n"


def explain_step(tool: str, args: dict[str, Any], device_name: str | None = None) -> str | None:
    """What a remote-control step does, for an approval that is given long before it runs: the device, the app, the
    exact text and whether Enter is pressed. None for the other tools."""
    where = f"**{device_name or args.get('device') or 'this device'}**"
    enter, no_enter = "Then it **presses Enter** to send it.", "It does **not** press Enter."
    if tool == "device.operate":
        app = f"**{ui_operate.profile_for(str(args.get('app') or ''), str(args.get('goal') or '')).label}**"
        text = str(args.get("text") or "")
        if text:
            return (f"In {app} on {where}: {args.get('goal')}. It types exactly this text:{_quoted_block(text)}"
                    + (enter if args.get("submit") else no_enter))
        what = f"clicks “{args['target']}”" if args.get("target") else "clicks and navigates"
        return f"In {app} on {where}: {args.get('goal')} - it {what}. It types nothing. {no_enter}"
    if tool == "device.click_on":
        how = "double-clicks" if args.get("double") else "clicks"
        return (f"In **{args.get('app') or 'the app in front'}** on {where}: it moves the mouse and {how} "
                f"“{args.get('description')}”. It types nothing. {no_enter}")
    if tool == "device.type":
        window = args.get("expect_window") or "the window in front at that time"
        return (f"In **{window}** on {where}: it types exactly this text:"
                f"{_quoted_block(str(args.get('text') or ''))}{enter if args.get('enter') else no_enter}")
    if tool == "device.run_recipe":
        recipe = recipes_svc.get(args.get("recipe"))
        if recipe is None or recipe.kind != "device":
            return None
        inputs = args.get("inputs") if isinstance(args.get("inputs"), dict) else {}
        names = (next(iter(recipe.apps.values()), {}) or {}).get("names") or []
        app = f" (app: **{names[0]}**)" if names else ""
        show = recipe.approval.get("show")
        text = str(inputs.get(show) or "") if show else ""
        said = f"It types exactly this text:{_quoted_block(text)}" if text else "It types nothing. "
        return f"{recipe.title} on {where}{app}. {said}{enter if recipes_svc.presses_enter(recipe) else no_enter}"
    return None


def request_text(args: dict[str, Any], ctx: ToolContext | None = None) -> str:
    """The user's request from a skill call (whatever the manifest named the input). Also remembers ``ctx`` for
    :func:`pick_device` (the chat origin decides what "this device" means)."""
    if ctx is not None:
        _SKILL_CTX.set(ctx)
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = (ctx.extra if ctx else {}) or {}
    value = extra.get("user_text")
    return value.strip() if isinstance(value, str) else ""


async def pick_device(args: dict[str, Any], text: str,
                      ctx: ToolContext | None = None) -> tuple[Device | None, str, str | None]:
    """Device for a skill call -> ``(device, text without the device phrase, error)``: the ``device`` argument, a
    device named in the text ("...on my gaming pc"), "this device" in the text (the device the user chats from), or
    the only online agent. "This device" = this PC without a running agent: the error says so and the pairing
    offer (approval dialog) is shown - nothing is paired without the user's approval."""
    ctx = ctx or _SKILL_CTX.get()
    ref = args.get("device") or args.get("device_id") or args.get("device_name")
    phrase = ""
    try:
        async with get_sessionmaker()() as db:
            if ref not in (None, ""):
                origin = await chat_origin(ctx) if svc.is_self_ref(ref) else None
                return await svc.resolve_device(db, ref, origin=origin), text, None
            agents = list((await db.execute(select(Device).where(Device.kind == "agent"))).scalars().all())
            found, phrase = svc.find_device_in_text(text, agents)
            if found is not None:
                return found, " ".join(text.replace(phrase, " ").split()) if phrase else text, None
            phrase = svc.find_self_phrase(text)
            if phrase:
                device = svc.resolve_self(agents, await chat_origin(ctx), phrase)
                return device, " ".join(text.replace(phrase, " ").split()) or text, None
            return await svc.resolve_device(db, None), text, None
    except svc.LocalAgentNeeded as exc:
        offer = await local_agent.request_local_agent(ctx or ToolContext(), reason=exc.detail)
        return None, text, offer.get("error") or offer.get("message") or exc.detail
    except svc.DeviceError as exc:
        return None, text, exc.detail


# =============================================================================== tools
async def _this_device(ctx: ToolContext, rows: list[Device]) -> dict[str, Any] | None:
    """For device.list: the browser the user chats from and the device "this device" means for it."""
    origin = await chat_origin(ctx)
    if origin is None:
        return None
    out: dict[str, Any] = {"you_chat_from": f"{origin.get('label') or 'a browser'} ({origin['ip']})"}
    try:
        out["this_device_is"] = svc.resolve_self(rows, origin).name
    except svc.LocalAgentNeeded:
        out["this_device_is"] = "this PC - not paired yet (Elvin offers to pair it, with your approval)"
    except svc.DeviceError:
        out["this_device_is"] = "unknown - say which device"
    return out


@tool("device.list", "Paired computers (Elvin agents) + status. Browser sessions/tabs are NOT devices: no "
      "commands. Also: this PC's agent.", category="devices", params=_schema({}, []))
async def device_list(ctx: ToolContext) -> dict[str, Any]:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as db:
        devices = (await db.execute(select(Device).order_by(Device.name))).scalars().all()
        sessions = (await db.execute(select(UserSession).where(UserSession.expires_at > now)
                                     .order_by(UserSession.created_at.desc()).limit(20))).scalars().all()
    online_clients = {p.get("client_id") for p in presence_list(ctx.user_id) if p.get("client_id")} \
        if ctx.user_id else set()
    agents = [d for d in devices if d.kind == "agent"]
    note = ("'browsers' are signed-in browser sessions (phones, tabs), NOT devices: they can only be signed out or "
            "blocked.")
    if not agents:
        note += " No computer is paired yet: Elvin can pair this PC (it asks for your approval first)."
    # the devices come first and short: the answer is written from the beginning of this result, and a long note with
    # every capability hid the devices from it ("You have no devices paired yet", live, 2026-12-20)
    online = [d.name for d in devices if svc.device_online(d)]
    summary = (f"{len(devices)} paired, {len(online)} online" + (f": {', '.join(online[:10])}" if online else "")
               if devices else "No device is paired yet")
    out: dict[str, Any] = {"ok": True, "summary": summary, "note": note}
    current = await _this_device(ctx, list(devices))
    this_pc = await local_agent.local_agent_status()
    out["devices"] = [{"id": d.id, "name": d.name, "kind": d.kind, "os": d.os, "online": svc.device_online(d),
                       **({"blocked": True} if d.blocked else {}), **({"this_pc": True} if svc.is_this_pc(d) else {}),
                       "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None} for d in devices]
    if current:
        out["current"] = current
    out["this_pc"] = {"name": this_pc["name"], "paired": this_pc["paired"], "state": this_pc["state"]}
    out["limit"] = svc.device_limit()
    out["browsers"] = [{"session_id": s.id, "label": s.device_label or "browser", "ip": s.ip,
                        "online": bool(s.client_id and s.client_id in online_clients),
                        "signed_in_at": s.created_at.isoformat() if s.created_at else None} for s in sessions]
    out["capabilities"] = {d.name: list(d.capabilities or []) for d in devices}
    return out


@tool("device.open_url", "Open a web page (http/https) in the default browser of a device, e.g. a YouTube video.",
      category="devices", risk="low",
      params=_schema({"device": _DEVICE, "url": {"type": "string", "minLength": 4, "maxLength": 2048}},
                     ["device", "url"]))
async def device_open_url(ctx: ToolContext, device: Any, url: str) -> dict[str, Any]:
    return await run_device_action(ctx, device, "open_url", {"url": url}, tool="device.open_url",
                                   tool_args={"device": device, "url": url})


@tool("device.network_info", "Read-only network config of a device (ipconfig /all, ip addr): IPs, MAC, DNS, "
      "gateway, Wi-Fi. For 'ipconfig'/'my ip'.", category="devices", risk="low",
      params=_schema({"device": _DEVICE}, []))
async def device_network_info(ctx: ToolContext, device: Any = None) -> dict[str, Any]:
    ref = device if device not in (None, "") else "this device"
    return await run_device_action(ctx, ref, "network_info", {}, tool="device.network_info",
                                   tool_args={"device": device} if device not in (None, "") else {})


@tool("device.run_console", "Run ONE allow-listed console command on a device and get its output + exit code (no "
      "shell): ipconfig [/all], ping, tracert, nslookup, systeminfo, getmac, whoami, netstat [-ano], sfc /scannow | "
      "/verifyonly, chkdsk [C:] /scan, DISM /Online /Cleanup-Image /CheckHealth|/ScanHealth|/RestoreHealth. sfc, DISM "
      "and chkdsk run as administrator (the device's UAC prompt) and need the user's approval.",
      category="devices", risk="low",
      params=_schema({"device": _DEVICE, "command": {"type": "string", "minLength": 2, "maxLength": 200},
                      "elevated": {"type": "boolean"}}, ["device", "command"]))
async def device_run_console(ctx: ToolContext, device: Any, command: str, elevated: bool | None = None,
                             ) -> dict[str, Any]:
    try:
        args = svc.console_args(command, elevated)
    except ValueError as exc:
        return _failure(f"Not run: {exc}. Only allow-listed console commands run on devices (no shell).")
    shown: dict[str, Any] = {"device": device, "command": command}
    if elevated is not None:
        shown["elevated"] = elevated
    return await run_device_action(ctx, device, "run_console", args, tool="device.run_console", tool_args=shown)


@tool("device.launch_app", "Launch an installed app on a device ('this device' = the user's). ipconfig: use "
      "device.network_info. Uses the OS app launcher - never a shell; args (e.g. cmd /k ipconfig for a visible "
      "console the user asked for) always need the user's approval.", category="devices", risk="low",
      params=_schema({"device": _DEVICE, "app": {"type": "string", "minLength": 1, "maxLength": 80},
                      "args": {"type": "array", "minItems": 1, "maxItems": 8,
                               "items": {"type": "string", "minLength": 1, "maxLength": 200}}},
                     ["device", "app"]))
async def device_launch_app(ctx: ToolContext, device: Any, app: str, args: list[str] | None = None) -> dict[str, Any]:
    command: dict[str, Any] = {"app": app}
    shown: dict[str, Any] = {"device": device, "app": app}
    if args:
        command["args"] = shown["args"] = list(args)
    return await run_device_action(ctx, device, "launch_app", command, tool="device.launch_app", tool_args=shown)


@tool("device.screenshot", "Take a (downscaled) screenshot of a device's screen; returns an image artifact.",
      category="devices", risk="low",
      params=_schema({"device": _DEVICE, "max_width": {"type": "integer", "minimum": 320, "maximum": 2560}},
                     ["device"]))
async def device_screenshot(ctx: ToolContext, device: Any, max_width: int | None = None) -> dict[str, Any]:
    args: dict[str, Any] = {}
    if max_width:
        args["max_width"] = max_width
    return await run_device_action(ctx, device, "screenshot", args, tool="device.screenshot",
                                   tool_args={"device": device, "max_width": max_width})


@tool("device.click_text", "Find text on a device's screen with OCR and click it (buttons, links, menu items). "
      "expect_window = the app whose window must have the focus; region = where in it (e.g. bottom-right). "
      "Clicking things like Delete/Send/Post/Buy needs the user's approval.", category="devices", risk="medium",
      params=_schema({"device": _DEVICE, "text": {"type": "string", "minLength": 1, "maxLength": 120},
                      "nth": {"type": "integer", "minimum": 1, "maximum": 20}, "double": {"type": "boolean"},
                      "button": {"enum": ["left", "right", "middle"]}, "expect_window": _WINDOW,
                      "region": _REGION}, ["device", "text"]))
async def device_click_text(ctx: ToolContext, device: Any, text: str, nth: int | None = None,
                            double: bool | None = None, button: str | None = None, expect_window: str | None = None,
                            region: Any = None) -> dict[str, Any]:
    args: dict[str, Any] = {"text": text}
    for key, value in (("nth", nth), ("double", double), ("button", button), ("expect_window", expect_window),
                       ("region", region)):
        if value is not None:
            args[key] = value
    return await run_device_action(ctx, device, "click_text", args, tool="device.click_text",
                                   tool_args={"device": device, "text": text, "nth": nth, "double": double,
                                              "button": button, "expect_window": expect_window, "region": region})


@tool("device.type", "Type ONLY the text meant for the app (e.g. 'hi', not the user's request) on a device. "
      "expect_window = the app that must have the focus (else nothing is typed). target = text on screen to click "
      "first (OCR). Pressing Enter needs approval; terminals are refused by the device.",
      category="devices", risk="medium",
      params=_schema({"device": _DEVICE, "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                      "target": {"type": "string", "minLength": 1, "maxLength": 120}, "enter": {"type": "boolean"},
                      "secret": {"type": "boolean"}, "expect_window": _WINDOW}, ["device", "text"]))
async def device_type(ctx: ToolContext, device: Any, text: str, target: str | None = None, enter: bool = False,
                      secret: bool = False, expect_window: str | None = None) -> dict[str, Any]:
    args: dict[str, Any] = {"text": text}
    if target:
        args["target"] = target
    if enter:
        args["enter"] = True
    if secret:
        args["secret"] = True
    if expect_window:
        args["expect_window"] = expect_window
    return await run_device_action(ctx, device, "type_text", args, tool="device.type",
                                   tool_args={"device": device, "text": text, "target": target, "enter": enter,
                                              "secret": secret, "expect_window": expect_window})


@tool("device.focus_window", "Bring an app's window to the front on a device (raise + focus), e.g. before typing. "
      "app = app name ('VS Code'), or title = window title; wait_s waits for a starting app.", category="devices",
      risk="low",
      params=_schema({"device": _DEVICE, "app": _WINDOW, "title": _WINDOW,
                      "wait_s": {"type": "integer", "minimum": 0, "maximum": 30}}, ["device"]))
async def device_focus_window(ctx: ToolContext, device: Any, app: str | None = None, title: str | None = None,
                              wait_s: int | None = None) -> dict[str, Any]:
    if not app and not title:
        return _failure("Say which app (app) or window title (title) to bring to the front.")
    args: dict[str, Any] = {"app": app} if app else {"title": title}
    if wait_s is not None:
        args["wait_s"] = wait_s
    return await run_device_action(ctx, device, "focus_window", args, tool="device.focus_window",
                                   tool_args={"device": device, "app": app, "title": title, "wait_s": wait_s})


# --------------------------------------------------------------------------- recipes (tested procedures)
def _recipe_summary(recipe: recipes_svc.Recipe, device_name: str, reason: str) -> str:
    steps = "\n".join(f"{i}. {s.get('title') or s['action']}" for i, s in enumerate(recipe.steps, 1))
    return (f"The AI wants to run the tested procedure **{recipe.title}** on **{device_name}**.\n\n"
            f"**Why you are asked:** {reason}.\n\n**Steps (each one is checked before the next):**\n{steps}")


async def _default_device(ctx: ToolContext) -> Device:
    async with get_sessionmaker()() as db:
        return await svc.resolve_device(db, None)


@tool("device.run_recipe", "Run a known, tested procedure (recipe) step by step, checking each step - e.g. send a "
      "message to Claude Code in VS Code. Prefer it over free-form launch/click/type. inputs = only the values for "
      "the app (the message itself), never the user's request. dry_run = only locate, do nothing.",
      category="devices", risk="medium",
      params=_schema({"recipe": {"type": "string", "minLength": 3, "maxLength": 64},
                      "inputs": {"type": "object"}, "device": _DEVICE, "dry_run": {"type": "boolean"}}, ["recipe"]))
async def device_run_recipe(ctx: ToolContext, recipe: str, inputs: dict[str, Any] | None = None, device: Any = None,
                            dry_run: bool = False) -> dict[str, Any]:
    shown = {k: v for k, v in {"recipe": recipe, "inputs": inputs, "device": device, "dry_run": dry_run}.items()
             if v is not None}
    found = recipes_svc.get(recipe)
    if found is None:
        known = ", ".join(r.id for r in recipes_svc.all_recipes()) or "none"
        return _failure(f"There is no tested procedure called “{recipe}” (known: {known}).")
    try:
        values = recipes_svc.prepare_inputs(found, inputs, user_text=_asked(ctx))
    except recipes_svc.RecipeError as exc:
        return _failure(str(exc), recipe=found.id)
    if found.kind == "browser":
        return await _run_browser_recipe(ctx, found, values, shown, bool(dry_run))
    then = {"tool": "device.run_recipe", "args": shown}
    try:
        dev = await _resolve(device, ctx=ctx) if device not in (None, "") else await _default_device(ctx)
    except svc.LocalAgentNeeded as exc:
        return await local_agent.request_local_agent(ctx, then=then, reason=exc.detail)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, recipe=found.id)
    offer = await _this_pc_offer(ctx, dev, then)
    if offer is not None:
        return offer
    os_name = recipes_svc.os_family(dev.os)
    platforms = found.data.get("platforms") or ["any"]
    if "any" not in platforms and os_name not in platforms:
        return _failure(f"“{found.title}” is not made for {dev.os or os_name} yet.", recipe=found.id, device=dev.name)
    try:
        svc.ensure_ready(dev, "focus_window")
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, recipe=found.id, device=dev.name)
    if not svc.window_checks(dev):
        return _failure(f"{dev.name} {svc.UPDATE_AGENT}.", recipe=found.id, device=dev.name)
    reason = None if dry_run else recipes_svc.approval_reason(found, values, os_name)
    via = None
    if reason:
        via = await preapproval(ctx, "device.run_recipe", shown)
        if via is None:  # every caller but the planner (which asked already): ask now, run once approved
            show = found.approval.get("show")
            text = str(values[show]) if show and values.get(show) is not None else json.dumps(values)
            return await ask_approval(ctx, "device.run_recipe", shown, kind="device.recipe",
                                      title=f"{found.title} on {dev.name}"[:200],
                                      summary=_recipe_summary(found, dev.name, reason), preview={"text": text},
                                      risk=recipes_svc.recipe_risk(found))
    await _say(ctx, f"Connecting to device {dev.name}…")
    run = recipes_svc.DeviceRun(found, values, dev, ctx=ctx, approval_ref=via, dry_run=bool(dry_run))
    result = await run.run()
    if via is not None:
        result["approval_ref"] = via  # not "approval_id": the planner reads that key as "still pending"
    return result


async def _run_browser_recipe(ctx: ToolContext, found: recipes_svc.Recipe, values: dict[str, Any],
                              shown: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    runner = recipes_svc.BROWSER_RUNNERS.get(str(found.data.get("runner") or ""))
    if runner is None:
        return _failure(f"“{found.title}” needs the built-in browser runner {found.data.get('runner')}, which is "
                        "not available.", recipe=found.id)
    reason = None if dry_run else recipes_svc.approval_reason(found, values)
    via = None
    if reason:
        via = await preapproval(ctx, "device.run_recipe", shown)
        if via is None:
            return await ask_approval(ctx, "device.run_recipe", shown, kind="device.recipe", title=found.title[:200],
                                      summary=_recipe_summary(found, "the built-in browser", reason),
                                      preview={"text": json.dumps(values, ensure_ascii=False)},
                                      risk=recipes_svc.recipe_risk(found))
    return await runner(ctx, found, values, dry_run=dry_run, approval_ref=via)


# --------------------------------------------------------------------------- adaptive app control (teach mode)
def _operate_summary(scope: Any, device_name: str, procedure: Any) -> str:
    lines = [f"The AI wants to operate **{scope.app.label}** on **{device_name}**: {scope.goal}.",
             "",
             "**Scope (enforced):** only that app's window; "
             + (f"it types exactly “{scope.text[:300]}”" if scope.text else "it types nothing")
             + ("; it presses Enter to send it" if scope.submit else "; it never presses Enter")
             + (f"; it clicks “{scope.target}”" if scope.target else "")
             + ("; it opens a new page first" if scope.new_document and scope.text else "")
             + f"; at most {ui_operate.MAX_STEPS} steps; it starts the app if needed and finds things by name (UI "
               "Automation, OCR) or, when they have none, by looking at a screenshot of the window."]
    if procedure is not None and procedure.steps:
        lines += ["", "**It uses the steps you showed it:**",
                  *[f"{i}. {step}" for i, step in enumerate(procedure.steps, 1)]]
    return "\n".join(lines)


@tool("device.operate", "Operate a desktop app adaptively (finds buttons/boxes by name, wherever they are; starts "
      "the app if needed): goal, app, text = ONLY the text to type (e.g. the message for Claude Code), submit = "
      "press Enter. Asks the user first; asks them to show the steps when it cannot find something.",
      category="devices", risk="medium",
      params=_schema({"goal": {"type": "string", "minLength": 3, "maxLength": 300},
                      "app": {"type": "string", "minLength": 1, "maxLength": 80},
                      "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                      "submit": {"type": "boolean"}, "device": _DEVICE,
                      "target": {"type": "string", "minLength": 1, "maxLength": 120,
                                 "description": "the field to type into, or (without text) the thing to click"},
                      "visual": {"type": "boolean", "description": "look for target on a screenshot (an icon)"},
                      "by_click": {"type": "boolean", "description": "calculator: click its buttons, do not type"},
                      "procedure_id": {"type": "integer", "minimum": 1}}, ["goal", "app"]))
async def device_operate(ctx: ToolContext, goal: str, app: str, text: str | None = None, submit: bool = False,
                         device: Any = None, target: str | None = None, procedure_id: int | None = None,
                         visual: bool = False, by_click: bool = False) -> dict[str, Any]:
    """Stable interface (also used by the model-delegation registry for desktop chat apps):
    ``device.operate(goal, app, text?, submit?, device?, target?, procedure_id?)`` -> ``{ok, done, status, message,
    acted, steps, typed, submitted, verified}``; ``status`` "awaiting_approval" (asked the user, nothing done yet),
    "ok", "failed" or "needs_steps" (a "Show me the steps" card was added: ``teach_id``). Scope: only ``app``'s
    window, exactly ``text``, Enter only when ``submit``; at most UI_OPERATE_MAX_STEPS steps."""
    from app.models.procedures_models import LearnedProcedure
    from app.services import procedures

    shown = {k: v for k, v in {"goal": goal, "app": app, "text": text, "submit": bool(submit) or None,
                               "device": device, "target": target, "procedure_id": procedure_id,
                               "visual": bool(visual) or None, "by_click": bool(by_click) or None}.items()
             if v is not None}
    if text and svc.SHELL_DANGER_RE.search(text):
        return _failure("The text looks like a destructive shell command - refused, nothing was done.")
    user_text = _asked(ctx)
    if text and user_text and len(text) > 12 and " ".join(text.lower().split()) == " ".join(user_text.lower().split()):
        return _failure("text must be only what to type into the app, not your whole request - nothing was done.")
    then = {"tool": "device.operate", "args": shown}
    try:
        dev = await _resolve(device, ctx=ctx) if device not in (None, "") else await _default_device(ctx)
    except svc.LocalAgentNeeded as exc:
        return await local_agent.request_local_agent(ctx, then=then, reason=exc.detail)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code)
    offer = await _this_pc_offer(ctx, dev, then)
    if offer is not None:
        return offer
    try:
        svc.ensure_ready(dev, "focus_window")
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, device=dev.name)
    if not svc.window_checks(dev):
        return _failure(f"{dev.name} {svc.UPDATE_AGENT}.", device=dev.name)
    scope = ui_operate.Scope(goal=" ".join(goal.split()), app=ui_operate.profile_for(app, goal, target),
                             text=text, submit=bool(submit) and bool(text), visual=bool(visual),
                             target=None if text else target, by_click=bool(by_click))
    procedure = None
    if procedure_id:
        async with get_sessionmaker()() as db:
            procedure = await db.get(LearnedProcedure, int(procedure_id))
        if procedure is None or procedure.status != "saved":
            return _failure("Those saved steps do not exist any more - nothing was done.", device=dev.name)
    else:
        procedure = await procedures.find_for(scope.app.key, scope.goal)
    via = await preapproval(ctx, "device.operate", shown)
    if via is None:  # every caller but the planner (which asked already): ask now, run once approved
        return await ask_approval(ctx, "device.operate", shown, kind="device.recipe",
                                  title=f"Operate {scope.app.label} on {dev.name}"[:200],
                                  summary=_operate_summary(scope, dev.name, procedure),
                                  preview={"text": text or goal}, risk="high" if text else "medium")
    await _say(ctx, f"Connecting to device {dev.name}…")
    result = await ui_operate.Operator(dev, scope, ctx=ctx, approval_ref=via, procedure=procedure).run()
    result["approval_ref"] = via  # not "approval_id": the planner reads that key as "still pending"
    return result


# --------------------------------------------------------------------------- one click, found by name or by looking
@tool("device.click_on", "Move the mouse to ONE thing you describe in an app's window and click it: 'the Save button', "
      "'the gear icon at the top right'. Finds it by name, else by looking at a screenshot with a grid; shows where it "
      "clicked. visual = only by looking; cell = the grid cell the user named (D3). Asks the user first.",
      category="devices", risk="medium",
      params=_schema({"description": {"type": "string", "minLength": 2, "maxLength": 200}, "app": _WINDOW,
                      "device": _DEVICE, "visual": {"type": "boolean"}, "double": {"type": "boolean"},
                      "button": {"enum": ["left", "right", "middle"]},
                      "cell": {"type": "string", "pattern": "^[A-Pa-p][0-9]{1,2}$"}}, ["description"]))
async def device_click_on(ctx: ToolContext, description: str, app: str | None = None, device: Any = None,
                          visual: bool = False, double: bool = False, button: str = "left",
                          cell: str | None = None) -> dict[str, Any]:
    """-> ``{ok, done, status, message, acted, steps, artifacts: [the screenshot with the grid and the spot]}``."""
    shown = {k: v for k, v in {"description": description, "app": app, "device": device, "visual": visual or None,
                               "double": double or None, "button": None if button == "left" else button,
                               "cell": cell}.items() if v is not None}
    then = {"tool": "device.click_on", "args": shown}
    try:
        dev = await _resolve(device, ctx=ctx) if device not in (None, "") else await _default_device(ctx)
    except svc.LocalAgentNeeded as exc:
        return await local_agent.request_local_agent(ctx, then=then, reason=exc.detail)
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code)
    offer = await _this_pc_offer(ctx, dev, then)
    if offer is not None:
        return offer
    app = " ".join(str(app or intended_window(ctx, dev.id) or "").split())
    if not app:
        return _failure("Say in which app to click (for example “the gear icon in Spotify”) - the window in front is "
                        "usually the browser you are chatting in. Nothing was clicked.", device=dev.name)
    try:
        svc.ensure_ready(dev, "click_xy")
    except svc.DeviceError as exc:
        return _failure(exc.detail, status=exc.status_code, device=dev.name)
    if not svc.window_checks(dev):
        return _failure(f"{dev.name} {svc.UPDATE_AGENT}.", device=dev.name)
    via = await preapproval(ctx, "device.click_on", shown)
    if via is None:  # every caller but the planner (which asked already): ask now, run once approved
        return await ask_approval(
            ctx, "device.click_on", shown, kind="device.recipe", title=f"Click in {app} on {dev.name}"[:200],
            summary=(f"The AI wants to move the mouse in **{app}** on **{dev.name}** and click **{description}**. It "
                     "looks for it by name, else on a screenshot of that window with a grid, and shows you where it "
                     "clicked. Only in that window; nothing is typed."),
            preview={"text": f"Click: {description}\nIn: {app}"}, risk="medium")
    goal = f"click {description} in {app}"
    scope = ui_operate.Scope(goal=goal, app=ui_operate.profile_for(app), target=description, named_click=True,
                             visual=bool(visual or cell))
    op = ui_operate.Operator(dev, scope, ctx=ctx, approval_ref=via)
    await _say(ctx, f"Connecting to device {dev.name}…")
    ok, why = await op.ensure_window()
    if not ok:
        result = op.result(False, why)
    else:
        remember_target(ctx, dev.id, app)
        done = False
        name, kind = device_intents.element_name(description)
        if name and not scope.visual and not double and button == "left":
            done = await op.click_by_name(name, kind, description)
        if not done and not op.stopped:
            if op.state.vision:
                done = await op.visual_click(description, 1, cell=cell, button=button, double=double)
            else:
                before = f"{op.state.last_error.rstrip(' .')}. " if op.state.last_error else ""
                op.state.last_error = (f"{before}I cannot look for it on a screenshot of {dev.name} now either: that "
                                       "needs a reachable vision model and an agent that takes screenshots and clicks")
        result = op.result(done, "" if done else op.state.last_error or f"“{description}” was not found")
    result["approval_ref"] = via  # not "approval_id": the planner reads that key as "still pending"
    return result


# --------------------------------------------------------------------------- open an existing document
async def _app_document(name: str) -> dict[str, Any] | None:
    """A document of this app (Office / Files) whose name fits - strongly, so "budget" never opens "Budget 2019 old"
    over a file called "budget" on the device."""
    from app.models.files import WorkspaceFile

    score = svc.agent_module().name_score
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(WorkspaceFile.id, WorkspaceFile.name, WorkspaceFile.path)
                                 .where(WorkspaceFile.deleted.is_(False), WorkspaceFile.category.in_(
                                     ("documents", "spreadsheets", "presentations", "pdfs", "text")))
                                 .order_by(WorkspaceFile.updated_at.desc()).limit(2000))).all()
    stem = name.rsplit(".", 1)[0] if "." in name[-6:] else name
    best = max(((score(stem, row.name.rsplit(".", 1)[0]), -i, row) for i, row in enumerate(rows)), default=None,
               key=lambda item: item[:2])
    if best is None or best[0] < 0.88:
        return None
    from app.services.office.store import file_info

    async with get_sessionmaker()() as db:
        wf = await db.get(WorkspaceFile, best[2].id)
        url = None
        if wf is not None:
            try:
                url = str(file_info(wf).get("url") or "") or None
            except Exception:  # not an office file: the Files page shows it
                logger.debug("no office link for file %s", best[2].id, exc_info=True)
        return {"id": best[2].id, "name": best[2].name, "path": best[2].path, "url": url or f"/files?open={best[2].id}",
                "score": best[0]}


@tool("device.open_document", "Open an EXISTING document by its name ('open the document Budget 2026'): one of this "
      "app's documents (in its editor), else a file in the device's Documents, Desktop or Downloads folder in its "
      "default app (Word, the PDF reader...).", category="devices", risk="low",
      params=_schema({"name": {"type": "string", "minLength": 1, "maxLength": 160}, "device": _DEVICE}, ["name"]))
async def device_open_document(ctx: ToolContext, name: str, device: Any = None) -> dict[str, Any]:
    name = " ".join(name.split()).strip(" .\"'“”‘’")
    if not name or any(ch in name for ch in '\\/:*?"<>|'):
        return _failure("Say the name of the document (a name, not a path).")
    ref = device if device not in (None, "") else "this device"
    found = await _app_document(name)
    if found is not None:
        out: dict[str, Any] = {"ok": True, "done": True, "name": found["name"], "where": f"this app: {found['path']}",
                               "artifacts": [{"type": "doc", "url": found["url"], "title": f"Open {found['name']}"}]}
        opened = None
        try:  # on the PC Elvin Ace runs on, its editor opens in the default browser; elsewhere the link does it
            dev = await _resolve(ref, ctx=ctx)
            if svc.is_this_pc(dev) and svc.device_online(dev):
                opened = await run_device_action(ctx, dev.id, "open_url",
                                                 {"url": local_agent.server_url() + found["url"]})
        except svc.DeviceError:
            opened = None
        if opened is not None and opened.get("ok") and opened.get("done"):
            out["message"] = (f"Opened “{found['name']}” ({found['path']} in this app) in the editor, in the default "
                              f"browser on {opened.get('device')}.")
        else:
            out["message"] = (f"Found “{found['name']}” in this app ({found['path']}). The link under this reply opens "
                              "it in the editor.")
        return out
    result = await run_device_action(ctx, ref, "open_document", {"name": name}, tool="device.open_document",
                                     tool_args={"name": name, **({"device": device} if device not in (None, "")
                                                                 else {})})
    if result.get("ok") and result.get("done"):
        data = result.get("data") or {}
        others = ", ".join(str(o.get("name")) for o in data.get("others") or [] if isinstance(o, dict))
        result["message"] = (f"Opened {data.get('opened') or name} (in {data.get('folder') or 'its folder'}) on "
                             f"{result.get('device')}." + (f" Similar names: {others}." if others else ""))
    return result


register_call_executors()


@tool("device.power", "Shut down, restart, sleep or lock a device. Always needs the user's approval + password; the "
      "device shows a 30 s cancel window where possible and its local policy must allow power actions.",
      category="devices", risk="critical",
      params=_schema({"device": _DEVICE, "action": {"enum": ["shutdown", "restart", "sleep", "lock"]}},
                     ["device", "action"]))
async def device_power(ctx: ToolContext, device: Any, action: str) -> dict[str, Any]:
    return await run_device_action(ctx, device, "power", {"action": action}, tool="device.power",
                                   tool_args={"device": device, "action": action})


@tool("device.claude_code", "Headless `claude -p` CLI run in an allow-listed FOLDER the user names (a path). "
      "NOT for 'tell/ask/say ... to Claude Code' (that is the VS Code panel: device.run_recipe / device.operate). "
      "Needs the user's approval.",
      category="devices", risk="high",
      params=_schema({"device": _DEVICE, "folder": {"type": "string", "minLength": 1, "maxLength": 400},
                      "instruction": {"type": "string", "minLength": 1, "maxLength": 4000},
                      "timeout_s": {"type": "integer", "minimum": 30, "maximum": 3600}},
                     ["device", "folder", "instruction"]))
async def device_claude_code(ctx: ToolContext, device: Any, folder: str, instruction: str,
                             timeout_s: int | None = None) -> dict[str, Any]:
    # "tell Claude Code to build a to-do app" / "say hi to claude code" mean the Claude Code panel in VS Code: the
    # recipe that supersedes this tool runs instead (it asks with the exact message). A request that names a folder
    # path or the CLI never matches it, so it stays a headless run.
    user_text = str((ctx.extra or {}).get("user_text") or "") if isinstance(ctx.extra, dict) else ""
    panel = recipes_svc.redirect_for("device.claude_code", user_text) if user_text else None
    if panel is not None:
        await _say(ctx, "That is a message for the Claude Code panel in VS Code - using the tested procedure…")
        result = await device_run_recipe(ctx, panel.recipe.id, inputs=panel.inputs, device=device)
        result["routed"] = "Claude Code panel in VS Code (not a headless claude -p run)"
        return result
    # default 540 s: fits the planner's 600 s tool budget (a longer run keeps going and lands on the Devices page)
    return await run_device_action(ctx, device, "claude_code", {"folder": folder, "instruction": instruction,
                                                                "timeout_s": timeout_s or 540},
                                   tool="device.claude_code",
                                   tool_args={"device": device, "folder": folder, "instruction": instruction,
                                              "timeout_s": timeout_s})


@tool("device.command", "Run any allow-listed device action: open_url, launch_app, screenshot, click_text, click_xy, "
      "type_text, hotkey, focus_window, list_windows, list_processes, system_info, network_info, system_logs, "
      "ocr_screen, open_document, notify, run_console (sfc/DISM/chkdsk*), power*, claude_code*, kill_process* "
      "(*approval). Input actions take expect_window.",
      category="devices", risk="medium",
      params=_schema({"device": _DEVICE, "action": {"enum": list(svc.ACTIONS)},
                      "args": {"type": "object"}}, ["device", "action", "args"]))
async def device_command(ctx: ToolContext, device: Any, action: str, args: dict[str, Any]) -> dict[str, Any]:
    return await run_device_action(ctx, device, action, args or {}, tool="device.command",
                                   tool_args={"device": device, "action": action, "args": args})


# --------------------------------------------------------------------------- block / stop devices
async def _block_target(device_id: Any, client_id: str | None, session_id: str | None,
                        ip: str | None) -> tuple[dict[str, Any], str, bool]:
    """-> (payload, human label, online)."""
    async with get_sessionmaker()() as db:
        if device_id not in (None, ""):
            device = await svc.resolve_device(db, device_id, kinds=("agent", "extension"), prefer_online=False)
            return {"target": "device", "device_id": device.id}, f"{device.name} ({device.kind})", \
                svc.device_online(device)
        sessions = (await db.execute(select(UserSession).where(UserSession.expires_at > datetime.now(UTC))))\
            .scalars().all()
        if session_id:
            match = [s for s in sessions if s.id == session_id or s.id.startswith(session_id)]
        elif client_id:
            key = client_id.rstrip("…").strip()
            match = [s for s in sessions if s.client_id and (s.client_id == key or s.client_id.startswith(key))]
            if not match:
                match = [s for s in sessions if (s.device_label or "").lower() == key.lower()]
        elif ip:
            if (await db.execute(select(BlockedClient).where(BlockedClient.ip == ip))).scalars().first():
                raise svc.DeviceError(409, f"{ip} is already blocked.")
            return {"target": "client", "ip": ip, "label": f"IP {ip}"}, f"every browser at {ip}", False
        else:
            raise svc.DeviceError(400, "Say which device: device_id (agent/extension) or a browser "
                                       "(client_id / session_id from device.list).")
    if not match:
        raise svc.DeviceError(404, "No signed-in browser matches - call device.list to see the sessions.")
    clients = {s.client_id for s in match}
    if len(clients) > 1:
        raise svc.DeviceError(409, "Several browsers match - use the exact session_id from device.list.")
    row = match[0]
    online = bool(row.client_id) and any(p.get("client_id") == row.client_id for p in presence_list(row.user_id))
    label = f"{row.device_label or 'browser'} ({row.ip or '?'})"
    return {"target": "session", "session_id": row.id, "label": row.device_label or ""}, label, online


@tool("device.block", "Stop or block a device from accessing the app: a paired agent/extension (device_id) or a "
      "signed-in browser (session_id / client_id / ip). mode=signout only signs a browser out. Always asks the user "
      "first.", category="devices", risk="high",
      params=_schema({"device_id": {"type": ["string", "integer"]}, "client_id": {"type": "string", "maxLength": 80},
                      "session_id": {"type": "string", "maxLength": 80}, "ip": {"type": "string", "maxLength": 64},
                      "reason": {"type": "string", "maxLength": 300}, "mode": {"enum": ["block", "signout"]}}, []))
async def device_block(ctx: ToolContext, device_id: Any = None, client_id: str | None = None,
                       session_id: str | None = None, ip: str | None = None, reason: str | None = None,
                       mode: str | None = None) -> dict[str, Any]:
    try:
        payload, label, online = await _block_target(device_id, client_id, session_id, ip)
    except svc.DeviceError as exc:
        return {"ok": False, "done": False, "error": exc.detail}
    payload.update({"reason": (why := reason_for(reason, request=user_text(ctx))),
                    "mode": (mode or "block") if payload["target"] == "session" else "block"})
    shown = {"device_id": device_id, "client_id": client_id, "session_id": session_id, "ip": ip, "reason": reason,
             "mode": mode}
    via = await planner_preapproval(ctx, "device.block", shown)
    if via is not None:  # the user approved exactly this in the chat
        async with get_sessionmaker()() as db:
            result = await svc.perform_block(db, payload, by=f"ai (chat approval #{via})", user_id=ctx.user_id)
        return {**result, "done": bool(result.get("ok")), "approval_ref": via}
    verb = "Sign out" if payload["mode"] == "signout" else "Block"
    consequence = ("It is signed out now and can sign in again." if payload["mode"] == "signout" else
                   "It is disconnected now and cannot use Elvin Ace again until you unblock it on the Devices page.")
    warning = "\n\n**If you approve this on that device itself, it is cut off immediately.**" if online else ""
    appr = await create_approval("device.block", f"{verb} {label}",
                                 f"The AI wants to {verb.lower()} **{label}**. {consequence}"
                                 f" **Why:** {why}.{warning}",
                                 payload=payload, preview={"items": [f"{verb}: {label}",
                                                                     f"Currently online: {'yes' if online else 'no'}"]},
                                 risk="high", job_id=None, chat_id=ctx.chat_id, skill=ctx.skill,
                                 user_id=ctx.user_id, ttl_s=svc.APPROVAL_WAIT_S)
    await _say(ctx, f"Waiting for your approval: {appr.title}")
    return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": appr.id,
            "message": f"Asked for your approval to {verb.lower()} {label}. Nothing has been done yet - it happens "
                       "as soon as you approve it."}


def _load_handlers() -> None:
    """Built-in skill handlers of this module (registered with @skill_handler on import)."""
    import importlib

    for name in ("device_controller", "system_debugger"):
        try:
            importlib.import_module(f"app.skills.handlers.{name}")
        except Exception:  # a broken handler must not break the tools
            logger.exception("could not load skill handler %s", name)


_load_handlers()


# --------------------------------------------------------------------------- for the routing of device-controller
#: What the device-controller skill's "no agent there" limit names that adb can reach (app/skills/phone_tools.py)
ANDROID_THINGS = frozenset({"phone", "android", "android phone", "android tablet", "smartphone", "smart phone",
                            "tablet"})


async def no_agent_there(text: str, found: dict[str, Any]) -> dict[str, str] | None:
    """"Open YouTube on my phone", "turn on the TV": no Elvin agent runs there, which is said directly. None when a
    paired device is called that (an ordinary request). ``found["thing"]``: what the user named."""
    from app.models.devices import Device
    from app.services import api_scope
    from app.services import devices as svc

    if not api_scope.active_allows("devices"):  # the chat of an API key: never name devices it may not see
        return None
    async with get_sessionmaker()() as db:
        agents = list((await db.execute(select(Device).where(Device.kind == "agent"))).scalars().all())
        phones = await svc.connected_phones(db)
    if svc.find_device_in_text(text, agents)[0] is not None:
        return None
    thing = " ".join(str(found.get("thing") or "").lower().split())
    android = thing in ANDROID_THINGS
    if android and any(p["state"] == "device" for p in phones):
        return None  # an Android phone is connected to a paired computer: the phone.* tools reach it
    shown = {"tv": "TV", "smart tv": "smart TV", "iphone": "iPhone", "ipad": "iPad"}.get(thing, thing)
    if android:
        why = ("no Android phone is connected to a computer with the Elvin agent. Plug it in with USB debugging on, or "
               "pair it for wireless debugging on the [Devices page](/devices) - then I can open pages and apps, take "
               "screenshots and, with your OK, tap and type on it.")
    elif thing in ("iphone", "ipad"):
        why = "Apple lets no other computer control an iPhone or iPad, so there is no Elvin agent for them."
    else:
        why = ("I can only act on computers (Windows, macOS or Linux) that run the Elvin agent and on Android phones "
               "connected to them; there is none for TVs, consoles or smart-home devices.")
    names = ", ".join(d.name for d in agents if svc.device_online(d))
    return {"shown": shown, "why": why, "instead": f"a paired computer instead (online now: {names})." if names else
            "a computer instead - pair one on the [Devices page](/devices)."}
