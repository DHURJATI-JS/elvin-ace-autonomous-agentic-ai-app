"""Built-in skill "reminder-scheduler": natural-language reminders ("remind me to call mom tomorrow at 9am",
"every monday 8:00"), listing, snoozing, completing and the "coming up" view the planner cross-references."""

from __future__ import annotations

import contextlib
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.productivity import Reminder
from app.services import productivity as prod
from app.services import reminders as rem
from app.services.realtime import sync
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext


async def add(ctx: ToolContext, *, text: str = "", when: str = "", repeat: str | None = None) -> dict[str, Any]:
    """``text`` + ``when`` ("in 20 minutes"), or one sentence in ``text`` ("call mom tomorrow at 9am").

    The planner passes the user's whole message as ``text`` (plus its own guess for ``when``): the text is cleaned
    ("Remind me to call mom tomorrow at 9am" -> "call mom") and an explicit ``when`` wins over a time found in it."""
    text, when = (text or "").strip(), (when or "").strip()
    try:
        async with get_sessionmaker()() as db:
            zone = await rem.user_zone(db)
            await db.commit()
        clean, from_sentence = None, None
        with contextlib.suppress(rem.WhenError):  # the text may simply contain no time
            clean, from_sentence = rem.parse_reminder_sentence(text, tz=zone)
        parsed = None
        if when:
            try:
                parsed = rem.parse_when(when, tz=zone)
            except rem.WhenError:
                if from_sentence is None:
                    raise
        parsed = parsed or from_sentence
        if parsed is None:
            raise rem.WhenError("Say when, e.g. 'in 20 minutes', 'tomorrow at 9am' or 'every monday 8:00'.")
        final_text = clean or rem.clean_reminder_text(text) or text
        async with get_sessionmaker()() as db:
            r = await rem.create_reminder(db, text=final_text, at=parsed.at, repeat=repeat or parsed.repeat, tz=zone,
                                          source_chat_id=ctx.chat_id)
            await db.commit()
            data = rem.reminder_dict(r, zone)
    except rem.WhenError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - e.g. the reminders limit (409) - reported, not raised
        return {"ok": False, "error": getattr(exc, "detail", None) or str(exc)}
    await sync(ctx.user_id, "reminder", "create", data["id"], data)
    return {"ok": True, "reminder": data, "message": f"Reminder set: {data['text']} - {data['description']}",
            "artifacts": [{"type": "link", "url": "/reminders", "title": f"Reminder: {data['text'][:60]}"}]}


async def upcoming(ctx: ToolContext, hours: float = 24) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        data = await prod.upcoming(db, hours)
        text = await prod.upcoming_context(db, hours)
        await db.commit()
    return {"ok": True, **data, "summary": text or "Nothing due in that window."}


async def list_reminders(ctx: ToolContext, status: str = "upcoming", limit: int = 20) -> dict[str, Any]:
    from sqlalchemy import func, or_

    limit = max(1, min(int(limit), 100))
    async with get_sessionmaker()() as db:
        due = func.coalesce(Reminder.snoozed_until, Reminder.remind_at)
        stmt = select(Reminder)
        if status == "upcoming":
            stmt = stmt.where(Reminder.done.is_(False), or_(Reminder.delivered_at.is_(None),
                                                            Reminder.delivered_at < due))
        elif status == "done":
            stmt = stmt.where(Reminder.done.is_(True))
        rows = (await db.execute(stmt.order_by(due.asc()).limit(limit))).scalars().all()
        zone = await rem.user_zone(db)
        await db.commit()
    return {"ok": True, "items": [rem.reminder_dict(r, zone) for r in rows]}


async def snooze(ctx: ToolContext, reminder_id: int, minutes: int | None = None,
                 until: str | None = None) -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            r = await db.get(Reminder, int(reminder_id))
            if r is None:
                return {"ok": False, "error": f"reminder {reminder_id} not found"}
            zone = await rem.user_zone(db)
            await rem.snooze_reminder(db, r, minutes=minutes, until=until, tz=zone)
            await db.commit()
            data = rem.reminder_dict(r, zone)
    except rem.WhenError as exc:
        return {"ok": False, "error": str(exc)}
    await sync(ctx.user_id, "reminder", "update", data["id"], data)
    return {"ok": True, "reminder": data}


async def complete(ctx: ToolContext, reminder_id: int) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        r = await db.get(Reminder, int(reminder_id))
        if r is None:
            return {"ok": False, "error": f"reminder {reminder_id} not found"}
        await rem.complete_reminder(db, r)
        await db.commit()
        data = rem.reminder_dict(r, await rem.user_zone(db))
    await sync(ctx.user_id, "reminder", "update", data["id"], data)
    return {"ok": True, "reminder": data}


async def add_todo(ctx: ToolContext, *, title: str, due: str | None = None, priority: Any = 2) -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            todo = await prod.create_todo(db, title=title, due=due or None, priority=priority)
            await db.commit()
            data = prod.todo_dict(todo)
    except prod.ValidationError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - limit reached (409) etc. are reported
        return {"ok": False, "error": getattr(exc, "detail", None) or str(exc)}
    await sync(ctx.user_id, "todo", "create", data["id"], data)
    return {"ok": True, "todo": data, "artifacts": [{"type": "link", "url": "/todos", "title": f"To-do: {title[:60]}"}]}


async def complete_todo(ctx: ToolContext, todo_id: int) -> dict[str, Any]:
    from app.models.productivity import Todo

    async with get_sessionmaker()() as db:
        todo = await db.get(Todo, int(todo_id))
        if todo is None:
            return {"ok": False, "error": f"to-do {todo_id} not found"}
        await prod.update_todo(db, todo, done=True)
        await db.commit()
        data = prod.todo_dict(todo)
    await sync(ctx.user_id, "todo", "update", data["id"], data)
    return {"ok": True, "todo": data}


async def overview(ctx: ToolContext, hours: float = 72) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        todos, more = await prod.list_todos(db, done=False, limit=30)
        await db.commit()
    soon = await upcoming(ctx, hours)
    return {"ok": True, "todos": todos, "more_todos": more, "reminders": soon["reminders"], "summary": soon["summary"]}


@skill_handler("reminder-scheduler")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Manifest tasks: remind(text, when?) | todo(text, due?) | list() | complete(todo_id). Extra actions: upcoming
    (hours?), snooze(reminder_id, minutes?|until?), done(reminder_id). ``request`` = the user's whole message."""
    action = str(args.get("task") or args.get("action") or "remind").lower()
    request = str(args.get("request") or "")
    if action in ("remind", "add"):
        text, when = str(args.get("text") or ""), str(args.get("when") or "")
        if when:
            return await add(ctx, text=text or request, when=when, repeat=args.get("repeat"))
        for sentence in (text, request):  # "call mom tomorrow at 9" in text, or the whole request
            if sentence.strip():
                result = await add(ctx, text=sentence, repeat=args.get("repeat"))
                if result.get("ok"):
                    return result
        return {"ok": False, "error": "Say when, e.g. 'in 20 minutes', 'tomorrow at 9am' or 'every monday 8:00'."}
    if action == "todo":
        from app.skills.comms_tools import bare_title, split_due

        title, due = bare_title(str(args.get("text") or request)), args.get("due") or args.get("when")
        if not title:
            return {"ok": False, "error": "What should the to-do say?"}
        if not due:
            title, due = split_due(title)
        return await add_todo(ctx, title=title[:300], due=due, priority=args.get("priority", 2))
    if action == "list":
        return await overview(ctx, float(args.get("hours") or 72))
    if action == "complete":
        if args.get("todo_id"):
            return await complete_todo(ctx, int(args["todo_id"]))
        if args.get("reminder_id"):
            return await complete(ctx, int(args["reminder_id"]))
        return {"ok": False, "error": "Which to-do? (todo_id)"}
    if action == "upcoming":
        return await upcoming(ctx, float(args.get("hours") or 24))
    if action == "snooze":
        return await snooze(ctx, int(args.get("reminder_id") or 0), args.get("minutes"), args.get("until"))
    if action == "done":
        return await complete(ctx, int(args.get("reminder_id") or 0))
    if action == "reminders":
        return await list_reminders(ctx, str(args.get("status") or "upcoming"), int(args.get("limit") or 20))
    return {"ok": False, "error": f"unknown task '{action}'"}
