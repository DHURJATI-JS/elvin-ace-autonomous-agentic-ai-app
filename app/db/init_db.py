"""Database bootstrap helpers (extension + optional create_all) and health check."""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.autoload import autoload
from app.db.base import Base
from app.db.session import get_engine

logger = logging.getLogger(__name__)


def load_models() -> None:
    """Import every module in app/models so Base.metadata knows every table."""
    autoload(["app.models"])


async def ensure_extensions(conn: AsyncConnection) -> None:
    """Install pgvector on PostgreSQL (every ``embedding`` column needs it); a no-op on other
    databases. The first run needs a superuser (the docker-compose POSTGRES_USER is one)."""
    if conn.dialect.name == "postgresql":
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))


async def create_all(engine: AsyncEngine | None = None) -> None:
    """Create the pgvector extension and any missing tables (no migrations needed).

    Existing tables are never altered: schema changes need an Alembic migration. Used by
    ``DB_AUTO_CREATE`` (app lifespan) and ``python manage.py init-db --create-all``.
    """
    load_models()  # callers such as manage.py may not have imported the models yet
    engine = engine or get_engine()
    async with engine.begin() as conn:
        await ensure_extensions(conn)
        await conn.run_sync(Base.metadata.create_all)
        widened = await widen_encrypted_columns(conn)
    if widened:
        logger.warning("encrypted columns widened to TEXT: %s", ", ".join(widened))
    logger.info("database tables ensured (%d tables)", len(Base.metadata.tables))


async def widen_encrypted_columns(conn: AsyncConnection) -> list[str]:
    """Give every encrypted column the TEXT type its model declares (PostgreSQL; a no-op elsewhere).

    create_all never alters an existing table, so a database built before a column became encrypted still has
    JSON or VARCHAR(n) there - too short for ciphertext, and JSON refuses it. The type is widened in place, data
    kept: old plaintext stays readable and is re-encrypted later (app/services/encryption_backfill.py). Plain
    indexes on those columns are dropped (an index over random ciphertext is never usable).
    """
    if conn.dialect.name != "postgresql":
        return []
    from app.core.crypto import EncryptedJSON, EncryptedText

    wanted = [(t.name, c.name) for t in Base.metadata.sorted_tables for c in t.columns
              if isinstance(c.type, EncryptedText | EncryptedJSON)]
    found = {(r[0], r[1]): r[2] for r in (await conn.execute(text(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema()"))).all()}
    changed: list[str] = []
    for table, column in wanted:
        current = found.get((table, column))
        if current is None or current == "text":
            continue
        await conn.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE text USING "{column}"::text'))
        changed.append(f"{table}.{column} ({current})")
        indexes = (await conn.execute(text(
            "SELECT i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
            "JOIN pg_class t ON t.oid = x.indrelid JOIN pg_attribute a ON a.attrelid = t.oid "
            "AND a.attnum = ANY(x.indkey) WHERE t.relname = :t AND a.attname = :c AND x.indnatts = 1 "
            "AND NOT x.indisprimary AND NOT x.indisunique"), {"t": table, "c": column})).scalars().all()
        for name in indexes:
            await conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
            changed.append(f"index {name} dropped")
    return changed


async def check_database(engine: AsyncEngine | None = None) -> bool:
    """True when the database answers ``SELECT 1``. Never raises (used by app/services/health.py)."""
    engine = engine or get_engine()
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:  # noqa: BLE001 - health checks must not raise
        logger.warning("database check failed: %s", exc)
        return False
