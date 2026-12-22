"""Chat export (NEURONYX parity): GET /api/chats/{id}/export?format=md|txt|json - decrypted for the owner only,
pictures/attachments referenced (never inlined), artifacts listed, no caching, 404/422/401 handled."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs


def db_call(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


@pytest.fixture
def files() -> Iterator[dict[str, Any]]:
    """A real picture and document in the workspace (removed through the file service afterwards)."""
    from app.services import file_ops
    from tests.test_files_support import png_bytes

    tag = uuid.uuid4().hex[:6]
    made: dict[str, Any] = {}

    async def seed(db):
        made["pic"] = await file_ops.create_file(db, name=f"qz41-sunset-{tag}.png", data=png_bytes(), done=True,
                                                 origin="user", author="user")
        made["doc"] = await file_ops.create_file(db, name=f"qz41-brief-{tag}.md", data=b"# Brief\n", done=True,
                                                 origin="user", author="user")

    db_call(seed)
    yield made
    drain_jobs()

    async def forget(db):
        from app.models.files import WorkspaceFile

        rows = [await db.get(WorkspaceFile, f.id) for f in made.values()]
        for row in rows:
            if row is not None and not row.deleted:
                await file_ops.trash_file(db, row)
        await file_ops.purge(db, ids=[f.id for f in made.values()])

    db_call(forget)


@pytest.fixture
def chat_id(auth_client, files) -> int:
    from app.services import chat_service as cs

    pic, doc = files["pic"], files["doc"]

    async def seed(db):
        chat = await cs.create_chat(db, title="Kyoto trip: day plan / qz41")
        await cs.add_message(db, chat, "user", "Plan **3 days** in Kyoto qz41",
                             meta={"attachments": [pic.id, doc.id], "image_file_ids": [pic.id],
                                   "images": ["data:image/png;base64,AAAA"]})
        await cs.add_message(db, chat, "assistant", "Day 1: Fushimi Inari\nDay 2: Arashiyama qz41",
                             meta={"provider": "gateway", "model": "gemma-3", "route": "general",
                                   "artifacts": [{"type": "doc", "url": "/files/9/download", "title": "Itinerary"}]})
        await cs.add_message(db, chat, "assistant", "", status="pending")  # still being written: left out
        await cs.add_message(db, chat, "system", "internal system note qz41")  # never exported
        await db.commit()
        return chat.id

    return db_call(seed)


def test_markdown_export(auth_client, chat_id, files):
    r = auth_client.get(f"/api/chats/{chat_id}/export?format=md")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.headers["content-disposition"] == f'attachment; filename="chat-{chat_id}-kyoto-trip-day-plan-qz41.md"'
    assert "no-store" in r.headers["cache-control"]
    body = r.text
    pic, doc = files["pic"], files["doc"]
    assert body.startswith("# Kyoto trip: day plan / qz41\n")
    assert "2 message(s)" in body and "### You" in body and "### Elvin Ace" in body
    assert "Plan **3 days** in Kyoto qz41" in body and "Day 2: Arashiyama qz41" in body
    assert f"picture: `{pic.name}` ({pic.path})" in body
    assert f"attachment: `{doc.name}` ({doc.path})" in body and "1 picture(s) sent inline" in body
    assert "doc: [Itinerary](/files/9/download)" in body and "gemma-3" in body
    assert "internal system note" not in body and "base64" not in body


def test_text_and_json_exports(auth_client, chat_id, files):
    t = auth_client.get(f"/api/chats/{chat_id}/export?format=txt")
    assert t.status_code == 200 and t.headers["content-type"].startswith("text/plain")
    assert t.headers["content-disposition"].endswith('.txt"')
    assert "] You:\nPlan **3 days** in Kyoto qz41" in t.text and "] Elvin Ace:\nDay 1" in t.text
    j = auth_client.get(f"/api/chats/{chat_id}/export?format=json")
    assert j.status_code == 200 and j.headers["content-type"].startswith("application/json")
    data = j.json()
    assert data["format"] == "elvin-chat-export-1" and data["chat"]["id"] == chat_id
    assert data["chat"]["title"] == "Kyoto trip: day plan / qz41" and data["chat"]["message_count"] == 2
    user, assistant = data["messages"]
    assert user["role"] == "user" and user["content"] == "Plan **3 days** in Kyoto qz41"
    assert [p["name"] for p in user["pictures"]] == [files["pic"].name] and user["inline_pictures"] == 1
    assert [a["name"] for a in user["attachments"]] == [files["doc"].name]  # the picture is not listed twice
    assert user["attachments"][0]["url"] == f"/files/{files['doc'].id}/download"
    assert assistant["model"] == {"provider": "gateway", "model": "gemma-3", "route": "general"}
    assert assistant["artifacts"] == [{"type": "doc", "title": "Itinerary", "url": "/files/9/download"}]
    assert "base64" not in json.dumps(data)
    for alias, ext in (("markdown", "md"), ("text", "txt")):
        assert auth_client.get(f"/api/chats/{chat_id}/export?format={alias}").headers[
            "content-disposition"].endswith(f'.{ext}"')
    assert auth_client.get(f"/api/chats/{chat_id}/export").headers["content-type"].startswith("text/markdown")


def test_export_errors_and_auth(auth_client, client, chat_id):
    assert auth_client.get(f"/api/chats/{chat_id}/export?format=pdf").status_code == 422
    assert auth_client.get("/api/chats/99999999/export?format=md").status_code == 404
    auth_client.post("/auth/logout", headers=api_headers(auth_client))
    r = client.get(f"/api/chats/{chat_id}/export?format=md", headers={"Accept": "application/json"})
    assert r.status_code == 401


def test_export_reads_encrypted_messages(auth_client, chat_id):
    """The text is ciphertext in the database and plain only in the export."""
    from sqlalchemy import text as sql

    async def raw(db):
        return [row[0] for row in (await db.execute(sql("SELECT content FROM messages WHERE chat_id = :c"),
                                                    {"c": chat_id})).all()]

    stored = db_call(raw)
    assert stored and not any("qz41" in (s or "") for s in stored)
    assert "qz41" in auth_client.get(f"/api/chats/{chat_id}/export?format=txt").text
