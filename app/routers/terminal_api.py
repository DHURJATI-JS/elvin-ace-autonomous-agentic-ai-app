"""Terminal command line: ``POST /api/terminal/exec`` {"command": "..."} -> {"ok": bool, "lines": [...]}.

Called by static/js/core/terminal.js for every command it does not handle itself. The commands are a fixed set of
Python functions (app/services/terminal_shell.py): there is no operating-system shell behind this endpoint.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.core.rate_limit import hit_limit
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import terminal_shell
from app.services.auth_sessions import SESSION_TOKEN_KEY, _digest

router = APIRouter(tags=["terminal"])
TERMINAL_RATE = "120/minute"


class ExecBody(BaseModel):
    command: str = Field(min_length=1, max_length=terminal_shell.MAX_COMMAND_CHARS)


@router.post("/api/terminal/exec")
async def api_exec(body: ExecBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if not hit_limit(TERMINAL_RATE, "terminal-exec", str(user.id)):
        raise HTTPException(429, f"Slow down: at most {TERMINAL_RATE.replace('/', ' per ')} terminal commands.")
    token = request.session.get(SESSION_TOKEN_KEY) if "session" in request.scope else None
    return await terminal_shell.execute(db, user, body.command,
                                        ip=request.client.host if request.client else "?",
                                        session_digest=_digest(token) if token else None)


@router.get("/api/terminal/commands")
async def api_commands(user: CurrentUser) -> dict[str, Any]:
    return {"items": terminal_shell.catalog()}
