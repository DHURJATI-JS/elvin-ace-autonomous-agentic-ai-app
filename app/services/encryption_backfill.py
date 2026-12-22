"""Self-healing encryption at rest: values written before their column became encrypted are re-encrypted in small
batches in the background (once per start; new writes are always encrypted by the column type).

Covers every ``EncryptedText`` / ``EncryptedJSON`` column found through the SQLAlchemy metadata, so a column that
becomes encrypted later is handled automatically. A plaintext value is one without the ``enc1:`` prefix; it is
replaced by ``encrypt_text(value)`` only if nobody changed the row in between (compare-and-set), so the live app is
never overwritten with an older value.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import Column, Table, text

from app.core.crypto import PREFIX, EncryptedJSON, EncryptedText, encrypt_text
from app.db.base import Base
from app.db.session import get_sessionmaker
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

BATCH = 200
PAUSE_S = 0.05  # between batches: never hog the database while the app serves


def encrypted_columns() -> list[tuple[Table, Column, str]]:
    """``(table, column, purpose)`` of every encrypted column in a table with a single-column primary key."""
    out = []
    for table in Base.metadata.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) != 1:
            continue
        for column in table.columns:
            if isinstance(column.type, EncryptedText | EncryptedJSON):
                out.append((table, column, column.type.purpose))
    return out


async def reencrypt_column(table: Table, column: Column, purpose: str, *, max_rows: int = 100_000) -> int:
    pk = next(iter(table.primary_key.columns)).name
    t, c = table.name, column.name
    # Raw SQL on purpose: the values must be read and written as stored, without the column type's processing.
    select_sql = text(f'SELECT "{pk}", CAST("{c}" AS TEXT) FROM "{t}" WHERE "{c}" IS NOT NULL AND '  # noqa: S608
                      f'CAST("{c}" AS TEXT) NOT LIKE :prefix ORDER BY "{pk}" LIMIT :n')
    update_sql = text(f'UPDATE "{t}" SET "{c}" = :new WHERE "{pk}" = :id AND CAST("{c}" AS TEXT) = :old')  # noqa: S608
    done = 0
    while done < max_rows:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select_sql, {"prefix": PREFIX + "%", "n": BATCH})).all()
            if not rows:
                return done
            changed = 0
            for row_id, value in rows:
                result = await db.execute(update_sql, {"new": encrypt_text(value, purpose), "id": row_id,
                                                       "old": value})
                changed += result.rowcount or 0
            await db.commit()
        done += changed
        if changed == 0:  # every row of the batch changed under us: try again next start
            return done
        await asyncio.sleep(PAUSE_S)
    return done


async def reencrypt_all() -> dict[str, int]:
    out: dict[str, int] = {}
    for table, column, purpose in encrypted_columns():
        try:
            n = await reencrypt_column(table, column, purpose)
        except Exception as exc:  # noqa: BLE001 - one broken table never stops the others
            logger.warning("re-encrypting %s.%s failed: %s", table.name, column.name, exc)
            continue
        if n:
            out[f"{table.name}.{column.name}"] = n
    return out


async def _run_once() -> None:
    await asyncio.sleep(15)  # after startup work
    done = await reencrypt_all()
    if done:
        from app.services.activity import log_activity

        total = sum(done.values())
        logger.info("re-encrypted %d legacy plaintext values: %s", total, done)
        await log_activity(f"Encrypted {total} older value(s) at rest ({', '.join(done)})", source="security",
                           level="ok")


@on_startup
async def _start(settings: Any) -> None:
    spawn(_run_once(), "encryption-backfill")
