"""Terminal shell (POST /api/terminal/exec): fixed Python commands only - never an operating-system shell - with
status/jobs/queue/models/gpu/skills/todo/note/remind/search/memory/devices/whoami/uptime/neofetch/history/ask."""

from __future__ import annotations

import asyncio
import os
import subprocess

import pytest

from tests.conftest import api_headers, drain_jobs


def run(client, command: str) -> dict:
    r = client.post("/api/terminal/exec", json={"command": command}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    body = r.json()
    # "client" (optional): instructions for the browser that typed it (cwd, voice, say, download, job to follow).
    assert {"ok", "lines"} <= set(body) <= {"ok", "lines", "client"} and isinstance(body["lines"], list)
    return body


def text(res: dict) -> str:
    return "\n".join(res["lines"])


@pytest.fixture
def no_processes(monkeypatch):
    """Any attempt to start a process during the test fails it."""
    calls: list = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError("the terminal must never start a process")

    async def refuse_async(*args, **kwargs):
        refuse(*args)

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse_async)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse_async)
    return calls


@pytest.fixture
def quiet_probes(monkeypatch):
    from app.services import monitor

    async def fake_ps() -> list[dict]:
        return [{"model": "ai/qwen3-coder", "detail": "running"}]

    async def fake_smi() -> list[dict]:
        return [{"name": "RTX Test", "util_percent": 12.0, "mem_used_mb": 1000.0, "mem_total_mb": 24000.0,
                 "temp_c": 50.0, "power_w": 80.0}]

    monkeypatch.setattr(monitor, "dmr_ps", fake_ps)
    monkeypatch.setattr(monitor, "_nvidia_smi", fake_smi)
    monitor._cache.clear()


@pytest.mark.parametrize("command", ["rm -rf /", "dir C:\\", "bash -c ls", "cmd /c whoami", "powershell Get-Process",
                                     "python -c print(1)", "$(whoami)", "status; rm -rf /", "`reboot`", "./evil.sh",
                                     "foo | bar", "sudo shutdown now", "del /s /q C:\\*", "curl http://x"])
def test_os_commands_are_refused(auth_client, no_processes, command):
    res = run(auth_client, command)
    assert res["ok"] is False and "never runs operating-system commands" in text(res)
    assert no_processes == []


def test_unknown_command_and_empty(auth_client, no_processes, fake_llm):
    # Plain text that is not a command is talk for the AI (NEURONYX nyxsh) - queued like `ask`, never run.
    res = run(auth_client, "frobnicate now")
    assert res["ok"] is True and "queued job" in text(res) and res["client"]["job"]["id"]
    assert res["client"]["job"]["id"] in drain_jobs()  # leave no queued job behind for later tests
    # A one-word typo close to a command gets a hint instead of an AI turn.
    res = run(auth_client, "stauts")
    assert res["ok"] is False and "unknown command: stauts" in text(res) and "`status`" in text(res)
    empty = auth_client.post("/api/terminal/exec", json={"command": ""}, headers=api_headers(auth_client))
    assert empty.status_code == 422
    assert no_processes == []


def test_terminal_needs_login(client):
    r = client.post("/api/terminal/exec", json={"command": "status"}, headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)
    assert client.get("/api/terminal/commands").status_code == 401


def test_help_status_queue_jobs(auth_client, no_processes):
    res = run(auth_client, "help")
    assert res["ok"] and all(c in text(res) for c in ("status", "remind <what> <when>", "ask <prompt>", "neofetch"))
    assert "operating-system shell" in text(res)
    assert run(auth_client, "help todo")["lines"][0].startswith("todo")
    status = text(run(auth_client, "status"))
    assert "queue" in status and "AI" in status and "skills" in status and "devices" in status
    assert "send limit" in text(run(auth_client, "queue"))
    assert run(auth_client, "jobs")["ok"] and run(auth_client, "jobs all")["ok"]
    names = {c["name"] for c in auth_client.get("/api/terminal/commands").json()["items"]}
    assert {"status", "jobs", "queue", "models", "gpu", "skills", "todo", "note", "remind", "search", "memory",
            "devices", "whoami", "uptime", "neofetch", "history", "ask"} <= names
    assert no_processes == []


def test_models_gpu_devices(auth_client, quiet_probes):
    models = text(run(auth_client, "models"))
    assert "gateway" in models and "runtimes:" in models and "ai/qwen3-coder" in models
    gpu = text(run(auth_client, "gpu"))
    assert "owner:" in gpu and "RTX Test" in gpu
    assert "browsers online" in text(run(auth_client, "devices"))


def test_identity_and_info_commands(auth_client):
    who = text(run(auth_client, "whoami"))
    assert "admin" in who and "logins:" in who
    assert "Elvin Ace up" in text(run(auth_client, "uptime"))
    neo = text(run(auth_client, "neofetch"))
    assert "admin@elvin-ace" in neo and "Skills:" in neo
    assert run(auth_client, "date")["ok"]
    feats = text(run(auth_client, "features"))
    assert "image" in feats and "unavailable" in feats
    hist = text(run(auth_client, "history 50"))
    assert "whoami" in hist and "neofetch" in hist
    assert run(auth_client, "history x")["ok"] is False


def test_todo_add_list_done(auth_client):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.productivity import Todo

    res = run(auth_client, 'todo add "Buy oat milk qz7"')
    assert res["ok"] and "✓" in text(res)
    assert "Buy oat milk qz7" in text(run(auth_client, "todo ls"))

    async def find() -> int:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Todo))).scalars().all()
            return next(t.id for t in rows if t.title == "Buy oat milk qz7")

    todo_id = asyncio.run(find())
    assert run(auth_client, f"todo done {todo_id}")["ok"]
    assert f"#{todo_id}" not in text(run(auth_client, "todo ls"))  # open items only
    assert "[x]" in text(run(auth_client, "todo ls all"))
    assert run(auth_client, "todo done abc")["ok"] is False
    assert run(auth_client, "todo add")["ok"] is False


def test_note_add_list_show(auth_client):
    res = run(auth_client, "note add Groceries qz8 | eggs\nmilk")
    assert res["ok"], res
    listing = text(run(auth_client, "note ls"))
    assert "Groceries qz8" in listing
    line = next(ln for ln in run(auth_client, "note ls")["lines"] if "Groceries qz8" in ln)
    note_id = int(line.split()[0].lstrip("#"))
    shown = text(run(auth_client, f"note show {note_id}"))
    assert "# Groceries qz8" in shown and "eggs" in shown
    assert "Groceries qz8" in text(run(auth_client, "note ls groceries qz8"))
    assert run(auth_client, "note show 999999")["ok"] is False


def test_remind_uses_the_reminder_tool(auth_client, monkeypatch):
    from app.skills import tools

    seen: dict = {}

    async def fake_add(ctx, text: str, when: str) -> dict:
        seen.update(text=text, when=when, user=ctx.user_id)
        return {"ok": True, "message": f"I'll remind you: {text} ({when})"}

    monkeypatch.setitem(tools.TOOLS, "reminder.add", tools.Tool("reminder.add", "test", fake_add, {
        "type": "object", "properties": {"text": {"type": "string"}, "when": {"type": "string"}},
        "required": ["text", "when"], "additionalProperties": False}))
    res = run(auth_client, "remind call mom tomorrow at 9am")
    assert res["ok"] and seen == {"text": "call mom", "when": "tomorrow at 9am", "user": seen["user"]}
    assert "call mom" in text(res)
    assert run(auth_client, "remind stretch | in 20 minutes")["ok"] and seen["when"] == "in 20 minutes"
    assert run(auth_client, "remind nothing to parse")["ok"] is False
    monkeypatch.delitem(tools.TOOLS, "reminder.add")
    res = run(auth_client, "remind water plants in 2 hours")
    assert res["ok"] is False and "nothing was saved" in text(res)


def test_memory_and_search(auth_client):
    from app.services import memory

    asyncio.run(memory.remember("like", "Likes: quasar telescopes at night", dedupe=False))
    asyncio.run(memory.remember("health", "Health: migraine qz9", meta={"condition": "migraine"}, dedupe=False))
    mem = text(run(auth_client, "memory quasar telescopes"))
    assert "[Likes]" in mem and "quasar telescopes" in mem
    hidden = text(run(auth_client, "memory migraine qz9"))
    assert "migraine qz9" not in hidden and "sensitive" in hidden
    assert "migraine qz9" in text(run(auth_client, "memory migraine qz9 --reveal"))
    found = text(run(auth_client, "search quasar"))
    assert "memories:" in found and "quasar" in found
    assert run(auth_client, "search")["ok"] is False


def test_ask_queues_a_chat_turn_and_answers(auth_client, fake_llm, monkeypatch):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.chat import Chat, Message
    from app.services import activity

    printed: list[dict] = []
    original = activity.emit_user

    async def capture(user_id, event, data):
        if event == "terminal" and data.get("source") == "ask":
            printed.append(data)
        await original(user_id, event, data)

    monkeypatch.setattr(activity, "emit_user", capture)
    fake_llm.reply = "Terminal answer: all systems nominal."
    res = run(auth_client, "ask how are the systems doing qz10?")
    assert res["ok"], res
    assert "queued job" in text(res) and "/chat/" in text(res)
    assert drain_jobs()
    # the answer is printed live in every open terminal once the job is done
    assert any("all systems nominal" in p["message"] for p in printed), printed

    async def answer() -> str:
        async with get_sessionmaker()() as db:
            chats = (await db.execute(select(Chat).order_by(Chat.id.desc()))).scalars().all()
            chat = next(c for c in chats if c.title == "Terminal")  # titles are encrypted: match in Python
            msgs = (await db.execute(select(Message).where(Message.chat_id == chat.id)
                                     .order_by(Message.id))).scalars().all()
            return [m for m in msgs if m.role == "assistant"][-1].content

    assert asyncio.run(answer()) == "Terminal answer: all systems nominal."
    dup = run(auth_client, "ask how are the systems doing qz10?")
    assert dup["ok"] is False  # spam guard: exactly the same prompt right away


def test_ask_when_queue_is_full(auth_client, fake_llm, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "QUEUE_SEND_LIMIT", 0)
    res = run(auth_client, "ask something while the queue is full qz11")
    assert res["ok"] is False and "queue is full" in text(res).lower()


def test_relay_prints_answer_live_without_storing_it(client, monkeypatch):
    import uuid

    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.chat import Chat, Message
    from app.models.jobs import Job, JobLog
    from app.services import activity, terminal_shell

    emitted: list[dict] = []

    async def capture(user_id, event, data):
        emitted.append(data)

    monkeypatch.setattr(activity, "emit_user", capture)

    async def go() -> str:
        async with get_sessionmaker()() as db:
            chat = Chat(title="relay test")
            db.add(chat)
            await db.flush()
            msg = Message(chat_id=chat.id, role="assistant", content="line one qz12\nline two qz12", status="done")
            job = Job(id=str(uuid.uuid4()), kind="chat.turn", status="succeeded", title="t")
            db.add_all([msg, job])
            await db.commit()
            status = await terminal_shell.relay_answer(job.id, msg.id, chat.id, 1, timeout_s=10)
            logs = (await db.execute(select(JobLog.message))).scalars().all()
            assert not [m for m in logs if "qz12" in m]  # never copied into the plaintext log table
            return status

    assert asyncio.run(go()) == "succeeded"
    lines = [e["message"] for e in emitted]
    assert "line one qz12" in lines and "line two qz12" in lines


def test_kill_cancels_a_job(auth_client):
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services.queue import enqueue

    job_id = asyncio.run(enqueue("chat.turn", {"chat_id": 0}, title="to be killed qz13", enforce_limit=False))
    assert "to be killed qz13" in text(run(auth_client, "jobs"))
    assert run(auth_client, "kill ab")["ok"] is False  # too short
    res = run(auth_client, f"kill {job_id[:8]}")
    assert res["ok"] and "cancel requested" in text(res)

    async def status() -> str:
        async with get_sessionmaker()() as db:
            return (await db.get(Job, job_id)).status

    assert asyncio.run(status()) == "cancelled"


def test_apikey_commands(auth_client):
    created = run(auth_client, "apikey new terminal key qz14")
    assert created["ok"] and any(line.startswith("elv_") for line in created["lines"])
    key_id = int(created["lines"][0].split("#")[1].split()[0])
    assert "terminal key qz14" in text(run(auth_client, "apikey ls"))
    refused = run(auth_client, f"apikey revoke {key_id}")
    assert refused["ok"] is False and "-y" in text(refused)
    assert run(auth_client, f"apikey revoke {key_id} -y")["ok"]
    assert "REVOKED" in text(run(auth_client, "apikey ls"))


def test_skills_commands(auth_client, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.models.skills import Skill
    from app.skills import tools

    async def seed() -> None:
        async with get_sessionmaker()() as db:
            db.add(Skill(name="t-term-skill", version="1", title="Terminal test skill", category="test",
                         path="skills/t.md", checksum="0" * 64, status="unloaded"))
            await db.commit()

    asyncio.run(seed())
    listing = text(run(auth_client, "skills"))
    assert "skill(s):" in listing and "t-term-skill" in listing
    assert run(auth_client, "skills load ../etc")["ok"] is False

    loaded: list[str] = []

    async def fake_load(ctx, name: str) -> dict:
        loaded.append(name)
        return {"ok": True, "message": f"skill {name} loaded"}

    monkeypatch.setitem(tools.TOOLS, "skills.load", tools.Tool("skills.load", "test", fake_load, {
        "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"],
        "additionalProperties": False}))
    res = run(auth_client, "skills load t-term-skill")
    assert res["ok"] and loaded == ["t-term-skill"]
