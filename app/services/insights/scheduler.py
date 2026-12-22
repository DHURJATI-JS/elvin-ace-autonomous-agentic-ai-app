"""Daily update of news, scams and market data at ``DAILY_UPDATE_HOUR`` (local time, default 7) + "Update now".

* ``@on_startup`` spawns :func:`daily_loop` (never in tests). It sleeps in <= 5 minute slices until the next run so
  clock changes (DST, sleep/hibernate) are handled, then enqueues one ``insights.update`` background job with the
  idempotency key ``insights-daily-<date>`` - several processes or restarts never run the same day twice.
* Catch-up: when the app starts after today's run time and nothing succeeded since then (or the database has never
  been filled) an update is queued right away.
* "Update now" (button / ``news.update`` tool) queues the same job immediately; while one is queued or running a
  second request returns the running job instead of starting another.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.config import env
from app.db.session import get_sessionmaker
from app.models.jobs import Job
from app.services.insights.common import aware, iso, utcnow
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

STATUS_KEY = "insights.update_status"
JOB_KIND = "insights.update"
SLICE_S = 300


def daily_hour() -> int:
    try:
        hour = int(env("DAILY_UPDATE_HOUR", 7, int))
    except (TypeError, ValueError):
        hour = 7
    return max(0, min(23, hour))


def next_run(now: datetime, hour: int) -> datetime:
    """Next scheduled run strictly after ``now`` (local wall-clock time; naive or aware, kept as given)."""
    hour = max(0, min(23, int(hour)))
    candidate = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def last_scheduled(now: datetime, hour: int) -> datetime:
    """The most recent scheduled run time at or before ``now``."""
    return next_run(now, hour) - timedelta(days=1)


def seconds_until(now: datetime, hour: int) -> float:
    return max(0.0, (next_run(now, hour) - now).total_seconds())


def needs_catch_up(now_local: datetime, hour: int, last_ok_local: datetime | None) -> bool:
    """True when the run of the current schedule period was missed (or nothing was ever fetched)."""
    if last_ok_local is None:
        return True
    return last_ok_local < last_scheduled(now_local, hour)


async def get_status() -> dict[str, Any]:
    from app.services.settings_store import get_setting

    async with get_sessionmaker()() as db:
        status = await get_setting(db, STATUS_KEY, {}) or {}
        running = (await db.execute(select(Job.id, Job.status, Job.progress).where(
            Job.kind == JOB_KIND, Job.status.in_(("queued", "running"))).order_by(Job.created_at.desc())
            .limit(1))).first()
    now_local = datetime.now()
    nxt = next_run(now_local, daily_hour())
    return {**status, "hour": daily_hour(), "next_run": nxt.astimezone().isoformat(),
            "running_job": {"id": running[0], "status": running[1], "progress": running[2]} if running else None}


async def save_status(result: dict[str, Any], *, reason: str, ok: bool) -> None:
    from app.services.settings_store import get_setting, set_setting

    async with get_sessionmaker()() as db:
        status = dict(await get_setting(db, STATUS_KEY, {}) or {})
        now = iso(utcnow())
        status.update({"last_run": now, "last_reason": reason, "last_result": result})
        if ok:
            status["last_ok"] = now
        await set_setting(db, STATUS_KEY, status)
        await db.commit()


async def active_update_job() -> str | None:
    async with get_sessionmaker()() as db:
        return (await db.execute(select(Job.id).where(Job.kind == JOB_KIND, Job.status.in_(("queued", "running")))
                                 .order_by(Job.created_at.desc()).limit(1))).scalar()


async def enqueue_update(*, reason: str = "manual", categories: list[str] | None = None, user_id: int | None = None,
                         idempotency_key: str | None = None, market: bool = True) -> tuple[str, bool]:
    """Queue an update (background lane). Returns (job_id, created) - an already active job is reused."""
    from app.services.queue import enqueue

    existing = await active_update_job()
    if existing:
        return existing, False
    title = {"daily": "Daily update: news, scams & market", "catch-up": "Catch-up update: news, scams & market"}.get(
        reason, "Update news, scams & market")
    job_id = await enqueue(JOB_KIND, {"categories": categories or ["news", "scam", "market"], "market": market,
                                      "reason": reason}, title=title, lane="background", user_id=user_id,
                           idempotency_key=idempotency_key)
    return job_id, True


async def _last_ok_local() -> datetime | None:
    from app.services.settings_store import get_setting

    async with get_sessionmaker()() as db:
        status = await get_setting(db, STATUS_KEY, {}) or {}
    raw = status.get("last_ok")
    if not raw:
        return None
    try:
        return aware(datetime.fromisoformat(raw)).astimezone().replace(tzinfo=None)  # type: ignore[union-attr]
    except ValueError:
        return None


async def daily_loop() -> None:
    await asyncio.sleep(20)  # let the app finish starting (workers, embeddings)
    try:
        now = datetime.now()
        if needs_catch_up(now, daily_hour(), await _last_ok_local()):
            stamp = last_scheduled(now, daily_hour()).strftime("%Y-%m-%d")
            await enqueue_update(reason="catch-up", idempotency_key=f"insights-daily-{stamp}")
            logger.info("insights: catch-up update queued")
    except Exception:
        logger.exception("insights catch-up failed")
    while True:
        target = next_run(datetime.now(), daily_hour())
        while True:
            wait = (target - datetime.now()).total_seconds()
            if wait <= 0:
                break
            await asyncio.sleep(min(wait, SLICE_S))
            if daily_hour() != target.hour:  # the hour was changed: recompute
                target = next_run(datetime.now() - timedelta(seconds=1), daily_hour())
        try:
            await enqueue_update(reason="daily", idempotency_key=f"insights-daily-{target:%Y-%m-%d}")
            logger.info("insights: daily update queued for %s", target)
        except Exception:
            logger.exception("insights daily update could not be queued")
        await asyncio.sleep(61)


@on_startup
async def _start_daily_scheduler(settings: Any) -> None:
    if getattr(settings, "is_test", False):
        return
    if not env("INSIGHTS_SCHEDULER", True, bool):
        logger.info("insights: daily scheduler disabled (INSIGHTS_SCHEDULER=false)")
        return
    spawn(daily_loop(), "insights-daily-update")
    logger.info("insights: daily update scheduled at %02d:00 local time", daily_hour())

