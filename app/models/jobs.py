"""Background jobs (durable record of every queued task) and their progressive logs (the in-app terminal)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base

__all__ = ["Job", "JobLog"]


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    lane: Mapped[str] = mapped_column(String(16), default="interactive")  # interactive | background
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # queued | running | succeeded | failed | cancelled | dead | waiting (for an approval)
    # Titles, payloads, results and errors carry user content (prompts, scam-check text, drafts...): encrypted.
    title: Mapped[str] = mapped_column(EncryptedText("jobs.title"), default="")
    payload: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("jobs.payload"), default=dict)
    result: Mapped[dict[str, Any] | None] = mapped_column(EncryptedJSON("jobs.result"), default=None)
    error: Mapped[str | None] = mapped_column(EncryptedText("jobs.error"), default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=2)
    timeout_s: Mapped[int] = mapped_column(Integer, default=900)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, default=None)
    device_id: Mapped[int | None] = mapped_column(Integer, default=None)
    idempotency_key: Mapped[str | None] = mapped_column(String(80), unique=True, default=None)
    worker: Mapped[str | None] = mapped_column(String(64), default=None)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class JobLog(Base):
    __tablename__ = "job_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True, default=None)
    level: Mapped[str] = mapped_column(String(10), default="info")  # debug | info | step | warn | error | ok
    source: Mapped[str] = mapped_column(String(40), default="system")
    message: Mapped[str] = mapped_column(EncryptedText("job_logs.message"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
