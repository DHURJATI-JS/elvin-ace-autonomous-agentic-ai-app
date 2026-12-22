"""Registered skills: Markdown files whose SHA-256 checksum is stored here. A skill only loads when its file still
matches the checksum and passes every integrity check (app/skills/registry.py)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.document import embedding_type

__all__ = ["Skill"]


class Skill(TimestampMixin, Base):
    __tablename__ = "skills"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    version: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32))
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    path: Mapped[str] = mapped_column(String(400))
    checksum: Mapped[str] = mapped_column(String(64))
    # loaded | unloaded | invalid | tampered | pending (awaiting approval)
    status: Mapped[str] = mapped_column(String(16), default="unloaded", index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # user wish: load at startup
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)  # last integrity check results
    verify_error: Mapped[str | None] = mapped_column(Text, default=None)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)
