"""Startup / shutdown orchestration for Elvin Ace (called from app.main.lifespan).

Feature modules register extra background tasks with ``@on_startup`` (they receive the settings) and
``@on_shutdown``; failures are logged and never stop the app from serving.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_STARTUP: list[Callable[[Any], Awaitable[None]]] = []
_SHUTDOWN: list[Callable[[], Awaitable[None]]] = []
_TASKS: list[asyncio.Task] = []


def on_startup(fn: Callable[[Any], Awaitable[None]]) -> Callable[[Any], Awaitable[None]]:
    _STARTUP.append(fn)
    return fn


def on_shutdown(fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    _SHUTDOWN.append(fn)
    return fn


def spawn(coro: Awaitable[Any], name: str) -> asyncio.Task:
    """Start a long-running background task that is cancelled on shutdown."""
    task = asyncio.ensure_future(coro)
    task.set_name(name)
    _TASKS.append(task)
    return task


async def before_serving(db: AsyncSession) -> None:
    from app.services.admin_auth import ensure_admin, refresh_blocklist

    await ensure_admin(db)
    await refresh_blocklist(db)
    try:
        from app.services.workspace import ensure_layout, startup_integrity_check

        ensure_layout()
        await startup_integrity_check(db)
    except Exception:
        logger.exception("workspace integrity check failed")


async def start_background(settings: Any) -> None:
    if settings.is_test:
        return
    from app.services.model_manager import get_manager
    from app.services.queue import start_workers

    with contextlib.suppress(Exception):
        await get_manager().start()
    if settings.QUEUE_RUN_WORKERS:
        try:
            await start_workers()
        except Exception:
            logger.exception("queue workers failed to start")
    # Hooks run as background tasks: slow work (embedding skills/knowledge, catch-up feeds...) must never delay
    # serving pages. Each hook's failure is logged and isolated.
    for fn in _STARTUP:
        spawn(_run_hook(fn, settings), f"startup:{getattr(fn, '__module__', '?')}.{getattr(fn, '__name__', '?')}")


async def _run_hook(fn: Callable[[Any], Awaitable[None]], settings: Any) -> None:
    try:
        await fn(settings)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("startup hook %s failed", getattr(fn, "__name__", fn))


async def stop_background() -> None:
    from app.services.llm_router import close_router
    from app.services.model_manager import get_manager
    from app.services.queue import stop_workers

    for fn in _SHUTDOWN:
        with contextlib.suppress(Exception):
            await fn()
    for task in _TASKS:
        task.cancel()
    with contextlib.suppress(Exception):
        await stop_workers()
    with contextlib.suppress(Exception):
        await get_manager().shutdown()
    with contextlib.suppress(Exception):
        await close_router()
