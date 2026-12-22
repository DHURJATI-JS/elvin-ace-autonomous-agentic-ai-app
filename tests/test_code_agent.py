# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""The Elvin task flow end to end (fake models, fake sandbox, no network): plan -> gate -> write -> permission dialog
with the exact diff -> journal -> version -> sandbox -> fix/finish; all-or-nothing; deletion needs the password;
partial approval; stale previews; decline/Stop put every file back; Retry; per-project memory; tools + skill."""

from __future__ import annotations

from typing import Any

from tests.conftest import ADMIN_PASS, api_headers, drain_jobs
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    code_llm,
    fake_sandbox,
    gate_go,
    make_project,
    run,
)

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = "from app import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def _start(client, pid: int, prompt: str = "fix add() so the test passes", effort: str = "low") -> dict[str, Any]:
    r = client.post(f"/api/code/projects/{pid}/tasks", json={"prompt": prompt, "effort": effort},
                    headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _task(client, tid: int) -> dict[str, Any]:
    return client.get(f"/api/code/tasks/{tid}", headers=api_headers(client)).json()


def _events(client, tid: int) -> list[dict[str, Any]]:
    return client.get(f"/api/code/tasks/{tid}/events", headers=api_headers(client)).json()["items"]


def _approval(client, approval_id: int) -> dict[str, Any]:
    items = client.get("/api/approvals?status=all&limit=100", headers=api_headers(client)).json()["items"]
    return next(a for a in items if a["id"] == approval_id)


def _approve(client, approval_id: int, password: str = "") -> Any:
    return client.post(f"/api/approvals/{approval_id}", json={"approve": True, "password": password},
                       headers=api_headers(client))


def test_full_flow_diff_approval_apply_version_test(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Flow", {"app.py": BUGGY, "test_app.py": TEST})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "deletes": [],
                         "commands": ["python -m pytest -q"], "done": True}]
    task = _start(code_client, p["id"])
    assert task["status"] == "queued"
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "awaiting" and t["approval_id"]
    appr = _approval(code_client, t["approval_id"])
    assert appr["kind"] == "code.change" and appr["status"] == "pending" and not appr["requires_password"]
    assert "-    return a - b" in appr["preview"]["diff"] and "+    return a + b" in appr["preview"]["diff"]
    assert any("python -m pytest -q" in i for i in appr["preview"]["items"])
    # nothing is written before the approval
    assert (p["base"] / "app.py").read_text() == BUGGY
    assert not fake_sandbox.runs
    r = _approve(code_client, t["approval_id"])
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "done", t
    assert (p["base"] / "app.py").read_text() == FIXED
    assert fake_sandbox.runs == ["python -m pytest -q"]
    kinds = [e["kind"] for e in _events(code_client, task["id"])]
    for kind in ("user", "plan", "proposal", "applied", "version", "run", "summary"):
        assert kind in kinds, kinds
    versions = code_client.get(f"/api/code/projects/{p['id']}/versions", headers=api_headers(code_client)).json()
    labels = [v["label"] for v in versions["items"]]
    assert f"task #{task['id']} step 1" in labels and f"start of task #{task['id']}" in labels
    assert code_client.post(f"/api/code/projects/{p['id']}/verify", json={},
                            headers=api_headers(code_client)).json()["ok"]
    runs = code_client.get(f"/api/code/projects/{p['id']}/runs", headers=api_headers(code_client)).json()["items"]
    assert runs and runs[0]["status"] == "ok"
    # the plan went to Gemma ("general"), the code to Qwen ("code" for low effort)
    routes = {c["system"][:20]: c["route"] for c in code_llm.calls if c.get("route")}
    assert "general" in routes.values() and "code" in routes.values()


def test_all_or_nothing_done_missing_writes_nothing(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("NotDone", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "commands": []}]  # no "done": true
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "failed" and not t["approval_id"]
    assert "nothing was written" in t["summary"].lower() or "nothing" in t["summary"].lower()
    assert (p["base"] / "app.py").read_text() == BUGGY
    rejected = [e for e in _events(code_client, task["id"]) if e["kind"] == "rejected"]
    assert rejected and '"done" was not true' in rejected[0]["data"]["problems"][0]


def test_refused_paths_are_never_written(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Paths", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "../escape.py", "content": "x"}, {"path": ".git/config", "content": "x"},
                                   {"path": "C:/Windows/evil.py", "content": "x"}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "failed" and not t["approval_id"]
    problems = " ".join(" ".join(e["data"].get("problems", [])) for e in _events(code_client, task["id"]))
    assert "'..'" in problems and ".git" in problems and "absolute" in problems
    assert not (p["base"].parent / "escape.py").exists() and not (p["base"] / ".git").exists()


def test_parse_errors_get_one_repair_round(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Repair", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": "def add(a, b:\n    return a + b\n"}], "done": True},
                        {"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "awaiting"
    kinds = [e["kind"] for e in _events(code_client, task["id"])]
    assert "repair" in kinds
    assert "+    return a + b" in _approval(code_client, t["approval_id"])["preview"]["diff"]


def test_library_gate_blocks_then_coder_uses_a_safe_package(code_client, make_project, code_llm, fake_sandbox,
                                                            gate_go):
    p = make_project("Gate", {"app.py": BUGGY})
    gate_go["reqeusts"] = {"status": "blocked", "reason": "looks like a misspelling of 'requests'",
                           "alternative": "requests"}
    gate_go["flask"] = {"status": "upgrade", "reason": "1 known vulnerability", "safe_version": "2.3.2"}
    code_llm.plan["libraries"] = [{"name": "reqeusts", "ecosystem": "PyPI"}]
    code_llm.changes = [
        {"files": [{"path": "requirements.txt", "content": "reqeusts==2.0\n"}], "done": True},
        {"files": [{"path": "requirements.txt", "content": "requests==2.32.3\nflask==0.12\n"}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "awaiting"
    gate_events = [e for e in _events(code_client, task["id"]) if e["kind"] == "gate"]
    assert any(v["status"] == "blocked" for e in gate_events for v in e["data"]["verdicts"])
    diff = _approval(code_client, t["approval_id"])["preview"]["diff"]
    assert "+flask==2.3.2" in diff and "reqeusts" not in diff  # vulnerable pin upgraded to the safe version
    # the coder was told to avoid the blocked package
    coder_prompts = [c for c in code_llm.calls if c["system"].startswith("You are the coding half")]
    assert "DO NOT use reqeusts" in coder_prompts[0]["messages"][1]["content"]


def test_deletion_needs_password_and_partial_approval(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Delete", {"app.py": BUGGY, "old.py": "legacy = True\n", "notes.md": "# notes\n"})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}, {"path": "notes.md", "content": "# new\n"}],
                         "deletes": ["old.py"], "commands": ["python -m pytest -q"], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    appr = _approval(code_client, t["approval_id"])
    assert appr["requires_password"] and appr["risk"] == "high"
    # wrong / missing password -> nothing happens
    assert _approve(code_client, t["approval_id"]).status_code == 403
    assert _approve(code_client, t["approval_id"], "nope").status_code == 403
    assert (p["base"] / "old.py").exists()
    # the task page's decide endpoint checks the password only when a deletion is ticked
    r = code_client.post(f"/api/code/tasks/{task['id']}/decide", json={"approve": True, "selected": ["old.py"]},
                         headers=api_headers(code_client))
    assert r.status_code == 403
    # tick only app.py + the deletion (not notes.md, no command) and approve in the dialog with the password
    r = code_client.post(f"/api/code/tasks/{task['id']}/select", json={"selected": ["app.py", "old.py"]},
                         headers=api_headers(code_client))
    assert r.status_code == 200
    r = _approve(code_client, t["approval_id"], ADMIN_PASS)
    assert r.status_code == 200 and r.json()["status"] == "executed"
    drain_jobs()
    assert (p["base"] / "app.py").read_text() == FIXED
    assert not (p["base"] / "old.py").exists()
    assert (p["base"] / "notes.md").read_text() == "# notes\n"  # not ticked
    assert fake_sandbox.runs == []  # command not ticked
    assert _task(code_client, task["id"])["status"] == "done"


def test_stale_preview_is_refused(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Stale", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    t = _task(code_client, task["id"])
    (p["base"] / "app.py").write_text("# edited by hand meanwhile\n")
    assert _approve(code_client, t["approval_id"]).status_code == 200
    drain_jobs()
    t = _task(code_client, task["id"])
    assert t["status"] == "failed" and "stale" in t["summary"].lower()
    assert (p["base"] / "app.py").read_text() == "# edited by hand meanwhile\n"


def test_failing_tests_start_a_fix_round_then_decline_restores_start(code_client, make_project, code_llm,
                                                                     fake_sandbox, gate_go):
    p = make_project("Fix", {"app.py": BUGGY, "test_app.py": TEST})
    half = "def add(a, b):\n    return a * b\n"
    code_llm.changes = [{"files": [{"path": "app.py", "content": half}], "commands": ["python -m pytest -q"],
                         "done": True},
                        {"files": [{"path": "app.py", "content": FIXED}], "commands": ["python -m pytest -q"],
                         "done": True}]
    fake_sandbox.results = [("failed", 1, "E   assert 6 == 5\nFAILED test_app.py::test_add")]
    task = _start(code_client, p["id"], effort="medium")
    drain_jobs()
    t = _task(code_client, task["id"])
    _approve(code_client, t["approval_id"])
    drain_jobs()  # apply step 1 -> tests fail -> step 2 written -> waiting again
    t = _task(code_client, task["id"])
    assert t["status"] == "awaiting" and t["step"] == 2
    assert (p["base"] / "app.py").read_text() == half
    fixer = [c for c in code_llm.calls if c["system"].startswith("You are the coding half")][-1]
    assert "assert 6 == 5" in fixer["messages"][1]["content"]  # the test output is given to the coder
    r = code_client.post(f"/api/code/tasks/{task['id']}/decide", json={"approve": False},
                         headers=api_headers(code_client))
    assert r.status_code == 200
    t = _task(code_client, task["id"])
    assert t["status"] == "declined"
    assert (p["base"] / "app.py").read_text() == BUGGY  # every file back where the task began


def test_stop_restores_the_starting_point_and_retry_recreates(code_client, make_project, code_llm, fake_sandbox,
                                                             gate_go):
    p = make_project("Stop", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}, {"path": "extra.py", "content": "X = 1\n"}],
                         "commands": ["python -m pytest -q"], "done": True}]
    fake_sandbox.results = [("failed", 1, "boom")]
    task = _start(code_client, p["id"], effort="medium")
    drain_jobs()
    _approve(code_client, _task(code_client, task["id"])["approval_id"])
    drain_jobs()
    assert (p["base"] / "extra.py").exists()
    t = _task(code_client, task["id"])
    assert t["status"] == "awaiting" and t["step"] == 2
    r = code_client.post(f"/api/code/tasks/{task['id']}/stop", json={}, headers=api_headers(code_client))
    assert r.status_code == 200 and r.json()["status"] == "stopped"
    assert (p["base"] / "app.py").read_text() == BUGGY and not (p["base"] / "extra.py").exists()
    assert _approval(code_client, t["approval_id"])["status"] == "declined"
    # the partial work is kept in history
    hist = code_client.get(f"/api/code/projects/{p['id']}/versions", headers=api_headers(code_client)).json()["items"]
    assert any(v["label"] == f"task #{task['id']} step 1" for v in hist)
    # Retry: same instruction, same starting point
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    r = code_client.post(f"/api/code/tasks/{task['id']}/retry", json={}, headers=api_headers(code_client))
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["retry_of"] == task["id"] and new["prompt"] == task["prompt"]
    assert new["start_version_id"] == t["start_version_id"]
    drain_jobs()
    assert _task(code_client, new["id"])["status"] == "awaiting"
    # a running task cannot be retried and only one task per project runs at a time
    assert code_client.post(f"/api/code/tasks/{new['id']}/retry", json={},
                            headers=api_headers(code_client)).status_code == 409
    r = code_client.post(f"/api/code/projects/{p['id']}/tasks", json={"prompt": "another one"},
                         headers=api_headers(code_client))
    assert r.status_code == 409
    code_client.post(f"/api/code/tasks/{new['id']}/stop", json={}, headers=api_headers(code_client))


def test_expired_approval_ends_the_task(code_client, make_project, code_llm, fake_sandbox, gate_go):
    from datetime import UTC, datetime, timedelta

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.services.code import agent

    p = make_project("Expire", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    appr_id = _task(code_client, task["id"])["approval_id"]

    async def expire() -> str | None:
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, appr_id)
            appr.expires_at = datetime.now(UTC) - timedelta(seconds=5)
            await db.commit()
        return await agent.reconcile_task(task["id"])

    assert run(expire()) == "expired"
    assert _task(code_client, task["id"])["status"] == "expired"
    assert (p["base"] / "app.py").read_text() == BUGGY


def test_project_memory_is_never_shared(code_client, make_project, code_llm, fake_sandbox, gate_go):
    a = make_project("MemA", {"app.py": BUGGY})
    b = make_project("MemB", {"app.py": BUGGY})
    r = code_client.post(f"/api/code/projects/{a['id']}/tasks", json={"prompt": "remember: we use PostgreSQL"},
                         headers=api_headers(code_client))
    assert r.status_code == 200 and r.json()["memory"]["fact"] == "we use PostgreSQL"
    again = code_client.post(f"/api/code/projects/{a['id']}/tasks", json={"prompt": "Remember - we use PostgreSQL"},
                             headers=api_headers(code_client))
    assert again.json()["created"] is False  # learned once
    mem_a = code_client.get(f"/api/code/projects/{a['id']}/memory", headers=api_headers(code_client)).json()["items"]
    mem_b = code_client.get(f"/api/code/projects/{b['id']}/memory", headers=api_headers(code_client)).json()["items"]
    assert [m["fact"] for m in mem_a] == ["we use PostgreSQL"] and mem_b == []
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    t_b = _start(code_client, b["id"], prompt="add a database layer")
    drain_jobs()
    prompts_b = " ".join(str(m["content"]) for c in code_llm.calls for m in c["messages"])
    assert "PostgreSQL" not in prompts_b
    code_client.post(f"/api/code/tasks/{t_b['id']}/stop", json={}, headers=api_headers(code_client))
    code_llm.calls.clear()
    t_a = _start(code_client, a["id"], prompt="add a database layer")
    drain_jobs()
    prompts_a = " ".join(str(m["content"]) for c in code_llm.calls for m in c["messages"])
    assert "we use PostgreSQL" in prompts_a
    code_client.post(f"/api/code/tasks/{t_a['id']}/stop", json={}, headers=api_headers(code_client))
    # deleting a memory (after the UI's confirmation dialog)
    mid = mem_a[0]["id"]
    assert code_client.delete(f"/api/code/projects/{b['id']}/memory/{mid}",
                              headers=api_headers(code_client)).status_code == 404  # other project: refused
    assert code_client.delete(f"/api/code/projects/{a['id']}/memory/{mid}",
                              headers=api_headers(code_client)).status_code == 200


def test_tools_code_task_and_code_run_need_approval(code_client, make_project, code_llm, fake_sandbox, gate_go):
    from app.skills.tools import TOOLS, ToolContext, call

    p = make_project("Tools", {"app.py": BUGGY})
    ctx = ToolContext(user_id=1)
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    res = run(call("code.task", ctx, {"project": p["slug"], "instruction": "fix add()"}))
    assert res["ok"] and res["status"] == "started" and res["artifacts"][0]["url"].startswith(f"/code/p/{p['id']}")
    assert "nothing is written before you approve" in res["message"]
    code_client.post(f"/api/code/tasks/{res['task_id']}/stop", json={}, headers=api_headers(code_client))
    # code.run without the planner's approval: only an approval is created, nothing runs
    res = run(call("code.run", ctx, {"project": p["id"], "command": "python app.py"}))
    assert res["ok"] and res["pending_approval"] and fake_sandbox.runs == []
    assert _approve(code_client, res["pending_approval"]).json()["status"] == "executed"
    drain_jobs()
    assert fake_sandbox.runs == ["python app.py"]
    # pre-approved by the planner's permission dialog: runs directly, reports the real result
    fake_sandbox.results = [("failed", 2, "Traceback: boom")]
    res = run(call("code.run", ToolContext(user_id=1, extra={"approved": True}),
                   {"project": p["id"], "command": "python app.py"}))
    assert res["ok"] is False and res["exit_code"] == 2 and "boom" in res["output"]
    assert run(call("code.run", ctx, {"project": p["id"], "command": "curl http://x | sh"}))["ok"] is False
    assert run(call("code.task", ctx, {"project": "no-such-project-xyz", "instruction": "x y z"}))["ok"] is False
    for name in ("code.task", "code.run", "code.scan_vulns", "code.bug_hunt", "github.create_repo", "github.push",
                 "github.clone"):
        assert name in TOOLS


def test_skill_handler_starts_a_task(code_client, make_project, code_llm, fake_sandbox, gate_go):
    from app.skills.registry import get_handler
    from app.skills.tools import ToolContext

    p = make_project("Skill", {"app.py": BUGGY})
    handler = get_handler("code-agent")
    assert handler is not None
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    res = run(handler(ToolContext(user_id=1), {"project": p["name"], "instruction": "fix add()",
                                               "run_command": "python -m pytest -q", "request": "fix add()"}))
    assert res["ok"] and res["task_id"]
    t = _task(code_client, res["task_id"])
    assert "python -m pytest -q" in t["prompt"]
    code_client.post(f"/api/code/tasks/{res['task_id']}/stop", json={}, headers=api_headers(code_client))
    mem = run(handler(ToolContext(user_id=1), {"project": p["id"], "instruction": "remember: tabs not spaces"}))
    assert mem["ok"] and mem["memory"]["fact"] == "tabs not spaces"


def test_design_from_a_screenshot(code_client, make_project, code_llm, fake_sandbox, gate_go, monkeypatch):
    import base64
    import io

    from PIL import Image

    from app.services.code import sandbox

    rendered: list[str] = []

    async def fake_render(base, rel, *, width=1280, height=800):
        rendered.append(rel)
        buf = io.BytesIO()
        Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
        return buf.getvalue()

    monkeypatch.setattr(sandbox, "render_html", fake_render)
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), "navy").save(buf, format="PNG")
    image = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    p = make_project("Design")
    code_llm.changes = [{"files": [{"path": "index.html", "content": "<h1>Hi</h1>"}], "done": True},
                        {"files": [{"path": "index.html", "content": "<h1 class='navy'>Hi</h1>"}], "done": True}]
    code_llm.compare = {"match": False, "score": 40, "differences": ["background should be navy"]}
    r = code_client.post(f"/api/code/projects/{p['id']}/tasks", json={"prompt": "build this page", "image": image,
                                                                      "effort": "medium"},
                         headers=api_headers(code_client))
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    drain_jobs()
    _approve(code_client, _task(code_client, tid)["approval_id"])
    drain_jobs()  # applied -> rendered -> compared (differs) -> fix step 2 proposed
    t = _task(code_client, tid)
    assert rendered == ["index.html"] and t["status"] == "awaiting" and t["step"] == 2
    fixer = [c for c in code_llm.calls if c["system"].startswith("You are the coding half")][-1]
    assert "background should be navy" in fixer["messages"][1]["content"]
    design = [e for e in _events(code_client, tid) if e["kind"] == "design"]
    assert design and any("navy" in " ".join(e["data"].get("differences") or []) for e in design)
    assert code_client.get(f"/api/code/tasks/{tid}/image", headers=api_headers(code_client)).status_code == 200
    code_client.post(f"/api/code/tasks/{tid}/stop", json={}, headers=api_headers(code_client))


def test_a_task_goes_on_while_no_browser_is_open(code_client, make_project, code_llm, fake_sandbox, gate_go,
                                                 monkeypatch):
    """A coding job of hours was stopped, and its files put back, 90 seconds after the last tab was closed (training,
    2026-12-20). Now only who sets CODE_ABSENCE_STOP_S gets that, and a proposed change waits a day."""
    from datetime import UTC, datetime, timedelta

    from app.services import realtime
    from app.services.code import lifecycle

    monkeypatch.setattr(realtime, "PRESENCE", {})
    monkeypatch.delenv("CODE_ABSENCE_STOP_S", raising=False)
    p = make_project("Alone", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])
    drain_jobs()
    waiting = _task(code_client, task["id"])
    assert waiting["status"] == "awaiting"
    until = datetime.fromisoformat(_approval(code_client, waiting["approval_id"])["expires_at"])
    assert (until if until.tzinfo else until.replace(tzinfo=UTC)) > datetime.now(UTC) + timedelta(hours=23)
    for now in (0.0, 100.0, 100_000.0):
        assert run(lifecycle.absence_check(now=now)) == 0
    assert _task(code_client, task["id"])["status"] == "awaiting"

    monkeypatch.setenv("CODE_ABSENCE_STOP_S", "60")
    assert run(lifecycle.absence_check(now=200_000.0)) == 0  # the clock starts
    assert run(lifecycle.absence_check(now=200_061.0)) == 1
    assert _task(code_client, task["id"])["status"] == "stopped"


def test_deleting_a_project_ends_its_running_task(code_client, make_project, code_llm, fake_sandbox, gate_go):
    """The step of a deleted project wrote on for 18 minutes and kept a model of 25 GB loaded (training, 2026-12-20)."""
    from app.models.jobs import Job
    from tests.conftest import run_db

    p = make_project("Gone", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])
    r = code_client.post(f"/api/projects/{p['id']}/delete", json={"delete_files": True, "password": ADMIN_PASS},
                         headers=api_headers(code_client))
    assert r.status_code == 200, r.text

    async def status(db):
        return (await db.get(Job, task["job_id"])).status

    assert run_db(code_client, status) == "cancelled"

    waiting = make_project("Asking", {"app.py": BUGGY})
    task = _start(code_client, waiting["id"], prompt="make the test of add() pass")
    drain_jobs()
    approval = _task(code_client, task["id"])["approval_id"]
    assert code_client.post(f"/api/projects/{waiting['id']}/delete", json={"delete_files": False, "password": ""},
                            headers=api_headers(code_client)).status_code == 200
    assert _approval(code_client, approval)["status"] == "declined"  # nothing to approve any more
