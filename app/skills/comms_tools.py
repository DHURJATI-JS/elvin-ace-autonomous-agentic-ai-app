"""Comms tools (docs/TOOLS.md "comms" row): notes, to-dos, reminders, contacts, e-mail, message guard, social media.

Tools that send or block ([A]) create the approval themselves (full preview in the dialog on every device) and
report ``awaiting_approval`` - they never claim a message was sent or a sender blocked before that happened.
Inside a job they wait a little for the user's decision and report the real outcome.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import regex as re

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.productivity import Todo
from app.services import guard
from app.services import productivity as prod
from app.services import reminders as rem
from app.services.realtime import sync
from app.skills.handlers import email_assistant, reminder_scheduler, social_guard
from app.skills.tools import ToolContext, tool, user_text

APPROVAL_WAIT_S = 120
_PLATFORM = {"enum": ["whatsapp", "telegram"]}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


async def _await_outcome(approval_id: int, ctx: ToolContext) -> dict[str, Any] | None:
    """Optionally wait (bounded) for the user's decision and the executor's result.

    The planner shows its own approval card and finishes the turn without waiting, and the approval executes on its
    own when approved - so by default tools return ``awaiting_approval`` at once. A caller that really wants the
    outcome sets ``ctx.extra["wait_for_approval"] = <seconds>`` (only inside a job)."""
    timeout = float(ctx.extra.get("wait_for_approval") or 0)
    if not ctx.job_id or timeout <= 0:
        return None
    timeout = min(timeout, APPROVAL_WAIT_S)
    await ctx.say("Waiting for your decision in the approval dialog")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    status, result = "pending", None
    while loop.time() < deadline:
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, approval_id)
            status, result = (appr.status, appr.result) if appr else ("missing", None)
            await db.commit()
        if status in ("executed", "failed", "declined", "expired", "missing"):
            break
        await asyncio.sleep(2)
    return {"status": status, "result": result}


def _merge_outcome(base: dict[str, Any], outcome: dict[str, Any] | None, *, done_key: str) -> dict[str, Any]:
    if outcome is None:
        return base
    status, result = outcome["status"], outcome.get("result") or {}
    out = {**base, "approval_status": status}
    if status == "executed":
        out.update({k: v for k, v in result.items() if k != "ok"})
        out["ok"] = bool(result.get("ok", True))
        out["status"] = "done" if result.get(done_key, result.get("ok")) else "approved"
    elif status == "failed":
        out.update({"ok": False, "status": "failed", "error": result.get("error") or "the action failed"})
    elif status in ("declined", "expired", "missing"):
        out.update({"ok": False, "status": status, done_key: False,
                    "error": f"The user {'declined' if status == 'declined' else 'did not approve'} it - nothing "
                             "was done."})
    else:
        out["message"] = "Still waiting for the user's approval; it runs as soon as it is approved."
    return out


# =============================================================================== notes
@tool("notes.add", "Save a note in the user's notes (title + body, optional tags).", category="comms",
      params=_schema({"title": {"type": "string", "maxLength": prod.NOTE_TITLE_MAX},
                      "body": {"type": "string", "maxLength": prod.NOTE_BODY_MAX},
                      "tags": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 20}},
                     ["title", "body"]))
async def notes_add(ctx: ToolContext, title: str, body: str, tags: list[str] | None = None) -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            note = await prod.create_note(db, title=title, body=body, tags=tags)
            await db.commit()
            data = prod.note_dict(note, full=False)
    except prod.ValidationError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - limit reached (409) etc. are reported, not raised
        return {"ok": False, "error": getattr(exc, "detail", None) or str(exc)}
    await sync(ctx.user_id, "note", "create", data["id"], data)
    return {"ok": True, "note": data, "artifacts": [{"type": "link", "url": f"/notes?id={data['id']}",
                                                     "title": f"Note: {data['title'][:60]}"}]}


@tool("notes.search", "Semantic + keyword search over the user's notes; without query: the newest ones.",
      category="comms",
      params=_schema({"query": {"type": "string", "maxLength": 500},
                      "k": {"type": "integer", "minimum": 1, "maximum": 20}}, []))
async def notes_search(ctx: ToolContext, query: str = "", k: int = 6) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        hits = await prod.search_notes(db, query, k=k) if query.strip() else await prod.newest_notes(db, max(k, 10))
        items = [{**prod.note_dict(n, full=False, score=s), "excerpt": (n.body or "")[:600]} for n, s in hits]
        await db.commit()
    return {"ok": True, "count": len(items), "items": items, "note": "Note text is the user's own data."}


# =============================================================================== to-dos
#: "renew the passport by next Friday": the model often leaves the date in the title
_DUE_TAIL = re.compile(r"[\s,]+(?:by|until|till|before|due(?:\s+(?:on|by|at))?|on|at|for)\s+(?P<when>[^,;()]{3,40})$|"
                       r"[\s,]+(?P<plain>(?:today|tonight|tomorrow|next\s+\w+|this\s+\w+)(?:\s+at\s+\S+(?:\s*[ap]m)?)?)$",
                       re.I)


async def todo_message(done: str, todo: dict[str, Any], zone: Any = None) -> str:
    """What happened to a to-do, as the answer should say it: with the right text and the date in words. From the plain
    record the model named another to-do, and told a due date of Friday as "tomorrow" (live, 2026-12-20)."""
    due = prod.aware(datetime.fromisoformat(todo["due_at"])) if todo.get("due_at") else None
    if due is None:
        return f"{done} “{todo['title']}”" + (" (no due date)." if done.startswith("Added") else ".")
    if zone is None:
        async with get_sessionmaker()() as db:
            zone = await rem.user_zone(db)
            await db.commit()
    return f"{done} “{todo['title']}”, due {rem.describe(due, 'none', zone)}."


def _bare(text: str) -> str:
    return re.sub(r"\b(?:the|of|on|at)\b|\W+", "", text.lower())


_WRAP = re.compile(
    r"^\W*(?:please\s+)?(?:(?:can|could)\s+you\s+)?(?:add|put|write|note|create|make)\s+(?:me\s+)?(?P<what>.+?)\s+"
    r"(?:to|on|onto|in|into)\s+(?:my|the|our)\s+(?:\w+\s+)?(?:to-?do(?:\s*-?\s*list|s)?|task\s*list|list|tasks)\W*$",
    re.I)
_TODO_FOR = re.compile(
    r"^\W*(?:please\s+)?(?:add|create|make|new)\s+(?:an?\s+|another\s+|one\s+)?(?:new\s+)?(?:to-?do|task)(?:\s+item)?"
    r"\s*(?:to\b|that\s+says|saying|for|:)?\s*(?P<what>.{2,})$", re.I)


def bare_title(title: str) -> str:
    """"Add milk to my to-do list" -> "milk": the to-do is the thing, not the request (live, 2026-12-20)."""
    text = " ".join(title.split())
    m = _WRAP.match(text) or _TODO_FOR.match(text)
    return m.group("what").strip(" .,:;“”\"'") or text if m else text


def split_due(title: str) -> tuple[str, str | None]:
    """"Renew the passport by next Friday" -> ("Renew the passport", "next Friday"); no date at the end: unchanged."""
    m = _DUE_TAIL.search(title.rstrip(" .!"))
    when = (m.group("when") or m.group("plain") or "").strip() if m else ""
    if not when or len(title[: m.start()].split()) < 1:
        return title, None
    try:
        found = rem.parse_when(when)
    except rem.WhenError:
        return title, None
    # the whole rest must be the time: "before the 5 pm meeting" or "for 3 people" is part of the task
    if found.repeat != "none" or _bare(when) != _bare(" ".join(found.matched)):
        return title, None
    return title[: m.start()].rstrip(" ,"), when


@tool("todo.add", "Add a to-do. title: the user's own words for the task (do not shorten or reword); due: only when "
      "the user names a date or time ('friday 5pm', 'tomorrow') - natural language or ISO, else leave it out; "
      "priority 1 high, 2 normal, 3 low.", category="comms",
      params=_schema({"title": {"type": "string", "minLength": 1, "maxLength": prod.TODO_TITLE_MAX},
                      "due": {"type": "string", "maxLength": 200},
                      "priority": {"type": ["integer", "string"]},
                      "notes": {"type": "string", "maxLength": prod.TODO_NOTES_MAX}}, ["title"]))
async def todo_add(ctx: ToolContext, title: str, due: str | None = None, priority: Any = 2,
                   notes: str | None = None) -> dict[str, Any]:
    title = bare_title(title)
    if not due:
        title, due = split_due(title)
    try:
        async with get_sessionmaker()() as db:
            todo = await prod.create_todo(db, title=title, notes=notes, priority=priority, due=due)
            await db.commit()
            data = prod.todo_dict(todo)
    except prod.ValidationError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - limit reached (409) etc.
        return {"ok": False, "error": getattr(exc, "detail", None) or str(exc)}
    await sync(ctx.user_id, "todo", "create", data["id"], data)
    return {"ok": True, "message": await todo_message("Added the to-do", data), "todo": data,
            "artifacts": [{"type": "link", "url": "/todos", "title": f"To-do: {title[:60]}"}]}


@tool("todo.list", "List to-dos: open ones by default (done=true for completed); due filter today|overdue|week.",
      category="comms",
      params=_schema({"done": {"type": "boolean"}, "due": {"enum": ["", "today", "overdue", "week", "none"]},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, []))
async def todo_list(ctx: ToolContext, done: bool = False, due: str = "", limit: int = 30) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        items, more = await prod.list_todos(db, done=done, due=due, limit=limit)
        await db.commit()
    return {"ok": True, "items": items, "more": more}


@tool("todo.complete", "Mark a to-do as done: todo_id, or todo = words of its text.", category="comms",
      params=_schema({"todo_id": {"type": "integer", "minimum": 1},
                      "todo": {"type": ["integer", "string"], "maxLength": 300}}, []))
async def todo_complete(ctx: ToolContext, todo_id: int | None = None, todo: Any = None) -> dict[str, Any]:
    from app.skills.change_tools import NotOne, one

    async with get_sessionmaker()() as db:
        try:
            todo = await one(db, Todo, todo if todo_id is None else todo_id, "to-do", lambda t: t.title,
                             [[Todo.done.is_(False)]])
        except NotOne as exc:
            return {"ok": False, "retryable": False, "error": str(exc)}
        todo_id = todo.id
        await prod.update_todo(db, todo, done=True)
        await db.commit()
        data = prod.todo_dict(todo)
    await sync(ctx.user_id, "todo", "update", todo_id, data)
    return {"ok": True, "message": f"Marked the to-do “{data['title']}” as done.", "todo": data}


# =============================================================================== reminders
@tool("reminder.add", "Set a reminder delivered as a notification on every device. when: 'in 20 minutes', "
      "'tomorrow at 9am', 'next friday 14:00', 'every monday 8:00' (or put the whole sentence in text).",
      category="comms",
      params=_schema({"text": {"type": "string", "minLength": 1, "maxLength": 1300},
                      "when": {"type": "string", "maxLength": 300},
                      "repeat": {"type": "string", "maxLength": 24}}, ["text"]))
async def reminder_add(ctx: ToolContext, text: str, when: str = "", repeat: str | None = None) -> dict[str, Any]:
    return await reminder_scheduler.add(ctx, text=text, when=when, repeat=repeat)


@tool("reminder.upcoming", "Reminders and to-dos due within the next hours (cross-reference before planning).",
      category="comms", params=_schema({"hours": {"type": "number", "minimum": 0, "maximum": 744}}, []))
async def reminder_upcoming(ctx: ToolContext, hours: float = 24) -> dict[str, Any]:
    return await reminder_scheduler.upcoming(ctx, hours)


# =============================================================================== contacts
#: A person's name as a query: one to four capitalised words ("Sam", "Soaktest Nobody", "Mary-Ann O'Neil")
_PERSON = re.compile(r"(?:\p{Lu}[\p{L}'’.-]*)(?:\s+\p{Lu}[\p{L}'’.-]*){0,3}")


@tool("contacts.find", "Find contacts by name, e-mail, phone, tag or handle; without query: all of them by name.",
      category="comms",
      params=_schema({"query": {"type": "string", "maxLength": 200},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, []))
async def contacts_find(ctx: ToolContext, query: str = "", limit: int = 8) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        rows = await prod.find_contacts(db, query, limit=limit) if query.strip() else \
            await prod.contacts_by_name(db, max(limit, 20))
        items = [prod.contact_dict(c) for c in rows]
        await db.commit()
    for c in items:
        c.pop("notes", None)
    if _PERSON.fullmatch(query.strip()) and items:
        # "What is Soaktest Nobody's phone number?" was answered with Soaktest Riley's (training, 2026-12-22): a name
        # asks for that person; contacts that only share a word or a note are somebody else
        words = [w.lower() for w in re.findall(r"[^\W\d_]+", query)]

        def same_name(c: dict[str, Any]) -> bool:  # "Sam" may be the start of "Samantha"; "Sam Nobody" is exact
            own = [w.lower() for w in re.findall(r"[^\W\d_]+", str(c.get("name") or ""))]
            if len(words) == 1:
                return any(w.startswith(words[0]) for w in own)
            return all(w in own for w in words)

        named = [c for c in items if same_name(c)]
        if not named:
            others = ", ".join(str(c.get("name")) for c in items[:5])
            return {"ok": True, "count": 0, "items": [], "other_people": [c.get("name") for c in items[:5]],
                    "message": f"No contact is named “{query.strip()}”. These are other people, not that person: "
                               f"{others}."}
        items = named
    return {"ok": True, "count": len(items), "items": items}


@tool("contacts.add", "Add a contact (name, optional e-mail and phone).", category="comms",
      params=_schema({"name": {"type": "string", "minLength": 1, "maxLength": 300},
                      "email": {"type": "string", "maxLength": 300}, "phone": {"type": "string", "maxLength": 60},
                      "notes": {"type": "string", "maxLength": 5000}}, ["name"]))
async def contacts_add(ctx: ToolContext, name: str, email: str | None = None, phone: str | None = None,
                       notes: str | None = None) -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            contact = await prod.create_contact(db, name=name, email=email, phone=phone, notes=notes)
            await db.commit()
            data = prod.contact_dict(contact)
    except prod.ValidationError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - limit reached (409) etc.
        return {"ok": False, "error": getattr(exc, "detail", None) or str(exc)}
    await sync(ctx.user_id, "contact", "create", data["id"], data)
    return {"ok": True, "contact": data}


# =============================================================================== e-mail
@tool("email.draft", "Write an e-mail draft with the AI (tone: friendly, formal, concise, warm, apologetic, "
      "assertive, enthusiastic, neutral). to = the name or address the user gave; leave it out when they named nobody, "
      "the e-mail is written anyway. Nothing is sent - use email.send(draft_id) afterwards.", category="comms",
      params=_schema({"to": {"type": "string", "maxLength": 2000}, "subject": {"type": "string", "maxLength": 300},
                      "intent": {"type": "string", "minLength": 3, "maxLength": 2000},
                      "tone": {"type": "string", "maxLength": 20},
                      "reply_to_id": {"type": "integer", "minimum": 1}}, ["intent"]))
async def email_draft(ctx: ToolContext, intent: str, to: str = "", subject: str = "", tone: str = "friendly",
                      reply_to_id: int | None = None) -> dict[str, Any]:
    return await email_assistant.draft(ctx, to=to, subject=subject, intent=intent, tone=tone, reply_to_id=reply_to_id,
                                       effort=ctx.effort if ctx.effort in ("low", "medium") else "low")


@tool("email.send", "Send a draft e-mail. ALWAYS asks the user first: an approval dialog with the full e-mail; "
      "sent only after approval (hourly limit applies). to = who gets it, when the user names them now.",
      category="comms", risk="medium",
      params=_schema({"draft_id": {"type": "integer", "minimum": 1}, "to": {"type": "string", "maxLength": 2000}},
                     ["draft_id"]))
async def email_send(ctx: ToolContext, draft_id: int, to: str = "") -> dict[str, Any]:
    base = await email_assistant.send(ctx, draft_id, to)
    if not base.get("ok"):
        return base
    return _merge_outcome(base, await _await_outcome(base["approval_id"], ctx), done_key="sent")


@tool("email.triage", "What needs attention in the inbox: unread, urgent, important and risky e-mail (hidden ones "
      "stay hidden).", category="comms",
      params=_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, []))
async def email_triage(ctx: ToolContext, limit: int = 20) -> dict[str, Any]:
    return await email_assistant.triage(ctx, limit)


@tool("guard.scan_inbox", "Check for new mail and re-run the guard (scam / phishing / manipulation / spam / "
      "promotion detection, wellbeing quarantine) over recent e-mail.", category="comms",
      params=_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []))
async def guard_scan_inbox(ctx: ToolContext, limit: int = 50) -> dict[str, Any]:
    return await email_assistant.scan_inbox(ctx, limit)


@tool("guard.block_sender", "Block one known address (e-mail, domain, phone number, whatsapp, telegram, "
      "instagram, x...). ALWAYS asks the user in an approval dialog; platform=true also presses the site's own "
      "Block.", category="comms",
      risk="medium",
      params=_schema({"channel": {"enum": list(guard.CHANNELS)},
                      "address": {"type": "string", "minLength": 1, "maxLength": 320},
                      "reason": {"type": "string", "maxLength": 300}, "platform": {"type": "boolean"}},
                     ["channel", "address", "reason"]))
async def guard_block_sender(ctx: ToolContext, channel: str, address: str, reason: str,
                             platform: bool = True) -> dict[str, Any]:
    try:
        appr = await guard.request_block([{"channel": channel, "address": address, "reason": reason,
                                           "platform": platform and channel in guard.SITE_PLATFORMS}],
                                         reason=reason, chat_id=ctx.chat_id, skill=ctx.skill or "social-guard",
                                         request=user_text(ctx))
    except guard.GuardError as exc:
        return {"ok": False, "error": str(exc)}
    base = {"ok": True, "blocked": False, "status": "awaiting_approval", "approval_id": appr.id,
            "message": "Waiting for the user's approval - nothing is blocked yet."}
    return _merge_outcome(base, await _await_outcome(appr.id, ctx), done_key="blocked")


@tool("guard.teach", "Teach the guard a NEW scam/manipulation/phishing/spam technique the user described (stored as "
      "pending until the user confirms it).", category="comms",
      params=_schema({"domain": {"enum": ["scam", "manipulation", "phishing", "spam", "lying"]},
                      "description": {"type": "string", "minLength": 10, "maxLength": 4000},
                      "title": {"type": "string", "maxLength": 200},
                      "examples": {"type": "array", "items": {"type": "string", "maxLength": 300}, "maxItems": 10}},
                     ["domain", "description"]))
async def guard_teach(ctx: ToolContext, domain: str, description: str, title: str | None = None,
                      examples: list[str] | None = None) -> dict[str, Any]:
    try:
        return await guard.teach(domain=domain, description=description, title=title, examples=examples, ctx=ctx)
    except guard.GuardError as exc:
        return {"ok": False, "error": str(exc)}


# =============================================================================== social media
@tool("social.scan", "Read recent WhatsApp/Telegram chats in the built-in browser (user logs in himself via QR), "
      "classify them (ads from individuals, spam, scams, manipulation) and hide harmful ones for the user's wellbeing.",
      category="comms",
      params=_schema({"platform": _PLATFORM, "device": {"type": ["string", "integer"]}}, ["platform"]))
async def social_scan(ctx: ToolContext, platform: str, device: Any = None) -> dict[str, Any]:
    return await social_guard.scan(platform, ctx=ctx, device=str(device) if device else None)


@tool("social.send", "Send a WhatsApp/Telegram message. ALWAYS asks the user first (approval dialog with the text); "
      "daily limit applies; delivery is verified on the page.", category="comms", risk="medium",
      params=_schema({"platform": _PLATFORM, "contact": {"type": "string", "minLength": 1, "maxLength": 200},
                      "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                      "device": {"type": ["string", "integer"]}}, ["platform", "contact", "text"]))
async def social_send(ctx: ToolContext, platform: str, contact: str, text: str, device: Any = None) -> dict[str, Any]:
    base = await social_guard.request_send(platform, contact, text, ctx=ctx, device=str(device) if device else None)
    if not base.get("ok"):
        return base
    return _merge_outcome(base, await _await_outcome(base["approval_id"], ctx), done_key="sent")

