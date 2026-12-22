"""``schedule.*`` tools: run tool steps LATER (app/services/scheduled_tasks.py).

* ``schedule.create`` - one-shot scheduled action ("run ipconfig on my PC in 5 minutes"). Risky steps are approved
  NOW, before anything is saved (the tool returns ``awaiting_approval`` with the approval id; the planner shows the
  card). The result and log are posted to the chat later.
* ``schedule.list`` - the user's scheduled actions (private read).
* ``schedule.cancel`` - cancel one; ``confirm=True``: the planner asks the user first.

Data flow (``app.skills.tools.FLOWS``): schedule.create is a sink (its steps act on devices later), list reads private
data, cancel writes inside the app.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.core.limits import LimitExceeded
from app.services import scheduled_tasks as sched
from app.skills.tools import EGRESS, FLOWS, PRIVATE, READ, WRITE, Flow, ToolContext, tool

FLOWS.setdefault("schedule.create", Flow(None, EGRESS))
FLOWS.setdefault("schedule.list", Flow(PRIVATE, READ))
FLOWS.setdefault("schedule.cancel", Flow(None, WRITE))

_STEP = {"type": "object", "properties": {"tool": {"type": "string", "minLength": 3, "maxLength": 80},
                                          "args": {"type": "object"}},
         "required": ["tool"], "additionalProperties": False}


@tool("schedule.create", "Run tool steps LATER, at a time - once or repeating ('every day at 4 am'): "
      "'run ipconfig on my PC in 5 minutes' -> steps "
      "[{tool: device.network_info, args: {device: 'this device'}}], when 'in 5 minutes'. Risky steps are approved "
      "now (before saving); the result + log are posted to this chat when it runs.", category="schedule", risk="low",
      params={"type": "object", "properties": {
          "steps": {"type": "array", "minItems": 1, "maxItems": 16, "items": _STEP},
          "when": {"type": "string", "minLength": 1, "maxLength": 200,
                   "description": "Natural time: 'in 5 minutes', 'at 3 pm', 'tomorrow 9:00' or repeating: "
                                  "'every day at 4 am', 'every monday 8:00', 'every 2 hours' (user's time zone)."},
          "at": {"type": "string", "minLength": 10, "maxLength": 40, "description": "ISO time instead of 'when'."},
          "title": {"type": "string", "maxLength": 200}},
          "required": ["steps"], "additionalProperties": False})
async def schedule_create(ctx: ToolContext, steps: list[dict[str, Any]], when: str | None = None,
                          at: str | None = None, title: str | None = None) -> dict[str, Any]:
    extra = ctx.extra if isinstance(ctx.extra, dict) else {}
    origin = extra.get("assistant_id") if isinstance(extra.get("assistant_id"), int) else None
    now = datetime.now(UTC)
    try:
        out = await sched.create_task(steps=steps, when=when, at=at, title=title, chat_id=ctx.chat_id,
                                      user_id=ctx.user_id, origin_message_id=origin, ctx=ctx, now=now)
    except sched.ScheduleError as exc:
        return {"ok": False, "error": str(exc), "retryable": False}
    except LimitExceeded as exc:
        return {"ok": False, "error": f"{exc.detail} Cancel or finish one first (LIMIT_SCHEDULED_TASKS_TOTAL).",
                "retryable": False}
    task = out["task"]
    run_at = datetime.fromisoformat(task["run_at"])
    in_words = sched.in_words(run_at - now)
    base = {"task_id": task["id"], "task": task, "title": task["title"], "run_at": task["run_at"],
            "when_text": task["when_text"], "device": task["device"], "in_words": in_words,
            "reasons": out["reasons"], "card": sched.chat_card(task)}
    if out["approval"]:
        return {**base, "ok": True, "done": False, "pending_approval": True, "status": "awaiting_approval",
                "approval_id": out["approval"]["id"],
                "message": f"Asked for your approval to schedule “{task['title']}” ({task['when_text']}). Nothing is "
                           "scheduled until you approve it."}
    return {**base, "ok": True, "done": True, "status": "scheduled",
            "summary": f"Scheduled “{task['title']}” for {task['when_text']} ({in_words}) on "
                       f"{task['device'] or 'the device in the steps'}; the result will be posted to this chat."}


@tool("schedule.list", "List scheduled actions (status: all, pending_approval, scheduled, running, done, failed, "
      "cancelled, missed) with their time, device and result.", category="schedule", risk="low",
      params={"type": "object", "properties": {
          "status": {"enum": ["all", "pending_approval", "scheduled", "running", "done", "failed", "cancelled",
                              "missed"]},
          "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "additionalProperties": False})
async def schedule_list(ctx: ToolContext, status: str = "all", limit: int = 20) -> dict[str, Any]:
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        items, more, counts = await sched.list_tasks(db, status=status, limit=limit)
    return {"ok": True, "counts": counts, "more": more,
            "tasks": [{k: t[k] for k in ("id", "title", "status", "when_text", "device", "error")}
                      | {"result": (t["result_text"] or "")[:400]} for t in items]}


@tool("schedule.cancel", "Cancel a scheduled action by its id (asks the user to confirm first).", category="schedule",
      risk="low", confirm=True,
      params={"type": "object", "properties": {"task_id": {"type": "integer", "minimum": 1}},
              "required": ["task_id"], "additionalProperties": False})
async def schedule_cancel(ctx: ToolContext, task_id: int) -> dict[str, Any]:
    try:
        item = await sched.cancel_task(task_id, by="user (chat)", user_id=ctx.user_id)
    except LookupError:
        return {"ok": False, "error": f"There is no scheduled action #{task_id}.", "retryable": False}
    except sched.ScheduleError as exc:
        return {"ok": False, "error": str(exc), "retryable": False}
    return {"ok": True, "done": True, "task_id": task_id, "status": item.get("status"),
            "summary": f"Cancelled scheduled action #{task_id} “{item.get('title')}” - it will not run."}
