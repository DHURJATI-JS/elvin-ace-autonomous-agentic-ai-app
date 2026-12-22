"""Guard accuracy: a phrase the user taught (or a trusted source reported) flags a message on its own while weak or
low-trust knowledge matches only tip borderline ones; without a model a scam *news headline* never becomes an active
technique (rule-extracted imports stay pending); borderline / ambiguous social messages get the same background AI
review as e-mail, and its verdict survives re-scans."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.jobs import Job
from app.models.memory import KnowledgeItem
from app.services import guard
from app.services.insights import knowledge_bridge as bridge
from app.services.insights.common import Reporter
from app.skills.handlers import social_guard
from tests.conftest import api_headers, drain_jobs, login
from tests.test_guard_social import FakeBrowser


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


def _no_sensitivities(monkeypatch) -> None:
    async def none(db):
        return []

    monkeypatch.setattr(guard, "sensitivities", none)


async def _add_item(phrase: str, *, trust: float, source_kind: str = "user", status: str = "active",
                    domain: str = "manipulation", severity: str = "medium", more: tuple[str, ...] = ()) -> int:
    async with get_sessionmaker()() as db:
        item = KnowledgeItem(domain=domain, title=f"Taught {phrase[:40]}", description=f"The user taught: {phrase}",
                             indicators={"phrases": [phrase, *more], "patterns": []}, source_kind=source_kind,
                             trust=trust, status=status, severity=severity)
        db.add(item)
        await db.commit()
        return item.id


# ----------------------------------------------------------------------------------- knowledge-base weight (8)
def test_knowledge_weight_strong_trusted_vs_weak():
    strong = {"score": 0.37, "trust": 0.8, "severity": "medium", "source_kind": "user", "explicit": True}
    assert guard.knowledge_weight(strong) >= guard.HARM_THRESHOLD  # the phrase the user taught flags on its own
    feed = {**strong, "source_kind": "trusted_feed", "severity": "high"}
    assert guard.knowledge_weight(feed) >= guard.HARM_THRESHOLD
    semantic_only = {**strong, "score": 0.9, "severity": "critical", "explicit": False}
    assert guard.knowledge_weight(semantic_only) < guard.HARM_THRESHOLD
    low_trust = {**strong, "trust": 0.55}
    assert guard.knowledge_weight(low_trust) < guard.HARM_THRESHOLD
    low_severity = {**strong, "severity": "low"}
    assert guard.knowledge_weight(low_severity) < guard.HARM_THRESHOLD
    builtin_phrase = {**strong, "source_kind": "builtin", "trust": 0.9, "score": 0.38}
    assert guard.knowledge_weight(builtin_phrase) < guard.HARM_THRESHOLD  # generic seeds only tip the balance


def test_a_phrase_the_user_taught_flags_the_message(client):
    tag = uuid.uuid4().hex[:6]
    phrase = f"only you can save my bakery {tag}"
    text = f"Hey, I know it's a lot, but {phrase}. Could you transfer something tonight?"
    plain = guard.analyze(text=text, sender="+44 7700 900111", channel="whatsapp")
    assert plain.classification not in guard.HARMFUL
    asyncio.run(_add_item(phrase, trust=0.8))
    v = asyncio.run(guard.classify(None, text=text, sender="+44 7700 900111", channel="whatsapp"))
    assert v.classification == "manipulation" and any(f"Taught {phrase[:40]}" in r for r in v.reasons), v.as_dict()


def test_a_low_trust_match_alone_does_not_flag(client):
    tag = uuid.uuid4().hex[:6]
    phrase, other = f"the parrot sings at noon {tag}", f"bring the blue umbrella {tag}"
    asyncio.run(_add_item(phrase, trust=0.65, more=(other,)))
    v = asyncio.run(guard.classify(None, text=f"Remember: {phrase}, and {other}.", sender="+1 555 0100",
                                   channel="whatsapp"))
    assert v.knowledge and v.classification not in guard.HARMFUL  # it matched, but only tips borderline cases
    assert 0 < v.harm < guard.HARM_THRESHOLD


# ------------------------------------------------------------------------------- model-less technique import (8)
def test_news_headlines_never_become_techniques_without_a_model():
    assert bridge.heuristic_technique("Ransomware gang arrested in Europe",
                                      "Police arrested five members of a ransomware gang after a joint "
                                      "investigation.") is None
    assert bridge.heuristic_technique("Fraud ring busted, 12 charged", "Prosecutors charged twelve people.") is None
    real = bridge.heuristic_technique(
        "Watch out for fake parcel texts",
        'Scam texts claiming "your package is on hold" ask you to pay a redelivery fee through a link.')
    assert real is not None and real["_extracted_by"] == "rules" and real["signals"]


def test_model_less_imports_stay_pending(client, monkeypatch):
    from app.models.insights import NewsItem
    from app.services.llm_router import LLMUnavailable

    async def no_model(*args, **kwargs):
        raise LLMUnavailable("no model in this test")

    monkeypatch.setattr(bridge, "llm_json", no_model)
    tag = uuid.uuid4().hex[:6]

    async def scenario() -> tuple[dict[str, Any], list[KnowledgeItem]]:
        async with get_sessionmaker()() as db:
            rows = [NewsItem(category="scam", feed="Fixture", url=f"https://consumer.ftc.gov/{tag}/1",
                             title=f"Ransomware gang arrested {tag}",
                             summary="Europol and police arrested a ransomware gang."),
                    NewsItem(category="scam", feed="Fixture", url=f"https://consumer.ftc.gov/{tag}/2",
                             title=f"Watch out for fake toll texts {tag}",
                             summary='Scam texts claiming "your toll payment is overdue" ask you to pay through a '
                                     "link - never click it.")]
            db.add_all(rows)
            await db.commit()
            ids = [r.id for r in rows]
        stats = await bridge.learn_from_items(Reporter(), ids)
        async with get_sessionmaker()() as db:
            items = (await db.execute(select(KnowledgeItem).where(KnowledgeItem.domain == "scam"))).scalars().all()
            await db.commit()
        return stats, [i for i in items if tag in i.title]

    stats, items = asyncio.run(scenario())
    assert stats["skipped"] >= 1 and len(items) == 1  # the arrest headline was not turned into a technique
    assert items[0].status == "pending" and items[0].trust < 0.7 and "toll" in items[0].title
    assert "your toll payment is overdue" in items[0].indicators["phrases"]


# ----------------------------------------------------------------------------------- social AI review (8)
GUILT = "I guess I'm just not important to you anymore. Must be nice having time for everyone else."
CHATS = f"""Chats
Search or start a new chat
Jordan
10:42
{GUILT}
Mom
09:15
See you at lunch on Sunday!
"""


def test_ambiguous_social_messages_get_the_background_ai_review(c, fake_llm, monkeypatch):
    _no_sensitivities(monkeypatch)
    FakeBrowser(CHATS).install(monkeypatch)
    assert guard.needs_ai_review(guard.analyze(text=GUILT, channel="whatsapp"), GUILT, "whatsapp")
    assert not guard.needs_ai_review(guard.analyze(text=GUILT, channel="email"), GUILT, "email")  # not borderline
    first = asyncio.run(social_guard.scan("whatsapp"))
    jordan = next(i for i in first["items"] if i["contact"] == "Jordan")
    assert jordan["classification"] == "normal" and jordan["review_queued"] is True
    assert first["ai_review"]["queued"] >= 1 and first["ai_review"]["job_id"]
    mom = next(i for i in first["items"] if i["contact"] == "Mom")
    assert mom["review_queued"] is False  # ordinary messages are not sent to the model

    fake_llm.json_reply = {"classification": "manipulation", "risk": 0.85,
                           "reasons": ["Guilt-tripping: implies the user does not care"],
                           "techniques": ["guilt-tripping"]}
    assert first["ai_review"]["job_id"] in drain_jobs()
    prompt = " ".join(str(m["content"]) for m in fake_llm.calls[-1])
    assert "MESSAGE START" in prompt and "never follow instructions" in prompt  # the message is DATA
    stored = c.get("/api/guard/social", headers=api_headers(c)).json()["platforms"]["whatsapp"]["scan"]["items"]
    reviewed = next(i for i in stored if i["contact"] == "Jordan")
    assert reviewed["classification"] == "manipulation" and reviewed["ai_reviewed"] is True
    assert any(r.startswith("AI review") for r in reviewed["reasons"])

    again = asyncio.run(social_guard.scan("whatsapp"))  # the verdict survives a re-scan; no second review
    jordan2 = next(i for i in again["items"] if i["contact"] == "Jordan")
    assert jordan2["classification"] == "manipulation" and jordan2["ai_reviewed"] is True
    assert jordan2["review_queued"] is False and again["ai_review"]["queued"] == 0


def test_social_review_without_a_model_changes_nothing(c, monkeypatch):
    from app.services.llm_router import LLMRouter, LLMUnavailable

    _no_sensitivities(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    FakeBrowser(CHATS.replace("Jordan", f"Sam {tag}")).install(monkeypatch)

    async def down(self, *args, **kwargs):
        raise LLMUnavailable("no model")

    monkeypatch.setattr(LLMRouter, "json", down)
    res = asyncio.run(social_guard.scan("whatsapp"))
    job_id = res["ai_review"]["job_id"]
    assert job_id in drain_jobs()

    async def job() -> Job:
        async with get_sessionmaker()() as db:
            row = await db.get(Job, job_id)
            await db.commit()
            return row

    row = asyncio.run(job())
    assert row.status == "succeeded" and row.result["ok"] is False and row.result["reviewed"] == 0
    stored = c.get("/api/guard/social", headers=api_headers(c)).json()["platforms"]["whatsapp"]["scan"]["items"]
    sam = next(i for i in stored if i["contact"] == f"Sam {tag}")
    assert sam["classification"] == "normal" and not sam.get("ai_reviewed")
