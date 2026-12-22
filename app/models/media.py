"""Characters (persona + cloned voice) and the media library (generated/uploaded music, video, images, links)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["Character", "MediaItem"]


class Character(TimestampMixin, Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    persona: Mapped[str] = mapped_column(EncryptedText("characters.persona"))
    greeting: Mapped[str] = mapped_column(String(400), default="")
    avatar_file_id: Mapped[int | None] = mapped_column(Integer, default=None)
    voice_mode: Mapped[str] = mapped_column(String(12), default="default")  # default | clone
    voice_name: Mapped[str | None] = mapped_column(String(64), default=None)  # library key in the voice server
    voice_sample_file_id: Mapped[int | None] = mapped_column(Integer, default=None)
    voice_transcript: Mapped[str | None] = mapped_column(EncryptedText("characters.voice_transcript"), default=None)
    voice_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    consent: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=False)


class MediaItem(TimestampMixin, Base):
    __tablename__ = "media_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), index=True)  # music | video | image | link
    title: Mapped[str] = mapped_column(String(200))
    file_id: Mapped[int | None] = mapped_column(Integer, default=None)
    url: Mapped[str | None] = mapped_column(String(600), default=None)
    source: Mapped[str] = mapped_column(String(16), default="generated")  # generated | upload | youtube | web
    moods: Mapped[list[str]] = mapped_column(JSON, default=list)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    prompt: Mapped[str | None] = mapped_column(EncryptedText("media.prompt"), default=None)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    plays: Mapped[int] = mapped_column(Integer, default=0)
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
