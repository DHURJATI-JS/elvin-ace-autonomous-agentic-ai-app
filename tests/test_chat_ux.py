"""Chat page fixes: relative drag-reorder (unloaded chats keep their order), a reply never sees later messages,
timestamps with an offset, approval cards with their current status, retry of a failed reply, the streamed text for a
device joining mid-answer (server + the JS merge), and the phone drawer / project filter markup."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.conftest import api_headers, drain_jobs

ROOT = Path(__file__).resolve().parents[1]


def new_chat(client, **body) -> int:
    return client.post("/api/chats", json={"title": "ux", **body}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str, **extra):
    return client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "effort": "low", **extra},
                       headers=api_headers(client))


def messages(client, chat_id: int) -> list[dict]:
    return client.get(f"/api/chats/{chat_id}/messages", headers=api_headers(client)).json()["items"]


def db_run(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


# ------------------------------------------------------------------------------------------- reorder (UX M6)
def test_drag_reorder_is_relative_and_keeps_unloaded_chats_in_order(auth_client):
    h = api_headers(auth_client)
    project = auth_client.post("/api/projects", json={"name": f"Order {uuid.uuid4().hex[:6]}"}, headers=h).json()
    for _ in range(8):
        new_chat(auth_client, project_id=project["id"])

    def order() -> list[int]:
        page = auth_client.get(f"/api/chats?project_id={project['id']}&limit=100", headers=h).json()
        return [c["id"] for c in page["items"]]

    before = order()
    assert len(before) == 8
    # the list showed 3 chats; the 3rd is dropped on the 1st: only that chat moves
    r = auth_client.post("/api/chats/reorder", json={"id": before[2], "before_id": before[0]}, headers=h)
    assert r.status_code == 200, r.text
    moved = order()
    assert moved == [before[2], before[0], before[1], *before[3:]]
    r = auth_client.post("/api/chats/reorder", json={"id": moved[0], "after_id": moved[-1]}, headers=h)
    assert order() == [*moved[1:], moved[0]]
    # older clients send only the loaded chats: those swap places, the unloaded ones stay where they were
    current = order()
    auth_client.post("/api/chats/reorder", json={"ids": [current[1], current[0]]}, headers=h)
    assert order() == [current[1], current[0], *current[2:]]
    assert auth_client.post("/api/chats/reorder", json={"id": current[0]}, headers=h).status_code == 422
    assert auth_client.post("/api/chats/reorder", json={"id": 99_999_999, "before_id": current[0]},
                            headers=h).status_code == 404


# ------------------------------------------------------------------------------------------- context (UX M7)
def test_a_reply_never_sees_messages_sent_after_its_question(auth_client, fake_llm):
    drain_jobs()
    cid = new_chat(auth_client)
    assert send(auth_client, cid, "first question: how do apples grow?").status_code == 200
    assert send(auth_client, cid, "second question: and bananas?").status_code == 200  # sent before reply 1 ran
    fake_llm.reply = "They grow on trees."
    drain_jobs()
    first = [call for call in fake_llm.calls if call[-1].get("content") == "first question: how do apples grow?"]
    assert first, "the first turn did not reach the model"
    assert "bananas" not in json.dumps(first[0])
    second = [call for call in fake_llm.calls if call[-1].get("content") == "second question: and bananas?"]
    assert second and "apples" in json.dumps(second[0])  # the later turn does see the earlier question


# ------------------------------------------------------------------------------------------- timestamps
def test_timestamps_carry_their_utc_offset(auth_client, fake_llm):
    cid = new_chat(auth_client)
    send(auth_client, cid, f"time check {uuid.uuid4().hex[:6]}")
    chat = auth_client.get(f"/api/chats/{cid}", headers=api_headers(auth_client)).json()
    assert chat["created_at"].endswith("+00:00") and chat["last_message_at"].endswith("+00:00")
    assert all(m["created_at"].endswith("+00:00") for m in messages(auth_client, cid))
    listed = auth_client.get("/api/chats?limit=5", headers=api_headers(auth_client)).json()["items"]
    assert all(c["created_at"].endswith("+00:00") for c in listed)
    drain_jobs()


# ------------------------------------------------------------------------------------------- approval cards (UX M9)
def test_approval_cards_show_the_current_status(auth_client):
    from app.models.chat import Chat, Message
    from app.services.approvals import create_approval

    cid = new_chat(auth_client)
    appr = asyncio.run(create_approval("test.ux", "Send the report", "x", chat_id=cid))

    async def add_card(db):
        chat = await db.get(Chat, cid)
        db.add(Message(chat_id=chat.id, role="assistant", content="Waiting for you.", status="done",
                       meta={"cards": [{"type": "approval", "approval_id": appr.id, "status": "pending",
                                        "title": "Send the report"}]}))
        await db.commit()

    db_run(add_card)
    card = messages(auth_client, cid)[-1]["meta"]["cards"][0]
    assert card["status"] == "pending"
    r = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": False}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "declined"
    card = messages(auth_client, cid)[-1]["meta"]["cards"][0]
    assert card["status"] == "declined"  # read from the approval, not from the stale message copy


# ------------------------------------------------------------------------------------------- retry (item 10)
def test_retry_sends_the_same_question_with_its_attachments(auth_client, fake_llm):
    from app.models.chat import Message
    from tests.test_chat_pictures import data_url, picture

    drain_jobs()
    cid = new_chat(auth_client)
    question = f"summarise this picture {uuid.uuid4().hex[:6]}"
    r = send(auth_client, cid, question, images=[data_url(picture(color=(7, 77, 177)))])
    first_user, failed = r.json()["user_message"], r.json()["assistant_message"]
    drain_jobs()

    async def fail(db):
        msg = await db.get(Message, failed["id"])
        msg.status, msg.meta = "error", {**(msg.meta or {}), "error": "The reply failed (test) - try again."}
        await db.commit()

    db_run(fail)
    shown = next(m for m in messages(auth_client, cid) if m["id"] == failed["id"])
    assert shown["status"] == "error" and shown["meta"]["error"].startswith("The reply failed")
    assert shown["meta"]["reply_to"] == first_user["id"]
    again = send(auth_client, cid, "(retry)", retry_of=failed["id"])  # at once: no duplicate refusal
    assert again.status_code == 200, again.text
    user = again.json()["user_message"]
    assert user["content"] == question and user["meta"]["retry_of"] == failed["id"]
    assert user["meta"]["image_file_ids"] == first_user["meta"]["image_file_ids"]
    drain_jobs()
    done = again.json()["assistant_message"]["id"]
    assert send(auth_client, cid, "(retry)", retry_of=done).status_code == 409  # only failed/stopped replies
    other = new_chat(auth_client)
    assert send(auth_client, other, "(retry)", retry_of=failed["id"]).status_code == 409
    drain_jobs()


# ------------------------------------------------------------------------------------------- joining mid-stream
def test_messages_api_returns_the_text_streamed_so_far(auth_client, monkeypatch):
    from app.models.chat import Message
    from app.services import queue

    cid = new_chat(auth_client)

    async def add(db):
        msg = Message(chat_id=cid, role="assistant", content="Hello wor", status="streaming", job_id="job-live-1")
        other = Message(chat_id=cid, role="assistant", content="Different", status="streaming", job_id="job-live-2")
        db.add_all([msg, other])
        await db.commit()

    db_run(add)
    live = {"job-live-1": "Hello world, this is the live text", "job-live-2": "Not a continuation"}
    monkeypatch.setattr(queue, "streamed_text", lambda job_id: live.get(job_id, ""))
    items = {m["job_id"]: m for m in messages(auth_client, cid)}
    assert items["job-live-1"]["content"] == "Hello world, this is the live text"
    assert items["job-live-2"]["content"] == "Different"  # never replaced by text that does not continue it


NODE = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"


@pytest.mark.skipif(not (NODE.exists() or shutil.which("node")), reason="no node runtime")
def test_js_merge_of_saved_text_and_deltas(tmp_path):
    node = str(NODE) if NODE.exists() else shutil.which("node")
    module = (ROOT / "app" / "static" / "js" / "pages" / "chat_stream.js").as_uri()
    script = tmp_path / "merge_test.mjs"
    script.write_text(f"""
import {{ mergeStream, skipKnown }} from {json.dumps(module)};
const full = "Hello there! This is a fairly long streamed reply that keeps going and going for a while.";
const out = {{
  ends_inside: mergeStream(full.slice(0, 40), full.slice(30)),
  ahead: mergeStream(full.slice(0, 70), full.slice(30, 50)),
  gap: mergeStream(full.slice(0, 20), full.slice(30)),
  empty_saved: mergeStream("", "Hello"),
  nothing_live: mergeStream("Hello", ""),
  skip: skipKnown("abcdef", 4),
}};
console.log(JSON.stringify(out));
""", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60,  # noqa: S603
                          check=True)
    out = json.loads(done.stdout)
    full = "Hello there! This is a fairly long streamed reply that keeps going and going for a while."
    assert out["ends_inside"] == {"text": full, "skip": 0}  # saved + the rest of the deltas, nothing twice
    assert out["ahead"] == {"text": full[:70], "skip": 20}  # the saved copy is ahead: skip what it holds
    assert out["gap"] is None and out["empty_saved"] is None  # no overlap yet: ask the server again
    assert out["nothing_live"] == {"text": "Hello", "skip": 0}
    assert out["skip"] == ["ef", 0]


# ------------------------------------------------------------------------------------------- page markup (UX M2/M5)
def test_chat_page_has_the_phone_drawer_and_the_project_filter(auth_client):
    page = auth_client.get("/chat?project=1", headers={"accept": "text/html"})
    assert page.status_code == 200
    html = page.text
    for marker in ('id="chat-drawer-btn"', 'aria-controls="chat-sidebar"', 'id="phone-new-chat"',
                   'id="chat-drawer-scrim"', 'id="chat-drawer-close"', 'id="chat-filter"',
                   'data-folder-files="', 'data-max-pictures="'):
        assert marker in html, marker
