"""Tracked fire-and-forget tasks (embeddings, titles, usage rows...). Tracking keeps them from being garbage
collected mid-flight, logs their failures, and lets shutdown wait for them: ``await wait_all()``.

In tests (APP_ENV=test, SQLite) the coroutines are deferred and run one after another by ``wait_all()`` so they
never write concurrently with the job that spawned them (SQLite allows one writer; PostgreSQL does not care).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)
_TASKS: set[asyncio.Task] = set()
_DEFERRED: list[Coroutine[Any, Any, Any]] = []


def _deferred_mode() -> bool:
    from app.core.config import get_settings

    s = get_settings()
    return s.is_test and s.is_sqlite


def spawn(coro: Coroutine[Any, Any, Any], name: str | None = None) -> asyncio.Task | None:
    if _deferred_mode():
        _DEFERRED.append(coro)
        return None
    task = asyncio.ensure_future(coro)
    if name:
        task.set_name(name)
    _TASKS.add(task)

    def _done(t: asyncio.Task) -> None:
        _TASKS.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("background task %s failed: %s", t.get_name(), t.exception())

    task.add_done_callback(_done)
    return task


async def wait_all(timeout: float = 30.0) -> None:
    while _DEFERRED:
        coro = _DEFERRED.pop(0)
        try:
            await coro
        except Exception as exc:  # same policy as live tasks: log, never raise into the caller  # noqa: BLE001 - failsafe: never break the caller
            logger.warning("deferred background task failed: %s", exc)
    loop = asyncio.get_running_loop()
    pending = [t for t in _TASKS if not t.done() and t.get_loop() is loop]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


def discard_deferred() -> None:
    """Close coroutines that were never run (end of a test)."""
    while _DEFERRED:
        _DEFERRED.pop().close()
