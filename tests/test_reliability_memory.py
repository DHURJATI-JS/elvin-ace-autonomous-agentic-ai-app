"""Memory reliability: processing a user message is idempotent per message id (no "tense" x2 on a retried turn),
LIMITS['memories_total'] is enforced on the AI path (remember) while AI errors still get logged (the oldest error
lesson makes room), and the context block recalls relevant messages from OTHER chats plus a "recent conversations"
line - bounded, token-capped and project-scoped."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from app.core.limits import LIMITS, LimitExceeded
from app.db.session import get_sessionmaker
from app.models.chat import Chat, Message, Project
from app.models.memory import Memory
from app.services import memory, vectors


async def _chat_with(text: str, *, title: str = "New chat", project_id: int | None = None,
                     answer: str | None = None, embed: bool = True, ago_h: float = 1.0) -> tuple[int, int]:
    """A chat with one (embedded) user message (and optionally an answer); returns (chat id, user message id)."""
    async with get_sessionmaker()() as db:
        chat = Chat(title=title, project_id=project_id, message_count=2 if answer else 1,
                    last_message_at=datetime.now(UTC) - timedelta(hours=ago_h))
        db.add(chat)
        await db.flush()
        user = Message(chat_id=chat.id, role="user", content=text, status="done")
        db.add(user)
        if answer:
            db.add(Message(chat_id=chat.id, role="assistant", content=answer, status="done"))
        await db.flush()
        if embed:
            user.embedding = await vectors.embed_document(text)
        await db.commit()
        return chat.id, user.id


async def _memories_of(message_id: int) -> list[Memory]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Memory).where(Memory.source_message_id == message_id))).scalars().all()
        await db.commit()
        return list(rows)


# ------------------------------------------------------------------------------------- idempotency (1.70/1.88)
def test_processing_the_same_user_message_twice_stores_nothing_twice(client):
    text = f"I'm so tense about the move {uuid.uuid4().hex[:6]}. I love hiking with Juno."

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Memory], dict[str, Any]]:
        chat_id, message_id = await _chat_with(text)
        first = await memory.process_user_message(text, chat_id=chat_id, message_id=message_id)
        again = await memory.process_user_message(text, chat_id=chat_id, message_id=message_id)  # a retried turn
        rows = await _memories_of(message_id)
        async with get_sessionmaker()() as db:
            meta = (await db.get(Message, message_id)).meta or {}
            await db.commit()
        return first, again, rows, meta

    first, again, rows, meta = asyncio.run(scenario())
    assert {s["kind"] for s in first} >= {"emotion", "like"} and again == []
    emotions = [m for m in rows if m.kind == "emotion"]
    assert len(emotions) == 1 and "tense" in emotions[0].content
    assert meta.get(memory.PROCESSED_KEY) is True


def test_idempotent_even_without_the_marker(client):
    """A turn retried by an older build (no marker yet) still finds the memories this message already produced."""
    text = f"I'm feeling much better now {uuid.uuid4().hex[:6]}."

    async def scenario() -> list[Memory]:
        chat_id, message_id = await _chat_with(text)
        await memory.process_user_message(text, chat_id=chat_id, message_id=message_id)
        async with get_sessionmaker()() as db:
            msg = await db.get(Message, message_id)
            msg.meta = {}  # as if the marker had never been written
            await db.commit()
        await memory.process_user_message(text, chat_id=chat_id, message_id=message_id)
        return await _memories_of(message_id)

    rows = asyncio.run(scenario())
    assert len([m for m in rows if m.kind == "emotion"]) == 1


def test_another_text_under_a_reused_id_is_still_processed(client):
    """Ids of other messages (or none) never block real signals - only a repeat of the same message does."""
    marker = uuid.uuid4().hex[:6]

    async def scenario() -> list[dict[str, Any]]:
        _chat_id, message_id = await _chat_with(f"just saying hello {marker}")
        return await memory.process_user_message(f"I'm so stressed about the exam {marker}", chat_id=None,
                                                 message_id=message_id)

    stored = asyncio.run(scenario())
    assert [s["label"] for s in stored if s["kind"] == "emotion"] == ["stressed"]


# ------------------------------------------------------------------------------------------ memories_total
def test_memories_total_is_enforced_on_the_ai_path(client, monkeypatch):
    async def count() -> int:
        async with get_sessionmaker()() as db:
            n = int((await db.execute(select(func.count()).select_from(Memory))).scalar_one())
            await db.commit()
            return n

    monkeypatch.setitem(LIMITS, "memories_total", asyncio.run(count()))
    with pytest.raises(LimitExceeded) as full:
        asyncio.run(memory.remember("like", f"Likes: tests that hit limits {uuid.uuid4().hex}", dedupe=False))
    assert full.value.status_code == 409 and "memories" in full.value.detail
    stored = asyncio.run(memory.process_user_message(f"I'm so tense {uuid.uuid4().hex[:6]}", chat_id=None,
                                                     message_id=None))
    assert stored == []  # the chat turn keeps working, nothing is stored beyond the limit


def test_ai_errors_are_still_logged_when_the_store_is_full(client, monkeypatch):
    marker = uuid.uuid4().hex

    async def scenario() -> tuple[int, bool, bool]:
        await memory.remember("error", f"job:old.kind: an old mistake {marker}", source="system", dedupe=False)
        async with get_sessionmaker()() as db:
            n = int((await db.execute(select(func.count()).select_from(Memory))).scalar_one())
            await db.commit()
        monkeypatch.setitem(LIMITS, "memories_total", n)
        await memory.record_error(where="job:chat.turn", error=f"a new mistake {marker}")
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars().all()
            total = int((await db.execute(select(func.count()).select_from(Memory))).scalar_one())
            await db.commit()
        return total, any(f"a new mistake {marker}" in m.content for m in rows), n == total

    _total, logged, same_size = asyncio.run(scenario())
    assert logged and same_size  # the oldest error lesson made room - the store did not grow past the limit


# --------------------------------------------------------------------------------------- cross-chat context
def test_context_block_recalls_other_chats_and_recent_conversations(client):
    tag = uuid.uuid4().hex[:6]

    async def scenario() -> tuple[str, str, int]:
        async with get_sessionmaker()() as db:
            project = Project(name=f"Secret project {tag}", slug=f"secret-{tag}")
            db.add(project)
            await db.commit()
            pid = project.id
        wedding, _ = await _chat_with(f"My sister Zelda{tag} gets married in Lisbon on 14 June", title=f"Wedding {tag}",
                                      answer="Congratulations - want help planning the trip?", ago_h=0)
        await _chat_with(f"Project Bluebird{tag} uses the PostgreSQL cluster in Oslo", title=f"Bluebird {tag}",
                         project_id=pid, ago_h=0)
        current, _ = await _chat_with(f"What should I pack for Zelda{tag} wedding?", title=f"Packing {tag}", ago_h=0)
        async with get_sessionmaker()() as db:
            outside = await memory.context_block(db, f"When is Zelda{tag} getting married? Bluebird{tag}?",
                                                 budget_tokens=700, chat_id=current)
            inside = await memory.context_block(db, f"Which database does Bluebird{tag} use?", budget_tokens=700,
                                                project_id=pid, chat_id=current)
            await db.commit()
        return outside, inside, wedding

    outside, inside, _wedding = asyncio.run(scenario())
    lines = outside.splitlines()
    assert any(f"Zelda{tag} gets married in Lisbon" in ln and f"Wedding {tag}" in ln for ln in lines), outside
    recent = next(ln for ln in lines if ln.startswith("- Recent conversations in other chats:"))
    assert f"Wedding {tag}" in recent and f"Packing {tag}" not in recent  # the current chat is not "other"
    assert f"Bluebird{tag}" not in outside  # project chats stay inside their project
    assert f"Bluebird{tag} uses the PostgreSQL cluster" in inside
    for block in (outside, inside):
        assert sum(len(ln) // 4 + 1 for ln in block.splitlines()) <= 700


def test_a_made_up_answer_of_another_chat_does_not_confirm_itself(client):
    """Live, 2026-12-20: "You have no devices paired yet" and "28 °C and sunny" came back from an old, wrong answer in
    another chat, although a tool had just found something else."""
    tag = uuid.uuid4().hex[:6]
    made_up, looked_up = f"The Quokka{tag} lamp is off, I think", f"The Quokka{tag} lamp is on (tool)"

    async def scenario() -> dict[str, str]:
        async with get_sessionmaker()() as db:  # the chats of earlier tests would take the room of these two
            await db.execute(delete(Message))
            await db.execute(delete(Memory))
            await db.commit()
        for answer, meta in ((made_up, {}), (looked_up, {"tools": ["device.list"]})):
            chat, _ = await _chat_with(f"Is the Quokka{tag} lamp on?", title=f"Lamp {tag}", answer=answer, ago_h=1)
            async with get_sessionmaker()() as db:
                reply = (await db.execute(select(Message).where(Message.chat_id == chat, Message.role == "assistant")
                                          )).scalars().one()
                reply.meta = meta
                await db.commit()
        async with get_sessionmaker()() as db:
            out = {"plain": await memory.context_block(db, f"Is the Quokka{tag} lamp on?"),
                   "fresh": await memory.context_block(db, f"Is the Quokka{tag} lamp on?", fresh=True),
                   "said": await memory.context_block(db, f"What did you say about the Quokka{tag} lamp?")}
            await db.commit()
        return out

    found = asyncio.run(scenario())
    assert made_up not in found["plain"] and looked_up in found["plain"]  # it rested on a tool
    assert "Elvin:" not in found["fresh"], found["fresh"]  # a result of now needs no old answer next to it
    assert made_up in found["said"]  # the user asks for what was said


def test_context_block_uses_the_running_chat_turn_as_current_chat(client):
    tag = uuid.uuid4().hex[:6]

    async def scenario() -> str:
        current, _ = await _chat_with(f"Kiwi{tag} smoothie recipe ideas", title=f"Smoothies {tag}")
        job = type("J", (), {"id": "x", "kind": "chat.turn", "title": "", "payload": {"chat_id": current},
                              "user_id": None, "chat_id": current, "attempts": 1})()
        from app.services import queue

        token = queue._CURRENT.set(queue.JobContext(job))
        try:
            async with get_sessionmaker()() as db:
                block = await memory.context_block(db, f"Kiwi{tag} smoothie", budget_tokens=700)
                await db.commit()
        finally:
            queue._CURRENT.reset(token)
        return block

    block = asyncio.run(scenario())
    assert f"Kiwi{tag}" not in block and f"Smoothies {tag}" not in block  # its own history is already in the prompt


def test_cross_chat_lines_are_bounded_and_token_capped(client):
    tag = uuid.uuid4().hex[:6]

    async def scenario() -> tuple[str, str]:
        for i in range(8):
            await _chat_with(f"Mango{tag} note number {i}: " + "long words " * 80, title=f"Mango chat {i} {tag}")
        async with get_sessionmaker()() as db:
            roomy = await memory.context_block(db, f"Mango{tag} note", budget_tokens=700, chat_id=None)
            tight = await memory.context_block(db, f"Mango{tag} note", budget_tokens=120, chat_id=None)
            await db.commit()
        return roomy, tight

    roomy, tight = asyncio.run(scenario())
    earlier = [ln for ln in roomy.splitlines() if ln.startswith("- [Earlier in") and tag in ln]
    assert 1 <= len(earlier) <= memory.RELATED_MESSAGES  # 8 matching chats, at most 4 recalled
    assert all(f"Mango{tag}" in ln and len(ln) < 320 for ln in earlier)  # each one clipped to one short line
    for block, budget in ((roomy, 700), (tight, 120)):
        assert sum(len(ln) // 4 + 1 for ln in block.splitlines()) <= budget
