"""Shared fixtures for the coding-agent tests (imported by the other tests/test_code_*.py modules) + smoke tests.

* ``code_client`` - logged-in client; clears the Files module's integrity block (files written into project
  folders by these tests are not registered with the Files module).
* ``make_project(name, files)`` - a Project row + folder (created directly, so the global project limit shared by
  every test module never interferes), removed again after the test.
* ``code_llm`` - a fake LLM that answers per prompt: plans, coder change sets (a queue), design/compare, chat text.
* ``fake_sandbox`` - records sandbox runs and returns configured results (no Docker in tests).
* ``gate_go`` - library gate without network: every dependency is "go" unless configured otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import api_headers

_CREATED: list[tuple[int, Path]] = []


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(scope="module", autouse=True)
def _restore_legal_acceptance():
    """Logging in accepts the legal notice; restore it so test-module order never matters."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.user import User

    async def read() -> dict[int, Any]:
        async with get_sessionmaker()() as db:
            return {u.id: u.legal_accepted for u in (await db.execute(select(User))).scalars().all()}

    async def write(before: dict[int, Any]) -> None:
        async with get_sessionmaker()() as db:
            for u in (await db.execute(select(User))).scalars().all():
                u.legal_accepted = before.get(u.id)
            await db.commit()

    before: dict[int, Any] = {}
    with contextlib.suppress(Exception):  # tables may not exist yet in the first module of a session
        before = run(read())
    yield
    with contextlib.suppress(Exception):
        run(write(before))


@pytest.fixture
def code_client(auth_client):
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    return auth_client


def _cleanup_project(project_id: int, folder: Path) -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.chat import Project
    from app.models.code_models import CodeChangeSet, CodeRun, CodeTaskEvent, CodeVersion
    from app.models.memory import Memory
    from app.models.system import CodeTask
    from app.services.code import versions

    async def go() -> None:
        async with get_sessionmaker()() as db:
            for model in (CodeVersion, CodeChangeSet, CodeTaskEvent, CodeRun, CodeTask):
                await db.execute(delete(model).where(model.project_id == project_id))
            await db.execute(delete(Memory).where(Memory.source == f"project:{project_id}"))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.commit()

    with contextlib.suppress(Exception):
        run(go())
    versions.remove_project_data(project_id)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def make_project():
    from app.db.init_db import create_all
    from app.db.session import get_sessionmaker
    from app.models.chat import Project
    from app.services.code.paths import project_root

    run(create_all())  # tests that do not start the app still need the tables
    made: list[tuple[int, Path]] = []

    def factory(name: str | None = None, files: dict[str, str | bytes] | None = None) -> dict[str, Any]:
        slug = f"t-{uuid.uuid4().hex[:10]}"
        name = name or slug

        async def create() -> int:
            async with get_sessionmaker()() as db:
                p = Project(name=name, slug=slug)
                db.add(p)
                await db.commit()
                return p.id

        pid = run(create())
        base = project_root(slug)
        for rel, content in (files or {}).items():
            target = base / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_bytes(content.encode("utf-8"))
        made.append((pid, base))
        return {"id": pid, "slug": slug, "name": name, "base": base}

    yield factory
    for pid, base in made:
        _cleanup_project(pid, base)


class CodeLLM:
    """Routes fake answers by the system prompt of each call."""

    def __init__(self) -> None:
        self.plan: dict[str, Any] = {"summary": "Fix the add function", "steps": ["edit app.py", "run tests"],
                                     "files": [{"path": "app.py", "action": "modify"}], "libraries": [],
                                     "tests": ["python -m pytest -q"]}
        self.changes: list[Any] = []
        self.design: dict[str, Any] = {"layout": "one column", "components": ["header"], "colors": ["#ffffff"]}
        self.compare: dict[str, Any] = {"match": True, "score": 95, "differences": []}
        self.text = "- Fixed add()\n- Tests pass"
        self.calls: list[dict[str, Any]] = []

    def coder_reply(self) -> Any:
        if not self.changes:
            raise ValueError("no coder reply configured")
        return self.changes.pop(0) if len(self.changes) > 1 else self.changes[0]


@pytest.fixture
def code_llm(monkeypatch) -> CodeLLM:
    from app.services import llm_router
    from app.services.code import prompts as P
    from app.services.llm_router import LLMResult

    fake = CodeLLM()

    async def json_call(self, messages, *, schema=None, route="general", effort="medium", retries=1,
                        max_tokens=None, log=None, fix=None):
        system = messages[0]["content"] if messages and isinstance(messages[0].get("content"), str) else ""
        fake.calls.append({"route": route, "system": system[:60], "messages": messages})
        if system.startswith(P.PLANNER_SYSTEM[:40]):
            return json.loads(json.dumps(fake.plan))
        if system.startswith(P.DESIGN_SYSTEM[:40]):
            return dict(fake.design)
        if system.startswith(P.COMPARE_SYSTEM[:40]):
            return dict(fake.compare)
        return {"findings": []}

    async def stream(self, messages, *, route="general", effort="medium", max_tokens=None, temperature=None,
                     json_mode=False, on_provider=None, log=None):
        fake.calls.append({"route": route, "system": str(messages[0].get("content"))[:60], "messages": messages})
        said, who = fake.text, "fake"
        if str(messages[0].get("content")).startswith(P.CODER_SYSTEM[:40]):
            said = fake.coder_reply()  # text as the model writes it, or a dict for the JSON form it may still use
            if isinstance(said, Exception):
                raise said
            if isinstance(said, dict):
                who, said = said.get("_provider", who), json.dumps({k: v for k, v in said.items() if k != "_provider"})
        if on_provider:
            res = on_provider(LLMResult("", who, who, 1, False, effort, False))
            if asyncio.iscoroutine(res):
                await res
        yield said

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    return fake


class FakeSandbox:
    def __init__(self) -> None:
        self.runs: list[str] = []
        self.results: list[Any] = []

    def next(self, command: str) -> Any:
        from app.services.code.sandbox import RunResult

        self.runs.append(command)
        if self.results:
            spec = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        else:
            spec = ("ok", 0, "1 passed")
        status, code, output = spec
        return RunResult(status, code, output, 12, "python:3.13-slim", command)


@pytest.fixture
def fake_sandbox(monkeypatch) -> FakeSandbox:
    from app.services.code import sandbox

    fake = FakeSandbox()

    async def run_command(base, command, *, timeout=180, say=None, on_line=None):
        return fake.next(command)

    monkeypatch.setattr(sandbox, "run_command", run_command)
    return fake


@pytest.fixture
def gate_go(monkeypatch) -> dict[str, Any]:
    """gate.check without network: 'go' for everything except names listed in the returned dict."""
    from app.services.code import gate

    rules: dict[str, dict[str, Any]] = {}

    async def check(deps):
        out = []
        for d in deps:
            rule = rules.get(d.name.lower())
            if rule:
                out.append(gate.Verdict(d.ecosystem, d.name, d.version, source=d.source, **rule))
            else:
                out.append(gate.Verdict(d.ecosystem, d.name, d.version, "go", "no known advisories",
                                        source=d.source))
        return out

    monkeypatch.setattr(gate, "check", check)
    return rules


def project_api(client, pid: int) -> str:
    return f"/api/code/projects/{pid}"


# ---------------------------------------------------------------------------------------- smoke tests
def test_code_pages_render(code_client, make_project):
    p = make_project("Pages", {"app.py": "print('hi')\n"})
    for url in ("/code", f"/code/p/{p['id']}", f"/code/p/{p['id']}/editor", f"/code/p/{p['id']}/history",
                f"/code/p/{p['id']}/vulns"):
        r = code_client.get(url, headers={"accept": "text/html"})
        assert r.status_code == 200, (url, r.status_code)
        assert "nonce-" in r.headers["content-security-policy"]
        assert "No warranty" in r.text  # disclaimer on every page
        assert "onclick=" not in r.text and " style=\"" not in r.text  # strict CSP: no inline handlers/styles


def test_code_api_requires_login_and_csrf(client, make_project):
    p = make_project("Anon")
    r = client.get(f"/api/code/projects/{p['id']}/tasks", headers={"accept": "application/json"})
    assert r.status_code == 401
    r = client.get("/code", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (302, 303, 307) and "/auth/login" in r.headers["location"]


def test_code_post_without_csrf_is_refused(code_client, make_project):
    p = make_project("Csrf")
    r = code_client.post(f"/api/code/projects/{p['id']}/tasks", json={"prompt": "hello there"},
                         headers={"accept": "application/json", "origin": "http://testserver"})
    assert r.status_code == 403
    h = api_headers(code_client)
    r = code_client.get(f"/api/code/projects/{p['id']}/tasks", headers=h)
    assert r.status_code == 200 and r.json()["items"] == []
