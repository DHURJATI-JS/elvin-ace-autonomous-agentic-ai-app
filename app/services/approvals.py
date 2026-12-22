"""Explicit user decisions for risky actions (critical boundaries).

Everything that sends, deletes, posts, blocks, powers off, pushes to GitHub or installs a skill goes through
here. The AI (or a route) creates an approval; every device shows a dialog; the user approves (with the
password for ``requires_password``, and a second confirmation for ``double_confirm``) or declines.
Executors run only after approval::

    @approval_executor("email.send")
    async def _send(db, approval) -> dict: ...

    appr = await create_approval("email.send", "Send e-mail to Priya", "...", payload={...}, risk="medium")
    decision = await wait_for_decision(appr.id, timeout=600)   # inside a job: "approved" / "declined" / "expired"
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.services.activity import log_activity
from app.services.notifications import audit
from app.services.realtime import emit_user

logger = logging.getLogger(__name__)

Executor = Callable[[AsyncSession, Approval], Awaitable[dict[str, Any]]]
_EXECUTORS: dict[str, Executor] = {}
Teller = Callable[[Approval], str]
_TELLERS: dict[str, Teller] = {}
_WAITERS: dict[int, asyncio.Event] = {}

#: kinds that always need the account password in the dialog
PASSWORD_KINDS = {"files.purge", "project.delete_files", "system.global_reset", "device.power", "skill.delete",
                  "vault.reset", "device.local_agent"}  # device.local_agent: lets Elvin control this PC's desktop
#: kinds that need a second, explicit confirmation
DOUBLE_CONFIRM_KINDS = {"system.global_reset", "files.purge", "project.delete_files"}


def approval_executor(kind: str) -> Callable[[Executor], Executor]:
    def deco(fn: Executor) -> Executor:
        _EXECUTORS[kind] = fn
        return fn
    return deco


def approval_teller(kind: str) -> Callable[[Teller], Teller]:
    """Registers what the chat says after an approved action of this kind ran. It gets the whole approval: its preview
    is encrypted in the database, its title and its result are not, so those never quote a note or a memory."""
    def deco(fn: Teller) -> Teller:
        _TELLERS[kind] = fn
        return fn
    return deco


def told(appr: Approval) -> str:
    """The sentence for the chat ("" when the kind has none of its own)."""
    fn = _TELLERS.get(appr.kind)
    return fn(appr) if fn is not None else ""


def continue_key(appr: Approval) -> str:
    """The one follow-up job of this approval. Its number alone is not enough: after a reset (or in SQLite, when rows
    were deleted) numbers are given out again, and the follow-up of the new request would count as done."""
    made = appr.created_at
    return f"approval-continue-{appr.id}" + (f"-{made:%Y%m%d%H%M%S}" if made else "")


def has_executor(kind: str) -> bool:
    return kind in _EXECUTORS


def serialize(a: Approval) -> dict[str, Any]:
    return {"id": a.id, "kind": a.kind, "title": a.title, "summary": a.summary, "preview": a.preview,
            "risk": a.risk, "requires_password": a.requires_password, "double_confirm": a.double_confirm,
            "status": a.status, "job_id": a.job_id, "chat_id": a.chat_id, "skill": a.skill,
            "result": a.result, "created_at": a.created_at.isoformat() if a.created_at else None,
            "expires_at": a.expires_at.isoformat() if a.expires_at else None}


async def create_approval(kind: str, title: str, summary: str = "", *, payload: dict[str, Any] | None = None,
                          preview: dict[str, Any] | None = None, risk: str = "medium",
                          requires_password: bool | None = None, double_confirm: bool | None = None,
                          job_id: str | None = None, chat_id: int | None = None, skill: str | None = None,
                          ttl_s: int = 1800, user_id: int | None = None) -> Approval:
    async with get_sessionmaker()() as db:
        appr = Approval(
            kind=kind, title=title[:200], summary=summary[:4000], payload=payload or {}, preview=preview or {},
            risk=risk, requires_password=kind in PASSWORD_KINDS if requires_password is None else requires_password,
            double_confirm=kind in DOUBLE_CONFIRM_KINDS if double_confirm is None else double_confirm,
            job_id=job_id, chat_id=chat_id, skill=skill,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_s),
        )
        db.add(appr)
        await db.commit()
        await db.refresh(appr)
    _WAITERS.setdefault(appr.id, asyncio.Event())
    await emit_user(user_id, "approval", serialize(appr))
    await log_activity(f"Waiting for your approval: {title}", level="warn", source="approvals", job_id=job_id)
    return appr


async def choose(db: AsyncSession, appr: Approval, picked: list[int] | None) -> None:
    """A request with a list of ticks (``preview.pick``: "delete these songs") does only what the user left ticked.
    Nothing can be added to the list: only what the dialog showed counts. ``picked`` None: as it was shown."""
    pick = (appr.preview or {}).get("pick")
    items = pick.get("items") if isinstance(pick, dict) else None
    if not items:
        return
    wanted = {int(i["id"]) for i in items if i.get("on")} if picked is None else set(picked)
    ids = [int(i["id"]) for i in items if int(i["id"]) in wanted]
    if not ids:
        raise ValueError("Nothing is ticked: open the request and tick what is meant, or decline it.")
    appr.payload = {**(appr.payload or {}), "ids": ids}
    appr.preview = {**appr.preview, "pick": {**pick, "items": [{**i, "on": int(i["id"]) in wanted} for i in items]}}
    await db.commit()


async def decide(db: AsyncSession, approval_id: int, approve: bool, *, by: str = "user",
                 user_id: int | None = None) -> Approval:
    """Record the decision; on approval run the executor (if any). Caller checks password/double confirm."""
    appr = await db.get(Approval, approval_id)
    if appr is None:
        raise LookupError("approval not found")
    if appr.status != "pending":
        return appr
    now = datetime.now(UTC)
    exp = appr.expires_at
    if exp is not None and (exp if exp.tzinfo else exp.replace(tzinfo=UTC)) < now:
        appr.status = "expired"
    else:
        appr.status = "approved" if approve else "declined"
    appr.decided_at = now
    appr.decided_by = by[:120]
    await db.commit()
    await audit(f"approval.{appr.status}", appr.kind, {"id": appr.id, "title": appr.title}, db=None)
    if appr.status == "approved" and appr.kind in _EXECUTORS and not appr.job_id:
        # Stand-alone approvals (no job waiting) execute right here.
        await run_executor(db, appr)
    event = _WAITERS.get(appr.id)
    if event:
        event.set()
    await emit_user(user_id, "approval", serialize(appr))
    return appr


async def run_executor(db: AsyncSession, appr: Approval) -> dict[str, Any]:
    fn = _EXECUTORS.get(appr.kind)
    if fn is None:
        return {"ok": False, "error": f"no executor for {appr.kind}"}
    try:
        result = await fn(db, appr)
        appr.status = "executed"
        appr.result = result
    except Exception as exc:  # executor failures are reported, never raised into the request
        logger.exception("approval executor %s failed", appr.kind)
        appr.status = "failed"
        appr.result = {"ok": False, "error": str(exc)[:500]}
    await db.commit()
    return appr.result or {}


async def wait_for_decision(approval_id: int, timeout: float = 1800) -> str:
    """Block (inside a job) until the user decides. Returns the final status. Survives restarts by polling."""
    event = _WAITERS.setdefault(approval_id, asyncio.Event())
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, approval_id)
            if appr is None:
                return "missing"
            if appr.status != "pending":
                _WAITERS.pop(approval_id, None)
                return appr.status
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            async with get_sessionmaker()() as db:
                appr = await db.get(Approval, approval_id)
                if appr and appr.status == "pending":
                    appr.status = "expired"
                    await db.commit()
            return "expired"
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=min(5.0, remaining))
        event.clear()


async def pending(db: AsyncSession) -> list[Approval]:
    rows = (await db.execute(select(Approval).where(Approval.status == "pending")
                             .order_by(Approval.created_at.desc()).limit(50))).scalars().all()
    return list(rows)
