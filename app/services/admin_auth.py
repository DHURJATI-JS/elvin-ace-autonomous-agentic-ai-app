"""Single admin account whose login lives in .env (ADMIN_USERNAME / ADMIN_PASSWORD), logged in on many devices.

* ``ensure_admin`` (startup) creates the account or updates its bcrypt hash when the .env password changed.
* Sessions record the device (client-id cookie, IP, browser label) for the Devices page; at most
  LIMITS["sessions_total"] active logins - the least recently used one is signed out when exceeded (its live
  sockets are closed too).
* Blocked browser devices (client id / IP) are refused at login and their sessions are revoked.
* A changed ADMIN_PASSWORD signs every device out (all sessions deleted, sockets closed).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.guards import set_blocked
from app.core.limits import LIMITS
from app.core.security import hash_password, needs_rehash, verify_password
from app.models.devices import BlockedClient
from app.models.user import User
from app.models.user_session import UserSession

logger = logging.getLogger(__name__)


async def ensure_admin(db: AsyncSession) -> User | None:
    s = get_settings()
    password = s.ADMIN_PASSWORD.get_secret_value() if s.ADMIN_PASSWORD else ""
    username = (s.ADMIN_USERNAME or "admin").strip().lower()
    if not password:
        logger.error("ADMIN_PASSWORD is not set in .env - nobody can log in (run scripts/init_env.py)")
        return None
    user = (await db.execute(select(User).order_by(User.id).limit(1))).scalar_one_or_none()
    if user is None:
        user = User(email=username, password_hash=await hash_password(password), is_active=True, prefs={})
        db.add(user)
        await db.commit()
        logger.info("admin account '%s' created from .env", username)
        return user
    changed = False
    if user.email != username:
        user.email = username
        changed = True
    signed_out = False
    if not await verify_password(password, user.password_hash):
        user.password_hash = await hash_password(password)
        await db.execute(delete(UserSession).where(UserSession.user_id == user.id))
        changed = signed_out = True
        logger.info("admin password changed in .env: hash updated, all sessions signed out")
    if not user.is_active:
        user.is_active = True
        changed = True
    if changed:
        await db.commit()
    if signed_out:  # normally at startup (nobody connected yet); also closes live sockets if run later
        from app.services.realtime import disconnect_user

        await disconnect_user(user.id, "the password changed")
    return user


async def check_login(db: AsyncSession, username: str, password: str) -> User | None:
    user = (await db.execute(select(User).order_by(User.id).limit(1))).scalar_one_or_none()
    ok_name = user is not None and username.strip().lower() == user.email
    ok_pw = await verify_password(password, user.password_hash if user else None)
    if not (ok_name and ok_pw and user is not None and user.is_active):
        return None
    if needs_rehash(user.password_hash):  # BCRYPT_ROUNDS changed since the hash was made
        user.password_hash = await hash_password(password)
    user.previous_login_at = user.last_login_at
    user.last_login_at = datetime.now(UTC)
    await db.commit()
    return user


async def enforce_session_cap(db: AsyncSession, user_id: int) -> int:
    # Most recently active first; a session that was never "seen" yet counts from its creation time, so a brand
    # new login is never the one that gets evicted.
    rows = (await db.execute(select(UserSession).where(UserSession.user_id == user_id)
                             .order_by(func.coalesce(UserSession.last_seen_at, UserSession.created_at).desc(),
                                       UserSession.created_at.desc()))).scalars().all()
    extra = rows[LIMITS["sessions_total"]:]
    evicted = [row.id for row in extra]
    for row in extra:
        await db.delete(row)
    if extra:
        await db.commit()
        from app.services.realtime import disconnect_sessions

        await disconnect_sessions(evicted, "signed out (more than the allowed number of devices)")
    return len(extra)


async def refresh_blocklist(db: AsyncSession) -> None:
    rows = (await db.execute(select(BlockedClient))).scalars().all()
    set_blocked({r.client_id for r in rows if r.client_id}, {r.ip for r in rows if r.ip})


#: Wrong passwords allowed for actions that ask for the password again (approvals, vault, deletions, resets)
#: before those checks lock for the rest of the window.
STEP_UP_LIMIT = "5/15minutes"
STEP_UP_LOCK_S = 900


async def password_ok(db: AsyncSession, user_id: int, password: str) -> bool:
    """The password re-check of risky actions (approvals, vault, purge, project/code deletion, global reset).

    Every wrong password is audited; after 5 in 15 minutes the checks are locked (HTTP 429, even for the right
    password) and an urgent notification goes to every device, so a borrowed, unlocked device cannot guess it.
    The right password clears the counter.
    """
    from fastapi import HTTPException

    from app.core.rate_limit import clear_limit, hit_limit, limit_reached
    from app.services.notifications import audit, notify

    key = ("step-up", str(user_id))
    if limit_reached(STEP_UP_LIMIT, *key):
        await audit("auth.step_up_locked", "password re-check refused", {"user_id": user_id})
        raise HTTPException(429, "Too many wrong passwords - password checks are locked for 15 minutes. "
                                 "Nothing was done.", headers={"Retry-After": str(STEP_UP_LOCK_S)})
    user = await db.get(User, user_id)
    if bool(user) and await verify_password(password or "", user.password_hash):
        clear_limit(STEP_UP_LIMIT, *key)
        return True
    hit_limit(STEP_UP_LIMIT, *key)
    await audit("auth.step_up_failed", "wrong password on a password-protected action", {"user_id": user_id})
    if limit_reached(STEP_UP_LIMIT, *key):
        await notify("Password checks locked", "5 wrong passwords were entered for password-protected actions. "
                     "Those actions are locked for 15 minutes. If this was not you, sign out unknown devices and "
                     "change ADMIN_PASSWORD in .env.", level="urgent", kind="security", link="/devices")
    return False
