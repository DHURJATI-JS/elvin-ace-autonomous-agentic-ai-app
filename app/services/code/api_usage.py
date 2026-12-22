"""AI usage & cost panel of the code pages (included by app/routers/code.py): calls, tokens, latency and the
estimated cost per provider, with simple recommendations. Numbers come from app/services/code/usage.py."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services.code import usage

router = APIRouter(tags=["code"])


class ModelCost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: float = Field(default=0, ge=0, le=1_000_000)  # per million tokens
    output: float = Field(default=0, ge=0, le=1_000_000)
    currency: str = Field(default="USD", pattern="^[A-Z]{3}$")


class Electricity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    per_kwh: float = Field(ge=0, le=10_000)
    watts: float = Field(ge=0, le=5_000)  # what the PC draws while a model answers
    currency: str = Field(default="USD", pattern="^[A-Z]{3}$")


class CostsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str | None = Field(default=None, max_length=200)  # "<provider>|<model>" of a usage row
    cost: ModelCost | None = None  # None with a key: back to the built-in price
    electricity: Electricity | None = None
    clear_electricity: bool = False


@router.put("/api/code/usage/costs")
async def save_costs(body: CostsBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The user's own price of a model (per million tokens), or the electricity rate for local models."""
    from app.services.settings_store import set_setting

    costs = await usage.load_costs(db)
    if body.key:
        if body.cost is None:
            costs["models"].pop(body.key, None)
        else:
            if body.key not in costs["models"] and len(costs["models"]) >= 50:
                raise HTTPException(409, "at most 50 model prices")
            costs["models"][body.key] = body.cost.model_dump()
    if body.electricity is not None or body.clear_electricity:
        costs["electricity"] = None if body.clear_electricity else body.electricity.model_dump()
    await set_setting(db, usage.COSTS_KEY, costs)
    await db.commit()
    return {"ok": True, "costs": costs}


@router.get("/api/code/usage")
async def code_usage(user: CurrentUser, db: DbSession, days: int = 7, scope: str = "code") -> dict[str, Any]:
    if scope not in ("code", "all"):
        raise HTTPException(400, "scope must be 'code' or 'all'")
    return await usage.summary(db, days=days, scope=scope)
