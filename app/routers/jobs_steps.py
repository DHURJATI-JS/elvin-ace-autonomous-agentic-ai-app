"""Read-only step history of one job, for the activity pill's full view ("Dynamic Island", js/core/island-panel.js).

``GET /api/jobs/{job_id}/steps`` -> the job's progressive log (its ``job_logs`` rows, oldest first, paginated with
``offset`` / ``limit``; ``debug`` lines left out) plus a short summary of the job: title, kind, lane, status,
progress, times, chat, and the model / effort when its payload names one. Messages are decrypted by the ORM and
scrubbed like terminal lines (no SQL dumps or encrypted values). A job that belongs to another user is answered
with 404, exactly like an unknown one. Nothing here changes anything; stopping a job stays
``POST /api/jobs/{job_id}/cancel`` (app/routers/core_api.py).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.jobs import Job, JobLog
from app.services.queue import scrub_error, scrub_log

router = APIRouter(prefix="/api", tags=["jobs"])

#: Log levels shown in the full view ("debug" is noise there).
SHOWN_LEVELS = ("info", "step", "warn", "error", "ok")
#: Payload keys that may be shown: which model / effort a job runs with - never prompts or other user content.
SAFE_PAYLOAD_KEYS = ("model", "engine", "effort")
MESSAGE_CHARS = 2000


def _iso(value: datetime | None) -> str | None:
    """ISO time with its zone; naive values (SQLite) are UTC, as the database stored them."""
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _epoch(value: datetime | None) -> float:
    if value is None:
        return 0.0
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


def job_summary(job: Job) -> dict[str, Any]:
    payload = job.payload if isinstance(job.payload, dict) else {}
    extra = {key: str(payload[key])[:60] for key in SAFE_PAYLOAD_KEYS
             if isinstance(payload.get(key), str | int | float) and str(payload[key]).strip()}
    return {"id": job.id, "kind": job.kind, "lane": job.lane, "title": job.title or "", "status": job.status,
            "progress": float(job.progress or 0.0), "chat_id": job.chat_id, "attempts": job.attempts,
            "error": scrub_error(job.error) if job.error else None, "created_at": _iso(job.created_at),
            "started_at": _iso(job.started_at), "finished_at": _iso(job.finished_at), **extra}


@router.get("/jobs/{job_id}/steps")
async def job_steps(job_id: str, user: CurrentUser, db: DbSession, offset: int = 0,
                    limit: int = 100) -> dict[str, Any]:
    """``{"items": [{"id", "t", "level", "source", "message"}], "offset", "limit", "next_offset", "total",
    "job": {...}}`` - the same line shape as the live ``terminal`` events, so the page merges both."""
    if not job_id or len(job_id) > 36:
        raise HTTPException(404, "job not found")
    job = await db.get(Job, job_id)
    if job is None or (job.user_id is not None and job.user_id != user.id):
        raise HTTPException(404, "job not found")
    off, lim = page_args(offset, limit, default=100, maximum=300)
    rows = (await db.execute(select(JobLog).where(JobLog.job_id == job_id, JobLog.level.in_(SHOWN_LEVELS))
                             .order_by(JobLog.id).offset(off).limit(lim + 1))).scalars().all()
    items = [{"id": r.id, "t": _epoch(r.created_at), "level": r.level, "source": r.source,
              "message": scrub_log(str(r.message or ""))[:MESSAGE_CHARS]} for r in rows[:lim]]
    return {**page(items, off, lim, len(rows) > lim), "job": job_summary(job)}
