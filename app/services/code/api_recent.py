"""The 10 most recent projects for the navigation menu (included by app/routers/code.py; the sidebar block in
base.html is filled and live-synced by static/js/pages/code-recent.js).

"Recent" = the newest of: the project row itself, its newest coding task, version and sandbox run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, select

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.chat import Project
from app.models.code_models import CodeRun, CodeVersion
from app.models.system import CodeTask
from app.services.code import limits as L
from app.services.code.projects import ACTIVE_STATUSES, iso

router = APIRouter(tags=["code"])
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@router.get("/api/code/recent-projects")
async def recent_projects(user: CurrentUser, db: DbSession, limit: int = L.RECENT_PROJECTS) -> dict[str, Any]:
    lim = max(1, min(L.RECENT_PROJECTS, int(limit)))
    rows = (await db.execute(select(Project.id, Project.name, Project.color, Project.created_at, Project.updated_at)
                             .where(Project.archived.is_(False)))).all()
    latest: dict[int, datetime] = {r.id: max(_aware(r.created_at), _aware(r.updated_at)) for r in rows}
    for model, column in ((CodeTask, CodeTask.updated_at), (CodeVersion, CodeVersion.created_at),
                          (CodeRun, CodeRun.created_at)):
        for pid, when in (await db.execute(select(model.project_id, func.max(column))
                                           .group_by(model.project_id))).all():
            if pid in latest and when is not None:
                latest[pid] = max(latest[pid], _aware(when))
    chosen = sorted(rows, key=lambda r: (latest[r.id], r.id), reverse=True)[:lim]
    ids = [r.id for r in chosen]
    active = dict((await db.execute(select(CodeTask.project_id, func.count()).where(
        CodeTask.project_id.in_(ids), CodeTask.status.in_(ACTIVE_STATUSES)).group_by(CodeTask.project_id))).all()) \
        if ids else {}
    return {"items": [{"id": r.id, "name": r.name, "color": r.color, "url": f"/code/p/{r.id}",
                       "last_activity": iso(latest[r.id]), "active": int(active.get(r.id, 0))} for r in chosen],
            "limit": lim}
