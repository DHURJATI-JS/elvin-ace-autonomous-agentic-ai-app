""""Finished while you were away" (NEURONYX parity: close the tab and nothing is lost - you are told when you return).

Every signed-in tab reports itself (``POST /api/away/seen``): on page load, when it becomes visible again and once a
minute while it stays visible. When a client comes back after :data:`AWAY_AFTER_S` (10 minutes) - a hidden tab
becomes visible, a page loads after a break, the user logs in - it gets ONE summary of what happened meanwhile:

* background jobs that finished or failed (routine polling jobs such as mail checks are left out),
* approvals still waiting for a decision,
* unread notifications that arrived.

"Last seen" is tracked per client (browser) in ``client_presence`` - no user content, only an opaque key and
timestamps. A client that was never seen (a first login in this browser) is compared with the user's latest
activity on any other client. Titles come from the ORM, so encrypted columns are decrypted in memory only and
never compared in SQL.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env
from app.core.guards import client_id
from app.models.approvals import Approval
from app.models.away_models import ClientPresence
from app.models.jobs import Job
from app.models.productivity import Notification
from app.services.queue import scrub_error

logger = logging.getLogger(__name__)

#: Away for at least this long (seconds) -> a summary when the client comes back.
AWAY_AFTER_S = float(env("AWAY_SUMMARY_AFTER_MIN", 10.0, float)) * 60
#: Items listed per section (the counts are always complete).
SUMMARY_ITEMS = 6
#: Clients not seen for this long are forgotten.
FORGET_AFTER = timedelta(days=90)
#: Automatic, periodic jobs: never "news" for the user.
ROUTINE_JOB_KINDS = frozenset({"mail.poll", "insights.update", "market.refresh", "products.check", "files.index",
                               "guard.review"})
REPORTED_JOB_STATES = ("succeeded", "failed", "dead")
REASONS = ("load", "visible", "heartbeat", "login")


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # SQLite returns naive UTC


def _iso(dt: datetime | None) -> str | None:
    value = _aware(dt)
    return value.isoformat() if value else None


def _clip(text: str | None, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def client_key(request: Request, user_id: int) -> str:
    """One key per browser: its client-id cookie, else its login session, else the user."""
    from app.services.auth_sessions import SESSION_TOKEN_KEY

    cid = client_id(request)
    if cid:
        raw = f"cid:{cid}"
    else:
        token = request.session.get(SESSION_TOKEN_KEY) if "session" in request.scope else None
        raw = f"sid:{token}" if token else f"user:{user_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def summary_since(db: AsyncSession, since: datetime, now: datetime) -> dict[str, Any] | None:
    """What happened between ``since`` and ``now`` - or None when nothing did."""
    job_where = (Job.finished_at > since, Job.finished_at <= now, Job.status.in_(REPORTED_JOB_STATES),
                 Job.kind.not_in(sorted(ROUTINE_JOB_KINDS)))
    counts = dict((await db.execute(select(Job.status, func.count()).where(*job_where).group_by(Job.status))).all())
    jobs = (await db.execute(select(Job).where(*job_where).order_by(Job.finished_at.desc())
                             .limit(SUMMARY_ITEMS))).scalars().all()
    pending_where = (Approval.status == "pending", or_(Approval.expires_at.is_(None), Approval.expires_at > now))
    pending = int((await db.execute(select(func.count()).select_from(Approval).where(*pending_where))).scalar_one())
    approvals = (await db.execute(select(Approval).where(*pending_where).order_by(Approval.created_at.desc())
                                  .limit(SUMMARY_ITEMS))).scalars().all()
    note_where = (Notification.read.is_(False), Notification.created_at > since)
    unread = int((await db.execute(select(func.count()).select_from(Notification).where(*note_where))).scalar_one())
    notes = (await db.execute(select(Notification).where(*note_where)
                              .order_by(Notification.created_at.desc(), Notification.id.desc())
                              .limit(SUMMARY_ITEMS))).scalars().all()
    succeeded = int(counts.get("succeeded", 0))
    failed = int(counts.get("failed", 0)) + int(counts.get("dead", 0))
    if not (succeeded or failed or pending or unread):
        return None
    return {
        "jobs": {"succeeded": succeeded, "failed": failed, "items": [{
            "id": j.id, "title": _clip(j.title or j.kind, 90), "kind": j.kind,
            "status": "failed" if j.status == "dead" else j.status, "chat_id": j.chat_id,
            "finished_at": _iso(j.finished_at),
            # scrubbed: never SQL, bound parameters or enc1: values (the raw text stays in the server log / job row)
            "error": _clip(scrub_error(j.error), 140) if j.status in ("failed", "dead") and j.error else None}
            for j in jobs]},
        "approvals": {"pending": pending, "items": [{
            "id": a.id, "title": _clip(a.title, 90), "risk": a.risk, "created_at": _iso(a.created_at)}
            for a in approvals]},
        "notifications": {"unread": unread, "items": [{
            "id": n.id, "title": _clip(n.title, 90), "body": _clip(n.body, 140), "level": n.level, "link": n.link,
            "created_at": _iso(n.created_at)} for n in notes]},
    }


async def seen(db: AsyncSession, user_id: int, key: str, *, reason: str = "heartbeat",
               now: datetime | None = None) -> dict[str, Any]:
    """Record that this client is here now; returns ``{"away_s", "summary" | None, ...}``."""
    now = _aware(now) or datetime.now(UTC)
    row = await db.get(ClientPresence, key)
    if row is not None:
        since = _aware(row.last_seen_at)
    else:  # never seen in this browser: since the user was last active anywhere
        since = _aware((await db.execute(select(func.max(ClientPresence.last_seen_at))
                                         .where(ClientPresence.user_id == user_id))).scalar())
    away_s = max(0.0, (now - since).total_seconds()) if since else 0.0
    summary = None
    if since is not None and away_s >= AWAY_AFTER_S:
        summary = await summary_since(db, since, now)
        if summary is not None:
            summary.update({"since": _iso(since), "away_s": int(away_s), "reason": reason})
    try:
        if row is None:
            await db.execute(delete(ClientPresence).where(ClientPresence.last_seen_at < now - FORGET_AFTER))
            row = ClientPresence(id=key, user_id=user_id, last_seen_at=now)
            db.add(row)
        else:
            row.last_seen_at = now
        if summary is not None:
            row.summary_at = now
        await db.commit()
    except (IntegrityError, OperationalError) as exc:
        # Another tab of this browser registered it a moment ago (that one reports), or the database is busy: this
        # is a best-effort heartbeat - nothing was recorded, so the summary waits for the next one (never twice).
        await db.rollback()
        logger.debug("away: last-seen not recorded (%s)", type(exc).__name__)
        return {"ok": False, "away_s": int(away_s), "threshold_s": int(AWAY_AFTER_S), "summary": None}
    return {"ok": True, "away_s": int(away_s), "threshold_s": int(AWAY_AFTER_S), "summary": summary}
