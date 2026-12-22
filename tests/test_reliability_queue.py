"""Queue reliability: a stopped / failed / dead-lettered chat reply never stays "thinking" (finalizers settle it with
status + meta.error and sync it), chat turns never auto-retry (no repeated actions) while fetch kinds keep their
retries, users only see short safe error texts (no SQL, no enc1: values) while the raw error stays in the job row,
the server log and the AI-error memory, LIMITS['jobs_per_minute'] per user, and at most 4 workers."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.chat import Message
from app.models.jobs import Job
from app.models.memory import Memory
from app.services import queue
from tests.conftest import api_headers, drain_jobs

RAW_SQL = "UPDATE messages SET content=?, status=? WHERE messages.id = ?"
ENC = "enc1:QUJDREVGR0hJSktMTU5PUFFSU1RVVldY"
SQL_DUMP = "[SQL: SELECT secret FROM vault]"


def new_chat(client) -> int:
    return client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str) -> dict[str, Any]:
    r = client.post(f"/api/chats/{chat_id}/messages", json={"content": text},
                    headers=api_headers(client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    return r.json()


def message(client, chat_id: int, message_id: int) -> dict[str, Any]:
    items = client.get(f"/api/chats/{chat_id}/messages?limit=100", headers=api_headers(client)).json()["items"]
    return next(m for m in items if m["id"] == message_id)


def job_row(job_id: str) -> Job:
    async def get() -> Job:
        async with get_sessionmaker()() as db:
            row = await db.get(Job, job_id)
            await db.commit()
            return row

    return asyncio.run(get())


@pytest.fixture
def synced(monkeypatch) -> list[tuple[str, str, Any, Any]]:
    from app.services import chat_finalizer

    events: list[tuple[str, str, Any, Any]] = []

    async def fake_sync(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident, data))

    monkeypatch.setattr(chat_finalizer, "sync", fake_sync)
    return events


@pytest.fixture
def emitted(monkeypatch) -> list[tuple[str, Any]]:
    """Everything the queue and the terminal push to the browsers."""
    from app.services import activity

    events: list[tuple[str, Any]] = []
    original_q, original_a = queue.emit_user, activity.emit_user

    async def capture_q(user_id, event, data):
        events.append((event, data))
        await original_q(user_id, event, data)

    async def capture_a(user_id, event, data):
        events.append((event, data))
        await original_a(user_id, event, data)

    monkeypatch.setattr(queue, "emit_user", capture_q)
    monkeypatch.setattr(activity, "emit_user", capture_a)
    return events


def _set_handler(monkeypatch, kind: str, fn) -> None:
    monkeypatch.setattr(queue._HANDLERS[kind], "fn", fn)


async def _persist(message_id: int, content: str, status: str = "streaming") -> None:
    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        msg.content = content
        msg.status = status
        await db.commit()


# ------------------------------------------------------------------------------------------- finalizers (M1)
def test_stopping_a_queued_reply_settles_it_on_every_device(auth_client, synced):
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "write me a long poem about the sea qr1")
    msg_id, job_id = sent["assistant_message"]["id"], sent["job_id"]
    r = auth_client.post(f"/api/chats/{cid}/stop", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["stopped"] == 1
    reply = message(auth_client, cid, msg_id)
    assert reply["status"] == "stopped" and reply["meta"]["error"] == "The reply was stopped by you."
    assert job_row(job_id).status == "cancelled"
    update = next(e for e in synced if e[:3] == ("message", "update", msg_id))
    assert update[3]["status"] == "stopped" and update[3]["chat_id"] == cid and update[3]["meta"]["error"]
    assert job_id not in drain_jobs()  # never runs after the stop


def test_failed_reply_gets_error_status_and_a_safe_reason(auth_client, synced, emitted, monkeypatch):
    calls: list[int] = []

    async def boom(ctx, payload):
        calls.append(int(payload["assistant_message_id"]))
        await ctx.delta("Partial answer that")
        await _persist(int(payload["assistant_message_id"]), "Partial")  # the DB copy lags behind the stream
        raise OperationalError(RAW_SQL, (ENC, "streaming", 7), Exception("database is locked"))

    _set_handler(monkeypatch, "chat.turn", boom)
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "add buy milk to my to-dos qr2")
    msg_id, job_id = sent["assistant_message"]["id"], sent["job_id"]
    assert drain_jobs() == [job_id]
    assert calls == [msg_id]  # ran once: never retried, so no action can repeat
    reply = message(auth_client, cid, msg_id)
    safe = "The reply failed (database busy) - try again."
    assert reply["status"] == "error" and reply["meta"]["error"] == safe
    assert reply["content"] == "Partial answer that"  # partial content kept (extended to what was on screen)
    assert any(e[:3] == ("message", "update", msg_id) and e[3]["status"] == "error" for e in synced)
    job = job_row(job_id)
    assert job.status == "failed" and job.attempts == 1 and job.max_attempts == 1
    assert "UPDATE messages" in job.error and "database is locked" in job.error  # raw error kept for debugging
    done = [d for e, d in emitted if e == "job.done" and d.get("job_id") == job_id]
    assert done and done[-1]["status"] == "failed" and done[-1]["error"] == safe
    user_facing = [str(d) for e, d in emitted if e in ("job.done", "terminal")]
    assert not any("enc1:" in t or "UPDATE messages" in t or "[SQL" in t for t in user_facing)
    assert any("Failed:" in d["message"] and "database busy" in d["message"] for e, d in emitted
               if e == "terminal" and d.get("job_id") == job_id)

    async def lessons() -> list[Memory]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars().all()
            await db.commit()
            return [m for m in rows if (m.meta or {}).get("job_id") == job_id]

    mem = asyncio.run(lessons())
    assert mem and "UPDATE messages" in mem[0].content  # the raw error is logged into memory


def test_handler_log_lines_never_show_sql_or_encrypted_values(emitted):
    async def go() -> None:
        job = Job(id=str(uuid.uuid4()), kind="chat.turn", title="t", payload={}, attempts=1)
        ctx = queue.JobContext(job)
        await ctx.log(f"Memory update skipped: (sqlite3.OperationalError) database is locked\n[SQL: {RAW_SQL}]\n"
                      f"[parameters: ('{ENC}', 3)]", level="warn")
        await ctx.log(f"token {ENC} leaked", level="info")

    asyncio.run(go())
    lines = [d["message"] for e, d in emitted if e == "terminal"]
    assert lines[-2] == "Memory update skipped: (sqlite3.OperationalError) database is locked"
    assert lines[-1] == "token [encrypted] leaked"


def test_stopping_a_running_reply_keeps_the_streamed_text(auth_client, synced, monkeypatch):
    state = {"started": False}

    async def slow(ctx, payload):
        await ctx.delta("Once upon a time, ")
        await ctx.delta("a lighthouse")
        await _persist(int(payload["assistant_message_id"]), "Once upon a time, ")
        state["started"] = True
        await asyncio.sleep(60)
        return {"never": True}

    _set_handler(monkeypatch, "chat.turn", slow)
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "tell me a story qr3")
    msg_id, job_id = sent["assistant_message"]["id"], sent["job_id"]

    async def scenario() -> None:
        job = await queue._claim(job_id, "test-worker")
        task = asyncio.create_task(queue._run_tracked(job, "test-worker"))
        for _ in range(200):
            if state["started"]:
                break
            await asyncio.sleep(0.01)
        assert await queue.cancel(job_id)
        await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    reply = message(auth_client, cid, msg_id)
    assert reply["status"] == "stopped" and reply["content"] == "Once upon a time, a lighthouse"
    assert reply["meta"]["error"] == "The reply was stopped by you."
    assert job_row(job_id).status == "cancelled"


def test_dead_lettered_reply_is_settled_by_the_sweeper(auth_client, synced):
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "summarise my week qr4")
    msg_id, job_id = sent["assistant_message"]["id"], sent["job_id"]

    async def worker_dies_then_sweep() -> dict[str, int]:
        await queue._claim(job_id, "dead-worker")  # running, attempts 1 - then the worker process dies
        async with get_sessionmaker()() as db:
            job = await db.get(Job, job_id)
            job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=queue.STALE_S + 30)
            await db.commit()
        return await queue.sweep_once()

    stats = asyncio.run(worker_dies_then_sweep())
    assert stats["dead"] >= 1 and stats["requeued"] == 0  # a chat turn is never re-run after a crash
    job = job_row(job_id)
    assert job.status == "failed" and "worker died" in job.error
    reply = message(auth_client, cid, msg_id)
    assert reply["status"] == "error"
    assert reply["meta"]["error"] == "The reply was interrupted (the worker stopped responding) - try again."


def test_restart_interruption_is_settled_not_rerun(auth_client, synced):
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "draft a reply to the landlord qr5")
    msg_id, job_id = sent["assistant_message"]["id"], sent["job_id"]

    async def crash_and_restart() -> None:
        await queue._claim(job_id, "old-process")
        await queue.recover_on_startup()

    asyncio.run(crash_and_restart())
    assert job_row(job_id).status == "failed"
    reply = message(auth_client, cid, msg_id)
    assert reply["status"] == "error" and "interrupted (Elvin Ace was restarted)" in reply["meta"]["error"]


def test_finalizer_leaves_finished_replies_alone(auth_client, fake_llm, synced):
    fake_llm.reply = "All done here."
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "hello there qr6")
    assert drain_jobs() == [sent["job_id"]]
    job = job_row(sent["job_id"])

    asyncio.run(queue._run_finalizers(job, "failed", "should not appear"))
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["status"] == "done" and "error" not in reply["meta"] and reply["content"] == "All done here."
    assert queue.finalizers("chat.turn") and queue.finalizers("planner.continue") and queue.finalizers("terminal.code")


# ------------------------------------------------------------------------------------- retry policy (M8)
def test_side_effect_kinds_never_auto_retry_but_fetch_kinds_do():
    specs = queue.handlers()
    assert specs["chat.turn"].max_attempts == 1 and specs["chat.turn"].declared_attempts == 2
    for kind in ("planner.continue", "media.image", "media.music", "social.send"):
        assert specs[kind].max_attempts == 1, kind
    for kind in ("files.index", "insights.update", "market.refresh", "products.check"):
        assert specs[kind].max_attempts == 2, kind
    assert queue.retry_limit("chat.turn", 5) == 1 and queue.retry_limit("files.index", 3) == 3


def test_a_failing_chat_turn_runs_its_actions_exactly_once(auth_client, monkeypatch):
    todos: list[str] = []

    async def adds_a_todo_then_fails(ctx, payload):
        todos.append("buy milk")  # a tool with a side effect already ran...
        raise RuntimeError("the model connection dropped")  # ...then the turn fails (normally retryable)

    _set_handler(monkeypatch, "chat.turn", adds_a_todo_then_fails)
    cid = new_chat(auth_client)
    sent = send(auth_client, cid, "add buy milk qr7")
    assert drain_jobs() == [sent["job_id"]]
    assert drain_jobs() == []  # nothing re-queued
    assert todos == ["buy milk"]
    job = job_row(sent["job_id"])
    assert job.status == "failed" and job.not_before is None
    reply = message(auth_client, cid, sent["assistant_message"]["id"])
    assert reply["meta"]["error"] == "The reply failed (the model connection dropped) - try again."


def test_a_fetch_job_still_retries(monkeypatch):
    attempts: list[int] = []

    async def flaky(ctx, payload):
        attempts.append(ctx.attempt)
        raise RuntimeError("feed timed out")

    _set_handler(monkeypatch, "files.index", flaky)

    async def scenario() -> Job:
        job_id = await queue.enqueue("files.index", {"file_ids": []}, lane="background", enforce_limit=False)
        try:
            job = await queue._claim(job_id, "test-worker")
            await queue.run_job(job, "test-worker")
            async with get_sessionmaker()() as db:
                row = await db.get(Job, job_id)
                await db.commit()
                return row
        finally:
            await queue.cancel(job_id)  # never leave a delayed retry behind for other tests

    row = asyncio.run(scenario())
    assert attempts == [1] and row.status == "queued" and row.not_before is not None and row.max_attempts == 2


# ---------------------------------------------------------------------------------------- safe error texts
def test_failure_reason_and_scrubbing():
    locked = OperationalError(RAW_SQL, (ENC, "x", 1), Exception("database is locked"))
    assert queue.failure_reason(locked) == "database busy"
    assert queue.failure_reason(TimeoutError(), timeout_s=1800) == "it took longer than 30 min"
    assert queue.failure_reason(ValueError("chat or message no longer exists")) == "chat or message no longer exists"
    leaky = ValueError(" ".join(["bad value", ENC, "in", SQL_DUMP]))
    assert queue.failure_reason(leaky) == "bad value [encrypted] in"
    assert queue.failure_reason(KeyError("assistant_message_id")) == "an internal error"
    try:
        raise RuntimeError("wrapper") from locked
    except RuntimeError as exc:
        assert queue.failure_reason(exc) == "database busy"  # the cause chain is inspected
    scrubbed = queue.scrub_error(f"(sqlite3.OperationalError) database is locked\n[SQL: {RAW_SQL}]\n"
                                 f"[parameters: ('{ENC}', 1)]\n(Background on this error at: https://sqlalche.me/e/20)")
    assert scrubbed == "database is locked"
    job = Job(id="x", kind="chat.turn", title="Reply", payload={})
    assert queue.user_message(job, "failed", "database busy") == "The reply failed (database busy) - try again."
    other = Job(id="y", kind="files.index", title="Index files", payload={})
    assert queue.user_message(other, "dead", "Elvin Ace was restarted") == \
        "“Index files” was interrupted (Elvin Ace was restarted) - try again."


# ------------------------------------------------------------------------------------------- limits / workers
def _one_window(monkeypatch, guards) -> None:
    """The whole test runs in one rate window (a real minute boundary must not reset the count mid-test)."""
    counts: dict[str, int] = {}

    async def incr_window(key: str, ttl: int) -> int:
        counts[key] = counts.get(key, 0) + 1
        return counts[key]

    monkeypatch.setattr(guards, "incr_window", incr_window)


def test_jobs_per_minute_is_enforced_per_user(monkeypatch):
    from app.core import guards

    monkeypatch.setitem(LIMITS, "jobs_per_minute", 2)
    _one_window(monkeypatch, guards)
    user = 900_000 + int(uuid.uuid4().int % 1000)

    async def scenario() -> tuple[list[str], Exception]:
        made: list[str] = []
        try:
            for _ in range(2):
                made.append(await queue.enqueue("mail.poll", {}, lane="background", user_id=user))
            with pytest.raises(queue.JobRateLimited) as refused:
                await queue.enqueue("mail.poll", {}, lane="background", user_id=user)
            made.append(await queue.enqueue("mail.poll", {}, lane="background", user_id=user + 1))  # other user
            made.append(await queue.enqueue("mail.poll", {}, lane="background", user_id=user,
                                            enforce_limit=False))  # approved / internal follow-ups pass
            return made, refused.value
        finally:
            for job_id in made:
                await queue.cancel(job_id)

    made, err = asyncio.run(scenario())
    assert len(made) == 4
    assert err.status_code == 429 and "at most 2 per minute" in err.detail and "try again" in err.detail


def test_jobs_per_minute_refuses_a_chat_message_clearly(auth_client, fake_llm, monkeypatch):
    from app.core import guards

    monkeypatch.setitem(LIMITS, "jobs_per_minute", 1)
    _one_window(monkeypatch, guards)
    cid = new_chat(auth_client)
    first = send(auth_client, cid, "first question qr8")
    r = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "second question qr8"},
                         headers=api_headers(auth_client, uuid.uuid4().hex))
    assert r.status_code == 429 and "Too many AI tasks" in r.json()["detail"]
    items = auth_client.get(f"/api/chats/{cid}/messages", headers=api_headers(auth_client)).json()["items"]
    assert [m["content"] for m in items if m["role"] == "user"] == ["first question qr8"]  # nothing half-created
    assert first["job_id"] in drain_jobs()


def test_never_more_than_four_workers():
    from app.core.config import get_settings, set_settings

    set_settings(get_settings().model_copy(update={"QUEUE_WORKERS": 9}))
    assert queue._worker_count() == queue.MAX_WORKERS == 4
    set_settings(get_settings().model_copy(update={"QUEUE_WORKERS": 2}))
    assert queue._worker_count() == 2


def test_a_step_that_repeats_is_shown_once(monkeypatch):
    """Nine clicks on a calculator showed "Connecting to device ..." eighteen times (live, 2026-12-20)."""
    from app.services import activity

    shown: list[str] = []

    async def keep(user_id, event, payload):
        shown.append(payload["message"])

    monkeypatch.setattr(activity, "emit_user", keep)
    job = f"steps-{uuid.uuid4().hex[:8]}"
    ctx = queue.JobContext(Job(id=job, kind="planner.continue", title="t", payload={}, user_id=1, attempts=1))

    async def work() -> None:
        for said in ("Connecting…", "Connecting…", "Clicking 7", "Connecting…"):
            await ctx.step(said)
        await activity.log_activity("Connecting…", level="step", source="devices", job_id=job)  # the service's own
        await activity.log_activity("Connecting…", level="step", source="devices", job_id="another-job")

    asyncio.run(work())
    assert shown == ["Connecting…", "Clicking 7", "Connecting…", "Connecting…"]
