"""Memory page (/memory): the user's cognitive profile by category, the emotional-state (scope) timeline,
semantic search, add / edit / pin / delete and "forget everything about X".

* Categories come from ``MEMORY_KINDS`` (likes, dislikes, emotional state, health, goals, people, routines,
  preferences, facts, life events, chat summaries, AI mistakes, skill usage).
* Health memories are sensitive: their text is only sent when the page asks with ``reveal=true`` (reveal toggle).
* Emotional states are scope memories valid for SCOPE_HOURS (6 h). Each one is reported as active, expired or
  invalidated - with the invalidation reason and the chat that invalidated it (e.g. "mood improved" in chat #12).
* Deleting needs the UI dialog; "forget" is two steps: preview the matching memories, then delete the chosen ids.
Every change is broadcast (``sync("memory", ...)``) so all devices update live.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.guards import page, page_args
from app.core.limits import enforce_count
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.chat import Chat
from app.models.memory import MEMORY_KINDS, Memory
from app.services import memory as memory_svc
from app.services import vectors
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["memory"])
NAV = [{"label": "Memory", "href": "/memory", "icon": "brain", "order": 20, "group": "Life"}]

SENSITIVE_KINDS = {"health"}
#: Kinds the user may add by hand (summaries, AI mistakes and skill usage are written by the system).
USER_KINDS = ("like", "dislike", "emotion", "health", "goal", "relationship", "routine", "preference", "fact", "event",
              "other")
FORGET_MAX = 500
FORGET_PREVIEW_MAX = 200
#: Vector-only hits below this cosine similarity (no shared words either) are not shown as search results.
SEARCH_MIN_SIMILARITY = 0.3
DESCRIPTIONS = {
    "like": "Things you said you love, like or enjoy.",
    "dislike": "Things you said you dislike or can't stand.",
    "emotion": "How you felt - scope memories valid for 6 hours unless your mood improves in any chat.",
    "health": "Health details you shared. Sensitive: hidden until you reveal them.",
    "goal": "What you want, plan or try to achieve.",
    "relationship": "People in your life (only names you mentioned yourself).",
    "routine": "Habits and routines (every morning…, I usually…).",
    "preference": "How you like things done.",
    "fact": "Facts about you (where you live, work, study…).",
    "event": "Life events and dates worth remembering.",
    "other": "Anything else worth remembering that fits none of the categories above.",
    "summary": "Rolling summaries of long chats, so old context stays searchable.",
    "error": "Mistakes the AI made - read back as lessons before it acts.",
    "skill_usage": "Which skills you use and how they went.",
}
_CHAT_REF = re.compile(r"\(chat #(\d+)\)")


@router.get("/memory", response_class=HTMLResponse, name="memory_page")
async def memory_page(user: CurrentUser) -> Response:
    kinds = [{"kind": k, "label": v, "description": DESCRIPTIONS.get(k, ""), "sensitive": k in SENSITIVE_KINDS}
             for k, v in MEMORY_KINDS.items()]
    return render("memory/index.html", {"title": "Memory", "kinds": kinds, "user_kinds": USER_KINDS,
                                        "scope_hours": memory_svc.SCOPE_HOURS})


# --------------------------------------------------------------------------- serialisation
def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def is_sensitive(m: Memory) -> bool:
    return m.kind in SENSITIVE_KINDS or bool((m.meta or {}).get("sensitive"))


def memory_status(m: Memory, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if m.invalidated_at is not None:
        return "invalidated"
    until = _aware(m.valid_until)
    if until is None:
        return "permanent"
    return "active" if until > now else "expired"


def _clean_meta(meta: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (meta or {}).items():
        if isinstance(v, str):
            out[k] = v[:300]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
    return out


def memory_dict(m: Memory, *, reveal: bool = False, now: datetime | None = None,
                chats: dict[int, str] | None = None) -> dict[str, Any]:
    sensitive = is_sensitive(m)
    hidden = sensitive and not reveal
    invalidated_by = None
    if m.invalidation_reason:
        found = _CHAT_REF.search(m.invalidation_reason)
        invalidated_by = int(found.group(1)) if found else None
    chats = chats or {}
    return {
        "id": m.id, "kind": m.kind, "label": MEMORY_KINDS.get(m.kind, m.kind),
        "content": None if hidden else m.content, "hidden": hidden, "sensitive": sensitive,
        "meta": {} if hidden else _clean_meta(m.meta or {}),
        "importance": round(m.importance or 0, 2), "confidence": round(m.confidence or 0, 2),
        "source": m.source, "source_chat_id": m.source_chat_id,
        "source_chat_title": chats.get(m.source_chat_id) if m.source_chat_id else None,
        "pinned": bool(m.pinned), "hits": m.hits or 0,
        "status": memory_status(m, now),
        "valid_from": _iso(m.valid_from), "valid_until": _iso(m.valid_until),
        "invalidated_at": _iso(m.invalidated_at), "invalidation_reason": m.invalidation_reason,
        "invalidated_by_chat_id": invalidated_by,
        "invalidated_by_chat_title": chats.get(invalidated_by) if invalidated_by else None,
        "created_at": _iso(m.created_at), "updated_at": _iso(m.updated_at),
    }


async def _chat_titles(db: AsyncSession, rows: list[Memory]) -> dict[int, str]:
    ids: set[int] = set()
    for m in rows:
        if m.source_chat_id:
            ids.add(m.source_chat_id)
        if m.invalidation_reason:
            found = _CHAT_REF.search(m.invalidation_reason)
            if found:
                ids.add(int(found.group(1)))
    if not ids:
        return {}
    return dict((await db.execute(select(Chat.id, Chat.title).where(Chat.id.in_(ids)))).all())


async def _dicts(db: AsyncSession, rows: list[Memory], reveal: bool) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    titles = await _chat_titles(db, rows)
    return [memory_dict(m, reveal=reveal, now=now, chats=titles) for m in rows]


def _active_clause(now: datetime) -> list[Any]:
    return [Memory.invalidated_at.is_(None), or_(Memory.valid_until.is_(None), Memory.valid_until > now)]


# --------------------------------------------------------------------------- read
@router.get("/api/memory/overview")
async def api_overview(user: CurrentUser, db: DbSession, reveal: bool = False, top: int = 0) -> dict[str, Any]:
    """Counts per category (+ the ``top`` newest/pinned memories of each, for the profile cards)."""
    now = datetime.now(UTC)
    top = max(0, min(int(top or 0), 10))
    totals = dict((await db.execute(select(Memory.kind, func.count()).group_by(Memory.kind))).all())
    active = dict((await db.execute(select(Memory.kind, func.count()).where(*_active_clause(now))
                                    .group_by(Memory.kind))).all())
    pinned = int((await db.execute(select(func.count()).select_from(Memory).where(Memory.pinned.is_(True))))
                 .scalar_one())
    categories = [{"kind": k, "label": label, "description": DESCRIPTIONS.get(k, ""), "count": int(totals.get(k, 0)),
                   "active": int(active.get(k, 0)), "sensitive": k in SENSITIVE_KINDS}
                  for k, label in MEMORY_KINDS.items()]
    for k, n in totals.items():  # kinds written by other modules that the page does not know yet
        if k not in MEMORY_KINDS:
            categories.append({"kind": k, "label": k.replace("_", " ").title(), "description": "", "count": int(n),
                               "active": int(active.get(k, 0)), "sensitive": False})
    if top:
        for cat in categories:
            if not cat["count"]:
                cat["items"] = []
                continue
            rows = (await db.execute(select(Memory).where(Memory.kind == cat["kind"])
                                     .order_by(Memory.pinned.desc(), Memory.created_at.desc(), Memory.id.desc())
                                     .limit(top))).scalars().all()
            cat["items"] = await _dicts(db, list(rows), reveal)
    sens = await memory_svc.sensitivities(db)
    mood = await memory_svc.current_mood(db)
    return {"categories": categories, "total": int(sum(totals.values())), "pinned": pinned,
            "current_mood": mood, "scope_hours": memory_svc.SCOPE_HOURS,
            "sensitivities": sens if reveal else None, "sensitivities_count": len(sens), "now": now.isoformat()}


@router.get("/api/memories")
async def api_list(user: CurrentUser, db: DbSession, kind: str = "", status: str = "all", reveal: bool = False,
                   offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20)
    now = datetime.now(UTC)
    stmt = select(Memory)
    if kind:
        stmt = stmt.where(Memory.kind == kind[:24])
    if status == "active":
        stmt = stmt.where(*_active_clause(now))
    elif status == "invalidated":
        stmt = stmt.where(Memory.invalidated_at.is_not(None))
    elif status == "expired":
        stmt = stmt.where(Memory.invalidated_at.is_(None), Memory.valid_until.is_not(None), Memory.valid_until <= now)
    elif status == "pinned":
        stmt = stmt.where(Memory.pinned.is_(True))
    elif status != "all":
        raise HTTPException(400, "status must be all, active, expired, invalidated or pinned")
    rows = (await db.execute(stmt.order_by(Memory.pinned.desc(), Memory.created_at.desc(), Memory.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    return page(await _dicts(db, list(rows[:lim]), reveal), off, lim, len(rows) > lim)


@router.get("/api/memory/emotions")
async def api_emotions(user: CurrentUser, db: DbSession, hours: float = 0, offset: int = 0,
                       limit: int = 20) -> dict[str, Any]:
    """The emotional-state timeline: every emotion scope memory with its validity window and fate."""
    off, lim = page_args(offset, limit, default=20)
    now = datetime.now(UTC)
    base = [Memory.kind == "emotion"]
    if hours and hours > 0:
        base.append(Memory.created_at >= now - timedelta(hours=min(hours, 24 * 366)))
    rows = (await db.execute(select(Memory).where(*base).order_by(Memory.created_at.desc(), Memory.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    body = page(await _dicts(db, list(rows[:lim]), True), off, lim, len(rows) > lim)

    async def count(*where: Any) -> int:
        return int((await db.execute(select(func.count()).select_from(Memory).where(*base, *where))).scalar_one())

    body["counts"] = {
        "active": await count(Memory.invalidated_at.is_(None), Memory.valid_until.is_not(None),
                              Memory.valid_until > now),
        "expired": await count(Memory.invalidated_at.is_(None), Memory.valid_until.is_not(None),
                               Memory.valid_until <= now),
        "invalidated": await count(Memory.invalidated_at.is_not(None)),
    }
    body["current_mood"] = await memory_svc.current_mood(db)
    body["scope_hours"] = memory_svc.SCOPE_HOURS
    body["now"] = now.isoformat()
    return body


@router.get("/api/memory/search")
async def api_search(user: CurrentUser, db: DbSession, q: str = "", kinds: str = "", active_only: bool = False,
                     reveal: bool = False, limit: int = 12) -> dict[str, Any]:
    query = q.strip()[:300]
    if not query:
        raise HTTPException(400, "Type something to search for.")
    _, lim = page_args(0, limit, default=12, maximum=50)
    where: list[Any] = []
    wanted = [k for k in kinds.split(",") if k.strip()]
    if wanted:
        where.append(Memory.kind.in_([k.strip()[:24] for k in wanted]))
    if active_only:
        where.extend(_active_clause(datetime.now(UTC)))
    hits = await vectors.hybrid_search(db, Memory, query, task="memory", text_of=lambda m: m.content, k=lim,
                                       where=where, recent_fallback=Memory.created_at.desc(),
                                       min_score=SEARCH_MIN_SIMILARITY)
    rows = [m for m, _ in hits]
    items = await _dicts(db, rows, reveal)
    for item, (_, score) in zip(items, hits, strict=True):
        item["score"] = round(float(score), 4)
    return {"items": items, "query": query}


# --------------------------------------------------------------------------- write
class MemoryIn(BaseModel):
    kind: str = Field(max_length=24)
    content: str = Field(min_length=1, max_length=2000)
    importance: float = Field(default=0.6, ge=0, le=1)
    pinned: bool = False
    polarity: str | None = Field(default=None, pattern="^(positive|negative|neutral)$")


class MemoryPatch(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=2000)
    kind: str | None = Field(default=None, max_length=24)
    pinned: bool | None = None
    importance: float | None = Field(default=None, ge=0, le=1)


@router.post("/api/memories")
async def api_create(body: MemoryIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if body.kind not in USER_KINDS:
        raise HTTPException(400, f"kind must be one of: {', '.join(USER_KINDS)}")
    content = body.content.strip()
    if not content:
        raise HTTPException(400, "Write what Elvin should remember.")
    await enforce_count(db, Memory, "memories_total", what="memories")
    added_at = datetime.now(UTC).isoformat()
    meta: dict[str, Any] = {"manual": True, "added_at": added_at}
    valid_hours = None
    if body.kind == "emotion":
        polarity = body.polarity or "neutral"
        meta.update(label=content[:60], polarity=polarity, detected_at=datetime.now(UTC).isoformat(),
                    trigger="added on the Memory page")
        valid_hours = memory_svc.SCOPE_HOURS
        if polarity == "positive":
            meta["invalidated"] = await memory_svc.invalidate_negative_emotions(
                db, "mood improved (added on the Memory page)", None)
    elif body.kind == "health":
        lowered = content.lower()
        meta.update(condition=content[:60], sensitive=any(c in lowered for c in memory_svc.SENSITIVE_CONDITIONS))
    mem = await memory_svc.remember(body.kind, content, importance=body.importance, confidence=1.0, meta=meta,
                                    source="user", valid_hours=valid_hours, db=db,
                                    dedupe=body.kind not in ("emotion", "event"))
    merged = (mem.meta or {}).get("added_at") != added_at  # remember() folded it into a near-duplicate
    if body.pinned:
        mem.pinned = True
    await db.commit()
    data = (await _dicts(db, [mem], True))[0]
    await sync(user.id, "memory", "create", mem.id, {"kind": mem.kind})
    return {**data, "merged": merged}


@router.patch("/api/memories/{memory_id}")
async def api_patch(memory_id: int, body: MemoryPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    mem = await db.get(Memory, memory_id)
    if mem is None:
        raise HTTPException(404, "memory not found")
    if body.kind is not None:
        if body.kind not in MEMORY_KINDS:
            raise HTTPException(400, "unknown memory kind")
        mem.kind = body.kind
    if body.content is not None and body.content.strip() and body.content.strip() != mem.content:
        mem.content = body.content.strip()
        mem.embedding = await vectors.embed_document_bounded(mem.content, title=MEMORY_KINDS.get(mem.kind, mem.kind))
        mem.confidence = 1.0
        mem.meta = {**(mem.meta or {}), "edited": True}
    if body.pinned is not None:
        mem.pinned = body.pinned
    if body.importance is not None:
        mem.importance = body.importance
    await db.commit()
    data = (await _dicts(db, [mem], True))[0]
    await sync(user.id, "memory", "update", mem.id, {"kind": mem.kind})
    return data


@router.delete("/api/memories/{memory_id}")
async def api_delete(memory_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Called only after the UI confirmation dialog."""
    mem = await db.get(Memory, memory_id)
    if mem is None:
        raise HTTPException(404, "memory not found")
    kind = mem.kind
    await db.delete(mem)
    await db.commit()
    await audit("memory.delete", kind, {"id": memory_id}, ip=request.client.host if request.client else None)
    await sync(user.id, "memory", "delete", memory_id, {"kind": kind})
    return {"ok": True, "id": memory_id}


class ForgetPreview(BaseModel):
    topic: str = Field(min_length=2, max_length=200)
    reveal: bool = False


class ForgetBody(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=FORGET_MAX)


@router.post("/api/memory/forget/preview")
async def api_forget_preview(body: ForgetPreview, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Step 1 of "forget everything about X": the memories that mention or are about X. Nothing is deleted."""
    topic = " ".join(body.topic.split())
    ranked, total = await memory_svc.find_about(db, topic, limit=FORGET_PREVIEW_MAX)
    items = await _dicts(db, [m for m, _, _ in ranked], body.reveal)
    for item, (_, reason, _score) in zip(items, ranked, strict=True):
        item["reason"] = reason
    return {"topic": topic, "items": items, "count": len(items), "truncated": total > FORGET_PREVIEW_MAX}


@router.post("/api/memory/forget")
async def api_forget(body: ForgetBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Step 2: delete the memories the user kept selected in the preview (after the confirmation dialog)."""
    ids = sorted(set(body.ids))
    result = await db.execute(delete(Memory).where(Memory.id.in_(ids)))
    await db.commit()
    deleted = int(result.rowcount or 0)
    await audit("memory.forget", f"{deleted} memories", {"count": deleted},
                ip=request.client.host if request.client else None)
    await sync(user.id, "memory", "bulk", None, {"deleted": deleted})
    return {"ok": True, "deleted": deleted}
