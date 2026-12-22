"""Failsafe job queue: PostgreSQL holds the durable job record, Redis Streams dispatch it to <= 4 parallel workers.

Guarantees
* **Durable**: a job exists in the ``jobs`` table before it is dispatched; Redis only carries its id.
* **Exactly-once claim**: a worker claims with ``UPDATE ... WHERE status='queued'``; duplicate stream entries
  (re-dispatch after a crash, double clicks) are skipped harmlessly.
* **Crash recovery**: workers heartbeat every 10 s; the sweeper re-queues jobs whose heartbeat is stale
  (worker or process died), re-dispatches due retries and trims acknowledged stream entries. On startup every
  queued/stale job is dispatched again. If Redis is down the queue keeps working in-process (degraded mode).
* **Retries** with exponential backoff up to ``max_attempts`` - except for kinds with user-visible side effects
  (:data:`NO_RETRY_KINDS`: a chat turn runs tools, so re-running it repeated its actions). Every failure is logged
  as an AI-error memory with the raw error; users only ever see a short, safe reason (:func:`failure_reason`).
* **Finalizers** (:func:`register_finalizer`): when a job is stopped, fails for good or is dead-lettered, the kind's
  finalizer settles what the user sees (e.g. the chat reply leaves "thinking" with a clear reason).
* **Priority**: two lanes - ``interactive`` (chat, user actions) first, ``background`` (indexing, feeds, mail
  polling) limited to QUEUE_BACKGROUND_MAX workers so they never starve the user.
* **Back-pressure**: while ``interactive`` jobs in flight >= QUEUE_SEND_LIMIT, ``enqueue`` refuses new ones
  (HTTP 429) and every device disables its AI send buttons (Socket.IO ``queue`` event). Each user may start at
  most LIMITS['jobs_per_minute'] jobs per minute (HTTP 429 with a clear message).
* **Resource admission**: before a worker claims an AI-bound job, the resource governor
  (``app/services/resource_governor.py``) may hold it while the PC or the GPU is busy / overloaded. A held job stays
  queued (no worker waits for it) with a "Waiting for resources: …" step, and the release loop dispatches it again
  when it is admitted or its maximum wait is over. Other jobs are never held.

Writing a handler::

    @job_handler("media.image", lane="interactive", timeout_s=600)
    async def make_image(ctx: JobContext, payload: dict) -> dict:
        await ctx.step("Rendering with FLUX")
        ...
        return {"file_id": 12}
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.jobs import Job
from app.services.activity import log_activity
from app.services.realtime import emit_user
from app.services.redis_client import get_redis, mark_redis_failure, redis_usable

logger = logging.getLogger(__name__)

Handler = Callable[["JobContext", dict[str, Any]], Awaitable[dict[str, Any] | None]]
#: ``fn(job, status, user_message)``; status is "cancelled" (the user stopped it), "failed" (the handler failed
#: for good) or "dead" (dead-lettered: worker died, restart / shutdown interruption, no handler).
Finalizer = Callable[[Job, str, str], Awaitable[None]]


@dataclass
class HandlerSpec:
    fn: Handler
    lane: str
    timeout_s: int
    max_attempts: int  # effective: the handler's wish capped by the per-kind retry policy
    title: str
    declared_attempts: int = 1  # what the handler asked for


MAX_WORKERS = 4  # the owner's hard ceiling, whatever QUEUE_WORKERS says
FINAL_STATES = ("succeeded", "failed", "cancelled", "dead")
STREAM_KEEP_CHARS = 200_000

#: Kinds whose handlers have user-visible side effects (tools run, messages typed or sent, files / to-dos / media /
#: drafts created, approvals asked): a failure must never re-run the whole handler - a retried chat turn added the
#: same to-do twice. They fail once and say so; the user retries on purpose. Pure fetch / compute kinds (indexing,
#: feeds, market data, price checks, the mailbox mirror that is idempotent by Message-ID) keep their retries.
NO_RETRY_KINDS: frozenset[str] = frozenset({
    "chat.turn", "planner.continue", "media.image", "media.music", "media.auto", "office.edit",
    "office.background", "social.send", "social.block", "social.scan", "mail.ai_draft", "skills.build",
    "code.task.step", "code.task.apply", "code.run", "code.github_push", "code.github_create", "code.clone",
    "code.clone_import", "devices.diagnose", "planner.trip", "planner.plan", "planner.export",
    "estimate.from_drawing", "receipts.to_sheet", "data.analyze_sheet", "data.chart_from_image", "viz.ask",
    "products.ask", "market.advice", "market.montecarlo", "mood.today", "scam.check", "browser.page_ai",
    "guard.review", "guard.review_social",
})
_RETRY_POLICY: dict[str, int] = dict.fromkeys(NO_RETRY_KINDS, 1)

_HANDLERS: dict[str, HandlerSpec] = {}
_FINALIZERS: dict[str, list[Finalizer]] = {}
_LABELS: dict[str, str] = {}
_LOCAL_QUEUE: asyncio.Queue[str] | None = None
_WORKERS: list[asyncio.Task] = []
_SWEEPER: asyncio.Task | None = None
_RUNNING: dict[str, asyncio.Task] = {}
_CONTEXTS: dict[str, JobContext] = {}
_CURRENT: contextvars.ContextVar[JobContext | None] = contextvars.ContextVar("elvin_current_job", default=None)
_BG_SEM: asyncio.Semaphore | None = None
_STOP = asyncio.Event()
HEARTBEAT_S = 10
STALE_S = 90
GROUP = "workers"


class QueueFull(HTTPException):
    def __init__(self, stats: dict[str, Any]) -> None:
        super().__init__(status_code=429, detail=f"The AI queue is full ({stats['inflight']}/{stats['limit']}). "
                                                 "Send buttons re-enable as soon as a slot frees up.")
        self.stats = stats


class JobRateLimited(HTTPException):
    def __init__(self, limit: int) -> None:
        super().__init__(status_code=429, detail=f"Too many AI tasks started: at most {limit} per minute. "
                                                 "Wait a moment, then try again.")
        self.limit = limit


class JobCancelled(Exception):
    pass


# --------------------------------------------------------------------------- registration / policies
def retry_limit(kind: str, requested: int | None) -> int:
    """The attempts a job of ``kind`` may really use: the per-kind policy caps what the handler asked for."""
    wanted = max(1, int(requested or 1))
    cap = _RETRY_POLICY.get(kind)
    return min(wanted, cap) if cap else wanted


def set_retry_policy(kind: str, max_attempts: int | None) -> None:
    """Cap the attempts of ``kind`` (1 = never auto-retry); ``None`` removes the cap."""
    if max_attempts is None:
        _RETRY_POLICY.pop(kind, None)
    else:
        _RETRY_POLICY[kind] = max(1, int(max_attempts))
    spec = _HANDLERS.get(kind)
    if spec is not None:
        spec.max_attempts = retry_limit(kind, spec.declared_attempts)


def _allowed_attempts(job: Job) -> int:
    return retry_limit(job.kind, job.max_attempts)


def job_handler(kind: str, *, lane: str = "interactive", timeout_s: int | None = None, max_attempts: int = 2,
                title: str = "") -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _HANDLERS[kind] = HandlerSpec(fn, lane, timeout_s or get_settings().QUEUE_JOB_TIMEOUT_S,
                                      retry_limit(kind, max_attempts), title or kind, max(1, int(max_attempts or 1)))
        return fn
    return deco


def handlers() -> dict[str, HandlerSpec]:
    return dict(_HANDLERS)


def register_finalizer(kind: str, fn: Finalizer, *, label: str | None = None) -> Finalizer:
    """Run ``fn(job, status, user_message)`` when a ``kind`` job is stopped, fails for good or is dead-lettered.

    ``label`` names the job in user-facing messages ("The reply failed (database busy) - try again.")."""
    fns = _FINALIZERS.setdefault(kind, [])
    if fn not in fns:
        fns.append(fn)
    if label:
        _LABELS[kind] = label
    return fn


def finalizers(kind: str) -> list[Finalizer]:
    return list(_FINALIZERS.get(kind, ()))


async def _run_finalizers(job: Job, status: str, message: str) -> None:
    for fn in list(_FINALIZERS.get(job.kind, ())):
        try:
            await fn(job, status, message)
        except Exception:  # one broken finalizer must not hide the others
            logger.exception("finalizer %s for job %s (%s) failed", getattr(fn, "__name__", fn), job.id, job.kind)


def _stream(lane: str) -> str:
    return f"{get_settings().cache_prefix}:q:{lane}"


def _consumer(n: int) -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{n}"


# --------------------------------------------------------------------------- safe error texts
_ENC_VALUE = re.compile(r"enc\d+:[A-Za-z0-9+/=_-]{4,}")
_DRIVER_PREFIX = re.compile(r"^\s*\((?:[\w]+\.)*[\w]*(?:Error|Exception|Warning)\)\s*")
_CLASS_REPR = re.compile(r"<class '[^']{1,200}'>:?\s*")
_SQL_CUT = re.compile(r"\[SQL:|\[parameters:|\(Background on this error|\n\s*(?:DETAIL|HINT|CONTEXT|QUERY|LINE \d+):",
                      re.I)
_SQL_STATEMENT = re.compile(
    r"\b(?:SELECT\b.{0,300}?\bFROM\b|INSERT\s+INTO\b|UPDATE\s+[\w\".]+\s+SET\b|DELETE\s+FROM\b)", re.I | re.S)
_TECH_MARKERS = ("traceback (most recent", "sqlalche", 'file "', "[sql", "parameters:", "enc1:", "<class '")
_DB_BUSY = ("database is locked", "database table is locked", "deadlock", "could not serialize", "lock timeout",
            "lock_timeout", "statement timeout", "too many connections", "remaining connection slots",
            "queuepool limit", "busy")
_DB_DOWN = ("connection refused", "could not connect", "connection is closed", "server closed the connection",
            "connection was closed", "unable to open database", "connection reset", "connection does not exist")


def scrub_error(text: Any, limit: int = 300) -> str:
    """An error text without SQL statements, bound parameters, encrypted values (``enc1:…``) or driver noise -
    safe for the terminal. The raw text belongs in the server log only."""
    t = _SQL_CUT.split(str(text or ""), maxsplit=1)[0]
    t = _CLASS_REPR.sub("", t)
    t = _DRIVER_PREFIX.sub("", t)
    t = _ENC_VALUE.sub("[encrypted]", t)
    t = " ".join(t.split())
    return t[:limit]


_LOG_SQL_CUT = re.compile(r"\[SQL:|\[parameters:|\(Background on this error at:")


def scrub_log(text: str) -> str:
    """A terminal line without SQLAlchemy's statement / parameter dump and without encrypted values; everything
    else (line breaks, command output) is kept."""
    cut = _LOG_SQL_CUT.search(text)
    if cut:
        text = text[:cut.start()].rstrip()
    return _ENC_VALUE.sub("[encrypted]", text) if "enc" in text else text


def _looks_safe(text: str) -> bool:
    low = text.lower()
    return bool(text) and not _SQL_STATEMENT.search(text) and not any(m in low for m in _TECH_MARKERS)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _db_reason(exc: BaseException) -> str | None:
    module = type(exc).__module__ or ""
    if not module.startswith(("sqlalchemy", "sqlite3", "asyncpg", "aiosqlite", "psycopg")):
        return None
    low = str(exc).lower()
    if type(exc).__name__ == "TimeoutError" or any(m in low for m in _DB_BUSY):
        return "database busy"
    if type(exc).__name__ in ("InterfaceError", "DisconnectionError") or any(m in low for m in _DB_DOWN):
        return "database unavailable"
    return "database error"


def _known_reason(exc: BaseException, timeout_s: int | None) -> str | None:
    reason = _db_reason(exc)
    if reason:
        return reason
    name = type(exc).__name__
    module = type(exc).__module__ or ""
    if isinstance(exc, TimeoutError):
        if timeout_s:
            minutes = max(1, round(timeout_s / 60))
            return f"it took longer than {minutes} min" if timeout_s >= 90 else f"it took longer than {timeout_s} s"
        return "it took too long"
    if name == "LLMUnavailable":
        return "no AI model is reachable"
    if name == "StreamBroken":
        return "the AI model stopped mid-answer"
    if module.startswith("httpx"):
        return "a network request timed out" if "Timeout" in name else "network problem"
    if module.startswith("app.core.crypto"):
        return "an internal error"
    if isinstance(exc, MemoryError):
        return "out of memory"
    if isinstance(exc, PermissionError):
        return "permission denied"
    if isinstance(exc, FileNotFoundError):
        return "a file was not found"
    if isinstance(exc, ConnectionError):
        return "network problem"
    return None


def _message_reason(exc: BaseException) -> str | None:
    if isinstance(exc, HTTPException):
        text = scrub_error(exc.detail, 160)
    elif isinstance(exc, (ValueError, LookupError, RuntimeError)) and not isinstance(exc, KeyError):
        text = scrub_error(exc, 160)
    else:
        return None
    text = text.strip().rstrip(".").strip()
    if not _looks_safe(text) or len(text) < 3:
        return None
    return text if len(text) <= 140 else text[:137].rsplit(" ", 1)[0] + "…"


def failure_reason(exc: BaseException, *, timeout_s: int | None = None) -> str:
    """A short reason users may see ("database busy", "no AI model is reachable", "it took longer than 30 min"…):
    never SQL, stack traces or encrypted values."""
    for e in _chain(exc):
        reason = _known_reason(e, timeout_s)
        if reason:
            return reason
    return _message_reason(exc) or "an internal error"


def job_label(job: Job) -> str:
    title = scrub_error(job.title or "", 80)
    return _LABELS.get(job.kind) or (f"“{title}”" if title else "The task")


def user_message(job: Job, status: str, reason: str = "") -> str:
    """What the user is told when a job ends without success."""
    label = job_label(job)
    reason = reason.strip().rstrip(".")
    if status == "cancelled":
        return f"{label} was stopped by you."
    if status == "dead":
        return f"{label} was interrupted ({reason or 'it stopped unexpectedly'}) - try again."
    return f"{label} failed ({reason or 'an internal error'}) - try again."


def _raw_error(exc: BaseException, timeout_s: int) -> str:
    if isinstance(exc, TimeoutError):
        return f"timed out after {timeout_s}s"
    return f"{type(exc).__name__}: {exc}"[:1000]


# --------------------------------------------------------------------------- context
class JobContext:
    def __init__(self, job: Job) -> None:
        self.job_id = job.id
        self.kind = job.kind
        self.title = job.title
        self.payload = job.payload or {}
        self.user_id = job.user_id
        self.chat_id = job.chat_id
        self.attempt = job.attempts
        self._cancel = False
        self._delta_buf: list[str] = []
        self._delta_task: asyncio.Task | None = None
        self._streamed: list[str] = []
        self._streamed_chars = 0
        self.started = time.monotonic()

    async def log(self, message: str, level: str = "info", source: str | None = None) -> None:
        # Handlers sometimes log a raw exception: strip SQL, bound parameters and encrypted values first.
        await log_activity(scrub_log(str(message)), level=level, source=source or self.kind, job_id=self.job_id,
                           user_id=self.user_id)

    async def step(self, message: str) -> None:
        await self.log(message, level="step")

    async def progress(self, value: float, message: str | None = None) -> None:
        value = max(0.0, min(1.0, float(value)))
        async with get_sessionmaker()() as db:
            await db.execute(update(Job).where(Job.id == self.job_id).values(progress=value))
            await db.commit()
        await emit_user(self.user_id, "job.progress", {"job_id": self.job_id, "progress": value, "message": message,
                                                         "chat_id": self.chat_id})
        if message:
            await self.log(message, level="step")

    async def delta(self, text: str) -> None:
        """Stream text to the chat UI (batched ~every 60 ms)."""
        self._delta_buf.append(text)
        if self._streamed_chars < STREAM_KEEP_CHARS:
            self._streamed.append(text)
            self._streamed_chars += len(text)
        if self._delta_task is None or self._delta_task.done():
            self._delta_task = asyncio.create_task(self._flush_later())

    def streamed_text(self) -> str:
        """Everything streamed to the UI so far (finalizers keep a stopped reply's partial text)."""
        return "".join(self._streamed)

    async def _flush_later(self) -> None:
        await asyncio.sleep(0.06)
        await self.flush()

    async def flush(self) -> None:
        if not self._delta_buf:
            return
        chunk = "".join(self._delta_buf)
        self._delta_buf.clear()
        await emit_user(self.user_id, "job.delta", {"job_id": self.job_id, "chat_id": self.chat_id, "delta": chunk})

    async def event(self, name: str, data: dict[str, Any]) -> None:
        await emit_user(self.user_id, name, {"job_id": self.job_id, "chat_id": self.chat_id, **data})

    def cancelled(self) -> bool:
        return self._cancel

    def request_cancel(self) -> None:
        self._cancel = True

    def check_cancel(self) -> None:
        if self._cancel:
            raise JobCancelled()


def current_job() -> JobContext | None:
    """The job whose handler is running in this task (``None`` outside a job)."""
    return _CURRENT.get()


def streamed_text(job_id: str) -> str:
    """Text streamed by a job that is still being settled (empty when it is not running in this process)."""
    ctx = _CONTEXTS.get(job_id)
    return ctx.streamed_text() if ctx is not None else ""


# --------------------------------------------------------------------------- stats / back-pressure
def _worker_count() -> int:
    return max(1, min(MAX_WORKERS, int(get_settings().QUEUE_WORKERS or 1)))


async def queue_stats() -> dict[str, Any]:
    s = get_settings()
    async with get_sessionmaker()() as db:
        rows = (await db.execute(
            select(Job.lane, Job.status, func.count()).where(Job.status.in_(("queued", "running", "waiting")))
            .group_by(Job.lane, Job.status))).all()
    counts: dict[str, int] = {}
    for lane, status, n in rows:
        counts[f"{lane}.{status}"] = int(n)
    inflight = counts.get("interactive.queued", 0) + counts.get("interactive.running", 0)
    return {
        "workers": _worker_count(),
        "limit": s.QUEUE_SEND_LIMIT,
        "running": counts.get("interactive.running", 0) + counts.get("background.running", 0),
        "queued": counts.get("interactive.queued", 0) + counts.get("background.queued", 0),
        "interactive_running": counts.get("interactive.running", 0),
        "interactive_queued": counts.get("interactive.queued", 0),
        "background_running": counts.get("background.running", 0),
        "background_queued": counts.get("background.queued", 0),
        "inflight": inflight,
        "accepting": inflight < s.QUEUE_SEND_LIMIT,
        "redis": redis_usable() is not None,
        "held": len(_HELD),  # AI jobs waiting for resources (resource governor)
        "resources": _resources(),
        "t": time.time(),
    }


def _resources() -> dict[str, Any] | None:
    """The resource governor's level, reasons and metrics for the top bar (app/services/resource_governor.py)."""
    try:
        from app.services.resource_governor import get_governor

        return get_governor().public()
    except Exception:  # the queue's status never fails because of the governor
        logger.debug("resource governor status failed", exc_info=True)
        return None


async def broadcast_stats() -> dict[str, Any]:
    stats = await queue_stats()
    await emit_user(None, "queue", stats)
    return stats


async def can_accept() -> bool:
    return (await queue_stats())["accepting"]


async def _check_job_rate(user_id: int) -> None:
    """LIMITS['jobs_per_minute'] per user (Redis window, in-process fallback)."""
    from app.core.guards import incr_window

    limit = LIMITS["jobs_per_minute"]
    if await incr_window(f"elvin-ace:jobs:m:{user_id}", 60) > limit:
        raise JobRateLimited(limit)


# --------------------------------------------------------------------------- enqueue
async def enqueue(kind: str, payload: dict[str, Any] | None = None, *, title: str = "", lane: str | None = None,
                  chat_id: int | None = None, user_id: int | None = None, idempotency_key: str | None = None,
                  max_attempts: int | None = None, timeout_s: int | None = None, delay_s: float = 0,
                  enforce_limit: bool = True) -> str:
    """Store + dispatch a job. ``enforce_limit=False`` is for internal / already-approved follow-ups: they skip the
    interactive back-pressure and the per-user rate limit."""
    from app.services import api_scope

    spec = _HANDLERS.get(kind)
    if spec is None:
        raise ValueError(f"no handler registered for job kind {kind!r}")
    lane = lane or spec.lane
    payload = api_scope.tag(payload)  # work started from an API key's chat stays limited by its policy
    async with get_sessionmaker()() as db:
        if idempotency_key:
            existing = (await db.execute(select(Job.id).where(Job.idempotency_key == idempotency_key))).scalar()
            if existing:
                return existing  # double-submit guard: the same request returns the same job
        if lane == "interactive" and enforce_limit:
            stats = await queue_stats()
            if not stats["accepting"]:
                raise QueueFull(stats)
        if enforce_limit and user_id is not None:
            await _check_job_rate(user_id)
        job = Job(id=str(uuid.uuid4()), kind=kind, lane=lane, title=(title or spec.title)[:200], payload=payload or {},
                  chat_id=chat_id, user_id=user_id, idempotency_key=idempotency_key,
                  max_attempts=retry_limit(kind, max_attempts or spec.max_attempts),
                  timeout_s=timeout_s or spec.timeout_s,
                  not_before=datetime.now(UTC) + timedelta(seconds=delay_s) if delay_s else None)
        db.add(job)
        await db.commit()
    if not delay_s:
        await _dispatch(job.id, lane)
    await log_activity(f"Queued: {job.title}", level="info", source="queue", job_id=job.id, user_id=user_id)
    await broadcast_stats()
    return job.id


async def _dispatch(job_id: str, lane: str) -> None:
    redis = redis_usable()
    if redis is not None:
        try:
            await redis.xadd(_stream(lane), {"job": job_id}, maxlen=10000, approximate=True)
            return
        except Exception as exc:  # fall back to the in-process queue  # noqa: BLE001 - failsafe: never break the caller
            mark_redis_failure(exc)
            logger.warning("Redis XADD failed (%s): dispatching in-process", exc)
    if _LOCAL_QUEUE is not None:
        await _LOCAL_QUEUE.put(job_id)


async def _settle(job: Job, status: str, message: str, *, raw_error: str | None = None) -> None:
    """Tell every device how a job ended without success, then run the kind's finalizers (and log real errors)."""
    event: dict[str, Any] = {"job_id": job.id, "kind": job.kind, "chat_id": job.chat_id,
                             "status": "cancelled" if status == "cancelled" else "failed", "message": message}
    if status != "cancelled":
        event["error"] = message
    await emit_user(job.user_id, "job.done", event)
    await _run_finalizers(job, status, message)
    if raw_error and status != "cancelled":
        with contextlib.suppress(Exception):
            from app.services.memory import record_error

            await record_error(where=f"job:{job.kind}", error=raw_error, context={"job_id": job.id,
                                                                                 "title": job.title})


async def cancel(job_id: str) -> bool:
    now = datetime.now(UTC)
    _HELD.pop(job_id, None)  # stopped while it waited for resources
    async with get_sessionmaker()() as db:
        job = await db.get(Job, job_id)
        if job is None or job.status in FINAL_STATES:
            return False
        # Conditional transitions: a worker may claim the job at this very moment.
        res = await db.execute(update(Job).where(Job.id == job_id, Job.status.in_(("queued", "waiting")))
                               .values(status="cancelled", finished_at=now, cancel_requested=True,
                                       error="cancelled by the user")
                               .execution_options(synchronize_session=False))
        before_start = (res.rowcount or 0) == 1
        if not before_start:
            await db.execute(update(Job).where(Job.id == job_id, Job.status.not_in(FINAL_STATES))
                             .values(cancel_requested=True).execution_options(synchronize_session=False))
        await db.commit()
    ctx = _CONTEXTS.get(job_id)
    task = _RUNNING.get(job_id)
    if task is not None and (ctx is None or not ctx.cancelled()):  # a second click must not interrupt the cleanup
        if ctx is not None:
            ctx.request_cancel()
        task.cancel()
    if before_start:
        await log_activity(f"Stopped: {job.title}", level="warn", source="queue", job_id=job.id,
                           user_id=job.user_id)
        await _settle(job, "cancelled", user_message(job, "cancelled"))
    await broadcast_stats()
    return True


# --------------------------------------------------------------------------- workers
async def _claim(job_id: str, worker: str) -> Job | None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as db:
        res = await db.execute(
            update(Job).where(Job.id == job_id, Job.status == "queued")
            .where((Job.not_before.is_(None)) | (Job.not_before <= now))
            .values(status="running", worker=worker, started_at=now, heartbeat_at=now, attempts=Job.attempts + 1)
        )
        await db.commit()
        if (res.rowcount or 0) != 1:
            return None
        return await db.get(Job, job_id)


async def _heartbeat(job_id: str, ctx: JobContext, task: asyncio.Task) -> None:
    while not task.done():
        await asyncio.sleep(HEARTBEAT_S)
        try:
            async with get_sessionmaker()() as db:
                job = await db.get(Job, job_id)
                if job is None:
                    return
                job.heartbeat_at = datetime.now(UTC)
                cancel_req = job.cancel_requested
                await db.commit()
            if cancel_req and not ctx.cancelled():
                ctx.request_cancel()
                task.cancel()
        except Exception:
            logger.debug("heartbeat failed", exc_info=True)


async def _finish(job_id: str, *, status: str, result: dict[str, Any] | None = None, error: str | None = None,
                  retry_in: float | None = None) -> Job | None:
    async with get_sessionmaker()() as db:
        job = await db.get(Job, job_id)
        if job is None:
            return None
        if retry_in is not None:
            job.status = "queued"
            job.not_before = datetime.now(UTC) + timedelta(seconds=retry_in)
            job.error = error
        else:
            job.status = status
            job.result = result
            job.error = error
            job.finished_at = datetime.now(UTC)
            if status == "succeeded":
                job.progress = 1.0
        await db.commit()
        return job


async def run_job(job: Job, worker: str) -> None:
    spec = _HANDLERS.get(job.kind)
    if spec is None:
        await _finish(job.id, status="dead", error=f"no handler for {job.kind}")
        await _settle(job, "dead", user_message(job, "dead", "this kind of task is not available right now"),
                      raw_error=f"no handler for {job.kind}")
        return
    if job.cancel_requested:  # Stop was pressed while it waited for a retry / in another process
        await _finish(job.id, status="cancelled", error="cancelled by the user")
        await _settle(job, "cancelled", user_message(job, "cancelled"))
        return
    from app.services import api_scope

    ctx = JobContext(job)
    await emit_user(job.user_id, "job.start", {"job_id": job.id, "kind": job.kind, "title": job.title,
                                                 "chat_id": job.chat_id})
    await broadcast_stats()
    task = asyncio.current_task()
    beat = asyncio.create_task(_heartbeat(job.id, ctx, task))  # type: ignore[arg-type]
    _CONTEXTS[job.id] = ctx
    token = _CURRENT.set(ctx)
    try:
        result = await asyncio.wait_for(api_scope.run_job(spec.fn, ctx, job.payload or {}), timeout=job.timeout_s)
        await ctx.flush()
        await _finish(job.id, status="succeeded", result=result or {})
        await emit_user(job.user_id, "job.done", {"job_id": job.id, "kind": job.kind, "chat_id": job.chat_id,
                                                    "status": "succeeded", "result": result or {}})
        await log_activity(f"Done: {job.title} ({time.monotonic() - ctx.started:.1f}s)", level="ok",
                           source="queue", job_id=job.id, user_id=job.user_id)
    except (asyncio.CancelledError, JobCancelled):
        await ctx.flush()
        if not ctx.cancelled() and _STOP.is_set():  # the app is shutting down, nobody pressed Stop
            if job.attempts < _allowed_attempts(job):
                await _finish(job.id, status="queued", error="interrupted by a shutdown", retry_in=0)
                await log_activity(f"Paused by the shutdown: {job.title} - it resumes after the restart",
                                   level="warn", source="queue", job_id=job.id, user_id=job.user_id)
            else:
                await _finish(job.id, status="failed", error="interrupted by a shutdown")
                await log_activity(f"Interrupted by the shutdown: {job.title}", level="warn", source="queue",
                                   job_id=job.id, user_id=job.user_id)
                await _settle(job, "dead", user_message(job, "dead", "Elvin Ace was shut down"))
        else:
            await _finish(job.id, status="cancelled", error="cancelled by the user")
            await log_activity(f"Stopped: {job.title}", level="warn", source="queue", job_id=job.id,
                               user_id=job.user_id)
            await _settle(job, "cancelled", user_message(job, "cancelled"))
    except Exception as exc:
        await ctx.flush()
        raw = _raw_error(exc, job.timeout_s)
        reason = failure_reason(exc, timeout_s=job.timeout_s)
        retry = (job.attempts < _allowed_attempts(job) and not ctx.cancelled()
                 and not isinstance(exc, (ValueError, PermissionError, HTTPException)))
        logger.exception("job %s (%s) failed", job.id, job.kind)  # the raw error: server log only
        if retry:
            backoff = min(300, 5 * (2 ** (job.attempts - 1)))
            await _finish(job.id, status="queued", error=raw, retry_in=backoff)
            await log_activity(f"Retrying {job.title} in {backoff}s ({reason})", level="warn", source="queue",
                               job_id=job.id, user_id=job.user_id)
            with contextlib.suppress(Exception):
                from app.services.memory import record_error

                await record_error(where=f"job:{job.kind}", error=raw, context={"job_id": job.id,
                                                                               "title": job.title})
        else:
            await _finish(job.id, status="failed", error=raw)
            await log_activity(f"Failed: {job.title} - {reason}", level="error", source="queue", job_id=job.id,
                               user_id=job.user_id)
            await _settle(job, "failed", user_message(job, "failed", reason), raw_error=raw)
    finally:
        beat.cancel()
        _RUNNING.pop(job.id, None)
        _CONTEXTS.pop(job.id, None)
        _CURRENT.reset(token)
        await broadcast_stats()


# --------------------------------------------------------------------------- resource admission
# The resource governor (app/services/resource_governor.py) decides whether an AI job may start now. A held job stays
# "queued" in the database - no worker waits for it - and the release loop dispatches it again as soon as the governor
# admits it or its maximum wait is over. Jobs that are not AI-bound never wait here.
@dataclass
class HeldJob:
    kind: str
    lane: str
    due: float  # epoch seconds: when the job became due (created, or its not_before)
    user_id: int | None
    reason: str
    held_at: float = field(default_factory=time.monotonic)
    dispatched_at: float = 0.0  # monotonic: the release loop's last re-dispatch


_HELD: dict[str, HeldJob] = {}
_ACTIVE_AI: dict[str, str] = {}  # job id -> kind: AI jobs this process claimed and has not finished yet
_ADMIT: tuple[Any, asyncio.Lock] | None = None  # (event loop, lock): one admission at a time per process
_RELEASER: asyncio.Task | None = None
RELEASE_TICK_S = 1.0
REDISPATCH_S = 5.0


def held_jobs() -> dict[str, HeldJob]:
    """AI jobs this process holds for resources (job id -> details)."""
    return dict(_HELD)


def _admit_lock() -> asyncio.Lock:
    global _ADMIT
    loop = asyncio.get_running_loop()
    if _ADMIT is None or _ADMIT[0] is not loop:
        _ADMIT = (loop, asyncio.Lock())
    return _ADMIT[1]


def _epoch(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def _rank(lane: str, due: float) -> tuple[int, float]:
    return (0 if lane == "interactive" else 1, due)


def _ahead(job_id: str, lane: str, due: float) -> int:
    """Held AI jobs that start before this one: interactive first, then the longest-waiting."""
    mine = _rank(lane, due)
    return sum(1 for other, h in _HELD.items() if other != job_id and _rank(h.lane, h.due) < mine)


async def _peek(job_id: str) -> Any:
    async with get_sessionmaker()() as db:
        return (await db.execute(select(Job.kind, Job.lane, Job.status, Job.created_at, Job.not_before, Job.user_id,
                                        Job.payload).where(Job.id == job_id))).first()


async def _admit_and_claim(job_id: str, worker: str) -> Job | None:
    """Claim the job - unless it is an AI job the resource governor holds for now (it stays queued)."""
    from app.services.resource_governor import get_governor, is_ai_kind

    row = await _peek(job_id)
    if row is None or not is_ai_kind(row.kind) or (row.payload or {}).get("no_wait"):  # the rules do it alone
        return await _claim(job_id, worker)
    gov = get_governor()
    job: Job | None = None
    async with _admit_lock():
        row = await _peek(job_id)  # again, inside the lock: another worker may have claimed it meanwhile
        now = time.time()
        if row is None or row.status != "queued":
            _HELD.pop(job_id, None)
            return None
        if row.not_before is not None and _epoch(row.not_before) > now:
            return None  # a retry dispatched early: the sweeper sends it again when it is due
        due = max(_epoch(row.created_at), _epoch(row.not_before)) or now
        waited = max(0.0, now - due)
        decision = gov.decide(row.kind, row.lane, waited_s=waited, running_ai=len(_ACTIVE_AI),
                              ahead=_ahead(job_id, row.lane, due))
        if decision.run:
            held = _HELD.pop(job_id, None)
            job = await _claim(job_id, worker)
            if job is not None:
                _ACTIVE_AI[job.id] = job.kind
        else:
            held = _HELD.get(job_id)
            news = held is None or held.reason != decision.reason
            if held is None:
                _HELD[job_id] = HeldJob(row.kind, row.lane, due, row.user_id, decision.reason)
            else:
                held.reason = decision.reason
    if not decision.run:
        if news:  # one step line per reason, not one per re-check
            await log_activity(gov.hold_text(decision.reason), level="step", source=row.kind, job_id=job_id,
                               user_id=row.user_id)
        if held is None:
            await broadcast_stats()
        return None
    if job is not None and decision.forced:
        await log_activity(gov.forced_text(decision.reason, waited), level="warn", source=row.kind, job_id=job_id,
                           user_id=row.user_id)
    elif job is not None and held is not None:
        await log_activity(f"Resources are free again - starting (waited {int(waited)} s)", level="step",
                           source=row.kind, job_id=job_id, user_id=row.user_id)
    return job


async def release_held() -> int:
    """Dispatch the held AI jobs the governor admits now (interactive first, then the longest-waiting) or whose
    maximum wait is over; forget the ones stopped or claimed elsewhere meanwhile. Returns how many were sent."""
    if not _HELD:
        return 0
    from app.services.resource_governor import get_governor

    async with get_sessionmaker()() as db:
        states = dict((await db.execute(select(Job.id, Job.status).where(Job.id.in_(list(_HELD))))).all())
    for job_id in list(_HELD):
        if states.get(job_id) != "queued":
            _HELD.pop(job_id, None)
    gov = get_governor()
    now, mono = time.time(), time.monotonic()
    sent = 0
    for job_id, held in sorted(_HELD.items(), key=lambda kv: _rank(kv[1].lane, kv[1].due)):
        if mono - held.dispatched_at < REDISPATCH_S:
            sent += 1  # its dispatch is on the way: it takes a slot
            continue
        decision = gov.decide(held.kind, held.lane, waited_s=now - held.due, running_ai=len(_ACTIVE_AI) + sent)
        if decision.run:
            held.dispatched_at = mono
            await _dispatch(job_id, held.lane)
            sent += 1
    return sent


async def _release_loop() -> None:
    while not _STOP.is_set():
        try:
            await release_held()
        except Exception:
            logger.debug("releasing held jobs failed", exc_info=True)
        await asyncio.sleep(RELEASE_TICK_S)


async def _process(job_id: str, worker: str, lane: str) -> None:
    job = await _admit_and_claim(job_id, worker)
    if job is None:
        return
    try:
        if lane == "background" and _BG_SEM is not None:
            async with _BG_SEM:
                await _run_tracked(job, worker)
        else:
            await _run_tracked(job, worker)
    finally:
        _ACTIVE_AI.pop(job.id, None)


async def _run_tracked(job: Job, worker: str) -> None:
    task = asyncio.create_task(run_job(job, worker))
    _RUNNING[job.id] = task
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _read(redis: Any, lane: str, consumer: str, block_ms: int | None) -> list[tuple[str, str]]:
    stream = _stream(lane)
    resp = await redis.xreadgroup(GROUP, consumer, {stream: ">"}, count=1, block=block_ms)
    out = []
    for _name, entries in resp or []:
        for entry_id, fields in entries:
            job = fields.get(b"job") or fields.get("job")
            out.append((entry_id, job.decode() if isinstance(job, bytes) else job))
    return out


async def _worker_loop(n: int) -> None:
    consumer = _consumer(n)
    while not _STOP.is_set():
        redis = redis_usable()
        try:
            if redis is None:
                assert _LOCAL_QUEUE is not None
                try:
                    job_id = await asyncio.wait_for(_LOCAL_QUEUE.get(), timeout=1.0)
                except TimeoutError:
                    continue
                await _process(job_id, consumer, "interactive")
                continue
            got = await _read(redis, "interactive", consumer, None)
            lane = "interactive"
            bg_free = _BG_SEM is None or not _BG_SEM.locked()
            if not got and bg_free:
                got = await _read(redis, "background", consumer, None)
                lane = "background"
            if not got:
                got = await _read(redis, "interactive", consumer, 1000)
                lane = "interactive"
            for entry_id, job_id in got:
                try:
                    await _process(job_id, consumer, lane)
                finally:
                    with contextlib.suppress(Exception):
                        await redis.xack(_stream(lane), GROUP, entry_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
            mark_redis_failure(exc)
            logger.warning("worker %s loop error: %s", consumer, exc)
            await asyncio.sleep(1.0)


async def _ensure_groups() -> None:
    redis = redis_usable()
    if redis is None:
        return
    for lane in ("interactive", "background"):
        try:
            await redis.xgroup_create(_stream(lane), GROUP, id="0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise


async def sweep_once() -> dict[str, int]:
    """Re-queue stale running jobs, dead-letter those out of attempts, dispatch due retries / orphans. Safe to run
    from several processes (every transition is a conditional UPDATE)."""
    now = datetime.now(UTC)
    stale_before = now - timedelta(seconds=STALE_S)
    requeued = dispatched = dead = 0
    settled: list[tuple[Job, str, str, str | None]] = []
    async with get_sessionmaker()() as db:
        stale = (await db.execute(select(Job).where(Job.status == "running", Job.heartbeat_at < stale_before)
                                  .limit(50))).scalars().all()
        for job in stale:
            if job.id in _RUNNING:
                continue
            if job.cancel_requested:  # the user pressed Stop, then the worker died: never run it again
                values: dict[str, Any] = {"status": "cancelled", "finished_at": now, "error": "cancelled by the user"}
                outcome: tuple[str, str, str | None] | None = ("cancelled", user_message(job, "cancelled"), None)
            elif job.attempts >= _allowed_attempts(job):
                error = (job.error or "") + " | worker died (no heartbeat)"
                values = {"status": "failed", "finished_at": now, "error": error}
                outcome = ("dead", user_message(job, "dead", "the worker stopped responding"), error)
            else:
                values = {"status": "queued", "not_before": None}
                outcome = None
            res = await db.execute(update(Job).where(Job.id == job.id, Job.status == "running",
                                                     Job.heartbeat_at < stale_before).values(**values)
                                   .execution_options(synchronize_session=False))
            if (res.rowcount or 0) != 1:
                continue  # another process handled it meanwhile
            if outcome is None:
                requeued += 1
            else:
                dead += 1
                settled.append((job, *outcome))
        await db.commit()
        due = (await db.execute(select(Job.id, Job.lane).where(
            Job.status == "queued", (Job.not_before.is_(None)) | (Job.not_before <= now),
            Job.created_at < now - timedelta(seconds=20)).limit(100))).all()
    for job, status, message, raw in settled:
        await _settle(job, status, message, raw_error=raw)
    for job_id, lane in due:
        if job_id not in _RUNNING:
            await _dispatch(job_id, lane)
            dispatched += 1
    redis = redis_usable()
    if redis is not None:
        for lane in ("interactive", "background"):
            with contextlib.suppress(Exception):
                await redis.xautoclaim(_stream(lane), GROUP, _consumer(0), min_idle_time=STALE_S * 1000,
                                       start_id="0-0", count=50)
    if requeued or dead:
        await broadcast_stats()
    return {"requeued": requeued, "dispatched": dispatched, "dead": dead}


async def _sweeper_loop() -> None:
    while not _STOP.is_set():
        try:
            await sweep_once()
        except Exception:
            logger.debug("sweeper error", exc_info=True)
        await asyncio.sleep(15)


async def recover_on_startup() -> int:
    """Jobs that were running when the process died go back to the queue (or, when they may not run twice, are
    dead-lettered with a clear message); queued ones are dispatched again."""
    n = 0
    now = datetime.now(UTC)
    settled: list[tuple[Job, str, str, str | None]] = []
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Job).where(Job.status.in_(("running", "queued"))))).scalars().all()
        for job in rows:
            if job.cancel_requested:
                job.status = "cancelled"
                job.error = "cancelled by the user"
                job.finished_at = now
                settled.append((job, "cancelled", user_message(job, "cancelled"), None))
            elif job.status == "running":
                job.status = "queued" if job.attempts < _allowed_attempts(job) else "failed"
                if job.status == "failed":
                    job.error = "interrupted by a restart"
                    job.finished_at = now
                    settled.append((job, "dead", user_message(job, "dead", "Elvin Ace was restarted"),
                                    "interrupted by a restart"))
        await db.commit()
        queued = [(j.id, j.lane) for j in rows if j.status == "queued"]
    for job, status, message, raw in settled:
        await _settle(job, status, message, raw_error=raw)
    for job_id, lane in queued:
        await _dispatch(job_id, lane)
        n += 1
    return n


async def start_workers() -> None:
    global _LOCAL_QUEUE, _SWEEPER, _BG_SEM, _RELEASER
    if workers_alive():
        logger.info("queue: workers already running")
        return
    s = get_settings()
    _STOP.clear()
    _LOCAL_QUEUE = asyncio.Queue()
    _BG_SEM = asyncio.Semaphore(max(1, s.QUEUE_BACKGROUND_MAX))
    if get_redis() is not None:
        try:
            await _ensure_groups()
        except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
            mark_redis_failure(exc)
    recovered = await recover_on_startup()
    if recovered:
        logger.info("queue: re-dispatched %d job(s) after restart", recovered)
    count = _worker_count()
    _WORKERS.clear()
    for n in range(count):
        _WORKERS.append(asyncio.create_task(_worker_loop(n), name=f"queue-worker-{n}"))
    _SWEEPER = asyncio.create_task(_sweeper_loop(), name="queue-sweeper")
    _RELEASER = asyncio.create_task(_release_loop(), name="queue-resource-release")  # held AI jobs
    logger.info("queue: %d workers started (max %d, send limit %d)", count, MAX_WORKERS, s.QUEUE_SEND_LIMIT)


async def stop_workers() -> None:
    global _SWEEPER, _RELEASER
    _STOP.set()
    for task in [*_WORKERS, *([_SWEEPER] if _SWEEPER else []), *([_RELEASER] if _RELEASER else [])]:
        task.cancel()
    _RELEASER = None
    for task in list(_RUNNING.values()):
        task.cancel()
    with contextlib.suppress(Exception):
        await asyncio.gather(*_WORKERS, return_exceptions=True)
    _WORKERS.clear()
    _SWEEPER = None


def workers_alive() -> int:
    return sum(1 for t in _WORKERS if not t.done())
