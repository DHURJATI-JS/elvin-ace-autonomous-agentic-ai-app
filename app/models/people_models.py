"""Details of a blocked person or sender (``sender_blocks``): who added the block, why, and what each site says."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["BlockDetail"]


class BlockDetail(TimestampMixin, Base):
    """One row per ``SenderBlock`` (older blocks may have none). Everything that names the person or quotes their
    messages is encrypted, like contacts."""

    __tablename__ = "block_details"

    id: Mapped[int] = mapped_column(primary_key=True)
    block_id: Mapped[int] = mapped_column(Integer, ForeignKey("sender_blocks.id", ondelete="CASCADE"), unique=True,
                                          index=True)
    identity: Mapped[str] = mapped_column(EncryptedText("block_details.identity"), default="")  # normalised address
    added_by: Mapped[str] = mapped_column(String(16), default="user")  # user | ai (suggested, approved) | auto
    source: Mapped[str] = mapped_column(String(24), default="page")  # page | mail | chat | scan | auto
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("block_details.evidence"), default=list)
    # platform -> {"status": queued|blocked|needs_login|site_changed|not_found|..., "note": str, "at": iso}
    sites: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("block_details.sites"), default=dict)
