# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Bug Hunt cloud reviewers (Claude / OpenAI-compatible): offered only with an API key, used only for a run the
user picked them for with consent, requests through the safe HTTP helper (faked here), usage recorded; the
AI usage & cost panel (Claude prices in one constant, local models free, recommendations)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr

from tests.conftest import api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    code_llm,
    make_project,
    run,
)

APP_PY = "import os\n\n\ndef handler(name):\n    os.system('echo ' + name)\n    return name\n"
FINDINGS = {"findings": [{"file": "app.py", "line": 5, "severity": "high", "title": "Command injection",
                          "description": "user input reaches os.system", "fix": "use subprocess with a list"}]}


class FakeCloud:
    """api.anthropic.com and an OpenAI-compatible host, faked at safe_http.safe_request."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.claude_status = 200
        self.refuse = False

    async def __call__(self, method, url, *, headers=None, data=None, json_body=None, timeout=20.0, max_bytes=0,
                       allow_private=False, follow_redirects=True):
        from app.services.safe_http import SafeResponse

        host = urlsplit(url).hostname
        self.calls.append({"method": method, "url": url, "host": host, "headers": dict(headers or {}),
                           "json": json_body, "follow_redirects": follow_redirects})
        if host == "api.anthropic.com":
            if self.claude_status != 200:
                body = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
                return SafeResponse(self.claude_status, {"content-type": "application/json"},
                                    json.dumps(body).encode(), url)
            body = {"id": "msg_1", "type": "message", "role": "assistant", "model": json_body["model"],
                    "stop_reason": "refusal" if self.refuse else "end_turn",
                    "content": [{"type": "thinking", "thinking": ""},
                                {"type": "text", "text": "Here you go:\n" + json.dumps(FINDINGS)}],
                    "usage": {"input_tokens": 1200, "output_tokens": 300}}
            return SafeResponse(200, {"content-type": "application/json"}, json.dumps(body).encode(), url)
        body = {"id": "c1", "model": json_body["model"], "usage": {"prompt_tokens": 900, "completion_tokens": 150},
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(FINDINGS)}}]}
        return SafeResponse(200, {"content-type": "application/json"}, json.dumps(body).encode(), url)


@pytest.fixture(autouse=True)
def _forget_usage_rows():
    """Every ai_usage row and bug hunt written during a test here is deleted afterwards: the System page statistics
    (and their tests) aggregate the shared table, and SQLite may give a later project the same id."""
    from sqlalchemy import delete, func, select

    from app.db.init_db import create_all
    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeBugHunt
    from app.models.system import AiUsage

    async def newest() -> tuple[int, int]:
        await create_all()
        async with get_sessionmaker()() as db:
            return (int((await db.execute(select(func.max(AiUsage.id)))).scalar() or 0),
                    int((await db.execute(select(func.max(CodeBugHunt.id)))).scalar() or 0))

    async def forget(after: tuple[int, int]) -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(AiUsage).where(AiUsage.id > after[0]))
            await db.execute(delete(CodeBugHunt).where(CodeBugHunt.id > after[1]))
            await db.commit()

    start = run(newest())
    yield
    run(forget(start))


def _run_job(job_id: str | None) -> None:
    """Run exactly this queued job (the shared drain helper would also run jobs other modules left queued)."""
    from app.services import queue
    from app.services.bg import wait_all

    async def go() -> None:
        job = await queue._claim(job_id, "test-worker")
        if job is not None:
            await queue.run_job(job, "test-worker")
        await wait_all()

    assert job_id
    run(go())


@pytest.fixture
def cloud(monkeypatch):
    from app.services import safe_http

    fake = FakeCloud()
    monkeypatch.setattr(safe_http, "safe_request", fake)
    return fake


def _keys(monkeypatch, *, claude: bool = False, openai: str | None = None) -> None:
    from app.core.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "ANTHROPIC_API_KEY", SecretStr("sk-ant-test-key") if claude else None)
    monkeypatch.setattr(s, "ANTHROPIC_MODEL", "claude-opus-5-5")
    monkeypatch.setattr(s, "OPENAI_API_KEY", SecretStr("sk-openai-test-key") if openai else None)
    monkeypatch.setattr(s, "OPENAI_BASE_URL", openai or "https://api.openai.com/v1")
    monkeypatch.setattr(s, "OPENAI_MODEL", "gpt-test-mini")


def _hunt(client, pid: int, route: str, consent: bool = False) -> Any:
    return client.post(f"/api/code/projects/{pid}/bughunts", json={"route": route, "use_llm": True,
                                                                   "cloud_consent": consent},
                       headers=api_headers(client))


def _usage_rows(provider: str) -> list[Any]:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.system import AiUsage

    async def go() -> list[Any]:
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(AiUsage).where(AiUsage.provider == provider,
                                                                AiUsage.route == "bughunt")
                                          .order_by(AiUsage.id))).scalars().all())

    return run(go())


def test_cloud_reviewers_are_hidden_without_keys(code_client, make_project, monkeypatch, cloud):
    _keys(monkeypatch)
    p = make_project("NoKeys", {"app.py": APP_PY})
    page = code_client.get(f"/code/p/{p['id']}/bughunt", headers={"accept": "text/html"})
    assert page.status_code == 200 and "cloud_claude" not in page.text and "cloud_openai" not in page.text
    r = _hunt(code_client, p["id"], "cloud_claude", consent=True)
    assert r.status_code == 400 and "not configured" in r.json()["detail"]
    assert cloud.calls == []


def test_claude_review_needs_consent_and_records_usage(code_client, make_project, monkeypatch, cloud, code_llm):
    _keys(monkeypatch, claude=True)
    before = len(_usage_rows("claude"))
    p = make_project("Claude", {"app.py": APP_PY})
    page = code_client.get(f"/code/p/{p['id']}/bughunt", headers={"accept": "text/html"})
    assert 'value="cloud_claude" data-cloud="1"' in page.text and "Claude (claude-opus-5-5)" in page.text
    assert " style=\"" not in page.text
    refused = _hunt(code_client, p["id"], "cloud_claude")
    assert refused.status_code == 400 and "consent" in refused.json()["detail"]
    assert cloud.calls == []  # nothing was sent before the user agreed
    hunt = _hunt(code_client, p["id"], "cloud_claude", consent=True)
    assert hunt.status_code == 200, hunt.text
    _run_job(hunt.json()["job_id"])
    done = code_client.get(f"/api/code/bughunts/{hunt.json()['id']}", headers=api_headers(code_client)).json()
    assert done["status"] == "done" and done["cloud"] is True
    assert "Claude (claude-opus-5-5, cloud)" in done["route_label"]
    assert any(f["source"] in ("ai", "rule+ai") and f["line"] == 5 for f in done["findings"]), done["findings"]
    call = next(c for c in cloud.calls if c["host"] == "api.anthropic.com")
    assert call["headers"]["x-api-key"] == "sk-ant-test-key" and call["headers"]["anthropic-version"] == "2023-06-01"
    assert call["headers"]["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert call["json"]["fallbacks"] == "default" and call["json"]["model"] == "claude-opus-5-5"
    assert "temperature" not in call["json"] and call["json"]["system"].startswith("You are a senior")
    assert "app.py" in call["json"]["messages"][0]["content"] and call["follow_redirects"] is False
    assert not [c for c in code_llm.calls if "senior application-security" in c["system"]]  # no local model used
    rows = _usage_rows("claude")[before:]
    assert rows and rows[-1].ok and rows[-1].tokens_in == 1200 and rows[-1].tokens_out == 300
    assert rows[-1].model == "claude-opus-5-5"


def test_local_review_never_contacts_the_cloud(code_client, make_project, monkeypatch, cloud, code_llm):
    _keys(monkeypatch, claude=True, openai="https://llm.example.com/v1")
    p = make_project("Local", {"app.py": APP_PY})
    hunt = _hunt(code_client, p["id"], "code")
    assert hunt.status_code == 200
    _run_job(hunt.json()["job_id"])
    assert cloud.calls == []


def test_openai_compatible_reviewer(code_client, make_project, monkeypatch, cloud, code_llm):
    _keys(monkeypatch, openai="https://llm.example.com/v1")
    before = len(_usage_rows("openai"))
    p = make_project("OpenAI", {"app.py": APP_PY})
    page = code_client.get(f"/code/p/{p['id']}/bughunt", headers={"accept": "text/html"})
    assert 'value="cloud_openai"' in page.text and "llm.example.com" in page.text and "cloud_claude" not in page.text
    hunt = _hunt(code_client, p["id"], "cloud_openai", consent=True)
    assert hunt.status_code == 200, hunt.text
    _run_job(hunt.json()["job_id"])
    done = code_client.get(f"/api/code/bughunts/{hunt.json()['id']}", headers=api_headers(code_client)).json()
    assert done["status"] == "done" and any(f["line"] == 5 for f in done["findings"])
    call = cloud.calls[-1]
    assert call["url"] == "https://llm.example.com/v1/chat/completions"
    assert call["headers"]["authorization"] == "Bearer sk-openai-test-key"
    assert call["json"]["model"] == "gpt-test-mini" and call["json"]["max_tokens"] > 0
    assert "max_completion_tokens" not in call["json"]
    rows = _usage_rows("openai")[before:]
    assert rows and rows[-1].tokens_in == 900 and rows[-1].tokens_out == 150


def test_openai_host_uses_max_completion_tokens():
    from app.services.code import cloud_llm

    calls: list[dict[str, Any]] = []

    async def fake(method, url, **kw):
        from app.services.safe_http import SafeResponse

        calls.append(kw["json_body"])
        body = {"choices": [{"message": {"content": json.dumps(FINDINGS)}}], "usage": {}}
        return SafeResponse(200, {}, json.dumps(body).encode(), url)

    import app.services.safe_http as safe_http
    from app.core.config import get_settings

    s = get_settings()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(safe_http, "safe_request", fake)
        mp.setattr(s, "OPENAI_API_KEY", SecretStr("k"))
        mp.setattr(s, "OPENAI_BASE_URL", "https://api.openai.com/v1")
        data = run(cloud_llm.review_json(cloud_llm.ROUTE_OPENAI, "sys", "user", max_tokens=123))
    assert data == FINDINGS and calls[0]["max_completion_tokens"] == 123 and "max_tokens" not in calls[0]


def test_rejected_key_ends_the_ai_review_cleanly(code_client, make_project, monkeypatch, cloud):
    _keys(monkeypatch, claude=True)
    cloud.claude_status = 401
    p = make_project("BadKey", {"app.py": APP_PY})
    hunt = _hunt(code_client, p["id"], "cloud_claude", consent=True)
    _run_job(hunt.json()["job_id"])
    done = code_client.get(f"/api/code/bughunts/{hunt.json()['id']}", headers=api_headers(code_client)).json()
    assert done["status"] == "done" and "rejected the API key" in done["llm_note"]
    assert all(f["source"].startswith("rule") for f in done["findings"])  # the rule findings are still there


def test_a_declined_review_is_not_a_finding():
    from app.services.code import cloud_llm

    fake = FakeCloud()
    fake.refuse = True
    import app.services.safe_http as safe_http
    from app.core.config import get_settings

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(safe_http, "safe_request", fake)
        mp.setattr(get_settings(), "ANTHROPIC_API_KEY", SecretStr("k"))
        with pytest.raises(cloud_llm.CloudAnswerError, match="declined"):
            run(cloud_llm.review_json(cloud_llm.ROUTE_CLAUDE, "sys", "user"))


# ------------------------------------------------------------------ usage & cost
def test_claude_prices_live_in_one_constant():
    from app.services.code import usage

    assert usage.claude_price("claude-opus-5-5") == (4.0, 20.0)
    assert usage.claude_price("claude-sonnet-5-5") == (2.0, 10.0)
    assert usage.claude_price("claude-haiku-5-5") == (0.10, 0.50)
    assert usage.claude_price("claude-opus-5-5-20270101") == (4.0, 20.0)  # dated ids use their family's price
    assert usage.claude_price("claude-unknown-1") is None and usage.claude_price("") is None
    assert usage.cost_usd("claude", "claude-opus-5-5", 1_000_000, 100_000) == 6.0
    assert usage.cost_usd("docker_qwen", "qwen", 10**9, 10**9) == 0.0
    assert usage.cost_usd("openai", "gpt-test", 1000, 1000) is None


def test_usage_api_per_provider_with_cost(code_client):
    from app.db.session import get_sessionmaker
    from app.models.system import AiUsage

    tag = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)

    async def add() -> None:
        async with get_sessionmaker()() as db:
            rows = [("docker_qwen", f"qwen-{tag}", "code", True, 900, 300),
                    ("docker_qwen", f"qwen-{tag}", "code", False, 0, 0),
                    ("claude", f"claude-opus-5-5-{tag}", "bughunt", True, 1_000_000, 100_000),
                    ("openai", f"gpt-{tag}", "bughunt", True, 500, 50),
                    ("gateway", f"gemma-{tag}", "general", True, 100, 10)]
            for provider, model, route, ok, t_in, t_out in rows:
                db.add(AiUsage(provider=provider, model=model, route=route, ok=ok, latency_ms=2000, tokens_in=t_in,
                               tokens_out=t_out, kind="chat", created_at=now))
            db.add(AiUsage(provider="docker_qwen", model=f"qwen-{tag}", route="code", ok=True, latency_ms=5,
                           kind="probe", created_at=now))  # health checks are not counted
            await db.commit()

    run(add())
    h = api_headers(code_client)
    data = code_client.get("/api/code/usage?days=7", headers=h).json()
    mine = {p["model"]: p for p in data["providers"] if tag in (p["model"] or "")}
    qwen = mine[f"qwen-{tag}"]
    assert qwen["calls"] == 2 and qwen["failed"] == 1 and qwen["cost_usd"] == 0.0 and qwen["cpu"] is True
    assert mine[f"claude-opus-5-5-{tag}"]["cost_usd"] == 6.0 and mine[f"claude-opus-5-5-{tag}"]["local"] is False
    assert mine[f"gpt-{tag}"]["cost_usd"] is None
    assert f"gemma-{tag}" not in mine  # the planner's "general" calls are not in the coding scope
    assert data["total"]["cost_usd"] >= 6.0 and data["total"]["cost_unknown"] >= 1
    assert data["pricing"]["claude_per_mtok"]["claude-opus-5-5"] == {"input": 4.0, "output": 20.0}
    everything = code_client.get("/api/code/usage?days=7&scope=all", headers=h).json()
    assert any(p["model"] == f"gemma-{tag}" for p in everything["providers"])
    assert code_client.get("/api/code/usage?scope=nope", headers=h).status_code == 400


def test_recommendations():
    from app.services.code import usage

    tasks = {"by_effort": {"low": {"done": 1, "failed": 0, "total": 1}, "medium": {"done": 8, "failed": 1, "total": 9},
                           "high": {"done": 1, "failed": 3, "total": 4}, "max": {"done": 0, "failed": 0, "total": 0}}}
    providers = [{"provider": "docker_qwen", "label": "Qwen3-Coder 30B (Docker)", "cpu": True, "calls": 30, "ok": 20,
                  "failed": 10, "avg_latency_ms": 9000, "cost_usd": 0.0},
                 {"provider": "claude", "label": "Claude (cloud)", "cpu": False, "calls": 4, "ok": 4, "failed": 0,
                  "avg_latency_ms": 70_000, "cost_usd": 0.42}]
    tips = usage.recommendations(providers, tasks, days=7)
    text = "\n".join(tips)
    assert "Most tasks finished at medium effort (8 of 10 finished tasks)" in text
    assert "High effort failed 3 of 4 times" in text
    assert "CPU Docker models answered 88%" in text
    assert "failed 10 of 30 calls" in text and "took 70 s per answer" in text and "$0.42" in text
    assert usage.recommendations([], {"by_effort": {}}, days=1) == ["No coding AI calls in the last 1 day(s)."]


# ------------------------------------------------------------------ "a slower model is answering"
def test_provider_info_marks_cpu_models_and_fallbacks():
    from app.services.code import usage

    qwen = usage.provider_info("docker_qwen", "code")
    assert qwen["cpu"] is True and qwen["fallback"] is False  # Docker Qwen is the first coder for low/medium
    gemma = usage.provider_info("docker_gemma", "general")
    assert gemma["cpu"] is True and gemma["fallback"] is True  # the gateway Gemma should have answered
    gateway = usage.provider_info("gateway", "general")
    assert gateway["cpu"] is False and gateway["fallback"] is False
    assert usage.provider_info(None) is None and usage.provider_info("nope") is None


def test_task_records_the_slower_model_and_tells_every_device(code_client, make_project, code_llm, monkeypatch):
    from app.services import queue

    events: list[tuple[str, dict[str, Any]]] = []
    real, real_log = queue.emit_user, queue.log_activity

    async def spy(user_id, event, data):
        events.append((event, data))
        await real(user_id, event, data)

    async def spy_log(message, **kw):
        events.append(("terminal", {"message": message, **kw}))
        await real_log(message, **kw)

    monkeypatch.setattr(queue, "emit_user", spy)
    monkeypatch.setattr(queue, "log_activity", spy_log)
    code_llm.plan = {**code_llm.plan, "_provider": "docker_gemma"}
    code_llm.changes = [{"files": [{"path": "app.py", "content": "def add(a, b):\n    return a + b\n"}],
                         "commands": [], "done": True, "_provider": "docker_qwen"}]
    p = make_project("Slow", {"app.py": "def add(a, b):\n    return a - b\n"})
    task = code_client.post(f"/api/code/projects/{p['id']}/tasks", json={"prompt": "fix add", "effort": "high"},
                            headers=api_headers(code_client)).json()
    _run_job(task["job_id"])
    shown = code_client.get(f"/api/code/tasks/{task['id']}", headers=api_headers(code_client)).json()
    assert shown["status"] == "awaiting", shown
    prov = shown["provider"]
    assert prov["provider"] == "docker_qwen" and prov["slow"] is True and prov["role"] == "code"
    assert prov["effort_capped"] is True and prov["project_id"] == p["id"] and prov["task_id"] == task["id"]
    notes = [d for e, d in events if e == "job.provider"]
    assert [n["provider"] for n in notes] == ["docker_gemma", "docker_qwen"]
    assert notes[0]["fallback"] is True and notes[0]["role"] == "plan" and all(n["slow"] for n in notes)
    warns = [d for e, d in events if e == "terminal" and "slower model is answering" in str(d.get("message"))]
    assert warns and warns[-1]["level"] == "warn" and "effort is capped at medium" in warns[-1]["message"]
    code_client.post(f"/api/code/tasks/{task['id']}/stop", json={}, headers=api_headers(code_client))


def test_a_local_bug_hunt_never_falls_back_to_claude(monkeypatch):
    """The router's "code" chain ends with Claude when ANTHROPIC_API_KEY is set: a LOCAL review must skip it."""
    import httpx

    from app.services import llm_router
    from app.services.code import bughunt, cloud_llm

    router = llm_router.LLMRouter()  # a private instance: the shared router's breakers are not touched
    router.providers["claude"].enabled = True
    router.providers["claude"].api_key = "sk-ant-test"
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(503, text="down")

    router._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert router.chain("code")[-1].name == "claude"  # the shared chain WOULD reach the cloud
    view = cloud_llm.local_only(router)
    assert "claude" not in [p.name for p in view.chain("code")] and view.providers is router.providers
    monkeypatch.setattr(bughunt, "get_router", lambda: router)
    findings, stats = run(bughunt.ai_review([("app.py", APP_PY)], "code"))
    assert findings == [] and stats["unavailable"] and "claude" not in stats["unavailable"]
    assert hosts and "api.anthropic.com" not in hosts  # the local models were tried, the cloud never


def test_editor_autocomplete_never_uses_a_cloud_model(monkeypatch):
    """Ghost-text completions run on every typing pause: local models only, even with ANTHROPIC_API_KEY set."""
    import httpx

    from app.services import llm_router
    from app.services.code import autocomplete

    router = llm_router.LLMRouter()
    router.providers["claude"].enabled = True
    router.providers["claude"].api_key = "sk-ant-test"
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(503, text="down")

    router._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(autocomplete, "get_router", lambda: router)
    assert run(autocomplete.complete("def add(a, b):\n    ", "", path="calc.py")) == ""
    assert hosts and "api.anthropic.com" not in hosts
