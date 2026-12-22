"""Terminal helpers for static/js/core/terminal.js (the command line itself is ``POST /api/terminal/exec`` in
terminal_api.py):

    GET /api/terminal/cwd   -> {"cwd": "~/documents", "rel": "documents"}   the folder ``cd`` left this login in,
                               so the prompt shows it after a page load (app/services/terminal_fs.py).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import terminal_fs
from app.services.auth_sessions import SESSION_TOKEN_KEY, _digest

router = APIRouter(tags=["terminal"])


@router.get("/api/terminal/cwd")
async def api_cwd(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    token = request.session.get(SESSION_TOKEN_KEY) if "session" in request.scope else None
    rel = await terminal_fs.load_cwd(db, _digest(token) if token else None)
    return {"cwd": terminal_fs.display(rel), "rel": rel}
