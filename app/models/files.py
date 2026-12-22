"""Workspace files (inside data/workspace only), their timestamped versions and semantic-search chunks."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = ["FileChunk", "FileVersion", "WorkspaceFile"]


class WorkspaceFile(TimestampMixin, Base):
    __tablename__ = "workspace_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Path relative to the workspace root, "/" separated, e.g. "images/sunset.png" or "projects/demo/notes.md".
    path: Mapped[str] = mapped_column(String(600), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    category: Mapped[str] = mapped_column(String(32), index=True)
    mime: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), index=True,
                                                   default=None)
    origin: Mapped[str] = mapped_column(String(24), default="upload")  # upload | ai | generated | download | import
    scan_status: Mapped[str] = mapped_column(String(16), default="clean")  # clean | unscanned | quarantined
    indexed: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)  # in the recycle bin
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    trash_path: Mapped[str | None] = mapped_column(String(600), default=None)
    version_count: Mapped[int] = mapped_column(Integer, default=1)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class FileVersion(Base):
    """A complete snapshot. Saved only when the producer reported done=True (all-or-nothing)."""

    __tablename__ = "file_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("workspace_files.id", ondelete="CASCADE"), index=True)
    version_no: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    blob_path: Mapped[str] = mapped_column(String(600))  # data/versions/<file_id>/<n>-<sha>.bin (encrypted)
    author: Mapped[str] = mapped_column(String(16), default="user")  # user | ai | system
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class FileChunk(Base):
    __tablename__ = "file_chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("workspace_files.id", ondelete="CASCADE"), index=True)
    chunk_no: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(EncryptedText("file_chunks.text"))
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_file_chunks_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


_ = Text
