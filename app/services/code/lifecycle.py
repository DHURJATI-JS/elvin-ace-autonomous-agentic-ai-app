"""Coding-agent housekeeping at startup and in the background.

* crash recovery: every half-applied change set is rolled back (write-ahead journal) and its task is marked
  ``interrupted`` (Retry recreates it);
* declined / expired permission dialogs end their task (files back to where the task began);
* the absence timer (off by default): when no browser of the user has been connected for ``CODE_ABSENCE_STOP_S``
  seconds, running tasks are stopped and every file is put back where the task began;
* rows of deleted projects and stale sandbox folders are cleaned up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.system import CodeTask
from app.services.code import agent, gitcore, journal, sandbox, uploads
from app.services.code import limits as L
from app.services.code.projects import ACTIVE_STATUSES
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)
_STATE: dict[str, Any] = {"absent_since": None}


async def recover_at_start() -> dict[str, Any]:
    reports = await asyncio.to_thread(journal.recover_all)
    interrupted = await agent.mark_interrupted(reports)
    if reports or interrupted:
        logger.warning("code agent: rolled back %d unfinished change set(s), %d task(s) interrupted",
                       len(reports), interrupted)
    return {"rolled_back": len(reports), "interrupted": interrupted}


async def absence_check(now: float | None = None) -> int:
    """Stop active tasks once nobody has been connected for the absence timeout. Returns tasks stopped."""
    from app.services.realtime import PRESENCE

    limit = L.absence_stop_s()
    if limit <= 0:
        return 0
    now = time.monotonic() if now is None else now
    if PRESENCE:
        _STATE["absent_since"] = None
        return 0
    async with get_sessionmaker()() as db:
        active = (await db.execute(select(CodeTask.id).where(CodeTask.status.in_(ACTIVE_STATUSES)))).scalars().all()
        await db.commit()
    if not active:
        _STATE["absent_since"] = None
        return 0
    if _STATE["absent_since"] is None:
        _STATE["absent_since"] = now
        return 0
    if now - _STATE["absent_since"] < limit:
        return 0
    stopped = 0
    for task_id in active:
        with contextlib.suppress(Exception):
            await agent.stop_task(task_id, reason=f"no device was connected for {limit} s")
            stopped += 1
    _STATE["absent_since"] = None
    return stopped


async def _loop() -> None:
    ticks = 0
    while True:
        await asyncio.sleep(10)
        ticks += 1
        try:
            await agent.reconcile_all()
            await absence_check()
            if ticks % 360 == 0:  # hourly: staged folder uploads nobody finished
                await asyncio.to_thread(uploads.cleanup_stale)
            if ticks % 8640 == 0:  # daily
                await asyncio.to_thread(sandbox.cleanup_cache)
        except Exception:
            logger.debug("code agent housekeeping failed", exc_info=True)


@on_startup
async def _code_startup(settings: Any) -> None:
    await recover_at_start()
    with contextlib.suppress(Exception):
        await agent.cleanup_orphans()
    with contextlib.suppress(Exception):
        await asyncio.to_thread(sandbox.cleanup_cache)
    with contextlib.suppress(Exception):  # the GitHub token connected in the UI (preferred over .env)
        await gitcore.refresh_stored_token(force=True)
    with contextlib.suppress(Exception):  # folder uploads that were never finished
        await asyncio.to_thread(uploads.cleanup_stale)
    spawn(_loop(), "code-agent-housekeeping")
