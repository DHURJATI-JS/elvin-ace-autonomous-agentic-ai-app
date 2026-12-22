"""scam.check: rules, link analysis, knowledge-base matches (phrases + match counters), LLM verdict + pending
learning, LLM outage fallback, the Scams-tab job and the spam / duplicate guard."""

from __future__ import annotations

import asyncio
import uuid

from tests.conftest import api_headers, drain_jobs


def test_rules_flag_classic_scam_without_llm(client):
    from app.services.insights.scam import check_text

    text = (
        "URGENT: your bank account will be suspended within 24 hours. Verify your password and pay the release "
        "fee with Google Play gift cards at http://paypa1-secure.top/login"
    )
    res = asyncio.run(check_text(text, use_llm=False))
    keys = {h["key"] for h in res["rule_hits"]}
    assert {"urgency", "account_threat", "credentials", "odd_payment", "lookalike", "risky_tld"} <= keys
    assert res["verdict"] == "scam" and res["score"] >= 70 and res["llm"] is None
    assert res["advice"].startswith("Do not reply")


def test_benign_message_is_safe(client):
    from app.services.insights.scam import check_text

    res = asyncio.run(check_text("Hi! Lunch at 1pm tomorrow at the usual place? Bring the slides.", use_llm=False))
    assert res["verdict"] == "safe" and res["score"] < 40 and not res["rule_hits"]


def test_link_analysis():
    from app.services.insights.scam import link_hits

    keys = {
        h["key"]
        for h in link_hits(
            "see bit.ly/abc and http://192.168.4.20/pay and https://xn--pypal-4ve.com "
            "and https://secure-paypal.verify-login.com/x and https://www.paypal.com/"
        )
    }
    assert {"short_link", "ip_link", "punycode", "brand_in_subdomain"} <= keys
    assert not link_hits("https://www.paypal.com/myaccount and https://gov.uk/tax")


def _add_knowledge(phrase: str, *, status: str = "active", trust: float = 0.8) -> int:
    from app.db.session import get_sessionmaker
    from app.models.memory import KnowledgeItem

    async def run():
        async with get_sessionmaker()() as db:
            k = KnowledgeItem(
                domain="scam",
                title=f"Known trick {phrase[:20]}",
                description="A known trick.",
                indicators={"phrases": [phrase], "patterns": [r"parcel\s+#\d{6}"]},
                source_kind="trusted_feed",
                trust=trust,
                status=status,
                severity="high",
            )
            db.add(k)
            await db.commit()
            return k.id

    return asyncio.run(run())


def test_knowledge_base_matches_and_counts(client):
    from app.db.session import get_sessionmaker
    from app.models.memory import KnowledgeItem
    from app.services.insights.scam import check_text

    tag = uuid.uuid4().hex[:6]
    phrase = f"your locker {tag} is reserved"
    kid = _add_knowledge(phrase)
    pending = _add_knowledge(f"ignored pending {tag}", status="pending")
    res = asyncio.run(check_text(f"Hello, {phrase.upper()} - reply YES", use_llm=False))
    match = next(m for m in res["knowledge_matches"] if m["id"] == kid)
    assert match["how"] == "phrase" and res["knowledge_score"] >= 70 and res["verdict"] == "scam"
    assert all(m["id"] != pending for m in res["knowledge_matches"])  # only active knowledge is used
    pat = asyncio.run(check_text("Track parcel #123456 now", use_llm=False))
    assert any(m["id"] == kid for m in pat["knowledge_matches"])  # regex indicator

    async def counter():
        async with get_sessionmaker()() as db:
            return (await db.get(KnowledgeItem, kid)).times_matched

    assert asyncio.run(counter()) == 2


def test_llm_verdict_and_pending_learning(client, fake_llm, monkeypatch):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.memory import KnowledgeItem
    from app.services.insights import scam
    from app.services.insights.scam import check_text

    tag = uuid.uuid4().hex[:6]
    title = f"Quokka sanctuary sponsorship hoax {tag}"
    fake_llm.json_reply = {
        "verdict": "scam",
        "confidence": 0.93,
        "reasons": ["Asks to sponsor an animal through an unknown wallet"],
        "techniques": [title],
        "advice": "Ignore it.",
        "done": True,
    }
    text = f"Sponsor quokka #{tag} today via our wallet and get a plush toy."
    # 1) the message matches a known technique -> verdict only, nothing new to learn
    known = [{"id": 1, "title": "Known", "trust": 0.8, "severity": "high", "how": "phrase", "evidence": ["x"]}]

    async def matches_known(db, text, k=5):
        return known

    monkeypatch.setattr(scam, "knowledge_matches", matches_known)
    res = asyncio.run(check_text(text, user_id=1))
    assert res["llm"]["verdict"] == "scam" and res["verdict"] == "scam" and res["advice"] == "Ignore it."
    assert res["learned_pending"] is None
    assert "MESSAGE (data)" in fake_llm.calls[-1][1]["content"]  # the text is fenced as data

    # 2) nothing known matches -> the AI-identified technique is stored as PENDING (the user confirms it)
    async def no_matches(db, text, k=5):
        return []

    monkeypatch.setattr(scam, "knowledge_matches", no_matches)
    res = asyncio.run(check_text(text, user_id=1))
    assert "Asks to sponsor an animal through an unknown wallet" in res["reasons"]

    async def learned():
        async with get_sessionmaker()() as db:
            return (await db.execute(select(KnowledgeItem).where(KnowledgeItem.title == title))).scalars().all()

    rows = asyncio.run(learned())
    assert res["learned_pending"] == rows[0].id
    assert len(rows) == 1 and rows[0].status == "pending" and rows[0].source_kind == "ai" and rows[0].trust < 0.7
    # a confident "safe" verdict lowers weak rule evidence
    fake_llm.json_reply = {"verdict": "safe", "confidence": 0.9, "reasons": ["ordinary reminder"], "done": True}
    calm = asyncio.run(check_text("Reminder: the meeting is urgent, please join today", learn=False))
    assert calm["verdict"] == "safe"


def test_llm_outage_falls_back_to_rules(client, monkeypatch):
    from app.services import llm_router
    from app.services.insights.scam import check_text

    async def down(self, *a, **kw):
        raise llm_router.LLMUnavailable("offline")

    monkeypatch.setattr(llm_router.LLMRouter, "json", down)
    res = asyncio.run(check_text("Claim your prize now! You have won the lottery, pay the processing fee."))
    assert res["llm"] is None and "no AI model reachable" in res["llm_error"]
    assert res["verdict"] in ("scam", "suspicious") and res["score"] >= 40


def test_scam_check_api_job_and_guards(auth_client, fake_llm, client):
    fake_llm.json_reply = {"verdict": "suspicious", "confidence": 0.6, "reasons": ["unexpected link"], "done": True}
    h = api_headers(auth_client)
    text = f"Package {uuid.uuid4().hex[:6]} held at customs, pay the delivery fee: bit.ly/x1"
    r = auth_client.post("/api/insights/scam-check", json={"text": text}, headers=h)
    assert r.status_code == 200, r.text
    dup = auth_client.post("/api/insights/scam-check", json={"text": text}, headers=api_headers(auth_client))
    assert dup.status_code == 409  # duplicate-content guard
    assert (
        auth_client.post("/api/insights/scam-check", json={"text": "x"}, headers=api_headers(auth_client)).status_code
        == 422
    )
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded" and job["result"]["verdict"] in ("suspicious", "scam")
    assert any("Shortened link" in x for x in job["result"]["reasons"])


def test_scam_tool_contract(client, fake_llm):
    from app.skills.tools import TOOLS, ToolContext, call

    fake_llm.json_reply = {"verdict": "safe", "confidence": 0.8, "reasons": [], "done": True}
    assert "scam.check" in TOOLS and TOOLS["scam.check"].risk == "low"
    res = asyncio.run(call("scam.check", ToolContext(user_id=1), {"text": "See you at the gym at 6"}))
    assert res["ok"] is True and res["verdict"] == "safe" and "disclaimer" in res
