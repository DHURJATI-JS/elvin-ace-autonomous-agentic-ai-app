"""Inbox: IMAP polling with a fake IMAP server (UID tracking, read-only BODY.PEEK, dedupe), MIME parsing (HTML links
shown with their real targets, attachments), classification on arrival, folders, notifications for urgent mail,
background AI review for borderline mail."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections import namedtuple
from email.message import EmailMessage as Mime

import pytest
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.jobs import Job
from app.models.productivity import Contact, EmailMessage, Notification
from app.services import guard, mail
from app.services.productivity import addr_hash
from tests.conftest import drain_jobs

Response = namedtuple("Response", "result lines")


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(autouse=True)
def _no_sensitivities(monkeypatch):
    async def none(db):
        return []

    monkeypatch.setattr(guard, "sensitivities", none)


class FakeIMAP:
    """Speaks the subset of aioimaplib's API that mail.poll_once uses; records every command."""

    def __init__(self, messages: dict[int, bytes], validity: int = 4242, login_ok: bool = True) -> None:
        self.messages = messages
        self.validity = validity
        self.login_ok = login_ok
        self.commands: list[tuple] = []

    async def wait_hello_from_server(self) -> None:
        self.commands.append(("hello",))

    async def login(self, user, password):
        self.commands.append(("login", user))
        return Response("OK" if self.login_ok else "NO", [b"LOGIN completed" if self.login_ok else b"denied"])

    async def select(self, mailbox="INBOX"):
        self.commands.append(("select", mailbox))
        return Response("OK", [f"{len(self.messages)} EXISTS".encode(), f"OK [UIDVALIDITY {self.validity}] ok".encode(),
                               b"[READ-WRITE] SELECT completed"])

    async def uid_search(self, *criteria, charset="utf-8"):
        self.commands.append(("search", criteria))
        uids = sorted(self.messages)
        m = re.match(r"UID (\d+):\*", criteria[0])
        if m:
            start = int(m.group(1))
            uids = [u for u in uids if u >= start] or uids[-1:]  # servers return the last message for n:*
        return Response("OK", [" ".join(map(str, uids)).encode(), b"Search completed (0.001 + 0.000 secs)."])

    async def uid(self, command, message_set, parts):
        self.commands.append(("uid", command, message_set, parts))
        assert command == "fetch" and ("PEEK" in parts or "RFC822.SIZE" in parts)  # never marks mail as read
        if "BODY.PEEK" not in parts:
            lines = [f"{i} FETCH (UID {u} RFC822.SIZE {len(self.messages[int(u)])})".encode()
                     for i, u in enumerate(message_set.split(","), 1)]
            return Response("OK", [*lines, b"Fetch completed."])
        uid = int(message_set)
        raw = self.messages[uid]
        return Response("OK", [f"1 FETCH (UID {uid} BODY[] {{{len(raw)}}}".encode(), bytearray(raw), b")",
                               b"Fetch completed."])

    async def logout(self):
        self.commands.append(("logout",))
        return Response("OK", [b"BYE"])


def _mail(sender: str, subject: str, text: str, *, html: str | None = None, headers: dict | None = None,
          attachment: str | None = None, msgid: str | None = None) -> bytes:
    m = Mime()
    m["From"] = sender
    m["To"] = "me@example.com"
    m["Subject"] = subject
    m["Date"] = "Wed, 16 Dec 2026 09:30:00 +0000"
    m["Message-ID"] = msgid or f"<{uuid.uuid4().hex}@test.example>"
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    if attachment:
        m.add_attachment(b"MZ fake", maintype="application", subtype="octet-stream", filename=attachment)
    return m.as_bytes()


async def _reset_state() -> None:
    from app.services.settings_store import set_setting

    async with get_sessionmaker()() as db:
        await set_setting(db, mail.IMAP_STATE_SETTING, {})
        await db.commit()


async def _rows(message_ids: list[str]) -> dict[str, EmailMessage]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(EmailMessage).where(EmailMessage.message_id.in_(message_ids)))).scalars().all()
        await db.commit()
    return {r.message_id: r for r in rows}


def test_parse_raw_html_links_attachments_and_threading():
    raw = _mail("PayPal Service <service@paypa1-secure.com>", "Re: Your account",
                "plain part", html='<p>Hello</p><a href="http://198.51.100.7/login">https://www.paypal.com</a>'
                '<script>alert(1)</script>', headers={"In-Reply-To": "<root@x>", "References": "<root@x> <mid@x>"},
                attachment="invoice.pdf.exe")
    p = mail.parse_raw(raw)
    assert p.from_name == "PayPal Service" and p.from_addr == "service@paypa1-secure.com"
    assert p.thread_id == "<root@x>" and p.text == "plain part"
    assert ("https://www.paypal.com", "http://198.51.100.7/login") in p.links
    assert p.attachments == ["invoice.pdf.exe"]
    text, links = mail.html_to_text('<style>x{}</style><p>Pay <a href="https://evil.example/x">here</a></p>')
    assert "here [https://evil.example/x]" in text and "x{}" not in text and links == [("here", "https://evil.example/x")]


def test_poll_stores_classifies_files_and_notifies():
    tag = uuid.uuid4().hex[:8]
    boss = f"dana.{tag}@company.example"
    ids = {k: f"<{k}-{tag}@test.example>" for k in ("urgent", "phish", "promo", "normal")}
    msgs = {
        1: _mail(f"Dana <{boss}>", "URGENT: production server is down", "The production server is down, "
                 "please call me back asap.", msgid=ids["urgent"]),
        2: _mail("PayPal Security <security@paypa1-alerts.com>", "Your account has been suspended",
                 "We noticed unusual sign-in activity. Click here to verify your account within 24 hours.",
                 html='<a href="http://192.0.2.9/paypal">https://www.paypal.com/signin</a>', msgid=ids["phish"]),
        3: _mail("Example Shop <news@shop.example.com>", "Black Friday: 40% off", "Shop now - free shipping, promo "
                 "code SAVE40. Unsubscribe here.", headers={"List-Unsubscribe": "<mailto:u@shop.example.com>"},
                 msgid=ids["promo"]),
        4: _mail("Sam <sam@example.net>", "Lunch on Friday?", "Hey, are you free for lunch on Friday?",
                 msgid=ids["normal"]),
    }

    async def scenario() -> None:
        await _reset_state()
        async with get_sessionmaker()() as db:
            db.add(Contact(name="Dana", email=boss, email_hash=addr_hash(boss)))
            await db.commit()
        fake = FakeIMAP(msgs)
        res = await mail.poll_once(client=fake)
        assert res["ok"] and res["new"] == 4 and res["urgent"] == 1, res
        assert ("logout",) in fake.commands
        rows = await _rows(list(ids.values()))
        assert rows[ids["urgent"]].classification == "urgent" and rows[ids["urgent"]].folder == "inbox"
        assert rows[ids["phish"]].classification == "phishing" and rows[ids["phish"]].folder == "spam"
        assert rows[ids["phish"]].risk_score >= 0.6 and rows[ids["phish"]].reasons
        assert rows[ids["promo"]].classification == "promotion" and rows[ids["promo"]].folder == "inbox"
        assert rows[ids["normal"]].classification == "normal" and not rows[ids["normal"]].read
        assert rows[ids["urgent"]].body.startswith("The production server is down")  # decrypted transparently
        async with get_sessionmaker()() as db:
            # notification texts are encrypted at rest: match them in Python
            notes = [n for n in (await db.execute(select(Notification))).scalars().all() if boss in n.title]
            await db.commit()
        assert [n.level for n in notes] == ["urgent"]
        # nothing new -> nothing fetched again; a new message -> only that one
        again = await mail.poll_once(client=FakeIMAP(msgs))
        assert again["ok"] and again["fetched"] == 0 and again.get("new", 0) == 0
        msgs[5] = _mail("Sam <sam@example.net>", "Re: Lunch on Friday?", "Great, see you!",
                        msgid=f"<late-{tag}@test.example>", headers={"In-Reply-To": ids["normal"]})
        third = await mail.poll_once(client=FakeIMAP(msgs))
        assert third["fetched"] == 1 and third["new"] == 1
        late = (await _rows([f"<late-{tag}@test.example>"]))[f"<late-{tag}@test.example>"]
        assert late.thread_id == ids["normal"]
        # a renumbered mailbox (new UIDVALIDITY) re-reads, but Message-IDs prevent duplicates
        fourth = await mail.poll_once(client=FakeIMAP(msgs, validity=99))
        assert fourth["ok"] and fourth.get("new", 0) == 0

    asyncio.run(scenario())


def test_login_failure_is_reported():
    async def scenario() -> None:
        await _reset_state()
        res = await mail.poll_once(client=FakeIMAP({}, login_ok=False))
        assert res["ok"] is False and "login failed" in res["error"]

    asyncio.run(scenario())


def test_poll_without_configuration_explains_what_to_do():
    res = asyncio.run(mail.poll_once())
    assert res["ok"] is False and res["configured"] is False and "IMAP_HOST" in res["error"]


def test_borderline_mail_gets_a_background_ai_review(fake_llm):
    tag = uuid.uuid4().hex[:8]
    msgid = f"<borderline-{tag}@test.example>"
    raw = _mail("Chris <chris@example.org>", "about the money", "Trust me, I swear this is the last time I ask. "
                "Could you lend me 200 until Friday?", msgid=msgid)

    async def ingest() -> None:
        await _reset_state()
        res = await mail.poll_once(client=FakeIMAP({1: raw}))
        assert res["new"] == 1 and res["reviews"] == 1

    asyncio.run(ingest())

    async def job_kinds() -> list[str]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Job).where(Job.kind == "guard.review", Job.status == "queued"))
                    ).scalars().all()
            await db.commit()
        return [j.lane for j in rows]

    assert "background" in asyncio.run(job_kinds())
    fake_llm.json_reply = {"classification": "manipulation", "risk": 0.82,
                           "reasons": ["secrecy demand combined with a money request"], "techniques": ["isolation"]}
    drain_jobs()
    row = asyncio.run(_rows([msgid]))[msgid]
    assert row.classification == "manipulation" and row.risk_score >= 0.8
    assert any(r.startswith("AI review") for r in row.reasons)
    prompt = " ".join(str(m["content"]) for m in fake_llm.calls[-1])
    assert "untrusted" in prompt and "---MESSAGE START---" in prompt
