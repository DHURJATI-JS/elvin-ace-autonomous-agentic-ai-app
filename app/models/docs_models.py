"""In-app documentation index (/help): one row per searchable section chunk of a project document.

Filled by ``app/services/docs_index.py`` (startup sync, re-embeds only documents whose SHA-256 changed). The docs are
the app's own README/guides - not user data - so the text is stored in plain columns (searchable, no encryption).
``title`` (the breadcrumb) and ``text`` are also what ``embed_backfill.text_of`` embeds when a vector is missing.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = ["DocChunk"]


class DocChunk(Base):
    __tablename__ = "doc_chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    doc_path: Mapped[str] = mapped_column(String(300), index=True)  # "docs/DEV_GUIDE.md" (relative, "/" separated)
    doc_slug: Mapped[str] = mapped_column(String(80), index=True)  # "dev-guide" -> /help/dev-guide
    doc_title: Mapped[str] = mapped_column(String(300))
    doc_sha: Mapped[str] = mapped_column(String(64))  # SHA-256 of the whole document when it was indexed
    chunk_no: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(800))  # breadcrumb "Doc title › Section › Subsection"
    heading: Mapped[str] = mapped_column(String(300), default="")  # nearest heading (plain text)
    heading_path: Mapped[list[str]] = mapped_column(JSON, default=list)
    anchor: Mapped[str] = mapped_column(String(500), default="")  # its slug: /help/<doc_slug>#<anchor>
    level: Mapped[int] = mapped_column(Integer, default=0)  # heading level 1-4 (0 = before the first heading)
    text: Mapped[str] = mapped_column(Text)  # the chunk's Markdown source
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("doc_path", "chunk_no", name="uq_doc_chunks_doc_path_chunk_no"),
        Index("ix_doc_chunks_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )
