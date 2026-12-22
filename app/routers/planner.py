"""Planner (/planner: trip, day, study and business plans - visual, editable, exportable) and the cost estimator
(/estimator: machine drawings -> low/likely/high cost with sources; receipts -> spreadsheet)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.insights import Plan
from app.services.currency import default_currency
from app.services.insights import files_io, trips
from app.services.insights.common import DISCLAIMERS
from app.services.queue import enqueue
from app.services.realtime import sync

router = APIRouter(tags=["planner"])
ROUTER_ORDER = 62
NAV = [
    {"label": "Planner", "href": "/planner", "icon": "map", "order": 30, "group": "Life"},
    {"label": "Cost estimator", "href": "/estimator", "icon": "scan", "order": 50, "group": "Insights"},
]
MAX_PLAN_JSON = 300_000


def _idem(request: Request, prefix: str) -> str | None:
    key = request.headers.get("x-idempotency-key", "").strip()
    return f"{prefix}:{key}"[:80] if key else None


def _office_available() -> bool:
    return trips.office_available()


# ----------------------------------------------------------------------------- pages
@router.get("/planner", response_class=HTMLResponse, name="planner_page")
async def planner_page(user: CurrentUser) -> Response:
    return render("planner/index.html", {"title": "Planner", "disclaimers": DISCLAIMERS,
                                         "price_currency": await default_currency(None),
                                         "max_days": trips.MAX_TRIP_DAYS,
                                         "limits": {"plans": LIMITS["plans_total"]}})


@router.get("/planner/{plan_id}", response_class=HTMLResponse, name="plan_view")
async def plan_view(plan_id: int, user: CurrentUser, db: DbSession) -> Response:
    row = await db.get(Plan, plan_id)
    if row is None:
        return RedirectResponse("/planner", status_code=303)
    if row.kind == "estimate":
        return RedirectResponse(f"/estimator?estimate={row.id}", status_code=303)
    return render("planner/view.html", {"title": row.title, "plan_id": row.id, "disclaimers": DISCLAIMERS,
                                        "office_available": _office_available()})


@router.get("/estimator", response_class=HTMLResponse, name="estimator_page")
async def estimator_page(user: CurrentUser) -> Response:
    return render("planner/estimator.html", {"title": "Cost estimator", "disclaimers": DISCLAIMERS,
                                             "price_currency": await default_currency(None),
                                             "max_receipts": 30})


# ----------------------------------------------------------------------------- plans API
class TripBody(BaseModel):
    destination: str = Field(min_length=2, max_length=120)
    days: int = Field(default=3, ge=1, le=trips.MAX_TRIP_DAYS)
    budget: float | None = Field(default=None, ge=0, le=10_000_000)
    currency: str | None = Field(default=None, pattern="^[A-Za-z]{3}$")  # None: the price currency
    interests: list[str] = Field(default_factory=list, max_length=10)
    travelers: int = Field(default=1, ge=1, le=20)
    start_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    pace: str = Field(default="balanced", pattern="^(relaxed|balanced|packed)$")
    notes: str = Field(default="", max_length=600)


class GenericBody(BaseModel):
    kind: str = Field(pattern="^(day|study|business)$")
    brief: str = Field(min_length=3, max_length=2000)
    days: int | None = Field(default=None, ge=1, le=365)
    currency: str | None = Field(default=None, pattern="^[A-Za-z]{3}$")  # None: the price currency


class PlanPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    plan: dict[str, Any] | None = None


@router.get("/api/plans")
async def api_plans(user: CurrentUser, db: DbSession, kind: str = "", q: str = "", offset: int = 0,
                    limit: int = 24) -> dict[str, Any]:
    if kind and kind not in (*trips.PLAN_KINDS, "estimate"):
        raise HTTPException(400, "unknown plan kind")
    off, lim = page_args(offset, limit, default=24, maximum=60)
    rows, more = await trips.list_plans(db, kind=kind, q=q, offset=off, limit=lim)
    return page([trips.plan_dict(p) for p in rows], off, lim, more)


@router.get("/api/plans/{plan_id}")
async def api_plan(plan_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(Plan, plan_id)
    if row is None:
        raise HTTPException(404, "plan not found")
    out = trips.plan_dict(row, full=True)
    out["disclaimer"] = DISCLAIMERS["estimate" if row.kind == "estimate" else "planner"]
    out["office_available"] = _office_available()
    return out


@router.post("/api/plans/trip")
async def api_plan_trip(body: TripBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    await spam_guard(user.id, f"trip:{body.destination}:{body.days}:{','.join(body.interests)}:{body.notes}")
    payload = body.model_dump()
    payload["currency"] = await default_currency(payload.get("currency"))
    payload["interests"] = [i.strip()[:40] for i in body.interests if i.strip()]
    job_id = await enqueue("planner.trip", payload, title=f"Trip plan: {body.destination} ({body.days} days)",
                           user_id=user.id, idempotency_key=_idem(request, "trip"))
    return {"job_id": job_id}


@router.post("/api/plans/generic")
async def api_plan_generic(body: GenericBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    await spam_guard(user.id, f"plan:{body.kind}:{body.brief}")
    plan_body = {**body.model_dump(), "currency": await default_currency(body.currency)}
    job_id = await enqueue("planner.plan", plan_body, title=f"{body.kind.title()} plan", user_id=user.id,
                           idempotency_key=_idem(request, "plan"))
    return {"job_id": job_id}


@router.patch("/api/plans/{plan_id}")
async def api_patch_plan(plan_id: int, body: PlanPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(Plan, plan_id)
    if row is None:
        raise HTTPException(404, "plan not found")
    if body.plan is not None and len(json.dumps(body.plan, default=str)) > MAX_PLAN_JSON:
        raise HTTPException(413, "the plan is too large")
    try:
        await trips.update_plan(db, row, title=body.title, edited=body.plan)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    out = trips.plan_dict(row, full=True)
    await sync(user.id, "plan", "update", row.id, trips.plan_dict_light(out))
    if out.get("viz_id"):
        await sync(user.id, "viz", "update", out["viz_id"], {"id": out["viz_id"]})
    return out


@router.delete("/api/plans/{plan_id}")
async def api_delete_plan(plan_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The page confirms in a dialog first; the plan's own chart (and its questions) goes with it."""
    row = await db.get(Plan, plan_id)
    if row is None:
        raise HTTPException(404, "plan not found")
    viz_id = await trips.delete_plan(db, row)
    await db.commit()
    await sync(user.id, "plan", "delete", plan_id)
    if viz_id:
        await sync(user.id, "viz", "delete", viz_id)
    return {"ok": True, "viz_deleted": viz_id}


@router.get("/api/plans/{plan_id}/markdown")
async def api_plan_markdown(plan_id: int, user: CurrentUser, db: DbSession) -> Response:
    row = await db.get(Plan, plan_id)
    if row is None:
        raise HTTPException(404, "plan not found")
    name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in row.title)[:60].strip("-") or "plan"
    return Response(trips.plan_markdown(row), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.md"'})


@router.post("/api/plans/{plan_id}/export")
async def api_export_plan(plan_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(Plan, plan_id)
    if row is None:
        raise HTTPException(404, "plan not found")
    if not _office_available():
        raise HTTPException(409, "The office suite is not available - download the plan as Markdown instead.")
    job_id = await enqueue("planner.export", {"plan_id": plan_id}, title=f"Export “{row.title[:40]}”",
                           user_id=user.id, idempotency_key=_idem(request, "exp"))
    return {"job_id": job_id}


# ----------------------------------------------------------------------------- estimator API
class EstimateBody(BaseModel):
    file_id: int = Field(ge=1)
    currency: str | None = Field(default=None, pattern="^[A-Za-z]{3}$")  # None: the price currency
    quantity: int = Field(default=1, ge=1, le=100000)
    notes: str = Field(default="", max_length=600)


class AnswersBody(BaseModel):
    answers: dict[str, str] = Field(default_factory=dict, max_length=12)
    force: bool = False


class ReceiptsBody(BaseModel):
    file_ids: list[int] = Field(min_length=1, max_length=30)


async def _check_file(db: Any, file_id: int, purpose: str) -> None:
    try:
        await files_io.get_file(db, file_id, purpose=purpose)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/estimates")
async def api_estimate(body: EstimateBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _check_file(db, body.file_id, "drawing")
    estimate = {**body.model_dump(), "currency": await default_currency(body.currency)}
    job_id = await enqueue("estimate.from_drawing", estimate, title="Cost estimate from a drawing",
                           user_id=user.id, idempotency_key=_idem(request, "est"))
    return {"job_id": job_id}


@router.post("/api/estimates/{estimate_id}/answers")
async def api_estimate_answers(estimate_id: int, body: AnswersBody, request: Request, user: CurrentUser,
                               db: DbSession) -> dict[str, Any]:
    row = await db.get(Plan, estimate_id)
    if row is None or row.kind != "estimate":
        raise HTTPException(404, "estimate not found")
    data = row.plan or {}
    answers = {k.strip()[:300]: v.strip()[:500] for k, v in body.answers.items() if v and v.strip()}
    if not answers and not body.force:
        raise HTTPException(400, "answer at least one question (or choose 'estimate anyway')")
    if answers:
        await spam_guard(user.id, f"est{estimate_id}:" + "|".join(answers.values()))
    payload = {"file_id": data.get("file_id"), "currency": await default_currency(data.get("currency")),
               "quantity": data.get("quantity") or 1, "notes": data.get("notes") or "", "answers": answers,
               "force": body.force, "estimate_id": estimate_id}
    if not payload["file_id"]:
        raise HTTPException(409, "this estimate has no drawing attached")
    await _check_file(db, int(payload["file_id"]), "drawing")
    job_id = await enqueue("estimate.from_drawing", payload, title="Cost estimate (with your answers)",
                           user_id=user.id, idempotency_key=_idem(request, "esta"))
    return {"job_id": job_id}


@router.post("/api/receipts/sheet")
async def api_receipts(body: ReceiptsBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    ids = list(dict.fromkeys(body.file_ids))
    for fid in ids:
        await _check_file(db, fid, "receipt")
    job_id = await enqueue("receipts.to_sheet", {"file_ids": ids}, title=f"Receipts to spreadsheet ({len(ids)})",
                           user_id=user.id, idempotency_key=_idem(request, "rcpt"))
    return {"job_id": job_id}
