"""Settings → "AI models the assistant can command" (/settings/models) and its API (/api/ai-models).

The registry of other AI models and agents Elvin can delegate to (app/services/model_registry.py, the ``models.*``
tools in app/skills/models_tools.py). API keys are write-only: they are stored encrypted and the API only ever says
``has_key``. Nothing is registered by default; ``/api/ai-models/presets`` lists the quick-add presets.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.guards import page, page_args
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.delegation_models import DelegateModel
from app.services import model_registry as reg
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["ai-models"])


class ModelIn(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    aliases: list[str] | str | None = None
    description: str | None = Field(default=None, max_length=500)
    kind: Literal["api", "cli", "app"] | None = None
    provider: Literal["openai", "anthropic"] | None = None
    base_url: str | None = Field(default=None, max_length=400)
    model: str | None = Field(default=None, max_length=120)
    api_key: str | None = Field(default=None, max_length=400)
    clear_key: bool = False
    command: str | list[str] | None = None
    prompt_via: Literal["arg", "stdin"] | None = None
    device: str | None = Field(default=None, max_length=80)
    folder: str | None = Field(default=None, max_length=400)
    app: str | None = Field(default=None, max_length=80)
    timeout_s: int | None = Field(default=None, ge=10, le=3600)
    enabled: bool | None = None


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _changed(user_id: int, action: str, entry_id: int, data: dict[str, Any] | None = None) -> None:
    from app.skills.models_tools import refresh_gate_from_db

    await refresh_gate_from_db()
    await sync(user_id, "ai_model", action, entry_id, data)


@router.get("/settings/models", response_class=HTMLResponse, name="ai_models_page")
async def ai_models_page(user: CurrentUser) -> Response:
    return render("settings/models.html", {"title": "AI models the assistant can command"})


@router.get("/api/ai-models")
async def ai_models_list(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(DelegateModel).order_by(DelegateModel.name).offset(off).limit(lim + 1)))\
        .scalars().all()
    total = (await db.execute(select(func.count()).select_from(DelegateModel))).scalar_one()
    return page([reg.entry_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim, total=total)


@router.get("/api/ai-models/presets")
async def ai_models_presets(user: CurrentUser) -> dict[str, Any]:
    return {"items": reg.PRESETS, "max": reg.limit("ai_models_total")}


@router.post("/api/ai-models")
async def ai_models_create(body: ModelIn, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        entry = await reg.create_entry(db, body.model_dump(exclude_unset=True))
    except reg.RegistryError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    await db.commit()
    data = reg.entry_dict(entry)
    await audit("ai_model.create", entry.name, {"id": entry.id, "kind": entry.kind, "where": data["where"]},
                ip=_ip(request))
    await _changed(user.id, "create", entry.id, data)
    return {"ok": True, "item": data}


@router.patch("/api/ai-models/{entry_id}")
async def ai_models_update(entry_id: int, body: ModelIn, request: Request, user: CurrentUser,
                       db: DbSession) -> dict[str, Any]:
    entry = await db.get(DelegateModel, entry_id)
    if entry is None:
        raise HTTPException(404, "AI model not found")
    try:
        await reg.update_entry(db, entry, body.model_dump(exclude_unset=True))
    except reg.RegistryError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    await db.commit()
    data = reg.entry_dict(entry)
    await audit("ai_model.update", entry.name, {"id": entry.id, "kind": entry.kind, "where": data["where"],
                                                "key_changed": bool(body.api_key) or body.clear_key},
                ip=_ip(request))
    await _changed(user.id, "update", entry.id, data)
    return {"ok": True, "item": data}


@router.post("/api/ai-models/{entry_id}/check")
async def ai_models_check(entry_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Reachability only - no prompt is sent (an API model lists its models, a CLI / app reports its device)."""
    entry = await db.get(DelegateModel, entry_id)
    if entry is None:
        raise HTTPException(404, "AI model not found")
    try:
        result = await reg.check_entry(db, entry)
    except reg.RegistryError as exc:
        result = {"ok": False, "detail": str(exc)}
    return {**result, "name": entry.name}


@router.delete("/api/ai-models/{entry_id}")
async def ai_models_delete(entry_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    entry = await db.get(DelegateModel, entry_id)
    if entry is None:
        raise HTTPException(404, "AI model not found")
    name = entry.name
    await db.delete(entry)
    await db.commit()
    await audit("ai_model.delete", name, {"id": entry_id}, ip=_ip(request))
    await _changed(user.id, "delete", entry_id)
    return {"ok": True}
