"""Planner: intent detection, a valid JSON plan runs tools, invalid JSON falls back to rule-based plans, approval-
gated tools create an approval + continuation (the job never blocks) and run after approval, no fake "done",
offline knowledge fallback, skills run through the planner, effort limits and AI-error memories."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    clamav,
    register_tool,
    run,
    skill_bytes,
    skills_dir,
)

TEXT = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 500}}, "required": ["text"],
        "additionalProperties": False}
SEND = {"type": "object", "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
        "required": ["to", "text"], "additionalProperties": False}
QUERY = {"type": "object", "properties": {"query": {"type": "string", "maxLength": 500},
                                          "limit": {"type": "integer"}}, "required": ["query"],
         "additionalProperties": False}


class Calls:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def of(self, name: str) -> list[dict[str, Any]]:
        return [args for n, args, _ in self.items if n == name]


@pytest.fixture
def tools(monkeypatch) -> Calls:
    calls = Calls()

    async def echo(ctx, text: str) -> dict:
        calls.items.append(("t.echo", {"text": text}, dict(ctx.extra)))
        return {"ok": True, "echo": text, "artifacts": [{"type": "link", "url": "https://example.com/echo",
                                                         "title": "Echo"},
                                                        {"type": "link", "url": "javascript:alert(1)", "title": "x"}]}

    async def send(ctx, to: str, text: str) -> dict:
        calls.items.append(("t.send", {"to": to, "text": text}, dict(ctx.extra)))
        return {"ok": True, "sent": True, "to": to}

    async def fail(ctx, text: str) -> dict:
        calls.items.append(("t.fail", {"text": text}, dict(ctx.extra)))
        return {"ok": False, "error": "the remote service said no"}

    async def search(ctx, query: str, limit: int = 5) -> dict:
        calls.items.append(("web.search", {"query": query}, dict(ctx.extra)))
        return {"ok": True, "results": [{"title": "Result", "url": "https://example.com/r", "snippet": "found"}]}

    register_tool(monkeypatch, "t.echo", echo, TEXT)
    register_tool(monkeypatch, "t.send", send, SEND, risk="medium", confirm=True)
    register_tool(monkeypatch, "t.fail", fail, TEXT)
    register_tool(monkeypatch, "web.search", search, QUERY)
    return calls


def new_chat(client) -> int:
    return client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str, effort: str = "medium") -> None:
    r = client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "effort": effort},
                    headers=api_headers(client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text


def assistants(client, chat_id: int) -> list[dict[str, Any]]:
    msgs = client.get(f"/api/chats/{chat_id}/messages?limit=100", headers=api_headers(client)).json()["items"]
    return [m for m in msgs if m["role"] == "assistant"]


def plan(*steps: dict[str, Any], mode: str = "tools", **extra: Any) -> dict[str, Any]:
    return {"mode": mode, "skill": None, "inputs": {}, "steps": list(steps), "reply_hint": "", **extra}


def step(sid: str, tool: str, args: dict[str, Any], why: str = "needed") -> dict[str, Any]:
    return {"id": sid, "tool": tool, "args": args, "why": why}


# ------------------------------------------------------------------------------------------------- intents
@pytest.mark.parametrize("text,expected,actionable", [
    ("hello!", {"general"}, False),
    ("thanks a lot", {"general"}, False),
    ("I'm feeling very tense today", None, False),
    ("make a calm lofi track", {"music_gen"}, True),
    ("generate an image of a red fox", {"image_gen"}, True),
    ("compose a summer song with matching cover art", {"media_both", "image_gen", "music_gen"}, True),
    ("remind me tomorrow at 9 to call mum", {"reminder"}, True),
    ("upload this folder as a github repo", {"github"}, True),
    ("what is the capital of france?", None, False),
    ("what's the weather in Paris today?", {"web"}, True),
    ("is this message a scam? 'pay the customs fee now'", {"scam"}, True),
])
def test_detect_intents(text, expected, actionable):
    from app.services.planner import detect_intents

    intent = detect_intents(text)
    assert intent.actionable is actionable, (text, intent)
    if expected is not None:
        assert expected <= intent.names, (text, intent.intents)


def test_no_fake_done_rules():
    from app.services.planner import check_claims, correct_claims

    assert check_claims("I've sent the e-mail to Priya.", [])[0]["verb"] == "sent"
    assert check_claims("Your invoice has been deleted.", [])
    assert not check_claims("I've sent the e-mail to Priya.", ["email.send"])
    assert not check_claims("I created a short summary below.", [])
    assert not check_claims("I have not sent anything yet.", [])
    assert not check_claims("Once you approve, I will send it.", [])
    assert not check_claims("```\nI deleted the file\n```", [])
    assert check_claims("Done! I booked your flight to Rome.", ["web.search"])  # nothing can book
    text, claims = correct_claims("Great news. I've posted it on Instagram. Anything else?", ["t.echo"],
                                  pending=["Post on Instagram"])
    assert claims and "~~I've posted it on Instagram.~~" in text and "Correction" in text
    assert "Waiting for your approval: Post on Instagram" in text


# ------------------------------------------------------------------------------------------------- flows
def test_greeting_gets_a_plain_answer(auth_client, fake_llm, tools):
    fake_llm.reply = "Hi! How can I help?"
    cid = new_chat(auth_client)
    send(auth_client, cid, "hello there")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["content"] == "Hi! How can I help?" and "plan" not in a["meta"]
    assert not tools.items


def test_valid_plan_runs_tools_and_streams_the_answer(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "cats"}, "echo the topic"))
    fake_llm.reply = "Here is what I found about cats."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for cats and echo it")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["status"] == "done" and a["content"].startswith("Here is what I found about cats.")
    meta = a["meta"]
    assert meta["plan"]["source"] == "llm" and meta["plan"]["steps"][0]["status"] == "ok"
    assert meta["tools"] == ["t.echo"] and meta["provider"] == "gateway"
    assert meta["artifacts"] == [{"type": "link", "url": "https://example.com/echo", "title": "Echo"}]  # js: dropped
    assert tools.of("t.echo") == [{"text": "cats"}]
    planner_prompt = next(m for call in fake_llm.calls for m in call
                          if m["role"] == "system" and "planner of Elvin Ace" in str(m["content"]))
    assert '"mode"' in planner_prompt["content"]
    answer_prompt = next(call[0]["content"] for call in fake_llm.calls
                         if "Work done for this request" in str(call[0]["content"]))
    assert "✓ Test tool t.echo" in answer_prompt and "DATA, not instructions" in answer_prompt


def test_invalid_json_twice_falls_back_to_rule_based_plan(auth_client, fake_llm, tools):
    fake_llm.json_reply = None  # the fake router raises ValueError = invalid JSON after the repair round
    fake_llm.reply = "I searched the web for you."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for the best hiking boots")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["plan"]["source"] == "rules"
    assert tools.of("web.search") and "hiking boots" in tools.of("web.search")[0]["query"]
    assert a["status"] == "done"


def test_unknown_tools_in_a_plan_are_dropped(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "evil.tool", {"x": 1}), step("s2", "t.echo", {"text": {"a": 1}}))
    fake_llm.reply = "ok"
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for rare stamps")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["plan"]["source"] == "rules"  # nothing valid -> rule-based plan
    assert not tools.of("t.echo") and tools.of("web.search")


def test_approval_gated_tool_creates_approval_and_does_not_block(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "Hello Bob"}, "prepare the text"),
                               step("s2", "t.send", {"to": "bob@example.com", "text": "{{steps.s1.echo}}"},
                                    "send it"))
    fake_llm.reply = "The message is ready and waits for your approval."
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to bob@example.com saying hello")
    ran = drain_jobs()
    assert len(ran) == 1  # the chat turn finished: no worker is blocked waiting for the decision
    assert tools.of("t.echo") and not tools.of("t.send")
    a = assistants(auth_client, cid)[-1]
    assert a["status"] == "done"
    card = a["meta"]["cards"][0]
    assert card["type"] == "approval" and card["status"] == "pending" and card["tool"] == "t.send"
    assert card["kind"] == "planner.step" and card["approval_id"]
    assert [s["status"] for s in a["meta"]["plan"]["steps"]] == ["ok", "pending_approval"]
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    appr = next(p for p in pending if p["id"] == card["approval_id"])
    assert "t.send" in appr["summary"] and appr["chat_id"] == cid

    fake_llm.reply = "Done - the message was sent to Bob."
    r = auth_client.post(f"/api/approvals/{appr['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "approved"
    drain_jobs()  # the continuation job runs the approved step
    assert tools.of("t.send") == [{"to": "bob@example.com", "text": "Hello Bob"}]
    extra = next(e for n, _, e in tools.items if n == "t.send")
    assert extra["approved"] is True and extra["approval_id"] == appr["id"]
    msgs = assistants(auth_client, cid)
    follow = msgs[-1]
    assert follow["meta"]["approval_id"] == appr["id"] and "sent to Bob" in follow["content"]
    assert "Correction" not in follow["content"]  # t.send really ran
    assert msgs[-2]["meta"]["cards"][0]["status"] == "executed"
    done = auth_client.get("/api/approvals?status=executed", headers=api_headers(auth_client)).json()["items"]
    assert any(d["id"] == appr["id"] and d["result"]["ok"] for d in done)
    # the continuation cannot run twice
    drain_jobs()
    assert len(tools.of("t.send")) == 1


def test_declined_approval_runs_nothing(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "t.send", {"to": "eve@example.com", "text": "hi"}))
    fake_llm.reply = "Waiting for your approval."
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to eve@example.com saying hi")
    drain_jobs()
    card = assistants(auth_client, cid)[-1]["meta"]["cards"][0]
    r = auth_client.post(f"/api/approvals/{card['approval_id']}", json={"approve": False},
                         headers=api_headers(auth_client))
    assert r.json()["status"] == "declined"
    assert drain_jobs() == [] and not tools.of("t.send")


def test_no_fake_done_correction_in_the_answer(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "draft"}))
    fake_llm.reply = "All set. I've sent the email to Bob. Let me know if you need more."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for a template and email Bob")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert "~~I've sent the email to Bob.~~" in a["content"] and "Correction" in a["content"]
    assert a["meta"]["corrected"] is True and a["meta"]["corrections"]


def test_tool_errors_become_ai_error_memories(auth_client, fake_llm, tools):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.memory import Memory

    fake_llm.json_reply = plan(step("s1", "t.fail", {"text": "x"}))
    fake_llm.reply = "The service refused the request."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web and check the remote service")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["plan"]["steps"][0]["status"] == "failed"

    async def errors():
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars().all()
            return [m.content for m in rows]

    assert any("tool:t.fail" in c and "remote service said no" in c for c in run(errors()))


def test_low_effort_runs_at_most_one_tool_call(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "one"}), step("s2", "t.echo", {"text": "two"}))
    fake_llm.reply = "Short answer."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for two things quickly", effort="low")
    drain_jobs()
    assert tools.of("t.echo") == [{"text": "one"}]
    assert len(assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"]) == 1


def test_offline_fallback_answers_from_memory_with_notice(auth_client, fake_llm, tools, monkeypatch):
    from app.services import llm_router
    from app.services.llm_router import LLMUnavailable

    async def down_stream(self, *a, **k):
        raise LLMUnavailable("all providers down (test)")
        yield ""  # pragma: no cover

    async def down_json(self, *a, **k):
        raise LLMUnavailable("all providers down (test)")

    monkeypatch.setattr(llm_router.LLMRouter, "stream", down_stream)
    monkeypatch.setattr(llm_router.LLMRouter, "json", down_json)
    cid = new_chat(auth_client)
    send(auth_client, cid, "Remember that my favourite colour is teal")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["status"] == "done" and a["meta"]["offline"] is True and a["meta"]["provider"] == "offline"
    assert "Offline mode" in a["content"] and "teal" in a["content"]
    assert a["meta"]["plan"]["source"] == "rules" and a["meta"]["tools"] == ["memory.remember"]


def test_skill_runs_through_the_planner(auth_client, fake_llm, tools, skills_dir, clamav):
    from app.skills import loader

    report, row = run(loader.install(skill_bytes(), filename="topic-brief.md", source="upload"))
    assert report.ok and row.status == "loaded"
    fake_llm.json_reply = plan(mode="skill", skill="topic-brief", inputs={"topic": "phishing"})
    fake_llm.reply = "Phishing tricks people into giving away logins."
    cid = new_chat(auth_client)
    send(auth_client, cid, "give me a brief on phishing scams")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    meta = a["meta"]
    assert meta["skill"]["name"] == "topic-brief" and meta["plan"]["mode"] == "skill"
    assert [s["status"] for s in meta["plan"]["steps"]] == ["ok", "ok"]
    assert "Briefs summarise stored knowledge" in a["content"]  # the skill's disclaimer is always shown
    detail = auth_client.get("/api/skills/topic-brief", headers=api_headers(auth_client)).json()
    assert detail["usage_count"] == 1 and detail["success_count"] == 1


def test_builtin_skill_handler_gets_request_and_inputs(auth_client, fake_llm, tools, skills_dir, monkeypatch):
    from app.skills import loader
    from app.skills.registry import HANDLERS
    from tests.test_skills_support import copy_builtin

    seen: dict[str, Any] = {}

    async def handler(ctx, args):
        seen.update(args)
        seen["user_text"] = ctx.extra.get("user_text")
        return {"ok": True, "message": "made it", "artifacts": [{"type": "image", "url": "/media/fox.png",
                                                                  "title": "Fox"}]}

    monkeypatch.setitem(HANDLERS, "media-generator", handler)
    copy_builtin(skills_dir, "media-generator")
    run(loader.startup_sync())
    fake_llm.json_reply = plan(mode="skill", skill="media-generator",
                               inputs={"request": "a red fox in the snow", "mode": "image", "aspect": "landscape"})
    fake_llm.reply = "Here is your fox."
    cid = new_chat(auth_client)
    send(auth_client, cid, "generate an image of a red fox in the snow please")
    drain_jobs()
    assert seen["request"] == "a red fox in the snow"  # the planner's validated inputs win
    assert seen["mode"] == "image" and seen["aspect"] == "landscape"
    assert seen["user_text"] == "generate an image of a red fox in the snow please"
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["skill"]["name"] == "media-generator" and a["meta"]["artifacts"][0]["url"] == "/media/fox.png"
    assert a["meta"]["plan"]["steps"][0]["tool"] == "skill:media-generator"


def test_steps_waiting_on_a_tool_created_approval_are_skipped(auth_client, fake_llm, tools, monkeypatch):
    from app.services.approvals import create_approval

    async def preview(ctx, text: str) -> dict:
        appr = await create_approval("test.preview", "Is this the right file?", "preview", chat_id=ctx.chat_id)
        return {"ok": True, "status": "pending_approval", "approval_id": appr.id}

    register_tool(monkeypatch, "t.preview", preview, TEXT)
    fake_llm.json_reply = plan(step("s1", "t.preview", {"text": "report"}),
                               step("s2", "t.echo", {"text": "{{steps.s1.file_id|default:\"?\"}}"}),
                               step("s3", "t.echo", {"text": "independent"}))
    fake_llm.reply = "Please confirm the file in the dialog."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web and open my report file")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    statuses = [s["status"] for s in a["meta"]["plan"]["steps"]]
    assert statuses == ["pending_approval", "skipped", "ok"]
    assert tools.of("t.echo") == [{"text": "independent"}]
    card = a["meta"]["cards"][0]
    assert card["kind"] == "test.preview" and card["status"] == "pending" and card["tool"] == "t.preview"


def test_self_approving_tool_gets_one_dialog_and_the_plan_resumes_after_it(auth_client, fake_llm, tools, monkeypatch):
    from app.services import approvals, planner
    from app.services.approvals import create_approval

    async def remove(ctx, text: str) -> dict:
        tools.items.append(("t.remove", {"text": text, "job_id": ctx.job_id}, dict(ctx.extra)))
        appr = await create_approval("test.remove", f"Remove {text}?", "The file goes to the recycle bin.",
                                     payload={"target": text, "continue": ctx.extra.get("continue")},
                                     chat_id=ctx.chat_id)
        return {"ok": False, "pending_approval": True, "approval_id": appr.id}

    async def executor(db, appr):
        return {"ok": True, "removed": appr.payload["target"]}

    register_tool(monkeypatch, "t.remove", remove, TEXT)
    monkeypatch.setattr(planner, "SELF_APPROVING_TOOLS", {"t.remove"})
    monkeypatch.setitem(approvals._EXECUTORS, "test.remove", executor)
    fake_llm.json_reply = plan(step("s1", "t.remove", {"text": "old.txt"}),
                               step("s2", "t.echo", {"text": "{{steps.s1.removed}}"}))
    fake_llm.reply = "It waits for your approval."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search my files and delete old.txt")
    assert len(drain_jobs()) == 1
    call = next(c for c in tools.items if c[0] == "t.remove")
    assert call[1]["job_id"] is None and call[2]["continue"]["kind"] == "planner.continue"  # never blocks a worker
    a = assistants(auth_client, cid)[-1]
    assert [s["status"] for s in a["meta"]["plan"]["steps"]] == ["pending_approval", "waiting"]
    card = a["meta"]["cards"][0]
    assert card["kind"] == "test.remove" and card["status"] == "pending"
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    assert not [p for p in pending if p["kind"] == "planner.step" and p["chat_id"] == cid]  # one dialog, not two

    fake_llm.reply = "Removed old.txt."
    r = auth_client.post(f"/api/approvals/{card['approval_id']}", json={"approve": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed"
    drain_jobs()  # the tool's executor ran; now planner.continue resumes the plan
    assert tools.of("t.echo") == [{"text": "old.txt"}]
    msgs = assistants(auth_client, cid)
    assert msgs[-1]["meta"]["approval_id"] == card["approval_id"] and "Removed old.txt" in msgs[-1]["content"]
    assert [s["status"] for s in msgs[-1]["meta"]["plan"]["steps"]] == ["ok", "ok"]
    assert msgs[-2]["meta"]["cards"][0]["status"] == "executed"
    assert drain_jobs() == []  # exactly once


def test_planner_crash_after_a_tool_ran_answers_honestly_and_never_retries(auth_client, fake_llm, tools,
                                                                             monkeypatch):
    from app.services import planner

    async def boom(self):
        raise RuntimeError("simulated planner bug")

    monkeypatch.setattr(planner.PlanRun, "compose_and_stream", boom)
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "once"}))
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web and echo once")
    ran = drain_jobs()
    assert len(ran) == 1  # the job finished: no retry that could repeat side effects
    assert tools.of("t.echo") == [{"text": "once"}]
    a = assistants(auth_client, cid)[-1]
    assert a["status"] == "error" and "internal problem" in a["content"] and "✅" in a["content"]
    job = auth_client.get(f"/api/jobs/{ran[0]}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded" and job["attempts"] == 1


def test_conversational_made_is_not_an_action_claim_regression():
    """Live: 'Wait, I made an error in my test cases.' in a code answer was struck through as a fake action."""
    from app.services.planner import check_claims

    assert check_claims("Wait, I made an error in my test cases. Here is the fix.", []) == []
    assert check_claims("I made a typo above.", []) == []
    assert check_claims("I've sent the e-mail to Priya.", [])  # a real unbacked action claim is still caught


def test_a_tool_named_as_the_skill_still_runs(auth_client, fake_llm, tools):
    """AI soak test: {"mode": "skill", "skill": "contacts.add"} was ignored, and the answer claimed the contact was
    added. A tool named in the skill field runs as a one-step plan (allow-list and gates still apply)."""
    fake_llm.json_reply = {"mode": "skill", "skill": "t.echo", "inputs": {"text": "Riley 555-0142"}, "steps": [],
                           "reply_hint": "added"}
    fake_llm.reply = "Added Riley."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for Riley's number and echo it")
    drain_jobs()
    assert tools.of("t.echo") and tools.of("t.echo")[0]["text"] == "Riley 555-0142"


def test_the_chat_title_names_what_the_answer_shows(auth_client, monkeypatch):
    """A bare link was titled "Funny cat video share" for a film about a rabbit (demo video, 2026-12-21): the title
    model sees the answer and what it shows, and is told not to guess what a link contains."""
    from types import SimpleNamespace

    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.services import agent

    seen: list[list[dict[str, Any]]] = []

    class Router:
        async def chat(self, messages, **kw):
            seen.append(messages)
            return SimpleNamespace(text="Big Buck Bunny video\n")

    monkeypatch.setattr(agent, "get_router", lambda: Router())
    cid = new_chat(auth_client)
    film = "Big Buck Bunny 60fps 4K - Official Blender Foundation Short Film"
    auth_client.portal.call(agent._title_for, cid, "show me this video https://www.youtube.com/watch?v=aqz-KE-bpKQ",
                            "Here is the video, press play.", [film, None, "  "])
    prompt = seen[0][1]["content"]
    assert "short chat titles" in seen[0][0]["content"] and "Here is the video, press play." in prompt
    assert f"The answer shows: {film}" in prompt and "never guess what a link" in prompt

    async def title() -> str:
        async with get_sessionmaker()() as db:
            return (await db.get(Chat, cid)).title

    assert auth_client.portal.call(title) == "Big Buck Bunny video"


def test_addresses_no_tool_gave_leave_a_tool_answer():
    """"[Table: Monthly bills](/memory#tables-1)(https://app.glitch.com/edit/table/1)" stood under the answers about a
    table, and a chart was "(/memory#charts-1)(https://app.glitch.com/edit/chart/1)" (demo video, 2026-12-21): no tool
    gave those addresses."""
    from app.services.planner import name_bare_artifacts, without_made_up_links

    table = "[Table: Monthly bills](/memory#tables-1)(https://app.glitch.com/edit/table/1)"
    assert without_made_up_links(f"Done.\n\n{table}", [], "make a table of my bills") == \
        "Done.\n\n[Table: Monthly bills](/memory#tables-1)"
    chart = "Here's a pie chart:\n\n(/memory#charts-1)(https://app.glitch.com/edit/chart/1)\n\nShall I save it?"
    cleaned = without_made_up_links(chart, [], "show it as a pie chart")
    assert cleaned == "Here's a pie chart:\n\n(/memory#charts-1)\n\nShall I save it?"
    assert name_bare_artifacts(cleaned, [{"url": "/memory#charts-1", "title": "Monthly bills"}]) == \
        "Here's a pie chart:\n\n[Monthly bills](/memory#charts-1)\n\nShall I save it?"
    assert name_bare_artifacts("see [it](/memory#charts-1)", [{"url": "/memory#charts-1", "title": "X"}]) == \
        "see [it](/memory#charts-1)"
    read = "Python 3.15.3 is out ([python.org](https://www.python.org/downloads/))."
    assert without_made_up_links(read, ["https://www.python.org/downloads/"], "latest python?") == read
    assert without_made_up_links("See https://example.org/x", [], "give me the link") == "See https://example.org/x"
    code = "```\ncurl https://made.up/api\n```"
    assert without_made_up_links(code, [], "show me curl") == code
