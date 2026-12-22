"""Deleting a chat while its reply is queued or being written (found in the final stress run): the reply job is
cancelled or dropped quietly - never a crash with a traceback."""

from __future__ import annotations

import asyncio

from tests.conftest import api_headers, drain_jobs


def _job_rows(chat_id: int | None = None):
    """``{job id: (kind, status)}`` of one chat, or of all."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.jobs import Job

    async def rows():
        async with get_sessionmaker()() as db:
            found = select(Job) if chat_id is None else select(Job).where(Job.chat_id == chat_id)
            return {j.id: (j.kind, j.status) for j in (await db.execute(found)).scalars()}

    return asyncio.run(rows())


def test_deleting_a_chat_cancels_its_queued_reply(auth_client, fake_llm):
    drain_jobs()  # what earlier tests left in the queue
    fake_llm.calls.clear()
    earlier = _job_rows()  # SQLite gives the id of a deleted chat to the next one
    cid = auth_client.post("/api/chats", json={}, headers=api_headers(auth_client)).json()["id"]
    sent = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "write me a long story"},
                            headers=api_headers(auth_client))
    assert sent.status_code == 200
    gone = auth_client.delete(f"/api/chats/{cid}", headers=api_headers(auth_client))
    assert gone.status_code == 200 and gone.json()["jobs_cancelled"] == 1
    drain_jobs()
    assert [row for job, row in _job_rows(cid).items() if job not in earlier] == [("chat.turn", "cancelled")]
    assert not fake_llm.calls  # the model was never asked to answer into a deleted chat


def test_a_reply_whose_chat_disappeared_ends_quietly():
    from app.services import agent

    class Ctx:
        def __init__(self) -> None:
            self.logs: list[str] = []

        async def step(self, message):
            pass

        async def log(self, message, **kwargs):
            self.logs.append(message)

    ctx = Ctx()
    out = asyncio.run(agent.chat_turn(ctx, {"chat_id": 987654321, "user_message_id": 987654321,
                                           "assistant_message_id": 987654322}))
    assert out == {"ok": False, "dropped": "chat or message deleted"} and "deleted" in ctx.logs[-1]
