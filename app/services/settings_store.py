"""Small key/value settings store (encrypted JSON values) for runtime preferences changed in the UI."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import CryptoError, decrypt_text, encrypt_text
from app.models.system import AppSetting


async def get_setting(db: AsyncSession, key: str, default: Any = None) -> Any:
    row = await db.get(AppSetting, key)
    return default if row is None or row.value is None else row.value


async def set_setting(db: AsyncSession, key: str, value: Any) -> None:
    row = await db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    await db.flush()


# ------------------------------------------------------------------ GitHub token (coding agent, "Connect GitHub")
#: The GitHub token connected in the UI. The whole row is encrypted at rest (EncryptedJSON) and the token inside
#: it once more with its own purpose, so it never appears in plain text in the database or in a settings dump.
#: Preferred over GITHUB_TOKEN in .env while it is set; it is never sent back to the browser.
GITHUB_TOKEN_KEY = "code.github_token"  # noqa: S105 - the settings key, not a secret
_GITHUB_TOKEN_PURPOSE = "app_settings.code.github_token"  # noqa: S105 - encryption purpose label


async def get_github_token(db: AsyncSession) -> dict[str, Any] | None:
    """``{"token", "login", "scopes", "connected_at"}`` of the account connected in the UI, or None."""
    data = await get_setting(db, GITHUB_TOKEN_KEY)
    if not isinstance(data, dict) or not data.get("token"):
        return None
    try:
        token = decrypt_text(str(data["token"]), _GITHUB_TOKEN_PURPOSE)
    except CryptoError:
        return None
    return {**data, "token": token}


async def set_github_token(db: AsyncSession, token: str, *, login: str, scopes: list[str] | None = None) -> None:
    await set_setting(db, GITHUB_TOKEN_KEY, {"token": encrypt_text(token, _GITHUB_TOKEN_PURPOSE), "login": login,
                                             "scopes": list(scopes or [])[:20],
                                             "connected_at": datetime.now(UTC).isoformat()})


async def clear_github_token(db: AsyncSession) -> bool:
    """Forget the connected token (GITHUB_TOKEN in .env, if any, is used again). True when one was stored."""
    row = await db.get(AppSetting, GITHUB_TOKEN_KEY)
    if row is None:
        return False
    await db.delete(row)
    await db.flush()
    return True
