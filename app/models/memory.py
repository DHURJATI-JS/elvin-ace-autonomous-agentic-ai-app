"""Long-term memory, the cognitive profile, scope (time-limited) memories, repeated-task patterns and the
cross-skill learned knowledge base (scam/manipulation techniques, site flows, device facts...)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = ["MEMORY_KINDS", "KnowledgeItem", "Memory", "TaskPattern"]

#: kind -> memory page category
MEMORY_KINDS: dict[str, str] = {
    "like": "Likes",
    "dislike": "Dislikes",
    "emotion": "Emotional state",
    "health": "Health",
    "goal": "Goals",
    "relationship": "People & relationships",
    "routine": "Routines & habits",
    "preference": "Preferences",
    "fact": "Facts about you",
    "event": "Life events",
    "other": "Others",  # anything worth keeping that fits none of the categories above (the user's request)
    "summary": "Chat summaries",
    "error": "AI mistakes (lessons)",
    "skill_usage": "Skill usage",
}


class Memory(TimestampMixin, Base):
    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    content: Mapped[str] = mapped_column(EncryptedText("memories.content"))
    # emotion: {"label","valence"(-1..1),"arousal"(0..1),"intensity"(0..1),"trigger"}; error: {"where","error"}
    meta: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("memories.meta"), default=dict)
    importance: Mapped[float] = mapped_column(Float, default=0.5)
    confidence: Mapped[float] = mapped_column(Float, default=0.7)
    source: Mapped[str] = mapped_column(String(24), default="chat")  # chat | user | system | job | import
    source_chat_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    source_message_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # Scope memory: valid only between valid_from and valid_until (e.g. "tense" for 6 hours).
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    invalidation_reason: Mapped[str | None] = mapped_column(String(300), default=None)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_memories_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


class TaskPattern(TimestampMixin, Base):
    """A request the user makes repeatedly (candidate for a new skill)."""

    __tablename__ = "task_patterns"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Keywords of the user's requests: encrypted (matched by embedding, or exactly in Python - see task_patterns).
    signature: Mapped[str] = mapped_column(EncryptedText("task_patterns.signature"))
    example: Mapped[str] = mapped_column(EncryptedText("task_patterns.example"))
    count: Mapped[int] = mapped_column(Integer, default=1)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # tool steps (with their arguments) of a successful run
    steps: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("task_patterns.steps"), default=list)
    status: Mapped[str] = mapped_column(String(16), default="tracking")  # tracking|suggested|skill|dismissed
    skill_name: Mapped[str | None] = mapped_column(String(64), default=None)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)


class KnowledgeItem(TimestampMixin, Base):
    """Learned knowledge shared by every skill, with provenance and trust.

    domain examples: scam, manipulation, phishing, spam, social, email, github, browser-ui, devices, finance,
    shopping, travel, coding, general. Only ``status == "active"`` items with enough trust are used
    automatically; user-taught items become active after the user confirms them."""

    __tablename__ = "knowledge_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(32), index=True)
    skill: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(EncryptedText("knowledge.description"))
    # {"phrases": [...], "patterns": [regex...], "examples": [...], "steps": [...], "signals": [...]}
    indicators: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source_kind: Mapped[str] = mapped_column(String(16), default="user")  # trusted_feed | user | ai | builtin
    source_ref: Mapped[str | None] = mapped_column(String(500), default=None)
    trust: Mapped[float] = mapped_column(Float, default=0.5)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|active|rejected
    severity: Mapped[str] = mapped_column(String(12), default="medium")
    times_matched: Mapped[int] = mapped_column(Integer, default=0)
    last_matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)
