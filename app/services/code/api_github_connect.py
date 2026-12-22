"""Connect / disconnect GitHub from the UI (included by app/routers/code.py).

* The token is tested with GitHub's ``GET /user`` (through the SSRF-safe HTTP helper, token on that one request
  only) before it is stored, then saved encrypted in app_settings (``settings_store.set_github_token``) and
  preferred over ``GITHUB_TOKEN`` in .env while it is set.
* It is NEVER sent back to the browser: the API only reports "connected as <login>" and where the token comes from
  ("ui" or "env"). Disconnecting forgets the stored token (a token in .env, if any, is used again).
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import settings_store
from app.services.code import github_api as gh
from app.services.code.gitcore import GitRefused, refresh_stored_token, remember_stored_token, token_source
from app.services.code.web import rate_limit
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["code"])
#: classic (ghp_), fine-grained (github_pat_), OAuth/app (gho_/ghu_/ghs_) tokens: letters, digits and "_"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{20,255}$")


class ConnectBody(BaseModel):
    token: str = Field(min_length=20, max_length=255)


@router.get("/api/code/github/connection")
async def github_connection(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await refresh_stored_token(force=True)
    source = token_source()
    out: dict[str, Any] = {"connected": bool(source), "source": source, "login": None, "scopes": [],
                           "connected_at": None, "can_disconnect": source == "ui"}
    if source == "ui":
        stored = await settings_store.get_github_token(db) or {}
        out.update(login=stored.get("login"), scopes=stored.get("scopes") or [],
                   connected_at=stored.get("connected_at"))
    elif source == "env":
        try:
            out["login"] = (await gh.account()).get("login")
        except (gh.GitHubError, GitRefused) as exc:
            out["error"] = str(exc)
    return out


@router.post("/api/code/github/connect")
async def github_connect(body: ConnectBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await rate_limit(user.id, "github-connect", 10)
    token = body.token.strip()
    if not TOKEN_RE.match(token):
        raise HTTPException(400, "That does not look like a GitHub token (letters, digits and _ only - for example "
                                 "ghp_… or github_pat_…). Nothing was saved.")
    await db.commit()
    try:
        checked = await gh.check_token(token)
    except (gh.GitHubError, GitRefused) as exc:
        status = getattr(exc, "status", None)
        raise HTTPException(400 if status in (401, 403) else 502, f"{exc} - nothing was saved.") from exc
    account = checked["account"]
    await settings_store.set_github_token(db, token, login=account["login"], scopes=checked["scopes"])
    await db.commit()
    remember_stored_token(token, account["login"])
    gh.clear_cache()
    await audit("code.github_connect", f"github:{account['login']}", {"scopes": checked["scopes"]})
    await sync(user.id, "code_github", "update", None, {"connected": True, "login": account["login"], "source": "ui"})
    return {"connected": True, "source": "ui", "login": account["login"], "name": account.get("name") or "",
            "scopes": checked["scopes"], "can_disconnect": True}


@router.post("/api/code/github/disconnect")
async def github_disconnect(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    removed = await settings_store.clear_github_token(db)
    await db.commit()
    remember_stored_token("", "")
    gh.clear_cache()
    source = token_source()
    if removed:
        await audit("code.github_disconnect", "github")
    await sync(user.id, "code_github", "update", None, {"connected": bool(source), "source": source})
    message = ("GitHub was disconnected - the saved token was deleted." if removed else
               "No token was saved in Elvin Ace.")
    if source == "env":
        message += " GITHUB_TOKEN from .env is used now (remove it there to disconnect completely)."
    return {"ok": True, "removed": removed, "connected": bool(source), "source": source, "message": message}
