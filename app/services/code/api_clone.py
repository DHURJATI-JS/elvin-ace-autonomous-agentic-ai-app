"""Clone page + API: paste a repository link, read the README/licence terms in quarantine, agree to every term,
then ClamAV scans every file before the repository becomes a project (included by app/routers/code.py)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.guards import page, page_args
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.code_models import CodeClone
from app.services.code import clone as svc
from app.services.code import limits as L
from app.services.code.web import DISCLAIMER, rate_limit

router = APIRouter(tags=["code"])

CLONE_DISCLAIMER = ("Licence summaries are not legal advice, and code that passed the virus scan can still be "
                    "unsafe - review it before you run it. Only clone code you are allowed to use.")


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(404, "clone not found")
    status = getattr(exc, "status_code", 400)
    return HTTPException(status, str(exc))


class CloneBody(BaseModel):
    url: str = Field(min_length=8, max_length=400)


class AgreeBody(BaseModel):
    agreed: list[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=100)
    project_name: str | None = Field(default=None, max_length=120)


class RetryBody(BaseModel):
    project_name: str | None = Field(default=None, max_length=120)


@router.get("/code/clone", response_class=HTMLResponse, name="code_clone_page")
async def clone_page(user: CurrentUser, selected: int | None = Query(default=None, alias="id")) -> Response:
    return render("code/clone.html", {
        "title": "Clone a repository", "selected": selected, "disclaimer": DISCLAIMER,
        "clone_disclaimer": CLONE_DISCLAIMER, "hosts": svc.ALLOWED_HOSTS,
        "limits": {"max_mb": L.CLONE_MAX_BYTES // (1024 * 1024), "max_files": L.CLONE_MAX_FILES}})


@router.get("/api/code/clones")
async def list_clones(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30,
                      status: str = "") -> dict[str, Any]:
    await svc.reconcile(db)
    off, lim = page_args(offset, limit)
    stmt = select(CodeClone)
    if status:
        stmt = stmt.where(CodeClone.status.in_([s for s in status.split(",") if s][:10]))
    rows = (await db.execute(stmt.order_by(CodeClone.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([svc.clone_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/clones")
async def create_clone(body: CloneBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await rate_limit(user.id, "clone", 6)
    try:
        row = await svc.start_clone(db, body.url, user_id=user.id)
    except svc.CloneError as exc:
        raise _http(exc) from exc
    return svc.clone_dict(row)


@router.get("/api/code/clones/{clone_id}")
async def get_clone(clone_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await svc.reconcile(db)
    row = await db.get(CodeClone, clone_id)
    if row is None:
        raise HTTPException(404, "clone not found")
    return svc.clone_dict(row, full=True)


@router.post("/api/code/clones/{clone_id}/agree")
async def agree_clone(clone_id: int, body: AgreeBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row = await svc.agree(db, clone_id, body.agreed, project_name=body.project_name, user_id=user.id)
    except (svc.CloneError, LookupError) as exc:
        raise _http(exc) from exc
    return svc.clone_dict(row, full=True)


@router.post("/api/code/clones/{clone_id}/plain")
async def plain_clone(clone_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await rate_limit(user.id, "clone-plain", 6)
    try:
        text = await svc.explain_plain(db, clone_id)
    except (svc.CloneError, svc.CloneUnavailable, LookupError) as exc:
        raise _http(exc) from exc
    return {"plain": text}


@router.post("/api/code/clones/{clone_id}/retry")
async def retry_clone(clone_id: int, user: CurrentUser, db: DbSession,
                      body: RetryBody | None = None) -> dict[str, Any]:
    await rate_limit(user.id, "clone", 6)
    try:
        row = await svc.retry(db, clone_id, project_name=body.project_name if body else None, user_id=user.id)
    except (svc.CloneError, LookupError) as exc:
        raise _http(exc) from exc
    return svc.clone_dict(row, full=True)


@router.post("/api/code/clones/{clone_id}/cancel")
async def cancel_clone(clone_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row = await svc.cancel(db, clone_id, user_id=user.id)
    except (svc.CloneError, LookupError) as exc:
        raise _http(exc) from exc
    return svc.clone_dict(row, full=True)
