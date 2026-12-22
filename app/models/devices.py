"""Controlled devices (up to 10), pairing codes, device commands and blocked browser clients."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["BlockedClient", "Device", "DeviceCommand", "DevicePairing"]


class Device(TimestampMixin, Base):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="agent")  # agent | extension
    os: Mapped[str] = mapped_column(String(40), default="")
    hostname: Mapped[str] = mapped_column(String(120), default="")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list)
    info: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    online: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    blocked_reason: Mapped[str | None] = mapped_column(EncryptedText("devices.blocked_reason"), default=None)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_ip: Mapped[str | None] = mapped_column(String(64), default=None)


class DevicePairing(Base):
    __tablename__ = "device_pairings"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="agent")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DeviceCommand(Base):
    __tablename__ = "device_commands"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(48))
    # Typed text, OCR results and command output are user content: encrypted at rest.
    args: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("device_commands.args"), default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|sent|ok|error|timeout|refused
    result: Mapped[dict[str, Any] | None] = mapped_column(EncryptedJSON("device_commands.result"), default=None)
    error: Mapped[str | None] = mapped_column(EncryptedText("device_commands.error"), default=None)
    requested_by: Mapped[str] = mapped_column(String(64), default="user")  # user | ai | device:<id>
    approval_id: Mapped[int | None] = mapped_column(Integer, default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class BlockedClient(Base):
    """A browser device (client id cookie and/or IP) that may no longer use the app."""

    __tablename__ = "blocked_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    ip: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    label: Mapped[str] = mapped_column(String(200), default="")
    reason: Mapped[str] = mapped_column(EncryptedText("blocked_clients.reason"), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
