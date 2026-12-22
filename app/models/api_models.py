"""The external API (``/api/ext/v1``, docs/API.md): the policy of a key, the chats it owns, its own memories, its turns,
the log of every call and the cached chat details.

All tables are new: keys made before this module existed keep working, and get a policy (text only, no tools, no
global memory) the first time they are used here (app/services/api_policy.py ``ensure``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = ["ApiChat", "ApiChatDetails", "ApiKeyPolicy", "ApiLog", "ApiMemory", "ApiTurn"]


class ApiKeyPolicy(TimestampMixin, Base):
    """What a key may send, receive, run and see. One row per key; without one the key has the defaults."""

    __tablename__ = "api_key_policies"

    key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True)
    # payload types (app/services/api_policy.py PAYLOAD_TYPES): text, images, documents, spreadsheets, ...
    send_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    receive_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    # bound = the key may only use bound_chat_id; the chat argument of a request is ignored
    bound: Mapped[bool] = mapped_column(Boolean, default=False)
    bound_chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
    exec_permission: Mapped[str] = mapped_column(String(8), default="none")  # none | read | actions
    # categories of the user's own (global) memory the AI may READ in this key's chats; [] = none
    memory_kinds: Mapped[list[str]] = mapped_column(JSON, default=list)
    # other private data its tools may touch (api_scope.AREAS): files, notes, contacts, mail, devices, browser...
    data_areas: Mapped[list[str]] = mapped_column(JSON, default=list)
    per_minute: Mapped[int | None] = mapped_column(Integer, default=None)  # None = the default limit
    per_day: Mapped[int | None] = mapped_column(Integer, default=None)
    max_concurrent: Mapped[int | None] = mapped_column(Integer, default=None)
    ip_allowlist: Mapped[list[str]] = mapped_column(EncryptedJSON("api_key_policies.ip_allowlist"), default=list)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # the admin saved this policy. False = the defaults nobody looked at: the key keeps what /v1 always gave it
    # (elvin-agent with the user's memories), while the external API gives it the least
    chosen: Mapped[bool] = mapped_column(Boolean, default=False)


class ApiChat(Base):
    """A chat that belongs to a key. Its rules stay the key's policy whoever writes in it, also after the key is gone
    (then nothing is permitted any more: fail closed)."""

    __tablename__ = "api_chats"

    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    key_id: Mapped[int] = mapped_column(Integer, index=True)  # no foreign key: the row outlives a removed key
    key_name: Mapped[str] = mapped_column(String(80), default="")
    main: Mapped[bool] = mapped_column(Boolean, default=False)  # made together with the key
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiMemory(TimestampMixin, Base):
    """Long-term memory of ONE key's chats: the same categories as the user's own memory, in a separate table."""

    __tablename__ = "api_memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    content: Mapped[str] = mapped_column(EncryptedText("api_memories.content"))
    meta: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("api_memories.meta"), default=dict)
    importance: Mapped[float] = mapped_column(Float, default=0.5)
    confidence: Mapped[float] = mapped_column(Float, default=0.7)
    source: Mapped[str] = mapped_column(String(24), default="chat")
    source_chat_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    source_message_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    invalidation_reason: Mapped[str | None] = mapped_column(String(300), default=None)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_api_memories_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


class ApiTurn(Base):
    """One message an external app sent and what came of it (the app polls it by ``message_id``)."""

    __tablename__ = "api_turns"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[int] = mapped_column(Integer, index=True)
    chat_id: Mapped[int] = mapped_column(Integer, index=True)
    message_id: Mapped[int] = mapped_column(Integer, index=True)
    reply_id: Mapped[int | None] = mapped_column(Integer, default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    # pending | done | error | stopped | discarded (no AI model answered: the message was removed)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    error_code: Mapped[str | None] = mapped_column(String(40), default=None)
    error: Mapped[str | None] = mapped_column(String(300), default=None)
    refused: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("api_turns.refused"), default=list)
    new_files: Mapped[list[int]] = mapped_column(JSON, default=list)  # uploaded together with this message
    idempotency_key: Mapped[str | None] = mapped_column(String(80), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (UniqueConstraint("key_id", "idempotency_key", name="uq_api_turns_idempotency"),)


class ApiLog(Base):
    """One external API call and its outcome. Never the key, file contents or secrets: the summary is redacted
    (app/services/api_logs.py ``redact``), and it and the file names are encrypted at rest."""

    __tablename__ = "api_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)  # None: no valid key
    key_name: Mapped[str] = mapped_column(String(80), default="")
    method: Mapped[str] = mapped_column(String(8))
    path: Mapped[str] = mapped_column(String(200))
    status: Mapped[int] = mapped_column(Integer, index=True)
    error_code: Mapped[str | None] = mapped_column(String(40), default=None, index=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ip: Mapped[str] = mapped_column(String(64), default="", index=True)
    bytes_in: Mapped[int] = mapped_column(BigInteger, default=0)
    bytes_out: Mapped[int] = mapped_column(BigInteger, default=0)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
    files: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("api_logs.files"), default=list)
    summary: Mapped[str] = mapped_column(EncryptedText("api_logs.summary"), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_api_logs_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


class ApiChatDetails(Base):
    """Cache of the model's part of "chat details" (app/services/chat_details.py), per chat, newest message and
    context level; ``digest`` covers the message texts, so an edited or still growing reply is never served stale."""

    __tablename__ = "api_chat_details"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    level: Mapped[int] = mapped_column(Integer)
    last_message_id: Mapped[int] = mapped_column(Integer)
    digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("api_chat_details.payload"), default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
