"""Bug Hunt page + JSON API (included by app/routers/code.py)."""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.code_models import CodeBugHunt
from app.services.code import bughunt, cloud_llm
from app.services.code import limits as L
from app.services.code.paths import PathRefused
from app.services.code.web import project_or_404, project_page, rate_limit
from app.services.queue import cancel
from app.services.realtime import sync

router = APIRouter(tags=["code"])


class HuntBody(BaseModel):
    folder: str = Field(default="", max_length=400)
    use_llm: bool = True
    route: str = Field(default="code", pattern="^(code|code_heavy|general|cloud_claude|cloud_openai)$")
    #: the user agreed to send the code to the picked cloud reviewer for THIS run (never remembered)
    cloud_consent: bool = False


def _route_options() -> list[dict[str, Any]]:
    gpu: dict[str, Any] = {"available": True, "reason": ""}
    with contextlib.suppress(Exception):
        from app.services.model_manager import get_manager

        gpu = get_manager().feature_status().get("code_gpu") or gpu
    out = []
    for value, label in bughunt.ROUTES.items():
        note = ""
        if value == "code_heavy" and not gpu.get("available", True):
            note = f" - not available ({gpu.get('reason') or 'not configured'}), falls back to Docker Qwen"
        out.append({"value": value, "label": label + note, "cloud": False})
    for info in cloud_llm.available():  # only offered while an API key is configured
        out.append({"value": info["route"], "label": info["label"], "cloud": True, "host": info["host"],
                    "company": info["company"]})
    return out


async def _hunt_or_404(db: Any, hunt_id: int) -> CodeBugHunt:
    hunt = await db.get(CodeBugHunt, hunt_id)
    if hunt is None:
        raise HTTPException(404, "bug hunt not found")
    return hunt


@router.get("/code/p/{project_id}/bughunt", response_class=HTMLResponse, include_in_schema=False)
async def bughunt_page(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    limits = {"files": L.BUGHUNT_MAX_FILES, "mb": L.BUGHUNT_MAX_BYTES // (1024 * 1024),
              "llm_files": L.BUGHUNT_LLM_MAX_FILES, "llm_mb": round(L.BUGHUNT_LLM_MAX_BYTES / (1024 * 1024), 1),
              "parallel": L.BUGHUNT_PARALLEL, "findings": L.BUGHUNT_MAX_FINDINGS, "kept": L.BUGHUNT_RUNS_KEPT}
    return project_page("code/bughunt.html", project, "bughunt", "Bug Hunt",
                        {"routes": _route_options(), "limits": limits})


@router.get("/api/code/projects/{project_id}/bughunts")
async def list_hunts(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                     limit: int = 20) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=20, maximum=100)
    rows = (await db.execute(select(CodeBugHunt).where(CodeBugHunt.project_id == project_id)
                             .order_by(CodeBugHunt.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([bughunt.hunt_dict(h) for h in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/bughunts")
async def create_hunt(project_id: int, body: HuntBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "bughunt", 6)
    try:
        hunt = await bughunt.start(db, project, folder=body.folder, use_llm=body.use_llm, route=body.route,
                                   user_id=user.id, cloud_consent=body.cloud_consent)
    except (PathRefused, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return bughunt.hunt_dict(hunt)


@router.get("/api/code/bughunts/{hunt_id}")
async def get_hunt(hunt_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return bughunt.hunt_dict(await _hunt_or_404(db, hunt_id), with_findings=True)


@router.get("/api/code/bughunts/{hunt_id}/csv")
async def hunt_csv(hunt_id: int, user: CurrentUser, db: DbSession) -> Response:
    hunt = await _hunt_or_404(db, hunt_id)
    filename = f"bughunt-{hunt.project_id}-{hunt.id}.csv"
    return Response("﻿" + bughunt.to_csv(hunt), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "Cache-Control": "no-store"})


@router.delete("/api/code/bughunts/{hunt_id}")
async def delete_hunt(hunt_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting asks for confirmation in the UI first; a running hunt is stopped before it is removed."""
    hunt = await _hunt_or_404(db, hunt_id)
    if hunt.status in ("queued", "running") and hunt.job_id:
        await cancel(hunt.job_id)
    await db.delete(hunt)
    await db.commit()
    await sync(user.id, "code_bughunt", "delete", hunt_id)
    return {"ok": True}
