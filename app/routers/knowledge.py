"""Knowledge page + API: learned techniques by domain with provenance, trust, matches and review (approve/reject),
manual teaching, editing, deletion (custom items) and a "test a message" matcher."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.memory import KnowledgeItem
from app.services import knowledge as kb
from app.services.realtime import sync

router = APIRouter(tags=["knowledge"])
ROUTER_ORDER = 61
NAV = [{"label": "Knowledge", "href": "/knowledge", "icon": "shield", "order": 60, "group": "Life"}]


@router.get("/knowledge", response_class=HTMLResponse, name="knowledge_page")
async def knowledge_page(user: CurrentUser) -> Response:
    return render("knowledge/index.html", {"title": "Knowledge", "max_items": LIMITS["knowledge_items"],
                                           "trusted_sources": kb.TRUSTED_SOURCES})


@router.get("/api/knowledge")
async def api_list(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30, domain: str = "",
                   status: str = "", source_kind: str = "", q: str = "") -> dict[str, Any]:
    await kb.ensure_seeded()
    off, lim = page_args(offset, limit)
    needle = q.strip()[:300]
    if needle:
        items = await kb.search(needle, domain or None, k=min(20, lim), include_pending=True)
        if status in kb.STATUSES:
            items = [i for i in items if i["status"] == status]
        if source_kind in kb.SOURCE_KINDS:
            items = [i for i in items if i["source_kind"] == source_kind]
        return page(items, 0, lim, False)
    stmt = select(KnowledgeItem)
    if domain:
        stmt = stmt.where(KnowledgeItem.domain == domain.lower()[:32])
    if status in kb.STATUSES:
        stmt = stmt.where(KnowledgeItem.status == status)
    if source_kind in kb.SOURCE_KINDS:
        stmt = stmt.where(KnowledgeItem.source_kind == source_kind)
    order = (KnowledgeItem.status != "pending", KnowledgeItem.times_matched.desc(), KnowledgeItem.id.desc())
    rows = (await db.execute(stmt.order_by(*order).offset(off).limit(lim + 1))).scalars().all()
    return page([kb.item_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


@router.get("/api/knowledge/domains")
async def api_domains(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await kb.ensure_seeded()
    rows = (await db.execute(select(KnowledgeItem.domain, KnowledgeItem.status, func.count())
                             .group_by(KnowledgeItem.domain, KnowledgeItem.status))).all()
    domains: dict[str, dict[str, int]] = {}
    for domain, status, n in rows:
        domains.setdefault(domain, {"active": 0, "pending": 0, "rejected": 0})[status] = int(n)
    pending = sum(d.get("pending", 0) for d in domains.values())
    total = sum(sum(d.values()) for d in domains.values())
    return {"domains": [{"domain": k, **v, "total": sum(v.values())} for k, v in sorted(domains.items())],
            "pending": pending, "total": total, "max_items": LIMITS["knowledge_items"]}


class Indicators(BaseModel):
    phrases: list[str] = Field(default_factory=list, max_length=50)
    patterns: list[str] = Field(default_factory=list, max_length=20)
    examples: list[str] = Field(default_factory=list, max_length=20)
    signals: list[str] = Field(default_factory=list, max_length=20)


class TeachBody(BaseModel):
    domain: str = Field(min_length=2, max_length=32)
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=4000)
    indicators: Indicators = Field(default_factory=Indicators)
    severity: str = Field(default="medium", pattern="^(low|medium|high|critical)$")
    source_ref: str = Field(default="", max_length=500)


@router.post("/api/knowledge")
async def api_teach(body: TeachBody, user: CurrentUser) -> dict[str, Any]:
    """The user teaches a technique directly on the page: that is explicit consent, so it is active at once."""
    try:
        return await kb.learn(body.domain, body.title, body.description, body.indicators.model_dump(), "user",
                              body.source_ref or "taught on the Knowledge page", severity=body.severity,
                              user_id=user.id, request_confirmation=False, activate=True)
    except kb.KnowledgeError as exc:
        raise HTTPException(400, str(exc)) from exc


class MatchBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    domains: list[str] = Field(default_factory=list, max_length=10)


@router.post("/api/knowledge/match")
async def api_match(body: MatchBody, user: CurrentUser) -> dict[str, Any]:
    hits = await kb.match(body.text, body.domains or None, k=8, min_score=0.25, record=False)
    return {"items": hits, "verdict": (f"Looks like {hits[0]['title']} ({hits[0]['domain']})" if hits
                                       else "No known technique matched")}


@router.get("/api/knowledge/{item_id}")
async def api_get(item_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    item = await db.get(KnowledgeItem, item_id)
    if item is None:
        raise HTTPException(404, "knowledge item not found")
    return kb.item_dict(item)


class PatchBody(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=4000)
    indicators: Indicators | None = None
    severity: str | None = Field(default=None, pattern="^(low|medium|high|critical)$")
    trust: float | None = Field(default=None, ge=0.0, le=1.0)


@router.patch("/api/knowledge/{item_id}")
async def api_patch(item_id: int, body: PatchBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    item = await db.get(KnowledgeItem, item_id)
    if item is None:
        raise HTTPException(404, "knowledge item not found")
    rejected: list[str] = []
    if body.title is not None:
        item.title = " ".join(body.title.split())
    if body.description is not None:
        item.description = body.description.strip()
    if body.indicators is not None:
        cleaned, rejected = kb.clean_indicators(body.indicators.model_dump())
        item.indicators = cleaned
    if body.severity is not None:
        item.severity = body.severity
    if body.trust is not None:
        item.trust = body.trust
    await db.commit()
    data = kb.item_dict(item)
    await sync(user.id, "knowledge", "update", item_id, data)
    return {**data, "rejected_patterns": rejected}


class ReviewBody(BaseModel):
    action: str = Field(pattern="^(approve|reject|pending)$")


@router.post("/api/knowledge/{item_id}/review")
async def api_review(item_id: int, body: ReviewBody, user: CurrentUser) -> dict[str, Any]:
    status = {"approve": "active", "reject": "rejected", "pending": "pending"}[body.action]
    try:
        return await kb.set_status(item_id, status, user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.delete("/api/knowledge/{item_id}")
async def api_delete(item_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting needs confirmation: the page asks in a dialog first. Built-in items can only be rejected."""
    item = await db.get(KnowledgeItem, item_id)
    if item is None:
        raise HTTPException(404, "knowledge item not found")
    if item.source_kind == "builtin":
        raise HTTPException(409, "Built-in techniques cannot be deleted - reject them to switch them off.")
    await db.delete(item)
    await db.commit()
    await sync(user.id, "knowledge", "delete", item_id)
    return {"ok": True}
