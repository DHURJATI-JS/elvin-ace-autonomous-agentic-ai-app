"""Knowledge base: built-in seeds, matching (regex + phrases + semantic), learning rules per source, user
confirmation via approval, de-duplication, unsafe patterns, the tools and the Knowledge page/API."""

from __future__ import annotations

import uuid

from tests.conftest import api_headers
from tests.test_skills_support import ensure_db, run


def _unique(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:8]}"


def test_seeds_are_active_and_their_patterns_are_safe():
    from app.services import knowledge
    from app.skills.integrity import regex_problem

    ensure_db()
    run(knowledge.ensure_seeded())
    assert len(knowledge.SEEDS) >= 25
    titles = {s["title"] for s in knowledge.SEEDS}
    for expected in ("Urgency pressure", "Authority impersonation", "Gaslighting", "Love bombing", "Guilt tripping",
                     "Fake invoice / payment request", "Tech-support scam", "OTP / verification-code theft",
                     "Advance-fee fraud", "Crypto pump / fake investment", "Phishing link", "Job / task scam",
                     "Sextortion"):
        assert expected in titles
    for seed in knowledge.SEEDS:
        for pattern in seed["patterns"]:
            assert regex_problem(pattern) is None, (seed["title"], pattern)
    found = run(knowledge.search("someone pretends to be the police and threatens arrest", k=3))
    assert found and all(i["status"] == "active" for i in found)


def test_match_finds_urgency_and_phishing():
    from app.services import knowledge

    ensure_db()
    text = ("URGENT: your account will be suspended within 24 hours. Verify your account now: "
            "http://bit.ly/secure-login")
    hits = run(knowledge.match(text, k=8))
    titles = {h["title"] for h in hits}
    assert "Urgency pressure" in titles and "Phishing link" in titles
    top = hits[0]
    assert 0 < top["score"] <= 1 and (top["matched"]["phrases"] or top["matched"]["patterns"])
    assert run(knowledge.match("Lunch at 1? The usual place.", k=5, min_score=0.5)) == []
    scoped = run(knowledge.match(text, ["manipulation"], k=5))
    assert all(h["domain"] == "manipulation" for h in scoped)


def test_user_taught_item_is_pending_until_confirmed(auth_client):
    from app.services import knowledge

    title = _unique("Fake energy refund call")
    out = run(knowledge.learn("scam", title, "Callers pretend to be the energy company and ask for a refund code.",
                              {"phrases": ["energy refund code"]}, "user"))
    assert out["status"] == "pending" and out["approval_id"]
    assert not [h for h in run(knowledge.match("please read me your energy refund code", k=10)) if h["title"] == title]
    r = auth_client.post(f"/api/approvals/{out['approval_id']}", json={"approve": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed"
    hits = run(knowledge.match("please read me your energy refund code", k=10))
    assert any(h["title"] == title for h in hits)


def test_source_rules_trusted_feed_and_ai():
    from app.services import knowledge

    ensure_db()
    trusted = run(knowledge.learn("scam", _unique("QR code parking scam"),
                                  "Fake QR stickers on parking meters lead to payment phishing sites.",
                                  {"phrases": ["scan to pay parking"]}, "trusted_feed",
                                  "https://consumer.ftc.gov/consumer-alerts/qr"))
    assert trusted["status"] == "active"
    unknown = run(knowledge.learn("scam", _unique("Mystery shopper cheque"),
                                  "A cheque arrives for a mystery shopping job; you must wire part of it back.",
                                  {"phrases": ["mystery shopper"]}, "trusted_feed", "https://random-blog.example/post"))
    assert unknown["status"] == "pending"
    ai = run(knowledge.learn("manipulation", _unique("Future faking"),
                             "Promises about a shared future that never materialise, used to keep control.",
                             {"phrases": ["one day we will"]}, "ai"))
    assert ai["status"] == "pending" and "approval_id" not in ai


def test_dedupe_merges_near_duplicates_and_rejects_unsafe_patterns():
    from app.services import knowledge

    ensure_db()
    title = _unique("Rental deposit scam")
    desc = "A fake landlord asks for a deposit before any viewing of the flat and then disappears."
    first = run(knowledge.learn("scam", title, desc, {"phrases": ["deposit before viewing"],
                                                       "patterns": [r"(a+)+$", r"\bdeposit\s+before\s+viewing\b"]},
                                "ai"))
    assert first["rejected_patterns"] and "nested" in first["rejected_patterns"][0]
    second = run(knowledge.learn("scam", title, desc, {"phrases": ["keys by post"]}, "ai"))
    assert second["merged"] and second["id"] == first["id"]


def test_knowledge_tools():
    from app.skills.tools import ToolContext, call

    ensure_db()
    ctx = ToolContext()
    res = run(call("knowledge.match", ctx, {"text": "Hi mum, this is my new number, can you pay a bill for me?"}))
    assert res["ok"] and "Hi Mum" in res["verdict"]
    res = run(call("knowledge.search", ctx, {"query": "gift cards payment", "k": 3}))
    assert res["ok"] and res["count"] >= 1
    res = run(call("knowledge.learn", ctx, {"domain": "scam", "title": _unique("Fake toll text"),
                                            "description": "SMS about unpaid road tolls with a payment link.",
                                            "source_kind": "trusted_feed", "source_ref": "https://evil.example"}))
    assert res["ok"] and res["status"] == "pending"  # untrusted ref -> downgraded to AI-inferred


def test_knowledge_api_and_page(client, auth_client):
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.get("/api/knowledge", headers={"accept": "application/json"}).status_code == 401
    h = api_headers(auth_client)
    page = auth_client.get("/knowledge", headers={"accept": "text/html"})
    assert page.status_code == 200 and "Test a message" in page.text and "Disclaimer" in page.text
    domains = auth_client.get("/api/knowledge/domains", headers=h).json()
    assert any(d["domain"] == "scam" for d in domains["domains"])
    listing = auth_client.get("/api/knowledge?domain=scam&limit=5", headers=h).json()
    assert len(listing["items"]) == 5 and "next_offset" in listing
    title = _unique("Fake customs officer call")
    r = auth_client.post("/api/knowledge", json={"domain": "scam", "title": title,
                                                 "description": "A caller claims a parcel is stuck at customs.",
                                                 "indicators": {"phrases": ["stuck at customs"],
                                                                "patterns": [r"\bcustoms\s+fee\b"]}},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "active"
    item_id = r.json()["id"]
    m = auth_client.post("/api/knowledge/match", json={"text": "Your package is stuck at customs, pay the customs fee"},
                         headers=api_headers(auth_client)).json()
    assert any(i["title"] == title for i in m["items"])
    assert auth_client.post(f"/api/knowledge/{item_id}/review", json={"action": "reject"},
                            headers=api_headers(auth_client)).json()["status"] == "rejected"
    patched = auth_client.patch(f"/api/knowledge/{item_id}", json={"severity": "high", "trust": 0.9},
                                headers=api_headers(auth_client)).json()
    assert patched["severity"] == "high" and patched["trust"] == 0.9
    assert auth_client.delete(f"/api/knowledge/{item_id}", headers=api_headers(auth_client)).status_code == 200
    builtin = auth_client.get("/api/knowledge?source_kind=builtin&limit=1", headers=h).json()["items"][0]
    assert auth_client.delete(f"/api/knowledge/{builtin['id']}", headers=api_headers(auth_client)).status_code == 409
    bad = auth_client.post("/api/knowledge", json={"domain": "Bad Domain!", "title": "x" * 5, "description": "y" * 20},
                           headers=api_headers(auth_client))
    assert bad.status_code in (400, 422)
