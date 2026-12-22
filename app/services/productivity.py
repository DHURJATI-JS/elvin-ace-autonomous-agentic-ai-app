"""Notes, to-dos and contacts (reminders live in app/services/reminders.py) + the "coming up" view.

* Every text field is encrypted at rest by the model columns (EncryptedText); lookups that must work without
  decrypting use hashes (``Contact.email_hash``).
* Notes are embedded (title + body) for semantic search through ``vectors.hybrid_search`` (vector candidates
  re-ranked with BM25 on the decrypted text). When the embedding server is down a note keeps a NULL vector and
  search falls back to lexical ranking - nothing breaks.
* Limits: LIMITS notes_total / todos_total / contacts_total via ``enforce_count``.
* ``upcoming(db, hours)`` / ``upcoming_context(db, hours)``: reminders and to-dos that are approaching, for the
  planner and the memory context ("did the user ask for a reminder that is coming up?").
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import enforce_count
from app.models.productivity import Contact, Note, Todo
from app.services import reminders as rem
from app.services import vectors

logger = logging.getLogger(__name__)

__all__ = [
    "CONTACT_HANDLE_KEYS",
    "addr_hash",
    "contact_by_email",
    "contact_dict",
    "create_contact",
    "create_note",
    "create_todo",
    "find_contacts",
    "list_contacts",
    "list_notes",
    "list_todos",
    "normalize_email",
    "note_dict",
    "parse_due",
    "search_notes",
    "todo_dict",
    "upcoming",
    "upcoming_context",
    "update_contact",
    "update_note",
    "update_todo",
]

NOTE_TITLE_MAX = 200
NOTE_BODY_MAX = 100_000
TODO_TITLE_MAX = 300
TODO_NOTES_MAX = 10_000
CONTACT_FIELD_MAX = 300
CONTACT_NOTES_MAX = 5_000
TAGS_MAX = 20
TAG_LEN = 40
SEARCH_MAX = 200
SEARCH_MIN_SCORE = 0.35
CONTACT_HANDLE_KEYS = ("whatsapp", "telegram", "signal", "instagram", "x", "facebook", "linkedin", "discord", "sms")

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_PHONE_RE = re.compile(r"^\+?[0-9 ()./-]{3,40}$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ValidationError(ValueError):
    """Bad input for a productivity item (shown to the user as a 400)."""


# =============================================================================== helpers
def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def iso(dt: datetime | None) -> str | None:
    dt = aware(dt)
    return dt.isoformat() if dt else None


def normalize_email(value: str | None) -> str:
    """'Priya <Priya@Example.COM>' -> 'priya@example.com' (no validation)."""
    v = (value or "").strip()
    m = re.search(r"<([^<>]+)>", v)
    if m:
        v = m.group(1)
    return v.strip().strip("<>").lower()


def addr_hash(value: str | None, channel: str = "email") -> str:
    """sha256 of the normalised address/handle: lets us find contacts / blocked senders without decrypting."""
    v = (value or "").strip().lower()
    if channel == "email":
        v = normalize_email(v)
    else:
        v = re.sub(r"[\s()\-.]", "", v) if re.fullmatch(r"\+?[0-9 ()\-.]+", v) else re.sub(r"\s+", " ", v)
    return hashlib.sha256(f"{channel}:{v}".encode()).hexdigest()


def _text(value: Any, limit: int, what: str, *, required: bool = False) -> str:
    v = "" if value is None else str(value)
    v = _CTRL.sub("", v).strip()
    if required and not v:
        raise ValidationError(f"{what} is required.")
    if len(v) > limit:
        raise ValidationError(f"{what} is limited to {limit} characters.")
    return v


def clean_tags(tags: Any) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = re.split(r"[,#]", tags)
    out: list[str] = []
    for t in tags:
        t = re.sub(r"\s+", "-", _CTRL.sub("", str(t)).strip().lower().lstrip("#"))[:TAG_LEN]
        if t and t not in out:
            out.append(t)
    if len(out) > TAGS_MAX:
        raise ValidationError(f"At most {TAGS_MAX} tags.")
    return out


def parse_due(value: Any, *, tz: Any = None, now: datetime | None = None) -> datetime | None:
    """A to-do due date from an ISO string, a datetime or natural language ("friday 5pm", "tomorrow")."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=rem.zone_of(tz))
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=rem.zone_of(tz))).astimezone(UTC)
    except ValueError:
        pass
    try:
        return rem.parse_when(text, now=now, tz=tz).at
    except rem.WhenError as exc:
        raise ValidationError(f"Could not understand the due date: {exc}") from exc


# =============================================================================== notes
def note_dict(n: Note, *, full: bool = True, score: float | None = None) -> dict[str, Any]:
    body = n.body or ""
    data: dict[str, Any] = {"id": n.id, "title": n.title, "tags": list(n.tags or []), "pinned": bool(n.pinned),
                            "project_id": n.project_id, "snippet": re.sub(r"\s+", " ", body)[:220],
                            "chars": len(body), "created_at": iso(n.created_at), "updated_at": iso(n.updated_at)}
    if full:
        data["body"] = body
    if score is not None:
        data["score"] = round(float(score), 4)
    return data


def _note_text(n: Note) -> str:
    tags = " ".join(f"#{t}" for t in (n.tags or []))
    return f"{n.title}\n{tags}\n{n.body or ''}" if tags else f"{n.title}\n{n.body or ''}"


NOTE_EMBED_TIMEOUT_S = 1.5  # a save never waits on a busy embedder; the backfill embeds the note moments later


async def _embed_note(n: Note) -> None:
    try:
        n.embedding = await vectors.embed_document_bounded(_note_text(n)[:8000], title="Note",
                                                           timeout=NOTE_EMBED_TIMEOUT_S)
    except Exception:  # embeddings are optional: lexical search still works
        logger.debug("note embedding failed", exc_info=True)
        n.embedding = None


async def create_note(db: AsyncSession, *, title: str, body: str = "", tags: Any = None, pinned: bool = False,
                      project_id: int | None = None) -> Note:
    title = _text(title, NOTE_TITLE_MAX, "Title")
    body = _text(body, NOTE_BODY_MAX, "Note") if body else ""
    if not title:
        title = (re.sub(r"\s+", " ", body).strip()[:60] or "Untitled note")
    await enforce_count(db, Note, "notes_total", what="notes")
    n = Note(title=title, body=body, tags=clean_tags(tags), pinned=bool(pinned), project_id=project_id)
    await _embed_note(n)
    db.add(n)
    await db.flush()
    return n


async def update_note(db: AsyncSession, n: Note, *, title: str | None = None, body: str | None = None,
                      tags: Any = None, pinned: bool | None = None, project_id: int | None = None,
                      set_project: bool = False) -> Note:
    changed_text = False
    if title is not None:
        n.title = _text(title, NOTE_TITLE_MAX, "Title", required=True)
        changed_text = True
    if body is not None:
        n.body = _text(body, NOTE_BODY_MAX, "Note")
        changed_text = True
    if tags is not None:
        n.tags = clean_tags(tags)
        changed_text = True
    if pinned is not None:
        n.pinned = bool(pinned)
    if set_project:
        n.project_id = project_id
    if changed_text:
        await _embed_note(n)
    await db.flush()
    return n


def _note_where(tag: str = "", pinned: bool | None = None, project_id: int | None = None) -> list[Any]:
    where: list[Any] = []
    if pinned is not None:
        where.append(Note.pinned.is_(bool(pinned)))
    if project_id is not None:
        where.append(Note.project_id == project_id)
    return where


async def list_notes(db: AsyncSession, *, q: str = "", tag: str = "", pinned: bool | None = None,
                     project_id: int | None = None, offset: int = 0, limit: int = 30) -> tuple[list[Any], bool]:
    """Newest first (pinned on top); with ``q`` a semantic + lexical search. Returns (items, has_more)."""
    where = _note_where(tag, pinned, project_id)
    tag = clean_tags([tag])[0] if tag and clean_tags([tag]) else ""
    if q.strip():
        k = min(SEARCH_MAX, offset + limit + 1)
        hits = await search_notes(db, q, k=k, where=where)
        if tag:
            hits = [(n, s) for n, s in hits if tag in (n.tags or [])]
        window = hits[offset:offset + limit + 1]
        return [note_dict(n, full=False, score=s) for n, s in window[:limit]], len(window) > limit
    stmt = select(Note)
    for clause in where:
        stmt = stmt.where(clause)
    if tag:
        # tags are a JSON list: filter in Python over a bounded window (tags are not secret, but JSON querying
        # differs between SQLite and PostgreSQL)
        rows = (await db.execute(stmt.order_by(Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc())
                                 .limit(5000))).scalars().all()
        rows = [n for n in rows if tag in (n.tags or [])]
        window = rows[offset:offset + limit + 1]
    else:
        window = (await db.execute(stmt.order_by(Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc())
                                   .offset(offset).limit(limit + 1))).scalars().all()
    return [note_dict(n, full=False) for n in window[:limit]], len(window) > limit


async def search_notes(db: AsyncSession, query: str, *, k: int = 8,
                       where: list[Any] | None = None) -> list[tuple[Note, float]]:
    query = (query or "").strip()[:500]
    if not query:
        return []
    return await vectors.hybrid_search(db, Note, query, task="search", text_of=_note_text,
                                       k=max(1, min(k, SEARCH_MAX)), where=where or [],
                                       recent_fallback=Note.updated_at.desc(), min_score=SEARCH_MIN_SCORE)


async def newest_notes(db: AsyncSession, limit: int = 10) -> list[tuple[Note, float]]:
    """"Show me my notes": the ones changed last, in the form of a search result."""
    rows = (await db.execute(select(Note).order_by(Note.updated_at.desc(), Note.id.desc())
                             .limit(max(1, min(limit, SEARCH_MAX))))).scalars().all()
    return [(note, 1.0) for note in rows]


# =============================================================================== to-dos
def todo_dict(t: Todo, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    due = aware(t.due_at)
    return {"id": t.id, "title": t.title, "notes": t.notes or "", "priority": t.priority, "due_at": iso(due),
            "done": bool(t.done), "done_at": iso(t.done_at), "project_id": t.project_id, "sort_order": t.sort_order,
            "overdue": bool(due and not t.done and due < now), "created_at": iso(t.created_at),
            "updated_at": iso(t.updated_at)}


def _priority(value: Any) -> int:
    if value in (None, ""):
        return 2
    if isinstance(value, str):
        v = value.strip().lower()
        named = {"high": 1, "urgent": 1, "important": 1, "normal": 2, "medium": 2, "low": 3}
        if v in named:
            return named[v]
        if v.isdigit():
            value = int(v)
    try:
        p = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Priority must be 1 (high), 2 (normal) or 3 (low).") from exc
    if p not in (1, 2, 3):
        raise ValidationError("Priority must be 1 (high), 2 (normal) or 3 (low).")
    return p


async def create_todo(db: AsyncSession, *, title: str, notes: str | None = None, priority: Any = 2, due: Any = None,
                      project_id: int | None = None, tz: Any = None) -> Todo:
    title = _text(title, TODO_TITLE_MAX, "Title", required=True)
    notes = _text(notes, TODO_NOTES_MAX, "Notes") or None
    due_at = parse_due(due, tz=tz)
    await enforce_count(db, Todo, "todos_total", what="to-dos")
    top = (await db.execute(select(func.min(Todo.sort_order)).where(Todo.done.is_(False)))).scalar()
    t = Todo(title=title, notes=notes, priority=_priority(priority), due_at=due_at, project_id=project_id,
             sort_order=(top or 0) - 1)
    db.add(t)
    await db.flush()
    return t


async def update_todo(db: AsyncSession, t: Todo, *, title: str | None = None, notes: str | None = None,
                      priority: Any = None, due: Any = None, clear_due: bool = False, done: bool | None = None,
                      sort_order: int | None = None, tz: Any = None) -> Todo:
    if title is not None:
        t.title = _text(title, TODO_TITLE_MAX, "Title", required=True)
    if notes is not None:
        t.notes = _text(notes, TODO_NOTES_MAX, "Notes") or None
    if priority is not None:
        t.priority = _priority(priority)
    if clear_due:
        t.due_at = None
    elif due not in (None, ""):
        t.due_at = parse_due(due, tz=tz)
    if done is not None and bool(done) != bool(t.done):
        t.done = bool(done)
        t.done_at = datetime.now(UTC) if t.done else None
    if sort_order is not None:
        t.sort_order = int(sort_order)
    await db.flush()
    return t


async def list_todos(db: AsyncSession, *, done: bool | None = False, due: str = "", q: str = "",
                     priority: int | None = None, project_id: int | None = None, offset: int = 0, limit: int = 30,
                     tz: Any = None, now: datetime | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Open to-dos first by priority, then due date, then manual order. ``due``: today | overdue | week | none."""
    now = now or datetime.now(UTC)
    stmt = select(Todo)
    if done is not None:
        stmt = stmt.where(Todo.done.is_(bool(done)))
    if priority in (1, 2, 3):
        stmt = stmt.where(Todo.priority == priority)
    if project_id is not None:
        stmt = stmt.where(Todo.project_id == project_id)
    zone = rem.zone_of(tz) if tz else await rem.user_zone(db)
    local_now = now.astimezone(zone)
    start_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    if due == "today":
        stmt = stmt.where(Todo.due_at.is_not(None), Todo.due_at < start_today + timedelta(days=1))
    elif due == "overdue":
        stmt = stmt.where(Todo.due_at.is_not(None), Todo.due_at < now, Todo.done.is_(False))
    elif due == "week":
        stmt = stmt.where(Todo.due_at.is_not(None), Todo.due_at < start_today + timedelta(days=7))
    elif due == "none":
        stmt = stmt.where(Todo.due_at.is_(None))
    order = [Todo.done.asc(), Todo.priority.asc(), case((Todo.due_at.is_(None), 1), else_=0), Todo.due_at.asc(),
             Todo.sort_order.asc(), Todo.id.desc()]
    if done:
        order = [Todo.done_at.desc(), Todo.id.desc()]
    if q.strip():
        needle = q.strip().lower()[:200]
        rows = (await db.execute(stmt.order_by(*order).limit(5000))).scalars().all()
        rows = [t for t in rows if needle in t.title.lower() or needle in (t.notes or "").lower()]
        window = rows[offset:offset + limit + 1]
    else:
        window = (await db.execute(stmt.order_by(*order).offset(offset).limit(limit + 1))).scalars().all()
    return [todo_dict(t, now) for t in window[:limit]], len(window) > limit


# =============================================================================== contacts
def contact_dict(c: Contact) -> dict[str, Any]:
    return {"id": c.id, "name": c.name, "email": c.email or "", "phone": c.phone or "", "notes": c.notes or "",
            "handles": dict(c.handles or {}), "tags": list(c.tags or []), "favorite": bool(c.favorite),
            "trust": c.trust, "blocked": bool(c.blocked), "created_at": iso(c.created_at),
            "updated_at": iso(c.updated_at)}


def _email(value: Any) -> str | None:
    v = _text(value, CONTACT_FIELD_MAX, "E-mail")
    if not v:
        return None
    v = normalize_email(v)
    if not _EMAIL_RE.match(v):
        raise ValidationError(f"'{v[:80]}' is not a valid e-mail address.")
    return v


def _phone(value: Any) -> str | None:
    v = _text(value, 60, "Phone")
    if not v:
        return None
    if not _PHONE_RE.match(v) or sum(ch.isdigit() for ch in v) < 3:
        raise ValidationError("Phone numbers may contain digits, spaces, + ( ) - . / only.")
    return v


def _handles(value: Any) -> dict[str, str]:
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("handles must be an object like {\"whatsapp\": \"+49...\"}.")
    out: dict[str, str] = {}
    for k, v in value.items():
        key = str(k).strip().lower()
        if key not in CONTACT_HANDLE_KEYS:
            raise ValidationError(f"Unknown handle '{key}' (use {', '.join(CONTACT_HANDLE_KEYS)}).")
        val = _text(v, 120, f"{key} handle")
        if val:
            out[key] = val
    return out


async def create_contact(db: AsyncSession, *, name: str, email: Any = None, phone: Any = None, notes: Any = None,
                         handles: Any = None, tags: Any = None, favorite: bool = False) -> Contact:
    name = _text(name, CONTACT_FIELD_MAX, "Name", required=True)
    email_v = _email(email)
    await enforce_count(db, Contact, "contacts_total", what="contacts")
    c = Contact(name=name, email=email_v, phone=_phone(phone), notes=_text(notes, CONTACT_NOTES_MAX, "Notes") or None,
                handles=_handles(handles), tags=clean_tags(tags), favorite=bool(favorite),
                email_hash=addr_hash(email_v) if email_v else None)
    db.add(c)
    await db.flush()
    return c


async def update_contact(db: AsyncSession, c: Contact, **fields: Any) -> Contact:
    if fields.get("name") is not None:
        c.name = _text(fields["name"], CONTACT_FIELD_MAX, "Name", required=True)
    if "email" in fields and fields["email"] is not None:
        c.email = _email(fields["email"])
        c.email_hash = addr_hash(c.email) if c.email else None
    if "phone" in fields and fields["phone"] is not None:
        c.phone = _phone(fields["phone"])
    if fields.get("notes") is not None:
        c.notes = _text(fields["notes"], CONTACT_NOTES_MAX, "Notes") or None
    if fields.get("handles") is not None:
        c.handles = _handles(fields["handles"])
    if fields.get("tags") is not None:
        c.tags = clean_tags(fields["tags"])
    if fields.get("favorite") is not None:
        c.favorite = bool(fields["favorite"])
    if fields.get("trust") is not None:
        c.trust = max(0.0, min(1.0, float(fields["trust"])))
    await db.flush()
    return c


def _contact_score(c: Contact, needle: str) -> float:
    name = (c.name or "").lower()
    hay = " ".join([name, (c.email or "").lower(), (c.phone or "").lower(), " ".join(c.tags or []),
                    " ".join(str(v).lower() for v in (c.handles or {}).values()), (c.notes or "").lower()])
    if not needle:
        return 1.0
    if name == needle:
        return 3.0
    if name.startswith(needle):
        return 2.5
    if any(part.startswith(needle) for part in name.split()):
        return 2.0
    if needle in name:
        return 1.5
    digits = re.sub(r"\D", "", needle)
    if len(digits) >= 4 and digits in re.sub(r"\D", "", c.phone or ""):
        return 1.4
    if needle in hay:
        return 1.0
    words = [w for w in needle.split() if len(w) > 1]
    if words and all(w in hay for w in words):
        return 0.8
    return 0.0


async def list_contacts(db: AsyncSession, *, q: str = "", favorite: bool | None = None, blocked: bool | None = None,
                        offset: int = 0, limit: int = 30) -> tuple[list[dict[str, Any]], bool, int]:
    """Alphabetical (favourites first). Names are encrypted, so sorting/filtering happens on decrypted rows; the
    table is capped by LIMITS['contacts_total']."""
    stmt = select(Contact)
    if favorite is not None:
        stmt = stmt.where(Contact.favorite.is_(bool(favorite)))
    if blocked is not None:
        stmt = stmt.where(Contact.blocked.is_(bool(blocked)))
    rows = (await db.execute(stmt.limit(10000))).scalars().all()
    needle = (q or "").strip().lower()[:200]
    scored = [(c, _contact_score(c, needle)) for c in rows]
    scored = [x for x in scored if x[1] > 0]
    if needle:
        scored.sort(key=lambda x: (-x[1], not x[0].favorite, (x[0].name or "").lower()))
    else:
        scored.sort(key=lambda x: (not x[0].favorite, (x[0].name or "").lower(), x[0].id))
    window = scored[offset:offset + limit + 1]
    return [contact_dict(c) for c, _ in window[:limit]], len(window) > limit, len(scored)


async def find_contacts(db: AsyncSession, query: str, *, limit: int = 10) -> list[Contact]:
    needle = (query or "").strip().lower()[:200]
    if not needle:
        return []
    if "@" in needle:
        hit = await contact_by_email(db, needle)
        if hit:
            return [hit]
    rows = (await db.execute(select(Contact).limit(10000))).scalars().all()
    scored = sorted(((c, _contact_score(c, needle)) for c in rows), key=lambda x: (-x[1], (x[0].name or "").lower()))
    return [c for c, s in scored if s > 0][:limit]


async def contacts_by_name(db: AsyncSession, limit: int = 20) -> list[Contact]:
    """"Show me my contacts": names are encrypted, so the database cannot sort them."""
    rows = (await db.execute(select(Contact).limit(10000))).scalars().all()
    return sorted(rows, key=lambda c: (c.name or "").lower())[:limit]


async def contact_by_email(db: AsyncSession, email: str | None) -> Contact | None:
    if not email:
        return None
    return (await db.execute(select(Contact).where(Contact.email_hash == addr_hash(email)).limit(1))).scalar()


async def contact_by_handle(db: AsyncSession, platform: str, handle_or_name: str) -> Contact | None:
    """A contact whose WhatsApp/Telegram handle, phone or name matches (decrypts a bounded set)."""
    needle = (handle_or_name or "").strip().lower()
    if not needle:
        return None
    digits = re.sub(r"\D", "", needle)
    rows = (await db.execute(select(Contact).limit(10000))).scalars().all()
    for c in rows:
        handle = str((c.handles or {}).get(platform, "")).lower()
        if handle and (handle == needle or (digits and len(digits) >= 6 and re.sub(r"\D", "", handle) == digits)):
            return c
        if digits and len(digits) >= 6 and re.sub(r"\D", "", c.phone or "") == digits:
            return c
    for c in rows:
        if (c.name or "").strip().lower() == needle:
            return c
    return None


# =============================================================================== coming up
async def upcoming(db: AsyncSession, hours: float = 24, *, now: datetime | None = None) -> dict[str, Any]:
    """Reminders and open to-dos due within ``hours`` (plus overdue ones), for the planner/memory and the UI."""
    now = now or datetime.now(UTC)
    hours = max(0.0, min(float(hours), 24 * 31))
    zone = await rem.user_zone(db)
    rems = await rem.upcoming(db, hours, now=now)
    horizon = now + timedelta(hours=hours)
    todos = (await db.execute(select(Todo).where(Todo.done.is_(False), Todo.due_at.is_not(None),
                                                 Todo.due_at <= horizon)
                              .order_by(Todo.due_at.asc(), Todo.priority.asc()).limit(50))).scalars().all()
    return {"window_hours": hours, "now": now.isoformat(),
            "reminders": [rem.reminder_dict(r, zone) for r in rems],
            "todos": [todo_dict(t, now) for t in todos]}


def _in_words(delta: timedelta) -> str:
    s = int(delta.total_seconds())
    if s < 0:
        s = -s
        suffix = " ago"
        prefix = ""
    else:
        suffix = ""
        prefix = "in "
    if s < 90:
        return "now"
    if s < 3600:
        return f"{prefix}{s // 60} min{suffix}"
    if s < 86400:
        return f"{prefix}{s // 3600} h {s % 3600 // 60} min{suffix}"
    return f"{prefix}{s // 86400} day(s){suffix}"


async def upcoming_context(db: AsyncSession, hours: float = 24, *, now: datetime | None = None,
                           max_items: int = 8) -> str:
    """Compact lines for the AI's system prompt: what is due soon (cross-referencing reminders the user set)."""
    now = now or datetime.now(UTC)
    data = await upcoming(db, hours, now=now)
    lines: list[str] = []
    for r in data["reminders"][:max_items]:
        due = datetime.fromisoformat(r["due_at"])
        lines.append(f"- Reminder ({_in_words(due - now)}, {r['description']}): {r['text'][:160]}")
    for t in data["todos"][:max_items]:
        due = datetime.fromisoformat(t["due_at"])
        flag = "OVERDUE " if t["overdue"] else ""
        lines.append(f"- {flag}To-do due {_in_words(due - now)} (priority {t['priority']}): {t['title'][:160]}")
    return "\n".join(lines)

