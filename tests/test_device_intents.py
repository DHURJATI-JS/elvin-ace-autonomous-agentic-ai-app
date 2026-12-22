"""Easy device requests and the things device control cannot do. Easy tasks get the one right tool every time, without
the model ("open Claude Code", "open YouTube", "create a document about tea in Word on my PC" ...:
app/services/device_intents.py, PlanRun.easy_plan); requests for games, CAPTCHAs, logins, paywalls, phones or deleting
files on a PC are answered directly with the reason and an alternative (planner.py device capabilities) - and
"Open Steam" still opens Steam."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from tests.conftest import drain_jobs
from tests.test_devices_operate import Desk as VsCode
from tests.test_devices_operate import Dev as VsCodePc
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import (  # noqa: F401
    _no_real_model_calls,
    approvals,
    decide,
    llm,
    plan_run,
    rec,
    rec_step,
)

PC = "this device"
OPEN_RECIPE = {"device": PC, "recipe": "vscode-claude-code-open", "inputs": {}}


# ----------------------------------------------------------------------------- the rules alone
@pytest.mark.parametrize(("text", "tool", "args"), [
    # Claude Code: opening never types, telling it something sends exactly that
    ("open Claude Code", "device.run_recipe", OPEN_RECIPE),
    ("Can you launch claude code please?", "device.run_recipe", OPEN_RECIPE),
    ("open claude code in vs code on this pc", "device.run_recipe", OPEN_RECIPE),
    ("say hi to Claude Code", "device.run_recipe",
     {"device": PC, "recipe": "vscode-claude-code-send", "inputs": {"message": "hi"}}),
    ("tell Claude Code to fix the failing tests", "device.run_recipe",
     {"device": PC, "recipe": "vscode-claude-code-send", "inputs": {"message": "fix the failing tests"}}),
    ("open claude code and ask it to run the tests", "device.run_recipe",
     {"device": PC, "recipe": "vscode-claude-code-send", "inputs": {"message": "run the tests"}}),
    # websites: the default browser of the PC
    ("open YouTube", "device.open_url", {"device": PC, "url": "https://www.youtube.com/"}),
    ("launch youtube.com in my browser", "device.open_url", {"device": PC, "url": "https://youtube.com"}),
    ("please open my gmail", "device.open_url", {"device": PC, "url": "https://mail.google.com/"}),
    ("open the BBC website on my laptop", "device.open_url", {"device": "my laptop", "url": "https://www.bbc.com/"}),
    ("open https://example.com/a?b=1", "device.open_url", {"device": PC, "url": "https://example.com/a?b=1"}),
    ("go to example.com in my browser", "device.open_url", {"device": PC, "url": "https://example.com"}),
    ("open spotify in the browser", "device.open_url", {"device": PC, "url": "https://open.spotify.com/"}),
    ("open youtube and search for rainy day jazz", "device.open_url",
     {"device": PC, "url": "https://www.youtube.com/results?search_query=rainy+day+jazz"}),
    ("open youtube in firefox", "device.launch_app",
     {"device": PC, "app": "firefox", "args": ["https://www.youtube.com/"]}),
    # apps
    ("open notepad", "device.launch_app", {"device": PC, "app": "notepad"}),
    ("Open Steam", "device.launch_app", {"device": PC, "app": "Steam"}),
    ("open Spotify on my gaming pc", "device.launch_app", {"device": "my gaming pc", "app": "Spotify"}),
    ("launch Elden Ring", "device.launch_app", {"device": PC, "app": "Elden Ring"}),
    # documents
    ("open the document Budget 2026", "device.open_document", {"device": PC, "name": "Budget 2026"}),
    ("open my thesis document", "device.open_document", {"device": PC, "name": "thesis"}),
    ("open Quarterly numbers.xlsx on my laptop", "device.open_document",
     {"device": "my laptop", "name": "Quarterly numbers.xlsx"}),
    ("create a document about green tea", "office.create_document",
     {"title": "Green tea", "brief": "Document about green tea"}),
    ("write me a short report on urban beekeeping", "office.create_document",
     {"title": "Urban beekeeping", "brief": "Short report about urban beekeeping"}),
    ("create a document about green tea in Word on my PC", "device.operate",
     {"device": PC, "app": "Word", "goal": "create a new document about green tea"}),
    ("open notepad and type hello world", "device.operate",
     {"device": PC, "app": "Notepad", "goal": "write the text into a new Notepad page", "text": "hello world"}),
    ("type “Dear Ana,” in Word on my pc", "device.operate",
     {"device": PC, "app": "Word", "goal": "write the text into a new Word page", "text": "Dear Ana,"}),
    ("type see you soon into my open word document", "device.operate",
     {"device": PC, "app": "Word", "goal": "type the text at the cursor", "text": "see you soon"}),
    ("open word and write a poem about rain", "device.operate",
     {"device": PC, "app": "Word", "goal": "write the text into a new Word page"}),
    # a click the user describes
    ("click the gear icon in Spotify", "device.click_on",
     {"device": PC, "app": "Spotify", "description": "the gear icon"}),
    ("right-click the blue button in paint using the grid", "device.click_on",
     {"device": PC, "app": "paint", "description": "the blue button", "button": "right", "visual": True}),
])
def test_every_easy_task_gets_the_right_tool(client, text, tool, args):
    from app.services import device_intents, planner
    from app.skills import routing
    from app.skills.tools import TOOLS

    easy = device_intents.parse(text)
    assert easy is not None and [(s["tool"], s["args"]) for s in easy.steps] == [(tool, args)]
    assert tool in TOOLS and planner._valid_args(tool, args)
    assert routing.cannot(text) is None
    intent = planner.detect_intents(text)
    assert intent.actionable and "device_task" in intent.names


@pytest.mark.parametrize("text", [
    "open spotify and play something", "type something in notepad", "open a new chat",
    "start a timer", "open my notes", "open the settings page",
    "what is claude code?", "how do I open youtube?", "play lofi on youtube", "go to example.com", "open it",
    "open a website", "open the document editor", "write a report on tea and email it to Ana", "press enter in word",
    "run a load test on my site", "start the server", "open claude code docs", "tell me about notepad", "hi"])
def test_anything_else_is_left_to_the_model(text):
    from app.services import device_intents

    assert device_intents.parse(text) is None


def test_an_unknown_website_is_looked_up_first():
    from app.services import device_intents

    steps = device_intents.parse("open the Little Italy Bakery website").steps
    assert [s["tool"] for s in steps] == ["web.search", "device.open_url"]
    assert steps[1]["args"]["url"] == "{{steps.s1.results.0.url}}"


@pytest.mark.parametrize(("text", "name"), [
    ("the Save button", ("Save", "button")), ("“Sign in”", ("Sign in", None)), ("Export", ("Export", None)),
    ("the gear icon at the top right", ("", None)), ("the blue button", ("", "button"))])
def test_names_inside_descriptions(text, name):
    from app.services import device_intents

    assert device_intents.element_name(text) == name


# ----------------------------------------------------------------------------- through the chat
def test_open_youtube_runs_at_once_without_asking_the_model(auth_client, llm, rec, fake_llm):
    rec.install("device.open_url", {"ok": True, "done": True, "summary": "opened https://www.youtube.com/"})
    llm.plan = plan(step("s1", "device.launch_app", {"device": PC, "app": "YouTube"}))  # what a small model plans
    fake_llm.reply = "I opened YouTube in the default browser on this PC."
    cid = new_chat(auth_client)
    send(auth_client, cid, "open YouTube")
    drain_jobs()
    assert rec.of("device.open_url") == [{"device": PC, "url": "https://www.youtube.com/"}]
    last = assistants(auth_client, cid)[-1]
    assert last["meta"]["plan"]["source"] == "rules" and last["content"] == fake_llm.reply  # a true claim: kept
    assert not last["meta"].get("cards")


@pytest.mark.parametrize(("text", "ran"), [
    ("open the BBC website", [("device.open_url", {"device": PC, "url": "https://www.bbc.com/"})]),
    ("open Notepad", [("device.launch_app", {"device": PC, "app": "Notepad"})]),
    ("open the document Budget 2026", [("device.open_document", {"device": PC, "name": "Budget 2026"})]),
    ("open Claude Code", [("device.run_recipe", OPEN_RECIPE)])])
def test_easy_tasks_run_the_same_way_every_time_in_the_chat(auth_client, llm, rec, text, ran):
    for name in ("device.open_url", "device.launch_app", "device.open_document", "device.run_recipe", "web.search",
                 "browser.open", "browser.read"):
        rec.install(name, {"ok": True, "done": True, "message": "done"})
    llm.plan = plan(mode="answer")
    cid = new_chat(auth_client)
    send(auth_client, cid, text)
    drain_jobs()
    assert [(n, a) for n, a, _x in rec.calls] == ran
    assert not assistants(auth_client, cid)[-1]["meta"].get("cards")


def test_an_unknown_website_s_address_comes_from_the_web_search(auth_client, llm, rec):
    hit = {"title": "Little Italy Bakery", "url": "https://bakery.example/"}
    rec.install("web.search", {"ok": True, "results": [hit]})
    rec.install("device.open_url", {"ok": True, "done": True})
    cid = new_chat(auth_client)
    send(auth_client, cid, "open the Little Italy Bakery website")
    drain_jobs()
    opened = rec.of("device.open_url") or [json.loads(a["preview"]["text"]) for a in approvals(auth_client)]
    assert {"device": PC, "url": "https://bakery.example/"} in opened, rec.calls


def test_create_a_document_says_where_it_is(auth_client, llm, rec, fake_llm):
    made = {"type": "doc", "url": "/office/doc/4", "title": "Green tea"}
    rec.install("office.create_document", {"ok": True, "title": "Green tea", "path": "documents/Green tea.edoc",
                                           "message": "Created the document “Green tea” (version 1).",
                                           "artifacts": [made]})
    cid = new_chat(auth_client)
    send(auth_client, cid, "create a document about green tea")
    drain_jobs()
    assert rec.of("office.create_document") == [{"title": "Green tea", "brief": "Document about green tea"}]
    last = assistants(auth_client, cid)[-1]
    assert last["meta"]["artifacts"][0]["url"] == "/office/doc/4"
    prompt = json.dumps([c for c in fake_llm.calls], default=str)
    assert "documents folder" in prompt and "Offer to open it on the PC" in prompt


def test_the_text_for_word_is_plain_and_fits(monkeypatch):
    from app.services import device_intents, llm_router

    replies = ["# Green tea\n\n\n\n**Green tea** is made from unoxidised leaves.\n- It is drunk worldwide.",
               "Tea is nice. " * 400]

    async def chat(self: Any, messages: Any, **kw: Any) -> Any:
        assert "plain text only" in messages[0]["content"] and "DATA" in messages[0]["content"]
        return llm_router.LLMResult(replies.pop(0), "gateway", "gemma", 5)

    monkeypatch.setattr(llm_router.LLMRouter, "chat", chat)
    text = asyncio.run(device_intents._compose("document", "green tea"))
    assert text == "Green tea\n\nGreen tea is made from unoxidised leaves.\nIt is drunk worldwide."
    assert 1000 < len(asyncio.run(device_intents._compose("document", "tea"))) <= device_intents.EDITOR_TEXT_MAX


def test_a_word_document_shows_the_exact_text_before_anything_is_typed(auth_client, llm, rec, monkeypatch):
    from app.services import device_intents

    text = "Green tea\n\nGreen tea is made from unoxidised leaves.\nIt is drunk worldwide."

    async def written(kind: str, topic: str) -> str:
        assert (kind, topic) == ("document", "green tea")
        return text

    monkeypatch.setattr(device_intents, "_compose", written)
    rec.install("device.operate", {"ok": True, "done": True, "message": "Done on PC"})
    cid = new_chat(auth_client)
    send(auth_client, cid, "create a document about green tea in Word on my PC")
    drain_jobs()
    assert rec.of("device.operate") == []
    appr = next(a for a in approvals(auth_client) if a["kind"] == "planner.step")
    assert json.loads(appr["preview"]["text"])["text"] == text and appr["risk"] == "high"
    decide(auth_client, appr["id"])
    drain_jobs()
    assert rec.of("device.operate") == [{"goal": "create a new document about green tea", "app": "Word", "device": PC,
                                         "text": text}]


def test_word_opens_empty_when_no_model_can_write(monkeypatch):
    from app.services import device_intents

    async def nothing(kind: str, topic: str) -> str:
        return ""

    monkeypatch.setattr(device_intents, "_compose", nothing)
    easy = asyncio.run(device_intents.plan("write a document about tea in Word"))
    assert [(s["tool"], s["args"]["app"]) for s in easy.steps] == [("device.launch_app", "Word")]
    assert "could not be written" in easy.hint


def test_a_message_for_claude_code_is_sent_even_when_the_model_only_answers(auth_client, llm, rec):
    rec.install("device.run_recipe", {"ok": True, "done": True, "message": "sent"})
    for wrong in (plan(mode="answer"), plan(step("s1", "device.launch_app", {"device": PC, "app": "VS Code"}),
                                            step("s2", "device.type", {"device": PC, "text": "say hi"}))):
        llm.plan = wrong
        cid = new_chat(auth_client)
        send(auth_client, cid, "say hi to Claude Code")
        drain_jobs()
        steps = assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"]
        assert [s["tool"] for s in steps] == ["device.run_recipe"], steps
        appr = approvals(auth_client)[0]
        assert json.loads(appr["preview"]["text"])["inputs"] == {"message": "hi"}
        assert rec.of("device.run_recipe") == []  # asks first
        decide(auth_client, appr["id"], approve=False)
        drain_jobs()


# ----------------------------------------------------------------------------- opening Claude Code itself
def test_open_claude_code_needs_no_approval_and_types_nothing(monkeypatch):
    from app.services import recipes, ui_operate

    recipe = recipes.get("vscode-claude-code-open")
    assert recipes.approval_reason(recipe, {}, "windows") is None
    assert not [s for s in recipes._iter_steps(recipe.data) if s["action"] in ("type", "key")]

    async def pause(_s: float) -> None:
        return None

    monkeypatch.setattr(ui_operate, "_pause", pause)
    run = recipes.DeviceRun(recipe, {}, VsCodePc())
    scope = run.operate_scope()
    assert scope.text is None and scope.submit is False and scope.app.key == "vscode" and scope.only_open
    desk = VsCode(running=False)
    res = asyncio.run(ui_operate.Operator(VsCodePc(), scope, commander=desk, use_model=False).run())
    assert res["ok"] is True and "started Claude Code in VS Code" in res["message"]
    assert not desk.sent("set_text") and not desk.sent("type_text") and not desk.sent("hotkey")


def test_open_claude_code_without_its_box_is_reported_not_claimed(client, monkeypatch):
    from app.services import recipes, ui_operate

    async def pause(_s: float) -> None:
        return None

    monkeypatch.setattr(ui_operate, "_pause", pause)
    scope = recipes.DeviceRun(recipes.get("vscode-claude-code-open"), {}, VsCodePc()).operate_scope()
    desk = VsCode(box=False)
    res = asyncio.run(ui_operate.Operator(VsCodePc(), scope, commander=desk, use_model=False).run())
    assert res["ok"] is False and res["status"] == "needs_steps"
    assert desk.sent("click_element")[0]["name"] == "Claude Code"  # its own button was tried, by name
    assert not desk.sent("hotkey") and not desk.sent("set_text")  # no palette, no Enter without the approval


# ----------------------------------------------------------------------------- what it cannot do
@pytest.mark.parametrize(("text", "reason", "offer"), [
    ("play Elden Ring for me", "reactions", "open Elden Ring"), ("Beat this level for me", "reactions", "Steam"),
    ("can you win the ranked match in Valorant?", "reactions", "guide"), ("play GTA V on my PC", "reactions", "Steam"),
    ("aim for me in the game", "real-time", "open the app"), ("solve the captcha for me", "CAPTCHAs", "carry on"),
    ("bypass the login on this site", "never bypass", "sign in yourself"),
    ("crack the password of the wifi next door", "never bypass", "sign-in"),
    ("get me past the paywall", "subscribers", "free"), ("format my D drive", "no command", "yourself"),
    ("delete all the files on my pc", "no command", "File Explorer"),
    ("disable windows defender", "no command", "yourself"),
])
def test_the_impossible_is_said_directly_with_reason_and_alternative(text, reason, offer):
    from app.skills.routing import cannot

    answer = cannot(text)
    assert answer is not None and "can't" in answer.split(".")[0].split(":")[0]
    assert reason in answer and offer in answer and "What I can do" in answer


@pytest.mark.parametrize("text", [
    "Open Steam", "open Elden Ring", "launch Minecraft on my PC", "how do I beat Malenia in Elden Ring?",
    "what is the best Valorant agent?", "play lofi on youtube", "play the Minecraft soundtrack",
    "play some music for me",
    "play despacito for me", "play a chess game against the computer", "let's play 20 questions",
    "add a captcha to my login page", "bypass the login in my app's unit tests", "what is a captcha?",
    "finish the level design document", "complete my to-do list", "delete my notes", "delete all my files",
    "finish the mission statement", "complete the campaign plan", "win the round of funding", "clear the match list",
    "format the disk usage report", "kill the boss process", "change my password", "turn off the music",
    "format this text as a table", "win me over with a joke"])
def test_possible_requests_are_not_refused(text):
    from app.skills.routing import cannot

    assert cannot(text) is None


def test_a_refusal_reaches_the_chat_and_nothing_runs(auth_client, llm, rec, fake_llm):
    for name in ("device.launch_app", "device.click_on", "device.operate", "media.play"):
        rec.install(name, {"ok": True})
    cid = new_chat(auth_client)
    send(auth_client, cid, "play Elden Ring for me")
    drain_jobs()
    last = assistants(auth_client, cid)[-1]
    assert last["content"].startswith("I can't play Elden Ring for you.") and "~~" not in last["content"]
    assert last["status"] == "done" and rec.calls == [] and not last["meta"].get("cards")
    send(auth_client, cid, "at 5 pm play Elden Ring for me")  # not scheduled either
    drain_jobs()
    assert assistants(auth_client, cid)[-1]["content"].startswith("I can't play Elden Ring") and rec.calls == []
    send(auth_client, cid, "Open Steam")
    drain_jobs()
    assert rec.of("device.launch_app") == [{"device": PC, "app": "Steam"}]


def test_devices_without_an_agent_are_named_unless_one_is_paired_under_that_name(auth_client, llm, rec):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.skills.routing import cannot_here

    answer = asyncio.run(cannot_here("open YouTube on my phone"))
    assert answer.startswith("I can't control your phone") and "Elvin agent" in answer and "/devices" in answer
    # asked from the phone itself: "this phone" opened YouTube on the PC and said it was the phone (live, 2026-12-21)
    for text in ("open YouTube on this phone", "take a screenshot of this tablet", "turn on that tv"):
        assert asyncio.run(cannot_here(text)).startswith("I can't control your "), text
    for text in ("what's my phone number", "type my phone number into notepad", "play music on my phone",
                 "set a reminder to call my phone company", "block my phone", "open whatsapp on my pc",
                 "open the tv shows page", "run the tests on our mobile site", "open my phone photos folder"):
        assert asyncio.run(cannot_here(text)) is None, text

    async def pair(remove: bool = False) -> None:
        async with get_sessionmaker()() as db:
            if remove:
                for row in (await db.execute(Device.__table__.select())).all():
                    await db.delete(await db.get(Device, row.id))
            else:
                db.add(Device(name="Living room TV", os="Linux", token_hash="t" * 64, online=True))
            await db.commit()

    assert "TV" in asyncio.run(cannot_here("turn on the tv"))
    asyncio.run(pair())
    try:
        assert asyncio.run(cannot_here("open youtube on my living room tv")) is None
        assert "online now: Living room TV" in asyncio.run(cannot_here("open youtube on my phone"))
    finally:
        asyncio.run(pair(remove=True))


def test_the_model_is_told_the_limits_when_it_plans_for_a_device():
    run_ = plan_run(("device",))
    run_.user_text = "move the window on my pc to the left"
    assert "Device control CANNOT" in run_.plan_messages()[0]["content"]
    other = plan_run(("notes",))
    other.user_text = "make a note about tea"
    assert "Device control CANNOT" not in other.plan_messages()[0]["content"]


def test_the_skill_lists_the_same_limits():
    from app.core.config import BASE_DIR

    text: Any = (BASE_DIR / "skills" / "builtin" / "device-controller.md").read_text(encoding="utf-8")
    body = text.split("\n---\n", 1)[1]
    assert "## What it cannot do" in body
    for word in ("Play games", "CAPTCHAs", "paywalls", "phones", "registry", "policy"):
        assert word in body, word


def test_the_offer_after_a_refusal_can_be_accepted_with_one_click():
    """The composer offers the answer's closing question as the next message: it must do what was offered."""
    from app.services import device_intents
    from app.services.chat_service import suggest_follow_up
    from app.skills.routing import cannot

    for request, app in (("play Elden Ring for me", "Elden Ring"), ("beat this level for me", "Steam")):
        reply = suggest_follow_up(cannot(request))
        assert reply == f"Yes, open {app} on my PC"
        assert [(s["tool"], s["args"]) for s in device_intents.parse(reply).steps] == [
            ("device.launch_app", {"device": PC, "app": app})]


def test_a_failed_click_is_looked_for_never_typed():
    """The text of a failed device.click_text is the thing to click - device.operate used to get it as text to TYPE."""
    failed = plan_run(("device",))
    failed.user_text = "click Sign in in Spotify"
    step_ = rec_step("s1", "device.click_text", {"device": PC, "text": "Sign in", "expect_window": "Spotify"},
                     status="failed", error="“Sign in” is not on the screen")
    failed.steps = [step_]
    (other,) = failed._alternatives(step_)
    assert other.tool == "device.operate" and other.args["target"] == "Sign in" and "text" not in other.args
    assert other.args["app"] == "Spotify"
    launch = rec_step("s2", "device.launch_app", {"device": PC, "app": "Nope"}, status="failed", error="app not found")
    assert failed._alternatives(launch) == []


def test_opening_youtube_on_a_named_device_opens_the_site():
    """"open YouTube on gaming pc" played relaxing music."""
    from app.skills.handlers.device_controller import plan_from_text

    assert plan_from_text("open youtube") == [{"action": "open_url", "args": {"url": "https://www.youtube.com"}}]
    assert plan_from_text("play lofi on youtube")[0]["action"] == "youtube"
