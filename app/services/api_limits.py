"""Rate limits of the external API (``/api/ext/v1``).

* per key: requests per minute, requests per (UTC) day and requests in progress at once - a reply that is still being
  written counts as in progress, also after its request was answered with 202, so one app cannot fill the AI queue.
  The admin sets the three per key; the defaults are LIMIT_API_KEY_PER_MINUTE / _PER_DAY / _MAX_CONCURRENT;
* per IP address, over all keys: requests per minute (LIMIT_API_IP_PER_MINUTE), and wrong keys per 15 minutes
  (LIMIT_API_IP_FAILED_KEYS): after that many the address is refused before its key is even looked at - except for a
  key that worked from this address within the last day. Apps on one PC share an address: one of them with an old
  key must not lock the others out, while guessing gains nothing from it.

Counters are fixed windows in Redis, aligned to the clock: they survive a restart of the app and are shared by every
app process. While Redis is down the same windows are counted in this process's memory. Requests in progress are
leases (a Redis sorted set with their expiry, or a dict), so a crash can never block a key for good."""

from __future__ import annotations

import hashlib
import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.api_models import ApiTurn
from app.services.redis_client import mark_redis_failure, mark_redis_success, redis_usable

logger = logging.getLogger(__name__)

PREFIX = "elvin-ace:extapi"
MINUTE, DAY, FAILED_WINDOW = 60, 86_400, 900
#: A lease outlives any request (the longest wait for a reply is LIMIT_API_WAIT_S); its end releases it.
LEASE_S = 900
#: A turn older than this is not counted as in progress any more (its job is bounded to 30 minutes).
TURN_S = 2700
RETRY_CONCURRENT_S = 5

_LOCAL: dict[str, tuple[int, float]] = {}  # counter key -> (count, window end as epoch seconds)
_LEASES: dict[int, dict[str, float]] = {}  # key id -> {lease: expires (epoch)}


@dataclass(frozen=True)
class Window:
    """One counted limit after this request: ``used`` of ``limit`` until ``resets_at`` (epoch seconds)."""

    name: str  # per_minute | per_day | ip_per_minute | failed_keys | concurrent
    limit: int
    used: int
    resets_at: float | None

    @property
    def exceeded(self) -> bool:
        return self.used > self.limit

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def retry_after(self) -> int:
        return RETRY_CONCURRENT_S if self.resets_at is None else max(1, math.ceil(self.resets_at - time.time()))

    def details(self) -> dict[str, Any]:
        resets = None if self.resets_at is None else datetime.fromtimestamp(self.resets_at, UTC).isoformat()
        return {"limit": self.name, "max": self.limit, "used": min(self.used, self.limit), "resets_at": resets,
                "retry_after_s": self.retry_after}


def _ident(value: str | int) -> str:
    return str(value) if isinstance(value, int) else hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _slot(name: str, ident: str | int, window_s: int) -> tuple[str, float]:
    start = int(time.time() // window_s) * window_s
    return f"{PREFIX}:{name}:{_ident(ident)}:{start}", float(start + window_s)


async def _count(name: str, ident: str | int, window_s: int, add: int) -> tuple[int, float]:
    key, end = _slot(name, ident, window_s)
    redis = redis_usable()
    if redis is not None:
        try:
            if add:
                pipe = redis.pipeline()
                pipe.incrby(key, add)
                pipe.expire(key, window_s + 60)
                value = int((await pipe.execute())[0])
            else:
                value = int(await redis.get(key) or 0)
            mark_redis_success()
            return value, end
        except Exception as exc:  # noqa: BLE001 - count here instead while Redis is away
            mark_redis_failure(exc)
    now = time.time()
    if len(_LOCAL) > 10_000:
        for old in [k for k, (_, ends) in _LOCAL.items() if ends <= now]:
            _LOCAL.pop(old, None)
    value = _LOCAL.get(key, (0, end))[0] + add
    if add:
        _LOCAL[key] = (value, end)
    return value, end


async def hit(name: str, ident: str | int, window_s: int, limit: int) -> Window:
    """Count one request in this window and say how much of it is used."""
    used, end = await _count(name, ident, window_s, 1)
    return Window(name, limit, used, end)


async def peek(name: str, ident: str | int, window_s: int, limit: int) -> Window:
    used, end = await _count(name, ident, window_s, 0)
    return Window(name, limit, used, end)


async def ip_window(ip: str) -> Window:
    return await hit("ip_per_minute", ip, MINUTE, LIMITS["api_ip_per_minute"])


async def key_window(key_id: int, limit: int) -> Window:
    return await hit("per_minute", key_id, MINUTE, limit)


async def day_window(key_id: int, limit: int) -> Window:
    return await hit("per_day", key_id, DAY, limit)


async def failed_keys(ip: str) -> Window:
    """Wrong keys this address sent in the running window (not counted here). At the limit: refused."""
    window = await peek("failed_keys", ip, FAILED_WINDOW, LIMITS["api_ip_failed_keys"])
    return Window(window.name, window.limit, window.used + 1 if window.used >= window.limit else window.used,
                  window.resets_at)


async def mark_good(ip: str, key_digest: str) -> None:
    """This key (its hash) just worked from this address."""
    await _count("good", f"{ip}|{key_digest}", DAY, 1)


async def known_good(ip: str, key_digest: str) -> bool:
    return (await _count("good", f"{ip}|{key_digest}", DAY, 0))[0] > 0


async def count_failed_key(ip: str) -> None:
    await hit("failed_keys", ip, FAILED_WINDOW, LIMITS["api_ip_failed_keys"])


# ------------------------------------------------------------------------------------------------ in progress at once
async def pending_turns(key_id: int) -> int:
    """Messages of this key whose reply is still being written."""
    since = datetime.now(UTC) - timedelta(seconds=TURN_S)
    async with get_sessionmaker()() as db:
        return int((await db.execute(select(func.count()).select_from(ApiTurn).where(
            ApiTurn.key_id == key_id, ApiTurn.status == "pending", ApiTurn.created_at >= since))).scalar_one())


async def _leases(key_id: int, add: str | None = None) -> int:
    """How many requests of this key are open now (``add``: this one as well)."""
    now = time.time()
    redis = redis_usable()
    if redis is not None:
        name = f"{PREFIX}:open:{key_id}"
        try:
            pipe = redis.pipeline()
            pipe.zremrangebyscore(name, "-inf", now)
            if add:
                pipe.zadd(name, {add: now + LEASE_S})
                pipe.expire(name, LEASE_S)
            pipe.zcard(name)
            count = int((await pipe.execute())[-1])
            mark_redis_success()
            return count
        except Exception as exc:  # noqa: BLE001 - count here instead while Redis is away
            mark_redis_failure(exc)
    open_now = {k: until for k, until in _LEASES.get(key_id, {}).items() if until > now}
    if add:
        open_now[add] = now + LEASE_S
    _LEASES[key_id] = open_now
    return len(open_now)


async def acquire(key_id: int, limit: int) -> tuple[str | None, Window]:
    """Open one request of this key: ``(lease, window)``; no lease when the key already has ``limit`` in progress.
    The lease is taken first and counted after, so two requests at the same moment can never both be the last one."""
    lease = uuid.uuid4().hex
    used = await _leases(key_id, add=lease) + await pending_turns(key_id)
    window = Window("concurrent", limit, used, None)
    if window.exceeded:
        await release(key_id, lease)
        return None, window
    return lease, window


async def release(key_id: int, lease: str | None) -> None:
    if not lease:
        return
    _LEASES.get(key_id, {}).pop(lease, None)
    redis = redis_usable()
    if redis is not None:
        try:
            await redis.zrem(f"{PREFIX}:open:{key_id}", lease)
        except Exception as exc:  # noqa: BLE001 - it expires by itself
            mark_redis_failure(exc)


async def usage(key_id: int, *, per_minute: int, per_day: int, max_concurrent: int) -> dict[str, Any]:
    """What the key uses right now, for the admin page (nothing is counted)."""
    minute = await peek("per_minute", key_id, MINUTE, per_minute)
    day = await peek("per_day", key_id, DAY, per_day)
    running = await _leases(key_id) + await pending_turns(key_id)
    return {"minute": {"used": min(minute.used, minute.limit), "max": minute.limit},
            "day": {"used": min(day.used, day.limit), "max": day.limit},
            "running": {"used": running, "max": max_concurrent}}


def headers(windows: list[Window]) -> dict[str, str]:
    """``X-RateLimit-*`` of the limit that is closest to being used up (the minute or the day)."""
    counted = [w for w in windows if w.resets_at is not None]
    if not counted:
        return {}
    tight = min(counted, key=lambda w: w.remaining / max(1, w.limit))
    return {"X-RateLimit-Limit": str(tight.limit), "X-RateLimit-Remaining": str(tight.remaining),
            "X-RateLimit-Reset": str(int(tight.resets_at or 0))}
