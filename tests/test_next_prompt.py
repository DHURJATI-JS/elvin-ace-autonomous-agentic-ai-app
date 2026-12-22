"""Ahead-of-time prompt suggestions, like the grey text in Claude Code's input (the user's request): the likely next
message is predicted once for the open chat's latest reply, only when the PC is not busy, and never over the reply's
own offer, an approval or a question."""

from __future__ import annotations

import pytest

from app.services.next_prompt import clean_prediction
from tests.conftest import drain_jobs


@pytest.mark.parametrize(("raw", "kept"), [
    ("run the 6 hour training once the agents finish", "run the 6 hour training once the agents finish"),
    ('"Can you add a chart for March too?"', "Can you add a chart for March too?"),
    ("NONE", None),
    ("I can help you with that!", None),  # the assistant's voice
    ("Tell [name] about it", None),  # blanks
    ("what is the capital of australia", None),  # repeats the last question
])
def test_only_usable_predictions_are_kept(raw, kept):
    assert clean_prediction(raw, "What is the capital of Australia?") == kept


def _chat_with_reply(client, fake_llm, text="What is the capital of Australia?"):
    from tests.test_planner_flow import new_chat, send

    fake_llm.reply = "Canberra is the capital of Australia."
    cid = new_chat(client)
    send(client, cid, text)
    drain_jobs()
    msg = client.get(f"/api/chats/{cid}/messages", params={"limit": 5}).json()["items"][-1]
    return cid, msg


def _post(client, cid, mid):
    from tests.conftest import api_headers

    return client.post(f"/api/chats/{cid}/messages/{mid}/next-prompt", json={}, headers=api_headers(client))


def test_the_open_chat_gets_one_cached_prediction(auth_client, fake_llm):
    cid, msg = _chat_with_reply(auth_client, fake_llm)
    fake_llm.reply = "How many people live there?"
    before = len(fake_llm.calls)
    assert _post(auth_client, cid, msg["id"]).json() == {"suggestion": "How many people live there?"}
    assert _post(auth_client, cid, msg["id"]).json() == {"suggestion": "How many people live there?"}
    assert len(fake_llm.calls) == before + 1  # kept on the message
    assert "next message the user will type" in fake_llm.calls[-1][0]["content"]


def test_no_prediction_while_the_pc_is_busy(auth_client, fake_llm, monkeypatch):
    from app.services import next_prompt

    cid, msg = _chat_with_reply(auth_client, fake_llm)
    monkeypatch.setattr(next_prompt, "_busy", lambda: True)
    fake_llm.reply = "How many people live there?"
    assert _post(auth_client, cid, msg["id"]).json() == {"suggestion": None}


def test_another_chats_message_is_refused(auth_client, fake_llm):
    cid, msg = _chat_with_reply(auth_client, fake_llm)
    assert _post(auth_client, cid + 999, msg["id"]).status_code == 404
