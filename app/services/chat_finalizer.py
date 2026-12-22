"""Settles a chat reply whose job did not finish normally, so it never stays "thinking" forever.

The queue calls :func:`finalize_reply` (registered with ``queue.register_finalizer``) when a ``chat.turn``,
``planner.continue`` or ``terminal.code`` job is stopped by the user, fails for good or is dead-lettered (worker died,
restart, shutdown). The assistant message - ``payload["assistant_message_id"]``, or the open replies the job created
itself - gets:

* ``status`` = ``"stopped"`` (the user pressed Stop) or ``"error"`` (anything else),
* ``meta.error`` = a short, friendly reason ("The reply failed (database busy) - try again."), never raw SQL,
* its partial content kept (extended by the text already streamed to the screen when the database copy lags),

and is synced to every device (``sync(user_id, "message", "update", ...)``). Replies that already reached a final
state (done / error / stopped) are left untouched.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.chat import Message
from app.models.jobs import Job
from app.services.queue import register_finalizer, streamed_text
from app.services.realtime import sync

logger = logging.getLogger(__name__)

OPEN_STATES = ("pending", "streaming")


def _message_ids(job: Job) -> list[int]:
    try:
        raw = (job.payload or {}).get("assistant_message_id")
        return [int(raw)] if raw is not None else []
    except (TypeError, ValueError):
        return []


async def finalize_reply(job: Job, status: str, user_message: str) -> None:
    from app.services.chat_service import message_dict

    partial = streamed_text(job.id)
    changed: list[dict[str, Any]] = []
    async with get_sessionmaker()() as db:
        rows: list[Message] = []
        for message_id in _message_ids(job):
            msg = await db.get(Message, message_id)
            if msg is not None:
                rows.append(msg)
        own = (await db.execute(select(Message).where(Message.job_id == job.id, Message.role == "assistant",
                                                      Message.status.in_(OPEN_STATES)))).scalars().all()
        rows += [m for m in own if all(m.id != r.id for r in rows)]
        for msg in rows:
            if msg.status not in OPEN_STATES:
                continue  # the handler already settled it (done / error / stopped)
            msg.status = "stopped" if status == "cancelled" else "error"
            content = msg.content or ""
            if partial and len(partial) > len(content) and partial.startswith(content):
                msg.content = partial  # the database copy is saved every ~1.5 s: keep what was on screen
            msg.meta = {**(msg.meta or {}), "error": user_message}
            changed.append(message_dict(msg))
        if not changed:
            return
        await db.commit()
    for data in changed:
        await sync(job.user_id, "message", "update", data["id"], data)
    logger.info("job %s (%s) ended %s: %d reply(ies) settled", job.id, job.kind, status, len(changed))


register_finalizer("chat.turn", finalize_reply, label="The reply")
register_finalizer("planner.continue", finalize_reply, label="The approved action")
register_finalizer("terminal.code", finalize_reply, label="The reply")  # the terminal's `code` command
