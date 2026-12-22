"""Workspace integrity: the /integrity page (a dialog the user must answer) and its API.

At startup (and on "Re-check") the workspace is compared with the database (app/services/workspace.py). While
problems remain, the access gate (app/core/access.py) sends every page here and refuses changes elsewhere with
423; /integrity and /api/integrity stay reachable. The user decides: rearrange the files back into their folders
(per the database), accept the changes, index or move out unknown files - then the gate opens.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from app.core.access import INTEGRITY
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import file_ops

router = APIRouter(tags=["integrity"])


@router.get("/integrity", response_class=HTMLResponse, name="integrity_page")
async def integrity_page(user: CurrentUser) -> Response:
    return render("integrity.html", {"title": "File check", "blocked": bool(INTEGRITY.get("blocked"))})


@router.get("/api/integrity")
async def api_integrity(user: CurrentUser) -> dict[str, Any]:
    return {"blocked": bool(INTEGRITY.get("blocked")), "report": INTEGRITY.get("report")}


@router.post("/api/integrity/recheck")
async def api_recheck(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Compare disk and database again now (interrupted writes are recovered first)."""
    user_id = user.id
    report = await file_ops.run_check(db, user_id=user_id)
    return {"blocked": report["blocked"], "report": report}


class ResolveBody(BaseModel):
    mode: Literal["rearrange", "accept", "custom"] = "rearrange"
    moved: Literal["rearrange", "accept"] | None = None
    changed: Literal["keep", "revert"] | None = None
    missing: Literal["restore", "forget"] | None = None
    unknown: Literal["file", "index", "quarantine"] | None = None


@router.post("/api/integrity/resolve")
async def api_resolve(body: ResolveBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Apply the user's confirmed decision; returns the per-file results and the fresh report."""
    user_id = user.id
    choices = {k: v for k, v in {"moved": body.moved, "changed": body.changed, "missing": body.missing,
                                 "unknown": body.unknown}.items() if v}
    return await file_ops.resolve_integrity(db, mode=None if body.mode == "custom" else body.mode, choices=choices,
                                            user_id=user_id)
