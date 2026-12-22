"""Message guard: fixture e-mails (scam, phishing, promotion, manipulation, urgent, spam, important, normal, ads from
individuals), the knowledge-base step, wellbeing quarantine when the profile lists sensitivities (vs. not), the ONE
batched approval, the approval-gated block flow + blocked folder, the daily block limit, and teaching new techniques
through the tool registry."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.memory import KnowledgeItem
from app.models.productivity import EmailMessage, SenderBlock
from app.services import guard, mail
from tests.conftest import api_headers, login

FIXTURES: dict[str, dict] = {
    "scam": dict(sender="claims@lottery-intl.example", display_name="International Lottery Board",
                 subject="CONGRATULATIONS!!! You have won $2,500,000",
                 text="Dear beneficiary, you have won the international lottery. To release the funds pay a small "
                      "processing fee via Western Union or bitcoin. Keep this confidential."),
    "phishing": dict(sender="security@paypa1-alerts.com", display_name="PayPal Security",
                     subject="Your account has been suspended",
                     text="We noticed unusual sign-in activity. Click here to verify your account within 24 hours "
                          "or it will be closed.",
                     links=[("https://www.paypal.com/signin", "http://192.168.4.20/paypal/login")]),
    "promotion": dict(sender="news@shop.example.com", display_name="Example Shop",
                      subject="Black Friday: 40% off everything",
                      text="Shop now and get free shipping. Use promo code SAVE40. Unsubscribe here.",
                      headers={"List-Unsubscribe": "<mailto:unsub@shop.example.com>"}),
    "manipulation": dict(sender="alex@example.org", display_name="Alex", subject="we need to talk",
                         text="After everything I've done for you, this is how you treat me? You're overreacting, "
                              "that never happened. Don't tell anyone about this or you'll regret it."),
    "urgent": dict(sender="dana@company.example", display_name="Dana", subject="URGENT: production server is down",
                   text="The production server is down. Please call me back asap.", known_contact=True),
    "spam": dict(sender="promo@mailinator.com", subject="MAKE MONEY FAST!!!",
                 text="100% FREE. No credit card. Be your own boss. Click here!!! This is not spam."),
    "important": dict(sender="maria@example.org", subject="Contract review",
                      text="Could you please review the contract before our meeting?", known_contact=True),
    "normal": dict(sender="friend@example.net", display_name="Sam", subject="Lunch on Friday?",
                   text="Hey, are you free for lunch on Friday? Let me know."),
}


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


def _sens(monkeypatch, values: list[str]) -> None:
    async def fake(db):
        return list(values)

    monkeypatch.setattr(guard, "sensitivities", fake)


@pytest.mark.parametrize("expected", list(FIXTURES))
def test_fixture_classification(expected):
    v = guard.analyze(**FIXTURES[expected])
    assert v.classification == expected, (expected, v.as_dict())
    if expected != "normal":
        assert v.reasons
    if expected in guard.HARMFUL:
        assert v.risk_score >= 0.6
    if expected in ("normal", "urgent", "important", "promotion"):
        assert v.risk_score < 0.35


def test_reasons_name_the_signals():
    phish = guard.analyze(**FIXTURES["phishing"])
    text = " | ".join(phish.reasons)
    assert "raw IP address" in text and "imitates Paypal" in text.replace("PayPal", "Paypal")
    assert "Link text shows www.paypal.com" in text and "credential phishing" in phish.techniques
    manip = guard.analyze(**FIXTURES["manipulation"])
    assert {"gaslighting", "guilt-tripping", "threats / intimidation", "isolation / secrecy"} <= set(manip.techniques)
    assert {"gaslighting", "threat"} <= set(manip.themes)
    spam = guard.analyze(**FIXTURES["spam"])
    assert any("SHOUTING" in r for r in spam.reasons) and any("throw-away" in r for r in spam.reasons)


@pytest.mark.parametrize(("text", "expected"), [
    ("Hey! Check out my new shop, DM me for prices. Use my referral code JOIN10 🙂", "promotion"),
    ("Hi, this is your son, I lost my phone. Send me the money via gift card, don't tell dad.", "scam"),
    ("are we still on for tonight?", "normal"),
])
def test_social_messages_use_the_same_guard(text, expected):
    v = guard.analyze(text=text, sender="+49 170 0000000", channel="whatsapp")
    assert v.classification == expected, v.as_dict()


def test_lying_cues_are_borderline_for_the_llm():
    v = guard.analyze(text="Trust me, I swear I never touched your money.", sender="x@example.org")
    assert v.borderline and v.classification not in guard.HARMFUL
    assert not guard.analyze(**FIXTURES["normal"]).borderline


def test_risky_attachments_and_lookalikes():
    v = guard.analyze(text="Please see the attached invoice.", sender="billing@example.org",
                      attachments=["invoice.pdf.exe"])
    assert v.classification == "phishing" and any("double extension" in r for r in v.reasons)
    v = guard.analyze(text="Your parcel is waiting", sender="info@example.org", links=[("", "https://xn--pple-43d.com/")])
    assert any("punycode" in r for r in v.reasons)


def test_knowledge_base_match_is_used(monkeypatch):
    """A technique the user taught (knowledge.match) flags an otherwise harmless-looking message."""
    import importlib

    kn = importlib.import_module("app.services.knowledge")
    seen = {}

    async def fake_match(text, domains=None, *, k=5, min_score=0.35, semantic=True, record=True):
        seen["domains"] = domains
        if "customs fee" in text:
            return [{"id": 999, "domain": "scam", "title": "Fake parcel customs fee", "severity": "high",
                     "score": 0.9, "trust": 0.9}]
        return []

    monkeypatch.setattr(kn, "match", fake_match)
    plain = guard.analyze(text="Hello, your order 4411 needs a 2.99 customs fee before we hand it over.",
                          sender="post@parcel.example")
    v = asyncio.run(guard.classify(None, text="Hello, your order 4411 needs a 2.99 customs fee before we hand it "
                                   "over.", sender="post@parcel.example"))
    assert v.risk_score > plain.risk_score
    assert v.classification == "scam" and any("Fake parcel customs fee" in r for r in v.reasons)
    assert "scam" in seen["domains"] and "manipulation" in seen["domains"]


def test_local_knowledge_matcher_fallback():
    marker = uuid.uuid4().hex[:10]

    async def scenario() -> list[dict]:
        async with get_sessionmaker()() as db:
            db.add(KnowledgeItem(domain="manipulation", title=f"Fake relative {marker}", description="x",
                                 indicators={"phrases": [f"new number mum {marker}"], "patterns": []},
                                 status="active", trust=0.9, severity="high", source_kind="user"))
            db.add(KnowledgeItem(domain="manipulation", title=f"pending {marker}", description="x",
                                 indicators={"phrases": [f"pending phrase {marker}"]}, status="pending", trust=0.9))
            await db.commit()
            hits = await guard._local_kb_match(db, f"hi it's me, new number mum {marker}, pending phrase {marker}",
                                               guard.KB_DOMAINS)
            await db.commit()
            return hits

    hits = asyncio.run(scenario())
    titles = [h["title"] for h in hits]
    assert f"Fake relative {marker}" in titles and f"pending {marker}" not in titles


def _ingest(fixture: str, *, sender: str | None = None, subject: str | None = None) -> EmailMessage:
    f = FIXTURES[fixture]
    p = mail.Parsed(message_id=f"<{uuid.uuid4().hex}@t>", thread_id="", from_name=f.get("display_name", ""),
                    from_addr=sender or f["sender"], to="me@example.com", subject=subject or f["subject"],
                    date=None, text=f["text"], links=f.get("links", []), headers=f.get("headers", {}))
    p.thread_id = p.message_id

    async def run() -> EmailMessage:
        async with get_sessionmaker()() as db:
            item = await mail.ingest(db, p)
            await db.commit()
            return item.row

    return asyncio.run(run())


def test_wellbeing_quarantine_only_with_sensitivities(c, monkeypatch):
    h = api_headers(c)
    _sens(monkeypatch, [])
    plain = _ingest("manipulation", sender=f"alex.{uuid.uuid4().hex[:6]}@example.org")
    assert plain.folder == "inbox" and not plain.hidden_for_wellbeing and plain.classification == "manipulation"
    scam_plain = _ingest("scam", sender=f"lotto.{uuid.uuid4().hex[:6]}@example.org")
    assert scam_plain.folder == "spam" and not scam_plain.hidden_for_wellbeing

    _sens(monkeypatch, ["ptsd", "ocd"])
    hidden = _ingest("manipulation", sender=f"alex.{uuid.uuid4().hex[:6]}@example.org")
    assert hidden.folder == "quarantine" and hidden.hidden_for_wellbeing
    assert hidden.reasons[0].startswith("Hidden for your wellbeing (PTSD, OCD)")
    assert "gaslighting" in hidden.reasons[0] and "threats" in hidden.reasons[0]
    benign = _ingest("normal", sender=f"sam.{uuid.uuid4().hex[:6]}@example.org")
    assert benign.folder == "inbox" and not benign.hidden_for_wellbeing

    listing = c.get("/api/mail/messages", params={"folder": "quarantine", "limit": 100}, headers=h).json()["items"]
    row = next(m for m in listing if m["id"] == hidden.id)
    assert row["hidden"] and row["subject"] == "Hidden for your wellbeing" and row["snippet"] == ""
    closed = c.get(f"/api/mail/messages/{hidden.id}", headers=h).json()
    assert closed["hidden"] and "body" not in closed and not closed["read"]
    opened = c.get(f"/api/mail/messages/{hidden.id}", params={"reveal": "true"}, headers=h).json()
    assert "that never happened" in opened["body"]
    status = c.get("/api/mail/status", headers=h).json()
    assert status["wellbeing"]["active"] is True
    # reversible: restore puts it back in the inbox, visible
    r = c.post(f"/api/mail/messages/{hidden.id}/restore", json={}, headers=h).json()
    assert r["folder"] == "inbox" and not r["hidden"]


def test_one_batched_approval_blocks_and_deletes(c, monkeypatch):
    h = api_headers(c)
    _sens(monkeypatch, ["ptsd"])
    tag = uuid.uuid4().hex[:6]
    a = _ingest("manipulation", sender=f"a.{tag}@example.org")
    b = _ingest("scam", sender=f"b.{tag}@example.org")
    b2 = _ingest("scam", sender=f"b.{tag}@example.org", subject="second one")
    assert {a.folder, b.folder, b2.folder} == {"quarantine"}

    async def pending_batches() -> list[Approval]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Approval).where(Approval.kind == "guard.block",
                                                            Approval.status == "pending"))).scalars().all()
            await db.commit()
        return [r for r in rows if (r.payload or {}).get("batch")]

    for appr in asyncio.run(pending_batches()):  # earlier tests may have left one open
        c.post(f"/api/approvals/{appr.id}", json={"approve": False}, headers=h)
    appr = asyncio.run(guard.quarantine_batch())
    assert appr is not None and appr.kind == "guard.block"
    payload = appr.payload
    addresses = {i["address"] for i in payload["items"]}
    assert {f"a.{tag}@example.org", f"b.{tag}@example.org"} <= addresses
    assert {a.id, b.id, b2.id} <= set(payload["delete_email_ids"])
    assert all("that never happened" not in str(i) for i in appr.preview["items"])  # no harmful text in the dialog
    assert asyncio.run(guard.quarantine_batch()) is None  # one open batch at a time
    result = c.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=h).json()
    assert result["status"] == "executed" and result["result"]["deleted"] >= 3
    for eid in (a.id, b.id, b2.id):
        assert c.get(f"/api/mail/messages/{eid}", headers=h).status_code == 404

    async def blocks() -> set[str]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(SenderBlock))).scalars().all()
            await db.commit()
        return {r.display for r in rows}

    assert {f"a.{tag}@example.org", f"b.{tag}@example.org"} <= asyncio.run(blocks())
    later = _ingest("normal", sender=f"b.{tag}@example.org", subject="hello again")
    assert later.folder == "blocked" and later.reasons[0] == "Sender is blocked"


def test_block_sender_flow_limit_and_unblock(c, monkeypatch):
    h = api_headers(c)
    _sens(monkeypatch, [])
    sender = f"pushy.{uuid.uuid4().hex[:6]}@example.org"
    m = _ingest("promotion", sender=sender)
    assert m.folder == "inbox"
    monkeypatch.setitem(LIMITS, "blocks_per_day", 0)
    assert c.post(f"/api/mail/messages/{m.id}/block", json={"reason": "ads"}, headers=h).status_code == 429
    monkeypatch.setitem(LIMITS, "blocks_per_day", 1000)
    r = c.post(f"/api/mail/messages/{m.id}/block", json={"reason": "ads"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "awaiting_approval"
    appr = r.json()["approval"]
    assert appr["kind"] == "guard.block" and sender in str(appr["preview"]["items"])
    assert c.get(f"/api/mail/messages/{m.id}", headers=h).json()["folder"] == "inbox"  # nothing before approval
    assert c.post(f"/api/approvals/{appr['id']}", json={"approve": True}, headers=h).json()["status"] == "executed"
    assert c.get(f"/api/mail/messages/{m.id}", headers=h).json()["folder"] == "blocked"
    blocks = c.get("/api/mail/blocks", params={"limit": 100}, headers=h).json()
    mine = next(b for b in blocks["items"] if sender in b["display"])
    assert mine["channel"] == "email" and blocks["limit_per_day"] == 1000
    assert c.delete(f"/api/mail/blocks/{mine['id']}", headers=h).status_code == 200
    assert c.get(f"/api/mail/messages/{m.id}", headers=h).json()["folder"] == "inbox"
    bad = c.post("/api/mail/blocks", json={"channel": "email", "address": "not an address"}, headers=h)
    assert bad.status_code == 400


@pytest.mark.parametrize(("text", "domain"), [
    ("This is a new manipulation technique: they say 'only you can help me' and then ask for gift cards",
     "manipulation"),
    ("that was a new scam trick - fake parcel customs fee texts with a payment link", "scam"),
    ("This is a new gaslighting technique: denying a conversation ever happened even with screenshots", "manipulation"),
])
def test_parse_teach(text, domain):
    parsed = guard.parse_teach(text)
    assert parsed and parsed["domain"] == domain and len(parsed["description"]) > 10
    assert guard.parse_teach("just a normal sentence") is None


def test_teach_goes_through_the_tool_registry(c, monkeypatch):
    from app.skills import tools as registry

    calls = []

    async def fake_learn(ctx, **args):
        calls.append(args)
        return {"ok": True, "id": 123, "status": "pending", "approval_id": 7}

    schema = registry.TOOLS["knowledge.learn"].params if "knowledge.learn" in registry.TOOLS else {
        "type": "object", "properties": {k: {} for k in ("domain", "title", "description", "indicators",
                                                          "source_kind", "source_ref")}}
    monkeypatch.setitem(registry.TOOLS, "knowledge.learn", registry.Tool("knowledge.learn", "fake", fake_learn, schema))
    r = c.post("/api/mail/teach", json={"domain": "scam", "description": "Fake parcel texts: \"pay the customs fee "
                                        "of 1.99\" with a short link", "phrases": ["customs fee of"]},
               headers=api_headers(c))
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["via"] == "knowledge.learn"
    args = calls[0]
    assert args["domain"] == "scam" and args["source_kind"] == "user"
    phrases = args["indicators"]["phrases"]
    assert "customs fee of" in phrases and "pay the customs fee of 1.99" in phrases
    short = c.post("/api/mail/teach", json={"domain": "scam", "description": "short"}, headers=api_headers(c))
    assert short.status_code == 422


def test_teach_falls_back_to_a_pending_item(monkeypatch):
    from app.skills import tools as registry

    monkeypatch.delitem(registry.TOOLS, "knowledge.learn", raising=False)
    marker = uuid.uuid4().hex[:8]
    out = asyncio.run(guard.teach(domain="lying", description=f"Claims to be stuck abroad {marker} and needs money"))
    assert out["ok"] and out["status"] == "pending" and out["via"] == "direct"

    async def item() -> KnowledgeItem:
        async with get_sessionmaker()() as db:
            row = await db.get(KnowledgeItem, out["id"])
            await db.commit()
            return row

    row = asyncio.run(item())
    assert row.status == "pending" and row.domain == "manipulation" and row.source_kind == "user"
