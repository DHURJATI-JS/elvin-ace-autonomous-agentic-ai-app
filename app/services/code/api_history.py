"""Version-history switch of a project (included by app/routers/code.py).

On by default. Turning it off needs an explicit confirmation (``confirm: true``, asked in a UI dialog) and never
deletes a version; deleting the existing versions is a separate second choice that needs the account password and
the typed word DELETE, and is refused while Elvin works on the project (its task needs the starting version).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.system import CodeTask
from app.services.admin_auth import password_ok
from app.services.code import versions
from app.services.code.projects import ACTIVE_STATUSES
from app.services.code.web import project_or_404
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["code"])


class HistoryBody(BaseModel):
    enabled: bool
    confirm: bool = False  # turning history OFF must have been confirmed in the dialog


class DeleteVersionsBody(BaseModel):
    password: str = Field(default="", max_length=1024)
    confirm: str = Field(default="", max_length=20)  # the typed word DELETE


@router.get("/api/code/projects/{project_id}/history-setting")
async def history_get(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    return await versions.history_setting(db, project)


@router.post("/api/code/projects/{project_id}/history-setting")
async def history_set(project_id: int, body: HistoryBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    before = await versions.history_setting(db, project)
    if not body.enabled and not body.confirm:
        raise HTTPException(400, "Turning version history off needs your confirmation - nothing was changed.")
    await versions.set_history_enabled(db, project, body.enabled)
    version = None
    if body.enabled and not before["enabled"]:
        version, _ = await versions.snapshot(db, project, label="version history turned on", author="user")
    data = await versions.history_setting(db, project)
    await audit("code.history_on" if body.enabled else "code.history_off", f"project:{project.id}",
                {"versions_kept": data["versions"]})
    await sync(user.id, "code_history", "update", project.id, {"project_id": project.id, **data})
    if version is not None:
        await sync(user.id, "code_version", "create", version.id, {"project_id": project.id})
    if body.enabled:
        message = "Version history is on: every save and approved step is a timestamped version again."
    else:
        message = (f"Version history is off. The {data['versions']} existing version(s) are kept; only safety copies "
                   "(task start, before restores and deletions) are still saved.")
    return {**data, "message": message}


@router.post("/api/code/projects/{project_id}/versions/delete-all")
async def history_delete_versions(project_id: int, body: DeleteVersionsBody, user: CurrentUser,
                                  db: DbSession) -> dict[str, Any]:
    """The explicit second choice: delete every existing version (needs the password and the word DELETE)."""
    project = await project_or_404(db, project_id)
    if await versions.history_enabled(db, project):
        raise HTTPException(409, "Turn version history off first - existing versions are only deleted as a second, "
                                 "explicit choice.")
    if body.confirm.strip().upper() != "DELETE":
        raise HTTPException(400, "Type DELETE to confirm - no version was deleted.")
    if not await password_ok(db, user.id, body.password):
        await audit("code.versions_delete_refused", f"project:{project.id}", {"reason": "wrong password"})
        raise HTTPException(403, "Wrong password - no version was deleted.")
    active = int((await db.execute(select(func.count()).select_from(CodeTask).where(
        CodeTask.project_id == project.id, CodeTask.status.in_(ACTIVE_STATUSES)))).scalar_one())
    if active:
        raise HTTPException(409, "Elvin is working on this project - stop the task first (it needs its starting "
                                 "version). No version was deleted.")
    await db.commit()
    deleted = await versions.delete_all_versions(db, project)
    await audit("code.versions_deleted", f"project:{project.id}", {"deleted": deleted})
    await sync(user.id, "code_version", "delete", None, {"project_id": project.id, "all": True})
    await sync(user.id, "code_history", "update", project.id, {"project_id": project.id, "enabled": False,
                                                               "versions": 0})
    return {"ok": True, "deleted": deleted,
            "message": f"{deleted} version(s) deleted. The project files themselves were not touched."}
