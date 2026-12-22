"""``POST /api/away/seen`` {"reason": "load"|"visible"|"heartbeat"|"login"} -> ``{"away_s", "summary" | null}``.

Called by static/js/away.js from every signed-in tab (page load, tab visible again, once a minute while visible).
After 10+ minutes away the answer carries ONE "finished while you were away" summary (app/services/away.py).
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import away

router = APIRouter(tags=["away"])


class SeenBody(BaseModel):
    reason: Literal["load", "visible", "heartbeat", "login"] = "heartbeat"


@router.post("/api/away/seen")
async def api_seen(request: Request, user: CurrentUser, db: DbSession, body: SeenBody | None = None) -> dict[str, Any]:
    return await away.seen(db, user.id, away.client_key(request, user.id), reason=(body or SeenBody()).reason)
