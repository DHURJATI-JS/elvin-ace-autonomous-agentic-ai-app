"""API keys, their policies and the API log, for the admin (page ``/api-keys``; signed in, CSRF-protected as usual).

The external API itself is app/routers/ext_api.py: nothing here accepts an API key. Revoking and removing a key stay
at ``/api/settings/api-keys/{id}`` (the Settings page uses them too)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.core.guards import client_ip, norm_ip, page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.api_models import ApiChat, ApiKeyPolicy, ApiMemory
from app.models.chat import Chat
from app.models.memory import MEMORY_KINDS
from app.models.system import ApiKey
from app.services import api_keys, api_limits, api_logs, api_policy, chat_details
from app.services.llm_router import LLMUnavailable, StreamBroken
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["api-admin"])
NAV = [{"label": "API keys", "href": "/api-keys", "icon": "lock", "order": 65, "group": "System"}]


@router.get("/api-keys", response_class=HTMLResponse, name="api_keys_page")
async def api_keys_page(user: CurrentUser) -> Response:
    return render("api/index.html", {"title": "API keys"})


# ------------------------------------------------------------------------------------------------ keys and policies
class PolicyIn(BaseModel):
    """Only the fields that are sent change."""

    model_config = ConfigDict(extra="forbid")
    send_types: list[str] | None = Field(default=None, max_length=20)
    receive_types: list[str] | None = Field(default=None, max_length=20)
    bound: bool | None = None
    bound_chat_id: int | None = None
    exec_permission: str | None = Field(default=None, max_length=10)
    memory_kinds: list[str] | None = Field(default=None, max_length=40)
    data_areas: list[str] | None = Field(default=None, max_length=40)
    per_minute: int | None = None
    per_day: int | None = None
    max_concurrent: int | None = None
    ip_allowlist: list[str] | None = Field(default=None, max_length=100)
    expires_at: str | None = Field(default=None, max_length=40)

    def values(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.model_fields_set}


class KeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    policy: PolicyIn = Field(default_factory=PolicyIn)


async def _key(db: Any, key_id: int) -> ApiKey:
    key = await db.get(ApiKey, key_id)
    if key is None:
        raise HTTPException(404, "API key not found")
    return key


async def _entry(key: ApiKey, policy: ApiKeyPolicy | None, chats: int, memories: int) -> dict[str, Any]:
    limits = {n: api_policy.limit_of(policy, n) for n in ("per_minute", "per_day", "max_concurrent")}
    return {**api_keys.key_dict(key), "policy": api_policy.policy_dict(policy) if policy is not None else {
        **api_policy.DEFAULTS, "limits": limits, "text": "not used with the external API yet", "chosen": False},
            "usage": None if key.revoked else await api_limits.usage(key.id, **limits), "chats": chats,
            "memories": memories}


@router.get("/api/api-keys/options")
async def options(user: CurrentUser) -> dict[str, Any]:
    """The choices of the policy form and the default limits."""
    return {"payload_types": api_policy.PAYLOAD_TYPES, "exec_permissions": api_policy.EXEC_PERMISSIONS,
            "memory_kinds": api_policy.MEMORY_CHOICES, "data_areas": api_policy.AREAS,
            "defaults": {n: LIMITS[f"api_key_{n}"] for n in ("per_minute", "per_day", "max_concurrent")},
            "max_active_keys": api_keys.MAX_ACTIVE_KEYS}


@router.get("/api/api-keys")
async def list_keys(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20, maximum=50)
    found = (await db.execute(select(ApiKey, ApiKeyPolicy).outerjoin(ApiKeyPolicy, ApiKeyPolicy.key_id == ApiKey.id)
                              .order_by(ApiKey.revoked, ApiKey.id.desc()).offset(off).limit(lim + 1))).all()
    ids = [k.id for k, _ in found[:lim]]
    chats = dict((await db.execute(select(ApiChat.key_id, func.count()).where(ApiChat.key_id.in_(ids))
                                   .group_by(ApiChat.key_id))).all())
    mems = dict((await db.execute(select(ApiMemory.key_id, func.count()).where(ApiMemory.key_id.in_(ids))
                                  .group_by(ApiMemory.key_id))).all())
    items = [await _entry(k, p, chats.get(k.id, 0), mems.get(k.id, 0)) for k, p in found[:lim]]
    return page(items, off, lim, len(found) > lim)


@router.post("/api/api-keys", status_code=201)
async def create_key(body: KeyIn, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        key, raw = await api_keys.create_key(db, body.name)
        policy = await api_policy.ensure(db, key, body.policy.values())
        if policy.bound and policy.bound_chat_id is None:
            policy.bound_chat_id = (await api_policy.chats_of(db, key.id))[0].chat_id
    except (api_keys.ApiKeyError, api_policy.PolicyError) as exc:
        raise HTTPException(409 if isinstance(exc, api_keys.ApiKeyError) else 422, str(exc)) from exc
    await db.commit()
    await audit("api_key.create", key.name, {"id": key.id, "prefix": key.prefix, "policy": policy.exec_permission},
                ip=client_ip(request))
    await sync(user.id, "api_key", "create", key.id)
    await sync(user.id, "chat", "bulk")
    base = str(request.base_url).rstrip("/")
    return {"key": raw, "item": await _entry(key, policy, 1, 0), "base_url": f"{base}/api/ext/v1",
            "openai_base_url": f"{base}/v1",
            "notice": "Copy the key now - it is stored only as a hash and can never be shown again."}


@router.put("/api/api-keys/{key_id}/policy")
async def save_policy(key_id: int, body: PolicyIn, request: Request, user: CurrentUser,
                      db: DbSession) -> dict[str, Any]:
    key = await _key(db, key_id)
    if key.revoked:
        raise HTTPException(409, "This key is revoked - its policy cannot be changed any more.")
    before = api_policy.policy_dict(await api_policy.load(db, key_id))
    try:
        policy = await api_policy.update(db, key, body.values())
    except api_policy.PolicyError as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.commit()
    after = api_policy.policy_dict(policy)
    changed = sorted(n for n in after if n not in ("text", "limits", "chosen") and after[n] != before.get(n))
    await audit("api_key.policy", key.name, {"id": key.id, "changed": changed}, ip=client_ip(request))
    await sync(user.id, "api_key", "update", key.id)
    await sync(user.id, "chat", "bulk")  # the policy line in the chat's header
    return {"ok": True, "policy": after}


@router.get("/api/api-keys/{key_id}/chats")
async def key_chats(key_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _key(db, key_id)
    found = (await db.execute(select(Chat, ApiChat).join(ApiChat, ApiChat.chat_id == Chat.id)
                              .where(ApiChat.key_id == key_id).order_by(ApiChat.main.desc(), Chat.id))).all()
    return {"items": [{"id": c.id, "title": c.title, "messages": c.message_count, "main": m.main} for c, m in found]}


@router.get("/api/api-keys/{key_id}/memories")
async def key_memories(key_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                       limit: int = 30) -> dict[str, Any]:
    """What the AI remembers for this key (a separate memory: the Memory page is the owner's own)."""
    off, lim = page_args(offset, limit)
    found = (await db.execute(select(ApiMemory).where(ApiMemory.key_id == key_id).order_by(ApiMemory.id.desc())
                              .offset(off).limit(lim + 1))).scalars().all()
    return page([{"id": m.id, "kind": m.kind, "category": MEMORY_KINDS.get(m.kind, m.kind), "content": m.content,
                  "created_at": api_policy.iso(m.created_at)} for m in found[:lim]], off, lim, len(found) > lim)


@router.delete("/api/api-keys/{key_id}/memories/{memory_id}")
async def delete_key_memory(key_id: int, memory_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    mem = await db.get(ApiMemory, memory_id)
    if mem is None or mem.key_id != key_id:
        raise HTTPException(404, "memory not found")
    await db.delete(mem)
    await db.commit()
    await sync(user.id, "api_key", "update", key_id)
    return {"ok": True}


# ------------------------------------------------------------------------------------------------ the log
def _when(value: str) -> datetime | None:
    if not value.strip():
        return None
    try:
        return api_policy.aware(datetime.fromisoformat(value.strip()))
    except ValueError as exc:
        raise HTTPException(422, "Dates are ISO dates and times, like 2026-12-20T10:00.") from exc


class LogFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_id: int | None = None
    status: str = Field(default="", max_length=8)
    code: str = Field(default="", max_length=40)
    ip: str = Field(default="", max_length=64)
    path: str = Field(default="", max_length=200)
    since: str = Field(default="", max_length=40)
    until: str = Field(default="", max_length=40)

    def where(self) -> list[Any]:
        return api_logs.filters(key_id=self.key_id, status=self.status, code=self.code, ip=norm_ip(self.ip) if self.ip
                                else "", path=self.path, since=_when(self.since), until=_when(self.until))


@router.get("/api/api-logs")
async def logs(user: CurrentUser, db: DbSession, q: str = Query("", max_length=500), key_id: int | None = None,
               status: str = Query("", max_length=8), code: str = Query("", max_length=40),
               ip: str = Query("", max_length=64), path: str = Query("", max_length=200),
               since: str = Query("", max_length=40), until: str = Query("", max_length=40), offset: int = 0,
               limit: int = 50) -> dict[str, Any]:
    """The calls, newest first - or, with ``q``, the ones that match it best, by meaning and by words."""
    off, lim = page_args(offset, limit, default=50)
    where = LogFilter(key_id=key_id, status=status, code=code, ip=ip, path=path, since=since, until=until).where()
    found, more = await api_logs.search(db, q, where, offset=off, limit=lim)
    return {**page([api_logs.log_dict(r) for r in found], off, lim, more),
            "stats": await api_logs.stats(db, where) if off == 0 else None, "kept": LIMITS["api_log_rows"]}


class AskIn(LogFilter):
    question: str = Field(min_length=3, max_length=1000)


@router.post("/api/api-logs/ask")
async def ask_logs(body: AskIn, user: CurrentUser) -> dict[str, Any]:
    """A question about the log in plain words, answered by the AI from the calls the filters match."""
    await spam_guard(user.id, f"api-logs:{body.question}")
    try:
        return await api_logs.ask(body.question.strip(), body.where())
    except (LLMUnavailable, StreamBroken) as exc:
        raise HTTPException(503, "No AI model is reachable right now - use the search and the filters meanwhile.") \
            from exc


# ------------------------------------------------------------------------------------------------ details of any chat
@router.get("/api/chats/{chat_id}/details")
async def details_of_chat(chat_id: int, user: CurrentUser, context: int = Query(
        chat_details.DEFAULT_LEVEL, ge=1, le=chat_details.MAX_LEVEL)) -> Response:
    """"Chat details" in the chat's menu: exactly what was asked, and a summary as deep as ``context`` says."""
    try:
        return JSONResponse(await chat_details.details(chat_id, context))
    except LookupError as exc:
        raise HTTPException(404, "chat not found") from exc
    except chat_details.DetailsUnavailable as exc:
        return JSONResponse({"detail": str(exc), "partial": exc.partial}, status_code=503)

