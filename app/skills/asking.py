"""One way for a tool to ask the user before it acts: the dialog opens, and nothing happens until they approve.

In a job (a skill's handler) the tool waits for the decision and runs the action right after it. From a chat the request
is left open (``pending_approval``): the action runs when the user approves, then the rest of the plan goes on and the
chat says what happened (``ctx.extra["continue"]``, app/services/planner.py).
"""

from __future__ import annotations

from typing import Any

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.services.approvals import create_approval, run_executor, wait_for_decision
from app.skills.tools import ToolContext

__all__ = ["WAIT_S", "ask_user"]

WAIT_S = 900  # how long a running job waits for the decision


async def ask_user(ctx: ToolContext, kind: str, title: str, summary: str, payload: dict[str, Any],
                   preview: dict[str, Any], *, risk: str, skill: str, extra: dict[str, Any] | None = None,
                   requires_password: bool | None = None) -> dict[str, Any]:
    """Create the approval ``kind`` (its executor does the work); see the module text."""
    extra = extra or {}
    common: dict[str, Any] = {"preview": preview, "risk": risk, "chat_id": ctx.chat_id, "skill": ctx.skill or skill,
                              "user_id": ctx.user_id, "requires_password": requires_password}
    if ctx.job_id:
        approval = await create_approval(kind, title, summary, payload=payload, job_id=ctx.job_id, **common)
        await ctx.say(f"Waiting for your confirmation: {title}")
        status = await wait_for_decision(approval.id, timeout=WAIT_S)
        if status != "approved":
            return {"ok": False, "approval_id": approval.id, "status": status,
                    "error": f"The user did not approve ({status}) - nothing was done.", **extra}
        async with get_sessionmaker()() as db:
            fresh = await db.get(Approval, approval.id)
            result = await run_executor(db, fresh) if fresh is not None else {"ok": False, "error": "approval gone"}
        return {"ok": bool(result.get("ok")), "approval_id": approval.id,
                "status": "executed" if result.get("ok") else "failed", "result": result,
                **({"message": result["message"]} if result.get("message") else {}), **extra}
    follow = ctx.extra.get("continue") if isinstance(ctx.extra, dict) else None
    if isinstance(follow, dict) and follow.get("kind"):
        payload = {**payload, "continue": follow}
    approval = await create_approval(kind, title, summary, payload=payload, **common)
    return {"ok": False, "pending_approval": True, "approval_id": approval.id,
            "message": "Waiting for the user's decision in the dialog - nothing happens until they approve.", **extra}
