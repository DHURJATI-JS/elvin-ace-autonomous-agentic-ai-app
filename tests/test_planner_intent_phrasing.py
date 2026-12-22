"""Phrasings found in the post-restart smoke run: two-step requests must plan (not fall back to plain chat), while
questions and chit-chat stay plain chat; ambiguous imperatives get the model's opinion (one bounded call)."""

from __future__ import annotations

import pytest

from app.services import planner


@pytest.mark.parametrize("text", [
    "Read https://example.com and email its text to test@example.com",
    "email the summary to sam@example.com",
    "please email that to my boss",
    "read the page at https://example.org and tell me the main points",
])
def test_two_step_requests_are_actionable(text):
    assert planner.detect_intents(text).actionable


@pytest.mark.parametrize("text", ["did the email from John get forwarded to Sam?", "how was your day?",
                                  "I'm feeling a bit tired today"])
def test_questions_and_chit_chat_stay_plain_chat(text):
    intent = planner.detect_intents(text)
    assert not intent.actionable and not planner.needs_intent_fallback(text, intent)


@pytest.mark.parametrize("text", ["read the article and summarize it", "fix up my resume",
                                  "show me what a dragon looks like"])
def test_ambiguous_imperatives_ask_the_model(text):
    intent = planner.detect_intents(text)
    assert not intent.actionable and planner.needs_intent_fallback(text, intent)


@pytest.mark.parametrize("text", ["draw me a cat", "paint a sunset over the sea", "can you draw a dragon for me"])
def test_draw_and_paint_requests_make_pictures(text):
    intent = planner.detect_intents(text)
    assert intent.actionable and "image_gen" in intent.intents


@pytest.mark.parametrize("text", ["how do I draw a straight line?", "draw a conclusion from this data",
                                  "how to paint a wall"])
def test_drawing_idioms_and_how_to_questions_are_not_picture_requests(text):
    assert "image_gen" not in planner.detect_intents(text).intents


def test_compose_a_lullaby_makes_music():
    intent = planner.detect_intents("compose a lullaby for my baby")
    assert intent.actionable and "music_gen" in intent.intents


def test_shorthand_step_references_become_canonical_so_taint_tracking_sees_them():
    args = {"draft_id": "{{s2.draft_id}}", "note": "from {{ s1.result.text | truncate(50) }}",
            "keep": "{{input.topic}} {{steps.s1.ok}} {{context.today}} {{unknown.x}} {{s2}}"}
    out = planner.canonical_step_refs(args, {"s1", "s2"})
    assert out["draft_id"] == "{{steps.s2.draft_id}}"
    assert out["note"] == "from {{steps.s1.result.text | truncate(50)}}"
    assert out["keep"] == args["keep"]  # canonical, unknown and bare references are left alone
    refs = planner.PlanRun._step_refs(out)
    assert {sid for sid, _ in refs} == {"s1", "s2"}


@pytest.mark.parametrize(("text", "intents", "actionable"), [
    # AI soak test findings
    ("Add a contact named Riley with the phone number 555-0142", ["contacts"], True),  # was: device.list
    ("What's the current price of Apple stock?", ["market"], True),  # was: an invented price, no tool
    ("What is Apple trading at?", ["market"], True),  # a live quote: looked up, never guessed
    ("Open YouTube on my phone", ["device"], True),
])
def test_soak_findings_route_to_the_right_tools(text, intents, actionable):
    from app.services.planner import detect_intents

    found = detect_intents(text)
    assert [i for i in found.intents if i in ("contacts", "market", "device", "price")] == intents
    assert found.actionable is actionable


def test_a_question_about_a_list_never_gets_the_add_tools():
    """"What's on my to-do list?" ran todo.add and created a to-do titled "What's on my to-do list?"."""
    from types import SimpleNamespace

    from app.services import planner

    def tools_for(text: str) -> list[str]:
        run = SimpleNamespace(user_text=text, intent=planner.detect_intents(text), candidates=[])
        return planner.PlanRun.candidate_tools(run)

    listing = tools_for("What's on my to-do list?")
    assert "todo.add" not in listing and "todo.list" in listing
    assert "notes.add" not in tools_for("Show my notes")
    assert "todo.add" in tools_for("Add a to-do: water the ferns")
    assert "todo.add" in tools_for("What's on my to-do list? Also add buy milk")
