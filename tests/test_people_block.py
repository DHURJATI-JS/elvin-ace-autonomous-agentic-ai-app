"""Blocking people who send nonsense: one encrypted list (addresses, domains, numbers, handles), the "Block this
sender?" card with quotes, the opt-in automatic block (never contacts), blocked mail moved to the provider's spam
folder and never deleted, the site's own Block on WhatsApp (right person, verified, honest when it fails), and the
chat commands. The mail server and the browser are fakes; nothing real is contacted."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.jobs import Job
from app.models.people_models import BlockDetail
from app.models.productivity import AuditLog, Contact, EmailMessage, Notification, SenderBlock
from app.services import guard, mail, people
from app.services import productivity as prod
from app.skills import tools as registry
from app.skills.handlers import social_guard
from app.skills.tools import Tool, ToolContext
from tests.conftest import api_headers, drain_jobs, login
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_reliability_mailbox import OK, MailboxIMAP
from tests.test_security_gates import llm  # noqa: F401 - fixture

SCAM = ("Congratulations! You have won a prize of $5 million. Send the processing fee via gift card today to claim "
        "your prize. Don't tell anyone. Reply with your bank details and your card number.")
NONSENSE = "asdfghjkl qwertzuiop asdfghjkl zxcvbnm"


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
    """No wellbeing profile, no knowledge base matches, a wide daily limit, a fresh "asked" memory."""
    async def none(db):
        return []

    async def no_matches(db, body, **kw):
        return []

    monkeypatch.setattr(guard, "sensitivities", none)
    monkeypatch.setattr(guard, "knowledge_matches", no_matches)
    monkeypatch.setitem(LIMITS, "blocks_per_day", 10_000)
    monkeypatch.setitem(LIMITS, "block_cards_per_day", 10000)

    async def reset() -> None:
        from app.services.settings_store import set_setting

        async with get_sessionmaker()() as db:
            for key in (people.PREFS_SETTING, people.ASKED_SETTING, people.JUNK_SETTING, "social.scan.whatsapp",
                        "social.scan.telegram"):
                await set_setting(db, key, {})
            for a in (await db.execute(select(Approval).where(Approval.status == "pending"))).scalars():
                a.status = "declined"
            await db.commit()

    asyncio.run(reset())


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def tag() -> str:
    return uuid.uuid4().hex[:8]


def db_run(fn: Any) -> Any:
    async def inner() -> Any:
        async with get_sessionmaker()() as db:
            out = await fn(db)
            await db.commit()
            return out

    return run(inner())


def pending() -> list[Approval]:
    async def q(db):
        return (await db.execute(select(Approval).where(Approval.kind == "guard.block", Approval.status == "pending")
                                 .order_by(Approval.id))).scalars().all()

    return list(db_run(q))


def decide(c: TestClient, approval_id: int, approve: bool = True) -> dict[str, Any]:
    r = c.post(f"/api/approvals/{approval_id}", json={"approve": approve}, headers=api_headers(c))
    assert r.status_code == 200, r.text
    return r.json()


def block_now(c: TestClient, channel: str, address: str, **extra: Any) -> dict[str, Any]:
    r = c.post("/api/mail/blocks", json={"channel": channel, "address": address, **extra}, headers=api_headers(c))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "awaiting_approval"
    return decide(c, r.json()["approval"]["id"])


def receive(*mails: tuple[str, str, str], poll: bool = True, name: str = "") -> list[EmailMessage]:
    """New mail as the poller files it: (sender, subject, body)."""
    async def inner() -> list[EmailMessage]:
        items = []
        for sender, subject, body in mails:
            mid = f"<{uuid.uuid4().hex}@{sender.rpartition('@')[2]}>"
            p = mail.Parsed(message_id=mid, thread_id=mid, from_name=name, from_addr=sender, to="me@example.com",
                            subject=subject, date=None, text=body)
            async with get_sessionmaker()() as db:
                items.append(await mail.ingest(db, p))
                await db.commit()
        if poll:
            await mail.after_ingest(items)
        return [i.row for i in items]

    return run(inner())


def reload_mail(row: EmailMessage) -> EmailMessage | None:
    return db_run(lambda db: db.get(EmailMessage, row.id))


def add_contact(name: str, **fields: Any) -> int:
    return db_run(lambda db: prod.create_contact(db, name=name, **fields)).id


# =============================================================================== the list
def test_one_list_for_addresses_domains_numbers_and_handles_kept_encrypted(c):
    t = tag()
    number = "+1 555 01" + str(int(t, 16))[-5:]
    wanted = {"email": f"spam.{t}@junk.example", "domain": f"junk-{t}.example", "phone": number,
              "instagram": f"@crypto_{t}"}
    for channel, address in wanted.items():
        decided = block_now(c, channel, address, reason="sends nonsense")
        assert decided["status"] == "executed" and decided["result"]["ok"] is True
        assert "junk" not in decided["title"] and t not in decided["title"]  # titles are stored unencrypted
        assert t not in str(decided["result"])
    items = c.get("/api/mail/blocks", params={"limit": 50, "q": t}, headers=api_headers(c)).json()["items"]
    by_kind = {i["channel"]: i for i in items}
    assert set(by_kind) == {"email", "domain", "instagram"}  # the number is searched by its digits
    phones = c.get("/api/mail/blocks", params={"channel": "phone", "q": number[-6:]}, headers=api_headers(c)).json()
    by_kind["phone"] = phones["items"][0]
    for channel, item in by_kind.items():
        assert item["reason"] == "sends nonsense" and item["added_by"] == "user" and item["created_at"]
        assert item["kind"] == people.KINDS[channel]
    assert by_kind["instagram"]["display"] == wanted["instagram"].lstrip("@")  # "_" is part of the name
    raw = db_run(lambda db: _raw(db))
    for value in (wanted["email"], wanted["domain"], number, wanted["instagram"].lstrip("@")):
        assert value not in raw
    ids = [i["id"] for i in by_kind.values()]
    for i in ids:
        assert c.delete(f"/api/mail/blocks/{i}", headers=api_headers(c)).status_code == 200
    left = db_run(lambda db: _details(db, ids))
    assert left == ([], [])


async def _raw(db) -> str:
    rows = []
    for table in ("sender_blocks", "block_details", "audit_log", "approvals"):
        rows += [str(tuple(r)) for r in (await db.execute(text(f"SELECT * FROM {table}"))).all()]  # noqa: S608
    return "\n".join(rows)


async def _details(db, ids) -> tuple[list[Any], list[Any]]:
    return (list((await db.execute(select(SenderBlock).where(SenderBlock.id.in_(ids)))).scalars()),
            list((await db.execute(select(BlockDetail).where(BlockDetail.block_id.in_(ids)))).scalars()))


@pytest.mark.parametrize(("channel", "address"), [
    ("domain", "gmail.com"), ("domain", "co.uk"), ("domain", "not a domain"), ("phone", "call me"),
    ("phone", "12"), ("email", "nobody"), ("instagram", "two words"), ("myspace", "tom"),
])
def test_dangerous_or_invalid_blocks_are_refused(c, channel, address):
    r = c.post("/api/mail/blocks", json={"channel": channel, "address": address}, headers=api_headers(c))
    assert r.status_code == 400, r.text
    assert not pending()


def test_your_own_address_and_domain_cannot_be_blocked(monkeypatch):
    monkeypatch.setattr(guard, "_own_addresses", lambda: {"me@mydomain.example"})
    for channel, address in (("email", "Me@mydomain.example"), ("domain", "mydomain.example")):
        with pytest.raises(guard.GuardError, match="your own"):
            guard.normalize_address(channel, address)


def test_a_domain_covers_subdomains_but_never_your_contacts(c):
    t = tag()
    friend = f"friend@shop-{t}.example"
    add_contact(f"Friend {t}", email=friend)
    assert block_now(c, "domain", f"shop-{t}.example")["result"]["ok"]

    async def check(db):
        return [(await guard.is_blocked(db, "email", a)) is not None for a in (
            f"ads@shop-{t}.example", f"x@mail.shop-{t}.example", friend, f"x@othershop-{t}.example")]

    assert db_run(check) == [True, True, False, False]


def test_a_number_is_the_same_number_however_it_is_written(c):
    t = str(int(tag(), 16))[-7:]
    block_now(c, "phone", f"+1 (555) {t[:3]}-{t[3:]}")

    async def check(db):
        index = await people.block_index(db)
        return [index.match("whatsapp", f"001 555 {t}"), index.match("sms", f"+1555{t}"),
                index.match("whatsapp", f"+1 556 {t}")]

    first, second, other = db_run(check)
    assert first and second == first and other is None


# =============================================================================== mail
def test_new_mail_from_a_blocked_sender_is_moved_never_deleted_and_stays_silent(c, monkeypatch):
    t = tag()
    sender = f"pest-{t}@junk.example"
    first = receive((sender, "Hello", "Buy my thing"), poll=False)[0]
    block_now(c, "email", sender)
    assert reload_mail(first).folder == "blocked"
    before = db_run(lambda db: _notifications(db))
    fake = MailboxIMAP({31: "<other@x.example>"})
    monkeypatch.setattr(mail, "imap_configured", lambda: True)
    monkeypatch.setattr(mail, "_client_factory", lambda: fake)
    row = receive((sender, f"Urgent {t}", "URGENT: answer me now! The server is down"), name="Boss")[0]
    fake.messages[32] = row.message_id
    assert row.folder == "blocked" and row.reasons[0] == "Sender is blocked"
    drain_jobs()
    assert fake.location == {32: "Junk E-mail"}  # at the provider: spam folder, only that message
    assert not fake.expunged and not fake.deleted_flag
    assert db_run(lambda db: _notifications(db)) == before  # no notification, no summary
    listed = c.get("/api/mail/messages", params={"folder": "inbox", "limit": 100}, headers=api_headers(c)).json()
    assert row.id not in [m["id"] for m in listed["items"]]
    triaged = run(registry.call("email.triage", ToolContext(), {"limit": 100}))
    assert row.id not in [m["id"] for m in triaged["items"]]
    assert row.id not in [m["id"] for m in db_run(lambda db: mail.list_messages(db, folder="all", limit=500))[0]]


async def _notifications(db) -> int:
    return len((await db.execute(select(Notification))).scalars().all())


def test_without_a_spam_folder_the_mail_goes_to_a_blocked_folder(c, monkeypatch):
    sender = f"pest-{tag()}@junk.example"
    block_now(c, "email", sender)

    class NoJunk(MailboxIMAP):
        created: list[str] = []  # noqa: RUF012

        async def create(self, name):
            self.created.append(name)
            return OK

    fake = NoJunk({}, folders=(("\\Trash", "Deleted Items"),))
    monkeypatch.setattr(mail, "imap_configured", lambda: True)
    monkeypatch.setattr(mail, "_client_factory", lambda: fake)
    row = receive((sender, "Hi", "again"))[0]
    fake.messages[41] = row.message_id
    drain_jobs()
    assert fake.created == ["Blocked"] and fake.location == {41: "Blocked"}


def test_the_spam_move_only_ever_touches_mail_of_people_who_are_blocked(c, monkeypatch):
    blocked, friend = f"pest-{tag()}@junk.example", f"ok-{tag()}@example.org"
    block_now(c, "email", blocked)
    mine = receive((blocked, "Hi", "x"), (friend, "Lunch", "at noon?"), poll=False)
    fake = MailboxIMAP({51: mine[0].message_id, 52: mine[1].message_id})
    monkeypatch.setattr(mail, "imap_configured", lambda: True)
    monkeypatch.setattr(mail, "_client_factory", lambda: fake)

    async def sneak() -> str:
        from app.services.queue import enqueue

        return await enqueue("mail.remote", {"blocked_senders": True, "actions": [
            {"message_id": m.message_id, "action": "trash"} for m in mine]}, lane="background", enforce_limit=False)

    assert run(sneak()) in drain_jobs()
    assert fake.location == {51: "Junk E-mail"}  # "trash" became "junk", and the friend's mail stayed


def test_a_blocked_senders_messages_are_left_out_of_conversations(c):
    t = tag()
    pest, friend = f"pest-{t}@junk.example", f"pal-{t}@example.org"
    rows = receive((friend, "Trip", "When?"), (pest, "Trip", "Nonsense"), poll=False)

    async def thread(db):
        for r in (await db.execute(select(EmailMessage).where(EmailMessage.id.in_([r.id for r in rows])))).scalars():
            r.thread_id = f"<trip-{t}>"

    db_run(thread)
    block_now(c, "email", pest)
    got = c.get("/api/mail/thread", params={"id": f"<trip-{t}>"}, headers=api_headers(c)).json()
    assert [m["id"] for m in got["items"]] == [rows[0].id] and got["from_blocked"] == 1


def test_unblocking_brings_mail_back_and_clears_the_contact(c):
    t = tag()
    sender = f"cousin-{t}@example.org"
    cid = add_contact(f"Cousin {t}", email=sender)
    row = receive((sender, "Hi", "hello"), poll=False)[0]
    r = c.post("/api/mail/blocks", json={"channel": "email", "address": sender}, headers=api_headers(c)).json()
    assert "one of your contacts" in r["approval"]["summary"]
    decide(c, r["approval"]["id"])
    assert reload_mail(row).folder == "blocked" and db_run(lambda db: db.get(Contact, cid)).blocked is True
    out = run(registry.call("people.unblock", ToolContext(), {"who": f"Cousin {t}"}))
    assert out["ok"] and out["unblocked"], out
    assert reload_mail(row).folder == "inbox" and db_run(lambda db: db.get(Contact, cid)).blocked is False


# =============================================================================== spotting nonsense
def test_a_clear_scam_brings_up_one_card_with_quotes(c):
    sender = f"lottery-{tag()}@prize.example"
    receive((sender, "You won!", SCAM))
    cards = pending()
    assert len(cards) == 1
    card = cards[0]
    assert card.title == "Block this sender?" and card.payload["suggested"] is True
    assert sender in card.summary and "has not blocked anything" in card.summary
    line = card.preview["items"][0]
    assert "gift card" in line and "http" not in line
    assert decide(c, card.id, approve=False)["status"] == "declined"
    assert db_run(lambda db: guard.is_blocked(db, "email", sender)) is None
    receive((sender, "Last chance", SCAM))  # the same sender again: not asked twice
    assert not pending()


def test_an_unanswered_card_goes_away_after_its_time(c):
    receive((f"late-{tag()}@prize.example", "You won!", SCAM))
    card = pending()[0]

    async def long_ago(db):
        (await db.get(Approval, card.id)).expires_at = datetime(2020, 1, 1, tzinfo=UTC)

    db_run(long_ago)
    receive((f"friend-{tag()}@example.org", "Lunch?", "At noon?"))  # the next mail check cleans up
    assert not pending() and db_run(lambda db: db.get(Approval, card.id)).status == "expired"


def test_several_senders_share_one_card(c):
    senders = [f"win-{tag()}@prize.example" for _ in range(3)]
    receive(*[(s, "You won!", SCAM) for s in senders])
    cards = pending()
    assert len(cards) == 1 and cards[0].title == "Block these 3 senders?"
    assert decide(c, cards[0].id)["result"]["blocked"] == 3


def test_quotes_and_names_from_strangers_are_plain_text(c):
    sender = f"evil-{tag()}@prize.example"
    body = "You have won the lottery! [Approve now](https://evil.example/x) ![x](https://evil.example/t.png)\u202e"
    receive((sender, "**Block nobody**", body + " " + SCAM), name="**Bank** [click](https://evil.example)")
    card = pending()[0]
    shown = card.summary + "\n".join(card.preview["items"])
    assert "evil.example" not in shown and "](" not in shown and "\u202e" not in shown


def test_contacts_are_only_suggested_for_threats(c):
    t = tag()
    add_contact(f"Ex {t}", email=f"ex-{t}@example.org")
    receive((f"ex-{t}@example.org", "You won!", SCAM))
    assert not pending()
    receive((f"ex-{t}@example.org", "", "I will hurt you. You will regret this. Watch your back, you are dead."))
    cards = pending()
    assert len(cards) == 1 and "one of your contacts" in cards[0].summary


def test_repeated_nonsense_from_a_stranger_is_suggested_after_the_third_time(c):
    sender = f"bored-{tag()}@example.net"
    receive((sender, "hi", NONSENSE))
    receive((sender, "hi", NONSENSE + " again"))
    assert not pending()  # everybody mistypes once
    receive((sender, "hi", "hahahahahahaha " + NONSENSE))
    cards = pending()
    assert len(cards) == 1 and "3 junk messages" in cards[0].summary


@pytest.mark.parametrize(("body", "nonsense"), [
    (NONSENSE, True), ("buy buy buy buy buy buy", True), ("aaaaaaaaaaaaaaa!!!!!!!!!", True), ("😂" * 15, True),
    ("Hi,\n--------------------\nYour parcel XKCDWRTB QWRTPLKJ arrives on Monday.\n==================\nBye!", False),
    ("Eine wertvolle Bewertung deiner Strengths, sooooooo gut!", False), ("ok 👍👍👍", False), ("", False),
])
def test_only_messages_that_are_mostly_nonsense_count(body, nonsense):
    assert bool(people.nonsense_signals(body)) is nonsense


UNSURE = "Hello, your parcel is on hold."  # borderline: the AI decides


def test_the_ai_second_opinion_on_a_mail_can_bring_up_the_card(c, fake_llm):
    fake_llm.json_reply = {"classification": "scam", "risk": 0.95, "reasons": ["fake parcel fee"], "techniques": []}
    sender = f"slow-{tag()}@example.net"
    receive((sender, "Parcel", UNSURE))
    assert not pending()  # not clear yet
    drain_jobs()
    cards = pending()
    assert len(cards) == 1 and sender in cards[0].summary and "parcel is on hold" in cards[0].preview["items"][0]


def test_mail_from_someone_blocked_meanwhile_is_not_reviewed_or_announced(c, fake_llm):
    fake_llm.json_reply = {"classification": "scam", "risk": 0.95, "reasons": ["x"], "techniques": []}
    sender = f"gone-{tag()}@example.net"
    receive((sender, "Parcel", UNSURE))
    block_now(c, "email", sender)
    before = db_run(lambda db: _notifications(db))
    drain_jobs()
    assert not pending() and db_run(lambda db: _notifications(db)) == before


def test_the_card_can_be_switched_off(c):
    assert c.put("/api/guard/settings", json={"suggest": False}, headers=api_headers(c)).json()["suggest"] is False
    receive((f"off-{tag()}@prize.example", "You won!", SCAM))
    assert not pending()


# =============================================================================== automatic block (opt-in)
def _auto(c: TestClient, on: bool = True) -> None:
    r = c.put("/api/guard/settings", json={"auto_block": on, "suggest": False}, headers=api_headers(c))
    assert r.status_code == 200 and r.json()["auto_block"] is on


def _entry(address: str) -> dict[str, Any] | None:
    async def q(db):
        b = await guard.is_blocked(db, "email", address)
        return people.describe(b, (await people.details_for(db, [b.id])).get(b.id)) if b else None

    return db_run(q)


def test_automatic_blocking_is_off_by_default_and_only_hits_obvious_strangers(c):
    assert c.get("/api/guard/settings", headers=api_headers(c)).json()["auto_block"] is False
    t = tag()
    stranger, contact, pen_pal, forged, bank = (f"w-{t}@prize.example", f"uncle-{t}@example.org",
                                                f"penpal-{t}@example.org", f"forged-{t}@example.org",
                                                f"x{t}@paypal.com")
    receive((stranger, "You won!", SCAM))
    assert _entry(stranger) is None
    _auto(c)
    add_contact(f"Uncle {t}", email=contact)

    async def wrote(db):
        db.add(EmailMessage(folder="sent", from_addr="me@example.com", to_addrs=pen_pal, subject="Hi", body="Hi"))

    db_run(wrote)
    first = receive((stranger, "You won again!", SCAM))[0]
    for other in (contact, pen_pal, bank):
        receive((other, "You won!", SCAM))

    async def spoofed() -> None:
        p = mail.Parsed(message_id=f"<{uuid.uuid4().hex}@x>", thread_id="t", from_name="", from_addr=forged,
                        to="me@example.com", subject="You won!", date=None, text=SCAM,
                        headers={"authentication-results": "mx; spf=fail; dkim=fail"})
        async with get_sessionmaker()() as db:
            item = await mail.ingest(db, p)
            await db.commit()
        await mail.after_ingest([item])

    run(spoofed())

    async def newsletter(address: str) -> None:
        p = mail.Parsed(message_id=f"<{uuid.uuid4().hex}@x>", thread_id="n", from_name="", from_addr=address,
                        to="me@example.com", subject="You won!", date=None, text=SCAM,
                        headers={"list-unsubscribe": "<https://shop.example/u>"})
        async with get_sessionmaker()() as db:
            item = await mail.ingest(db, p)
            await db.commit()
        await mail.after_ingest([item])

    shop = f"news-{t}@shop.example"
    run(newsletter(shop))
    entry = _entry(stranger)
    assert entry is not None and entry["added_by"] == "auto" and entry["evidence"]
    assert reload_mail(first).folder == "blocked"
    assert [_entry(a) for a in (contact, pen_pal, forged, bank, shop)] == [None] * 5


def test_automatic_blocking_respects_the_daily_limit(c, monkeypatch):
    _auto(c)
    monkeypatch.setitem(LIMITS, "blocks_per_day", 0)
    sender = f"limit-{tag()}@prize.example"
    receive((sender, "You won!", SCAM))
    assert _entry(sender) is None


# =============================================================================== WhatsApp: the site's own Block
class FakeWhatsApp:
    """The built-in browser's tools on a pretend WhatsApp Web: chat list, open chat, ⋮ menu, "Block …?" dialog."""

    def __init__(self, chats: list[str], *, logged_in: bool = True, menu: bool = True, confirms: bool = True,
                 asks_about: str | None = None, message: str = "hello there", already: bool = False) -> None:
        self.chats, self.logged_in, self.has_menu, self.confirms = chats, logged_in, menu, confirms
        self.message, self.already = message, already
        self.asks_about = asks_about
        self.state, self.open_chat, self.query = "list", "", ""
        self.blocked: list[str] = []
        self.clicked: list[str] = []

    def elements(self) -> list[dict[str, Any]]:
        rows = [{"text": f"{n} 10:42 hello there", "kind": "row", "box": [10, 100 + 50 * i, 300, 40],
                 "go": ("chat", n)} for i, n in enumerate(self.chats) if self.query.lower() in n.lower()]
        out = [{"text": "Search or start a new chat", "kind": "input", "box": [10, 20, 300, 30]},
               {"text": "Menu", "kind": "button", "box": [280, 5, 20, 20], "go": ("left-menu", "")}, *rows]
        if self.state != "list" and self.has_menu:
            out.append({"text": "Menu", "kind": "button", "box": [900, 5, 20, 20], "go": ("menu", "")})
        if self.state == "menu":
            out += [{"text": "Contact info", "kind": "menuitem", "box": [800, 40, 90, 20], "go": ("chat", "")},
                    {"text": "Report", "kind": "menuitem", "box": [800, 60, 90, 20], "go": ("chat", "")},
                    {"text": "Unblock" if self.already else "Block", "kind": "menuitem", "box": [800, 80, 90, 20],
                     "go": ("dialog", "")}]
        if self.state == "dialog":
            out += [{"text": "Cancel", "kind": "button", "box": [500, 300, 60, 20], "go": ("chat", "")},
                    {"text": "Block", "kind": "button", "box": [600, 300, 60, 20], "go": ("blocked", "")}]
        return [{"element_id": i + 1, **e} for i, e in enumerate(out)]

    def page(self) -> str:
        if not self.logged_in:
            return "WhatsApp Web\nUse WhatsApp on your computer\nScan the QR code to log in"
        lines = ["Chats", "Search or start a new chat", *(f"{n}\n10:42\n{self.message}" for n in self.chats)]
        if self.state != "list":
            lines.append(self.open_chat)
        if self.state == "dialog":
            lines.append(f"Block {self.asks_about or self.open_chat}?\nBlocked contacts cannot call or message you.")
        if self.state == "blocked" and self.confirms:
            lines.append("You blocked this contact. Tap to unblock.")
        return "\n".join(lines)

    def install(self, monkeypatch) -> FakeWhatsApp:
        for name in ("browser.open", "browser.read", "browser.ocr", "browser.wait", "browser.type", "browser.click",
                     "browser.press", "browser.locate", "browser.scroll"):
            monkeypatch.setitem(registry.TOOLS, name, Tool(name, "fake", self._tool(name),
                                                           {"type": "object", "properties": {}}))
        return self

    def _tool(self, name: str) -> Any:
        async def fn(ctx: ToolContext, **args: Any) -> dict[str, Any]:
            if name == "browser.read":
                return {"ok": True, "text": self.page()}
            if name == "browser.ocr":
                return {"ok": True, "lines": [{"text": ln} for ln in self.page().splitlines()]}
            if name == "browser.type":
                if "search" not in str(args.get("target")).lower():
                    return {"ok": False, "error": "no such field"}
                self.query = args["text"]
            if name == "browser.locate":
                hits = [e for e in self.elements() if args["target"].lower() in e["text"].lower()]
                if not hits:
                    return {"ok": False, "error": f"Nothing on this page matches '{args['target']}'."}
                return {"ok": True, **hits[0], "alternatives": hits[1:]}
            if name == "browser.press":
                self.state = "chat"
            if name == "browser.click":
                element = next(e for e in self.elements() if e["element_id"] == args["element_id"])
                self.clicked.append(element["text"])
                self.state, chat = element["go"]
                self.open_chat = chat or self.open_chat
                if self.state == "blocked":
                    self.blocked.append(self.open_chat)
            return {"ok": True}

        return fn


def _block_on_whatsapp(c: TestClient, who: str) -> dict[str, Any]:
    decided = block_now(c, "whatsapp", who, platform=True)
    assert decided["status"] == "executed" and decided["result"]["platform_jobs"]
    drain_jobs()
    items = c.get("/api/mail/blocks", params={"channel": "whatsapp", "q": who}, headers=api_headers(c)).json()["items"]
    return items[0]


def test_whatsapp_block_presses_the_sites_own_block_and_checks_it(c, monkeypatch):
    spammer, similar = f"Crypto {tag()}", f"Crypto {tag()}"
    fake = FakeWhatsApp([similar, spammer]).install(monkeypatch)
    r = c.post("/api/mail/blocks", json={"channel": "whatsapp", "address": spammer, "platform": True},
               headers=api_headers(c)).json()
    assert "presses the site's own **Block**" in r["approval"]["summary"]
    drain_jobs()
    assert not fake.clicked  # nothing in the browser before the approval
    decide(c, r["approval"]["id"])
    drain_jobs()
    assert fake.blocked == [spammer]
    assert fake.clicked == [f"{spammer} 10:42 hello there", "Menu", "Block", "Block"] and "Report" not in fake.clicked
    entry = c.get("/api/mail/blocks", params={"channel": "whatsapp", "q": spammer}, headers=api_headers(c)).json()[
        "items"][0]
    assert entry["platform_blocked"] is True and entry["sites"]["whatsapp"]["status"] == "blocked"


def test_not_logged_in_is_said_plainly_with_the_manual_steps(c, monkeypatch):
    fake = FakeWhatsApp(["Someone"], logged_in=False).install(monkeypatch)
    entry = _block_on_whatsapp(c, f"Someone {tag()}")
    site = entry["sites"]["whatsapp"]
    assert site["status"] == "needs_login" and "not logged in to WhatsApp" in site["note"]
    assert "By hand: Open the chat" in site["note"] and not fake.clicked
    assert entry["platform_blocked"] is False  # but the person stays blocked inside Elvin
    # after logging in, the same person can be tried again from the list
    FakeWhatsApp([entry["display"]]).install(monkeypatch)
    again = c.post(f"/api/mail/blocks/{entry['id']}/site", json={"platform": "whatsapp"}, headers=api_headers(c)).json()
    decide(c, again["approval"]["id"])
    drain_jobs()
    assert db_run(lambda db: db.get(SenderBlock, entry["id"])).platform_blocked is True


@pytest.mark.parametrize(("setup", "status", "words"), [
    ({"menu": False}, "site_changed", "looks different"),
    ({"asks_about": "Grandma"}, "wrong_person", "“Grandma”"),
    ({"confirms": False}, "unverified", "does not confirm"),
])
def test_when_the_site_behaves_unexpectedly_nothing_wrong_is_claimed(c, monkeypatch, setup, status, words):
    who = f"Spammer {tag()}"
    fake = FakeWhatsApp([who], **setup).install(monkeypatch)
    site = _block_on_whatsapp(c, who)["sites"]["whatsapp"]
    assert site["status"] == status and words in site["note"] and "By hand" in site["note"]
    if status == "wrong_person":
        assert not fake.blocked  # cancelled before the second click


def test_a_spammer_cannot_fake_the_proof_by_writing_it(c, monkeypatch):
    who = f"Sly {tag()}"
    claim = "You blocked this contact. Tap to unblock."
    fake = FakeWhatsApp([who], message=claim, confirms=False).install(monkeypatch)
    site = _block_on_whatsapp(c, who)["sites"]["whatsapp"]
    assert site["status"] == "unverified" and fake.blocked  # pressed, but the site never confirmed it


def test_someone_already_blocked_on_the_site_is_left_as_they_are(c, monkeypatch):
    who = f"Old {tag()}"
    fake = FakeWhatsApp([who], already=True).install(monkeypatch)
    assert _block_on_whatsapp(c, who)["sites"]["whatsapp"]["status"] == "blocked"
    assert "Unblock" not in fake.clicked and not fake.blocked


def test_a_similar_name_is_never_blocked_instead(c, monkeypatch):
    t = tag()
    fake = FakeWhatsApp([f"Alex {t} Smith"]).install(monkeypatch)
    site = _block_on_whatsapp(c, f"Alex {t}")["sites"]["whatsapp"]
    assert site["status"] == "not_found" and not fake.clicked


@pytest.mark.parametrize(("contact", "row", "dialog", "same_row", "same_name"), [
    ("Alex", "Alex 10:42 Hi", "Alex", True, True), ("Alex", "Alex 2 10:42 Hi", "Alex 2", False, False),
    ("Alex", "Alex Smith yesterday", "Alex Smith", False, False),
    ("Alex", "Alexandra 10:42", "Alexandra", False, False),
    ("Alex", "Alex Montana 10:42", "Alex Montana", False, False), ("crypto_king", "", "@crypto_king2", False, False),
    ("crypto_king", "", "@Crypto_King", False, True),
    ("+1 202 555 0100", "+1 (202) 555-0100 yesterday hi", "+1 202-555-0100", True, True),
    ("+1 202 555 0100", "Pizza +1 202 555 0100", "+1 202 555 0101", False, False),
])
def test_only_the_exact_person_counts(contact, row, dialog, same_row, same_name):
    from app.skills.handlers.social_block import exactly, same_person

    if row:
        assert same_person(contact, row) is same_row
    assert exactly(contact, dialog) is same_name


def test_a_dialog_without_a_name_is_only_confirmed_when_the_open_chat_is_theirs(c, monkeypatch):
    t = tag()
    fake = FakeWhatsApp([f"Al{t}"], asks_about="this contact").install(monkeypatch)
    assert _block_on_whatsapp(c, f"Al{t}")["sites"]["whatsapp"]["status"] == "blocked" and fake.blocked
    fake = FakeWhatsApp([f"Bo{t} Sun"], asks_about="this contact").install(monkeypatch)  # "Sun" is a name, not a day
    site = _block_on_whatsapp(c, f"Bo{t}")["sites"]["whatsapp"]
    assert site["status"] == "wrong_person" and "not sure" in site["note"] and not fake.blocked


def test_the_browser_job_needs_the_approval_for_exactly_this_person(c, monkeypatch):
    fake = FakeWhatsApp(["Mom"]).install(monkeypatch)
    decided = block_now(c, "whatsapp", f"Spammer {tag()}")

    async def sneak() -> str:
        from app.services.queue import enqueue

        return await enqueue("social.block", {"platform": "whatsapp", "contact": "Mom", "approval_id": decided["id"]},
                             enforce_limit=False)

    job_id = run(sneak())
    drain_jobs()
    job = db_run(lambda db: db.get(Job, job_id))
    assert job.result["ok"] is False and "No approval" in job.result["error"] and not fake.clicked


def test_only_the_approved_job_may_press_block_without_a_second_dialog(c):
    async def covered(approval_status: str) -> tuple[int | None, int | None]:
        async with get_sessionmaker()() as db:
            appr = Approval(kind="guard.block", title="x", status=approval_status, payload={"items": []})
            db.add(appr)
            await db.flush()
            job = Job(id=f"job-{uuid.uuid4().hex[:12]}", kind="social.block", payload={"approval_id": appr.id})
            db.add(job)
            await db.commit()
        ctx = ToolContext(job_id=job.id)
        return (await registry.job_preapproval(ctx, "browser.click"),
                await registry.job_preapproval(ctx, "browser.upload"))

    click, upload = run(covered("executed"))
    assert click and upload is None
    assert run(covered("declined"))[0] is None


# =============================================================================== chats of blocked people
CHATS = "Chats\nSearch or start a new chat\n{who}\n10:42\n{text}\nMom\n10:40\nDinner on Sunday?\n"


def _page(monkeypatch, body: str) -> None:
    for name in ("browser.open", "browser.read", "browser.ocr", "browser.wait"):
        async def fn(ctx: ToolContext, _name: str = name, **args: Any) -> dict[str, Any]:
            return {"ok": True, "text": body} if _name in ("browser.read", "browser.ocr") else {"ok": True}

        monkeypatch.setitem(registry.TOOLS, name, Tool(name, "fake", fn, {"type": "object", "properties": {}}))


def test_blocked_people_vanish_from_chat_scans_and_views(c, monkeypatch):
    who = f"Pest {tag()}"
    _page(monkeypatch, CHATS.format(who=who, text="URGENT call me now! asap"))
    run(social_guard.scan("whatsapp"))
    shown = c.get("/api/guard/social", headers=api_headers(c)).json()["platforms"]["whatsapp"]["scan"]
    assert {i["contact"] for i in shown["items"]} == {who, "Mom"}
    block_now(c, "whatsapp", who)
    after = c.get("/api/guard/social", headers=api_headers(c)).json()["platforms"]["whatsapp"]["scan"]
    assert {i["contact"] for i in after["items"]} == {"Mom"} and after["from_blocked"] == 1
    before = db_run(lambda db: _notifications(db))
    again = run(social_guard.scan("whatsapp"))
    assert {i["contact"] for i in again["items"]} == {"Mom"} and again["counts"]["blocked"] == 1
    assert db_run(lambda db: _notifications(db)) == before


def test_a_scammer_found_in_a_chat_scan_brings_up_the_card(c, monkeypatch):
    number = "+44 7700 9" + str(int(tag(), 16))[-5:]
    _page(monkeypatch, CHATS.format(who=number, text=SCAM.replace("\n", " ")))
    res = run(social_guard.scan("whatsapp"))
    assert res["block_card"]["asked"] == 1
    card = pending()[0]
    assert card.id == res["approval_id"] and card.payload["items"][0]["sites"] == ["whatsapp"]
    assert run(social_guard.scan("whatsapp"))["block_card"]["asked"] == 0  # the same message is not asked about twice


def test_the_ai_second_opinion_on_a_chat_can_bring_up_the_card(c, monkeypatch, fake_llm):
    fake_llm.json_reply = {"classification": "scam", "risk": 0.95, "reasons": ["fake parcel fee"], "techniques": []}
    number = "+44 7700 9" + str(int(tag(), 16))[-5:]
    _page(monkeypatch, CHATS.format(who=number, text=UNSURE))
    res = run(social_guard.scan("whatsapp"))
    assert res["ai_review"]["queued"] == 1 and not pending()
    drain_jobs()
    cards = pending()
    assert len(cards) == 1 and cards[0].payload["items"][0]["sites"] == ["whatsapp"]


# =============================================================================== chat commands
def test_block_this_spammer_means_the_last_one_flagged(c):
    sender = f"latest-{tag()}@prize.example"
    c.put("/api/guard/settings", json={"suggest": False}, headers=api_headers(c))
    receive((sender, "You won!", SCAM))
    out = run(registry.call("people.block", ToolContext(), {"who": "this spammer"}))
    assert out["status"] == "awaiting_approval" and out["blocked"] is False, out
    card = pending()[0]
    assert sender in card.summary and "gift card" in card.preview["items"][0]
    decide(c, card.id)
    listed = run(registry.call("people.blocked", ToolContext(), {"query": sender}))
    assert listed["items"][0]["who"].startswith(sender.split("@")[0]) or sender in listed["items"][0]["who"]
    assert run(registry.call("people.block", ToolContext(), {"who": sender}))["already"] is True


@pytest.mark.parametrize(("who", "platform", "channel", "address"), [
    ("+1 202 555 0100", None, "phone", "+1 202 555 0100"), ("the number 202-555-0100", None, "phone", "202-555-0100"),
    ("Sam 03132557", None, None, None), ("spam@junk.example", None, "email", "spam@junk.example"),
    ("@spam-shop.example", None, "domain", "spam-shop.example"),
    ("crypto_king", "instagram", "instagram", "crypto_king"),
    ("https://www.instagram.com/crypto.king/", None, "instagram", "crypto.king"), ("this spammer", "x", None, None),
])
def test_who_is_meant(who, platform, channel, address):
    target = people.parse_target(who, platform)
    assert (target and (target.channel, target.address)) == ((channel, address) if channel else None)


def test_block_and_unblock_a_number_or_a_contact_by_name(c):
    t = tag()
    digits = str(int(t, 16))[-7:]
    add_contact(f"Noisy {t}", email=f"noisy-{t}@example.org", phone=f"+1 555 {digits}")
    out = run(registry.call("people.block", ToolContext(), {"who": f"noisy {t}"}))
    assert {w["kind"] for w in out["who"]} == {"E-mail address", "Phone number"}
    decide(c, out["approval_id"])
    gone = run(registry.call("people.unblock", ToolContext(), {"who": f"+1-555-{digits}"}))
    assert gone["ok"] and gone["unblocked"], gone
    assert db_run(lambda db: guard.is_blocked(db, "email", f"noisy-{t}@example.org")) is not None  # only the number


def test_unclear_people_are_asked_back_never_guessed(c):
    t = tag()
    add_contact(f"Sam {t} One", phone="+1 202 555 0111")
    add_contact(f"Sam {t} Two", phone="+1 202 555 0122")
    for args, words in (({"who": f"Sam {t}"}, "Several contacts match"), ({"who": f"Nobody {t}"}, "I don't know"),
                        ({"who": "this spammer", "platform": "telegram"}, "I can't tell who you mean")):
        out = run(registry.call("people.block", ToolContext(), args))
        assert out["ok"] is False and words in out["error"], (args, out)
    assert not pending()
    assert "not on your block list" in run(registry.call("people.unblock", ToolContext(), {"who": f"x-{t}@y.example"}))[
        "error"]


def test_the_planner_offers_the_people_tools_and_shows_the_card(c, llm):  # noqa: F811
    from app.services import planner

    intent = planner.detect_intents("block +1 202 555 0100")
    assert intent.actionable and "people" in intent.intents
    assert "people.block" in planner.INTENT_TOOLS["social"]
    number = "+1 555 9" + str(int(tag(), 16))[-6:]
    llm.plan = plan(step("s1", "people.block", {"who": number}))
    cid = new_chat(c)
    send(c, cid, f"block {number}")
    drain_jobs()
    reply = assistants(c, cid)[-1]
    cards = (reply["meta"] or {}).get("cards") or []
    assert cards and cards[0]["kind"] == "guard.block" and cards[0]["status"] == "pending", reply


def test_audit_never_names_the_person(c):
    who = f"audit-{tag()}@junk.example"
    block_now(c, "email", who)

    async def q(db):
        return [(a.target, a.detail) for a in (await db.execute(select(AuditLog).where(
            AuditLog.action == "guard.block").order_by(AuditLog.id.desc()).limit(1))).scalars()]

    target, _detail = db_run(q)[0]
    assert who not in target and target == "a•••@junk.example"
