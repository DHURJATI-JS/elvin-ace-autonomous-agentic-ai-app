"""Learned landmarks: how a control of an app's window looked and where it was when it last did its job."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON
from app.db.base import Base, TimestampMixin

__all__ = ["LearnedLandmark"]


class LearnedLandmark(TimestampMixin, Base):
    """``owner`` "recipe:<id>" (a local override of a built-in recipe - its file is never changed), "procedure:<id>"
    (the user's own steps) or "app:<key>"; ``data`` = names, role, nearby texts, usual area, automation id. One row per
    device: the same app can look different on another computer. Window texts are private: encrypted."""

    __tablename__ = "learned_landmarks"
    __table_args__ = (UniqueConstraint("owner", "landmark", "device_id", name="uq_learned_landmark"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(String(120), index=True)
    landmark: Mapped[str] = mapped_column(String(60))
    device_id: Mapped[int] = mapped_column(Integer, default=0)  # 0 = any device
    data: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("learned_landmarks.data"), default=dict)
    changes: Mapped[int] = mapped_column(Integer, default=0)  # how often the control had changed
