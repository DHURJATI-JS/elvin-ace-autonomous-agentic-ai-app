"""GLOBAL RESET: empty the whole database after password verification and a double confirmation (Prompt 1).

Flow (enforced on the server, the Settings page adds the dialogs):

1. ``check(db, user_id, password, confirm_text)`` verifies the account password (bcrypt) and the typed word
   CONFIRM. Nothing is deleted. It returns a one-time token (valid RESET_TOKEN_TTL_S seconds) and what will
   be deleted (row counts per table) for the "Are you absolutely sure?" dialog.
2. ``execute(token, user_id, delete_files=...)`` - the second confirmation - spends the token and:
   * cancels every queued/running job,
   * empties every table except KEEP_TABLES (the account and its logins, the skills registry - built-in skills are
     re-verified/re-seeded by the skills module on the next start - and the device blocklist, so a reset never
     unblocks a device you blocked) in ONE transaction (all or nothing; PostgreSQL ``TRUNCATE ... RESTART
     IDENTITY``),
   * deletes this app's Redis keys (``<CACHE_KEY_PREFIX>:*``); the queue streams are trimmed instead of deleted so
     the workers' consumer groups survive,
   * keeps every file on disk unless ``delete_files`` is set: then the workspace and file versions are MOVED to
     ``data/recycle/global-reset-<time>/`` (nothing is destroyed on disk),
   * writes the audit log, a notification and a terminal line, and tells every device (Socket.IO
     ``system.reset``) to reload.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
import shutil
import time
from typing import Any

from sqlalchemy import Table, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env, get_settings
from app.db.base import Base
from app.db.session import get_engine
from app.services.admin_auth import password_ok

logger = logging.getLogger(__name__)

CONFIRM_WORD = "CONFIRM"
RESET_TOKEN_TTL_S = 120
#: Tables that survive a global reset (plus every table whose name starts with "skill_": skills metadata).
KEEP_TABLES = frozenset({"users", "user_sessions", "skills", "blocked_clients"})

_LOCAL_TOKENS: dict[str, tuple[int, float]] = {}


class ResetError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def keep_tables() -> set[str]:
    extra = {t.strip() for t in env("RESET_KEEP_TABLES", [], list) if t.strip()}
    return set(KEEP_TABLES) | extra


def plan() -> tuple[list[Table], list[str]]:
    """(tables to empty, in dependency order parents-first; names of the kept tables)."""
    from app.db.init_db import load_models

    load_models()
    keep = keep_tables()
    wipe, kept = [], []
    for table in Base.metadata.sorted_tables:
        if table.name in keep or table.name.startswith("skill_"):
            kept.append(table.name)
        else:
            wipe.append(table)
    return wipe, kept


async def table_counts(db: AsyncSession, tables: list[Table]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables:
        try:
            counts[table.name] = int((await db.execute(select(func.count()).select_from(table))).scalar_one())
        except Exception:  # noqa: BLE001 - a table that was never created has nothing to delete
            await db.rollback()
            counts[table.name] = 0
    return counts


# --------------------------------------------------------------------------- one-time tokens
def _token_key(token: str) -> str:
    return f"{get_settings().cache_prefix}:reset:{hashlib.sha256(token.encode()).hexdigest()}"


async def _store_token(token: str, user_id: int) -> None:
    from app.services.redis_client import redis_usable

    now = time.monotonic()
    for key, (_uid, exp) in list(_LOCAL_TOKENS.items()):
        if exp < now:
            _LOCAL_TOKENS.pop(key, None)
    redis = redis_usable()
    if redis is not None:
        try:
            await redis.set(_token_key(token), str(user_id), ex=RESET_TOKEN_TTL_S)
            return
        except Exception:  # noqa: BLE001 - Redis hiccup: keep the token in this process instead
            logger.warning("reset token: Redis unavailable, keeping it in this process")
    _LOCAL_TOKENS[_token_key(token)] = (user_id, now + RESET_TOKEN_TTL_S)


async def _spend_token(token: str) -> int | None:
    """Return the user id the token was issued to, and invalidate it (one-time use)."""
    from app.services.redis_client import redis_usable

    if not token or len(token) > 200:
        return None
    key = _token_key(token)
    local = _LOCAL_TOKENS.pop(key, None)
    if local is not None:
        return local[0] if local[1] >= time.monotonic() else None
    redis = redis_usable()
    if redis is not None:
        try:
            value = await redis.getdel(key)
            return int(value) if value else None
        except Exception:  # noqa: BLE001 - an unreadable token is an invalid token
            return None
    return None


# --------------------------------------------------------------------------- step 1: check
async def check(db: AsyncSession, user_id: int, password: str, confirm_text: str) -> dict[str, Any]:
    if (confirm_text or "").strip().upper() != CONFIRM_WORD:
        raise ResetError(400, f"Type {CONFIRM_WORD} to continue. Nothing was deleted.")
    if not await password_ok(db, user_id, password or ""):
        raise ResetError(403, "Wrong password - nothing was deleted.")
    wipe, kept = plan()
    counts = await table_counts(db, wipe)
    token = secrets.token_urlsafe(32)
    await _store_token(token, user_id)
    from app.services.workspace import root

    return {"token": token, "expires_in": RESET_TOKEN_TTL_S, "tables": len(wipe),
            "rows": sum(counts.values()), "counts": {k: v for k, v in sorted(counts.items()) if v},
            "keep": kept, "redis_prefix": f"{get_settings().cache_prefix}:*", "workspace": str(root())}


# --------------------------------------------------------------------------- step 2: execute
async def _cancel_jobs() -> int:
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services import queue

    async with get_sessionmaker()() as db:
        ids = (await db.execute(select(Job.id).where(Job.status.in_(("queued", "running", "waiting"))))).scalars().all()
    for job_id in ids:
        with contextlib.suppress(Exception):
            await queue.cancel(job_id)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(j in queue._RUNNING for j in ids):  # noqa: SLF001, ASYNC110
        await asyncio.sleep(0.1)
    return len(ids)


async def _wipe_tables(tables: list[Table]) -> None:
    if not tables:
        return
    engine = get_engine()
    async with engine.begin() as conn:  # one transaction: all tables or none
        existing = set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))
        tables = [t for t in tables if t.name in existing]  # a model whose table was never created: nothing to do
        if not tables:
            return
        if conn.dialect.name == "postgresql":
            names = ", ".join(conn.dialect.identifier_preparer.format_table(t) for t in tables)
            await conn.execute(text(f"TRUNCATE TABLE {names} RESTART IDENTITY"))
        else:
            for table in reversed(tables):  # children first (foreign keys)
                await conn.execute(table.delete())


async def _clear_redis() -> dict[str, int]:
    from app.services.redis_client import redis_usable

    redis = redis_usable()
    if redis is None:
        return {"deleted": 0, "trimmed": 0}
    prefix = get_settings().cache_prefix
    queue_prefix = f"{prefix}:q:"
    deleted = trimmed = 0
    batch: list[str] = []
    try:
        async for key in redis.scan_iter(match=f"{prefix}:*", count=500):
            key = key.decode() if isinstance(key, bytes) else key
            if key.startswith(queue_prefix):
                with contextlib.suppress(Exception):
                    await redis.xtrim(key, maxlen=0, approximate=False)
                    trimmed += 1
                continue
            batch.append(key)
            if len(batch) >= 500:
                deleted += int(await redis.unlink(*batch) or 0)
                batch.clear()
        if batch:
            deleted += int(await redis.unlink(*batch) or 0)
    except Exception as exc:  # noqa: BLE001 - the database part already succeeded; report, do not fail
        logger.warning("global reset: Redis cleanup incomplete: %s", exc)
    return {"deleted": deleted, "trimmed": trimmed}


def _move_files() -> dict[str, Any]:
    from app.services.workspace import ensure_layout, root, trash_root, versions_root

    dest = trash_root() / f"global-reset-{time.strftime('%Y%m%d-%H%M%S')}"
    moved = 0
    for label, folder in (("workspace", root()), ("versions", versions_root())):
        if not folder.is_dir():
            continue
        target = dest / label
        target.mkdir(parents=True, exist_ok=True)
        for child in list(folder.iterdir()):
            shutil.move(str(child), str(target / child.name))
            moved += 1
    ensure_layout()
    return {"moved_entries": moved, "recycle_path": str(dest)}


async def execute(token: str, user_id: int, *, delete_files: bool = False, ip: str | None = None) -> dict[str, Any]:
    owner = await _spend_token(token)
    if owner is None or owner != user_id:
        raise ResetError(403, "The confirmation expired or was already used - start the reset again. "
                              "Nothing was deleted.")
    started = time.monotonic()
    wipe, kept = plan()
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        counts = await table_counts(db, wipe)
    cancelled = await _cancel_jobs()
    try:
        await _wipe_tables(wipe)
    except Exception as exc:
        logger.exception("global reset failed")
        raise ResetError(500, f"The reset failed and was rolled back - nothing was deleted ({type(exc).__name__}).") \
            from exc
    redis = await _clear_redis()
    files: dict[str, Any] = {"kept": True}
    if delete_files:
        try:
            files = await asyncio.to_thread(_move_files)
        except Exception as exc:
            logger.exception("global reset: moving files failed")
            files = {"kept": True, "error": f"files could not be moved: {exc}"}
    summary = {"ok": True, "tables": len(wipe), "rows_deleted": sum(counts.values()), "kept": kept,
               "jobs_cancelled": cancelled, "redis": redis, "files": files,
               "seconds": round(time.monotonic() - started, 2)}
    from app.services.activity import log_activity
    from app.services.notifications import audit, notify
    from app.services.realtime import emit_user, sync

    await audit("system.global_reset", "database", {k: v for k, v in summary.items() if k != "kept"}, ip=ip)
    await notify("Elvin Ace was reset", f"{summary['rows_deleted']} rows in {summary['tables']} tables were deleted. "
                 + ("Workspace files were moved to the recycle folder." if delete_files and "error" not in files
                    else "Files on disk were kept."), level="warn", kind="system", link="/system")
    await log_activity(f"GLOBAL RESET done: {summary['rows_deleted']} rows deleted in {summary['tables']} tables",
                       level="warn", source="system")
    await emit_user(None, "system.reset", {"t": time.time(), "rows_deleted": summary["rows_deleted"]})
    await sync(None, "system", "reset")
    if not delete_files:
        # The user chose to keep the files: register them again right away (virus scan + index, exactly like
        # "Accept changes" on /integrity), so the next start is not locked behind 'N unknown files'.
        from app.services.bg import spawn

        spawn(_adopt_kept_files(), "reset-adopt-files")
    return summary


async def _adopt_kept_files() -> None:
    from app.db.session import get_sessionmaker
    from app.services import file_ops
    from app.services.activity import log_activity

    try:
        async with get_sessionmaker()() as db:
            out = await file_ops.resolve_integrity(db, mode="accept", choices={"unknown": "index"})
        adopted = sum(1 for r in out.get("results", []) if r.get("status") == "done")
        await log_activity(f"Kept files registered again after the reset ({adopted} file(s))", source="files",
                           level="ok")
    except Exception:  # the next start shows /integrity instead: nothing is lost
        logger.exception("re-registering kept files after the reset failed")
