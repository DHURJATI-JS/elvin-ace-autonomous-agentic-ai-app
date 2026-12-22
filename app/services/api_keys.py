"""In-app API keys for the OpenAI-compatible API (``/v1``) and the external API (``/api/ext/v1``, docs/API.md).

* A key is ``elv_`` + 43 random URL-safe characters (256 bits). It is shown to the user exactly once.
* The database stores only ``HMAC-SHA256(pepper, key)`` (``api_keys.key_hash``) plus a short display prefix. The
  pepper is derived from SECRET_KEY, so a leaked database alone cannot be used to test guessed keys; rotating
  SECRET_KEY invalidates every API key.
* Lookup is by the HMAC digest (indexed, constant work per request), followed by a constant-time comparison.
* Revoked keys stay listed (audit trail) and never authenticate again. Neither do expired ones, nor any key from an
  address its policy does not list (app/services/api_policy.py).
* Whoever creates a key also creates its policy and chat (``api_policy.ensure``; its first call does so otherwise).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.system import ApiKey

KEY_PREFIX = "elv_"
#: At most this many active (not revoked) keys.
MAX_ACTIVE_KEYS = 20
#: last_used_at is written at most once per this many seconds per key (no write on every request).
TOUCH_EVERY_S = 60


class ApiKeyError(ValueError):
    pass


def _pepper() -> bytes:
    secret = get_settings().secret_key.encode("utf-8")
    return hashlib.sha256(b"elvin-ace/api-keys/v1|" + secret).digest()


def hash_key(raw: str) -> str:
    """HMAC-SHA256 hex digest of a raw key (64 chars, the only form that is stored)."""
    return hmac.new(_pepper(), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def looks_like_key(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(KEY_PREFIX) and 20 <= len(raw) <= 120 and raw.isascii()


def key_dict(row: ApiKey) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "prefix": row.prefix, "revoked": row.revoked,
            "created_at": _iso(row.created_at), "last_used_at": _iso(row.last_used_at)}


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


async def create_key(db: AsyncSession, name: str) -> tuple[ApiKey, str]:
    name = " ".join((name or "").split())[:80]
    if not name:
        raise ApiKeyError("Give the key a name (e.g. the app that will use it).")
    active = int((await db.execute(select(func.count()).select_from(ApiKey)
                                   .where(ApiKey.revoked.is_(False)))).scalar_one())
    if active >= MAX_ACTIVE_KEYS:
        raise ApiKeyError(f"Limit reached: at most {MAX_ACTIVE_KEYS} active API keys. Revoke an old one first.")
    raw = generate_key()
    row = ApiKey(name=name, prefix=raw[:12], key_hash=hash_key(raw), revoked=False)
    db.add(row)
    await db.flush()
    return row, raw


async def check_key(db: AsyncSession, raw: str | None, *, ip: str | None = None) -> tuple[ApiKey | None, str]:
    """``(key, "ok")``, or why it may not be used: "invalid", "revoked", "expired" or "ip" (not an address its policy
    lists; only checked when ``ip`` is given). The key row comes with every reason but "invalid". Updates
    last_used_at (throttled); the caller commits."""
    from app.services import api_policy

    if not looks_like_key(raw):
        return None, "invalid"
    digest = hash_key(raw or "")
    row = (await db.execute(select(ApiKey).where(ApiKey.key_hash == digest))).scalar_one_or_none()
    if row is None or not hmac.compare_digest(row.key_hash, digest):
        return None, "invalid"
    if row.revoked:
        return row, "revoked"
    now = datetime.now(UTC)
    policy = await api_policy.load(db, row.id)
    if policy is not None:
        expires = api_policy.aware(policy.expires_at)
        if expires is not None and expires <= now:
            return row, "expired"
        if ip is not None and not api_policy.ip_allowed(ip, policy.ip_allowlist):
            return row, "ip"
    last = row.last_used_at
    if last is None or (last if last.tzinfo else last.replace(tzinfo=UTC)) < now - timedelta(seconds=TOUCH_EVERY_S):
        row.last_used_at = now
    return row, "ok"


async def verify_key(db: AsyncSession, raw: str | None, *, ip: str | None = None) -> ApiKey | None:
    """The active key row for ``raw`` or None (:func:`check_key` says why)."""
    row, reason = await check_key(db, raw, ip=ip)
    return row if reason == "ok" else None


async def revoke_key(db: AsyncSession, key_id: int) -> ApiKey:
    row = await db.get(ApiKey, key_id)
    if row is None:
        raise LookupError("API key not found")
    row.revoked = True
    await db.flush()
    return row
