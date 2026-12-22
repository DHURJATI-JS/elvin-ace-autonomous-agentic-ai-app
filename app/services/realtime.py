"""Socket.IO: live sync across every logged-in device, job progress, the terminal, device agents.

* Browser pages connect to the default namespace with their normal session cookie. The cookie is verified
  exactly like an HTTP request (signed by SessionMiddleware, then the server-side session row), and the
  Origin must be this site (or a browser extension, which still needs a device token on /device). Blocked
  browsers (client id or IP) are refused.
* A socket lives only as long as its login: it remembers the server-side session (``UserSession.id``) and is
  closed when that session ends - logout, "Sign out" / "Block" on the Devices page, the 10-device cap, a password
  change - and :func:`revalidate_sockets` (every 60 s) closes any socket whose session expired or vanished or
  whose browser / IP got blocked meanwhile (also in other worker processes). The client id used for presence and
  blocking is the one stored with the session at login, never a value the client sends.
* Every page of the (single) user joins room ``user:<id>``: any change made on one device is broadcast as a
  ``sync`` event and every other device updates itself.
* Device agents and the browser extension use the ``/device`` namespace with a device token; its handlers live in
  app/services/device_namespace.py.

Emit helpers::

    await emit_user(user_id, "notify", {...})       # all devices of the user
    await sync(user_id, "chat", "update", chat_id)  # tell all devices an entity changed
    await emit_all("queue", stats)                  # every connected browser
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from typing import Any

import socketio
from itsdangerous import BadSignature, TimestampSigner
from socketio.exceptions import ConnectionRefusedError as SocketRefused

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_handlers_connect: list[Callable[[int, dict[str, Any]], Awaitable[None]]] = []
#: sid -> {"user_id", "session_id" (UserSession.id), "client_id" (the session's), "label", "ip", "since"}
PRESENCE: dict[str, dict[str, Any]] = {}
#: Seconds between two :func:`revalidate_sockets` runs (background loop, not in tests).
REVALIDATE_S = 60
BLOCKED_MESSAGE = "This device has been blocked from using Elvin Ace."


def _origin_ok(origin: str | None, environ: dict[str, Any]) -> bool:
    if not origin:
        return True  # non-browser clients (device agent): authenticated by token on /device
    if origin.startswith(("chrome-extension://", "moz-extension://", "safari-web-extension://")):
        return True
    host = environ.get("HTTP_HOST", "")
    scheme = environ.get("wsgi.url_scheme", "http")
    return origin in (f"{scheme}://{host}", f"http://{host}", f"https://{host}")


def _client_manager() -> Any:
    s = get_settings()
    if s.REDIS_ENABLED and not s.is_test:
        try:
            return socketio.AsyncRedisManager(s.REDIS_URL, channel=f"{s.cache_prefix}-sio")
        except Exception:  # pragma: no cover - redis package problems
            logger.exception("Socket.IO Redis manager unavailable; using in-process manager")
    return None


sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins=_origin_ok,
    client_manager=_client_manager(),
    ping_interval=20,
    ping_timeout=25,
    max_http_buffer_size=8 * 1024 * 1024,
    logger=False,
    engineio_logger=False,
)


def on_browser_connect(fn: Callable[[int, dict[str, Any]], Awaitable[None]]) -> Callable:
    """Register ``async fn(user_id, session)`` called when a browser page connects."""
    _handlers_connect.append(fn)
    return fn


# ---------------------------------------------------------------- cookie -> user
def _cookie(environ: dict[str, Any], name: str) -> str | None:
    raw = environ.get("HTTP_COOKIE", "")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # noqa: BLE001 - failsafe: never break the caller
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None else None


def _session_from_cookie(environ: dict[str, Any]) -> dict[str, Any] | None:
    s = get_settings()
    value = _cookie(environ, s.session_cookie_name)
    if not value:
        return None
    signer = TimestampSigner(s.secret_key)
    try:
        data = signer.unsign(value.encode("utf-8"), max_age=s.SESSION_MAX_AGE)
        session = json.loads(base64.b64decode(data))
    except (BadSignature, binascii.Error, ValueError):
        return None
    return session if isinstance(session, dict) else None


def environ_ip(environ: dict[str, Any]) -> str:
    """The peer address of a socket (uvicorn already applied trusted proxy headers to the ASGI scope)."""
    client = (environ.get("asgi.scope") or {}).get("client") or ()
    return str((client[0] if client else environ.get("REMOTE_ADDR")) or "?")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def session_from_environ(environ: dict[str, Any]) -> dict[str, Any] | None:
    """The live server-side login behind a socket's session cookie: ``{"user_id", "session_id", "client_id"}``, or
    ``None`` (no cookie, unknown / revoked / expired session, inactive user). ``session_id`` is the
    ``UserSession.id`` (SHA-256 of the cookie token); ``client_id`` the browser id stored with it at login."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.user import User
    from app.models.user_session import UserSession
    from app.services.auth_sessions import SESSION_TOKEN_KEY, _digest

    session = _session_from_cookie(environ) or {}
    token = session.get(SESSION_TOKEN_KEY)
    if not token or not isinstance(token, str):
        return None
    digest = _digest(token)
    async with get_sessionmaker()() as db:
        row = (await db.execute(select(UserSession, User).join(User, User.id == UserSession.user_id)
                                .where(UserSession.id == digest))).first()
    if row is None:
        return None
    login, user = row
    if _aware(login.expires_at) <= datetime.now(UTC) or not user.is_active:
        return None
    client_id = login.client_id or (session.get("cid") if isinstance(session.get("cid"), str) else None)
    return {"user_id": user.id, "session_id": digest, "client_id": client_id}


async def user_from_environ(environ: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    found = await session_from_environ(environ)
    if found is None:
        return None
    return found["user_id"], _session_from_cookie(environ) or {}


# ---------------------------------------------------------------- default namespace
@sio.event
async def connect(sid: str, environ: dict[str, Any], auth: Any = None) -> bool:
    """Browser pages. ``auth`` from the client is ignored: identity, client id and IP all come from the server."""
    from app.core.guards import CLIENT_COOKIE, is_blocked

    try:
        found = await session_from_environ(environ)
    except Exception:  # database down: refuse, the browser retries
        logger.warning("could not check a socket's session; refusing it", exc_info=True)
        return False
    if found is None:
        return False  # refuse: not logged in (or the session was revoked / has expired)
    user_id, ip = found["user_id"], environ_ip(environ)
    if is_blocked(found["client_id"], ip) or is_blocked(_cookie(environ, CLIENT_COOKIE)):
        raise SocketRefused(BLOCKED_MESSAGE)
    ua = environ.get("HTTP_USER_AGENT", "")[:160]
    info = {"user_id": user_id, "session_id": found["session_id"], "client_id": found["client_id"], "ip": ip}
    await sio.save_session(sid, info)
    await sio.enter_room(sid, f"user:{user_id}")
    PRESENCE[sid] = {**info, "label": _label(ua), "since": time.time()}
    await sio.emit("presence", presence_list(user_id), room=f"user:{user_id}")
    for handler in _handlers_connect:
        try:
            await handler(user_id, {"sid": sid, "ip": ip})
        except Exception:
            logger.exception("connect handler failed")
    return True


@sio.event
async def disconnect(sid: str, *args: Any) -> None:
    info = PRESENCE.pop(sid, None)
    if info:
        await sio.emit("presence", presence_list(info["user_id"]), room=f"user:{info['user_id']}")


@sio.on("ping_app")
async def ping_app(sid: str, data: Any = None) -> dict[str, Any]:
    return {"ok": True, "t": time.time()}


def _label(ua: str) -> str:
    ua_l = ua.lower()
    os_name = ("Windows" if "windows" in ua_l else "Android" if "android" in ua_l else "iPhone" if "iphone" in ua_l
               else "iPad" if "ipad" in ua_l else "macOS" if "mac os" in ua_l else "Linux" if "linux" in ua_l
               else "Device")
    browser = ("Edge" if "edg/" in ua_l else "Opera" if "opr/" in ua_l else "Chrome" if "chrome" in ua_l
               else "Firefox" if "firefox" in ua_l else "Safari" if "safari" in ua_l else "Browser")
    return f"{browser} on {os_name}"


def presence_list(user_id: int) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for info in PRESENCE.values():
        if info["user_id"] != user_id:
            continue
        key = info.get("client_id") or f"{info['ip']}|{info['label']}"
        seen.setdefault(key, {"label": info["label"], "ip": info["ip"], "client_id": info.get("client_id"),
                              "since": info["since"], "tabs": 0})
        seen[key]["tabs"] += 1
    return list(seen.values())


async def _kick(sids: Iterable[str], reason: str) -> int:
    """Tell each browser socket why, then close it (the page does not reconnect on its own after this)."""
    n = 0
    for sid in list(dict.fromkeys(sids)):
        with contextlib.suppress(Exception):
            await sio.emit("session.revoked", {"reason": reason}, to=sid)
        try:
            await sio.disconnect(sid)
        except Exception:  # already gone
            logger.debug("could not disconnect socket %s", sid, exc_info=True)
        PRESENCE.pop(sid, None)  # normally done by the disconnect handler already
        n += 1
    return n


async def disconnect_client(client_id: str | None = None, ip: str | None = None) -> int:
    """Kick every socket of a browser device (its client id), or of every browser at ``ip`` (blocking)."""
    from app.core.guards import same_ip

    return await _kick([sid for sid, info in list(PRESENCE.items())
                        if (client_id and info.get("client_id") == client_id) or (ip and same_ip(info.get("ip"), ip))],
                       "blocked")


async def disconnect_sessions(session_ids: Iterable[str | None], reason: str = "signed out") -> int:
    """Kick every socket of these logins (``UserSession.id``): logout, "Sign out" / "Block" on the Devices page,
    the session cap, a password change."""
    wanted = {s for s in session_ids if s}
    if not wanted:
        return 0
    return await _kick([sid for sid, info in list(PRESENCE.items()) if info.get("session_id") in wanted], reason)


async def disconnect_user(user_id: int, reason: str = "signed out everywhere") -> int:
    """Kick every socket of a user (all of their logins were revoked, e.g. the password changed)."""
    return await _kick([sid for sid, info in list(PRESENCE.items()) if info.get("user_id") == user_id], reason)


async def revalidate_sockets() -> int:
    """Close sockets whose login ended (revoked, expired, user deactivated) or whose browser / IP is blocked now.

    The safety net behind the explicit kicks: sessions removed by another worker process, by housekeeping or by
    hand, and blocks made elsewhere (the blocklist is reloaded from the database first, so a block made in another
    worker applies here too). Runs every :data:`REVALIDATE_S` seconds. Returns the number of sockets closed."""
    from sqlalchemy import select

    from app.core.guards import is_blocked
    from app.db.session import get_sessionmaker
    from app.models.user import User
    from app.models.user_session import UserSession
    from app.services.admin_auth import refresh_blocklist

    live = dict(PRESENCE)
    async with get_sessionmaker()() as db:
        await refresh_blocklist(db)
        ids = {info["session_id"] for info in live.values() if info.get("session_id")}
        valid: set[str] = set()
        if ids:
            valid = set((await db.execute(
                select(UserSession.id).join(User, User.id == UserSession.user_id)
                .where(UserSession.id.in_(ids), UserSession.expires_at > datetime.now(UTC),
                       User.is_active.is_(True)))).scalars().all())
    ended = [sid for sid, info in live.items() if info.get("session_id") not in valid]
    blocked = [sid for sid, info in live.items()
               if sid not in ended and is_blocked(info.get("client_id"), info.get("ip"))]
    return await _kick(ended, "session ended") + await _kick(blocked, "blocked")


async def _revalidate_loop() -> None:
    while True:
        await asyncio.sleep(REVALIDATE_S)
        try:
            await revalidate_sockets()
        except Exception:  # never let the loop die (database briefly down ...)
            logger.debug("socket re-validation failed", exc_info=True)


# ---------------------------------------------------------------- emit helpers
async def emit_user(user_id: int | None, event: str, data: Any) -> None:
    try:
        if user_id is None:
            await sio.emit(event, data)
        else:
            await sio.emit(event, data, room=f"user:{user_id}")
    except Exception:  # never let a broadcast failure break a request or a job
        logger.debug("emit %s failed", event, exc_info=True)


async def emit_all(event: str, data: Any) -> None:
    await emit_user(None, event, data)


async def sync(user_id: int | None, entity: str, action: str, ident: Any = None, data: Any = None) -> None:
    """Tell every device of the user that ``entity`` (chat, project, file, note, ...) changed."""
    await emit_user(user_id, "sync", {"entity": entity, "action": action, "id": ident, "data": data,
                                      "t": time.time()})


async def emit_device(device_id: int, event: str, data: Any) -> None:
    try:
        await sio.emit(event, data, room=f"device:{device_id}", namespace="/device")
    except Exception:
        logger.debug("device emit failed", exc_info=True)


def asgi_app(other: Any) -> Any:
    """Wrap the FastAPI app: /socket.io/* goes to Socket.IO, everything else to ``other``."""
    return socketio.ASGIApp(sio, other_asgi_app=other, socketio_path="socket.io")


def _register_startup() -> None:
    from app.services.startup import on_startup, spawn

    @on_startup
    async def _realtime_startup(settings: Any) -> None:
        spawn(_revalidate_loop(), "socket-revalidation")


_register_startup()
