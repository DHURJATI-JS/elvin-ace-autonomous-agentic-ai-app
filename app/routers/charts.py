"""Visualizations (/charts): list + view pages, CRUD, stored "Ask AI" questions (answered by a queued job and
streamed to every device), spreadsheet analysis and chart-from-image jobs, file picking / uploading."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.insights import Visualization, VizQuestion
from app.services.insights import files_io
from app.services.insights import viz as viz_svc
from app.services.insights.common import DISCLAIMERS
from app.services.queue import enqueue
from app.services.realtime import sync

router = APIRouter(tags=["charts"])
ROUTER_ORDER = 61
NAV = [{"label": "Charts", "href": "/charts", "icon": "chart", "order": 40, "group": "Insights"}]


def _idem(request: Request, prefix: str) -> str | None:
    key = request.headers.get("x-idempotency-key", "").strip()
    return f"{prefix}:{key}"[:80] if key else None


# ----------------------------------------------------------------------------- pages
@router.get("/charts", response_class=HTMLResponse, name="charts_page")
async def charts_page(user: CurrentUser) -> Response:
    return render("charts/index.html", {"title": "Charts", "disclaimers": DISCLAIMERS,
                                        "kinds": viz_svc.SOURCE_KINDS,
                                        "limits": {"visualizations": LIMITS["visualizations_total"]}})


@router.get("/charts/{viz_id}", response_class=HTMLResponse, name="chart_view")
async def chart_view(viz_id: int, user: CurrentUser, db: DbSession) -> Response:
    viz = await db.get(Visualization, viz_id)
    if viz is None:
        return RedirectResponse("/charts", status_code=303)
    return render("charts/view.html", {"title": viz.title, "viz_id": viz.id, "disclaimer":
                                       viz_svc.disclaimer_for(viz.source_kind), "disclaimers": DISCLAIMERS,
                                       "limits": {"questions": LIMITS["questions_per_visualization"]}})


# ----------------------------------------------------------------------------- visualizations
class VizCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    chart: dict[str, Any]
    data: dict[str, Any] = Field(default_factory=dict)
    insight: str = Field(default="", max_length=20000)
    source_kind: str = Field(default="data", max_length=24)


class VizPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    pinned: bool | None = None
    insight: str | None = Field(default=None, max_length=20000)


class QuestionBody(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


@router.get("/api/viz")
async def api_list_viz(user: CurrentUser, db: DbSession, q: str = "", kind: str = "", pinned: bool | None = None,
                       offset: int = 0, limit: int = 24) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=24, maximum=60)
    rows, more = await viz_svc.list_viz(db, q=q, kind=kind[:24], pinned=pinned, offset=off, limit=lim)
    return page([viz_svc.viz_dict(v, questions=n) for v, n in rows], off, lim, more)


@router.get("/api/viz/{viz_id}")
async def api_get_viz(viz_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    viz = await db.get(Visualization, viz_id)
    if viz is None:
        raise HTTPException(404, "visualization not found")
    n = (await db.execute(select(func.count()).select_from(VizQuestion).where(VizQuestion.viz_id == viz_id)))\
        .scalar_one()
    out = viz_svc.viz_dict(viz, full=True, questions=int(n))
    out["disclaimer"] = viz_svc.disclaimer_for(viz.source_kind)
    return out


@router.post("/api/viz")
async def api_create_viz(body: VizCreate, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        viz = await viz_svc.create_viz(db, title=body.title, source_kind=body.source_kind, chart=body.chart,
                                       data=body.data, insight=body.insight)
    except viz_svc.SpecInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.commit()
    out = viz_svc.viz_dict(viz, full=True, questions=0)
    await sync(user.id, "viz", "create", viz.id, viz_svc.viz_dict_light(out))
    return out


@router.patch("/api/viz/{viz_id}")
async def api_patch_viz(viz_id: int, body: VizPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    viz = await db.get(Visualization, viz_id)
    if viz is None:
        raise HTTPException(404, "visualization not found")
    if body.title is not None:
        title = body.title.strip()
        if not title:
            raise HTTPException(400, "the title cannot be empty")
        viz.title = title[:200]
    if body.pinned is not None:
        viz.pinned = body.pinned
    if body.insight is not None:
        viz.insight = body.insight
    await db.commit()
    out = viz_svc.viz_dict(viz)
    await sync(user.id, "viz", "update", viz.id, out)
    return out


@router.delete("/api/viz/{viz_id}")
async def api_delete_viz(viz_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deletes the visualization AND every question/answer stored for it (the page confirms in a dialog)."""
    if await db.get(Visualization, viz_id) is None:
        raise HTTPException(404, "visualization not found")
    removed = await viz_svc.delete_viz(db, viz_id)
    await db.commit()
    await sync(user.id, "viz", "delete", viz_id)
    return {"ok": True, "questions_deleted": removed}


@router.get("/api/viz/{viz_id}/questions")
async def api_questions(viz_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                        limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=30, maximum=100)
    rows = (await db.execute(select(VizQuestion).where(VizQuestion.viz_id == viz_id)
                             .order_by(VizQuestion.id.asc()).offset(off).limit(lim + 1))).scalars().all()
    return page([viz_svc.question_dict(q) for q in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/viz/{viz_id}/questions")
async def api_ask(viz_id: int, body: QuestionBody, request: Request, user: CurrentUser,
                  db: DbSession) -> dict[str, Any]:
    text = body.question.strip()
    if len(text) < 2:
        raise HTTPException(400, "type a question")
    await spam_guard(user.id, f"viz{viz_id}:{text}")
    try:
        q = await viz_svc.add_question(db, viz_id, text)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    await db.commit()
    try:
        job_id = await enqueue("viz.ask", {"question_id": q.id, "viz_id": viz_id}, title="Answer a chart question",
                               user_id=user.id, idempotency_key=_idem(request, "vq"))
    except HTTPException:
        await db.delete(q)
        await db.commit()
        raise
    out = viz_svc.question_dict(q, job_id)
    await sync(user.id, "vizq", "create", q.id, out)
    return out


@router.delete("/api/viz/{viz_id}/questions/{question_id}")
async def api_delete_question(viz_id: int, question_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    q = await db.get(VizQuestion, question_id)
    if q is None or q.viz_id != viz_id:
        raise HTTPException(404, "question not found")
    await db.delete(q)
    await db.commit()
    await sync(user.id, "vizq", "delete", question_id, {"viz_id": viz_id})
    return {"ok": True}


# ----------------------------------------------------------------------------- files + data jobs
class FileJob(BaseModel):
    file_id: int = Field(ge=1)
    sheet: str | None = Field(default=None, max_length=120)


@router.get("/api/data/files")
async def api_files(user: CurrentUser, db: DbSession, purpose: str = "sheet", q: str = "", offset: int = 0,
                    limit: int = 30) -> dict[str, Any]:
    if purpose not in files_io.PURPOSES:
        raise HTTPException(400, "unknown purpose")
    off, lim = page_args(offset, limit, default=30, maximum=100)
    rows, more = await files_io.list_files(db, purpose, q=q, offset=off, limit=lim)
    return page([files_io.file_dict(f) for f in rows], off, lim, more)


@router.post("/api/data/upload")
async def api_upload(user: CurrentUser, db: DbSession, file: UploadFile = File(...),
                     purpose: str = Form("sheet")) -> dict[str, Any]:
    if purpose not in files_io.PURPOSES:
        raise HTTPException(400, "unknown purpose")
    limit = LIMITS["file_mb"] * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"the file is larger than {LIMITS['file_mb']} MB")
    try:
        wf = await files_io.save_upload(db, file.filename or "upload", data, purpose, user_id=user.id)
    except files_io.UploadRefused as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    await db.commit()
    out = files_io.file_dict(wf)
    await sync(user.id, "file", "create", wf.id, out)
    return out


@router.get("/api/data/files/{file_id}/download")
async def api_download(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    purpose = None
    try:
        from app.models.files import WorkspaceFile

        wf = await db.get(WorkspaceFile, file_id)
        if wf is None:
            raise LookupError("file not found")
        ext = files_io.ext_of(wf.name)
        purpose = next((p for p, exts in files_io.PURPOSES.items() if ext in exts), None)
        if purpose is None:
            raise HTTPException(404, "only spreadsheets, images and PDFs used by the insights tools are served here")
        wf, path = await files_io.get_file(db, file_id, purpose=purpose)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    return FileResponse(path, filename=wf.name, media_type=wf.mime or "application/octet-stream",
                        content_disposition_type="attachment")


async def _check_file(db: Any, file_id: int, purpose: str) -> None:
    try:
        await files_io.get_file(db, file_id, purpose=purpose)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/data/analyze")
async def api_analyze(body: FileJob, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _check_file(db, body.file_id, "sheet")
    job_id = await enqueue("data.analyze_sheet", {"file_id": body.file_id, "sheet": body.sheet},
                           title="Analyze spreadsheet", user_id=user.id, idempotency_key=_idem(request, "xl"))
    return {"job_id": job_id}


@router.post("/api/data/chart-from-image")
async def api_chart_from_image(body: FileJob, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _check_file(db, body.file_id, "image")
    job_id = await enqueue("data.chart_from_image", {"file_id": body.file_id}, title="Find a chart in an image",
                           user_id=user.id, idempotency_key=_idem(request, "img"))
    return {"job_id": job_id}
