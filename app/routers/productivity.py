"""Life: notes, to-dos, reminders and contacts - pages and JSON APIs (paginated, live-synced across devices)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select

from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.productivity import Contact, Note, Reminder, Todo
from app.services import productivity as prod
from app.services import reminders as rem
from app.services.realtime import sync

router = APIRouter(tags=["productivity"])
ROUTER_ORDER = 60
NAV = [
    {"label": "Notes", "href": "/notes", "icon": "note", "order": 10, "group": "Life"},
    {"label": "To-dos", "href": "/todos", "icon": "checklist", "order": 20, "group": "Life"},
    {"label": "Reminders", "href": "/reminders", "icon": "clock", "order": 30, "group": "Life"},
    {"label": "Contacts", "href": "/contacts", "icon": "users", "order": 40, "group": "Life"},
]


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


async def _tz(db: Any, tz: str | None) -> Any:
    """Remember the browser's timezone (it drives 'tomorrow at 9' and repeat rules) and return the zone."""
    if tz:
        zone = await rem.set_user_timezone(db, tz)
        if zone is not None:
            return zone
    return await rem.user_zone(db)


# =============================================================================== pages
def _page(template: str, title: str, extra: dict[str, Any] | None = None) -> Response:
    return render(template, {"title": title, "limits": LIMITS, **(extra or {})})


@router.get("/notes", response_class=HTMLResponse, name="notes_page")
async def notes_page(user: CurrentUser) -> Response:
    return _page("productivity/notes.html", "Notes", {"limit_total": LIMITS["notes_total"]})


@router.get("/todos", response_class=HTMLResponse, name="todos_page")
async def todos_page(user: CurrentUser) -> Response:
    return _page("productivity/todos.html", "To-dos", {"limit_total": LIMITS["todos_total"]})


@router.get("/reminders", response_class=HTMLResponse, name="reminders_page")
async def reminders_page(user: CurrentUser) -> Response:
    return _page("productivity/reminders.html", "Reminders", {"limit_total": LIMITS["reminders_total"]})


@router.get("/contacts", response_class=HTMLResponse, name="contacts_page")
async def contacts_page(user: CurrentUser) -> Response:
    return _page("productivity/contacts.html", "Contacts", {"limit_total": LIMITS["contacts_total"],
                                                             "handle_keys": prod.CONTACT_HANDLE_KEYS})


# =============================================================================== notes
class NoteBody(BaseModel):
    title: str = Field(default="", max_length=prod.NOTE_TITLE_MAX)
    body: str = Field(default="", max_length=prod.NOTE_BODY_MAX)
    tags: list[str] | str | None = None
    pinned: bool = False
    project_id: int | None = None


class NotePatch(BaseModel):
    title: str | None = Field(default=None, max_length=prod.NOTE_TITLE_MAX)
    body: str | None = Field(default=None, max_length=prod.NOTE_BODY_MAX)
    tags: list[str] | str | None = None
    pinned: bool | None = None
    project_id: int | None = None
    set_project: bool = False


@router.get("/api/notes")
async def api_notes(user: CurrentUser, db: DbSession, q: str = "", tag: str = "", pinned: bool | None = None,
                    project_id: int | None = None, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    items, more = await prod.list_notes(db, q=q[:500], tag=tag[:40], pinned=pinned, project_id=project_id,
                                        offset=off, limit=lim)
    total = (await db.execute(select(func.count()).select_from(Note))).scalar_one()
    return page(items, off, lim, more, total=int(total))


@router.post("/api/notes")
async def api_create_note(body: NoteBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        note = await prod.create_note(db, title=body.title, body=body.body, tags=body.tags, pinned=body.pinned,
                                      project_id=body.project_id)
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = prod.note_dict(note)
    await sync(user.id, "note", "create", note.id, prod.note_dict(note, full=False))
    return data


@router.get("/api/notes/{note_id}")
async def api_get_note(note_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    note = await db.get(Note, note_id)
    if note is None:
        raise HTTPException(404, "note not found")
    return prod.note_dict(note)


@router.patch("/api/notes/{note_id}")
async def api_patch_note(note_id: int, body: NotePatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    note = await db.get(Note, note_id)
    if note is None:
        raise HTTPException(404, "note not found")
    try:
        await prod.update_note(db, note, title=body.title, body=body.body, tags=body.tags, pinned=body.pinned,
                               project_id=body.project_id, set_project=body.set_project)
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    await sync(user.id, "note", "update", note.id, prod.note_dict(note, full=False))
    return prod.note_dict(note)


@router.delete("/api/notes/{note_id}")
async def api_delete_note(note_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Called only after the user confirmed the UI dialog."""
    note = await db.get(Note, note_id)
    if note is None:
        raise HTTPException(404, "note not found")
    await db.delete(note)
    await db.commit()
    await sync(user.id, "note", "delete", note_id)
    return {"ok": True}


# =============================================================================== to-dos
class TodoBody(BaseModel):
    title: str = Field(min_length=1, max_length=prod.TODO_TITLE_MAX)
    notes: str | None = Field(default=None, max_length=prod.TODO_NOTES_MAX)
    priority: int | str | None = 2
    due: str | None = Field(default=None, max_length=200)
    project_id: int | None = None
    tz: str | None = Field(default=None, max_length=64)


class TodoPatch(BaseModel):
    title: str | None = Field(default=None, max_length=prod.TODO_TITLE_MAX)
    notes: str | None = Field(default=None, max_length=prod.TODO_NOTES_MAX)
    priority: int | str | None = None
    due: str | None = Field(default=None, max_length=200)
    clear_due: bool = False
    done: bool | None = None
    sort_order: int | None = None
    tz: str | None = Field(default=None, max_length=64)


class Reorder(BaseModel):
    ids: list[int] = Field(max_length=1000)


@router.get("/api/todos")
async def api_todos(user: CurrentUser, db: DbSession, done: str = "false", due: str = "", q: str = "",
                    priority: int | None = None, project_id: int | None = None, offset: int = 0,
                    limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    done_v = None if done == "all" else done.lower() in ("1", "true", "yes")
    if due not in ("", "today", "overdue", "week", "none"):
        raise HTTPException(400, "due must be today, overdue, week or none")
    items, more = await prod.list_todos(db, done=done_v, due=due, q=q[:200], priority=priority,
                                        project_id=project_id, offset=off, limit=lim)
    open_count = (await db.execute(select(func.count()).select_from(Todo).where(Todo.done.is_(False)))).scalar_one()
    body = page(items, off, lim, more)
    body["open"] = int(open_count)
    return body


@router.post("/api/todos")
async def api_create_todo(body: TodoBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    zone = await _tz(db, body.tz)
    try:
        todo = await prod.create_todo(db, title=body.title, notes=body.notes, priority=body.priority, due=body.due,
                                      project_id=body.project_id, tz=zone)
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = prod.todo_dict(todo)
    await sync(user.id, "todo", "create", todo.id, data)
    return data


@router.patch("/api/todos/{todo_id}")
async def api_patch_todo(todo_id: int, body: TodoPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    todo = await db.get(Todo, todo_id)
    if todo is None:
        raise HTTPException(404, "to-do not found")
    zone = await _tz(db, body.tz)
    try:
        await prod.update_todo(db, todo, title=body.title, notes=body.notes, priority=body.priority, due=body.due,
                               clear_due=body.clear_due, done=body.done, sort_order=body.sort_order, tz=zone)
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = prod.todo_dict(todo)
    await sync(user.id, "todo", "update", todo.id, data)
    return data


@router.post("/api/todos/reorder")
async def api_reorder_todos(body: Reorder, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    rows = {t.id: t for t in (await db.execute(select(Todo).where(Todo.id.in_(body.ids)))).scalars()}
    for position, tid in enumerate(body.ids):
        if tid in rows:
            rows[tid].sort_order = position
    await db.commit()
    await sync(user.id, "todo", "reorder", None, {"ids": body.ids})
    return {"ok": True}


@router.delete("/api/todos/{todo_id}")
async def api_delete_todo(todo_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    todo = await db.get(Todo, todo_id)
    if todo is None:
        raise HTTPException(404, "to-do not found")
    await db.delete(todo)
    await db.commit()
    await sync(user.id, "todo", "delete", todo_id)
    return {"ok": True}


@router.post("/api/todos/clear-done")
async def api_clear_done_todos(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Delete every completed to-do (the UI asks for confirmation first)."""
    res = await db.execute(delete(Todo).where(Todo.done.is_(True)))
    await db.commit()
    await sync(user.id, "todo", "bulk", None, {"deleted": res.rowcount or 0})
    return {"ok": True, "deleted": res.rowcount or 0}


# =============================================================================== reminders
class ReminderBody(BaseModel):
    text: str | None = Field(default=None, max_length=rem.TEXT_MAX)
    when: str | None = Field(default=None, max_length=300)
    at: str | None = Field(default=None, max_length=64)
    repeat: str | None = Field(default=None, max_length=24)
    sentence: str | None = Field(default=None, max_length=rem.TEXT_MAX + 300)
    tz: str | None = Field(default=None, max_length=64)


class ReminderPatch(BaseModel):
    text: str | None = Field(default=None, max_length=rem.TEXT_MAX)
    when: str | None = Field(default=None, max_length=300)
    at: str | None = Field(default=None, max_length=64)
    repeat: str | None = Field(default=None, max_length=24)
    done: bool | None = None
    tz: str | None = Field(default=None, max_length=64)


class SnoozeBody(BaseModel):
    minutes: int | None = Field(default=None, ge=1, le=60 * 24 * 30)
    until: str | None = Field(default=None, max_length=200)
    tz: str | None = Field(default=None, max_length=64)


class ParseBody(BaseModel):
    when: str | None = Field(default=None, max_length=300)
    sentence: str | None = Field(default=None, max_length=rem.TEXT_MAX + 300)
    tz: str | None = Field(default=None, max_length=64)


def _reminder_filter(status: str) -> list[Any]:
    due = func.coalesce(Reminder.snoozed_until, Reminder.remind_at)
    if status == "upcoming":
        return [Reminder.done.is_(False), or_(Reminder.delivered_at.is_(None), Reminder.delivered_at < due)]
    if status == "delivered":
        return [Reminder.done.is_(False), Reminder.delivered_at.is_not(None), Reminder.delivered_at >= due]
    if status == "done":
        return [Reminder.done.is_(True)]
    return []


@router.get("/api/reminders")
async def api_reminders(user: CurrentUser, db: DbSession, status: str = "upcoming", offset: int = 0,
                        limit: int = 30) -> dict[str, Any]:
    if status not in ("upcoming", "delivered", "done", "all"):
        raise HTTPException(400, "status must be upcoming, delivered, done or all")
    off, lim = page_args(offset, limit)
    due = func.coalesce(Reminder.snoozed_until, Reminder.remind_at)
    stmt = select(Reminder)
    for clause in _reminder_filter(status):
        stmt = stmt.where(clause)
    if status == "delivered":
        stmt = stmt.order_by(Reminder.delivered_at.desc(), Reminder.id.desc())
    elif status == "done":
        stmt = stmt.order_by(Reminder.updated_at.desc(), Reminder.id.desc())
    else:
        stmt = stmt.order_by(due.asc(), Reminder.id.asc())
    rows = (await db.execute(stmt.offset(off).limit(lim + 1))).scalars().all()
    zone = await rem.user_zone(db)
    counts = {}
    for name in ("upcoming", "delivered", "done"):
        q = select(func.count()).select_from(Reminder)
        for clause in _reminder_filter(name):
            q = q.where(clause)
        counts[name] = int((await db.execute(q)).scalar_one())
    body = page([rem.reminder_dict(r, zone) for r in rows[:lim]], off, lim, len(rows) > lim)
    body["counts"] = counts
    return body


@router.post("/api/reminders/parse")
async def api_parse_reminder(body: ParseBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    zone = await _tz(db, body.tz)
    await db.commit()
    try:
        if body.sentence:
            text, when = rem.parse_reminder_sentence(body.sentence, tz=zone)
            return {"ok": True, "text": text, **when.as_dict()}
        when = rem.parse_when(body.when or "", tz=zone)
        return {"ok": True, **when.as_dict()}
    except rem.WhenError as exc:
        return {"ok": False, "error": str(exc)}


@router.post("/api/reminders")
async def api_create_reminder(body: ReminderBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    zone = await _tz(db, body.tz)
    try:
        text, when = body.text, body.when
        if body.sentence and not (body.text and (body.when or body.at)):
            text, parsed = rem.parse_reminder_sentence(body.sentence, tz=zone)
            reminder = await rem.create_reminder(db, text=text, at=parsed.at, repeat=parsed.repeat, tz=zone)
        else:
            reminder = await rem.create_reminder(db, text=text or "", when=when, at=body.at, repeat=body.repeat,
                                                 tz=zone)
    except rem.WhenError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = rem.reminder_dict(reminder, zone)
    await sync(user.id, "reminder", "create", reminder.id, data)
    return data


@router.patch("/api/reminders/{reminder_id}")
async def api_patch_reminder(reminder_id: int, body: ReminderPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    reminder = await db.get(Reminder, reminder_id)
    if reminder is None:
        raise HTTPException(404, "reminder not found")
    zone = await _tz(db, body.tz)
    try:
        await rem.update_reminder(db, reminder, text=body.text, when=body.when, at=body.at, repeat=body.repeat,
                                  done=body.done, tz=zone)
    except rem.WhenError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = rem.reminder_dict(reminder, zone)
    await sync(user.id, "reminder", "update", reminder.id, data)
    return data


@router.post("/api/reminders/{reminder_id}/snooze")
async def api_snooze_reminder(reminder_id: int, body: SnoozeBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    reminder = await db.get(Reminder, reminder_id)
    if reminder is None:
        raise HTTPException(404, "reminder not found")
    zone = await _tz(db, body.tz)
    try:
        await rem.snooze_reminder(db, reminder, minutes=body.minutes, until=body.until, tz=zone)
    except rem.WhenError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = rem.reminder_dict(reminder, zone)
    await sync(user.id, "reminder", "update", reminder.id, data)
    return data


@router.post("/api/reminders/{reminder_id}/done")
async def api_done_reminder(reminder_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    reminder = await db.get(Reminder, reminder_id)
    if reminder is None:
        raise HTTPException(404, "reminder not found")
    await rem.complete_reminder(db, reminder)
    await db.commit()
    data = rem.reminder_dict(reminder, await rem.user_zone(db))
    await sync(user.id, "reminder", "update", reminder.id, data)
    return data


@router.delete("/api/reminders/{reminder_id}")
async def api_delete_reminder(reminder_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    reminder = await db.get(Reminder, reminder_id)
    if reminder is None:
        raise HTTPException(404, "reminder not found")
    await db.delete(reminder)
    await db.commit()
    await sync(user.id, "reminder", "delete", reminder_id)
    return {"ok": True}


@router.post("/api/reminders/clear-done")
async def api_clear_done_reminders(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    res = await db.execute(delete(Reminder).where(Reminder.done.is_(True)))
    await db.commit()
    await sync(user.id, "reminder", "bulk", None, {"deleted": res.rowcount or 0})
    return {"ok": True, "deleted": res.rowcount or 0}


@router.get("/api/upcoming")
async def api_upcoming(user: CurrentUser, db: DbSession, hours: float = 24) -> dict[str, Any]:
    """Reminders + to-dos due within ``hours`` (what the planner cross-references)."""
    return await prod.upcoming(db, hours)


class TzBody(BaseModel):
    tz: str = Field(min_length=1, max_length=64)


@router.post("/api/prefs/timezone")
async def api_set_timezone(body: TzBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    zone = await rem.set_user_timezone(db, body.tz)
    if zone is None:
        raise HTTPException(400, "unknown timezone")
    await db.commit()
    return {"ok": True, "tz": body.tz, "now": datetime.now(UTC).astimezone(zone).isoformat()}


# =============================================================================== contacts
class ContactBody(BaseModel):
    name: str = Field(min_length=1, max_length=prod.CONTACT_FIELD_MAX)
    email: str | None = Field(default=None, max_length=prod.CONTACT_FIELD_MAX)
    phone: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=prod.CONTACT_NOTES_MAX)
    handles: dict[str, str] | None = None
    tags: list[str] | str | None = None
    favorite: bool = False


class ContactPatch(BaseModel):
    name: str | None = Field(default=None, max_length=prod.CONTACT_FIELD_MAX)
    email: str | None = Field(default=None, max_length=prod.CONTACT_FIELD_MAX)
    phone: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=prod.CONTACT_NOTES_MAX)
    handles: dict[str, str] | None = None
    tags: list[str] | str | None = None
    favorite: bool | None = None
    trust: float | None = Field(default=None, ge=0, le=1)


@router.get("/api/contacts")
async def api_contacts(user: CurrentUser, db: DbSession, q: str = "", favorite: bool | None = None,
                       blocked: bool | None = None, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    items, more, total = await prod.list_contacts(db, q=q[:200], favorite=favorite, blocked=blocked, offset=off,
                                                  limit=lim)
    return page(items, off, lim, more, total=total)


@router.post("/api/contacts")
async def api_create_contact(body: ContactBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        contact = await prod.create_contact(db, name=body.name, email=body.email, phone=body.phone, notes=body.notes,
                                            handles=body.handles, tags=body.tags, favorite=body.favorite)
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = prod.contact_dict(contact)
    await sync(user.id, "contact", "create", contact.id, data)
    return data


@router.get("/api/contacts/{contact_id}")
async def api_get_contact(contact_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    contact = await db.get(Contact, contact_id)
    if contact is None:
        raise HTTPException(404, "contact not found")
    return prod.contact_dict(contact)


@router.patch("/api/contacts/{contact_id}")
async def api_patch_contact(contact_id: int, body: ContactPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    contact = await db.get(Contact, contact_id)
    if contact is None:
        raise HTTPException(404, "contact not found")
    try:
        await prod.update_contact(db, contact, **body.model_dump(exclude_unset=True))
    except prod.ValidationError as exc:
        raise _bad(exc) from exc
    await db.commit()
    data = prod.contact_dict(contact)
    await sync(user.id, "contact", "update", contact.id, data)
    return data


@router.delete("/api/contacts/{contact_id}")
async def api_delete_contact(contact_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    contact = await db.get(Contact, contact_id)
    if contact is None:
        raise HTTPException(404, "contact not found")
    await db.delete(contact)
    await db.commit()
    await sync(user.id, "contact", "delete", contact_id)
    return {"ok": True}
