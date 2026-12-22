"""Actions that wait for the user's explicit decision (send e-mail, delete, post, device power, block...)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base

__all__ = ["Approval"]


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(48), index=True)
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(EncryptedText("approvals.summary"), default="")
    # Preview shown in the dialog (diff, e-mail text, file preview url, command...). Encrypted.
    payload: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("approvals.payload"), default=dict)
    preview: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("approvals.preview"), default=dict)
    risk: Mapped[str] = mapped_column(String(12), default="medium")  # low | medium | high | critical
    requires_password: Mapped[bool] = mapped_column(Boolean, default=False)
    double_confirm: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # pending | approved | declined | expired | executed | failed
    job_id: Mapped[str | None] = mapped_column(String(36), default=None, index=True)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
    skill: Mapped[str | None] = mapped_column(String(64), default=None)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    decided_by: Mapped[str | None] = mapped_column(String(120), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
