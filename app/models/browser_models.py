"""Tables of the built-in browser: pages sent along with chat messages (AI panel) and hidden elements."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["ChatPage", "ElementRule", "SiteHint"]


class ChatPage(Base):
    """A web page the user asked about from the browser's AI panel: the text the answers of that chat read
    (app/services/browser/page_context.py). Where the user went and what they read is personal: encrypted."""

    __tablename__ = "chat_pages"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(EncryptedText("chat_pages.url"))
    title: Mapped[str] = mapped_column(EncryptedText("chat_pages.title"), default="")
    text: Mapped[str] = mapped_column(EncryptedText("chat_pages.text"), default="")
    selection: Mapped[str] = mapped_column(EncryptedText("chat_pages.selection"), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ElementRule(TimestampMixin, Base):
    """An element the user hid on a site (app/services/browser/element_blocker.py). ``site`` is a host name without
    ``www.``; the rule applies to it and its sub-domains. ``selector`` is always the sanitised form."""

    __tablename__ = "browser_element_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    site: Mapped[str] = mapped_column(String(253), index=True)
    selector: Mapped[str] = mapped_column(String(600))
    label: Mapped[str] = mapped_column(EncryptedText("browser_element_rules.label"), default="")  # text on the page
    kind: Mapped[str] = mapped_column(String(12), default="this")  # this | similar
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class SiteHint(TimestampMixin, Base):
    """What got Elvin to a goal on a web site, in words ("menu button at the top left", "link in the opened menu"): a
    hint for the next visit, never instructions (app/services/browser/site_hints.py). It holds no page text, address,
    selector or anything the user typed; which sites were visited is personal, so the site is encrypted."""

    __tablename__ = "browser_site_hints"

    id: Mapped[int] = mapped_column(primary_key=True)
    site: Mapped[str] = mapped_column(EncryptedText("browser_site_hints.site"))
    goal_kind: Mapped[str] = mapped_column(String(12))  # find | open | setting | account
    route: Mapped[str] = mapped_column(String(12), default="browse")  # browse | search
    path: Mapped[list[str]] = mapped_column(EncryptedJSON("browser_site_hints.path"), default=list)
    landmarks: Mapped[dict[str, str]] = mapped_column(EncryptedJSON("browser_site_hints.landmarks"), default=dict)
    uses: Mapped[int] = mapped_column(Integer, default=1)
    misses: Mapped[int] = mapped_column(Integer, default=0)  # runs in a row that did not reach their goal
    changes: Mapped[int] = mapped_column(Integer, default=0)  # how often the site was found changed
