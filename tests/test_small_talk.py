"""Small talk is answered like a friend would, and a plain answer names no page that nobody read.

"Hi! How are you today?" was answered with the to-do list, with what the app can do or with "you mentioned feeling a bit
tense", seven times out of seven, and an answer about the Mona Lisa came with an invented address (training,
2026-12-20)."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import pytest

from app.services.chat_service import is_small_talk
from app.services.planner import only_known_links
from tests.conftest import drain_jobs, run_db
from tests.test_planner_flow import assistants, new_chat, send
from tests.test_security_gates import llm  # noqa: F401


@pytest.mark.parametrize("text", [
    "Hi! How are you today?", "Good morning!", "hey elvin", "thanks a lot elvin", "ok thanks", "bye, see you tomorrow",
    "how's it going?", "What's up?", "hello there, nice to meet you", "I'm back", "Hola", "you're the best"])
def test_greetings_thanks_and_goodbyes_are_small_talk(text):
    assert is_small_talk(text)


@pytest.mark.parametrize("text", [
    "hi, remind me tomorrow to call mum", "thanks, why is the sky blue?", "Good morning! Any advice for a calm day?",
    "how are you able to do this?", "what's up with my PC?", "yes", "ok", "no", "hey elvin open youtube", "",
    "thanks for adding the note, now delete it", "morning routine ideas"])
def test_a_request_or_an_answer_is_not(text):
    assert not is_small_talk(text)


def test_a_greeting_sees_no_todos_moods_or_abilities(auth_client, llm, fake_llm):
    from datetime import UTC, datetime, timedelta

    from app.models.productivity import Todo

    async def background(db):
        db.add(Todo(title="verify the boiler", due_at=datetime.now(UTC) - timedelta(days=3), priority=2))
        await db.commit()

    run_db(auth_client, background)
    earlier = new_chat(auth_client)
    for text in ("I feel so tense and anxious today", "From now on, always address me as Captain."):
        send(auth_client, earlier, text)
        drain_jobs()
    fake_llm.reply = "Good morning, Captain! I'm doing great."
    cid = new_chat(auth_client)
    fake_llm.calls.clear()
    send(auth_client, cid, "Hi! How are you today?")
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    assert reply["content"].startswith("Good morning, Captain") and not reply["meta"].get("tools")
    prompt = next(str(c[0]["content"]) for c in fake_llm.calls if "small talk" in str(c[0]["content"]))
    assert "Captain" in prompt  # how the user wants to be spoken to is kept
    for private in ("boiler", "tense", "anxious", "FLUX", "Recent conversations"):
        assert private not in prompt, private
    assert not any("planner of Elvin Ace" in str(c[0]["content"]) for c in fake_llm.calls)


MESSAGES = [{"role": "system", "content": "Docs: https://known.example.com/a"},
            {"role": "user", "content": [{"type": "text", "text": "Who painted it? https://mine.example.com/b"}]}]


@pytest.mark.parametrize(("answer", "shown"), [
    ("Leonardo painted it. [https://www.example.net/mona-lisa.jsp]", "Leonardo painted it."),
    ("He was born in 1452 [1].\n\n[1] https://www.example.net/biography.jsp", "He was born in 1452."),
    ("It is on [MDN](https://docs.example.net/x) (source: https://docs.example.net/y).", "It is on MDN."),
    ("See https://known.example.com/a and https://mine.example.com/b.", "See https://known.example.com/a and "
                                                                        "https://mine.example.com/b."),
    ("Run `curl https://api.example.net/v1`.", "Run `curl https://api.example.net/v1`."),
    ("Nothing to change.", "Nothing to change.")])
def test_a_plain_answer_names_no_page_that_nobody_read(answer, shown):
    assert only_known_links(answer, MESSAGES, "Who painted it?") == shown


def test_sources_that_nothing_read_are_dropped_also_when_asked_for():
    """"... and give your sources" answered without a search: three made-up pages (training, 2026-12-23)."""
    asked = "Search the web for the population of Portugal and give your sources."
    answer = ("Portugal has about 10.3 million people [1, 2].\n\n**Sources:**\n*   [1] [https://www.example.net/pt]"
              "(https://www.example.net/pt)\n*   [2] https://www.example.org/pt-pop")
    assert only_known_links(answer, MESSAGES, asked) == "Portugal has about 10.3 million people."
    code = "```\n*\n- \n```\n[1] https://www.example.net/x"  # code keeps its lines
    assert only_known_links(code, MESSAGES, "how do I run it?") == "```\n*\n- \n```"


def test_an_address_the_user_asks_for_stays():
    answer = "It is https://www.example.org/."
    assert only_known_links(answer, MESSAGES, "what is the website of the museum?") == answer


def test_an_invented_source_is_gone_in_the_chat(auth_client, llm, fake_llm):
    fake_llm.reply = "Leonardo da Vinci painted the Mona Lisa. [https://www.example.net/mona-lisa.jsp]"
    cid = new_chat(auth_client)
    send(auth_client, cid, "Who painted the Mona Lisa?")
    drain_jobs()
    assert assistants(auth_client, cid)[-1]["content"] == "Leonardo da Vinci painted the Mona Lisa."
