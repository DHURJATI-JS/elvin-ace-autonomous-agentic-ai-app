"""AI models and agents the assistant can command (app/services/model_registry.py, the ``models.*`` tools).

One row per entry the user registered. ``kind``:

* ``api`` - an OpenAI-compatible endpoint (``base_url`` + ``model``) or Anthropic; ``api_key`` is encrypted at rest
  and never leaves the server;
* ``cli`` - an argv template (``command``, e.g. ``["codex", "exec", "{prompt}"]``) run on a paired ``device`` in
  ``folder`` through the device command channel;
* ``app`` - a desktop chat ``app`` on a paired ``device``, driven through its UI (``device.operate``).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["DelegateModel"]


class DelegateModel(TimestampMixin, Base):
    __tablename__ = "delegate_models"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(String(500), default="")
    kind: Mapped[str] = mapped_column(String(8), default="api")  # api | cli | app
    provider: Mapped[str] = mapped_column(String(16), default="openai")  # api: openai (compatible) | anthropic
    base_url: Mapped[str] = mapped_column(String(400), default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    api_key: Mapped[str | None] = mapped_column(EncryptedText("delegate_models.api_key"), default=None)
    command: Mapped[list[str]] = mapped_column(JSON, default=list)  # cli: argv template, one token per argument
    prompt_via: Mapped[str] = mapped_column(String(8), default="arg")  # cli: arg ({prompt} token) | stdin
    device: Mapped[str] = mapped_column(String(80), default="")  # cli / app: device id or name ("this device")
    folder: Mapped[str] = mapped_column(String(400), default="")  # cli: the allowed working folder
    app: Mapped[str] = mapped_column(String(80), default="")  # app: the desktop app's name
    timeout_s: Mapped[int] = mapped_column(Integer, default=120)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
