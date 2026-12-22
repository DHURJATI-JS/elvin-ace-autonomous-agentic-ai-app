"""Repeated tasks -> skills: signatures, similarity counting, the suggestion after 3 similar requests (approval with
the steps of a successful run), the skill builder pipeline and the final approval of the test report."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_planner_flow import TEXT, assistants, new_chat, plan, send, step
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    clamav,
    ensure_db,
    register_tool,
    run,
    skills_dir,
)


@pytest.fixture
def echo_tool(monkeypatch):
    calls = []

    async def echo(ctx, text: str) -> dict:
        calls.append(text)
        return {"ok": True, "echo": text}

    async def keep(ctx, text: str) -> dict:
        return {"ok": True, "kept": text}

    register_tool(monkeypatch, "t.echo", echo, TEXT)
    register_tool(monkeypatch, "t.keep", keep, TEXT)
    return calls


def test_signature_ignores_fillers_and_word_forms():
    from app.services.task_patterns import signature_of

    a = signature_of("Please upload this folder to GitHub as a repo", ["github"])
    b = signature_of("upload the folder to github as a repo", ["github"])
    c = signature_of("uploading folders to github as repos", ["github"])
    assert a == b == c
    assert a.startswith("github ::")
    assert signature_of("search the web for cat facts", ["web"]) != a


def test_suggestion_after_three_similar_requests(skills_dir):
    from app.services import task_patterns

    ensure_db()
    steps = [{"id": "s1", "tool": "web.search", "args": {"query": "cat facts"}, "why": "search"},
             {"id": "s2", "tool": "t.echo", "args": {"text": "cat facts"}, "why": "echo"}]
    first = run(task_patterns.observe("search the web for cat facts and echo them", ["web"]))
    assert first["count"] == 1
    assert run(task_patterns.record_success(first["id"], steps)) is None  # only 1 request so far
    second = run(task_patterns.observe("please search the web for cat facts and echo them", ["web"]))
    assert second["id"] == first["id"] and second["count"] == 2
    assert run(task_patterns.record_success(first["id"], steps)) is None
    third = run(task_patterns.observe("search the web for the cat facts and echo them", ["web"]))
    assert third["count"] == 3
    card = run(task_patterns.record_success(third["id"], steps))
    assert card and card["type"] == "skill_suggestion" and card["status"] == "pending" and card["approval_id"]
    page = run(task_patterns.list_patterns())
    row = next(p for p in page["items"] if p["id"] == first["id"])
    assert row["status"] == "suggested" and [s["tool"] for s in row["steps"]] == ["web.search", "t.echo"]
    # never suggested twice
    assert run(task_patterns.maybe_suggest(first["id"])) is None


def test_a_skill_is_only_offered_where_it_adds_something(skills_dir, monkeypatch):
    """One step, or only looking things up, works from a plain sentence: no "turn this into a skill?" for it. The same
    when one installed skill already has every tool of the run."""
    from types import SimpleNamespace

    from app.services.task_patterns import worth_a_skill
    from app.skills import registry

    def steps(*tools):
        return [{"tool": t, "args": {}} for t in tools]

    monkeypatch.setattr(registry, "LOADED", {})
    for single in ("todo.list", "market.quote", "device.list", "todo.add", "image.generate", "notes.add"):
        assert not worth_a_skill(steps(single)) and not worth_a_skill(steps(single, single)), single
    assert not worth_a_skill(steps("web.search", "browser.open", "browser.read"))  # a look-up, however many pages
    assert not worth_a_skill([])
    news = steps("news.latest", "office.create_document", "email.draft")
    assert worth_a_skill(news) and worth_a_skill(steps("web.search", "notes.add"))
    monkeypatch.setattr(registry, "LOADED", {"x": SimpleNamespace(manifest={"tools": ["news.latest", "notes.add"]})})
    assert worth_a_skill(news)
    monkeypatch.setattr(registry, "LOADED", {"x": SimpleNamespace(manifest={"tools": [s["tool"] for s in news]})})
    assert not worth_a_skill(news)


def test_one_step_asked_for_many_times_is_counted_but_never_offered(skills_dir):
    from app.services import task_patterns

    ensure_db()
    text = "show the zebra crossing inventory numbers"
    for _ in range(5):
        pid = run(task_patterns.observe(text, []))["id"]
        assert run(task_patterns.record_success(pid, [{"id": "s1", "tool": "t.echo", "args": {}}])) is None
    row = next(p for p in run(task_patterns.list_patterns())["items"] if p["id"] == pid)
    assert row["status"] == "tracking" and row["count"] == 5 and row["steps"]  # the Skills page can still build it


def test_task_covered_by_a_skill_is_not_suggested(skills_dir):
    from app.services import task_patterns

    ensure_db()
    pid = run(task_patterns.observe("remember that my dentist is Dr Rao", ["memory"]))["id"]
    for _ in range(3):
        run(task_patterns.observe("remember that my dentist is Dr Rao", ["memory"]))
    assert run(task_patterns.record_success(pid, [{"tool": "memory.remember", "args": {}}],
                                            used_skill="memory-keeper")) is None
    row = next(p for p in run(task_patterns.list_patterns(include_done=True))["items"] if p["id"] == pid)
    assert row["status"] == "skill" and row["skill_name"] == "memory-keeper"


def test_deterministic_draft_is_a_valid_skill(echo_tool):
    from app.services import task_patterns
    from app.skills import integrity
    from app.skills import schema as S

    draft = task_patterns.deterministic_draft(
        "echo the cat facts", [{"id": "s1", "tool": "t.echo", "args": {"text": "cat facts"}, "why": "echo it"},
                               {"id": "s2", "tool": "t.echo", "args": {"text": "{{steps.s1.echo}}"}}],
        signature="web :: cat echo fact", count=3)
    manifest, body = task_patterns.assemble(draft, taken_names=set())
    assert manifest["name"].startswith("auto-") and manifest["procedure"][1]["args"]["text"] == "{{steps.s1.echo}}"
    assert manifest["examples"][0]["inputs"] == {"echo_text": "cat facts"}
    report = integrity.verify(S.render_skill_markdown(manifest, body).encode(), filename=f"{manifest['name']}.md",
                              builtin=False)
    assert report.ok, report.to_dict()["errors"]


def test_repeated_chat_task_becomes_a_skill_after_two_approvals(auth_client, fake_llm, echo_tool, skills_dir,
                                                                 clamav):
    from app.skills import registry

    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "cat facts"}, "echo the facts"),
                               step("s2", "t.keep", {"text": "cat facts"}, "keep them"))
    fake_llm.reply = "Here are your cat facts."
    cid = new_chat(auth_client)
    for text in ("search the web for cat facts and echo them", "please search the web for cat facts and echo them",
                 "search the web for the cat facts and echo them"):
        send(auth_client, cid, text)
        drain_jobs()
    third = assistants(auth_client, cid)[-1]
    card = next(c for c in third["meta"]["cards"] if c["type"] == "skill_suggestion")
    assert card["kind"] == "skill.suggest" and card["status"] == "pending"
    h = api_headers(auth_client)
    pending = auth_client.get("/api/approvals?status=pending", headers=h).json()["items"]
    suggestion = next(a for a in pending if a["id"] == card["approval_id"])
    assert "3 times" in suggestion["summary"] and "t.echo" in suggestion["summary"]

    r = auth_client.post(f"/api/approvals/{suggestion['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    drain_jobs()  # skills.build: draft -> ClamAV -> integrity checks -> dry-run -> second approval
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    install = next(a for a in pending if a["kind"] == "skill.install" and a["chat_id"] == cid)
    assert "all checks passed" in install["summary"] and clamav.scanned
    assert not list((skills_dir / "custom").glob("*.md"))  # nothing installed before the user approves

    r = auth_client.post(f"/api/approvals/{install['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    name = r.json()["result"]["skill"]
    assert registry.get_loaded(name) is not None
    assert (skills_dir / "custom" / f"{name}.md").exists()
    patterns = auth_client.get("/api/skills/patterns?all=true", headers=api_headers(auth_client)).json()["items"]
    assert any(p["status"] == "skill" and p["skill_name"] == name for p in patterns)


def test_patterns_api_build_and_dismiss(auth_client, skills_dir):
    from app.services import task_patterns

    pid = run(task_patterns.observe("convert my notes into flashcards for biology", ["notes"]))["id"]
    run(task_patterns.observe("convert my notes into flashcards for biology", ["notes"]))
    h = api_headers(auth_client)
    items = auth_client.get("/api/skills/patterns", headers=h).json()["items"]
    assert any(p["id"] == pid and p["count"] == 2 for p in items)
    assert auth_client.post(f"/api/skills/patterns/{pid}/build", headers=api_headers(auth_client)).status_code == 409
    r = auth_client.post(f"/api/skills/patterns/{pid}/dismiss", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "dismissed"
