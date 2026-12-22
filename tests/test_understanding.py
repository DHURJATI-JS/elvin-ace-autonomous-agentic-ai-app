"""The AI reads messy prompts and knows the time, place and currency (the user's requests): typos are fixed only to
recognise what is asked, and every prompt says the local time, the user's place and their price currency - but a
chat of an external API key only gets the time."""

from __future__ import annotations

import re
from types import SimpleNamespace

from tests.conftest import run_db


def test_typos_do_not_hide_what_is_asked():
    from app.services import text_fix
    from app.services.planner import detect_intents

    for typed, intent in (("remnd me tommorow to call mum", "reminder"), ("ad a todo: buy mlik", "todo")):
        assert intent in detect_intents(text_fix.correct(typed)).intents, typed


def test_the_prompt_knows_the_time_place_and_currency(auth_client, monkeypatch):
    from app.services import currency, location

    async def here(db=None):
        return {"label": "Testville, Iceland"}

    async def money(db=None):
        return {"code": "ISK"}

    monkeypatch.setattr(location, "get_location", here)
    monkeypatch.setattr(currency, "get_price_currency", money)
    text = run_db(auth_client, lambda db: location.here_and_now(None))
    assert re.match(r"Current local time: \w+ \d{1,2} \w+ \d{4}, \d\d:\d\d \(UTC[+-]\d\d:\d\d\)", text)
    assert "The user is in Testville, Iceland." in text and "Prices that you look up are given in ISK" in text
    assert "an amount in the user's words keeps its own currency" in text  # "$40 and 25% off" became "₹2,000"


def test_an_api_keys_chat_never_learns_where_the_user_is(auth_client, monkeypatch):
    from app.services import api_scope, location

    async def scope(chat_id):
        return SimpleNamespace(key_id=1)

    monkeypatch.setattr(api_scope, "scope_of", scope)
    text = run_db(auth_client, lambda db: location.here_and_now(7))
    assert "Current local time" in text and "The user is in" not in text and "Prices" not in text


def test_the_answer_prompt_carries_the_time(auth_client, fake_llm):
    from tests.conftest import drain_jobs
    from tests.test_planner_flow import new_chat, send

    cid = new_chat(auth_client)
    send(auth_client, cid, "Tell me a joke about cats")
    drain_jobs()
    assert any("Current local time:" in str(m.get("content")) for call in fake_llm.calls for m in call)
