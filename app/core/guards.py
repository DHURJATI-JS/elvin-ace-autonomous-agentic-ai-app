"""Spam guard + double-submit guard + blocked-device check + pagination helpers.

* ``idempotency_guard`` (global dependency): every unsafe request may carry ``X-Idempotency-Key`` (static/js/core/api.js
  sends one per user action). The same key within 10 minutes is refused with 409, so double clicks, retries
  and replayed submissions never create duplicates.
* ``spam_guard(user_id, text)``: per-user message rate limits and a duplicate-content window for AI messages.
* ``client_blocked`` / ``is_blocked``: browser devices the user blocked (client-id cookie or IP) cannot use the app
  (pages, API, login, Socket.IO). Blocking a browser blocks its IP too by default (app/services/devices.py).
"""

from __future__ import annotations

import hashlib
import ipaddress
import time
from typing import Any

from fastapi import HTTPException, Request

from app.core.limits import LIMITS
from app.services.redis_client import redis_usable

_LOCAL: dict[str, float] = {}
_BLOCKED: dict[str, set[str]] = {"client": set(), "ip": set()}
CLIENT_COOKIE = "elvin_cid"
SAFE = {"GET", "HEAD", "OPTIONS", "TRACE"}


def _local_setnx(key: str, ttl: float) -> bool:
    now = time.monotonic()
    if len(_LOCAL) > 20000:
        for k in [k for k, exp in _LOCAL.items() if exp < now]:
            _LOCAL.pop(k, None)
    exp = _LOCAL.get(key)
    if exp is not None and exp > now:
        return False
    _LOCAL[key] = now + ttl
    return True


async def setnx(key: str, ttl: int) -> bool:
    redis = redis_usable()
    if redis is not None:
        try:
            return bool(await redis.set(key, "1", nx=True, ex=ttl))
        except Exception:  # noqa: BLE001,S110 - failsafe: never break the caller
            pass
    return _local_setnx(key, ttl)


async def incr_window(key: str, ttl: int) -> int:
    redis = redis_usable()
    if redis is not None:
        try:
            pipe = redis.pipeline()
            pipe.incr(key)
            pipe.expire(key, ttl, nx=True)
            n, _ = await pipe.execute()
            return int(n)
        except Exception:  # noqa: BLE001,S110 - failsafe: never break the caller
            pass
    now = time.monotonic()
    bucket = f"{key}:{int(now // ttl)}"
    _LOCAL[bucket] = _LOCAL.get(bucket, 0) + 1
    return int(_LOCAL[bucket])


async def idempotency_guard(request: Request) -> None:
    if request.method in SAFE:
        return
    key = request.headers.get("x-idempotency-key", "").strip()
    if not key:
        return
    if len(key) > 80:
        raise HTTPException(400, "Idempotency key too long")
    who = request.session.get("user_id", "anon") if "session" in request.scope else "anon"
    digest = hashlib.sha256(f"{who}|{request.url.path}|{key}".encode()).hexdigest()[:40]
    if not await setnx(f"elvin-ace:idem:{digest}", 600):
        raise HTTPException(409, "Duplicate submission ignored (this action was already sent).")


async def spam_guard(user_id: int | None, text: str) -> None:
    who = str(user_id or "anon")
    per_min = await incr_window(f"elvin-ace:msg:m:{who}", 60)
    if per_min > LIMITS["messages_per_minute"]:
        raise HTTPException(429, f"Slow down: at most {LIMITS['messages_per_minute']} messages per minute.")
    per_hour = await incr_window(f"elvin-ace:msg:h:{who}", 3600)
    if per_hour > LIMITS["messages_per_hour"]:
        raise HTTPException(429, f"Hourly message limit reached ({LIMITS['messages_per_hour']}).")
    normalized = " ".join(text.lower().split())[:2000]
    digest = hashlib.sha256(f"{who}|{normalized}".encode()).hexdigest()[:32]
    if not await setnx(f"elvin-ace:dup:{digest}", LIMITS["duplicate_window_s"]):
        raise HTTPException(409, "You just sent exactly this message - ignored as a duplicate.")


def client_id(request: Request) -> str | None:
    return request.cookies.get(CLIENT_COOKIE)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def norm_ip(ip: str | None) -> str:
    """One spelling per address: ``::ffff:192.168.0.5`` -> ``192.168.0.5``, IPv6 compressed, no zone / brackets.
    Anything that is not an IP address is returned unchanged."""
    raw = str(ip or "").strip()
    try:
        addr = ipaddress.ip_address(raw.strip("[]").split("%", 1)[0])
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr)


def same_ip(a: str | None, b: str | None) -> bool:
    return bool(a and b) and norm_ip(a) == norm_ip(b)


def set_blocked(clients: set[str], ips: set[str]) -> None:
    _BLOCKED["client"] = set(clients)
    _BLOCKED["ip"] = {norm_ip(ip) for ip in ips}


def is_blocked(cid: str | None = None, ip: str | None = None) -> bool:
    """A blocked browser (client-id cookie) or a blocked IP address (Devices page / the AI after approval)."""
    if cid and cid in _BLOCKED["client"]:
        return True
    ips = _BLOCKED["ip"]
    return bool(ip and ips) and (ip in ips or norm_ip(ip) in ips)


def client_blocked(request: Request) -> bool:
    return is_blocked(client_id(request), client_ip(request))


def page_args(offset: int | None, limit: int | None, default: int = 30, maximum: int = 100) -> tuple[int, int]:
    off = max(0, int(offset or 0))
    lim = max(1, min(maximum, int(limit or default)))
    return off, lim


def page(items: list[Any], offset: int, limit: int, has_more: bool, total: int | None = None) -> dict[str, Any]:
    """Standard paginated JSON body used by every list endpoint (consumed by static/js/core/list.js)."""
    return {"items": items, "offset": offset, "limit": limit,
            "next_offset": offset + limit if has_more else None, "total": total}
