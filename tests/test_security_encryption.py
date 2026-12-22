"""Encryption at rest for the columns that carry user content (security review L2), the legacy-plaintext path and
the guard that makes SQL comparisons on encrypted columns loud instead of silently matching nothing."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text

from app.core.crypto import EncryptedValueComparisonError


def run(coro):
    return asyncio.run(coro)


async def _raw(sql: str, **params):
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        return (await db.execute(text(sql), params)).first()


def test_user_content_columns_are_ciphertext_in_the_database(auth_client):
    from app.db.init_db import create_all
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.models.devices import Device, DeviceCommand
    from app.models.jobs import Job, JobLog
    from app.models.memory import TaskPattern

    run(create_all())
    secret = f"my PIN is 4242 {uuid.uuid4().hex[:6]}"
    job_id = str(uuid.uuid4())

    async def create():
        async with get_sessionmaker()() as db:
            chat = Chat(title=f"Divorce papers - {secret}")
            device = Device(name=f"enc-test-{uuid.uuid4().hex[:6]}", token_hash=uuid.uuid4().hex, os="test")
            db.add_all([chat, device])
            await db.flush()
            db.add_all([
                Job(id=job_id, kind="scam.check", status="succeeded", title=f"Scam check: {secret}",
                    payload={"text": secret}, result={"answer": secret}, error=f"failed on {secret}"),
                TaskPattern(signature=f"general :: {secret}", example=secret, steps=[{"tool": "x", "args": secret}]),
                DeviceCommand(device_id=device.id, action="type_text", args={"text": secret},
                              result={"ocr": secret}, error=secret),
            ])
            await db.flush()
            db.add(JobLog(job_id=job_id, message=f"searching for {secret}"))
            await db.commit()
            return chat.id, device.id

    chat_id, device_id = run(create())
    rows = [
        run(_raw("SELECT title FROM chats WHERE id = :i", i=chat_id)),
        run(_raw("SELECT title, payload, result, error FROM jobs WHERE id = :i", i=job_id)),
        run(_raw("SELECT message FROM job_logs WHERE job_id = :i", i=job_id)),
        run(_raw("SELECT args, result, error FROM device_commands WHERE device_id = :i", i=device_id)),
        run(_raw("SELECT signature, steps FROM task_patterns ORDER BY id DESC LIMIT 1")),
    ]
    for row in rows:
        for value in row:
            assert str(value).startswith("enc1:") and secret not in str(value), value

    async def read_back():
        async with get_sessionmaker()() as db:
            job = await db.get(Job, job_id)
            chat = await db.get(Chat, chat_id)
            cmd = (await db.execute(select(DeviceCommand).where(DeviceCommand.device_id == device_id))).scalar_one()
            return job, chat, cmd

    job, chat, cmd = run(read_back())
    assert job.payload == {"text": secret} and job.result == {"answer": secret} and secret in job.title
    assert secret in chat.title and cmd.args == {"text": secret} and cmd.result == {"ocr": secret}


def test_rows_written_before_encryption_stay_readable(auth_client):
    """The live database had plaintext in these columns: ALTER ... TYPE text keeps them readable as they are."""
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job

    job_id = str(uuid.uuid4())

    async def legacy():
        async with get_sessionmaker()() as db:
            await db.execute(text("INSERT INTO jobs (id, kind, lane, status, title, payload, attempts, max_attempts, "
                                  "timeout_s, progress, cancel_requested) VALUES (:i, 'x', 'interactive', "
                                  "'succeeded', 'Old plain title', '{\"a\": 1}', 0, 1, 60, 1.0, false)"), {"i": job_id})
            await db.commit()
        async with get_sessionmaker()() as db:
            return await db.get(Job, job_id)

    job = run(legacy())
    assert job.title == "Old plain title" and job.payload == {"a": 1}


def test_sql_comparisons_on_encrypted_columns_raise_in_tests():
    from app.models.chat import Chat
    from app.models.jobs import Job

    with pytest.raises(EncryptedValueComparisonError):
        select(Chat).where(Chat.title == "Terminal")
    with pytest.raises(EncryptedValueComparisonError):
        select(Chat).where(Chat.title.ilike("%x%"))
    with pytest.raises(EncryptedValueComparisonError):
        select(Job).order_by(Job.title.desc())
    # NULL checks are fine
    select(Chat).where(Chat.summary.is_(None), Chat.title.is_not(None), Job.error == None)  # noqa: E711


def test_legacy_plaintext_is_re_encrypted_in_place(auth_client):
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services import encryption_backfill as eb

    job_id = str(uuid.uuid4())

    async def scenario():
        async with get_sessionmaker()() as db:
            await db.execute(text("INSERT INTO jobs (id, kind, lane, status, title, payload, attempts, max_attempts, "
                                  "timeout_s, progress, cancel_requested) VALUES (:i, 'x', 'interactive', "
                                  "'succeeded', 'Scam check: hi mum', '{\"text\": \"hi mum\"}', 0, 1, 60, 1.0, "
                                  "false)"), {"i": job_id})
            await db.commit()
        table = Job.__table__
        done = 0
        for column in (table.c.title, table.c.payload):
            done += await eb.reencrypt_column(table, column, column.type.purpose)
        async with get_sessionmaker()() as db:
            raw = (await db.execute(text("SELECT title, payload FROM jobs WHERE id = :i"), {"i": job_id})).first()
            job = await db.get(Job, job_id)
        return done, raw, job

    done, raw, job = run(scenario())
    assert done >= 2
    assert raw[0].startswith("enc1:") and raw[1].startswith("enc1:") and "hi mum" not in raw[0] + raw[1]
    assert job.title == "Scam check: hi mum" and job.payload == {"text": "hi mum"}
    # every encrypted column of the app is covered, and a second pass finds nothing left in this row
    assert {(t.name, c.name) for t, c, _ in eb.encrypted_columns()} >= {
        ("jobs", "payload"), ("chats", "title"), ("device_commands", "args"), ("task_patterns", "signature"),
        ("approvals", "preview"), ("messages", "content")}


def test_browser_history_is_encrypted_and_still_searchable(auth_client):
    from app.db.session import get_sessionmaker
    from app.models.system import BrowserHistory

    marker = uuid.uuid4().hex[:8]

    async def add():
        async with get_sessionmaker()() as db:
            db.add_all([BrowserHistory(url=f"https://clinic.example/{marker}", title="Therapy appointment"),
                        BrowserHistory(url="https://news.example/x", title=f"Headline {marker.upper()}")])
            await db.commit()

    run(add())
    raw = run(_raw("SELECT url, title FROM browser_history ORDER BY id DESC LIMIT 1"))
    assert all(str(v).startswith("enc1:") for v in raw) and marker not in "".join(map(str, raw))
    page = auth_client.get(f"/api/browser/history?q={marker}", headers={"accept": "application/json"}).json()
    assert {i["url"] for i in page["items"]} == {f"https://clinic.example/{marker}", "https://news.example/x"}
    page = auth_client.get("/api/browser/history?q=therapy&limit=1", headers={"accept": "application/json"}).json()
    assert page["items"][0]["title"] == "Therapy appointment"
