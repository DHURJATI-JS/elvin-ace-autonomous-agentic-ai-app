"""In-app (and desktop) notifications pushed to every device; audit log helper."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.productivity import AuditLog, Notification
from app.services.realtime import emit_user

logger = logging.getLogger(__name__)

#: The page a notification opens when it has no link of its own (older rows, or a caller that knows no better one).
KIND_LINKS: dict[str, str] = {
    "security": "/devices", "guard": "/mail?folder=quarantine", "mail": "/mail", "social": "/mail#social",
    "price": "/products", "browser": "/browser", "code": "/code", "github": "/code/github", "files": "/files",
    "skills": "/skills", "scheduled": "/scheduled", "reminder": "/reminders", "system": "/system"}
DEFAULT_LINK = "/chat"
_SAFE_LINK = re.compile(r"/(?![/\\])[^\s\\]*|https?://[^\s\\]+")
#: The same message again, while the first one is unread and younger than this, counts up instead of adding a row.
REPEAT_WINDOW = timedelta(hours=24)
REPEAT_SCAN = 50  # unread rows of the same kind looked at (the texts are encrypted: they cannot be compared in SQL)
_TIMES = re.compile(r"\n?\((\d+) times\)$")


def link_for(kind: str, link: str | None) -> str:
    """Where a click on a notification goes: its own link (a page of this app or a web address, nothing else), or the
    page of its kind."""
    link = (link or "").strip()
    return link if _SAFE_LINK.fullmatch(link) else KIND_LINKS.get(kind, DEFAULT_LINK)


async def _again(db: AsyncSession, note: Notification) -> Notification | None:
    """The same message that is still unread: it counts up ("(3 times)") and moves to the top. Twenty sign-ins of one
    browser are one line in the bell, not twenty that hide everything else."""
    now = datetime.now(UTC)
    rows = (await db.execute(select(Notification).where(
        Notification.read.is_(False), Notification.kind == note.kind, Notification.level == note.level,
        Notification.link == note.link, Notification.created_at > now - REPEAT_WINDOW)
        .order_by(Notification.created_at.desc(), Notification.id.desc()).limit(REPEAT_SCAN))).scalars().all()
    for row in rows:
        seen = _TIMES.search(row.body or "")
        if row.title == note.title and (row.body[:seen.start()] if seen else row.body) == note.body:
            times = (int(seen.group(1)) if seen else 1) + 1
            row.body = f"{note.body}\n({times} times)".lstrip()
            row.created_at = now
            return row
    return None


async def notify(title: str, body: str = "", *, level: str = "info", kind: str = "general", link: str | None = None,
                 user_id: int | None = None, db: AsyncSession | None = None) -> int | None:
    """Store a notification and push it live (urgent ones also raise a desktop notification in the browser). Pass the
    ``link`` of exactly what it is about (``/mail?id=7``): a click on the notification opens it. The same message
    again, while it is unread, counts up in its row (:func:`_again`)."""
    link = link_for(kind, link)[:300]
    title, body = title[:200], body[:4000]
    note = Notification(kind=kind[:32], level=level, title=title, body=body, link=link)
    try:
        if db is not None:
            note = await _store(db, note)
            await db.flush()
        else:
            async with get_sessionmaker()() as session:
                note = await _store(session, note)
                await session.commit()
    except Exception:
        logger.exception("could not store notification")
    await emit_user(user_id, "notify", {"id": note.id, "title": title, "body": body, "level": level,
                                        "kind": kind, "link": link})
    return note.id


async def _store(db: AsyncSession, note: Notification) -> Notification:
    row = await _again(db, note)
    if row is None:
        db.add(note)
        return note
    return row


async def audit(action: str, target: str = "", detail: dict[str, Any] | None = None, *, actor: str = "user",
                ip: str | None = None, db: AsyncSession | None = None) -> None:
    row = AuditLog(actor=actor[:32], action=action[:64], target=target[:300], detail=detail or {}, ip=ip)
    try:
        if db is not None:
            db.add(row)
        else:
            async with get_sessionmaker()() as session:
                session.add(row)
                await session.commit()
    except Exception:
        logger.exception("could not write audit log")
