"""The same memory is never stored twice (the user's request): identical text merges even when no embedding could be
made (the CPU embedder timing out let duplicates pile up), and a paraphrase saved while the embedder was down is
folded into the older memory once the backfill embeds it."""

from __future__ import annotations

from sqlalchemy import func, select

from app.models.memory import Memory
from tests.conftest import run_db


def _count(client, kind: str | None = None) -> int:
    async def q(db):
        stmt = select(func.count()).select_from(Memory)
        if kind:
            stmt = stmt.where(Memory.kind == kind)
        return (await db.execute(stmt)).scalar_one()
    return run_db(client, q)


def test_identical_text_is_merged_without_an_embedding(auth_client):
    from app.services.memory import remember

    async def save(db):
        a = await remember("like", "Likes: jazz", db=db, embedding=None)
        b = await remember("like", "likes:   JAZZ.", db=db, embedding=None)
        await db.commit()
        return a.id, b.id, b.hits

    a, b, hits = run_db(auth_client, save)
    assert a == b and hits >= 1


def test_identical_text_in_another_category_is_the_same_memory(auth_client):
    from app.services.memory import remember

    async def save(db):
        a = await remember("fact", "The spare key is under the blue pot", db=db, embedding=None)
        b = await remember("other", "the spare key is under the blue pot!", db=db, embedding=None)
        await db.commit()
        return a.id, b.id, b.kind

    a, b, kind = run_db(auth_client, save)
    assert a == b and kind == "fact"


def test_moods_are_separate_events_not_duplicates(auth_client):
    from app.services.memory import remember

    async def save(db):
        await remember("emotion", 'Felt happy: "great day"', db=db, embedding=None)
        await remember("emotion", 'Felt happy: "great day"', db=db, embedding=None)
        await db.commit()

    before = _count(auth_client, "emotion")
    run_db(auth_client, save)
    assert _count(auth_client, "emotion") == before + 2


def test_the_backfill_folds_a_late_paraphrase_into_the_older_memory(auth_client, monkeypatch):
    from app.services import embed_backfill, vectors
    from app.services.memory import remember

    vec = [1.0] + [0.0] * (vectors.EMBEDDING_DIM - 1)

    async def save(db):
        old = await remember("goal", "Goal: run a marathon this year", db=db, embedding=vec)
        new = await remember("goal", "Goal: finish a marathon in 2026", db=db, embedding=None)
        await db.commit()
        return old.id, new.id

    old_id, new_id = run_db(auth_client, save)
    assert old_id != new_id

    async def same_vector(texts, titles=None, background=False):
        return [vec for _ in texts]

    monkeypatch.setattr(vectors, "embed_documents", same_vector)
    run_db(auth_client, lambda db: embed_backfill.backfill_model(Memory))

    async def rows(db):
        return {m.id: m.hits for m in (await db.execute(select(Memory).where(Memory.id.in_([old_id, new_id]))))
                .scalars()}

    left = run_db(auth_client, rows)
    assert left == {old_id: 1}  # the paraphrase was folded into the older memory


def test_a_rare_name_is_found_even_when_many_rows_sit_closer_to_the_question(auth_client, monkeypatch):
    """Full-suite failure: with many rows, the 40 nearest vectors crowded out the only message that held the exact
    name asked about. Recent rows sharing the question's words are candidates too."""
    from app.services import vectors
    from app.services.memory import remember

    near = [1.0] + [0.0] * (vectors.EMBEDDING_DIM - 1)
    far = [0.0, 1.0] + [0.0] * (vectors.EMBEDDING_DIM - 2)

    async def seed(db):
        target = await remember("other", "The build server is called Quillfish-77", db=db, embedding=far)
        for i in range(60):
            await remember("other", f"A generic note about servers, item {i}", db=db, embedding=near, dedupe=False)
        await db.commit()
        return target.id

    target_id = run_db(auth_client, seed)

    async def query_vec(query, task="search", **kwargs):
        return near

    monkeypatch.setattr(vectors, "embed_query", query_vec)

    async def search(db):
        hits = await vectors.hybrid_search(db, Memory, "what is Quillfish-77?", text_of=lambda m: m.content, k=5,
                                           use_rerank=False)
        return [m.id for m, _ in hits]

    assert target_id in run_db(auth_client, search)
