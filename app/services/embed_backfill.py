"""Self-healing embeddings: rows saved while the embedding server was down (or after a model switch) keep a NULL
vector; this background loop embeds them in small batches so semantic search always catches up.

Works for every table with an ``embedding`` column (found through the SQLAlchemy registry, so new feature tables
are covered automatically). ``text_of`` decides what text a row is embedded from.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select

from app.db.base import Base
from app.db.session import get_sessionmaker
from app.services import vectors
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

TEXT_FIELDS = ("title", "name", "summary", "description", "content", "text", "body", "example", "prompt", "notes")
BATCH = 16
IDLE_S = 120


def text_of(row: Any) -> str:
    table = getattr(row, "__tablename__", "")
    if table == "skills":
        m = row.manifest or {}
        trig = m.get("triggers", {}) if isinstance(m.get("triggers"), dict) else {}
        examples = " ".join(e.get("prompt", "") for e in m.get("examples", []) if isinstance(e, dict))
        return "\n".join([m.get("title", ""), m.get("summary", ""), m.get("description", ""),
                          " ".join(trig.get("keywords", [])), examples])[:8000]
    parts = []
    for field in TEXT_FIELDS:
        value = getattr(row, field, None)
        if isinstance(value, str) and value.strip():
            parts.append(value)
    return "\n".join(parts)[:8000]


def embedded_models() -> list[type]:
    out = []
    for mapper in Base.registry.mappers:
        if "embedding" in mapper.columns and "id" in mapper.columns:
            out.append(mapper.class_)
    return sorted(out, key=lambda c: c.__tablename__)


async def _merged_duplicate(db: Any, row: Any, vec: list[float]) -> bool:
    """A memory saved while the embedder was down may repeat an older one in other words: once its vector exists,
    fold it into that older memory (hits, importance, the longer wording) instead of keeping both."""
    from app.models.memory import Memory
    from app.services import memory as memory_svc

    if not isinstance(row, Memory) or row.kind in ("emotion", "summary") or row.invalidated_at is not None:
        return False
    near = await vectors.nearest(db, Memory, vec, k=2, where=[Memory.kind == row.kind, Memory.id != row.id,
                                                              Memory.invalidated_at.is_(None)])
    older = next((m for m, sim in near if sim >= memory_svc.NEAR_DUPLICATE and m.id < row.id), None)
    if older is None:
        return False
    memory_svc._merge_into(older, row.content, row.importance)  # noqa: SLF001 - same package
    await db.delete(row)
    return True


async def backfill_model(model: type, *, max_rows: int = 200) -> int:
    done = 0
    last_id = 0
    while done < max_rows:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(model).where(model.embedding.is_(None), model.id > last_id)
                                     .order_by(model.id).limit(BATCH))).scalars().all()
            if not rows:
                return done
            vecs = await vectors.embed_documents([text_of(r) or "(empty)" for r in rows], background=True)
            if all(v is None for v in vecs):
                return done  # server unavailable: try again next round
            for row, vec in zip(rows, vecs, strict=True):
                if vec is not None:
                    if await _merged_duplicate(db, row, vec):
                        continue
                    row.embedding = vec
                    done += 1
            last_id = rows[-1].id
            await db.commit()
    return done


async def backfill_all() -> dict[str, int]:
    out: dict[str, int] = {}
    for model in embedded_models():
        try:
            n = await backfill_model(model)
        except Exception as exc:  # one broken table never stops the others  # noqa: BLE001 - failsafe: never break the caller
            logger.warning("embedding backfill for %s failed: %s", model.__tablename__, exc)
            continue
        if n:
            out[model.__tablename__] = n
    return out


_WAKE: asyncio.Event | None = None


def kick() -> None:
    """A row was just saved without a vector (the embedder was too slow): run the backfill soon, not in 2 min."""
    if _WAKE is not None:
        _WAKE.set()


def _resources_busy() -> bool:
    """While the PC or the GPU is busy, background embedding waits (app/services/resource_governor.py)."""
    try:
        from app.services.resource_governor import background_ai_paused

        return background_ai_paused()
    except Exception:  # noqa: BLE001 - never stop embedding because of the governor
        return False


async def _loop() -> None:
    global _WAKE
    _WAKE = asyncio.Event()
    await asyncio.sleep(20)
    while True:
        paused = _resources_busy()
        try:
            done = {} if paused else await backfill_all()
            if done:
                from app.services.activity import log_activity

                await log_activity("Embedded " + ", ".join(f"{n} {t}" for t, n in done.items()),
                                   source="embeddings", level="ok")
        except Exception:
            logger.debug("embedding backfill loop error", exc_info=True)
        try:
            await asyncio.wait_for(_WAKE.wait(), 15 if paused else IDLE_S)
            await asyncio.sleep(5)  # gather a few more rows saved meanwhile into the same batch
        except TimeoutError:
            pass
        _WAKE.clear()


@on_startup
async def _start(settings: Any) -> None:
    spawn(_loop(), "embedding-backfill")
