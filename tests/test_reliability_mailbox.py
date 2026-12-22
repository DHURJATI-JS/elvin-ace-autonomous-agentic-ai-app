"""Approved block / delete on the real mailbox: after the user approves (guard.block) the same change happens on the
IMAP server - blocked senders' mail moves to Junk, deleted mail to Trash - with IMAP MOVE, or COPY + STORE \\Deleted
+ UID EXPUNGE of exactly that UID. Never without an approval, never a plain EXPUNGE, other messages untouched."""

from __future__ import annotations

import asyncio
import uuid
from collections import namedtuple
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.jobs import Job
from app.models.productivity import EmailMessage
from app.services import guard, mail
from tests.conftest import api_headers, drain_jobs, login

Response = namedtuple("Response", "result lines")
OK = Response("OK", [b"completed"])


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def none(db):
        return []

    monkeypatch.setattr(guard, "sensitivities", none)
    monkeypatch.setitem(LIMITS, "blocks_per_day", 10_000)


class MailboxIMAP:
    """Speaks the aioimaplib subset the mailbox mirror uses; records every command."""

    def __init__(self, messages: dict[int, str], *, caps: tuple[str, ...] = ("MOVE", "UIDPLUS"),
                 folders: tuple[tuple[str, str], ...] = (("\\Junk", "Junk E-mail"), ("\\Trash", "Deleted Items"))):
        self.messages = dict(messages)  # uid -> Message-ID (all in INBOX)
        self.caps = set(caps)
        self.folders = folders
        self.commands: list[tuple[Any, ...]] = []
        self.location: dict[int, str] = {}  # uid -> folder it was moved / copied to
        self.deleted_flag: set[int] = set()
        self.expunged: set[int] = set()

    async def wait_hello_from_server(self) -> None:
        self.commands.append(("hello",))

    async def login(self, user, password):
        self.commands.append(("login",))
        return OK

    async def list(self, reference, pattern):
        self.commands.append(("list", reference, pattern))
        lines = [f'* LIST (\\HasNoChildren {flag}) "/" "{name}"'.encode() for flag, name in self.folders]
        return Response("OK", [*lines, b'* LIST (\\HasChildren) "/" INBOX', b"LIST completed"])

    async def select(self, mailbox="INBOX"):
        self.commands.append(("select", mailbox))
        return Response("OK", [b"[READ-WRITE] SELECT completed"])

    def has_capability(self, name: str) -> bool:
        return name in self.caps

    def _inbox(self) -> list[int]:
        return [u for u in self.messages if u not in self.location and u not in self.expunged]

    async def uid_search(self, *criteria, charset="utf-8"):
        self.commands.append(("search", *criteria))
        assert criteria[:2] == ("HEADER", "Message-ID") and charset is None
        wanted = criteria[2][1:-1]
        found = [u for u in self._inbox() if wanted in self.messages[u]]  # servers match substrings
        return Response("OK", [" ".join(map(str, found)).encode(), b"SEARCH completed"])

    async def uid(self, command, *args):
        self.commands.append(("uid", command, *args))
        uid = int(args[0])
        if command == "fetch":
            assert "PEEK" in args[1]  # never marks anything as read
            raw = f"Message-ID: {self.messages[uid]}\r\n\r\n".encode()
            return Response("OK", [f"1 FETCH (UID {uid} BODY[HEADER.FIELDS (MESSAGE-ID)] {{{len(raw)}}}".encode(),
                                   bytearray(raw), b")", b"FETCH completed"])
        if command == "move":
            assert "MOVE" in self.caps
            self.location[uid] = args[1][1:-1]
            return OK
        if command == "copy":
            self.location[uid] = args[1][1:-1]
            return OK
        if command == "store":
            assert args[1:] == ("+FLAGS.SILENT", "(\\Deleted)")
            self.deleted_flag.add(uid)
            return OK
        if command == "expunge":
            assert "UIDPLUS" in self.caps and len(args) == 1  # UID EXPUNGE <that uid> only
            self.expunged.add(uid)
            return OK
        raise AssertionError(f"unexpected UID {command}")

    async def expunge(self):
        raise AssertionError("a plain EXPUNGE would also remove other messages marked as deleted")

    async def logout(self):
        self.commands.append(("logout",))
        return OK


def _ingest(sender: str, subject: str, msgid: str) -> EmailMessage:
    p = mail.Parsed(message_id=msgid, thread_id=msgid, from_name="", from_addr=sender, to="me@example.com",
                    subject=subject, date=None, text=f"{subject} - hello")

    async def run() -> EmailMessage:
        async with get_sessionmaker()() as db:
            item = await mail.ingest(db, p)
            await db.commit()
            return item.row

    return asyncio.run(run())


def _setup(monkeypatch, caps: tuple[str, ...]) -> tuple[MailboxIMAP, dict[str, Any]]:
    tag = uuid.uuid4().hex[:8]
    spammer = f"deals-{tag}@spam.example"
    ids = {"spam1": f"<s1-{tag}@spam.example>", "spam2": f"<s2-{tag}@spam.example>",
           "friend": f"<f-{tag}@example.org>", "other": f"<x-{tag}@example.net>"}
    rows = {"spam1": _ingest(spammer, "Win a cruise", ids["spam1"]),
            "spam2": _ingest(spammer, "Last chance", ids["spam2"]),
            "friend": _ingest(f"friend-{tag}@example.org", "Lunch?", ids["friend"])}
    fake = MailboxIMAP({11: ids["spam1"], 12: ids["spam2"], 13: ids["friend"], 14: ids["other"]}, caps=caps)
    fake.deleted_flag.add(14)  # flagged \Deleted by another mail app: must survive
    monkeypatch.setattr(mail, "imap_configured", lambda: True)
    monkeypatch.setattr(mail, "_client_factory", lambda: fake)
    return fake, {"spammer": spammer, "rows": rows, "ids": ids}


def _approve_block(c, spammer: str, delete_ids: list[int]) -> dict[str, Any]:
    appr = asyncio.run(guard.request_block([{"channel": "email", "address": spammer, "reason": "ads"}],
                                           delete_email_ids=delete_ids))
    decided = c.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=api_headers(c)).json()
    assert decided["status"] == "executed", decided
    return decided


def _job(job_id: str) -> Job:
    async def get() -> Job:
        async with get_sessionmaker()() as db:
            row = await db.get(Job, job_id)
            await db.commit()
            return row

    return asyncio.run(get())


def test_approved_block_and_delete_move_exactly_those_messages(c, monkeypatch):
    fake, s = _setup(monkeypatch, ("MOVE", "UIDPLUS"))
    assert not [cmd for cmd in fake.commands if cmd[0] == "uid"]  # nothing happens before the approval
    decided = _approve_block(c, s["spammer"], [s["rows"]["spam2"].id])
    mailbox = decided["result"]["mailbox"]
    assert mailbox["queued"] is True and mailbox["messages"] == 2
    assert mailbox["job_id"] in drain_jobs()
    assert fake.location == {11: "Junk E-mail", 12: "Deleted Items"}  # block -> Junk, delete -> Trash
    assert 13 not in fake.location and 14 not in fake.expunged and not fake.expunged
    moves = [cmd for cmd in fake.commands if cmd[:2] == ("uid", "move")]
    assert [m[2] for m in moves] == ["11", "12"]  # one verified UID per command, never a range
    result = _job(mailbox["job_id"]).result
    assert result["moved_to_junk"] == 1 and result["moved_to_trash"] == 1 and result["ok"] is True

    async def local() -> dict[int, str | None]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(EmailMessage).where(EmailMessage.id.in_(
                [r.id for r in s["rows"].values()])))).scalars().all()
            await db.commit()
            return {r.id: r.folder for r in rows}

    folders = asyncio.run(local())
    assert folders == {s["rows"]["spam1"].id: "blocked", s["rows"]["friend"].id: "inbox"}  # spam2 deleted locally


def test_without_move_it_copies_flags_and_expunges_only_that_uid(c, monkeypatch):
    fake, s = _setup(monkeypatch, ("UIDPLUS",))
    decided = _approve_block(c, s["spammer"], [])
    assert decided["result"]["mailbox"]["job_id"] in drain_jobs()
    uid_cmds = [cmd[1:] for cmd in fake.commands if cmd[0] == "uid" and cmd[1] != "fetch"]
    assert ("copy", "11", '"Junk E-mail"') in uid_cmds and ("copy", "12", '"Junk E-mail"') in uid_cmds
    assert ("expunge", "11") in uid_cmds and ("expunge", "12") in uid_cmds
    assert fake.expunged == {11, 12} and 14 in fake.deleted_flag and 14 not in fake.expunged


def test_without_uidplus_it_only_marks_the_message_deleted(c, monkeypatch):
    fake, s = _setup(monkeypatch, ())
    decided = _approve_block(c, s["spammer"], [s["rows"]["spam1"].id])
    job_id = decided["result"]["mailbox"]["job_id"]
    assert job_id in drain_jobs()
    assert fake.deleted_flag >= {11, 12} and not fake.expunged  # no EXPUNGE of any kind
    result = _job(job_id).result
    assert result["flagged"] == 2 and "next clean-up" in result["summary"]


def test_the_mailbox_job_never_acts_without_an_approval(c, monkeypatch):
    fake, s = _setup(monkeypatch, ("MOVE", "UIDPLUS"))

    async def sneak() -> str:
        from app.services.queue import enqueue

        return await enqueue("mail.remote", {"approval_id": 987_654_321,
                                             "actions": [{"message_id": s["ids"]["friend"], "action": "trash"}]},
                             lane="background", enforce_limit=False)

    job_id = asyncio.run(sneak())
    assert job_id in drain_jobs()
    assert fake.commands == [] and _job(job_id).result["ok"] is False  # never even connected


def test_without_imap_the_block_stays_local_and_says_so(c, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    row = _ingest(f"promo-{tag}@spam.example", "Sale", f"<p-{tag}@spam.example>")
    monkeypatch.setattr(mail, "imap_configured", lambda: False)
    decided = _approve_block(c, f"promo-{tag}@spam.example", [])
    mailbox = decided["result"]["mailbox"]
    assert mailbox["queued"] is False and "Elvin Ace only" in mailbox["note"]
    assert row.id


def test_unverified_search_hits_are_never_touched(monkeypatch):
    """The server's HEADER search matches substrings: a UID is only moved when its Message-ID is exactly the one."""
    fake = MailboxIMAP({21: "<abc@x.example>", 22: "<abc@x.example.evil>"})
    monkeypatch.setattr(mail, "imap_configured", lambda: True)
    res = asyncio.run(mail.apply_remote_actions([{"message_id": "<abc@x.example", "action": "trash"},
                                                 {"message_id": "<abc@x.example>", "action": "junk"}],
                                                client=fake))
    assert fake.location == {21: "Junk E-mail"} and res["moved_to_junk"] == 1
