"""What the previews of links in replies were made from (app/services/link_previews.py): a cache, never user data."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["LinkPreview"]


class LinkPreview(TimestampMixin, Base):
    """One web address. It says what was read in a chat, so address, details and picture are encrypted and ``key`` is a
    keyed hash (the address cannot be guessed from it)."""

    __tablename__ = "link_previews"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    url: Mapped[str] = mapped_column(EncryptedText("link_previews.url"))
    data: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("link_previews.data"), default=dict)  # {} = no preview
    image: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)  # encrypt_bytes()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
