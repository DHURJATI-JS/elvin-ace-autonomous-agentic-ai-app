"""Steps that survive navigation: the timeline under a reply ("Understanding your request…", planner and tool steps,
warnings, errors) is rebuilt from the job log while the reply runs (GET .../messages/{id}/steps, paginated) and kept
in ``meta.steps`` when it ends - answered directly, by the planner, stopped or failed - so a finished reply shows the
same steps after a reload and on every device. Plus the JS merge of restored and live lines (no duplicates)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"
ENC = "enc1:QUJDREVGR0hJSktMTU5PUFFSU1RVVldY"


def new_chat(client) -> int:
    return client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str) -> dict[str, Any]:
    r = client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "effort": "low"},
                    headers=api_headers(client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    return r.json()


def messages(client, chat_id: int) -> list[dict[str, Any]]:
    return client.get(f"/api/chats/{chat_id}/messages?limit=100", headers=api_headers(client)).json()["items"]


def message(client, chat_id: int, message_id: int) -> dict[str, Any]:
    return next(m for m in messages(client, chat_id) if m["id"] == message_id)


def steps(client, chat_id: int, message_id: int, **params: Any) -> dict[str, Any]:
    r = client.get(f"/api/chats/{chat_id}/messages/{message_id}/steps", params=params, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def db_run(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


def running_reply(chat_id: int, lines: list[tuple[str, str]], *, status: str = "streaming",
                  meta: dict[str, Any] | None = None) -> tuple[int, str]:
    """An assistant message whose job logged ``lines`` ((level, text), oldest first). The job row itself is finished
    (a "running" one would count against the AI queue limit of every later test): only its log matters here."""
    from app.models.chat import Message
    from app.models.jobs import Job, JobLog

    job_id = str(uuid.uuid4())

    async def add(db):
        db.add(Job(id=job_id, kind="chat.turn", title="Reply", payload={}, status="succeeded", chat_id=chat_id))
        await db.flush()
        for level, text in lines:
            db.add(JobLog(job_id=job_id, level=level, source="chat.turn", message=text))
        msg = Message(chat_id=chat_id, role="assistant", content="Partial", status=status, job_id=job_id,
                      meta=meta or {})
        db.add(msg)
        await db.commit()
        return msg.id

    return db_run(add), job_id


def _set_handler(monkeypatch, kind: str, fn) -> None:
    from app.services import queue

    monkeypatch.setattr(queue._HANDLERS[kind], "fn", fn)


# ------------------------------------------------------------------------------------------- finished replies
def test_a_finished_reply_keeps_its_steps(auth_client, fake_llm):
    drain_jobs()
    fake_llm.reply = "Tides come from the pull of the moon."
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, f"what makes the tides rise {uuid.uuid4().hex[:6]}?")
    assert sent["assistant_message"]["meta"].get("steps") is None  # nothing yet: it runs
    drain_jobs()
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["status"] == "done"
    kept = reply["meta"]["steps"]
    texts = [line["text"] for line in kept]
    assert texts[0] == "Understanding your request…" and "Thinking…" in texts
    assert {line["level"] for line in kept} <= {"step", "warn", "error"}
    # the endpoint serves the same saved copy (after a reload, on another device)
    page = steps(auth_client, cid, reply["id"])
    assert page["source"] == "saved" and page["status"] == "done" and page["items"] == kept
    assert page["next_offset"] is None


def test_the_planner_path_keeps_its_steps_too(auth_client, fake_llm, monkeypatch):
    from tests.test_skills_support import register_tool

    async def echo(ctx, text: str) -> dict:
        return {"ok": True, "echo": text}

    register_tool(monkeypatch, "t.echo", echo, {"type": "object", "properties": {"text": {"type": "string"}},
                                               "required": ["text"], "additionalProperties": False})
    fake_llm.json_reply = {"mode": "tools", "skill": None, "inputs": {}, "reply_hint": "",
                           "steps": [{"id": "s1", "tool": "t.echo", "args": {"text": "cats"}, "why": "echo it"}]}
    fake_llm.reply = "Here is what I found about cats."
    drain_jobs()
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, f"search the web for cats and echo it {uuid.uuid4().hex[:6]}")
    drain_jobs()
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["status"] == "done" and reply["meta"]["plan"]["steps"][0]["status"] == "ok"  # the planner wrote it
    texts = [line["text"] for line in reply["meta"]["steps"]]
    assert "Planning the steps…" in texts and "Writing the answer…" in texts
    assert texts[0] == "Understanding your request…"


def test_a_stopped_reply_keeps_its_steps_with_the_stop(auth_client, monkeypatch):
    from app.services import queue

    state = {"started": False}

    async def slow(ctx, payload):
        await ctx.step("Understanding your request…")
        await ctx.step("Thinking…")
        state["started"] = True
        await asyncio.sleep(60)
        return {}

    _set_handler(monkeypatch, "chat.turn", slow)
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, f"a long story please {uuid.uuid4().hex[:6]}")
    job_id = sent["job_id"]

    async def scenario() -> None:
        job = await queue._claim(job_id, "test-worker")
        task = asyncio.create_task(queue._run_tracked(job, "test-worker"))
        for _ in range(300):
            if state["started"]:
                break
            await asyncio.sleep(0.01)
        assert await queue.cancel(job_id)
        await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["status"] == "stopped"
    kept = reply["meta"]["steps"]
    assert [line["text"] for line in kept[:2]] == ["Understanding your request…", "Thinking…"]
    assert kept[-1]["level"] == "warn" and kept[-1]["text"].startswith("Stopped:")


def test_a_failed_reply_keeps_its_steps_with_a_safe_error_line(auth_client, monkeypatch):
    async def fails(ctx, payload):
        await ctx.step("Understanding your request…")
        raise RuntimeError(f"the model connection dropped {ENC}")

    _set_handler(monkeypatch, "chat.turn", fails)
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, f"summarise this {uuid.uuid4().hex[:6]}")
    assert drain_jobs() == [sent["job_id"]]
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["status"] == "error"
    kept = reply["meta"]["steps"]
    assert kept[0]["text"] == "Understanding your request…"
    assert kept[-1]["level"] == "error" and kept[-1]["text"].startswith("Failed:")
    assert "enc1:" not in json.dumps(kept)


def test_older_replies_get_their_steps_from_the_job_log_without_a_write(auth_client):
    cid = new_chat(auth_client)
    msg_id, _ = running_reply(cid, [("step", "Understanding your request…"), ("info", "Noted: tense (mood)"),
                                    ("step", "Thinking…"), ("ok", "Done: Reply")], status="done")
    reply = message(auth_client, cid, msg_id)
    assert reply["meta"]["steps"] == [{"level": "step", "text": "Understanding your request…"},
                                      {"level": "step", "text": "Thinking…"}]

    from app.models.chat import Message

    async def stored(db):
        return (await db.get(Message, msg_id)).meta

    assert "steps" not in db_run(stored)  # read from the log for the page only


def test_the_saved_copy_keeps_the_newest_sixty_lines(auth_client):
    cid = new_chat(auth_client)
    msg_id, _ = running_reply(cid, [("step", f"Step {n}") for n in range(1, 71)], status="done")
    kept = message(auth_client, cid, msg_id)["meta"]["steps"]
    assert len(kept) == 60 and kept[0]["text"] == "Step 11" and kept[-1]["text"] == "Step 70"


# ------------------------------------------------------------------------------------------- running replies
def test_a_running_reply_rebuilds_its_steps_from_the_job_log_page_by_page(auth_client):
    cid = new_chat(auth_client)
    sql = "(sqlite3.OperationalError) database is locked\n[SQL: UPDATE messages SET content=? WHERE id = ?]"
    msg_id, _ = running_reply(cid, [("step", "Understanding your request…"), ("info", "Queued: Reply"),
                                    ("step", "Planning the steps…"), ("warn", "The gateway is slow - trying Docker"),
                                    ("error", f"Planner error: {sql} {ENC}"), ("step", "Thinking…")])
    first = steps(auth_client, cid, msg_id, limit=2)
    assert first["source"] == "job" and first["status"] == "streaming" and first["next_offset"] == 2
    assert [line["text"] for line in first["items"]] == ["Understanding your request…", "Planning the steps…"]
    rest = steps(auth_client, cid, msg_id, offset=2, limit=10)
    assert rest["next_offset"] is None
    assert [line["level"] for line in rest["items"]] == ["warn", "error", "step"]
    error = rest["items"][1]["text"]
    assert error.startswith("Planner error:") and error.endswith("database is locked")
    assert "UPDATE" not in error and "[SQL" not in error and "enc1:" not in error  # no SQL, no encrypted value
    # the messages list leaves an open reply's steps to this endpoint (they are not saved yet)
    assert "steps" not in message(auth_client, cid, msg_id)["meta"]


def test_steps_of_a_message_in_another_chat_are_not_found(auth_client):
    cid, other = new_chat(auth_client), new_chat(auth_client)
    msg_id, _ = running_reply(cid, [("step", "Thinking…")])
    r = auth_client.get(f"/api/chats/{other}/messages/{msg_id}/steps", headers=api_headers(auth_client))
    assert r.status_code == 404
    assert auth_client.get(f"/api/chats/{cid}/messages/99999999/steps",
                           headers=api_headers(auth_client)).status_code == 404


def test_keep_steps_leaves_open_replies_alone(auth_client):
    from app.services import agent

    cid = new_chat(auth_client)
    msg_id, job_id = running_reply(cid, [("step", "Thinking…")])
    assert asyncio.run(agent.keep_steps(msg_id, job_id)) is False
    assert "steps" not in message(auth_client, cid, msg_id)["meta"]


# ------------------------------------------------------------------------------------------- the page's JS merge
@pytest.mark.skipif(not (NODE.exists() or shutil.which("node")), reason="no node runtime")
def test_js_merge_of_restored_and_live_steps(tmp_path):
    node = str(NODE) if NODE.exists() else shutil.which("node")
    module = (ROOT / "app" / "static" / "js" / "pages" / "chat_stream.js").as_uri()
    script = tmp_path / "steps_test.mjs"
    script.write_text(f"""
import {{ mergeSteps, skipPending, stepKey }} from {json.dumps(module)};
const L = (...texts) => texts.map((t) => ({{ level: t.startsWith("!") ? "warn" : "step", text: t.replace(/^!/, "") }}));
const T = (r) => ({{ lines: r.lines.map((l) => l.text), pending: r.pending.map((l) => l.text) }});
const out = {{
  continues: T(mergeSteps(L("a", "b", "c"), L("b", "c", "d"))),
  all_saved: T(mergeSteps(L("a", "b", "c"), L("b", "c"))),
  late_events: T(mergeSteps(L("a", "b", "c", "d"), L("b", "c"))),
  after: T(mergeSteps(L("a", "b"), L("c"))),
  nothing_live: T(mergeSteps(L("a", "b"), [])),
  nothing_saved: T(mergeSteps([], L("a"))),
  repeated: T(mergeSteps(L("x", "x", "x"), L("x", "x"))),
  level_counts: T(mergeSteps(L("a", "!a"), L("a"))),
  skip: skipPending({{ level: "step", text: "d" }}, L("d", "e")),
  no_skip: skipPending({{ level: "step", text: "z" }}, L("d")),
  spaces: stepKey({{ level: "step", text: "  Thinking \\n now " }})
    === stepKey({{ level: "step", text: "Thinking now" }}),
}};
console.log(JSON.stringify(out));
""", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60,  # noqa: S603
                          check=True)
    out = json.loads(done.stdout)
    assert out["continues"] == {"lines": ["a", "b", "c", "d"], "pending": []}  # nothing twice
    assert out["all_saved"] == {"lines": ["a", "b", "c"], "pending": []}
    assert out["late_events"] == {"lines": ["a", "b", "c", "d"], "pending": ["d"]}  # "d" is still on its way
    assert out["after"] == {"lines": ["a", "b", "c"], "pending": []}
    assert out["nothing_live"] == {"lines": ["a", "b"], "pending": ["b"]}
    assert out["nothing_saved"] == {"lines": ["a"], "pending": []}
    assert out["repeated"] == {"lines": ["x", "x", "x"], "pending": []}
    assert out["level_counts"] == {"lines": ["a", "a"], "pending": ["a"]}  # the warning "a" is another line
    assert out["skip"][0] is True and [line["text"] for line in out["skip"][1]] == ["e"]
    assert out["no_skip"] == [False, []]
    assert out["spaces"] is True
