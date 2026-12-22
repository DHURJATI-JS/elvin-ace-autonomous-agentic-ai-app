"""Learned procedures API (teach mode of ``device.operate``): list, show, teach (fill the steps Elvin asked for and
optionally run them after the user's approval), create, edit and delete (the page confirms first)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.config import env
from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.procedures_models import LearnedProcedure
from app.services import procedures
from app.services.realtime import sync

router = APIRouter(tags=["devices"])
#: Saved procedures at most (each is small; old ones can be deleted on the Devices page) - editable in .env.
MAX_PROCEDURES = max(1, int(env("LEARNED_PROCEDURES_MAX", 500, int)))


class TeachIn(BaseModel):
    app: str | None = Field(default=None, max_length=80)
    goal: str | None = Field(default=None, max_length=300)
    steps: list[str] = Field(min_length=1, max_length=procedures.MAX_STEPS)
    note: str | None = Field(default=None, max_length=procedures.MAX_NOTE_CHARS)
    run: bool = False


class ProcedureIn(BaseModel):
    app: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=3, max_length=300)
    steps: list[str] = Field(min_length=1, max_length=procedures.MAX_STEPS)
    note: str | None = Field(default=None, max_length=procedures.MAX_NOTE_CHARS)


class ProcedurePatch(BaseModel):
    app: str | None = Field(default=None, max_length=80)
    goal: str | None = Field(default=None, max_length=300)
    steps: list[str] | None = Field(default=None, max_length=procedures.MAX_STEPS)
    note: str | None = Field(default=None, max_length=procedures.MAX_NOTE_CHARS)


async def _row(db: Any, procedure_id: int) -> LearnedProcedure:
    row = await db.get(LearnedProcedure, procedure_id)
    if row is None:
        raise HTTPException(404, "Those steps do not exist (any more).")
    return row


@router.get("/api/devices/procedures")
async def api_procedures(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(LearnedProcedure).order_by(LearnedProcedure.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    return page([procedures.procedure_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


@router.get("/api/devices/procedures/{procedure_id:int}")
async def api_procedure(procedure_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return procedures.procedure_dict(await _row(db, procedure_id))


@router.post("/api/devices/procedures")
async def api_create_procedure(body: ProcedureIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    count = len((await db.execute(select(LearnedProcedure.id).limit(MAX_PROCEDURES + 1))).all())
    if count >= MAX_PROCEDURES:
        raise HTTPException(409, f"At most {MAX_PROCEDURES} saved procedures - delete old ones first.")
    row = LearnedProcedure(app_key=procedures.app_key_of(body.app), status="requested", app_label=body.app.strip(),
                           goal=" ".join(body.goal.split()), steps=[], request={})
    db.add(row)
    await db.flush()
    try:
        row = await procedures.save_steps(db, row, steps=body.steps, note=body.note)
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(400, str(exc)) from exc
    data = procedures.procedure_dict(row)
    await sync(user.id, "learned_procedure", "create", row.id, data)
    return data


@router.patch("/api/devices/procedures/{procedure_id:int}")
async def api_update_procedure(procedure_id: int, body: ProcedurePatch, user: CurrentUser,
                               db: DbSession) -> dict[str, Any]:
    row = await _row(db, procedure_id)
    try:
        row = await procedures.save_steps(db, row, steps=body.steps if body.steps is not None else list(row.steps),
                                          app=body.app, goal=body.goal, note=body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    data = procedures.procedure_dict(row)
    await sync(user.id, "learned_procedure", "update", row.id, data)
    return data


@router.delete("/api/devices/procedures/{procedure_id:int}")
async def api_delete_procedure(procedure_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, procedure_id)
    await db.delete(row)
    await db.commit()
    await sync(user.id, "learned_procedure", "delete", procedure_id, None)
    return {"ok": True}


@router.post("/api/devices/procedures/{procedure_id:int}/teach")
async def api_teach(procedure_id: int, body: TeachIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The "Show me the steps" card: save the user's steps for that app and goal; with ``run`` the run that got
    stuck is asked again (the normal approval dialog shows the steps and the exact text) and runs once approved."""
    row = await _row(db, procedure_id)
    try:
        row = await procedures.save_steps(db, row, steps=body.steps, app=body.app, goal=body.goal, note=body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    data = procedures.procedure_dict(row)
    await sync(user.id, "learned_procedure", "update", row.id, data)
    out: dict[str, Any] = {"ok": True, "procedure": data, "approval_id": None,
                           "message": "Saved - I will use these steps next time."}
    request = dict(row.request or {})
    if body.run and request:
        from app.skills.tools import ToolContext, call

        args: dict[str, Any] = {"goal": row.goal, "app": row.app_key, "procedure_id": row.id}
        if request.get("text"):
            args["text"] = str(request["text"])
            if request.get("submit"):
                args["submit"] = True
        if request.get("device"):
            args["device"] = int(request["device"])
        ctx = ToolContext(chat_id=row.chat_id, user_id=user.id, skill="device-controller")
        result = await call("device.operate", ctx, args)  # asks first (approval dialog), runs once approved
        out["approval_id"] = result.get("approval_id")
        out["message"] = ("Saved. Approve the run in the dialog and I will do it now with your steps."
                          if result.get("approval_id") else str(result.get("message") or result.get("error") or ""))
    return out
