"""Per-project memory: "remember: we use PostgreSQL" is stored as a Memory tagged with its project and only ever
read back for that project (source ``project:<id>``) - never shared with other projects."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat import Project
from app.models.memory import Memory
from app.services import vectors
from app.services.code import limits as L
from app.services.code.projects import iso

REMEMBER_RE = re.compile(r"^\s*(?:please\s+)?remember\s*(?:that|:|-|,)\s*(?P<fact>.{3,600})$", re.I | re.S)


def source_tag(project_id: int) -> str:
    return f"project:{int(project_id)}"


def parse_remember(text: str) -> str | None:
    """The fact of a "remember: ..." instruction, or None."""
    m = REMEMBER_RE.match(text or "")
    if not m:
        return None
    fact = " ".join(m.group("fact").split()).strip(" .")
    return fact or None


def memory_dict(m: Memory) -> dict[str, Any]:
    meta = m.meta or {}
    return {"id": m.id, "fact": meta.get("fact") or m.content, "project_id": meta.get("project_id"),
            "created_at": iso(m.created_at)}


async def remember(db: AsyncSession, project: Project, fact: str) -> tuple[Memory, bool]:
    """Store a fact for this project only (deduplicated). Returns (memory, created)."""
    fact = " ".join(fact.split())[:600]
    tag = source_tag(project.id)
    existing = (await db.execute(select(Memory).where(Memory.source == tag, Memory.invalidated_at.is_(None))
                                 )).scalars().all()
    for row in existing:
        if ((row.meta or {}).get("fact") or "").strip().lower() == fact.lower():
            return row, False
    if len(existing) >= L.MEMORIES_PER_PROJECT:
        from app.core.limits import LimitExceeded

        raise LimitExceeded("project_memories", L.MEMORIES_PER_PROJECT, "memories in this project")
    content = f"[Project {project.name}] {fact}"
    vec = await vectors.embed_document(content, title="Project memory")
    row = Memory(kind="preference", content=content, source=tag, importance=0.7, confidence=1.0,
                 meta={"project_id": project.id, "project_slug": project.slug, "fact": fact, "scope": "project"},
                 embedding=vec)
    db.add(row)
    await db.flush()
    return row, True


async def list_memories(db: AsyncSession, project_id: int, *, offset: int = 0, limit: int = 50
                        ) -> tuple[list[Memory], bool]:
    rows = (await db.execute(select(Memory).where(Memory.source == source_tag(project_id),
                                                  Memory.invalidated_at.is_(None))
                             .order_by(Memory.id.desc()).offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def count(db: AsyncSession, project_id: int) -> int:
    return int((await db.execute(select(func.count()).select_from(Memory)
                                 .where(Memory.source == source_tag(project_id),
                                        Memory.invalidated_at.is_(None)))).scalar_one())


async def recall_block(db: AsyncSession, project_id: int, *, budget_chars: int = 1600) -> str:
    """Every fact of THIS project (newest first) as prompt lines, within a small budget."""
    rows, _ = await list_memories(db, project_id, limit=L.MEMORIES_PER_PROJECT)
    lines: list[str] = []
    used = 0
    for row in rows:
        line = f"- {(row.meta or {}).get('fact') or row.content}"
        if used + len(line) > budget_chars:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


async def delete_memory(db: AsyncSession, project_id: int, memory_id: int) -> bool:
    row = await db.get(Memory, memory_id)
    if row is None or row.source != source_tag(project_id):
        return False
    await db.delete(row)
    await db.flush()
    return True
