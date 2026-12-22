"""The planner and tested procedures (recipes): a request a recipe fits gets device.run_recipe first plus a "Known
procedures" summary with the values found in it, a plan that put the user's instruction into the message is
repaired before anything is shown or approved, the approval card shows the exact message, the approved run gets
exactly that, and the offline rules plan the recipe too."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import json

import pytest

from tests.conftest import drain_jobs
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import _no_real_model_calls, approvals, decide, llm, plan_run, rec  # noqa: F401

REQUEST = "say hi to claude code on vs code on this pc"
RECIPE = "vscode-claude-code-send"


def test_the_recipe_is_offered_first_with_the_values_found_in_the_request():
    from app.services.planner import detect_intents

    intent = detect_intents(REQUEST)
    assert intent.actionable and {"recipe", "device", "claude_code"} <= intent.names
    run_ = plan_run(tuple(intent.intents))
    run_.user_text = REQUEST
    offered = run_.candidate_tools()
    assert offered[0] == "device.run_recipe" and "device.claude_code" in offered and len(offered) <= 22
    system = run_.plan_messages()[0]["content"]
    assert "Known procedures" in system and RECIPE in system
    assert 'Found in the request: {"message": "hi"}' in system and "never the whole request" in system


@pytest.mark.parametrize("text", ["open notepad on my pc", "what is the weather in paris today?",
                                  "play lofi on youtube"])
def test_unrelated_requests_get_no_recipe(text):
    from app.services.planner import detect_intents

    intent = detect_intents(text)
    run_ = plan_run(tuple(intent.intents))
    run_.user_text = text
    assert "device.run_recipe" not in run_.candidate_tools()
    assert "Known procedures" not in run_.plan_messages()[0]["content"]


def test_questions_about_claude_code_stay_plain_answers():
    from app.services.planner import detect_intents

    assert not detect_intents("what is claude code?").actionable


def test_a_plan_with_the_instruction_as_message_is_repaired_shown_and_run_with_hi(auth_client, llm, rec):
    rec.install("device.run_recipe", {"ok": True, "done": True, "message": "Done on PC: sent"})
    wrong = {"recipe": RECIPE, "inputs": {"message": "say hi to claude code"}, "device": "this device"}
    llm.plan = plan(step("s1", "device.run_recipe", wrong, "send it to claude code"))
    cid = new_chat(auth_client)
    send(auth_client, cid, REQUEST)
    drain_jobs()
    assert not rec.of("device.run_recipe")  # nothing ran before the approval
    card = assistants(auth_client, cid)[-1]["meta"]["cards"][0]
    appr = next(a for a in approvals(auth_client) if a["id"] == card["approval_id"])
    assert appr["kind"] == "planner.step" and appr["risk"] == "high"
    assert "exactly this message is sent: “hi”" in appr["summary"]
    assert json.loads(appr["preview"]["text"])["inputs"] == {"message": "hi"}
    assert decide(auth_client, appr["id"])["status"] == "approved"
    drain_jobs()
    assert rec.of("device.run_recipe") == [{**wrong, "inputs": {"message": "hi"}}]
    assert rec.contexts("device.run_recipe")[0]["approved"] is True


def test_offline_rules_plan_the_recipe(auth_client, llm, rec):
    from app.services.llm_router import LLMUnavailable

    rec.install("device.run_recipe", {"ok": True})
    llm.plan = LLMUnavailable("all providers down (test)")
    cid = new_chat(auth_client)
    send(auth_client, cid, REQUEST)
    drain_jobs()
    steps = assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"]
    assert [s["tool"] for s in steps] == ["device.run_recipe"]
    card = assistants(auth_client, cid)[-1]["meta"]["cards"][0]
    appr = next(a for a in approvals(auth_client) if a["id"] == card["approval_id"])
    assert json.loads(appr["preview"]["text"]) == {"recipe": RECIPE, "inputs": {"message": "hi"},
                                                   "device": "this device"}
    assert not rec.of("device.run_recipe")
