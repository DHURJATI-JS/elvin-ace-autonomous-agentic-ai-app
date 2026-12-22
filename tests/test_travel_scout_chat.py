"""The travel-scout skill in a chat: the message runs its steps, the comparison and its rules reach the answer, and the
pages become the sources of the reply. The comparison itself is replaced, so no page is opened (it has its own tests in
tests/test_travel_scout.py).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.skills.tools import TOOLS
from tests.conftest import drain_jobs
from tests.test_planner_flow import assistants, new_chat, plan, send
from tests.test_skills_support import copy_builtin, run, skills_dir  # noqa: F401 - fixture

TABLE = ["| Operator | Departs | Price | Source |", "|---|---|---|---|",
         "| Nordbahn | 08:20 | ≈ EUR 31.00 (CZK 780.00) | rail.example |"]
READY = {"ok": True, "table": TABLE, "checked": "Sunday 20 December 2026, 14:05", "notes": ["≈ was converted to EUR."],
         "skipped": ["fares.example: blocks automated browsers, so I left it alone"], "currency": "EUR",
         "summary": "1 of 1 offers from 1 sites", "offers": [],
         "pages": [{"url": "https://rail.example/berlin-prague", "title": "Berlin to Prague", "read": True,
                    "text": "Nordbahn 08:20 CZK 780"}]}


@pytest.fixture
def compared(monkeypatch, skills_dir) -> list[dict[str, Any]]:  # noqa: F811
    from app.skills import loader

    asked: list[dict[str, Any]] = []

    async def compare(ctx, **args: Any) -> dict[str, Any]:
        asked.append(args)
        return READY

    monkeypatch.setitem(TOOLS, "web.compare", replace(TOOLS["web.compare"], fn=compare))
    copy_builtin(skills_dir, "travel-scout")
    run(loader.startup_sync())
    return asked


@pytest.mark.parametrize("planned", [True, False])
def test_a_question_about_fares_is_answered_from_the_comparison(auth_client, fake_llm, compared, planned):
    """With the model's plan, and with the skill's own phrases when the plan cannot be used."""
    if planned:
        fake_llm.json_reply = plan(mode="skill", skill="travel-scout", inputs={
            "kind": "transport", "mode": "train", "from": "Berlin", "to": "Prague", "date": "tomorrow"})
    fake_llm.reply = "Nordbahn is the cheapest [1].\n\n" + "\n".join(TABLE)
    chat = new_chat(auth_client)
    send(auth_client, chat, "how much is the train from Berlin to Prague tomorrow?")
    drain_jobs()

    assert len(compared) == 1, "one comparison, not one for each kind of thing"
    assert compared[0]["about"].startswith("train from Berlin to Prague ") and compared[0]["sort"] == "price"
    assert all("Berlin" in q and "Prague" in q for q in compared[0]["searches"])
    reply = assistants(auth_client, chat)[-1]
    ran = {s["id"]: s["status"] for s in reply["meta"]["plan"]["steps"]}
    assert ran == {"ask": "ok", "here": "ok", "fares": "ok", **dict.fromkeys(("food", "stays", "trip"), "skipped")}
    assert not reply["meta"].get("cards"), "reading asks for no approval"
    system = next(m["content"] for call in fake_llm.calls for m in call if "## Work done" in str(m["content"]))
    assert all(line in system for line in TABLE), "the model gets the whole table"
    assert "copy the lines of `table` exactly" in system and "blocks automated browsers" in system
    assert [s["url"] for s in reply["meta"]["sources"]] == ["https://rail.example/berlin-prague"]


def test_a_whole_itinerary_goes_to_the_trip_planner(auth_client, fake_llm, compared, monkeypatch):
    trips: list[dict[str, Any]] = []

    async def trip(ctx, **args: Any) -> dict[str, Any]:
        trips.append(args)
        return {"ok": True, "url": "/planner/1", "title": "Prague"}

    monkeypatch.setitem(TOOLS, "planner.trip", replace(TOOLS["planner.trip"], fn=trip))
    fake_llm.json_reply = plan(mode="skill", skill="travel-scout", inputs={
        "kind": "transport", "from": "Berlin", "to": "Prague"})
    chat = new_chat(auth_client)
    send(auth_client, chat, "find trains from Berlin to Prague and plan a 4 day trip there")
    drain_jobs()
    assert len(compared) == 1 and trips == [{"destination": "Prague", "days": 4}]


def test_stories_about_trains_are_not_travel_requests():
    from app.services.planner import detect_intents

    for text in ("write a story about a train", "train my dog to sit", "what is a bus error?", "why do planes fly?",
                 "how do I train a model from scratch to production?", "remind me to book a hotel tomorrow",
                 "plan a 3 day trip to Lisbon", "the restaurant was lovely, thanks"):
        assert "places_and_fares" not in detect_intents(text).intents, text
