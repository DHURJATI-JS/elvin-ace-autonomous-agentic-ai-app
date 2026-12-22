"""Chat details: the exact requests plus a summary whose depth ``context`` (1-10) chooses - low, middle, high, the
cache, no model (503 with the requests), truncation, and the scope (only this chat)."""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import drain_jobs
from tests.ext_api_support import BASE, fresh_limits, make_key, no_model, rows, set_policy  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fresh_limits")


def fill(chat_id: int, turns: list[tuple[str, str]], *, via: str = "api") -> None:
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.services.chat_service import add_message

    async def go() -> None:
        async with get_sessionmaker()() as db:
            chat = await db.get(Chat, chat_id)
            for asked, answered in turns:
                msg = await add_message(db, chat, "user", asked, meta={"via": via} if via else {})
                await add_message(db, chat, "assistant", answered, meta={"reply_to": msg.id})
            await db.commit()

    asyncio.run(go())


@pytest.fixture
def summary(fake_llm):
    fake_llm.json_reply = {"topic": "Delivery of order 17", "summary": "The client asked when order 17 arrives.",
                           "open_points": ["The new delivery date"]}
    return fake_llm


def get(client, auth, chat_id, **params):
    return client.get(f"{BASE}/chats/{chat_id}/details", params=params, headers=auth)


TURNS = [(f"Request number {n}, exactly “as written” \n with  spacing", f"Answer {n}") for n in range(1, 9)]


def test_low_context_is_the_latest_request_only(client, summary):
    auth, _, chat_id = make_key()
    fill(chat_id, TURNS)
    body = get(client, auth, chat_id, context=1).json()
    assert body["context"] == 1 and [r["text"] for r in body["requests"]] == [TURNS[-1][0]]  # character for character
    assert body["latest_prompt"]["text"] == TURNS[-1][0] and body["latest_prompt"]["author"] == "client"
    assert body["topic"] == "Delivery of order 17" and body["open_points"] == ["The new delivery date"]
    assert body["covers"]["messages"] == 2 and body["covers"]["of"] == 16 and body["truncated"] is False
    prompt = summary.calls[-1][-1]["content"]
    assert "LATEST request only" in prompt and "Request number 8" in prompt and "Request number 7" not in prompt


def test_default_and_middle_context(client, summary):
    auth, _, chat_id = make_key()
    fill(chat_id, TURNS)
    body = get(client, auth, chat_id).json()
    assert body["context"] == 3 and [r["text"] for r in body["requests"]] == [t[0] for t in TURNS[3:]]
    assert body["requests"][0]["message_id"] < body["requests"][-1]["message_id"] and body["requests"][0]["at"]
    assert "short overview of these recent messages" in summary.calls[-1][-1]["content"]


def test_high_context_covers_the_whole_chat_in_parts(client, summary):
    from app.services import chat_details

    auth, _, chat_id = make_key()
    fill(chat_id, [(f"Question {n} " + "x" * 700, f"Answer {n} " + "y" * 800) for n in range(60)])
    summary.reply = "- notes of this part"
    body = get(client, auth, chat_id, context=10).json()
    assert body["covers"] == {**body["covers"], "messages": 120, "of": 120} and len(body["requests"]) == 60
    parts = [c for c in summary.calls if "You take notes of one part" in c[0]["content"]]
    assert 2 <= len(parts) <= chat_details.PARTS[10]
    assert "Question 0" in parts[0][-1]["content"]  # the goals at the start are never left out
    assert "detailed summary of the whole chat" in summary.calls[-1][-1]["content"]
    assert body["truncated"] is True  # 120 long messages do not fit into five parts: said so


def test_the_latest_prompt_survives_long_answers_and_pending_ones(client, summary):
    auth, _, chat_id = make_key()
    fill(chat_id, TURNS[:1])
    client.post(f"{BASE}/messages", json={"text": "And when exactly?"}, headers=auth)
    body = get(client, auth, chat_id, context=2).json()
    assert body["latest_prompt"]["text"] == "And when exactly?"
    assert "(the answer is still being written)" in summary.calls[-1][-1]["content"]


def test_cached_until_the_chat_changes(client, summary):
    auth, _, chat_id = make_key()
    fill(chat_id, TURNS[:2])
    first = get(client, auth, chat_id, context=4).json()
    calls = len(summary.calls)
    again = get(client, auth, chat_id, context=4).json()
    assert first["cached"] is False and again["cached"] is True and len(summary.calls) == calls
    assert again["summary"] == first["summary"]
    get(client, auth, chat_id, context=5)
    assert len(summary.calls) == calls + 1  # another level is another summary
    fill(chat_id, [("One more thing", "Sure")])
    assert get(client, auth, chat_id, context=4).json()["cached"] is False


def test_without_a_model_the_exact_requests_still_come(client, monkeypatch):
    from app.models.api_models import ApiChatDetails

    auth, _, chat_id = make_key()
    fill(chat_id, TURNS[:3])
    no_model(monkeypatch)
    response = get(client, auth, chat_id, context=3)
    assert response.status_code == 503
    problem = response.json()["error"]
    assert problem["code"] == "ai_unavailable" and response.headers["retry-after"] == "30"
    assert [r["text"] for r in problem["details"]["requests"]] == [t[0] for t in TURNS[:3]]
    assert problem["details"]["latest_prompt"]["text"] == TURNS[2][0] and problem["details"]["summary"] is None
    assert not rows(ApiChatDetails, ApiChatDetails.chat_id == chat_id)  # a failure is never cached


def test_only_this_chat_and_only_this_key(client, summary):
    from app.services import memory

    auth, key_id, chat_id = make_key()
    _, _, theirs = make_key("Other app")
    fill(theirs, [("A secret of the other app", "ok")])
    asyncio.run(memory.remember("fact", "Fact: the owner lives in Reykjavik", dedupe=False))
    fill(chat_id, TURNS[:1], via="")
    body = get(client, auth, chat_id, context=10).json()
    assert body["requests"][0]["author"] == "admin"
    sent = str(summary.calls)
    assert "Reykjavik" not in sent and "secret of the other app" not in sent
    assert get(client, auth, theirs).status_code == 404 and get(client, auth, chat_id, context=11).status_code == 422
    set_policy(key_id, bound=True, bound_chat_id=chat_id)
    assert get(client, auth, theirs).json()["chat_id"] == chat_id  # bound: the argument is ignored
    set_policy(key_id, receive_types=["images"])
    assert get(client, auth, chat_id).json()["error"]["code"] == "type_not_permitted"


def test_an_empty_chat_needs_no_model(client, monkeypatch):
    no_model(monkeypatch)
    auth, _, chat_id = make_key()
    body = get(client, auth, chat_id)
    assert body.status_code == 200 and body.json()["requests"] == []
    assert "Nothing has been asked" in body.json()["summary"]
    drain_jobs()
