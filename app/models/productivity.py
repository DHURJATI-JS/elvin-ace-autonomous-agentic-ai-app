"""Notes, to-dos, reminders, contacts, e-mail, notifications and the audit log."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import embedding_type

__all__ = ["AuditLog", "Contact", "EmailMessage", "Note", "Notification", "Reminder", "SenderBlock", "Todo"]


class Note(TimestampMixin, Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(EncryptedText("notes.title"))
    body: Mapped[str] = mapped_column(EncryptedText("notes.body"), default="")
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    project_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)


class Todo(TimestampMixin, Base):
    __tablename__ = "todos"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(EncryptedText("todos.title"))
    notes: Mapped[str | None] = mapped_column(EncryptedText("todos.notes"), default=None)
    priority: Mapped[int] = mapped_column(Integer, default=2)  # 1 high, 2 normal, 3 low
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    done: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    project_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class Reminder(TimestampMixin, Base):
    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(EncryptedText("reminders.text"))
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    repeat: Mapped[str] = mapped_column(String(12), default="none")  # none | daily | weekly | monthly
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    source_chat_id: Mapped[int | None] = mapped_column(Integer, default=None)


class Contact(TimestampMixin, Base):
    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(EncryptedText("contacts.name"))
    email: Mapped[str | None] = mapped_column(EncryptedText("contacts.email"), default=None)
    phone: Mapped[str | None] = mapped_column(EncryptedText("contacts.phone"), default=None)
    notes: Mapped[str | None] = mapped_column(EncryptedText("contacts.notes"), default=None)
    handles: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("contacts.handles"), default=dict)  # whatsapp...
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    trust: Mapped[float] = mapped_column(Float, default=0.5)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    email_hash: Mapped[str | None] = mapped_column(String(64), default=None, index=True)  # lookup without decrypting


class EmailMessage(TimestampMixin, Base):
    __tablename__ = "emails"

    id: Mapped[int] = mapped_column(primary_key=True)
    folder: Mapped[str] = mapped_column(String(16), default="inbox", index=True)
    # inbox | sent | drafts | outbox | quarantine | spam | blocked | trash
    message_id: Mapped[str | None] = mapped_column(String(300), default=None, index=True)
    thread_id: Mapped[str | None] = mapped_column(String(300), default=None)
    from_addr: Mapped[str] = mapped_column(EncryptedText("emails.from"), default="")
    to_addrs: Mapped[str] = mapped_column(EncryptedText("emails.to"), default="")
    subject: Mapped[str] = mapped_column(EncryptedText("emails.subject"), default="")
    body: Mapped[str] = mapped_column(EncryptedText("emails.body"), default="")
    sender_hash: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    # normal | urgent | important | promotion | spam | scam | manipulation | phishing
    classification: Mapped[str] = mapped_column(String(16), default="normal", index=True)
    risk_score: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    hidden_for_wellbeing: Mapped[bool] = mapped_column(Boolean, default=False)


class SenderBlock(TimestampMixin, Base):
    __tablename__ = "sender_blocks"

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), index=True)  # email | whatsapp | telegram | sms | other
    value_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 of the normalised address/handle
    display: Mapped[str] = mapped_column(EncryptedText("sender_blocks.display"))
    reason: Mapped[str] = mapped_column(EncryptedText("sender_blocks.reason"), default="")  # why: never empty
    platform_blocked: Mapped[bool] = mapped_column(Boolean, default=False)  # also blocked on the platform itself


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), default="general")
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | success | warn | urgent
    # Notification texts quote user content (message previews, contact names, file names): encrypted at rest.
    title: Mapped[str] = mapped_column(EncryptedText("notifications.title"))
    body: Mapped[str] = mapped_column(EncryptedText("notifications.body"), default="")
    link: Mapped[str | None] = mapped_column(String(300), default=None)
    read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(32), default="user")  # user | ai | device:<id> | system
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str] = mapped_column(String(300), default="")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    ip: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
