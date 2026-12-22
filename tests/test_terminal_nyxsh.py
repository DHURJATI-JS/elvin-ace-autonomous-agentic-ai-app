"""Terminal (NEURONYX nyxsh parity): plain text talks to the AI, `code` (coding route), `do` (agent task), `voice
on|off`, `say`, `chars`, `selftest`, `chats` / `export`, commands that hand sentences to the AI, and `help`."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from tests.conftest import api_headers, drain_jobs


def run(client, command: str) -> dict:
    r = client.post("/api/terminal/exec", json={"command": command}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    body = r.json()
    assert {"ok", "lines"} <= set(body) <= {"ok", "lines", "client"}
    return body


def text(res: dict) -> str:
    return "\n".join(res["lines"])


def db_call(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


async def _message(db, message_id: int):
    from app.models.chat import Message

    return await db.get(Message, message_id)


@pytest.fixture
def captured(monkeypatch) -> list[dict]:
    """Terminal lines pushed to the browsers (Socket.IO "terminal" events)."""
    from app.services import activity

    seen: list[dict] = []
    original = activity.emit_user

    async def capture(user_id, event, data):
        if event == "terminal":
            seen.append(data)
        await original(user_id, event, data)

    monkeypatch.setattr(activity, "emit_user", capture)
    return seen


# --------------------------------------------------------------------------- talk
def test_plain_text_is_talk_for_the_ai(auth_client, fake_llm, captured):
    drain_jobs()  # what earlier tests left in the queue would run first, and the echo would not wait that long
    fake_llm.reply = "Paris, of course. qz21"
    res = run(auth_client, "what is the capital of France qz21")
    assert res["ok"] and "asking the AI" in text(res) and "queued job" in text(res)
    job = res["client"]["job"]
    assert set(job) == {"id", "chat_id", "message_id"}
    assert job["id"] in drain_jobs()
    msg = db_call(lambda db: _message(db, job["message_id"]))
    assert msg.content == "Paris, of course. qz21" and msg.chat_id == job["chat_id"]
    assert any("Paris, of course. qz21" in c["message"] for c in captured if c.get("source") == "ask")

    async def user_meta(db):
        from app.models.chat import Message

        rows = (await db.execute(select(Message).where(Message.chat_id == job["chat_id"]))).scalars().all()
        return [m.meta.get("via") for m in rows if m.role == "user" and "qz21" in m.content]

    assert db_call(user_meta) == ["terminal:talk"]


@pytest.mark.parametrize("line", ["date ideas for a rainy friday qz22", "help me write a cover letter qz22",
                                  "status of my parcel qz22", "jobs for students in summer qz22",
                                  "clear my head please qz22", "whoami really qz22"])
def test_commands_hand_sentences_to_the_ai(auth_client, fake_llm, line):
    res = run(auth_client, line)
    assert res["ok"] and "reads like a question" in text(res) and "queued job" in text(res), res
    assert res["client"]["job"]["id"] in drain_jobs()


def test_plain_commands_still_run_and_shell_syntax_is_refused(auth_client, fake_llm):
    assert "send slots" in text(run(auth_client, "status"))  # no extra words: the command itself
    assert "Elvin terminal" in text(run(auth_client, "/help"))  # "/help" like in chat apps
    for line in ("git status", "start notepad.exe", "copy a.txt b.txt", "set PATH=C:\\x", "$(whoami)",
                 "echo hi | sh", "status && reboot"):
        res = run(auth_client, line)
        assert res["ok"] is False and "never runs operating-system commands" in text(res), line
        assert "client" not in res
    # Everyday words that are also shell commands are talk when they read like talk.
    for line in ("start a timer for 5 minutes qz23", "python or javascript for a beginner qz23?"):
        res = run(auth_client, line)
        assert res["ok"] and "queued job" in text(res), line
    drain_jobs()


def test_one_word_typo_gets_a_suggestion(auth_client):
    res = run(auth_client, "neofech")
    assert res["ok"] is False and "did you mean `neofetch`" in text(res)
    res = run(auth_client, "histroy")
    assert "did you mean `history`" in text(res)


# --------------------------------------------------------------------------- code / do
def test_code_streams_from_the_coding_route(auth_client, monkeypatch):
    from app.services import llm_router
    from app.services.llm_router import LLMResult

    routes: list[str] = []

    async def stream(self, messages, *, route="general", effort="medium", max_tokens=None, temperature=None,
                     json_mode=False, on_provider=None, log=None):
        routes.append(route)
        assert "`code` command" in messages[0]["content"]  # the coding system note
        if on_provider:
            await on_provider(LLMResult("", "dmr", "qwen3-coder", 5, False, effort, False))
        for piece in ("```python\n", "def is_iban(x):\n    return True\n", "```"):
            yield piece

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    res = run(auth_client, "code a python function that validates an IBAN qz24")
    assert res["ok"] and "coding model" in text(res)
    job = res["client"]["job"]

    async def job_kind(db):
        from app.models.jobs import Job

        return (await db.get(Job, job["id"])).kind

    assert db_call(job_kind) == "terminal.code"
    assert job["id"] in drain_jobs()
    assert routes == ["code"]
    msg = db_call(lambda db: _message(db, job["message_id"]))
    assert msg.status == "done" and "def is_iban" in msg.content
    assert msg.meta["route"] == "code" and msg.meta["model"] == "qwen3-coder" and msg.meta["via"] == "terminal:code"
    assert run(auth_client, "code")["ok"] is False


def test_do_hands_a_task_to_the_agent(auth_client, fake_llm):
    res = run(auth_client, "do remind me to stretch in 20 minutes qz25")
    assert res["ok"] and "◆ task" in text(res) and "approval" in text(res) and "queued job" in text(res)
    assert res["client"]["job"]["id"] in drain_jobs()
    res = run(auth_client, "do the meaning of life qz25")
    assert res["ok"] and "queued job" in text(res)
    drain_jobs()
    bad = run(auth_client, "do")
    assert bad["ok"] is False and "usage: do" in text(bad)


# --------------------------------------------------------------------------- voice / say / chars
def test_voice_and_say_are_instructions_for_this_browser(auth_client, fake_llm):
    on = run(auth_client, "voice on")
    assert on["ok"] and on["client"] == {"voice": True} and "voice ON" in text(on)
    off = run(auth_client, "voice off")
    assert off["client"] == {"voice": False}
    assert run(auth_client, "voice")["client"] == {"voice": "toggle"}
    talk = run(auth_client, "voice cloning is it legal qz26")  # a sentence, not on/off
    assert "reads like a question" in text(talk)
    drain_jobs()
    said = run(auth_client, "say Hello from the terminal qz26")
    assert said["ok"] and said["client"]["say"]["text"] == "Hello from the terminal qz26"
    assert "Hello from the terminal" in text(said)
    assert run(auth_client, "say")["ok"] is False


def test_chars_lists_uses_and_drops_a_character(auth_client):
    from app.models.media import Character

    async def seed(db):
        rows = [Character(name="Nova qz27", persona="A calm space guide."),
                Character(name="Noah qz27", persona="A cheerful chef.", voice_name="am_adam")]
        db.add_all(rows)
        await db.commit()
        return [r.id for r in rows]

    nova, noah = db_call(seed)
    listing = text(run(auth_client, "chars"))
    assert "Nova qz27" in listing and "Noah qz27" in listing and "kokoro:am_adam" in listing
    assert run(auth_client, "chars use No")["ok"] is False  # ambiguous prefix
    assert run(auth_client, "chars use Nobody qz27")["ok"] is False
    used = run(auth_client, "chars use nova qz27")
    assert used["ok"] and "Nova qz27 now answers" in text(used)

    async def terminal_character(db):
        from app.services.terminal_shell import terminal_chat

        chat = await terminal_chat(db, create=False)
        return chat.id, chat.character_id

    chat_id, character = db_call(terminal_character)
    assert character == nova
    assert "* #" in text(run(auth_client, "chars ls"))
    said = run(auth_client, "say hi in your voice qz27")
    assert said["client"]["say"]["chat_id"] == chat_id  # spoken with the character's voice
    assert run(auth_client, f"chars use {noah}")["ok"]
    assert db_call(terminal_character)[1] == noah
    assert run(auth_client, "chars off")["ok"]
    assert db_call(terminal_character)[1] is None


# --------------------------------------------------------------------------- selftest
def test_selftest_runs_sleeping_jobs_on_the_workers(auth_client, captured):
    from app.services import terminal_shell

    res = run(auth_client, "selftest 3 0.1")
    assert res["ok"] and "spawned 3 job(s)" in text(res)
    ids = [w for w in res["lines"][0].split(": ", 1)[1].split()]
    assert len(ids) == 3

    async def kinds(db):
        from app.models.jobs import Job

        rows = (await db.execute(select(Job).where(Job.kind == "terminal.selftest"))).scalars().all()
        return {j.id[:8]: j for j in rows}

    jobs = db_call(kinds)
    assert set(ids) <= set(jobs)
    ran = drain_jobs()
    full = [j.id for j in jobs.values() if j.id[:8] in ids]
    assert set(full) <= set(ran)
    assert asyncio.run(terminal_shell.watch_selftest(full, 0.1, 1, timeout_s=5)) == "done"
    assert any("selftest: 3/3 ok" in c["message"] for c in captured)
    for bad in ("selftest 0", "selftest 99", "selftest x", "selftest 2 60", "selftest 2 1 3"):
        assert run(auth_client, bad)["ok"] is False, bad


RAW_ERROR = ("OperationalError: (sqlite3.OperationalError) database is locked\n"
             "[SQL: UPDATE jobs SET status=?, result=? WHERE jobs.id = ?]\n"
             "[parameters: ('failed', 'enc1:QUJDREVGR0hJSktMTU5PUA==', 'x')]\n"
             "(Background on this error at: https://sqlalche.me/e/21/e3q8)")


def test_job_errors_are_scrubbed_before_the_terminal_shows_them(auth_client, captured):
    """Raw job errors can carry SQL, bound parameters and enc1: values: the terminal shows the scrubbed text only."""
    import uuid

    from app.models.jobs import Job
    from app.services import terminal_shell

    job_id = str(uuid.uuid4())

    async def seed(db):
        db.add(Job(id=job_id, kind="office.create", status="failed", title="Broken report qz29", error=RAW_ERROR))
        await db.commit()

    db_call(seed)
    listing = text(run(auth_client, "jobs failed"))
    line = next(ln for ln in listing.splitlines() if "Broken report qz29" in ln)
    assert "OperationalError" in line
    assert not any(bad in listing for bad in ("[SQL", "UPDATE jobs", "enc1:", "[parameters", "sqlalche.me"))
    assert asyncio.run(terminal_shell.relay_answer(job_id, 0, 0, 1, timeout_s=1)) == "failed"
    printed = [c["message"] for c in captured if c.get("source") == "ask" and job_id[:8] in c["message"]]
    assert printed == [f"ask {job_id[:8]} failed: OperationalError: (sqlite3.OperationalError) database is locked"]


def test_a_failed_history_write_does_not_break_the_command(auth_client, monkeypatch):
    """The history write rolls back on a busy database; the (expired) user is reloaded, the command still runs."""
    from app.services import terminal_shell

    async def busy(db, key, value):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(terminal_shell, "set_setting", busy)
    res = run(auth_client, "selftest 1 0.1")
    assert res["ok"] and "spawned 1 job(s)" in text(res), res
    drain_jobs()


# --------------------------------------------------------------------------- chats / export
def test_chats_and_export_point_at_the_download(auth_client, fake_llm):
    from app.services import chat_service as cs

    async def seed(db):
        chat = await cs.create_chat(db, title="Trip to Kyoto qz28")
        await cs.add_message(db, chat, "user", "Plan 3 days in Kyoto")
        await cs.add_message(db, chat, "assistant", "Day 1: Fushimi Inari")
        await db.commit()
        return chat.id

    chat_id = db_call(seed)
    assert f"#{chat_id}" in text(run(auth_client, "chats kyoto qz28"))
    res = run(auth_client, f"export {chat_id} json")
    assert res["ok"] and res["client"] == {"download": f"/api/chats/{chat_id}/export?format=json"}
    assert "Trip to Kyoto qz28" in text(res) and "JSON" in text(res)
    assert run(auth_client, f"export #{chat_id} markdown")["client"]["download"].endswith("format=md")
    assert run(auth_client, f"export {chat_id} txt")["client"]["download"].endswith("format=txt")
    latest = run(auth_client, "export")  # the most recently active chat
    assert latest["ok"] and "/api/chats/" in latest["client"]["download"]
    assert run(auth_client, "export 99999999")["ok"] is False
    sentence = run(auth_client, "export my notes as a pdf qz28")  # a request for the AI
    assert "reads like a question" in text(sentence)
    drain_jobs()
    download = auth_client.get(res["client"]["download"])
    assert download.status_code == 200 and download.json()["chat"]["title"] == "Trip to Kyoto qz28"


# --------------------------------------------------------------------------- help
def test_help_lists_every_new_command(auth_client, fake_llm):
    full = text(run(auth_client, "help"))
    for usage in ("ls [-a] [folder]", "cd [folder]", "cat <file>", "rm [-r] [-n] <file|folder>...", "trash [ls]",
                  "restore <id>", "code <request>", "do <task in plain words>", "voice [on|off]", "say <text>",
                  "chars [ls] | chars use <name|id> | chars off", "selftest [jobs] [seconds]",
                  "export [<chat-id>|last] [md|txt|json]", "chats [words]", "<anything else>"):
        assert usage in full, usage
    assert "Files (sandboxed" in full and "operating-system shell" in full
    assert run(auth_client, "help rm")["lines"][0].startswith("rm")
    assert "takes no arguments" in text(run(auth_client, "help status"))
    names = {c["name"] for c in auth_client.get("/api/terminal/commands").json()["items"]}
    assert {"ls", "cd", "pwd", "cat", "rm", "trash", "restore", "code", "do", "voice", "say", "chars", "selftest",
            "export", "chats"} <= names
