"""Settings (/settings): appearance, default effort, notification sounds, wellbeing sensitivities, API keys for the
OpenAI-compatible API, integrations status (never any secret), feature availability, limits and the GLOBAL RESET.

Global reset = two server-enforced steps (password + typed CONFIRM, then the second "are you absolutely sure"
confirmation with a one-time token) - see app/services/reset.py.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

import regex as re
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.config import env, get_settings
from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.rate_limit import hit_limit
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.system import ApiKey
from app.services import api_keys, api_policy, reset, self_audit
from app.services import memory as memory_svc
from app.services.device_profile import media_limits
from app.services.model_manager import get_manager
from app.services.notifications import audit
from app.services.realtime import sync
from app.services.settings_store import get_setting, set_setting

router = APIRouter(tags=["settings"])
NAV = [{"label": "Settings", "href": "/settings", "icon": "settings", "order": 90, "group": "System"}]

DEFAULT_PREFS: dict[str, Any] = {"theme": "dark", "default_effort": "medium",
                                 "notifications": {"sound": False, "speak": False}}
WELLBEING_KEY = "wellbeing.sensitivities"
MAX_SENSITIVITIES = 30
_SENSITIVITY_RE = re.compile(r"^[\p{L}\p{N}][\p{L}\p{N} '’/&+-]{0,39}$")


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def prefs_of(user: Any) -> dict[str, Any]:
    stored = dict(user.prefs or {})
    notif = {**DEFAULT_PREFS["notifications"], **(stored.get("notifications") or {})}
    theme = stored.get("theme") if stored.get("theme") in ("light", "dark", "system") else DEFAULT_PREFS["theme"]
    effort = stored.get("default_effort")
    effort = effort if effort in ("low", "medium", "high", "max") else DEFAULT_PREFS["default_effort"]
    return {"theme": theme, "default_effort": effort, "notifications": notif}


def _host(url: str) -> str:
    try:
        parts = urlsplit(url)
        return f"{parts.hostname}:{parts.port}" if parts.port else (parts.hostname or "")
    except ValueError:
        return ""


def integrations() -> list[dict[str, Any]]:
    """What is configured - booleans and host names only, never a key, token or password."""
    s = get_settings()
    kokoro = env("KOKORO_BASE_URL", "") or ""
    smtp_ok = bool(s.SMTP_HOST and s.SMTP_USER and s.SMTP_PASSWORD)
    imap_ok = bool(s.IMAP_HOST and s.IMAP_USER and s.IMAP_PASSWORD)
    from app.services.code.gitcore import stored_login, token_source

    github_source, github_login = token_source(), stored_login()
    return [
        {"key": "gateway", "label": "LLM gateway - Gemma (primary)", "configured": bool(s.GATEWAY_BASE_URL),
         "detail": f"{_host(s.GATEWAY_BASE_URL)} · API key {'set' if s.GATEWAY_API_KEY else 'not set'}"},
        {"key": "gateway_control", "label": "Gateway GPU hand-over", "configured": bool(s.GATEWAY_CONTROL_KEY),
         "detail": "control key set" if s.GATEWAY_CONTROL_KEY else
         "no GATEWAY_CONTROL_KEY - exclusive GPU models cannot ask the gateway for the GPU"},
        {"key": "dmr", "label": "Docker Model Runner (fallback Gemma, Qwen coder)", "configured": bool(s.DMR_BASE_URL),
         "detail": _host(s.DMR_BASE_URL)},
        {"key": "claude", "label": "Claude (optional cloud fallback)", "configured": bool(s.ANTHROPIC_API_KEY),
         "detail": f"model {s.ANTHROPIC_MODEL}" if s.ANTHROPIC_API_KEY else "off - everything stays local"},
        {"key": "smtp", "label": "Sending e-mail (SMTP)", "configured": smtp_ok,
         "detail": (f"{s.SMTP_HOST}:{s.SMTP_PORT}{' · STARTTLS' if s.SMTP_STARTTLS else ''}" if s.SMTP_HOST
                    else "SMTP_HOST is empty") + ("" if smtp_ok or not s.SMTP_HOST else " · user/password missing")},
        {"key": "imap", "label": "Reading e-mail (IMAP)", "configured": imap_ok,
         "detail": (f"{s.IMAP_HOST}:{s.IMAP_PORT}" if s.IMAP_HOST else "IMAP_HOST is empty")
         + ("" if imap_ok or not s.IMAP_HOST else " · user/password missing")},
        {"key": "github", "label": "GitHub", "configured": bool(github_source),
         "detail": {"ui": f"connected in the app{f' as @{github_login}' if github_login else ''} (token never shown)",
                    "env": "GITHUB_TOKEN in .env (never shown)"}.get(github_source or "",
                                                                     "not connected - repo upload uses the browser")},
        {"key": "kokoro", "label": "Kokoro TTS (default voice)", "configured": bool(kokoro),
         "detail": _host(kokoro) if kokoro else "browser speech synthesis is used"},
        {"key": "clamav", "label": "ClamAV virus scanner", "configured": s.CLAMAV_ENABLED,
         "detail": f"{s.CLAMAV_HOST}:{s.CLAMAV_PORT} · uploads refused when it is down" if s.CLAMAV_ENABLED
         else "disabled"},
        {"key": "redis", "label": "Redis (queue, live sync, limits)", "configured": s.REDIS_ENABLED,
         "detail": _host(s.REDIS_URL) if s.REDIS_ENABLED else "disabled - in-process fallback"},
    ]


@router.get("/settings", response_class=HTMLResponse, name="settings_page")
async def settings_page(user: CurrentUser) -> Response:
    return render("settings/index.html", {"title": "Settings", "prefs": prefs_of(user),
                                          "confirm_word": reset.CONFIRM_WORD})


@router.get("/api/settings")
async def api_settings(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    stored = await get_setting(db, WELLBEING_KEY, []) or []
    active = int((await db.execute(select(func.count()).select_from(ApiKey).where(ApiKey.revoked.is_(False))))
                 .scalar_one())
    return {"prefs": prefs_of(user), "wellbeing": {"sensitivities": list(stored)},
            "integrations": integrations(), "features": get_manager().feature_status(),
            "api_keys": {"active": active, "max": api_keys.MAX_ACTIVE_KEYS},
            "limits": {**dict(LIMITS), **media_limits().settings_view()}, "account": {"username": user.email}}


@router.get("/api/settings/prefs")
async def api_get_prefs(user: CurrentUser) -> dict[str, Any]:
    """Light-weight read used on every page (palette.js): theme, default effort, notification sound/voice."""
    return {"prefs": prefs_of(user)}


class NotificationPrefs(BaseModel):
    sound: bool | None = None
    speak: bool | None = None


class PrefsPatch(BaseModel):
    theme: Literal["light", "dark", "system"] | None = None
    default_effort: Literal["low", "medium", "high", "max"] | None = None
    notifications: NotificationPrefs | None = None


@router.patch("/api/settings/prefs")
async def api_prefs(body: PrefsPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    prefs = dict(user.prefs or {})
    if body.theme is not None:
        prefs["theme"] = body.theme
    if body.default_effort is not None:
        prefs["default_effort"] = body.default_effort
    if body.notifications is not None:
        current = dict(prefs.get("notifications") or {})
        current.update({k: v for k, v in body.notifications.model_dump().items() if v is not None})
        prefs["notifications"] = current
    user.prefs = prefs  # a new dict, so SQLAlchemy sees the change
    await db.commit()
    merged = prefs_of(user)
    await sync(user.id, "settings", "update", None, {"prefs": merged})
    return {"ok": True, "prefs": merged}


class Wellbeing(BaseModel):
    sensitivities: list[str] = Field(default_factory=list, max_length=MAX_SENSITIVITIES)


@router.get("/api/settings/security")
async def api_security(user: CurrentUser) -> dict[str, Any]:
    """The last check of Elvin's own packages for known vulnerabilities (app/services/self_audit.py)."""
    hours = LIMITS.get("self_audit_hours")
    return {"result": await self_audit.latest(), "every_hours": hours,
            "about": "Only package names and versions are sent to OSV.dev, the open vulnerability database."}


@router.post("/api/settings/security/check")
async def api_security_check(user: CurrentUser) -> dict[str, Any]:
    """Check Elvin's own packages now (at most once a minute)."""
    try:
        return {"result": await self_audit.run(manual=True)}
    except RuntimeError as exc:
        raise HTTPException(429, str(exc)) from exc


@router.get("/api/settings/wellbeing")
async def api_wellbeing(user: CurrentUser, db: DbSession, reveal: bool = False) -> dict[str, Any]:
    stored = list(await get_setting(db, WELLBEING_KEY, []) or [])
    detected = [c for c in await memory_svc.sensitivities(db) if c not in stored]
    return {"sensitivities": stored, "detected": detected if reveal else None, "detected_count": len(detected)}


@router.put("/api/settings/wellbeing")
async def api_set_wellbeing(body: Wellbeing, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    clean: list[str] = []
    for raw in body.sensitivities:
        item = " ".join(str(raw).split()).lower()
        if not item:
            continue
        if not _SENSITIVITY_RE.match(item):
            raise HTTPException(400, f"“{item[:40]}” is not a valid entry (letters, numbers, spaces; max 40)")
        if item not in clean:
            clean.append(item)
    await set_setting(db, WELLBEING_KEY, clean)
    await db.commit()
    await sync(user.id, "settings", "update", None, {"wellbeing": {"sensitivities": clean}})
    return {"ok": True, "sensitivities": clean}


# --------------------------------------------------------------------------- API keys
class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@router.get("/api/settings/api-keys")
async def api_keys_list(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(ApiKey).order_by(ApiKey.revoked, ApiKey.id.desc()).offset(off).limit(lim + 1))
            ).scalars().all()
    return page([api_keys.key_dict(k) for k in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/settings/api-keys")
async def api_keys_create(body: KeyCreate, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row, raw = await api_keys.create_key(db, body.name)
    except api_keys.ApiKeyError as exc:
        raise HTTPException(409, str(exc)) from exc
    await api_policy.ensure(db, row)  # its policy (the least rights in the external API) and its chat
    await db.commit()
    await audit("api_key.create", row.name, {"id": row.id, "prefix": row.prefix}, ip=_ip(request))
    await sync(user.id, "api_key", "create", row.id)
    await sync(user.id, "chat", "bulk")  # the key's chat
    return {"key": raw, "item": api_keys.key_dict(row), "base_url": str(request.base_url).rstrip("/") + "/v1",
            "notice": "Copy the key now - it is stored only as a hash and can never be shown again."}


@router.post("/api/settings/api-keys/{key_id}/revoke")
async def api_keys_revoke(key_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row = await api_keys.revoke_key(db, key_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    await db.commit()
    await audit("api_key.revoke", row.name, {"id": row.id, "prefix": row.prefix}, ip=_ip(request))
    await sync(user.id, "api_key", "update", row.id)
    await sync(user.id, "chat", "bulk")  # its chats can be deleted now
    return {"ok": True, "item": api_keys.key_dict(row)}


@router.delete("/api/settings/api-keys/{key_id}")
async def api_keys_delete(key_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(ApiKey, key_id)
    if row is None:
        raise HTTPException(404, "API key not found")
    if not row.revoked:
        raise HTTPException(409, "Revoke the key before removing it from the list.")
    await api_policy.forget_key(db, key_id)
    await db.delete(row)
    await db.commit()
    await sync(user.id, "api_key", "delete", key_id)
    await sync(user.id, "chat", "bulk")
    return {"ok": True}


# --------------------------------------------------------------------------- global reset
class ResetCheck(BaseModel):
    password: str = Field(default="", max_length=1024)
    confirm_text: str = Field(default="", max_length=40)


class ResetRun(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    confirm_text: str = Field(default="", max_length=40)
    acknowledge: bool = False
    delete_files: bool = False


@router.post("/api/settings/reset/check")
async def api_reset_check(body: ResetCheck, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Step 1: verify the password + CONFIRM; returns what would be deleted and a one-time token. Deletes nothing."""
    if not hit_limit("5/minute", "global-reset", str(user.id)):
        raise HTTPException(429, "Too many attempts - wait a minute. Nothing was deleted.")
    try:
        data = await reset.check(db, user.id, body.password, body.confirm_text)
    except reset.ResetError as exc:
        if exc.status == 403:
            await audit("system.global_reset.denied", "wrong password", {}, ip=_ip(request))
        raise HTTPException(exc.status, exc.message) from exc
    return data


@router.post("/api/settings/reset")
async def api_reset(body: ResetRun, request: Request, user: CurrentUser) -> dict[str, Any]:
    """Step 2 (the second confirmation): spend the token and empty the database."""
    if not body.acknowledge or body.confirm_text.strip().upper() != reset.CONFIRM_WORD:
        raise HTTPException(400, "The second confirmation is missing - nothing was deleted.")
    try:
        return await reset.execute(body.token, user.id, delete_files=body.delete_files, ip=_ip(request))
    except reset.ResetError as exc:
        raise HTTPException(exc.status, exc.message) from exc
