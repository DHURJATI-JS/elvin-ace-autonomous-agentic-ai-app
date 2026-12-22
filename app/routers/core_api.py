"""Core JSON APIs used by every page: queue, jobs, terminal, notifications, approvals, features, presence."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.approvals import Approval
from app.models.jobs import Job, JobLog
from app.models.productivity import Notification
from app.services import approvals as approvals_svc
from app.services.admin_auth import password_ok
from app.services.model_manager import get_manager
from app.services.notifications import link_for
from app.services.queue import cancel, queue_stats, scrub_error
from app.services.realtime import presence_list, sync

router = APIRouter(prefix="/api", tags=["core"])
ROUTER_ORDER = 20


def _job(j: Job) -> dict[str, Any]:
    return {"id": j.id, "kind": j.kind, "lane": j.lane, "title": j.title, "status": j.status, "progress": j.progress,
            "attempts": j.attempts, "max_attempts": j.max_attempts, "chat_id": j.chat_id,
            # never SQL text or encrypted values in what devices see; the raw error stays in the server log
            "error": scrub_error(j.error) if j.error else None,
            "created_at": j.created_at.isoformat() if j.created_at else None,
            "started_at": j.started_at.isoformat() if j.started_at else None,
            "finished_at": j.finished_at.isoformat() if j.finished_at else None}


@router.get("/queue")
async def get_queue(user: CurrentUser) -> dict[str, Any]:
    return await queue_stats()


@router.get("/jobs")
async def list_jobs(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30, status: str = "") -> dict:
    off, lim = page_args(offset, limit)
    stmt = select(Job)
    if status:
        stmt = stmt.where(Job.status.in_(status.split(",")))
    rows = (await db.execute(stmt.order_by(Job.created_at.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([_job(j) for j in rows[:lim]], off, lim, len(rows) > lim)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    data = _job(job)
    data["result"] = job.result
    return data


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, user: CurrentUser) -> dict[str, Any]:
    ok = await cancel(job_id)
    return {"ok": ok}


@router.get("/terminal")
async def terminal_lines(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 80,
                         job_id: str = "", level: str = "") -> dict[str, Any]:
    """The terminal's lines, newest first (``level`` = step | warn | error ...: only those)."""
    off, lim = page_args(offset, limit, default=80, maximum=300)
    stmt = select(JobLog)
    if job_id:
        stmt = stmt.where(JobLog.job_id == job_id)
    if level:
        stmt = stmt.where(JobLog.level == level[:10])
    rows = (await db.execute(stmt.order_by(JobLog.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    items = [{"id": r.id, "t": r.created_at.timestamp() if r.created_at else 0, "level": r.level,
              "source": r.source, "job_id": r.job_id, "message": r.message} for r in rows[:lim]]
    return page(items, off, lim, len(rows) > lim)


@router.get("/notifications")
async def list_notifications(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20,
                             unread: bool = False) -> dict[str, Any]:
    """Unread ones first, then the newest (``unread=true``: only those). ``link`` is always a page to open.
    ``waiting``: how many requests wait for a decision (the bell shows them above the notifications)."""
    off, lim = page_args(offset, limit)
    stmt = select(Notification)
    if unread:
        stmt = stmt.where(Notification.read.is_(False))
    newest = (Notification.created_at.desc(), Notification.id.desc())  # a repeated message moves up (notifications.py)
    rows = (await db.execute(stmt.order_by(Notification.read, *newest).offset(off).limit(lim + 1))).scalars().all()
    unread_count = (await db.execute(select(func.count()).select_from(Notification)
                                     .where(Notification.read.is_(False)))).scalar_one()
    body = page([{"id": n.id, "kind": n.kind, "level": n.level, "title": n.title, "body": n.body,
                  "link": link_for(n.kind, n.link),
                  "read": n.read, "created_at": n.created_at.isoformat() if n.created_at else None}
                 for n in rows[:lim]], off, lim, len(rows) > lim)
    body["unread"] = int(unread_count)
    body["waiting"] = int((await db.execute(select(func.count()).select_from(Approval)
                                            .where(Approval.status == "pending"))).scalar_one())  # for a decision
    return body


class ReadBody(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=500)  # None/empty = mark every notification read


@router.post("/notifications/read")
async def mark_read(user: CurrentUser, db: DbSession, body: ReadBody | None = None) -> dict[str, Any]:
    stmt = update(Notification).values(read=True)
    if body is not None and body.ids:
        stmt = stmt.where(Notification.id.in_(body.ids))
    await db.execute(stmt)
    await db.commit()
    await sync(user.id, "notification", "read")
    return {"ok": True}


class Decision(BaseModel):
    approve: bool
    password: str = Field(default="", max_length=1024)
    confirm_text: str = Field(default="", max_length=120)
    #: of a request with ticks (preview.pick): what is still ticked; None = as it was shown
    picked: list[int] | None = Field(default=None, max_length=1000)


@router.get("/approvals")
async def list_approvals(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30,
                         status: str = "pending") -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    stmt = select(Approval)
    if status != "all":
        stmt = stmt.where(Approval.status == status)
    rows = (await db.execute(stmt.order_by(Approval.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([approvals_svc.serialize(a) for a in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/approvals/{approval_id}")
async def decide_approval(approval_id: int, body: Decision, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    appr = await db.get(Approval, approval_id)
    if appr is None:
        raise HTTPException(404, "approval not found")
    if appr.status != "pending":  # e.g. already decided on another device: never report a second "approved"
        raise HTTPException(409, f"This request was already {appr.status} - nothing more to do.")
    if body.approve and appr.requires_password and not await password_ok(db, user.id, body.password):
        raise HTTPException(403, "Wrong password - nothing was done.")
    if body.approve and appr.double_confirm and body.confirm_text.strip().upper() != "CONFIRM":
        raise HTTPException(400, "Type CONFIRM to approve this action.")
    if body.approve:
        try:
            await approvals_svc.choose(db, appr, body.picked)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    appr = await approvals_svc.decide(db, approval_id, body.approve, by="user", user_id=user.id)
    # Stand-alone approvals run their executor inside decide() and end up "executed": their follow-up job (if
    # any) must still run. The idempotency key makes it run exactly once even if an executor started it too.
    if appr.status in ("approved", "executed") and appr.job_id is None:
        await _continue(appr)
    await sync(user.id, "approval", "update", appr.id, approvals_svc.serialize(appr))
    return approvals_svc.serialize(appr)


async def _continue(appr: Approval) -> None:
    """Approvals can carry a continuation job (e.g. 'now edit the confirmed file')."""
    follow = (appr.payload or {}).get("continue")
    if isinstance(follow, dict) and follow.get("kind"):
        from app.services.queue import enqueue

        await enqueue(follow["kind"], follow.get("payload") or {}, title=follow.get("title", ""),
                      chat_id=appr.chat_id, enforce_limit=False, idempotency_key=approvals_svc.continue_key(appr))


@router.get("/features")
async def features(user: CurrentUser) -> dict[str, Any]:
    return get_manager().feature_status()


@router.get("/gpu")
async def gpu_state(user: CurrentUser) -> dict[str, Any]:
    """Who holds the GPU right now (exclusive Elvin runtime or the gateway's Gemma)."""
    from app.services.llm_router import get_router

    mgr = get_manager()
    gateway = await get_router().gateway_status()
    handover = (gateway or {}).get("gpu_handover", {})
    owner = mgr.gpu_owner or ("handed over" if handover.get("state") == "released" else "Gemma")
    return {"owner": owner, "elvin_owner": mgr.gpu_owner, "gateway": handover, "released": mgr.gpu_released}


@router.get("/presence")
async def presence(user: CurrentUser) -> list[dict[str, Any]]:
    return presence_list(user.id)
