"""When each client (browser) was last seen - for the "finished while you were away" summary (app/services/away.py).

Holds no user content (an opaque key, the user id and timestamps), so nothing here needs encryption at rest.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

__all__ = ["ClientPresence"]


class ClientPresence(Base):
    __tablename__ = "client_presence"

    #: SHA-256 (hex) of the browser's client id cookie, or of the login session when there is no such cookie.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    #: The last time this client had a visible Elvin Ace tab (page loads, tab focus, a heartbeat every minute).
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    #: The last time a summary was shown to this client.
    summary_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
