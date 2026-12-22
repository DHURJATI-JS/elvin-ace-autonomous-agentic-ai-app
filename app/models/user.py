"""User accounts (table ``users``).

Elvin Ace has one account, created and checked from ADMIN_USERNAME / ADMIN_PASSWORD in
``app/services/admin_auth.py``; logins become server-side sessions (``app/models/user_session.py``,
``app/services/auth_sessions.py``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String, true
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

__all__ = ["User"]


class User(TimestampMixin, Base):
    """One registered account: an e-mail address and a bcrypt password hash."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The login name (ADMIN_USERNAME, stored lower-cased by app/services/admin_auth.py); the column
    # name dates from e-mail logins.
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    # bcrypt hash (app/core/security.py), never the password itself.
    password_hash: Mapped[str] = mapped_column(String(255))
    # False blocks the account: no new logins, and existing sessions stop working on the next
    # request. default= is used by ORM inserts, server_default= gives the column a database DEFAULT.
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    # Set by check_login() on each password login; None until the first one.
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Elvin Ace: accepted legal notice version and UI preferences (theme, effort default, notifications...).
    legal_accepted: Mapped[str | None] = mapped_column(String(16), default=None)
    prefs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # Not a column (no annotation, so SQLAlchemy ignores it): check_login() puts the login
    # before the current one here.
    previous_login_at = None

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email!r}>"
