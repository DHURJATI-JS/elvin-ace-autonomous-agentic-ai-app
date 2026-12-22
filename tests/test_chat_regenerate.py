"""Regenerate any reply / Edit & resend the last message (POST /api/chats/{id}/messages/{message_id}/regenerate):
the reply and every message below it are deleted, the chat's queued / running replies are stopped and the question
is answered again by a fresh reply (fresh idempotency key) - atomically, with what the user confirmed checked
(``expected_below``), the AI queue limit respected (429, nothing deleted), message_count kept right, every device
told, pending approvals of removed replies declined. Every user message records where it came from (meta.origin)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs

CHROME_WIN = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
              "Safari/537.36")


def new_chat(client) -> int:
    return client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str, **headers: str) -> dict[str, Any]:
    r = client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "effort": "low"},
                    headers={**api_headers(client, uuid.uuid4().hex), **headers})
    assert r.status_code == 200, r.text
    return r.json()


def again(client, chat_id: int, message_id: int, idem: str | None = None, **body: Any):
    return client.post(f"/api/chats/{chat_id}/messages/{message_id}/regenerate", json=body,
                       headers={**api_headers(client, idem or uuid.uuid4().hex), "user-agent": CHROME_WIN})


def messages(client, chat_id: int) -> list[dict[str, Any]]:
    return client.get(f"/api/chats/{chat_id}/messages?limit=100", headers=api_headers(client)).json()["items"]


def chat_row(client, chat_id: int) -> dict[str, Any]:
    return client.get(f"/api/chats/{chat_id}", headers=api_headers(client)).json()


def db_run(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


def job(job_id: str):
    from app.models.jobs import Job

    async def get(db):
        return await db.get(Job, job_id)

    return db_run(get)


def tag() -> str:
    return uuid.uuid4().hex[:6]


@pytest.fixture
def synced(monkeypatch) -> list[tuple[str, str, Any, Any]]:
    from app.routers import chat as chat_router

    events: list[tuple[str, str, Any, Any]] = []

    async def fake_sync(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident, data))

    monkeypatch.setattr(chat_router, "sync", fake_sync)
    return events


def two_turns(client, fake_llm) -> tuple[int, list[dict[str, Any]]]:
    """A chat with two answered questions: [question 1, reply 1, question 2, reply 2]."""
    drain_jobs()
    cid = new_chat(client)
    fake_llm.reply = "First answer."
    send(client, cid, f"what is a tide {tag()}?")
    drain_jobs()
    fake_llm.reply = "Second answer."
    send(client, cid, f"and what is a wave {tag()}?")
    drain_jobs()
    rows = messages(client, cid)
    assert [m["role"] for m in rows] == ["user", "assistant", "user", "assistant"]
    return cid, rows


# ------------------------------------------------------------------------------------------- regenerate a reply
def test_regenerate_replaces_the_reply_and_everything_below(auth_client, fake_llm, synced):
    cid, (q1, r1, q2, r2) = two_turns(auth_client, fake_llm)
    synced.clear()
    res = again(auth_client, cid, r1["id"], expected_below=2, effort="high")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["removed_ids"] == [r1["id"], q2["id"], r2["id"]]
    reply = body["assistant_message"]
    assert reply["status"] == "pending" and reply["meta"]["reply_to"] == q1["id"] and reply["meta"]["effort"] == "high"
    assert reply["id"] > r2["id"] and reply["job_id"] == body["job_id"]  # a fresh message, never a reused id
    assert body["user_message"]["id"] == q1["id"] and body["user_message"]["content"] == q1["content"]
    # every device: the removed messages go, the question is repainted, the new reply appears, the chat list updates
    deletes = [ident for entity, action, ident, _ in synced if (entity, action) == ("message", "delete")]
    assert deletes == [r1["id"], q2["id"], r2["id"]]
    assert all(data == {"chat_id": cid} for entity, action, _, data in synced if action == "delete")
    assert ("message", "create", reply["id"]) in [(e, a, i) for e, a, i, _ in synced]
    order = [(e, a) for e, a, _, _ in synced]
    assert order.index(("message", "create")) > order.index(("message", "delete"))  # removed first, then the new one
    chat_update = next(data for e, a, _, data in synced if (e, a) == ("chat", "update"))
    assert chat_update["message_count"] == 2
    fake_llm.reply = "A better first answer."
    fake_llm.calls.clear()
    assert drain_jobs() == [body["job_id"]]
    rows = messages(auth_client, cid)
    assert [(m["id"], m["role"]) for m in rows] == [(q1["id"], "user"), (reply["id"], "assistant")]
    assert rows[1]["status"] == "done" and rows[1]["content"] == "A better first answer."
    assert rows[1]["meta"]["steps"][0]["text"] == "Understanding your request…"
    asked = [call for call in fake_llm.calls if call[-1].get("content") == q1["content"]]
    assert asked and q2["content"] not in str(asked[0]) and "Second answer." not in str(asked[0])  # removed: unseen
    assert chat_row(auth_client, cid)["message_count"] == 2


def test_regenerate_the_last_reply_needs_no_extra_removal(auth_client, fake_llm):
    cid, (_, _, q2, r2) = two_turns(auth_client, fake_llm)
    res = again(auth_client, cid, r2["id"], expected_below=0)
    assert res.status_code == 200 and res.json()["removed_ids"] == [r2["id"]]
    drain_jobs()
    assert [m["id"] for m in messages(auth_client, cid)][-2] == q2["id"]
    assert chat_row(auth_client, cid)["message_count"] == 4


def test_what_the_user_confirmed_is_checked_and_nothing_changes_otherwise(auth_client, fake_llm, synced):
    cid, rows = two_turns(auth_client, fake_llm)
    synced.clear()
    res = again(auth_client, cid, rows[1]["id"], expected_below=1)  # the page showed 1 message below, the chat has 2
    assert res.status_code == 409 and "nothing was removed" in res.json()["detail"]
    assert [m["id"] for m in messages(auth_client, cid)] == [m["id"] for m in rows]
    assert chat_row(auth_client, cid)["message_count"] == 4 and not synced
    assert drain_jobs() == []


def test_a_full_ai_queue_refuses_and_deletes_nothing(auth_client, fake_llm, monkeypatch):
    from app.routers import chat as chat_router

    cid, rows = two_turns(auth_client, fake_llm)

    async def full() -> dict[str, Any]:
        return {"accepting": False, "inflight": 4, "limit": 4}

    monkeypatch.setattr(chat_router, "queue_stats", full)
    res = again(auth_client, cid, rows[1]["id"], expected_below=2)
    assert res.status_code == 429 and res.json()["detail"].startswith("The AI queue is full (4/4)")
    assert [m["id"] for m in messages(auth_client, cid)] == [m["id"] for m in rows]
    assert chat_row(auth_client, cid)["message_count"] == 4
    assert drain_jobs() == []


def test_regenerate_stops_the_chats_queued_replies_and_answers_once(auth_client, fake_llm):
    drain_jobs()
    cid = new_chat(auth_client)
    first = send(auth_client, cid, f"how far is the moon {tag()}?")  # still queued (not answered yet)
    res = again(auth_client, cid, first["assistant_message"]["id"], expected_below=0)
    assert res.status_code == 200, res.text
    assert res.json()["jobs_cancelled"] == 1
    assert job(first["job_id"]).status == "cancelled"
    fake_llm.calls.clear()
    assert drain_jobs() == [res.json()["job_id"]]  # only the new reply runs
    answered = [call for call in fake_llm.calls if call[-1].get("content", "").startswith("how far is the moon")]
    assert len(answered) == 1
    rows = messages(auth_client, cid)
    assert [m["role"] for m in rows] == ["user", "assistant"] and rows[1]["status"] == "done"


def test_regenerate_uses_a_fresh_idempotency_key(auth_client, fake_llm):
    drain_jobs()
    cid = new_chat(auth_client)
    key = uuid.uuid4().hex
    r = auth_client.post(f"/api/chats/{cid}/messages", json={"content": f"name a red fruit {tag()}", "effort": "low"},
                         headers=api_headers(auth_client, key))
    sent = r.json()
    drain_jobs()
    assert job(sent["job_id"]).idempotency_key == key
    res = again(auth_client, cid, sent["assistant_message"]["id"], expected_below=0)
    new_key = job(res.json()["job_id"]).idempotency_key
    assert res.json()["job_id"] != sent["job_id"] and new_key != key and new_key.startswith("regenerate-")
    # the same click sent twice (same X-Idempotency-Key) is refused, not run twice
    drain_jobs()
    reply = res.json()["assistant_message"]["id"]
    click = uuid.uuid4().hex
    assert again(auth_client, cid, reply, idem=click, expected_below=0).status_code == 200
    assert again(auth_client, cid, reply, idem=click, expected_below=0).status_code == 409
    drain_jobs()


def test_a_failed_reply_is_regenerated_in_place(auth_client, fake_llm):
    from app.models.chat import Message

    cid, (_, _, q2, r2) = two_turns(auth_client, fake_llm)

    async def fail(db):
        msg = await db.get(Message, r2["id"])
        msg.status, msg.meta = "error", {**(msg.meta or {}), "error": "The reply failed (test) - try again."}
        await db.commit()

    db_run(fail)
    res = again(auth_client, cid, r2["id"], expected_below=0)
    assert res.status_code == 200
    drain_jobs()
    rows = messages(auth_client, cid)
    assert len(rows) == 4 and rows[2]["id"] == q2["id"] and rows[3]["status"] == "done"


def test_regenerate_refuses_what_it_cannot_do(auth_client, fake_llm):
    cid, (q1, r1, q2, r2) = two_turns(auth_client, fake_llm)
    other = new_chat(auth_client)
    assert again(auth_client, other, r1["id"]).status_code == 404  # a message of another chat
    assert again(auth_client, cid, 99_999_999).status_code == 404
    assert again(auth_client, cid, r1["id"], content="edit a reply?").status_code == 422
    assert again(auth_client, cid, q1["id"], content="not my last message").status_code == 409
    assert again(auth_client, cid, q2["id"], content="   ").status_code == 400
    assert [m["id"] for m in messages(auth_client, cid)] == [q1["id"], r1["id"], q2["id"], r2["id"]]


def test_regenerating_a_summarised_part_resets_the_summary(auth_client, fake_llm):
    from app.models.chat import Chat

    cid, (q1, r1, _, r2) = two_turns(auth_client, fake_llm)

    async def summarise(db):
        chat = await db.get(Chat, cid)
        chat.summary, chat.summary_upto_id = "They talked about tides and waves.", r2["id"]
        await db.commit()

    db_run(summarise)
    assert again(auth_client, cid, r1["id"], expected_below=2).status_code == 200

    async def read(db):
        chat = await db.get(Chat, cid)
        return chat.summary, chat.summary_upto_id

    assert db_run(read) == (None, None)  # it summarised removed messages
    fake_llm.calls.clear()
    drain_jobs()
    asked = next(call for call in fake_llm.calls if call[-1].get("content") == q1["content"])
    assert "They talked about tides and waves." not in asked[0]["content"]


def test_pending_approvals_of_removed_replies_are_declined(auth_client, fake_llm):
    from app.models.approvals import Approval
    from app.models.chat import Message
    from app.services.approvals import create_approval

    cid, (_, r1, _, r2) = two_turns(auth_client, fake_llm)
    above = asyncio.run(create_approval("test.regen", "Send the report", "x", chat_id=cid))
    below = asyncio.run(create_approval("test.regen", "Delete the file", "y", chat_id=cid))
    suggestion = asyncio.run(create_approval("skill.suggest", "Save as a skill", "z", chat_id=cid))

    async def cards(db):
        def card(appr, kind="approval"):
            return {"type": kind, "approval_id": appr.id, "status": "pending", "title": appr.title}

        placed = ((r1["id"], [card(above)]), (r2["id"], [card(below), card(suggestion, "skill_suggestion")]))
        for msg_id, extra in placed:
            msg = await db.get(Message, msg_id)
            msg.meta = {**(msg.meta or {}), "cards": extra}
        await db.commit()

    db_run(cards)
    assert again(auth_client, cid, r2["id"], expected_below=0).status_code == 200

    async def statuses(db):
        return [(await db.get(Approval, a.id)).status for a in (above, below, suggestion)]

    assert db_run(statuses) == ["pending", "declined", "pending"]  # only the removed reply's approval
    drain_jobs()


def test_a_problem_after_the_delete_never_leaves_the_new_reply_without_its_job(auth_client, fake_llm):
    from app.routers import chat as chat_router
    from app.services import approvals as approvals_svc
    from app.services import queue
    from app.services.approvals import create_approval

    drain_jobs()
    cid = new_chat(auth_client)
    first = send(auth_client, cid, f"how tall is a giraffe {tag()}?")  # queued: regenerate has to stop it
    appr = asyncio.run(create_approval("test.regen", "Order a giraffe", "x", chat_id=cid))

    async def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(chat_router, "cancel", broken)
        mp.setattr(chat_router, "_approval_ids", lambda metas: [appr.id])
        mp.setattr(approvals_svc, "decide", broken)
        res = again(auth_client, cid, first["assistant_message"]["id"], expected_below=0)
    assert res.status_code == 200, res.text
    assert res.json()["jobs_cancelled"] == 0 and res.json()["assistant_message"]["job_id"] == res.json()["job_id"]
    asyncio.run(queue.cancel(first["job_id"]))  # what the failed stop left behind
    assert drain_jobs() == [res.json()["job_id"]]
    assert [m["status"] for m in messages(auth_client, cid)] == ["done", "done"]


# ------------------------------------------------------------------------------------------- edit & resend
def test_edit_and_resend_the_last_message(auth_client, fake_llm, synced):
    cid, (q1, r1, q2, r2) = two_turns(auth_client, fake_llm)
    cookie = auth_client.cookies.get("elvin_cid")  # the browser's client id (None without one)
    new_text = f"and what is a tsunami {tag()}?"
    res = again(auth_client, cid, q2["id"], content=f"  {new_text} ", expected_below=1)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["removed_ids"] == [r2["id"]]
    edited = body["user_message"]
    assert edited["id"] == q2["id"] and edited["content"] == new_text and edited["meta"]["edited_at"]
    assert edited["meta"]["origin"] == {"ip": "testclient", "client_id": cookie, "label": "Chrome on Windows"}
    assert ("message", "update", q2["id"]) in [(e, a, i) for e, a, i, _ in synced]
    fake_llm.calls.clear()
    fake_llm.reply = "A tsunami is a long sea wave."
    drain_jobs()
    rows = messages(auth_client, cid)
    assert [m["id"] for m in rows[:3]] == [q1["id"], r1["id"], q2["id"]] and rows[2]["content"] == new_text
    assert rows[3]["content"] == "A tsunami is a long sea wave." and rows[3]["meta"]["reply_to"] == q2["id"]
    assert any(call[-1].get("content") == new_text for call in fake_llm.calls)  # the model reads the new text
    assert chat_row(auth_client, cid)["message_count"] == 4


def test_resend_without_a_new_text_keeps_the_question(auth_client, fake_llm):
    cid, (_, _, q2, r2) = two_turns(auth_client, fake_llm)
    res = again(auth_client, cid, q2["id"], expected_below=1)
    assert res.status_code == 200 and res.json()["user_message"]["content"] == q2["content"]
    assert "edited_at" not in res.json()["user_message"]["meta"] and res.json()["removed_ids"] == [r2["id"]]
    drain_jobs()


# ------------------------------------------------------------------------------------------- where a message came from
def test_a_sent_message_records_where_it_came_from(auth_client, fake_llm):
    drain_jobs()
    cid = new_chat(auth_client)
    cookie = auth_client.cookies.get("elvin_cid")
    sent = send(auth_client, cid, f"hello from my laptop {tag()}", **{"user-agent": CHROME_WIN})
    origin = sent["user_message"]["meta"]["origin"]
    assert origin == {"ip": "testclient", "client_id": cookie, "label": "Chrome on Windows"}
    assert set(origin) == {"ip", "client_id", "label"}
    assert "origin" not in sent["assistant_message"]["meta"]
    stored = next(m for m in messages(auth_client, cid) if m["id"] == sent["user_message"]["id"])
    assert stored["meta"]["origin"] == origin
    drain_jobs()


def test_origin_without_a_client_cookie_is_null(auth_client, fake_llm):
    drain_jobs()
    cid = new_chat(auth_client)
    auth_client.cookies.delete("elvin_cid")
    sent = send(auth_client, cid, f"no cookie here {tag()}")
    assert sent["user_message"]["meta"]["origin"]["client_id"] is None
    assert sent["user_message"]["meta"]["origin"]["label"] == "Browser on Device"  # the test client's user agent
    drain_jobs()


def test_removing_messages_below_needs_the_confirmed_count(auth_client):
    """"Deletes need confirmation" holds for API callers too: without the count the user confirmed, nothing goes."""
    import asyncio

    from app.db.session import get_sessionmaker
    from app.models.chat import Chat, Message

    async def seed() -> tuple[int, int, int]:
        async with get_sessionmaker()() as db:
            chat = Chat(title="regen-confirm", effort="low")
            db.add(chat)
            await db.flush()
            ids = []
            for role, content in (("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2")):
                m = Message(chat_id=chat.id, role=role, content=content, status="done")
                db.add(m)
                await db.flush()
                ids.append(m.id)
            await db.commit()
            return chat.id, ids[1], len(ids)

    chat_id, first_reply, total = asyncio.run(seed())
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/chats/{chat_id}/messages/{first_reply}/regenerate", json={}, headers=h)
    assert r.status_code == 409 and "confirm" in r.json()["detail"]
    msgs = auth_client.get(f"/api/chats/{chat_id}/messages", headers=h).json()
    assert len(msgs.get("items", msgs)) == total  # nothing was removed
