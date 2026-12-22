"""The failure playbook (app/services/playbook.py): every tool failure in a structured form, and the rules concluded
from them - what exactly to do the next time a tool fails the same way."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["PlaybookRule", "ToolFailure"]


class ToolFailure(TimestampMixin, Base):
    """One failed tool call. ``signature`` is the error with every value replaced by a placeholder and every unknown
    word by ``<w>`` (``playbook.signature_of``): it holds no personal data and groups the same failures. The raw
    error, the arguments and the fix (which may hold an answer of the user) are encrypted."""

    __tablename__ = "tool_failures"

    id: Mapped[int] = mapped_column(primary_key=True)
    tool: Mapped[str] = mapped_column(String(80), index=True)
    signature: Mapped[str] = mapped_column(String(240), index=True)
    intent: Mapped[str] = mapped_column(String(80), default="")  # intents of the request ("device,network")
    arg: Mapped[str | None] = mapped_column(String(64), default=None)  # the argument the error is about
    raw: Mapped[str] = mapped_column(EncryptedText("tool_failures.raw"), default="")
    args: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("tool_failures.args"), default=dict)
    outcome: Mapped[str] = mapped_column(String(12), default="open", index=True)  # open | fixed | failed
    via: Mapped[str | None] = mapped_column(String(12), default=None)  # rule | code | model | user
    fix_key: Mapped[str | None] = mapped_column(String(80), default=None, index=True)
    fix: Mapped[dict[str, Any] | None] = mapped_column(EncryptedJSON("tool_failures.fix"), default=None)
    rule_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    origin: Mapped[str] = mapped_column(String(12), default="user", index=True)  # user | training (the AI soak test)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)


class PlaybookRule(TimestampMixin, Base):
    """What to do about one kind of failure. ``origin``: builtin (shipped in code), training (concluded from the AI
    training runs alone), user (from the user's own runs) or import (training/playbook.json). Cause, instruction and
    action are written by code from the signature and the tools' own names: they hold no personal data."""

    __tablename__ = "playbook_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    origin: Mapped[str] = mapped_column(String(12), default="user", index=True)
    tool: Mapped[str] = mapped_column(String(80), index=True)  # exact name, or a pattern ("device.*") for built-ins
    signature: Mapped[str] = mapped_column(String(240), index=True)
    cause: Mapped[str] = mapped_column(String(300), default="")
    instruction: Mapped[str] = mapped_column(String(600), default="")
    action: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # the user's switch
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)  # active | demoted
    confidence: Mapped[float] = mapped_column(Float, default=0.7)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    tries: Mapped[int] = mapped_column(Integer, default=0)  # uses whose outcome is known
    successes: Mapped[int] = mapped_column(Integer, default=0)
    evidence_tries: Mapped[int] = mapped_column(Integer, default=0)  # the failures it was concluded from
    evidence_successes: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    demoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: the last failure before the rule was demoted: only later ones can show that it works again
    evidence_after: Mapped[int] = mapped_column(Integer, default=0)
