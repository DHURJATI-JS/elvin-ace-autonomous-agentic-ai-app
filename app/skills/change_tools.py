"""Tools that change something the user already has: a reminder, a to-do, a note, a contact, an e-mail draft ("make it
5 pm instead", "make it shorter").

The thing is named by its number (the planner knows the ones of this chat, app/services/follow_up.py) or by words of
its text. Exactly one must fit: when several do, nothing is changed and the answer says which ones there are, so that
the user picks. Nothing is deleted here: a stopped reminder and a finished to-do stay on their page, text is added to a
note, and replacing the whole text of a note asks first (``CALL_RULES``). Every result says what it was before.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import regex as re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.productivity import Contact, EmailMessage, Note, Reminder, Todo
from app.services import data_tables as names
from app.services import productivity as prod
from app.services import reminders as rem
from app.services.realtime import sync
from app.skills.comms_tools import todo_message
from app.skills.handlers import email_assistant
from app.skills.tools import CALL_RULES, FLOWS, PRIVATE, WRITE, Flow, ToolContext, tool

LOOK_AT = 3000  # newest rows compared with the words the user gave
_WHICH = {"type": ["integer", "string"], "maxLength": 300, "description": "its number, or words of its text"}
#: "57", "#57", "reminder 57", and as the planner's prompt names it: reminder 57 “call the dentist”
_NUMBER = re.compile(r"^\W*(?:reminder|to-?do|note|contact|task|(?:e-?mail\s+)?draft|e-?mail)?\s*(?:no\.?|number|#)?"
                     r"\s*(\d{1,12})"
                     r"(?:\W*|\s*[“\"'(].*)$", re.I | re.S)
_NONE = re.compile(r"^\W*(?:none|no(?:\s+(?:due\s+)?date)?|never|remove|clear|without(?:\s+a)?\s+date)\W*$", re.I)


class NotOne(ValueError):
    """No thing, or more than one, fits what the user said."""


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


async def one(db: AsyncSession, model: type, which: Any, kind: str, title: Callable[[Any], str],
               groups: Sequence[Any], *, chat_id: int | None = None) -> Any:
    """The one row that ``which`` means. ``groups``: where to look, in this order (open ones before finished ones)."""
    number = _NUMBER.match(str(which))
    if number is not None:
        row = await db.get(model, int(number.group(1)))
        if row is not None:
            return row
    words = " ".join(str(which or "").split()).strip(" “”\"'.")
    if not words:
        raise NotOne(f"Say which {kind}.")
    listed: list[str] = []
    for where in groups:
        rows = list((await db.execute(select(model).where(*where).order_by(model.id.desc()).limit(LOOK_AT))).scalars())
        found = [rows[i] for i in names.match_name(words, [title(r) for r in rows])]
        if len(found) > 1 and chat_id:  # the one made in this chat
            found = [r for r in found if getattr(r, "source_chat_id", None) == chat_id] or found
        if len(found) == 1:
            return found[0]
        if found:
            raise NotOne(f"Several {kind}s fit “{words[:80]}”: "
                         + "; ".join(f"{r.id} “{title(r)[:60]}”" for r in found[:6]) + ". Ask the user which one.")
        listed = listed or [f"{r.id} “{title(r)[:60]}”" for r in rows[:6]]
    raise NotOne(f"No {kind} fits “{words[:80]}”." + (f" The newest ones: {'; '.join(listed)}." if listed else ""))


def _failed(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "retryable": False, "error": getattr(exc, "detail", None) or str(exc)}


# =============================================================================== reminders
@tool("reminder.change", "Change a reminder that exists (never add a second one): reminder = its number or words of "
      "its text; when = the new time ('5 pm' keeps its day, 'friday' keeps its time, 'an hour later'); new_text = only "
      "to change what it says; repeat.",
      category="comms", params=_schema({
          "reminder": _WHICH, "when": {"type": "string", "maxLength": 300},
          "new_text": {"type": "string", "maxLength": 1000},
          "repeat": {"type": "string", "maxLength": 24}}, ["reminder"]))
async def reminder_change(ctx: ToolContext, reminder: Any, when: str = "", new_text: str = "",
                          repeat: str | None = None) -> dict[str, Any]:
    if not (when.strip() or new_text.strip() or repeat):
        return {"ok": False, "retryable": False, "error": "Say what to change: the time, the text or how it repeats."}
    try:
        async with get_sessionmaker()() as db:
            zone = await rem.user_zone(db)
            row = await one(db, Reminder, reminder, "reminder", lambda r: r.text,
                             [[Reminder.done.is_(False)], [Reminder.done.is_(True)]], chat_id=ctx.chat_id)
            before = rem.reminder_dict(row, zone)
            fields: dict[str, Any] = {"text": new_text.strip() or None, "repeat": repeat or None}
            if when.strip():
                new = rem.parse_change(when, rem.due_time(row) or row.remind_at, tz=zone)
                fields["at"] = new.at
                fields["repeat"] = repeat or (new.repeat if new.repeat != "none" else row.repeat)
            await rem.update_reminder(db, row, tz=zone, **fields)
            await db.commit()
            data = rem.reminder_dict(row, zone)
    except (rem.WhenError, NotOne) as exc:
        return _failed(exc)
    await sync(ctx.user_id, "reminder", "update", data["id"], data)
    return {"ok": True, "reminder": data, "before": {"text": before["text"], "when": before["description"]},
            "message": f"Changed the reminder “{data['text']}”: {data['description']} (before: "
                       + ("" if before["text"] == data["text"] else f"“{before['text']}”, ")
                       + f"{before['description']}).",
            "artifacts": [{"type": "link", "url": "/reminders", "title": f"Reminder: {data['text'][:60]}"}]}


@tool("reminder.stop", "Stop a reminder (cancel it, it is done): it does not ring any more and stays in the list under "
      "Done. reminder = its number or words of its text.", category="comms", params=_schema({"reminder": _WHICH},
                                                                                              ["reminder"]))
async def reminder_stop(ctx: ToolContext, reminder: Any) -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            row = await one(db, Reminder, reminder, "reminder", lambda r: r.text, [[Reminder.done.is_(False)]],
                             chat_id=ctx.chat_id)
            await rem.complete_reminder(db, row)
            await db.commit()
            data = rem.reminder_dict(row, await rem.user_zone(db))
    except NotOne as exc:
        return _failed(exc)
    await sync(ctx.user_id, "reminder", "update", data["id"], data)
    return {"ok": True, "reminder": data,
            "message": f"The reminder “{data['text']}” does not ring any more. It stays in Reminders under Done, "
                       "where it can be deleted or set again.",
            "artifacts": [{"type": "link", "url": "/reminders", "title": "Reminders"}]}


# =============================================================================== to-dos
@tool("todo.change", "Change a to-do that exists: todo = its number or words of it; title, due ('friday'; 'none' takes "
      "the date away), priority (1 high, 2 normal, 3 low), notes.", category="comms", params=_schema({
          "todo": _WHICH, "title": {"type": "string", "maxLength": prod.TODO_TITLE_MAX},
          "due": {"type": "string", "maxLength": 200}, "priority": {"type": ["integer", "string"]},
          "notes": {"type": "string", "maxLength": prod.TODO_NOTES_MAX}}, ["todo"]))
async def todo_change(ctx: ToolContext, todo: Any, title: str | None = None, due: str | None = None,
                      priority: Any = None, notes: str | None = None) -> dict[str, Any]:
    if not any(v not in (None, "") for v in (title, due, priority, notes)):
        return {"ok": False, "retryable": False,
                "error": "Say what to change: the text, the date, the priority or the notes."}
    try:
        async with get_sessionmaker()() as db:
            zone = await rem.user_zone(db)
            row = await one(db, Todo, todo, "to-do", lambda t: t.title,
                             [[Todo.done.is_(False)], [Todo.done.is_(True)]])
            before = prod.todo_dict(row)
            new_due: datetime | str | None = due or None
            no_date = bool(due and _NONE.match(due))
            if due and not no_date and row.due_at is not None:
                try:
                    new_due = rem.parse_change(due, row.due_at, tz=zone).at.isoformat()
                except rem.WhenError:
                    new_due = due  # a plain date in another form: parse_due says what is wrong with it
            await prod.update_todo(db, row, title=title or None, due=None if no_date else new_due, clear_due=no_date,
                                   priority=priority if priority not in (None, "") else None, notes=notes or None,
                                   tz=zone)
            await db.commit()
            data = prod.todo_dict(row)
    except (prod.ValidationError, rem.WhenError, NotOne) as exc:
        return _failed(exc)
    await sync(ctx.user_id, "todo", "update", data["id"], data)
    return {"ok": True, "todo": data, "before": {k: before.get(k) for k in ("title", "due_at", "priority")},
            "message": await todo_message("Changed the to-do", data, zone),
            "artifacts": [{"type": "link", "url": "/todos", "title": f"To-do: {data['title'][:60]}"}]}


# =============================================================================== notes
@tool("notes.change", "Change a note that exists: note = its number or words of its title; add = text to put at its "
      "end; title; tags; body = a new text INSTEAD of the old one (asks the user first).", category="comms",
      params=_schema({
          "note": _WHICH, "add": {"type": "string", "maxLength": prod.NOTE_BODY_MAX},
          "title": {"type": "string", "maxLength": prod.NOTE_TITLE_MAX},
          "tags": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 20},
          "body": {"type": "string", "maxLength": prod.NOTE_BODY_MAX}}, ["note"]))
async def notes_change(ctx: ToolContext, note: Any, add: str | None = None, title: str | None = None,
                       tags: list[str] | None = None, body: str | None = None) -> dict[str, Any]:
    if not any((add, title, tags, body)):
        return {"ok": False, "retryable": False, "error": "Say what to change: text to add, the title or the tags."}
    try:
        async with get_sessionmaker()() as db:
            row = await one(db, Note, note, "note", lambda n: n.title, [[]])
            old_title = row.title
            text = body if body else row.body or ""
            if add:
                text = f"{text.rstrip()}\n{add.strip()}" if text.strip() else add.strip()
            await prod.update_note(db, row, title=title or None, tags=tags, body=text if add or body else None)
            await db.commit()
            data = prod.note_dict(row, full=False)
    except (prod.ValidationError, NotOne) as exc:
        return _failed(exc)
    await sync(ctx.user_id, "note", "update", data["id"], data)
    return {"ok": True, "note": data, "before": {"title": old_title}, "message": f"Changed the note “{data['title']}”.",
            "artifacts": [{"type": "link", "url": f"/notes?id={data['id']}", "title": f"Note: {data['title'][:60]}"}]}


def _note_rule(args: dict[str, Any]) -> str | None:
    return "it replaces the whole text of the note; the old text is gone then" if str(args.get("body") or "").strip() \
        else None


# =============================================================================== contacts
@tool("contacts.change", "Change a contact that exists: contact = its number or name; name, email, phone, notes.",
      category="comms", params=_schema({
          "contact": _WHICH, "name": {"type": "string", "maxLength": 300},
          "email": {"type": "string", "maxLength": 300}, "phone": {"type": "string", "maxLength": 60},
          "notes": {"type": "string", "maxLength": 5000}}, ["contact"]))
async def contacts_change(ctx: ToolContext, contact: Any, name: str | None = None, email: str | None = None,
                          phone: str | None = None, notes: str | None = None) -> dict[str, Any]:
    fields = {k: v for k, v in (("name", name), ("email", email), ("phone", phone), ("notes", notes)) if v}
    if not fields:
        return {"ok": False, "retryable": False, "error": "Say what to change: the name, e-mail, phone or notes."}
    try:
        async with get_sessionmaker()() as db:
            row = await one(db, Contact, contact, "contact", lambda c: c.name, [[]])
            before = {k: getattr(row, k) for k in fields}
            await prod.update_contact(db, row, **fields)
            await db.commit()
            data = prod.contact_dict(row)
    except (prod.ValidationError, NotOne) as exc:
        return _failed(exc)
    await sync(ctx.user_id, "contact", "update", data["id"], data)
    return {"ok": True, "contact": data, "before": before, "message": f"Changed the contact “{data['name']}”.",
            "artifacts": [{"type": "link", "url": "/contacts", "title": f"Contact: {data['name'][:60]}"}]}


# =============================================================================== e-mail drafts
@tool("email.change", "Change an e-mail draft that exists (never write a second one): draft = its number or words of "
      "its subject; instruction = how the text changes ('shorter', 'more formal', 'add that I am free on Monday'); "
      "to = who gets it; subject. Nothing is sent.", category="comms", params=_schema({
          "draft": _WHICH, "instruction": {"type": "string", "maxLength": 1000},
          "to": {"type": "string", "maxLength": 2000}, "subject": {"type": "string", "maxLength": 300}}, ["draft"]))
async def email_change(ctx: ToolContext, draft: Any, instruction: str = "", to: str = "",
                       subject: str = "") -> dict[str, Any]:
    try:
        async with get_sessionmaker()() as db:
            row = await one(db, EmailMessage, draft, "draft", lambda m: m.subject or "",
                             [[EmailMessage.folder.in_(("drafts", "outbox"))]])
            draft_id = row.id
            await db.commit()
    except NotOne as exc:
        return _failed(exc)
    return await email_assistant.change(ctx, draft_id, to=to, subject=subject, instruction=instruction,
                                        effort=ctx.effort if ctx.effort in ("low", "medium") else "low")


CALL_RULES.setdefault("notes.change", (_note_rule, "replacing the whole text"))
FLOWS.setdefault("email.change", Flow(PRIVATE, WRITE))  # the whole text of the draft comes back
for _name in ("reminder.change", "reminder.stop", "todo.change", "notes.change", "contacts.change"):
    FLOWS.setdefault(_name, Flow(None, WRITE))
