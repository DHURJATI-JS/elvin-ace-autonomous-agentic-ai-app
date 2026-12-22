"""Failure playbook API (shown on the Memory page): the rules Elvin concluded from its failures, with their
statistics, and the user's switch per rule (app/services/playbook.py). Read-only apart from that switch.

* ``GET   /api/playbook/rules``       rules (paginated): cause, instruction, uses, success rate, confidence
* ``PATCH /api/playbook/rules/{id}``  ``{"enabled": true | false}``
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import playbook
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["playbook"])


@router.get("/api/playbook/rules")
async def api_rules(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20, maximum=50)
    items, more = await playbook.list_rules(db, offset=off, limit=lim)
    body = page(items, off, lim, more)
    body["stats"] = {**await playbook.statistics(db), "min_successes": playbook.MIN_SUCCESSES,
                     "min_rate_pct": playbook.MIN_RATE_PCT}
    return body


class RulePatch(BaseModel):
    enabled: bool


@router.patch("/api/playbook/rules/{rule_id}")
async def api_rule(rule_id: int, body: RulePatch, request: Request, user: CurrentUser,
                   db: DbSession) -> dict[str, Any]:
    rule = await playbook.set_enabled(db, rule_id, body.enabled)
    if rule is None:
        raise HTTPException(404, "This rule does not exist any more.")
    data = playbook.rule_dict(rule)
    await audit("playbook.rule", "on" if body.enabled else "off", {"id": rule_id, "signature": rule.signature},
                ip=request.client.host if request.client else None)
    await sync(user.id, "playbook", "update", rule_id, data)
    return data
