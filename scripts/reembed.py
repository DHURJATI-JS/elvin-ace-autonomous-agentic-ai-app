"""Switch embedding model / dimension and re-embed everything (PostgreSQL + pgvector).

    python scripts/reembed.py                # re-embed rows whose embedding is NULL (backfill)
    python scripts/reembed.py --rebuild      # EMBEDDING_DIM changed: retype every vector column + re-embed all

--rebuild: for every table with an ``embedding`` column, the column is retyped to vector(N) or halfvec(N) (N > 2000)
with all values cleared, the HNSW index is recreated with the tuned parameters, then all rows are re-embedded in
batches with the current embedding server (LLM_BASE_URL). Run it with the app stopped or idle.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text

from app.core.autoload import autoload
from app.db.session import dispose_engine, get_sessionmaker
from app.models.document import EMBED_OPS, EMBEDDING_DIM, HNSW_WITH
from app.services import vectors
from app.services.embed_backfill import embedded_models as _embedded_models
from app.services.embed_backfill import text_of


def embedded_models() -> list[type]:
    autoload(["app.models"])
    return _embedded_models()


async def retype(model: type) -> None:
    table = model.__tablename__
    col_type = f"halfvec({EMBEDDING_DIM})" if EMBEDDING_DIM > 2000 else f"vector({EMBEDDING_DIM})"
    index = f"ix_{table}_embedding_hnsw"
    async with get_sessionmaker()() as db:
        exists = (await db.execute(text("select to_regclass(:t)"), {"t": table})).scalar()
        if not exists:
            print(f"  {table}: not created yet - skipped (created with the new type at startup)")
            return
        await db.execute(text(f'DROP INDEX IF EXISTS "{index}"'))
        await db.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN embedding TYPE {col_type} USING NULL'))
        with_sql = ", ".join(f"{k} = {v}" for k, v in HNSW_WITH.items())
        await db.execute(text(f'CREATE INDEX "{index}" ON "{table}" USING hnsw (embedding {EMBED_OPS}) '
                              f"WITH ({with_sql})"))
        await db.commit()
    print(f"  {table}: column -> {col_type}, HNSW rebuilt")


async def backfill(model: type, batch: int = 16) -> int:
    done = 0
    last_id = 0
    while True:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(model).where(model.embedding.is_(None), model.id > last_id)
                                     .order_by(model.id).limit(batch))).scalars().all()
            if not rows:
                return done
            texts = [text_of(r) or "(empty)" for r in rows]
            vecs = await vectors.embed_documents(texts)
            if all(v is None for v in vecs):
                print("  embedding server unavailable - stopping")
                return done
            for row, vec in zip(rows, vecs, strict=True):
                if vec is not None:
                    row.embedding = vec
                    done += 1
            last_id = rows[-1].id
            await db.commit()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true",
                        help="retype vector columns to EMBEDDING_DIM and re-embed all")
    args = parser.parse_args()
    models = embedded_models()
    print(f"embedding dim {EMBEDDING_DIM} ({'halfvec' if EMBEDDING_DIM > 2000 else 'vector'}), "
          f"{len(models)} tables: {', '.join(m.__tablename__ for m in models)}")
    started = time.monotonic()
    if args.rebuild:
        for model in models:
            await retype(model)
    total = 0
    for model in models:
        try:
            n = await backfill(model)
        except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
            print(f"  {model.__tablename__}: backfill skipped ({type(exc).__name__})")
            continue
        print(f"  {model.__tablename__}: {n} row(s) embedded")
        total += n
    await dispose_engine()
    print(f"done: {total} rows in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
