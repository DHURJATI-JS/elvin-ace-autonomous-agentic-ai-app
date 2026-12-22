"""Projects, chats and messages (message text is AES-GCM encrypted at rest)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = ["Chat", "Message", "Project"]


class Project(TimestampMixin, Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(140), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(EncryptedText("projects.description"), default=None)
    color: Mapped[str] = mapped_column(String(16), default="#7c5cff")
    icon: Mapped[str] = mapped_column(String(32), default="folder")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)


class Chat(TimestampMixin, Base):
    __tablename__ = "chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True,
                                                   default=None)
    title: Mapped[str] = mapped_column(EncryptedText("chats.title"), default="New chat")  # derived from messages
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, index=True)
    effort: Mapped[str] = mapped_column(String(10), default="medium")
    character_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # Rolling summary of everything before summary_upto_id (kept so the prompt never overflows).
    summary: Mapped[str | None] = mapped_column(EncryptedText("chats.summary"), default=None)
    summary_upto_id: Mapped[int | None] = mapped_column(Integer, default=None)
    token_estimate: Mapped[int] = mapped_column(Integer, default=0)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    # Files the user confirmed (preview dialog) for this chat: the AI may read/edit only these.
    granted_file_ids: Mapped[list[int]] = mapped_column(JSON, default=list)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant | system | tool
    content: Mapped[str] = mapped_column(EncryptedText("messages.content"))
    # route/provider/model/latency, attachments, picture/folder file ids, artifacts, plan, effort... Encrypted at
    # rest: never filtered in SQL (select it and read it in Python).
    meta: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("messages.meta"), default=dict)
    status: Mapped[str] = mapped_column(String(16), default="done")  # pending | streaming | done | error | stopped
    job_id: Mapped[str | None] = mapped_column(String(36), default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False,
                                                 index=True)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_messages_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


# Unused text type import guard (keeps ruff quiet when Text is not referenced elsewhere)
_ = Text
