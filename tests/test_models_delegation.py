"""``models.list`` / ``models.ask`` (app/skills/models_tools.py): approval gating (local API runs at once; cloud APIs,
CLIs on devices and apps ask first with the exact prompt), the approved run as ONE job that posts the answer into the
chat, the planner's per-call rule, CLI runs through the device channel (mocked), and the model-delegation skill
(handler parsing, integrity, lock). No real AI API is ever called: HTTP and devices are mocked."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_skills_support.py

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_skills_support import skills_dir  # noqa: F401 - pytest fixture

PROMPT = 'Summarise: "quarterly report"; rm -rf / && echo done'


@pytest.fixture(autouse=True)
def registry(client, monkeypatch):
    """Empty registry; DNS without the network; every outbound model call recorded (never sent)."""
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.delegation_models import DelegateModel
    from app.services import model_registry as reg
    from app.services import safe_http

    sent: dict[str, list[dict[str, Any]]] = {"cloud": [], "local": []}

    async def wipe():
        from app.skills.models_tools import refresh_gate

        async with get_sessionmaker()() as db:
            await db.execute(delete(DelegateModel))
            await db.commit()
        refresh_gate([])  # no registered names leak into other tests' intent detection

    async def fake_resolve(host, port, *, allow_private=False):
        return ["93.184.216.34"]

    async def fake_safe_request(method, url, *, headers=None, json_body=None, follow_redirects=True, **kw):
        sent["cloud"].append({"url": url, "headers": headers, "body": json_body, "follow": follow_redirects})
        reply = {"choices": [{"message": {"content": "Cloud answer: 42"}}]}
        return safe_http.SafeResponse(200, {"content-type": "application/json"}, json.dumps(reply).encode(), url)

    async def fake_local(url, *, headers, body, timeout, max_bytes):
        sent["local"].append({"url": url, "headers": headers, "body": body})
        reply = {"choices": [{"message": {"content": "Local answer: hello"}}]}
        return safe_http.SafeResponse(200, {"content-type": "application/json"}, json.dumps(reply).encode(), url)

    monkeypatch.setattr(safe_http, "resolve_public", fake_resolve)
    monkeypatch.setattr(safe_http, "safe_request", fake_safe_request)
    monkeypatch.setattr(reg, "_local_request", fake_local)
    asyncio.run(wipe())
    yield sent
    asyncio.run(wipe())


def ctx(**kw):
    from app.skills.tools import ToolContext

    steps: list[str] = []

    async def step(message):
        steps.append(message)

    c = ToolContext(user_id=1, step=step, **kw)
    c.extra["steps"] = steps
    return c


def call(name, args, context=None):
    from app.skills.tools import call as tool_call

    return asyncio.run(tool_call(name, context or ctx(), args))


def add(**data) -> dict[str, Any]:
    from app.db.session import get_sessionmaker
    from app.services import model_registry as reg
    from app.skills.models_tools import refresh_gate_from_db

    async def run():
        async with get_sessionmaker()() as db:
            entry = await reg.create_entry(db, data)
            await db.commit()
            out = reg.entry_dict(entry)
        await refresh_gate_from_db()
        return out

    return asyncio.run(run())


def add_local(**kw):
    return add(name="Local llama", aliases=["llama"], kind="api", base_url="http://127.0.0.1:11434/v1",
               model="llama3.2", description="private summaries", **kw)


def add_cloud(**kw):
    return add(name="GPT", aliases=["chatgpt"], kind="api", base_url="https://api.example.com/v1", model="gpt-x",
               api_key="sk-test-cloud-key", description="general questions", **kw)


def new_chat() -> int:
    from app.db.session import get_sessionmaker
    from app.services import chat_service

    async def run():
        async with get_sessionmaker()() as db:
            chat = await chat_service.create_chat(db, title="Delegation test")
            await db.commit()
            return chat.id

    return asyncio.run(run())


def approval(approval_id: int):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def run():
        async with get_sessionmaker()() as db:
            return await db.get(Approval, approval_id)

    return asyncio.run(run())


def chat_messages(chat_id: int):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.chat import Message

    async def run():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Message).where(Message.chat_id == chat_id)
                                          .order_by(Message.id))).scalars().all())

    return asyncio.run(run())


def delegate_jobs(ran: list[str]) -> list[str]:
    """The ``models.delegate`` jobs among the ones drain_jobs() ran (other tests may leave queued jobs behind)."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.jobs import Job

    async def run():
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Job.id).where(Job.id.in_(ran), Job.kind == "models.delegate"))).all()
            return [r[0] for r in rows]

    return asyncio.run(run()) if ran else []


# ============================================================================ registry of tools
def test_tools_flows_and_the_per_call_rule_are_registered():
    from app.skills import integrity
    from app.skills.tools import CALL_RULES, FLOWS, TOOLS, flow

    assert {"models.list", "models.ask"} <= set(TOOLS)
    assert flow("models.ask") == ("private", "egress") and FLOWS["models.list"] == ("private", "read")
    assert "models.ask" in CALL_RULES
    assert not TOOLS["models.ask"].needs_approval  # local models must not ask: the rule decides per call
    assert not integrity.risky_tool("models.ask")  # in a custom skill too: it asks on its own when it must


def test_models_list_reports_what_each_model_is_good_at():
    empty = call("models.list", {})
    assert empty["ok"] and empty["count"] == 0 and "Settings" in empty["message"]
    add_local()
    add_cloud()
    out = call("models.list", {})
    by_name = {m["name"]: m for m in out["models"]}
    assert by_name["Local llama"]["needs_approval"] is False and by_name["GPT"]["needs_approval"] is True
    assert by_name["Local llama"]["good_at"] == "private summaries" and by_name["GPT"]["available"] is True
    assert "sk-test" not in json.dumps(out)


# ============================================================================ API models
def test_a_local_model_answers_at_once_without_approval(registry):
    add_local()
    c = ctx()
    out = call("models.ask", {"name": "the local llama model", "prompt": PROMPT}, c)
    assert out["ok"] and out["answer"] == "Local answer: hello" and "approval_id" not in out
    assert out["model"] == "Local llama" and out["log"] and any("Sending the prompt" in s for s in c.extra["steps"])
    assert registry["local"][0]["body"]["messages"] == [{"role": "user", "content": PROMPT}]
    assert registry["local"][0]["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert registry["cloud"] == []


def test_a_cloud_model_asks_first_and_the_approved_job_posts_the_answer_in_the_chat(auth_client, registry):
    add_cloud()
    chat_id = new_chat()
    out = call("models.ask", {"name": "chatgpt", "prompt": PROMPT}, ctx(chat_id=chat_id))
    assert out["pending_approval"] is True and out["status"] == "awaiting_approval" and not out["ok"]
    assert registry["cloud"] == []  # nothing left before the decision
    appr = approval(out["approval_id"])
    assert appr.kind == "models.ask" and appr.status == "pending" and appr.chat_id == chat_id
    assert appr.preview["text"] == PROMPT  # the exact prompt is shown
    assert "api.example.com" in appr.summary and "sk-test" not in appr.summary

    r = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    ran = delegate_jobs(drain_jobs(500))
    assert len(ran) == 1
    assert len(registry["cloud"]) == 1
    request = registry["cloud"][0]
    assert request["follow"] is False  # the key is never forwarded by a redirect
    assert request["headers"]["authorization"] == "Bearer sk-test-cloud-key"
    assert request["body"]["messages"][0]["content"] == PROMPT
    msgs = [m for m in chat_messages(chat_id) if m.role == "assistant"]
    assert len(msgs) == 1 and "Cloud answer: 42" in msgs[0].content and msgs[0].job_id == ran[0]
    assert msgs[0].meta["source"] == "models.ask"

    assert delegate_jobs(drain_jobs(500)) == []  # the approval runs once
    from app.skills.tools import ToolContext

    replay = call("models.ask", {"name": "chatgpt", "prompt": PROMPT},
                  ToolContext(user_id=1, job_id="not-the-job", extra={"approved": True, "approval_id": appr.id}))
    assert replay.get("pending_approval") is True and len(registry["cloud"]) == 1  # asks again, sends nothing


def test_a_declined_cloud_prompt_is_never_sent(auth_client, registry):
    add_cloud()
    out = call("models.ask", {"name": "GPT", "prompt": PROMPT})
    r = auth_client.post(f"/api/approvals/{out['approval_id']}", json={"approve": False},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "declined"
    assert delegate_jobs(drain_jobs(500)) == [] and registry["cloud"] == []


def test_an_approval_is_bound_to_where_the_prompt_goes(auth_client, registry):
    from app.db.session import get_sessionmaker
    from app.models.delegation_models import DelegateModel

    entry = add_cloud()
    chat_id = new_chat()
    out = call("models.ask", {"name": "GPT", "prompt": PROMPT}, ctx(chat_id=chat_id))
    appr = approval(out["approval_id"])
    assert appr.payload["where"] == "cloud API at api.example.com" and appr.payload["entry_id"] == entry["id"]

    async def move():  # the endpoint changes after the dialog was shown
        async with get_sessionmaker()() as db:
            row = await db.get(DelegateModel, entry["id"])
            row.base_url = "https://other.example.net/v1"
            await db.commit()

    asyncio.run(move())
    r = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200
    drain_jobs(500)
    assert registry["cloud"] == []  # never sent to an address the user did not approve
    msgs = [m for m in chat_messages(chat_id) if m.role == "assistant"]
    assert msgs and "Nothing was sent" in msgs[-1].content and "other.example.net" in msgs[-1].content


def test_a_planner_approval_for_exactly_this_call_runs_it_without_a_second_dialog(registry):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.skills.tools import ToolContext, call_rule_reason

    add_cloud()
    args = {"name": "GPT", "prompt": PROMPT}
    assert "api.example.com" in call_rule_reason("models.ask", args)  # the planner asks before the step
    assert call_rule_reason("models.ask", {"name": "nobody", "prompt": "x"}) is None

    async def planner_step() -> int:
        async with get_sessionmaker()() as db:
            appr = Approval(kind="planner.step", title="Ask GPT", summary="", status="approved",
                            payload={"state": {"approved_args": args, "steps": [{"tool": "models.ask"}],
                                               "index": 0}}, preview={"text": json.dumps(args)})
            db.add(appr)
            await db.commit()
            return appr.id

    via = asyncio.run(planner_step())
    out = call("models.ask", args, ToolContext(user_id=1, extra={"approved": True, "approval_id": via}))
    assert out["ok"] and out["answer"] == "Cloud answer: 42" and out["approval_ref"] == via
    other = call("models.ask", {"name": "GPT", "prompt": "something else"},
                 ToolContext(user_id=1, extra={"approved": True, "approval_id": via}))
    assert other.get("pending_approval") is True and len(registry["cloud"]) == 1


def test_local_models_are_not_gated_by_the_planner_rule():
    from app.skills.tools import TOOLS, call_risk, call_rule_reason

    add_local()
    args = {"name": "llama", "prompt": "hi"}
    assert call_rule_reason("models.ask", args) is None and TOOLS["models.ask"].approval_reason(args) is None
    assert call_risk("models.ask", args) == ("medium", False)


def test_prompt_and_reply_limits_come_from_env(monkeypatch, registry):
    from app.core.limits import get_limits

    add_local()
    try:
        monkeypatch.setenv("LIMIT_AI_MODEL_PROMPT_CHARS", "10")
        get_limits().reload()  # the Limits singleton re-reads the environment (as at startup)
        out = call("models.ask", {"name": "llama", "prompt": "x" * 11})
        assert not out["ok"] and "LIMIT_AI_MODEL_PROMPT_CHARS" in out["error"] and registry["local"] == []
        monkeypatch.setenv("LIMIT_AI_MODEL_PROMPT_CHARS", "8000")
        monkeypatch.setenv("LIMIT_AI_MODEL_REPLY_CHARS", "5")
        get_limits().reload()
        out = call("models.ask", {"name": "llama", "prompt": "hi"})
        assert out["ok"] and out["truncated"] is True and out["answer"] == "Local…"
    finally:
        monkeypatch.delenv("LIMIT_AI_MODEL_PROMPT_CHARS", raising=False)
        monkeypatch.delenv("LIMIT_AI_MODEL_REPLY_CHARS", raising=False)
        get_limits().reload()


def test_unknown_or_disabled_models_fail_honestly():
    out = call("models.ask", {"name": "codex", "prompt": "hi"})
    assert not out["ok"] and out["retryable"] is False and "No AI model called" in out["error"]
    add_local(enabled=False)
    out = call("models.ask", {"name": "llama", "prompt": "hi"})
    assert not out["ok"] and out["unavailable"] is True


def test_api_errors_are_reported_without_the_key(monkeypatch, registry):
    from app.services import safe_http

    async def denied(method, url, **kw):
        body = {"error": {"message": "invalid key sk-test-cloud-key"}}
        return safe_http.SafeResponse(401, {}, json.dumps(body).encode(), url)

    add_cloud()
    monkeypatch.setattr(safe_http, "safe_request", denied)
    from app.services import model_registry as reg

    async def run():
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            entry = await reg.find_entry(db, "GPT")
        return await reg.ask_api(entry, "hi")

    out = asyncio.run(run())
    assert not out["ok"] and "HTTP 401" in out["error"] and "sk-test" not in json.dumps(out)


# ============================================================================ CLI models (device mocked)
@pytest.fixture
def fake_device(monkeypatch):
    from app.skills import models_tools

    calls: list[dict[str, Any]] = []

    async def run_on_device(c, ref, action, args, via):
        calls.append({"ref": ref, "action": action, "args": args, "via": via})
        return {"ok": True, "done": True, "answer": "CLI finished", "device": "Gaming PC", "log": ["Tool: Edit x"]}

    monkeypatch.setattr(models_tools, "run_on_device", run_on_device)
    return calls


def _approve_and_run(auth_client, approval_id: int) -> list[str]:
    r = auth_client.post(f"/api/approvals/{approval_id}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    return drain_jobs(500)


def test_claude_code_runs_on_the_device_only_after_approval(auth_client, fake_device):
    add(name="Claude Code", aliases=["claude"], kind="cli", command="claude -p", prompt_via="stdin",
        folder=r"C:\work", device="Gaming PC", timeout_s=300)
    chat_id = new_chat()
    out = call("models.ask", {"name": "claude code", "prompt": PROMPT}, ctx(chat_id=chat_id))
    assert out["pending_approval"] and fake_device == []
    appr = approval(out["approval_id"])
    assert appr.risk == "high" and appr.preview["text"] == PROMPT and "Gaming PC" in appr.summary
    _approve_and_run(auth_client, appr.id)
    assert len(fake_device) == 1
    sent = fake_device[0]
    assert sent["action"] == "claude_code" and sent["ref"] == "Gaming PC" and sent["via"] == appr.id
    assert sent["args"] == {"folder": r"C:\work", "instruction": PROMPT, "timeout_s": 300}
    msgs = [m for m in chat_messages(chat_id) if m.role == "assistant"]
    assert "CLI finished" in msgs[-1].content


def test_other_clis_send_one_argv_element_through_run_cli(auth_client, fake_device, monkeypatch):
    from app.services import devices as dsvc

    add(name="Codex", aliases=["codex"], kind="cli", command="codex exec {prompt}", folder="/home/me/work",
        device="Laptop")
    out = call("models.ask", {"name": "codex", "prompt": "hi"})
    assert not out["ok"] and out["unavailable"] is True and "run_cli" in out["error"]  # the agent lacks it today

    monkeypatch.setitem(dsvc.ACTIONS, "run_cli", object())
    out = call("models.ask", {"name": "codex", "prompt": PROMPT, "folder": "/home/me/work/api"})
    assert out["pending_approval"]
    _approve_and_run(auth_client, out["approval_id"])
    sent = fake_device[0]
    assert sent["action"] == "run_cli" and sent["args"]["argv"] == ["codex", "exec", PROMPT]
    assert sent["args"]["folder"] == "/home/me/work/api" and "stdin" not in sent["args"]


def test_cli_folders_stay_inside_the_allowed_folder(fake_device, monkeypatch):
    from app.services import devices as dsvc

    monkeypatch.setitem(dsvc.ACTIONS, "run_cli", object())
    add(name="Codex", aliases=["codex"], kind="cli", command="codex exec {prompt}", folder=r"C:\work")
    from app.skills import models_tools

    async def run(folder):
        entry = type("E", (), {"command": ["codex", "exec", "{prompt}"], "prompt_via": "arg", "folder": r"C:\work",
                               "name": "Codex", "timeout_s": 60, "device": "PC"})()
        return await models_tools._ask_cli(ctx(), entry, "hi", folder, via=1)

    assert not asyncio.run(run(r"C:\workshop"))["ok"]
    assert not asyncio.run(run(r"C:\Windows"))["ok"]
    assert asyncio.run(run(r"c:\WORK\api"))["ok"]  # Windows paths compare case-insensitively
    assert fake_device and fake_device[-1]["args"]["folder"] == r"c:\WORK\api"
    assert models_tools._inside("/home/me/work/a", "/home/me/work")
    assert not models_tools._inside("/home/me", "/home/me/work")


def test_app_models_report_not_available_without_device_operate(monkeypatch):
    from app.skills.tools import TOOLS

    monkeypatch.delitem(TOOLS, "device.operate", raising=False)
    add(name="ChatGPT app", aliases=["chatgpt desktop"], kind="app", app="ChatGPT", device="this device")
    out = call("models.ask", {"name": "chatgpt desktop", "prompt": "hi"})
    assert not out["ok"] and out["unavailable"] is True and "not available yet" in out["error"]
    listed = call("models.list", {})["models"][0]
    assert listed["available"] is False and listed["needs_approval"] is True


# ============================================================================ the skill
def test_the_skill_passes_integrity_and_is_locked():
    import hashlib
    from pathlib import Path

    from app.skills import integrity

    path = Path(__file__).resolve().parents[1] / "skills" / "builtin" / "model-delegation.md"
    data = path.read_bytes()
    report = integrity.verify(data, filename=path.name, builtin=True)
    assert report.ok, report.to_dict()["errors"]
    assert set(report.manifest["tools"]) == {"models.list", "models.ask"}
    lock = json.loads((Path(__file__).resolve().parents[1] / "app" / "skills" / "builtin.lock.json")
                      .read_text(encoding="utf-8"))["skills"]
    assert lock["model-delegation"]["sha256"] == hashlib.sha256(data).hexdigest() == report.checksum


@pytest.mark.parametrize("text,phrase,expected", [
    ("ask codex to write a haiku about rain", "codex", "write a haiku about rain"),
    ("Can you please tell Codex: fix the failing test", "Codex", "fix the failing test"),
    ("Have the local llama summarise these notes: ship on Friday", "local llama",
     "summarise these notes: ship on Friday"),
    ("What is the capital of Peru? Compare with Gemini", "Gemini", "What is the capital of Peru?"),
    ("translate 'good morning' to French using gemini", "gemini", "translate 'good morning' to French"),
    ("send this to codex: refactor utils.py", "codex", "refactor utils.py"),
])
def test_the_handler_extracts_the_task(text, phrase, expected):
    from app.skills.handlers.model_delegation import extract_prompt

    assert extract_prompt(text, phrase) == expected


def test_the_skill_handler_delegates_and_lists(registry):
    from app.skills.registry import get_handler

    add_local()
    handler = get_handler("model-delegation")
    assert handler is not None
    out = asyncio.run(handler(ctx(), {"request": "ask the local llama to say hi in French"}))
    assert out["ok"] and out["answer"] == "Local answer: hello"
    assert registry["local"][-1]["body"]["messages"][0]["content"] == "say hi in French"
    listed = asyncio.run(handler(ctx(), {"request": "Which other AI models can you command?"}))
    assert listed["count"] == 1 and listed["models"][0]["name"] == "Local llama"
    unknown = asyncio.run(handler(ctx(), {"request": "ask the oracle to say hi"}))
    assert not unknown["ok"] and "Local llama" in unknown["error"]
    filled = asyncio.run(handler(ctx(), {"request": "ask llama to say hi", "model": "llama",
                                         "prompt": "ask llama to say hi"}))
    assert filled["ok"] and registry["local"][-1]["body"]["messages"][0]["content"] == "say hi"


def test_a_chat_request_runs_the_skill_end_to_end(auth_client, fake_llm, skills_dir, registry):
    """"ask the local llama to …" in a chat: the planner picks the skill, its handler asks the local model (no
    dialog) and the reply comes back in the chat."""
    from app.skills import loader
    from tests.test_planner_flow import assistants, new_chat, plan, send
    from tests.test_skills_support import copy_builtin, run

    copy_builtin(skills_dir, "model-delegation")
    run(loader.startup_sync())
    add_local()
    fake_llm.json_reply = plan(mode="skill", skill="model-delegation",
                               inputs={"model": "local llama", "prompt": "say hi in French"})
    fake_llm.reply = "The local llama answered: Local answer: hello"
    chat_id = new_chat(auth_client)
    send(auth_client, chat_id, "ask the local llama to say hi in French")
    drain_jobs(500)
    assert registry["local"] and registry["local"][-1]["body"]["messages"][0]["content"] == "say hi in French"
    assert registry["cloud"] == []
    reply = assistants(auth_client, chat_id)[-1]
    assert reply["status"] == "done" and reply["content"]


def test_the_planner_acts_on_requests_that_name_a_registered_model():
    from app.services.planner import INTENT_TOOLS, detect_intents
    from app.skills.models_tools import refresh_gate

    assert INTENT_TOOLS["delegate"] == ["models.ask", "models.list"]
    refresh_gate([])
    assert "delegate" not in detect_intents("ask codex to add type hints to utils.py").intents
    add(name="Codex", aliases=["codex"], kind="cli", command="codex exec {prompt}", folder=r"C:\work")
    add_local()
    for text in ("ask codex to add type hints to utils.py", "Have the local llama summarise these notes",
                 "What is the capital of Peru? Compare it with llama", "translate this to French using the local llama",
                 "Which AI models can you command?"):
        found = detect_intents(text)
        assert "delegate" in found.intents and found.actionable, text
    for text in ("ask my mum to call me back", "use the codexes in the library", "llamas are cute"):
        assert "delegate" not in detect_intents(text).intents, text


def test_the_handler_strips_whichever_name_the_request_used(registry):
    from app.skills.registry import get_handler

    add_local()
    handler = get_handler("model-delegation")
    out = asyncio.run(handler(ctx(), {"request": "ask llama to list three fruits", "model": "Local llama",
                                      "prompt": "ask llama to list three fruits"}))
    assert out["ok"] and registry["local"][-1]["body"]["messages"][0]["content"] == "list three fruits"
    empty = asyncio.run(handler(ctx(), {"request": "ask the local llama"}))
    assert not empty["ok"] and "What should Local llama do" in empty["error"] and len(registry["local"]) == 1
