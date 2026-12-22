"""Scheduled actions ("run ipconfig on my PC in 5 minutes"): app/services/scheduled_tasks.py.

One row per scheduled action. Steps (tool + arguments), the result, the log and the title are encrypted at rest;
``approved_hash`` binds the row to the exact steps the user approved (risky steps) or saw (safe ones).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["ScheduledTask"]


class ScheduledTask(TimestampMixin, Base):
    __tablename__ = "scheduled_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    #: the assistant message that carries the "scheduled" card (its status is kept current)
    origin_message_id: Mapped[int | None] = mapped_column(Integer, default=None)
    title: Mapped[str] = mapped_column(EncryptedText("scheduled_tasks.title"), default="")
    #: ``[{"tool", "args", "label", "reason"}]`` - exactly what runs
    steps: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("scheduled_tasks.steps"), default=list)
    device: Mapped[str | None] = mapped_column(String(120), default=None)  # display name of the target device
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    #: pending_approval | scheduled | running | done | failed | cancelled | missed
    status: Mapped[str] = mapped_column(String(20), default="scheduled", index=True)
    needs_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_password: Mapped[bool] = mapped_column(Boolean, default=False)
    risk: Mapped[str] = mapped_column(String(12), default="low")
    approval_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    approved_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    job_id: Mapped[str | None] = mapped_column(String(64), default=None)
    result: Mapped[dict[str, Any] | None] = mapped_column(EncryptedJSON("scheduled_tasks.result"), default=None)
    log: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("scheduled_tasks.log"), default=list)
    error: Mapped[str | None] = mapped_column(EncryptedText("scheduled_tasks.error"), default=None)
    result_message_id: Mapped[int | None] = mapped_column(Integer, default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class ScheduledRepeat(Base):
    """The repeat rule of a repeating scheduled action ("run sfc /scannow on my PC every day at 4 am"). A separate
    table, so existing databases get it without a migration. After each run the task's row moves to the next time."""

    __tablename__ = "scheduled_repeats"

    task_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    #: the reminders' rule format: hourly | daily | weekdays | weekly | monthly | every:<n><m|h|d|w> ...
    rule: Mapped[str] = mapped_column(String(40))
    base_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # the first time: later ones keep its clock time
    runs: Mapped[int] = mapped_column(Integer, default=0)
