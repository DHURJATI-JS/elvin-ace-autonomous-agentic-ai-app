"""Load Test page + JSON API (included by app/routers/code.py, which mounts every ``api_*`` module)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.code_models import CodeLoadTest, CodeLoadTestPreset
from app.services.code import limits as L
from app.services.code import loadtest as lt
from app.services.code.projects import iso
from app.services.code.web import project_or_404, project_page, rate_limit
from app.services.realtime import sync

router = APIRouter(tags=["code"])


class EndpointIn(BaseModel):
    method: str = Field(default="GET", max_length=10)
    path: str = Field(default="/", max_length=600)
    weight: int | float | str = 1
    name: str = Field(default="", max_length=200)
    body: Any = None


class LoadTestIn(BaseModel):
    target: str = Field(max_length=600)
    name: str = Field(default="", max_length=120)
    users: int | float | str = 10
    spawn_rate: float | str | None = None
    duration_s: int | float | str = 60
    wait: str = Field(default="short", max_length=20)
    verify_tls: bool = True
    endpoints: list[EndpointIn] = Field(default_factory=lambda: [EndpointIn()], max_length=200)
    authorised: bool = False

    def config(self) -> dict[str, Any]:
        return {"users": self.users, "spawn_rate": self.spawn_rate, "duration_s": self.duration_s,
                "wait": self.wait, "verify_tls": self.verify_tls,
                "endpoints": [e.model_dump() for e in self.endpoints]}


class PresetIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    target: str = Field(max_length=600)
    users: int | float | str = 10
    spawn_rate: float | str | None = None
    duration_s: int | float | str = 60
    wait: str = Field(default="short", max_length=20)
    verify_tls: bool = True
    endpoints: list[EndpointIn] = Field(default_factory=lambda: [EndpointIn()], max_length=200)


def _preset_dict(p: CodeLoadTestPreset) -> dict[str, Any]:
    return {"id": p.id, "project_id": p.project_id, "name": p.name, "target": p.target, "config": p.config or {},
            "created_at": iso(p.created_at), "updated_at": iso(p.updated_at)}


async def _test_or_404(db: Any, test_id: int) -> CodeLoadTest:
    test = await db.get(CodeLoadTest, test_id)
    if test is None:
        raise HTTPException(404, "load test not found")
    return test


# ------------------------------------------------------------------ page
@router.get("/code/p/{project_id}/loadtest", response_class=HTMLResponse, include_in_schema=False)
async def loadtest_page(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    return project_page("code/loadtest.html", project, "loadtest", "Load Test", {
        "lt_limits": {"users": L.LOADTEST_MAX_USERS, "spawn_rate": L.LOADTEST_MAX_SPAWN_RATE,
                      "duration_min": lt.MIN_DURATION_S, "duration_max": L.LOADTEST_MAX_DURATION_S,
                      "endpoints": L.LOADTEST_MAX_ENDPOINTS, "weight": L.LOADTEST_MAX_WEIGHT,
                      "presets": L.LOADTEST_PRESETS_PER_PROJECT, "allow_public": L.loadtest_allow_public()},
        "lt_waits": lt.WAITS,
    })


# ------------------------------------------------------------------ runs
@router.get("/api/code/projects/{project_id}/loadtests")
async def list_tests(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                     limit: int = 20) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=20, maximum=100)
    rows = (await db.execute(select(CodeLoadTest).where(CodeLoadTest.project_id == project_id)
                             .order_by(CodeLoadTest.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    await lt.reconcile(db, list(rows))
    return page([lt.test_dict(t) for t in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/loadtests")
async def create_test(project_id: int, body: LoadTestIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    if not body.authorised:
        raise HTTPException(400, "Confirm that you own the target system or are authorised to load-test it.")
    await rate_limit(user.id, "loadtest", 6)
    try:
        test = await lt.start(db, project, target=body.target, config=body.config(), name=body.name,
                              user_id=user.id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return lt.test_dict(test, full=True)


@router.get("/api/code/loadtests/{test_id}")
async def get_test(test_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    test = await _test_or_404(db, test_id)
    await lt.reconcile(db, [test])
    return lt.test_dict(test, full=True)


@router.post("/api/code/loadtests/{test_id}/stop")
async def stop_test(test_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    test = await _test_or_404(db, test_id)
    result = await lt.stop_test(db, test, user_id=user.id)
    if not result.get("ok"):
        raise HTTPException(409, result.get("error") or "this load test is not running")
    return result


@router.get("/api/code/loadtests/{test_id}/csv")
async def export_csv(test_id: int, user: CurrentUser, db: DbSession, kind: str = "stats") -> Response:
    test = await _test_or_404(db, test_id)
    kind = "history" if kind == "history" else "stats"
    filename = f"loadtest-{test.id}-{kind}.csv"
    return Response(lt.to_csv(test, kind), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.delete("/api/code/loadtests/{test_id}")
async def delete_test(test_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting a stored run; the page asks in a dialog first."""
    test = await _test_or_404(db, test_id)
    await lt.reconcile(db, [test])
    if test.status in lt.ACTIVE:
        raise HTTPException(409, "This load test is still running - stop it first.")
    project_id = test.project_id
    await db.delete(test)
    await db.commit()
    lt.delete_files(test_id)
    await sync(user.id, "code_loadtest", "delete", test_id, {"project_id": project_id})
    return {"ok": True}


# ------------------------------------------------------------------ presets
@router.get("/api/code/projects/{project_id}/loadtest-presets")
async def list_presets(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                       limit: int = 50) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=50, maximum=100)
    rows = (await db.execute(select(CodeLoadTestPreset).where(CodeLoadTestPreset.project_id == project_id)
                             .order_by(CodeLoadTestPreset.name, CodeLoadTestPreset.id)
                             .offset(off).limit(lim + 1))).scalars().all()
    return page([_preset_dict(p) for p in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/loadtest-presets")
async def save_preset(project_id: int, body: PresetIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await project_or_404(db, project_id)
    try:
        target, _host, _port = lt.check_syntax(body.target)
        cfg = lt.validate_config({"users": body.users, "spawn_rate": body.spawn_rate, "duration_s": body.duration_s,
                                  "wait": body.wait, "verify_tls": body.verify_tls,
                                  "endpoints": [e.model_dump() for e in body.endpoints]})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    name = body.name.strip()
    existing = (await db.execute(select(CodeLoadTestPreset).where(CodeLoadTestPreset.project_id == project_id,
                                                                  CodeLoadTestPreset.name == name)))
    preset = existing.scalars().first()
    if preset is None:
        if await lt.count_presets(db, project_id) >= L.LOADTEST_PRESETS_PER_PROJECT:
            raise HTTPException(409, f"Limit reached: at most {L.LOADTEST_PRESETS_PER_PROJECT} load-test presets "
                                     "per project.")
        preset = CodeLoadTestPreset(project_id=project_id, name=name, target=target, config=cfg)
        db.add(preset)
        action = "create"
    else:
        preset.target = target
        preset.config = cfg
        action = "update"
    await db.commit()
    await db.refresh(preset)
    data = _preset_dict(preset)
    await sync(user.id, "code_loadtest_preset", action, preset.id, data)
    return data


@router.delete("/api/code/loadtest-presets/{preset_id}")
async def delete_preset(preset_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    preset = await db.get(CodeLoadTestPreset, preset_id)
    if preset is None:
        raise HTTPException(404, "preset not found")
    project_id = preset.project_id
    await db.delete(preset)
    await db.commit()
    await sync(user.id, "code_loadtest_preset", "delete", preset_id, {"project_id": project_id})
    return {"ok": True}
