"""Scheduled actions: the /scheduled page and its API (app/services/scheduled_tasks.py).

* ``GET /api/scheduled?status=&offset=&limit=`` - paginated list (+ ``counts`` per status);
* ``GET /api/scheduled/{id}`` - one action with its steps, log and result;
* ``POST /api/scheduled/{id}/cancel`` - cancel a waiting / scheduled one (409 when it is past that);
* ``POST /api/scheduled/{id}/run-now`` - run a scheduled one at once.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import scheduled_tasks as sched

router = APIRouter(tags=["scheduled"])
NAV = [{"label": "Scheduled", "href": "/scheduled", "icon": "clock", "order": 35, "group": "Control"}]
STATUSES = ("all", "pending_approval", "scheduled", "running", "done", "failed", "cancelled", "missed")


@router.get("/scheduled", response_class=HTMLResponse, name="scheduled_page")
async def scheduled_page(user: CurrentUser) -> Response:
    return render("scheduled/index.html", {"title": "Scheduled actions",
                                           "limit_total": LIMITS["scheduled_tasks_total"]})


@router.get("/api/scheduled")
async def api_list(user: CurrentUser, db: DbSession, status: str = "all", offset: int = 0,
                   limit: int = 20) -> dict[str, Any]:
    if status not in STATUSES:
        raise HTTPException(400, f"Unknown status. Use one of: {', '.join(STATUSES)}.")
    off, lim = page_args(offset, limit, default=20, maximum=100)
    items, more, counts = await sched.list_tasks(db, status=status, offset=off, limit=lim)
    body = page(items, off, lim, more, total=counts.get(status, 0) if status != "all" else counts.get("all", 0))
    body["counts"] = counts
    return body


@router.get("/api/scheduled/{task_id}")
async def api_get(task_id: int, user: CurrentUser) -> dict[str, Any]:
    item = await sched.get_item(task_id)
    if item is None:
        raise HTTPException(404, "Scheduled action not found.")
    return item


@router.post("/api/scheduled/{task_id}/cancel")
async def api_cancel(task_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await sched.cancel_task(task_id, by="user", user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, "Scheduled action not found.") from exc
    except sched.ScheduleError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/scheduled/{task_id}/run-now")
async def api_run_now(task_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await sched.run_now(task_id)
    except LookupError as exc:
        raise HTTPException(404, "Scheduled action not found.") from exc
    except sched.ScheduleError as exc:
        raise HTTPException(409, str(exc)) from exc
