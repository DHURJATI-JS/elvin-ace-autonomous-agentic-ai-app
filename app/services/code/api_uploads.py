"""Folder upload into a project - folder picker (``webkitdirectory``) and drag & drop (included by
app/routers/code.py). Flow and safety rules: app/services/code/uploads.py.

    POST   /api/code/projects/{id}/uploads                     announce paths + sizes -> upload id (all checked)
    POST   /api/code/projects/{id}/uploads/{upload}/files      one batch (multipart files + paths) -> ClamAV
    POST   /api/code/projects/{id}/uploads/{upload}/commit     write everything at once (journal) + one version
    DELETE /api/code/projects/{id}/uploads/{upload}            cancel (staged files deleted, nothing written)
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services.code import limits as L
from app.services.code import uploads
from app.services.code.paths import PathRefused
from app.services.code.web import project_or_404, rate_limit
from app.services.realtime import sync

router = APIRouter(tags=["code"])


class UploadItem(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    size: int = Field(ge=0, le=10 * 1024 * 1024 * 1024)


class UploadPlanBody(BaseModel):
    dest: str = Field(default="", max_length=300)
    files: list[UploadItem] = Field(min_length=1, max_length=L.UPLOAD_MAX_LISTED)


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, uploads.UploadRefused):
        return HTTPException(exc.status, str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(404, str(exc).strip("'\"") or "upload not found")
    return HTTPException(400, f"refused: {exc} - nothing was uploaded")


@router.post("/api/code/projects/{project_id}/uploads")
async def upload_plan(project_id: int, body: UploadPlanBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "folder-upload", 20)
    await db.commit()
    try:
        return await asyncio.to_thread(uploads.plan, project.id, user.id, body.dest,
                                       [item.model_dump() for item in body.files])
    except (uploads.UploadRefused, PathRefused) as exc:
        raise _refused(exc) from exc


@router.post("/api/code/projects/{project_id}/uploads/{upload_id}/files")
async def upload_batch(project_id: int, upload_id: str, user: CurrentUser, db: DbSession,
                       files: list[UploadFile] = File(...), paths: list[str] = Form(...)) -> dict[str, Any]:
    await project_or_404(db, project_id)
    await db.commit()
    if len(files) != len(paths):
        raise HTTPException(400, "every file needs its path")
    if len(files) > L.UPLOAD_BATCH_FILES:
        raise HTTPException(400, f"at most {L.UPLOAD_BATCH_FILES} files per batch")
    items: list[tuple[str, bytes]] = []
    for upload, path in zip(files, paths, strict=True):
        data = await upload.read(L.UPLOAD_MAX_FILE_BYTES + 1)
        if len(data) > L.UPLOAD_MAX_FILE_BYTES:
            raise HTTPException(413, f"{path[:160]} is larger than {L.UPLOAD_MAX_FILE_BYTES // (1024 * 1024)} MB")
        items.append((path, data))
    try:
        return await uploads.receive(upload_id, project_id, items)
    except (uploads.UploadRefused, LookupError) as exc:
        raise _refused(exc) from exc


@router.post("/api/code/projects/{project_id}/uploads/{upload_id}/commit")
async def upload_commit(project_id: int, upload_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await db.commit()
    try:
        result = await uploads.commit(db, project, upload_id)
    except (uploads.UploadRefused, LookupError) as exc:
        raise _refused(exc) from exc
    await sync(user.id, "code_file", "create", None, {"project_id": project.id, "upload": True})
    await sync(user.id, "code_version", "create", None, {"project_id": project.id})
    return result


@router.delete("/api/code/projects/{project_id}/uploads/{upload_id}")
async def upload_cancel(project_id: int, upload_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await project_or_404(db, project_id)
    return {"ok": True, "cancelled": await asyncio.to_thread(uploads.abort, upload_id, project_id)}
