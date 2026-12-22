"""Learned procedures: the steps the user showed Elvin for an app and a goal (teach mode of ``device.operate``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["LearnedProcedure"]


class LearnedProcedure(TimestampMixin, Base):
    """``status`` "requested": Elvin asked the user for the steps (the chat card); "saved": the user's steps, used
    automatically next time for the same app and goal. Goal, steps and note are the user's words: encrypted."""

    __tablename__ = "learned_procedures"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_key: Mapped[str] = mapped_column(String(80), index=True)  # normalised app name ("vscode")
    status: Mapped[str] = mapped_column(String(16), default="saved", index=True)
    app_label: Mapped[str] = mapped_column(EncryptedText("learned_procedures.app_label"), default="")
    goal: Mapped[str] = mapped_column(EncryptedText("learned_procedures.goal"), default="")
    steps: Mapped[list[str]] = mapped_column(EncryptedJSON("learned_procedures.steps"), default=list)
    note: Mapped[str | None] = mapped_column(EncryptedText("learned_procedures.note"), default=None)
    # what the run that asked for the steps wanted: device, text, submit, why it got stuck, what it saw
    request: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("learned_procedures.request"), default=dict)
    device_id: Mapped[int | None] = mapped_column(Integer, default=None)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
