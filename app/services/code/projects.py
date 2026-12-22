"""Project lookup, serializers and the task timeline ("task chat") shared by every part of the coding agent."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from sqlalchemy import func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.chat import Project
from app.models.code_models import CodeChangeSet, CodeRun, CodeTaskEvent, CodeVersion
from app.models.system import CodeTask
from app.services.realtime import sync

logger = logging.getLogger(__name__)

T = TypeVar("T")

ACTIVE_STATUSES = ("queued", "planning", "writing", "awaiting", "applying", "testing", "fixing")
FINAL_STATUSES = ("done", "failed", "stopped", "interrupted", "declined", "expired")


async def retry_locked(fn: Callable[[], Awaitable[T]], attempts: int = 7) -> T:
    """Re-run a short unit of database work when SQLite reports "database is locked" (one writer at a time;
    a read-then-write transaction loses against a concurrent commit). PostgreSQL never needs the retry."""
    for attempt in range(attempts):
        try:
            return await fn()
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            await asyncio.sleep(0.04 * (2 ** attempt))
    raise RuntimeError("unreachable")


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


async def get_project(db: AsyncSession, ident: Any) -> Project:
    """A project by id, slug or (case-insensitive) name. Raises LookupError."""
    project: Project | None = None
    if isinstance(ident, int) or (isinstance(ident, str) and ident.strip().isdigit()):
        project = await db.get(Project, int(ident))
    if project is None and isinstance(ident, str) and ident.strip():
        key = ident.strip()
        project = (await db.execute(select(Project).where(or_(Project.slug == key.lower(),
                                                              func.lower(Project.name) == key.lower()))
                                    .limit(1))).scalar_one_or_none()
    if project is None:
        raise LookupError(f"project not found: {str(ident)[:80]}")
    return project


def project_info(p: Project) -> dict[str, Any]:
    return {"id": p.id, "name": p.name, "slug": p.slug, "description": p.description or "", "color": p.color,
            "archived": p.archived, "folder": f"projects/{p.slug}"}


def task_meta(task: CodeTask) -> dict[str, Any]:
    return dict((task.plan or {}).get("meta") or {})


def set_task_meta(task: CodeTask, **updates: Any) -> None:
    plan = dict(task.plan or {})
    meta = dict(plan.get("meta") or {})
    meta.update(updates)
    plan["meta"] = meta
    task.plan = plan  # reassign: JSON columns only notice new objects


def task_dict(t: CodeTask) -> dict[str, Any]:
    meta = task_meta(t)
    plan = {k: v for k, v in (t.plan or {}).items() if k != "meta"}
    return {"id": t.id, "project_id": t.project_id, "prompt": t.prompt, "status": t.status, "plan": plan,
            "effort": meta.get("effort", "medium"), "step": meta.get("step", 0), "max_steps": meta.get("max_steps"),
            "start_version_id": meta.get("start_version_id"), "retry_of": meta.get("retry_of"),
            "chat_id": meta.get("chat_id"), "has_image": bool(meta.get("image")), "provider": meta.get("provider"),
            "job_id": t.job_id, "approval_id": t.approval_id, "summary": t.summary or "",
            "changes": t.changes or [], "runs": t.runs or [],
            "created_at": iso(t.created_at), "updated_at": iso(t.updated_at), "started_at": iso(t.started_at)}


def event_dict(e: CodeTaskEvent) -> dict[str, Any]:
    return {"id": e.id, "task_id": e.task_id, "project_id": e.project_id, "kind": e.kind, "title": e.title,
            "data": e.data or {}, "created_at": iso(e.created_at)}


def change_dict(c: CodeChangeSet, *, with_content: bool = False) -> dict[str, Any]:
    files = c.files or []
    out = {"id": c.id, "task_id": c.task_id, "project_id": c.project_id, "step": c.step, "status": c.status,
           "files": [{"path": f.get("path"), "bytes": len(f.get("content", "").encode("utf-8"))} for f in files],
           "deletes": c.deletes or [], "commands": c.commands or [], "checks": c.checks or {},
           "selected": c.selected, "approval_id": c.approval_id, "version_id": c.version_id,
           "diff": c.diff or "", "created_at": iso(c.created_at)}
    if with_content:
        out["contents"] = files
    return out


def run_dict(r: CodeRun, *, with_output: bool = True) -> dict[str, Any]:
    data = {"id": r.id, "project_id": r.project_id, "task_id": r.task_id, "command": r.command, "image": r.image,
            "source": r.source, "status": r.status, "exit_code": r.exit_code, "duration_ms": r.duration_ms,
            "job_id": r.job_id, "created_at": iso(r.created_at), "finished_at": iso(r.finished_at)}
    if with_output:
        data["output"] = r.output or ""
    return data


def version_dict(v: CodeVersion) -> dict[str, Any]:
    return {"id": v.id, "project_id": v.project_id, "version_no": v.version_no, "label": v.label,
            "author": v.author, "task_id": v.task_id, "file_count": v.file_count, "total_bytes": v.total_bytes,
            "manifest_hash": v.manifest_hash, "prev_hash": v.prev_hash, "chain_hash": v.chain_hash,
            "stamp": v.stamp, "skipped": v.skipped or [], "verify_ok": v.verify_ok,
            "verified_at": iso(v.verified_at), "created_at": iso(v.created_at)}


async def add_event(task_id: int, project_id: int, kind: str, title: str, data: dict[str, Any] | None = None,
                    *, user_id: int | None = None, db: AsyncSession | None = None) -> dict[str, Any]:
    """Append one entry to the task timeline and push it to every device."""
    row = CodeTaskEvent(task_id=task_id, project_id=project_id, kind=kind[:24], title=title[:300], data=data or {})

    async def store() -> None:
        async with get_sessionmaker()() as session:
            session.add(row)
            await session.commit()

    try:
        if db is not None:
            db.add(row)
            await db.flush()
        else:
            await retry_locked(store)
    except Exception:  # the timeline must never break the task itself
        logger.exception("could not store code task event")
        return {}
    payload = event_dict(row)
    await sync(user_id, "code_event", "create", row.id, payload)
    return payload


async def push_task(task: CodeTask, *, user_id: int | None = None, action: str = "update") -> None:
    await sync(user_id, "code_task", action, task.id, task_dict(task))
