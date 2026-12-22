"""Scheduled actions: "run ipconfig on my PC in 5 minutes", "after 5 mins run sfc /scannow on this PC", "at 3 pm
open Notepad".

* :func:`create_task` validates the steps (registered tools, strict arguments, no ``{{...}}`` templates, no nested
  ``schedule.*``), parses the time with the reminder parser (one-shot, in the user's time zone), pins "this device"
  to the concrete device now (the chat may later be used from a phone) and caps the active tasks
  (``LIMIT_SCHEDULED_TASKS_TOTAL``).
* Approval BEFORE saving: a step that is risky by the app's own rules (``Tool.approval_reason`` / ``call_risk`` /
  per-call rules, and the device allow-list's ``needs_approval``: sfc /scannow, power, kill_process ...) makes the
  row ``pending_approval`` and shows ONE approval card now (password where the kind needs it) with the exact steps,
  the device and the time. Approving (:func:`_approved`, the ``schedule.create`` executor) makes it ``scheduled``,
  bound to the SHA-256 of the exact steps (``approved_hash``). Declined / expired: the row is deleted (nothing is
  saved) and the chat says so (:func:`sweep_approvals`). Safe read-only steps (ipconfig) need no approval.
* At run time nothing is asked again: each risky step gets a recorded pre-approval (a decided ``planner.step``
  approval for exactly that call, ``decided_by`` "scheduled action #N (approval #M)") that the tools accept through
  ``planner_preapproval``. Steps whose hash differs from the approved one are refused (:func:`check_binding`).
* The scheduler loop (:func:`tick`, every ``SCHEDULED_TICK_S``) claims due rows atomically (``UPDATE ... WHERE
  status='scheduled' AND run_at<=now``: two processes never run one twice) and runs each through the queue
  (job ``scheduled.run``) with the planner's tool path (ToolContext with the chat id). Every step's log and the
  result are stored (encrypted) and posted to the originating chat (output in a code block, the log as the reply's
  steps), plus a notification and a ``scheduled_task`` sync event.
* An offline device gets ``SCHEDULED_OFFLINE_RETRIES`` more tries, ``SCHEDULED_RETRY_DELAY_S`` apart, then a clear
  failure. Rows survive restarts: due ones run at the first tick when they are less than ``SCHEDULED_GRACE_S`` late,
  older ones become ``missed`` and are reported in their chat.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import jsonschema
import regex as re
from sqlalchemy import delete, func, select, update

from app.core.config import env
from app.core.limits import LIMITS, LimitExceeded, enforce_count
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Chat, Message
from app.models.scheduled_models import ScheduledRepeat, ScheduledTask
from app.services import clarify, text_fix
from app.services import reminders as rem
from app.services.approvals import approval_executor, create_approval
from app.services.queue import JobCancelled, JobContext, enqueue, job_handler, register_finalizer
from app.services.realtime import sync
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

__all__ = ["ScheduleError", "cancel_task", "chat_card", "chat_plan", "check_binding", "claim_due", "create_task",
           "in_words", "item_dict", "list_tasks", "reply_text", "run_now", "steps_hash", "sweep_approvals", "tick"]

TICK_S = env("SCHEDULED_TICK_S", 5, int)
#: a due task found later than this (the app was down) is "missed" instead of run
GRACE_S = env("SCHEDULED_GRACE_S", 600, int)
MAX_DAYS = env("SCHEDULED_MAX_DAYS", 60, int)
OFFLINE_RETRIES = env("SCHEDULED_OFFLINE_RETRIES", 3, int)
RETRY_DELAY_S = env("SCHEDULED_RETRY_DELAY_S", 60, int)
STEP_TIMEOUT_S = env("SCHEDULED_STEP_TIMEOUT_S", 900, int)
#: a repeating action runs at most this often ("every 5 minutes" would keep the device busy)
MIN_REPEAT_MINUTES = env("SCHEDULED_MIN_REPEAT_MINUTES", 15, int)
APPROVAL_MAX_TTL_S = 24 * 3600
APPROVAL_KIND = "schedule.create"
JOB_KIND = "scheduled.run"
ACTIVE = ("pending_approval", "scheduled", "running")
CANCELLABLE = ("pending_approval", "scheduled")
OUTPUT_CHARS = 12000
LOG_KEEP = 300
_RISK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class ScheduleError(ValueError):
    """The action cannot be scheduled / changed (shown to the user as is)."""


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def _line(level: str, text: str, at: datetime | None = None) -> dict[str, str]:
    return {"at": (at or _now()).isoformat(), "level": level if level in ("info", "ok", "warn", "error") else "info",
            "text": " ".join(str(text).split())[:500]}


def _max_risk(*values: str) -> str:
    return max((v if v in _RISK else "medium" for v in values), key=_RISK.__getitem__)


def _zone_name(zone: tzinfo) -> str:
    return str(getattr(zone, "key", None) or zone)


def in_words(delta: timedelta) -> str:
    secs = int(delta.total_seconds())
    if secs < 60:
        return "in less than a minute" if secs >= 0 else "now"
    mins = round(secs / 60)
    if mins < 60:
        return f"in {mins} minute{'s' if mins != 1 else ''}"
    hours, mins = divmod(mins, 60)
    if hours < 48:
        return f"in {hours} h" + (f" {mins} min" if mins else "")
    return f"in {round(hours / 24)} days"


# =============================================================================== steps
def _label(tool: str, args: dict[str, Any], device_name: str | None = None) -> str:
    """Plain words for a step (the device by name, a console command in full)."""
    shown = {**args, "device": device_name} if device_name and "device" in args else dict(args)
    if tool == "device.launch_app" and args.get("args"):
        command = " ".join([str(args.get("app") or ""), *[str(a) for a in args["args"]]])
        return f"Run “{command[:160]}” on {device_name or args.get('device') or 'this device'}"
    if tool == "device.run_console":
        return f"Run “{str(args.get('command') or '')[:160]}” on {device_name or args.get('device') or 'this device'}"
    try:
        from app.services.planner import step_label

        return step_label(tool, shown).rstrip("…")
    except Exception:  # noqa: BLE001 - labels are cosmetic
        return tool


def clean_steps(raw: Any) -> list[dict[str, Any]]:
    """Validated ``[{"tool", "args"}]`` (registered tools, strict arguments, no templates, no schedule.*)."""
    from app.skills.tools import TOOLS

    if not isinstance(raw, list) or not raw:
        raise ScheduleError("Say what should run (at least one step).")
    cap = int(LIMITS.get("scheduled_task_steps", 5))
    if len(raw) > cap:
        raise ScheduleError(f"A scheduled action can have at most {cap} steps (LIMIT_SCHEDULED_TASK_STEPS).")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ScheduleError("Each step needs a tool and its arguments.")
        name = str(item.get("tool") or "").strip()
        args = item.get("args") if item.get("args") is not None else {}
        if name.startswith("schedule."):
            raise ScheduleError("A scheduled action cannot schedule or cancel other scheduled actions.")
        tool = TOOLS.get(name)
        if tool is None:
            raise ScheduleError(f"Unknown tool “{name[:80]}”.")
        if not isinstance(args, dict):
            raise ScheduleError(f"The arguments of {name} must be an object.")
        args = {k: v for k, v in args.items() if v is not None}
        if "{{" in json.dumps(args, ensure_ascii=False, default=str):
            raise ScheduleError("Scheduled steps cannot use the results of other steps ({{...}} templates).")
        try:
            jsonschema.validate(args, tool.params)
        except jsonschema.ValidationError as exc:
            raise ScheduleError(f"Bad arguments for {name}: {exc.message}") from exc
        out.append({"tool": name, "args": args})
    return out


def steps_hash(steps: list[dict[str, Any]]) -> str:
    """SHA-256 of exactly what runs (tools + arguments, canonical JSON)."""
    core = [{"tool": s.get("tool"), "args": s.get("args") or {}} for s in steps or []]
    blob = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _device_action(tool: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The device allow-list action a device tool sends (to apply the device's own approval rules)."""
    if tool == "device.command":
        return str(args.get("action") or ""), dict(args.get("args") or {})
    if tool == "device.launch_app":
        return "launch_app", {"app": args.get("app"), **({"args": list(args["args"])} if args.get("args") else {})}
    if tool == "device.run_console":  # an allow-listed console command (sfc / DISM / chkdsk: approval + UAC)
        from app.services import devices as svc

        try:
            return "run_console", svc.console_args(str(args.get("command") or ""), bool(args.get("elevated")))
        except ValueError as exc:
            raise ScheduleError(f"Not schedulable: {exc}.") from exc
    if tool == "device.open_url":
        return "open_url", {"url": args.get("url")}
    if tool == "device.power":
        return "power", {"action": args.get("action")}
    if tool == "device.claude_code":
        return "claude_code", {k: args[k] for k in ("folder", "instruction") if k in args}
    if tool == "device.click_text":
        return "click_text", {"text": args.get("text")}
    if tool == "device.type":
        return "type_text", {k: v for k, v in (("text", args.get("text")), ("enter", args.get("enter")),
                                               ("target", args.get("target"))) if v not in (None, False, "")}
    return None


def assess(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Does any step need the user's approval (by the same rules as an immediate run)? Sets ``step["reason"]``.
    Returns ``{"needs_approval", "risk", "password", "reasons"}``; raises ScheduleError for refused commands."""
    from app.services import devices as svc
    from app.skills import schema as S
    from app.skills.tools import TOOLS, call_risk

    risk, password, reasons = "low", False, []
    for s in steps:
        tool = TOOLS[s["tool"]]
        reason = tool.approval_reason(s["args"])
        step_risk, step_pw = call_risk(s["tool"], s["args"])
        contract = S.contract_tool(s["tool"])
        if reason is None and contract is not None and getattr(contract, "approval", False):
            reason = "this action always asks for your approval"
        dev = _device_action(s["tool"], s["args"])
        if dev is not None and dev[0]:
            action, dargs = dev
            try:
                _spec, dargs = svc.validate_command(action, dargs)
            except svc.DeviceError as exc:
                raise ScheduleError(str(exc.detail)) from exc
            found = svc.needs_approval(action, dargs, "ai")
            if found:
                reason = reason or found[0]
                step_risk = _max_risk(step_risk, found[1])
                step_pw = step_pw or svc.password_required(action, dargs, "ai")
        s["reason"] = reason
        if reason:
            step_risk = _max_risk(step_risk, "medium")
            reasons.append(f"{s.get('label') or s['tool']}: {reason}")
        risk = _max_risk(risk, step_risk)
        password = password or step_pw or step_risk == "critical"
    return {"needs_approval": bool(reasons), "risk": risk, "password": password, "reasons": reasons}


#: Remote control of an app (app/skills/device_tools.py): typing, clicks, tested procedures, documents.
_REMOTE_CONTROL = ("device.operate", "device.run_recipe", "device.click_on", "device.open_document")


def _device_recipe(args: dict[str, Any]) -> bool:
    from app.services import recipes

    recipe = recipes.get(args.get("recipe"))
    return recipe is None or recipe.kind == "device"


async def _pin_devices(steps: list[dict[str, Any]], ctx: Any) -> str | None:
    """"This device" means the device the user chats from NOW: pin it to that device's id (later turns may come from
    a phone). Returns the device name(s) for display; unresolvable references are kept (the run reports them)."""
    from app.services import devices as svc

    names: list[str] = []
    for s in steps:
        if not s["tool"].startswith("device.") or s["tool"] in ("device.list", "device.block"):
            continue
        ref = s["args"].get("device")
        if s["tool"] in _REMOTE_CONTROL:  # the approval names the computer, so it is settled now - also when unsaid
            if s["tool"] == "device.run_recipe" and not _device_recipe(s["args"]):
                continue  # runs in the built-in browser
            if ref in (None, ""):
                ref = s["args"]["device"] = "this device"
        if ref in (None, ""):
            if s["tool"] != "device.network_info":
                continue
            ref = "this device"
        try:
            origin = None
            if svc.is_self_ref(ref) and ctx is not None:
                from app.skills.device_tools import chat_origin

                origin = await chat_origin(ctx)
            async with get_sessionmaker()() as db:
                device = await svc.resolve_device(db, ref, origin=origin)
                await db.commit()
            if svc.is_self_ref(ref):
                s["args"]["device"] = device.id
            s["device_name"] = device.name
            names.append(device.name)
        except Exception:  # not paired / offline / ambiguous: keep the reference, the run says what went wrong
            logger.debug("could not resolve device %r while scheduling", ref, exc_info=True)
            found = await _device_by_first_words(str(ref), ctx) if not svc.is_self_ref(ref) else None
            if found is not None:  # "my pc everydat": the device is "my pc", the rest was not its name
                s["args"]["device"], s["device_name"] = found.id, found.name
                names.append(found.name)
            else:
                names.append("this device" if svc.is_self_ref(ref) else str(ref)[:60])
    return ", ".join(dict.fromkeys(names))[:120] or None


async def _device_by_first_words(ref: str, ctx: Any) -> Any:
    """The device named by the first words of ``ref`` (leftover words of a sentence are not part of its name)."""
    from app.services import devices as svc

    words = ref.split()
    for n in range(len(words) - 1, 0, -1):
        name = " ".join(words[:n])
        with contextlib.suppress(Exception):  # no such device: try fewer words
            origin = None
            if svc.is_self_ref(name) and ctx is not None:
                from app.skills.device_tools import chat_origin

                origin = await chat_origin(ctx)
            async with get_sessionmaker()() as db:
                device = await svc.resolve_device(db, "this device" if svc.is_self_ref(name) else name, origin=origin)
                await db.commit()
            return device
    return None


def _run_at(when: str | None, at: str | None, zone: tzinfo, now: datetime) -> tuple[datetime, str]:
    """(first time, repeat rule) - the rule is ``none`` for one run."""
    repeat = "none"
    if at:
        try:
            dt = datetime.fromisoformat(str(at).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ScheduleError("The time must be ISO 8601, e.g. 2026-12-18T15:00.") from exc
        run_at = (dt if dt.tzinfo else dt.replace(tzinfo=zone)).astimezone(UTC)
    elif when:
        try:
            parsed = rem.parse_when(rem.fix_time_typos(str(when)), now=now, tz=zone)
        except rem.WhenError as exc:
            raise ScheduleError(str(exc)) from exc
        repeat = rem.normalize_repeat(parsed.repeat)
        m = re.fullmatch(r"every:(\d+)m", repeat)
        if m and int(m.group(1)) < MIN_REPEAT_MINUTES:
            raise ScheduleError(f"Repeating actions can run at most every {MIN_REPEAT_MINUTES} minutes "
                                "(SCHEDULED_MIN_REPEAT_MINUTES).")
        run_at = parsed.at
    else:
        raise ScheduleError("Say when it should run, e.g. 'in 5 minutes' or 'at 3 pm'.")
    if run_at < now - timedelta(seconds=30):
        raise ScheduleError("That time is in the past.")
    if run_at > now + timedelta(days=MAX_DAYS):
        raise ScheduleError(f"Scheduled actions can be at most {MAX_DAYS} days ahead (SCHEDULED_MAX_DAYS).")
    return run_at, repeat


# =============================================================================== create / approve
async def create_task(*, steps: Any, when: str | None = None, at: str | None = None, title: str | None = None,
                      chat_id: int | None = None, user_id: int | None = None, origin_message_id: int | None = None,
                      ctx: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Save a scheduled action (``scheduled``), or - when a step is risky - ask for approval first (the row stays
    ``pending_approval`` until the user approves; declined = deleted). Returns ``{"task": item, "approval": ...}``."""
    now = _aware(now) or _now()
    from app.skills import device_tools

    # "tell Claude Code to ..." runs as the tested procedure: settled now, so nothing has to be asked at run time
    clean = clean_steps([device_tools.schedulable_step(s, str(title or "")) for s in clean_steps(steps)])
    zone = await rem.user_zone()
    run_at, repeat = _run_at(when, at, zone, now)
    device = await _pin_devices(clean, ctx)
    in_words_for: list[str | None] = []  # device, app, the exact text and Enter, for the approval
    for s in clean:
        name = s.pop("device_name", None)
        s["label"] = _label(s["tool"], s["args"], name)
        in_words_for.append(device_tools.explain_step(s["tool"], s["args"], name))
    risk = assess(clean)
    digest = steps_hash(clean)
    title = " ".join(str(title or clean[0]["label"]).split())[:200] or "Scheduled action"
    when_text = rem.describe(run_at, repeat, zone)
    async with get_sessionmaker()() as db:
        await enforce_count(db, ScheduledTask, "scheduled_tasks_total", ScheduledTask.status.in_(ACTIVE),
                            what="scheduled actions")
        task = ScheduledTask(user_id=user_id, chat_id=chat_id, origin_message_id=origin_message_id, title=title,
                             steps=clean, device=device, run_at=run_at,
                             status="pending_approval" if risk["needs_approval"] else "scheduled",
                             needs_approval=risk["needs_approval"], requires_password=bool(risk["password"]),
                             risk=risk["risk"], approved_hash=None if risk["needs_approval"] else digest,
                             log=[_line("info", f"Created - runs {when_text} ({_zone_name(zone)})"
                                        + (" after your approval" if risk["needs_approval"] else ""), now)])
        db.add(task)
        await db.flush()
        if repeat != "none":
            db.add(ScheduledRepeat(task_id=task.id, rule=repeat, base_at=run_at))
        await db.commit()
        await db.refresh(task)
        task_id = task.id
    approval = None
    if risk["needs_approval"]:
        ttl = int(max(300, min(APPROVAL_MAX_TTL_S, (run_at - now).total_seconds() + GRACE_S)))
        lines = "\n".join(f"{i}. {said}" if said else
                          f"{i}. `{s['tool']}` {json.dumps(s['args'], ensure_ascii=False, default=str)[:300]}"
                          for i, (s, said) in enumerate(zip(clean, in_words_for, strict=True), 1))
        summary = (f"Schedule **{title}**\n\n- **Where:** {device or 'see the steps'}\n- **When:** {when_text} "
                   f"({_zone_name(zone)}, {in_words(run_at - now)})\n\n**Exact steps:**\n{lines}\n\n"
                   f"**Why you are asked now:** {'; '.join(risk['reasons'])}.\n\nApproving saves it as scheduled: "
                   + ("every time it runs exactly these steps without asking again, until you cancel it"
                      if repeat != "none" else "at that time it runs exactly these steps without asking again")
                   + ", and the result is posted to this chat. Declining (or letting this expire) means nothing is "
                   "scheduled.")
        try:
            appr = await create_approval(
                APPROVAL_KIND, f"Schedule: {title}"[:200], summary,
                payload={"task_id": task_id, "hash": digest, "user_id": user_id},
                preview={"text": json.dumps([{"tool": s["tool"], "args": s["args"]} for s in clean], indent=2,
                                            ensure_ascii=False, default=str)[:12000]},
                risk=risk["risk"], requires_password=bool(risk["password"]), chat_id=chat_id, user_id=user_id,
                ttl_s=ttl)
        except Exception:
            async with get_sessionmaker()() as db:  # no dialog = nothing may stay "waiting"
                await db.execute(delete(ScheduledTask).where(ScheduledTask.id == task_id))
                await db.commit()
            raise
        async with get_sessionmaker()() as db:
            await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id).values(approval_id=appr.id))
            await db.commit()
        approval = {"id": appr.id, "risk": appr.risk, "requires_password": bool(appr.requires_password)}
    item = await get_item(task_id)
    await sync(user_id, "scheduled_task", "create", task_id, item)
    return {"task": item, "approval": approval, "reasons": risk["reasons"]}


async def _activate(db: Any, task: ScheduledTask, appr: Approval) -> str | None:
    """Approved: bind the row to the approved hash and make it ``scheduled``. Returns an error, else None."""
    payload = appr.payload or {}
    digest = steps_hash(task.steps or [])
    if task.status != "pending_approval" or task.approval_id != appr.id or payload.get("task_id") != task.id:
        return "this scheduled action is no longer waiting for approval - nothing changed"
    if payload.get("hash") != digest:
        task.status, task.finished_at = "failed", _now()
        task.error = "the steps changed after the approval was asked - nothing was scheduled"
        return task.error
    now = _now()
    task.status, task.approved_hash = "scheduled", digest
    log = list(task.log or [])
    if _aware(task.run_at) < now:  # approved after the time: run at once (the user just said yes to it)
        task.run_at = now
        log.append(_line("warn", "Approved after its time - it runs now", now))
    log.append(_line("ok", f"Approved (approval #{appr.id}) - scheduled", now))
    task.log = log[-LOG_KEEP:]
    return None


@approval_executor(APPROVAL_KIND)
async def _approved(db: Any, appr: Approval) -> dict[str, Any]:
    """The user approved scheduling: the row becomes ``scheduled`` (bound to the exact steps)."""
    task = await db.get(ScheduledTask, int((appr.payload or {}).get("task_id") or 0))
    if task is None:
        return {"ok": False, "error": "this scheduled action no longer exists - nothing was scheduled"}
    error = await _activate(db, task, appr)
    await db.commit()
    if error:
        return {"ok": False, "error": error}
    zone = await rem.user_zone()
    await _after_change(task.id, card_status="scheduled", message=(
        f"✅ **Approved and scheduled:** {task.title} - runs {rem.describe(_aware(task.run_at), 'none', zone)} "
        f"({_zone_name(zone)}) on **{task.device or 'the device in the steps'}**. The result is posted here when it "
        f"has run. Cancel it on the [Scheduled](/scheduled?task={task.id}) page or with the card's Cancel button."))
    return {"ok": True, "task_id": task.id, "status": "scheduled", "run_at": _iso(task.run_at)}


async def sweep_approvals(now: datetime | None = None) -> list[int]:
    """Declined / expired approvals: delete the waiting row (nothing is scheduled) and say so in the chat. An
    approval decided where the executor could not run is activated here."""
    now = _aware(now) or _now()
    dropped: list[int] = []
    async with get_sessionmaker()() as db:
        ids = (await db.execute(select(ScheduledTask.id).where(ScheduledTask.status == "pending_approval")
                                .limit(200))).scalars().all()
        await db.commit()
    for task_id in ids:
        async with get_sessionmaker()() as db:  # one short transaction per row (SQLite: no stale snapshots)
            task = await db.get(ScheduledTask, task_id)
            if task is None or task.status != "pending_approval":
                continue
            appr = await db.get(Approval, task.approval_id) if task.approval_id else None
            outcome = None
            if appr is None:
                created = _aware(task.created_at) or now
                if (now - created).total_seconds() > 120:
                    outcome = "its approval could not be found"
            elif appr.status in ("declined", "expired", "failed"):
                outcome = {"declined": "you declined it", "expired": "the approval expired"}.get(
                    appr.status, "the approval failed")
            elif appr.status == "pending" and appr.expires_at is not None and _aware(appr.expires_at) < now:
                appr.status = "expired"
                outcome = "the approval expired"
            elif appr.status in ("approved", "executed"):  # decided where the executor did not run
                await _activate(db, task, appr)
                await db.commit()
                item = item_dict(task, await rem.user_zone())
                await sync(task.user_id, "scheduled_task", "update", task.id, item)
                continue
            if outcome is None:
                await db.commit()
                continue
            gone = await db.execute(delete(ScheduledTask).where(ScheduledTask.id == task.id,
                                                                ScheduledTask.status == "pending_approval"))
            await db.commit()
        if (gone.rowcount or 0) != 1:
            continue
        dropped.append(task.id)
        await sync(task.user_id, "scheduled_task", "delete", task.id, {"id": task.id})
        await _post(task.chat_id, f"⛔ **Not scheduled:** {task.title} - {outcome}, so nothing was saved and "
                                  "nothing will run.", task=None)
        await _set_card_status(task.origin_message_id, task.id, "declined" if "declined" in outcome else "expired")
    return dropped


# =============================================================================== the loop
async def mark_missed(now: datetime | None = None) -> list[int]:
    """Scheduled rows more than ``GRACE_S`` late (the app was down): ``missed``, reported in their chat."""
    now = _aware(now) or _now()
    cutoff = now - timedelta(seconds=GRACE_S)
    out: list[int] = []
    async with get_sessionmaker()() as db:
        stmt = select(ScheduledTask.id).where(ScheduledTask.status == "scheduled", ScheduledTask.run_at < cutoff)
        ids = (await db.execute(stmt.limit(100))).scalars().all()
        await db.commit()
        for task_id in ids:
            res = await db.execute(update(ScheduledTask).where(
                ScheduledTask.id == task_id, ScheduledTask.status == "scheduled", ScheduledTask.run_at < cutoff)
                .values(status="missed", finished_at=now).execution_options(synchronize_session=False))
            await db.commit()
            if (res.rowcount or 0) == 1:
                out.append(task_id)
    zone = await rem.user_zone()
    for task_id in out:
        async with get_sessionmaker()() as db:
            task = await db.get(ScheduledTask, task_id)
            if task is None:
                continue
            due = rem.describe(_aware(task.run_at), "none", zone)
            task.error = f"missed: Elvin Ace was not running at {due} (more than {GRACE_S // 60} min late)"
            task.log = [*(task.log or []), _line("warn", f"Missed - the app was not running at {due}", now)][-LOG_KEEP:]
            nxt = await _advance(db, task, now)
            title = task.title
            await db.commit()
        after = (f"It repeats: next run {rem.describe(nxt, 'none', zone)}." if nxt
                 else "Schedule it again if you still need it.")
        await _after_change(task_id, card_status="scheduled" if nxt else "missed", notify_level="warn", message=(
            f"⚠️ **Missed:** {title} was due {due}, but Elvin Ace was not running then (more than "
            f"{GRACE_S // 60} minutes ago), so it was **not** run. {after}"))
    return out


async def claim_due(now: datetime | None = None, *, only: int | None = None) -> list[int]:
    """Claim due rows atomically (one process wins each) and queue their runs."""
    now = _aware(now) or _now()
    started: list[int] = []
    async with get_sessionmaker()() as db:
        stmt = select(ScheduledTask.id).where(ScheduledTask.status == "scheduled", ScheduledTask.run_at <= now)
        if only is not None:
            stmt = stmt.where(ScheduledTask.id == only)
        ids = (await db.execute(stmt.order_by(ScheduledTask.run_at).limit(20))).scalars().all()
        await db.commit()
        for task_id in ids:
            res = await db.execute(update(ScheduledTask).where(
                ScheduledTask.id == task_id, ScheduledTask.status == "scheduled", ScheduledTask.run_at <= now)
                .values(status="running", started_at=now, attempts=ScheduledTask.attempts + 1)
                .execution_options(synchronize_session=False))
            await db.commit()
            if (res.rowcount or 0) != 1:
                continue  # another process (or tick) claimed it
            task = await db.get(ScheduledTask, task_id, populate_existing=True)
            await db.commit()  # end this read before the queue writes (SQLite cannot upgrade a stale snapshot)
            key = f"scheduled-run-{task_id}-{task.attempts}-{uuid.uuid4().hex[:12]}"  # ids can be reused (SQLite)
            try:
                job_id = await enqueue(JOB_KIND, {"task_id": task_id}, title=f"Scheduled: {task.title}"[:200],
                                       chat_id=task.chat_id, user_id=task.user_id, enforce_limit=False,
                                       idempotency_key=key)
            except Exception:  # the queue refused: back to scheduled, the next tick tries again
                logger.exception("could not queue scheduled action %s", task_id)
                await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id,
                                                             ScheduledTask.status == "running")
                                 .values(status="scheduled"))
                await db.commit()
                continue
            await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id).values(job_id=job_id))
            await db.commit()
            started.append(task_id)
            item = await get_item(task_id)
            if item is not None:
                await sync(task.user_id, "scheduled_task", "update", task_id, item)
    return started


async def _attach_repeats(db: Any, tasks: list[ScheduledTask]) -> None:
    """Give each row its repeat rule (a transient attribute read by :func:`item_dict`)."""
    ids = [t.id for t in tasks]
    rules = {} if not ids else {r.task_id: r for r in (await db.execute(select(ScheduledRepeat).where(
        ScheduledRepeat.task_id.in_(ids)))).scalars()}
    for t in tasks:
        rep = rules.get(t.id)
        t.repeat_rule = rep.rule if rep else "none"
        t.repeat_runs = rep.runs if rep else 0


async def _advance(db: Any, task: ScheduledTask, now: datetime) -> datetime | None:
    """A repeating action that just ended (done, failed or missed) is scheduled again at its next time: same steps,
    same approval. None when it does not repeat."""
    rep = await db.get(ScheduledRepeat, task.id)
    if rep is None or task.status == "cancelled":
        return None
    zone = await rem.user_zone(db)
    task.run_at = rem.next_occurrence(_aware(rep.base_at), rep.rule, zone, now)
    task.status, task.attempts = "scheduled", 0
    rep.runs = (rep.runs or 0) + 1
    return _aware(task.run_at)


async def _advance_failed(task_id: int, now: datetime) -> str:
    """After a crashed / interrupted run: the next time, as a sentence for the chat ('' = it does not repeat)."""
    async with get_sessionmaker()() as db:
        row = await db.get(ScheduledTask, task_id)
        nxt = await _advance(db, row, now) if row is not None else None
        await db.commit()
    return f" It repeats: next run {rem.describe(nxt, 'none', await rem.user_zone())}." if nxt else ""


async def fail_stale(now: datetime | None = None) -> list[int]:
    """Rows stuck in ``running`` far longer than a run may take (the process died mid-run): failed, never re-run
    (a step may already have acted)."""
    now = _aware(now) or _now()
    cutoff = now - timedelta(seconds=STEP_TIMEOUT_S * int(LIMITS.get("scheduled_task_steps", 5)) + 600)
    out: list[int] = []
    async with get_sessionmaker()() as db:
        ids = (await db.execute(select(ScheduledTask.id).where(ScheduledTask.status == "running",
                                                               ScheduledTask.started_at < cutoff))).scalars().all()
        await db.commit()
        for task_id in ids:
            res = await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id,
                                                               ScheduledTask.status == "running")
                                   .values(status="failed", finished_at=now,
                                           error="interrupted - the app stopped while it ran; not re-run")
                                   .execution_options(synchronize_session=False))
            await db.commit()
            if (res.rowcount or 0) == 1:
                out.append(task_id)
    for task_id in out:
        again = await _advance_failed(task_id, now)
        await _after_change(task_id, card_status="scheduled" if again else "failed", notify_level="warn",
                            message="⚠️ A scheduled action was interrupted (the app stopped while it ran). It was not "
                                    "re-run, because a step may already have acted - check the device." + again)
    return out


async def tick(now: datetime | None = None) -> dict[str, list[int]]:
    """One scheduler round (also callable from tests with a fake clock)."""
    now = _aware(now) or _now()
    return {"dropped": await sweep_approvals(now), "missed": await mark_missed(now),
            "started": await claim_due(now), "stale": await fail_stale(now)}


async def _loop() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduled actions tick failed")
        await asyncio.sleep(max(1, TICK_S))


@on_startup
async def start_scheduler(settings: Any) -> None:
    if getattr(settings, "is_test", False) and not env("SCHEDULED_LOOP_IN_TESTS", False, bool):
        return  # tests drive tick() with a fake clock
    spawn(_loop(), "scheduled-actions")


# =============================================================================== running
async def check_binding(task: ScheduledTask) -> str | None:
    """Why this row must NOT run (steps differ from what was approved / saved), else None."""
    digest = steps_hash(task.steps or [])
    if not task.approved_hash or digest != task.approved_hash:
        return "its steps differ from the ones that were approved and saved"
    if task.needs_approval:
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, task.approval_id) if task.approval_id else None
        payload = (appr.payload or {}) if appr is not None else {}
        if appr is None or appr.kind != APPROVAL_KIND or appr.status not in ("approved", "executed") \
                or payload.get("hash") != digest or payload.get("task_id") != task.id:
            return "its approval does not cover these exact steps"
    try:
        again = assess([dict(s) for s in task.steps or []])
    except ScheduleError as exc:
        return f"the device rules now refuse it ({exc})"
    if again["needs_approval"] and not task.needs_approval:
        return "the app's rules now require an approval for it, which was not given when it was scheduled"
    return None


async def _preapprove(task: ScheduledTask, step: dict[str, Any]) -> int:
    """Record the pre-approval of one risky call (a decided ``planner.step`` approval for exactly this tool call,
    covered by the scheduling approval) so the tools run it without asking again."""
    from app.skills.tools import call_risk

    risk, _ = call_risk(step["tool"], step["args"])
    now = _now()
    async with get_sessionmaker()() as db:
        appr = Approval(kind="planner.step", title=f"Scheduled: {step.get('label') or step['tool']}"[:200],
                        summary=f"Approved in advance when it was scheduled (approval #{task.approval_id}); runs as "
                                f"scheduled action #{task.id}.",
                        payload={"state": {"approved_args": step["args"],
                                           "steps": [{"tool": step["tool"], "args": step["args"]}], "index": 0,
                                           "scheduled_task_id": task.id}, "via": task.approval_id},
                        preview={"text": json.dumps(step["args"], indent=2, ensure_ascii=False, default=str)[:12000]},
                        risk=_max_risk(risk, task.risk or "medium"), requires_password=bool(task.requires_password),
                        double_confirm=False, status="approved", chat_id=task.chat_id, decided_at=now,
                        decided_by=f"scheduled action #{task.id} (approval #{task.approval_id})"[:120],
                        expires_at=now + timedelta(hours=2))
        db.add(appr)
        await db.commit()
        await db.refresh(appr)
        return appr.id


_OFFLINE = re.compile(r"\b(?:is\s+offline|went\s+offline|not\s+connected|offline|unreachable|no\s+agent)\b", re.I)


def _is_offline(result: Any) -> bool:
    if not isinstance(result, dict) or result.get("ok") is not False:
        return False
    return bool(_OFFLINE.search(str(result.get("error") or ""))) or result.get("status") == "offline"


def _pending(result: Any) -> bool:
    return isinstance(result, dict) and (bool(result.get("pending_approval")) or result.get("status") in (
        "awaiting_approval", "pending_approval") or (isinstance(result.get("approval_id"), int)
                                                     and result.get("done") is False))


def _output(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "")
    for key in ("text", "output", "stdout", "content"):
        if isinstance(result.get(key), str) and result[key].strip():
            return result[key]
    data = result.get("data")
    if isinstance(data, dict):
        for key in ("text", "output", "stdout", "message"):
            if isinstance(data.get(key), str) and data[key].strip():
                return data[key]
    return ""


def _summary(result: Any, ok: bool) -> str:
    if isinstance(result, dict):
        for key in (("summary", "message") if ok else ("error", "message", "summary")):
            if isinstance(result.get(key), str) and result[key].strip():
                return " ".join(result[key].split())[:400]
    return "done" if ok else "failed"


@job_handler(JOB_KIND, lane="background", timeout_s=3600, max_attempts=1, title="Scheduled action")
async def run_scheduled(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await execute_task(int(payload.get("task_id") or 0), ctx)


async def _run_ended(job: Any, status: str, message: str) -> None:
    """The run job was stopped, crashed or dead-lettered: the row is failed (never re-run) and the chat told."""
    task_id = int((job.payload or {}).get("task_id") or 0)
    async with get_sessionmaker()() as db:
        res = await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id,
                                                           ScheduledTask.status == "running")
                               .values(status="failed", finished_at=_now(),
                                       error=f"the run {status}: {message}"[:400])
                               .execution_options(synchronize_session=False))
        await db.commit()
    if (res.rowcount or 0) == 1:
        again = await _advance_failed(task_id, _now())
        await _after_change(task_id, card_status="scheduled" if again else "failed", notify_level="warn",
                            message=f"❌ **Scheduled action {status}:** {message}"[:1000] + again)


register_finalizer(JOB_KIND, _run_ended)


async def execute_task(task_id: int, ctx: JobContext) -> dict[str, Any]:
    """Run a claimed row: every step through the tool registry (ToolContext with the chat id), log + result stored,
    the outcome posted to the chat. Offline device on the first step: retried later."""
    from app.skills import tools as tool_registry
    from app.skills.tools import ToolContext, ToolError

    async with get_sessionmaker()() as db:
        task = await db.get(ScheduledTask, task_id)
        await db.commit()
    if task is None or task.status != "running":
        return {"ok": False, "error": "this scheduled action is not claimed for running"}
    log: list[dict[str, str]] = list(task.log or [])

    async def note(level: str, text: str) -> None:
        log.append(_line(level, text))
        with contextlib.suppress(Exception):
            if level in ("warn", "error"):
                await ctx.log(text, level=level, source="scheduled")
            else:
                await ctx.step(text)

    refusal = await check_binding(task)
    if refusal:
        await note("error", f"Refused: {refusal} - nothing was run")
        return await _finish(task, log, [], ok=False, error=f"refused: {refusal} - nothing was run", ctx=ctx)
    await note("info", f"Started (attempt {task.attempts})")
    results: list[dict[str, Any]] = []
    ok_all = True
    error = question = None
    for index, step in enumerate(task.steps or []):
        ctx.check_cancel()
        label = step.get("label") or step["tool"]
        await note("info", f"Step {index + 1}/{len(task.steps)}: {label}")
        approval_id = await _preapprove(task, step) if step.get("reason") else None

        async def tool_log(message: str) -> None:
            await note("info", message)

        async def tool_progress(value: float, message: str | None = None) -> None:
            if message:
                await note("info", message)

        async def attempt(tool: str, args: dict[str, Any], approved_by: int | None) -> Any:
            extra: dict[str, Any] = {"approved": bool(approved_by), "scheduled_task_id": task.id,
                                     "user_text": task.title}
            if approved_by:
                extra["approval_id"] = approved_by
            tctx = ToolContext(job_id=ctx.job_id, chat_id=task.chat_id, user_id=task.user_id, effort="medium",
                               log=tool_log, step=tool_log, progress=tool_progress, extra=extra)
            try:
                result = await asyncio.wait_for(tool_registry.call(tool, tctx, args), timeout=STEP_TIMEOUT_S)
            except (JobCancelled, asyncio.CancelledError):
                raise
            except ToolError as exc:
                result = {"ok": False, "error": str(exc)[:500]}
            except TimeoutError:
                result = {"ok": False, "error": f"timed out after {STEP_TIMEOUT_S} s"}
            except Exception as exc:  # a tool bug must not leave the row "running"
                logger.exception("scheduled step %s crashed", tool)
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
            if _pending(result):
                result = {"ok": False, "error": "it asked for an approval at run time, so it was not run (scheduled "
                                                "actions never ask after their time)"}
            return result

        result = await attempt(step["tool"], step["args"], approval_id)
        ok = isinstance(result, dict) and result.get("ok") is not False
        if not ok and index == 0 and _is_offline(result) and task.attempts <= OFFLINE_RETRIES:
            await note("warn", f"The device is offline - trying again in {RETRY_DELAY_S} s "
                               f"(retry {task.attempts} of {OFFLINE_RETRIES})")
            return await _retry_later(task, log)
        if not ok:
            result = await _once_more(task, step, result, attempt, note)
            question = result.pop("question", None)
            ok = result.get("ok") is not False
        if ok:
            await note("ok", f"✓ {label}")
        else:
            await note("error", f"✗ {label}: {_summary(result, False)}")
        results.append({"tool": step["tool"], "label": label, "ok": ok, "summary": _summary(result, ok),
                        "output": _output(result)[:16000], "device": (result or {}).get("device"),
                        "artifacts": [a for a in (result or {}).get("artifacts") or [] if isinstance(a, dict)][:10]})
        if not ok:
            ok_all = False
            error = _summary(result, False)
            if _is_offline(result) and index == 0:
                error = (f"{error} - the device stayed offline after {OFFLINE_RETRIES} retries over "
                         f"{max(1, OFFLINE_RETRIES * RETRY_DELAY_S // 60)} min")
            later = len(task.steps) - index - 1
            if later:
                await note("warn", f"{later} later step(s) skipped")
            break
    outcome = await _finish(task, log, results, ok=ok_all, error=error, ctx=ctx)
    if question is not None:  # after the report, so the question is the last thing in the chat
        await _ask_user(task, len(results) - 1, question)
    return outcome


async def _once_more(task: ScheduledTask, step: dict[str, Any], result: Any, attempt: Any, note: Any) -> Any:
    """A failed step gets one more try when the failure playbook (app/services/playbook.py) knows what to do about this
    kind of failure - never another action than the one that was approved (an approved step is only repeated exactly
    as it is), and nothing that would need an approval now. Returns the result that counts."""
    from app.services import playbook

    tool, args = step["tool"], step["args"]
    result = result if isinstance(result, dict) else {"ok": False, "error": "the tool returned nothing usable"}
    error = str(result.get("error") or result.get("message") or "failed")
    try:
        await playbook.record_failure(tool=tool, error=error, args=args, chat_id=task.chat_id, intent="scheduled")
        fix = await playbook.scheduled_fix(tool, error, args, approved=bool(step.get("reason")), request=task.title,
                                           chat_id=task.chat_id)
    except Exception:  # a help only: the failure is reported as it is
        logger.warning("the failure playbook could not be used for scheduled action #%s", task.id, exc_info=True)
        return result
    if isinstance(fix, playbook.ScheduledQuestion) and fix.arg != "device":
        return {**result, "question": (fix, error)}
    if isinstance(fix, playbook.ScheduledQuestion):  # which device: _ask_which_device asks with the report
        if task.chat_id:
            await playbook.applied(fix.rule, tool=tool, error=error, chat_id=task.chat_id, intent="scheduled")
        return result
    if isinstance(fix, str):
        return {**result, "error": f"{error.rstrip(' .')} - what to do: {fix}"[:500]}
    if fix is None:
        return result
    await note("info", f"This failure is known. One more try: {fix.instruction}")
    if fix.wait_s:
        await asyncio.sleep(fix.wait_s)
    done: list[Any] = []
    for name, call_args in fix.calls:
        filled = playbook.fill_results(call_args, done)
        approved_by = await _preapprove(task, step) if step.get("reason") and fix.same_call else None
        again = await attempt(name, filled, approved_by) if filled is not None else {
            "ok": False, "error": "the step before it found nothing to go on with"}
        done.append(again)
        if not isinstance(again, dict) or again.get("ok") is False:
            break
    worked = len(done) == len(fix.calls) and isinstance(done[-1], dict) and done[-1].get("ok") is not False
    await playbook.settle(tool=tool, error=error, args=args, chat_id=task.chat_id, worked=worked, via="rule",
                          intent="scheduled", tried=[(str(i), n, a) for i, (n, a) in enumerate(fix.calls, 1)])
    return done[-1] if worked else {**result, "error": f"{error.rstrip(' .')} - one more try did not work either"[:500]}


#: New runs that came from an answer: task id -> the failure it answers (what comes of it teaches the playbook).
_ANSWERED: dict[int, dict[str, Any]] = {}


def _answer_runs(new_id: int, *, tool: str, error: str, args: dict[str, Any], arg: str, value: Any) -> None:
    _ANSWERED[int(new_id)] = {"tool": tool, "error": error, "args": args, "answer": {**args, arg: value}}


async def _ask_user(task: ScheduledTask, index: int, question: tuple[Any, str]) -> None:
    """A fix that the user has to approve or complete (run it as administrator, a missing value ...): the question goes
    to the action's chat as a poll card, and the answer runs the steps that are left again (:func:`_go_on`)."""
    from app.services import playbook

    fix, error = question
    step = task.steps[index]
    try:
        asked = await clarify.ask(
            task.chat_id, fix.question, fix.options, request=task.title, key=f"scheduled:{task.id}",
            why=f"“{task.title[:100]}” could not run: {error.split('. ')[0][:160]}.", user_id=task.user_id,
            on_answer="scheduled.retry", task_state={
                "chat_id": task.chat_id, "user_id": task.user_id, "title": task.title, "arg": fix.arg,
                "tool": step["tool"], "args": step["args"], "error": error,
                "steps": [{"tool": s["tool"], "args": s["args"]} for s in task.steps[index:]]})
        if asked is not None:
            await playbook.applied(fix.rule, tool=step["tool"], error=error, chat_id=task.chat_id, intent="scheduled")
    except Exception:  # the failure itself was reported already
        logger.warning("could not ask about scheduled action #%s", task.id, exc_info=True)


@clarify.answer_handler("scheduled.retry")
async def _go_on(ctx: JobContext, state: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """The answer to :func:`_ask_user`: the steps that did not run are scheduled again, once, for now. A risky one gets
    its approval dialog first, like every scheduled action. (The next runs of a repeating action stay as they were
    approved.)"""
    value = answer.get("value") if isinstance(answer.get("value"), dict) else {}
    if value.get("go") is False:
        return {"ok": True, "text": "OK, I left it. Nothing was run."}
    arg, args = str(state["arg"]), dict(state.get("args") or {})
    new = value["set"]["to"] if isinstance(value.get("set"), dict) else clarify.clip(answer.get("text"), 200)
    steps = [{"tool": s["tool"], "args": {**s["args"], arg: new} if i == 0 or (
        arg in s["args"] and s["args"][arg] == args.get(arg)) else s["args"]} for i, s in enumerate(state["steps"])]
    try:
        made = await create_task(steps=steps, at=_now().isoformat(), title=state["title"], chat_id=state["chat_id"],
                                 user_id=state["user_id"], ctx=ctx)
    except (ScheduleError, LimitExceeded) as exc:
        return {"ok": False, "text": f"I couldn't run it again: {getattr(exc, 'detail', None) or exc}"}
    _answer_runs(made["task"]["id"], tool=state["tool"], error=state["error"], args=args, arg=arg, value=new)
    return {"ok": True, "cards": [chat_card(made["task"])], "text": (
        f"Thanks. “{state['title']}” needs your approval first - it runs as soon as you approve it."
        if made["approval"] else f"Thanks. I'm running “{state['title']}” again now and post the result here.")}


async def _retry_later(task: ScheduledTask, log: list[dict[str, str]]) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        await db.execute(update(ScheduledTask).where(ScheduledTask.id == task.id, ScheduledTask.status == "running")
                         .values(status="scheduled", run_at=_now() + timedelta(seconds=RETRY_DELAY_S),
                                 log=log[-LOG_KEEP:]))
        await db.commit()
    item = await get_item(task.id)
    await sync(task.user_id, "scheduled_task", "update", task.id, item)
    return {"ok": False, "retry": True, "task_id": task.id}


async def _finish(task: ScheduledTask, log: list[dict[str, str]], results: list[dict[str, Any]], *, ok: bool,
                  error: str | None, ctx: JobContext | None) -> dict[str, Any]:
    now = _now()
    status = "done" if ok else "failed"
    if answered := _ANSWERED.pop(task.id, None):  # the user's answer made this run possible: did it help?
        from app.services import playbook

        await playbook.learn_from_answer(**answered, worked=ok, chat_id=task.chat_id, intent="scheduled")
    log.append(_line("ok" if ok else "error", "Finished" if ok else f"Failed: {error or 'see the log'}", now))
    async with get_sessionmaker()() as db:
        row = await db.get(ScheduledTask, task.id)
        if row is None:
            return {"ok": False, "error": "deleted while running"}
        row.status, row.finished_at, row.error = status, now, (error or None)
        row.result = {"ok": ok, "steps": results}
        row.log = log[-LOG_KEEP:]
        nxt = await _advance(db, row, now)  # a repeating action: the same row waits for its next time
        await db.commit()
    zone = await rem.user_zone()
    started = _aware(task.started_at) or now
    head = "✅" if ok else "❌"
    lines = [f"⏰ **Scheduled action {'finished' if ok else 'failed'}: {task.title}**",
             f"{head} Scheduled for {rem.describe(_aware(task.run_at), 'none', zone)} · ran "
             f"{rem.describe(started, 'none', zone)} ({_zone_name(zone)})"
             + (f" on **{task.device}**" if task.device else "")]
    for r in results:
        lines.append(f"\n**{r['label']}** - {'done' if r['ok'] else 'failed'}: {r['summary']}")
        if r["output"].strip():
            out = r["output"][:OUTPUT_CHARS] + ("\n… (cut - the full output is on the Scheduled page)"
                                                if len(r["output"]) > OUTPUT_CHARS else "")
            fence = "~~~~" if "```" in out else "```"
            lines.append(f"{fence}text\n{out.rstrip()}\n{fence}")
    if error:
        lines.append(f"\n**{'Why it failed' if results else 'Not run'}:** {error}")
    if nxt:
        lines.append(f"\n🔁 **Next run:** {rem.describe(nxt, 'none', zone)} - say “cancel scheduled task {task.id}” "
                     "to stop it.")
    lines.append(f"\n_Log: the steps of this reply and the [Scheduled](/scheduled?task={task.id}) page._")
    artifacts = [a for r in results for a in r.get("artifacts") or []][:20]
    if not ok and await _ask_which_device(task, error or ""):
        lines.append("\n❓ I asked which device you meant - answer above and I'll set it up again.")
    await _after_change(task.id, card_status="scheduled" if nxt else status, message="\n".join(lines), log=log,
                        artifacts=artifacts,
                        notify_level="info" if ok else "warn", job_id=ctx.job_id if ctx else None)
    return {"ok": ok, "task_id": task.id, "status": status, "error": error}


_NO_DEVICE = re.compile(r"no device matches|which device|not a paired device|several devices match", re.I)


async def _ask_which_device(task: ScheduledTask, error: str) -> bool:
    """A run that failed because the device's name matched nothing asks which one was meant (poll card) instead of
    only failing; the answer schedules it again on that device (:func:`_device_answered`)."""
    if not task.chat_id or not _NO_DEVICE.search(error):
        return False
    from app.services import clarify
    from app.services import devices as svc

    async with get_sessionmaker()() as db:
        rows, _more = await svc.list_devices(db, 0, 4)
        options = [{"label": d.name, "value": str(d.id), "description": "paired"} for d in rows]
        rep = await db.get(ScheduledRepeat, task.id)
        rule, base = (rep.rule, _aware(rep.base_at)) if rep else ("none", None)
    options.append({"label": "Don't run it", "value": "cancel"})
    zone = await rem.user_zone()
    try:
        mid = await clarify.ask(task.chat_id, f"Which device should “{task.title}” run on?", options,
                                why=f"It could not run: {error[:200]}",
                                task_state={"task_id": task.id, "rule": rule,
                                            "when": rem.repeat_label(rule, base.astimezone(zone)) if base else None},
                                on_answer="scheduled.device", request=task.title, key=f"scheduled:{task.id}",
                                user_id=task.user_id)
    except Exception:  # a failed question must not hide the failure report
        logger.warning("could not ask about scheduled action %s", task.id, exc_info=True)
        return False
    return mid is not None


def _register_answers() -> None:
    from app.services import clarify

    @clarify.answer_handler("scheduled.device")
    async def _device_answered(ctx: Any, state: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        """The user said which device: the same steps on that one - now, or the repeating series from its next time.
        Risky steps ask for approval again (they change device, so the old approval no longer covers them)."""
        from app.services import devices as svc

        value = str(answer.get("value") or answer.get("text") or "").strip()
        async with get_sessionmaker()() as db:
            task = await db.get(ScheduledTask, int(state["task_id"]))
            if task is None:
                return {"ok": False, "text": "That scheduled action was deleted meanwhile - nothing runs."}
            if value == "cancel" or re.fullmatch(r"(?:no|nothing|cancel|don'?t(?: run it)?)\.?", value, re.I):
                rep = await db.get(ScheduledRepeat, task.id)
                if rep is not None:
                    await db.delete(rep)
                    task.status = "cancelled"
                    await db.commit()
                return {"ok": True, "text": f"OK - I won't run “{task.title}”."}
            device = await svc.resolve_device(db, int(value) if value.isdigit() else value)
            steps = []
            for s in task.steps or []:
                args = dict(s["args"])
                if "device" in args:
                    args["device"] = device.id
                steps.append({"tool": s["tool"], "args": args})
            title, rule = task.title, state.get("rule") or "none"
            if rule != "none" and task.status == "scheduled":  # the failed series is replaced by the corrected one
                task.status = "cancelled"
            await db.commit()
        when = state.get("when") if rule != "none" else None
        at = None if when else (_now() + timedelta(seconds=10)).isoformat()
        out = await create_task(steps=steps, when=when, at=at, title=title, chat_id=ctx.chat_id,
                                user_id=task.user_id, ctx=ctx)
        ran = len((task.result or {}).get("steps") or [])  # the step that failed is the last one that ran
        if ran and "device" in (task.steps[ran - 1].get("args") or {}):  # what comes of it teaches the playbook
            failed = task.steps[ran - 1]
            _answer_runs(out["task"]["id"], tool=failed["tool"], error=task.error or "", args=failed["args"],
                         arg="device", value=device.name)
        return {"ok": True, "text": reply_text({**out, "in_words": None}), "cards": [chat_card(out["task"])]}


async def _post(chat_id: int | None, text: str, *, task: ScheduledTask | None, log: list[dict[str, str]] | None = None,
                artifacts: list[dict[str, Any]] | None = None, job_id: str | None = None) -> int | None:
    """An assistant message in the originating chat (None when the chat is gone)."""
    if not chat_id:
        return None
    from app.services import chat_service

    meta: dict[str, Any] = {"effort": "low", "scheduled": True}
    if task is not None:
        meta["scheduled_task_id"] = task.id
        meta["cards"] = [chat_card(item_dict(task, await rem.user_zone()))]
    if log:
        meta["steps"] = [chat_service.step_line("warn" if x.get("level") == "warn" else "error"
                                                if x.get("level") == "error" else "step", x.get("text"))
                         for x in log[-chat_service.STEPS_KEEP:]]
    if artifacts:
        meta["artifacts"] = artifacts
    try:
        async with get_sessionmaker()() as db:
            chat = await db.get(Chat, chat_id)
            if chat is None:
                return None
            msg = await chat_service.add_message(db, chat, "assistant", text, meta=meta, status="done", job_id=job_id)
            await db.commit()
            data, chat_data = chat_service.message_dict(msg), chat_service.chat_dict(chat)
    except Exception:  # a full chat must not lose the outcome: the notification + Scheduled page still have it
        logger.warning("could not post the scheduled action's message to chat %s", chat_id, exc_info=True)
        return None
    await sync(None, "message", "create", data["id"], data)
    await sync(None, "chat", "update", chat_id, chat_data)
    return int(data["id"])


async def _set_card_status(message_id: int | None, task_id: int, status: str) -> None:
    """Keep the "scheduled" card in the original reply current."""
    if not message_id:
        return
    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        if msg is None:
            return
        cards = [dict(c) for c in (msg.meta or {}).get("cards") or []]
        changed = False
        for c in cards:
            if c.get("type") == "scheduled_task" and c.get("task_id") == task_id:
                c["status"] = status
                changed = True
        if not changed:
            return
        msg.meta = {**(msg.meta or {}), "cards": cards}
        await db.commit()
        chat_id = msg.chat_id
    await sync(None, "message", "update", message_id, {"chat_id": chat_id, "cards": cards})


async def _after_change(task_id: int, *, card_status: str, message: str | None = None,
                        log: list[dict[str, str]] | None = None, artifacts: list[dict[str, Any]] | None = None,
                        notify_level: str | None = None, job_id: str | None = None) -> None:
    """After a status change: chat message, card status, notification, sync."""
    from app.services.notifications import notify

    async with get_sessionmaker()() as db:
        task = await db.get(ScheduledTask, task_id)
        await db.commit()
    if task is None:
        return
    if message:
        posted = await _post(task.chat_id, message, task=task, log=log, artifacts=artifacts, job_id=job_id)
        if posted:
            async with get_sessionmaker()() as db:
                await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id)
                                 .values(result_message_id=posted))
                await db.commit()
    await _set_card_status(task.origin_message_id, task.id, card_status)
    if notify_level:
        title = {"done": "Scheduled action finished", "failed": "Scheduled action failed",
                 "missed": "Scheduled action missed"}.get(card_status, "Scheduled action")
        with contextlib.suppress(Exception):
            await notify(title, f"{task.title}" + (f" - {task.error}" if task.error else ""), level=notify_level,
                         kind="scheduled", link=f"/scheduled?task={task.id}")  # opened there: result, log, chat link
    item = await get_item(task_id)
    if item is not None:
        await sync(task.user_id, "scheduled_task", "update", task_id, item)


def chat_card(item: dict[str, Any]) -> dict[str, Any]:
    """The small "scheduled" card of a chat reply (rendered by static/js/pages/scheduled_card.js)."""
    return {"type": "scheduled_task", "task_id": item["id"], "title": item["title"], "status": item["status"],
            "when_text": item["when_text"], "run_at": item["run_at"], "device": item["device"],
            "approval_ref": item["approval_id"], "steps": [{"label": s["label"]} for s in item["steps"]],
            "summary": "; ".join(s["label"] for s in item["steps"])[:300], "risk": item.get("risk") or "low"}


def _console(step: dict[str, Any]) -> bool:
    """A console command started in a visible window (cmd /k ...): its output stays on the device."""
    return step.get("tool") == "device.launch_app" and \
        str((step.get("args") or {}).get("app") or "").lower() in ("cmd", "powershell", "pwsh")


CONSOLE_NOTE = ("Note: a console command runs in a visible Command Prompt window on the device - its output stays "
                "there (Elvin cannot read it back yet). The device agent refuses Command Prompt unless its policy "
                "allows it (apps.deny in the agent's policy.json), and commands like sfc /scannow also need an "
                "administrator console.")


def item_dict(task: ScheduledTask, zone: tzinfo) -> dict[str, Any]:
    result = task.result if isinstance(task.result, dict) else None
    outputs = []
    for r in (result or {}).get("steps") or []:
        if isinstance(r, dict):
            text = str(r.get("output") or "").strip()
            outputs.append(f"[{r.get('label')}] {r.get('summary')}" + (f"\n{text}" if text else ""))
    run_at = _aware(task.run_at)
    return {"id": task.id, "title": task.title, "status": task.status, "run_at": _iso(run_at),
            "when_text": rem.describe(run_at, getattr(task, "repeat_rule", "none"), zone) if run_at else None,
            "repeat": getattr(task, "repeat_rule", "none"), "repeat_runs": getattr(task, "repeat_runs", 0),
            "time_zone": _zone_name(zone),
            "device": task.device, "chat_id": task.chat_id,
            "chat_url": f"/chat/{task.chat_id}" if task.chat_id else None,
            "steps": [{"tool": s.get("tool"), "label": s.get("label") or s.get("tool"),
                       "needs_approval": bool(s.get("reason")), "console": _console(s)} for s in task.steps or []],
            "needs_approval": bool(task.needs_approval), "requires_password": bool(task.requires_password),
            "risk": task.risk, "approval_id": task.approval_id, "created_at": _iso(task.created_at),
            "started_at": _iso(task.started_at), "finished_at": _iso(task.finished_at),
            "result_text": "\n\n".join(outputs)[:40000] or None, "error": task.error,
            "log": list(task.log or [])[-LOG_KEEP:], "attempts": int(task.attempts or 0),
            "can_cancel": task.status in CANCELLABLE, "can_run_now": task.status == "scheduled"}


async def get_item(task_id: int) -> dict[str, Any] | None:
    async with get_sessionmaker()() as db:
        task = await db.get(ScheduledTask, task_id, populate_existing=True)
        if task is not None:
            await _attach_repeats(db, [task])
        await db.commit()
    return item_dict(task, await rem.user_zone()) if task is not None else None


async def list_tasks(db: Any, *, status: str = "all", offset: int = 0, limit: int = 30) -> tuple[list[dict[str, Any]],
                                                                                              bool, dict[str, int]]:
    stmt = select(ScheduledTask)
    if status and status != "all":
        stmt = stmt.where(ScheduledTask.status == status)
    rows = (await db.execute(stmt.order_by(ScheduledTask.run_at.desc(), ScheduledTask.id.desc())
                             .offset(offset).limit(limit + 1))).scalars().all()
    counts = {k: int(v) for k, v in (await db.execute(select(ScheduledTask.status, func.count())
                                                      .group_by(ScheduledTask.status))).all()}
    counts["all"] = sum(counts.values())
    zone = await rem.user_zone(db)
    await _attach_repeats(db, list(rows[:limit]))
    return [item_dict(t, zone) for t in rows[:limit]], len(rows) > limit, counts


async def cancel_task(task_id: int, *, by: str = "user", user_id: int | None = None) -> dict[str, Any]:
    """Cancel a waiting / scheduled row (its pending approval is declined). Raises ScheduleError otherwise."""
    from app.services import approvals as approvals_svc

    now = _now()
    async with get_sessionmaker()() as db:
        task = await db.get(ScheduledTask, task_id)
        if task is None:
            raise LookupError("scheduled action not found")
        res = await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id,
                                                           ScheduledTask.status.in_(CANCELLABLE))
                               .values(status="cancelled", finished_at=now)
                               .execution_options(synchronize_session=False))
        await db.commit()
        if (res.rowcount or 0) != 1:
            await db.refresh(task)
            rep = await db.get(ScheduledRepeat, task_id) if task.status == "running" else None
            if rep is not None:  # the current run finishes; it does not come back
                await db.delete(rep)
                task.log = [*(task.log or []), _line("warn", f"Repeats stopped by the {by} - this run finishes",
                                                     now)][-LOG_KEEP:]
                await db.commit()
                return {**(await get_item(task_id) or {"id": task_id}), "stopped_repeating": True}
            raise ScheduleError(f"It can no longer be cancelled - it is {task.status.replace('_', ' ')}.")
        await db.refresh(task)
        task.log = [*(task.log or []), _line("warn", f"Cancelled by the {by}", now)][-LOG_KEEP:]
        approval_id = task.approval_id
        await db.commit()
        if approval_id:
            appr = await db.get(Approval, approval_id)
            if appr is not None and appr.status == "pending":
                await approvals_svc.decide(db, approval_id, False, by=f"cancelled ({by})", user_id=user_id)
    await _after_change(task_id, card_status="cancelled")
    return await get_item(task_id) or {"id": task_id, "status": "cancelled"}


async def run_now(task_id: int) -> dict[str, Any]:
    """Move a scheduled row's time to now and claim it at once."""
    now = _now()
    async with get_sessionmaker()() as db:
        res = await db.execute(update(ScheduledTask).where(ScheduledTask.id == task_id,
                                                           ScheduledTask.status == "scheduled")
                               .values(run_at=now).execution_options(synchronize_session=False))
        await db.commit()
    if (res.rowcount or 0) != 1:
        item = await get_item(task_id)
        if item is None:
            raise LookupError("scheduled action not found")
        raise ScheduleError(f"Only scheduled actions can run now - this one is {item['status'].replace('_', ' ')}.")
    await claim_due(now, only=task_id)
    return await get_item(task_id) or {"id": task_id}


# =============================================================================== chat requests (rule-based)
# Which messages ask for a device action later ("run ipconfig on my PC in 5 minutes", "cancel scheduled task 5") is in
# the skill file skills/builtin/device-controller.md (routing "phrases" and "words").
_URLISH = re.compile(r"^(?:https?://\S+|www\.\S+|[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|dev|app|ai|co|lk|uk|"
                     r"edu|gov|tv|me|info)(?:/\S*)?)$", re.I)


def _phrases() -> dict[str, Any]:
    from app.skills import routing

    return routing.rules("device-controller").phrases


def _device_ref(phrase: str | None) -> str:
    from app.services import devices as svc

    text = " ".join(str(phrase or "").split()).strip(" .!?")
    if not text or text.lower() == "here" or svc.is_self_ref(text):
        return "this device"
    return text[:80]


def _action_steps(action: str) -> list[dict[str, Any]] | None:
    """'run ipconfig on my PC' -> steps (device actions only; None = not understood)."""
    from app.services import devices as svc
    from app.skills import routing

    phrases = _phrases()
    m = phrases["later_power"].match(action)
    if m:
        obj = (m.group("obj2") or m.group("obj") or "").strip(" .!?")
        verb = " ".join(m.group("verb").lower().split())
        if verb == "lock" and re.fullmatch(r"(?:my|the|this)?\s*screen", obj, re.I):
            obj = ""  # "lock my screen" = lock this device
        if not (phrases["device_word"].search(obj) or svc.is_self_ref(obj)):
            return None
        power = ("restart" if verb in ("restart", "reboot") else "lock" if verb == "lock" else
                 "sleep" if "sleep" in verb or verb == "hibernate" else "shutdown")
        return [{"tool": "device.power", "args": {"device": _device_ref(obj), "action": power}}]
    m = phrases["later_screenshot"].match(action)
    if m:
        obj = m.group("obj").strip(" .!?")
        return [{"tool": "device.screenshot", "args": {"device": _device_ref(obj)}}]
    m = phrases["later_run"].match(action)
    if not m:
        return None
    verb, obj = m.group("verb").lower(), m.group("obj").strip(" .!?")
    dev = "this device"
    found = phrases["later_device"].search(obj)
    if found and re.search(r"\b(?:and|then)\b", found.group("dev") or "", re.I):
        return None  # "... on my laptop and type hello" names more to do, not a device: the planner decides
    if found:
        dev = "this device" if found.group("here") else _device_ref(found.group("dev"))
        obj = obj[:found.start()].strip()
    thing = phrases["command_filler"].sub("", obj.strip(" \"'`“”‘’")).strip(" \"'`“”‘’")
    if not thing:
        return None
    bare = phrases["console_switch"].match(thing)
    if bare:  # "sfc scan now" -> "sfc /scannow"
        switch = "".join(bare.group("sw").lower().split())
        thing = f"{bare.group('exe').lower()} /{switch}"
    if svc.is_network_command(thing):
        return [{"tool": "device.network_info", "args": {"device": dev}}]
    try:  # sfc /scannow, DISM ..., chkdsk /scan, ping ...: run on the device, the output comes back to the chat
        parsed = svc.parse_console(thing)
    except ValueError:
        parsed = None
    if parsed is not None and verb in ("run", "execute", "start"):
        return [{"tool": "device.run_console", "args": {"device": dev, "command": parsed["label"]}}]
    if _URLISH.match(thing) and not re.search(r"\.(?:exe|bat|cmd|msc|ps1|lnk)$", thing, re.I):
        url = thing if thing.lower().startswith("http") else f"https://{thing}"
        return [{"tool": "device.open_url", "args": {"device": dev, "url": url}}]
    thing = re.sub(r"^the\s+", "", thing, flags=re.I)
    tokens = thing.split()
    prose = set(routing.rules("device-controller").words["command_prose"])
    if not tokens or len(tokens) > 6 or any(t.lower() in prose for t in tokens):
        return None  # prose ("run a load test with 100 users"), not a command or an app name: the planner decides
    has_args = any(t.startswith(("/", "-")) for t in tokens[1:])
    if verb in ("run", "execute") and (has_args or svc.app_key(thing) not in svc.AI_SAFE_APPS):
        if not re.fullmatch(r"[\w.+-]{1,60}", tokens[0]):
            return None
        # a console command in a visible window that stays open (cmd /k): the user sees its output on the device
        return [{"tool": "device.launch_app", "args": {"device": dev, "app": "cmd", "args": ["/k", *tokens]}}]
    if len(thing) > 80 or has_args:
        return None
    return [{"tool": "device.launch_app", "args": {"device": dev, "app": thing}}]


def _remote_control_later(text: str, now: datetime | None) -> dict[str, Any] | None:
    """"At 5 pm open Notepad on my laptop and type hello", "in 5 minutes open YouTube", "at 6 click the gear icon in
    Spotify": the same rules as an immediate request (app/services/device_intents.py), read from the message as the
    user wrote it - text to type is never spell-checked."""
    from app.services import device_intents

    try:
        rest, when = rem.parse_reminder_sentence(text, now=now)
    except rem.WhenError:
        return None
    if not when.matched or device_intents.time_is_quoted(text, when.matched):
        return None
    action = " ".join(rest.split()).strip(" ,;:-")
    steps = device_intents.steps_for_later(action)
    said = text  # without the names and texts in the steps ("type meeting notes" is no meeting)
    for value in sorted((v for s in steps or [] for v in s["args"].values() if isinstance(v, str)), key=len,
                        reverse=True):
        said = said.replace(value, " ")
    if not steps or _phrases()["not_for_a_device"].search(said):  # "remind me at 5 pm to open Notepad" stays a reminder
        return None
    return {"tool": "schedule.create", "args": {"steps": steps, "when": " ".join(when.matched)[:200],
                                                "title": (action[:1].upper() + action[1:])[:200]},
            "why": "the user asked for this to run later"}


def chat_plan(text: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """A chat message that asks for a device action LATER ("run ipconfig on my PC in 5 minutes", "at 3 pm open
    Notepad") -> ``{"tool": "schedule.create", "args": {...}}``; "cancel scheduled task 5" -> schedule.cancel.
    None for everything else (reminders, notes and to-dos keep their own time handling)."""
    raw = rem.fix_time_typos(text_fix.correct(" ".join(str(text or "").split())))  # a copy, only for reading it
    if not raw or len(raw) > 400:
        return None
    phrases = _phrases()
    m = phrases["cancel_scheduled"].match(raw)
    if m:
        return {"tool": "schedule.cancel", "args": {"task_id": int(m.group("id"))},
                "why": "the user asked to cancel a scheduled action"}
    if phrases["list_scheduled"].match(raw):
        return {"tool": "schedule.list", "args": {"status": "all", "limit": 20},
                "why": "the user asked what is scheduled"}
    exact = _remote_control_later(" ".join(str(text or "").split()), now)
    if exact is not None:
        return exact
    if phrases["not_for_a_device"].search(raw):
        return None
    try:
        rest, when = rem.parse_reminder_sentence(raw, now=now)
    except rem.WhenError:
        return None
    if not when.matched:
        return None
    action = " ".join(rest.split()).strip(" ,.;:-")
    steps = _action_steps(action)
    if not steps:
        return None
    title = action[:1].upper() + action[1:]
    return {"tool": "schedule.create",
            "args": {"steps": steps, "when": " ".join(when.matched)[:200], "title": title[:200]},
            "why": "the user asked for this to run later"}


def reply_text(result: dict[str, Any] | None, *, tool: str = "schedule.create") -> str:
    """The plain-words chat reply for a rule-based schedule.create / .cancel / .list (no model needed)."""
    result = result if isinstance(result, dict) else {}
    if tool == "schedule.cancel":
        if result.get("ok") is True:
            return str(result.get("summary") or "Cancelled - it will not run.")
        if result.get("error"):
            return f"⚠️ Could not cancel it: {result['error']}."
        return "Confirm the cancellation in the dialog - it stays scheduled until you do."
    if tool == "schedule.list":
        if result.get("ok") is False:
            return f"⚠️ Could not read the scheduled actions: {result.get('error') or 'unknown error'}."
        rows = [f"- #{t['id']} **{t['title']}** - {str(t['status']).replace('_', ' ')}, {t['when_text']}"
                + (f" on {t['device']}" if t.get("device") else "") for t in result.get("tasks") or []]
        if not rows:
            return "Nothing is scheduled. Ask e.g. “run ipconfig on my PC in 5 minutes”."
        return ("**Scheduled actions** (newest first):\n" + "\n".join(rows)
                + "\n\nSee the [Scheduled](/scheduled) page for logs and results; say “cancel scheduled task N” to "
                  "cancel one.")
    task = result.get("task") if isinstance(result.get("task"), dict) else None
    if task is None:
        return f"⚠️ **Not scheduled:** {result.get('error') or 'the request could not be scheduled'}. Nothing will run."
    steps = "\n".join(f"- {s['label']}" for s in task.get("steps") or [])
    if any(s.get("console") for s in task.get("steps") or []):
        steps += f"\n\n_{CONSOLE_NOTE}_"
    where = task.get("device") or "the device in the steps"
    when = f"**{task.get('when_text')}** ({task.get('time_zone')}" + (
        f", {result['in_words']})" if result.get("in_words") else ")")
    cancel = (f"To cancel: the **Cancel** button on the card below, the [Scheduled](/scheduled?task={task['id']}) "
              f"page, or say “cancel scheduled task {task['id']}”.")
    if task.get("status") == "pending_approval":
        reasons = "; ".join(result.get("reasons") or []) or "it is a risky action"
        password = " with your password" if task.get("requires_password") else ""
        return (f"🔐 **Approve it first:** {task['title']} on **{where}** at {when}.\n\n{steps}\n\nWhy: {reasons}. "
                f"It is only scheduled once you approve it in the dialog{password} - declining (or letting it "
                f"expire) means nothing is scheduled. At the set time it then runs without asking again, and the "
                f"result with its log is posted to this chat.\n\n{cancel}")
    return (f"⏰ **Scheduled:** {task['title']} on **{where}** at {when}.\n\n{steps}\n\nThe result and its log will "
            f"appear in this chat when it has run (and on the Scheduled page).\n\n{cancel}")


_register_answers()  # the poll answers of failed runs (app/services/clarify.py)
