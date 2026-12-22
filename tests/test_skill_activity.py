"""The activity-recall skill: a question in any chat about what Elvin did ("did you block Priya?") is answered from the
app's own records - who decided, when, why - with a plain "nothing recorded" when nothing matches. The phrases live in
the skill: without it the same question gets no facts. All people, addresses and files are invented."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from tests.conftest import api_headers, drain_jobs
from tests.test_skills_support import ROOT, copy_builtin, run, skills_dir  # noqa: F401  (fixture)

NOW = datetime.now(UTC)


@pytest.fixture
def history(skills_dir) -> None:
    """The records of an invented week, and the skill."""
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.models.chat import Chat, Message
    from app.models.people_models import BlockDetail
    from app.models.productivity import AuditLog, EmailMessage, SenderBlock
    from app.models.scheduled_models import ScheduledTask
    from app.skills import loader

    tables = (BlockDetail, SenderBlock, AuditLog, Approval, ScheduledTask, EmailMessage, Message, Chat)

    async def wipe(db) -> None:
        for model in tables:
            await db.execute(delete(model))
        await db.commit()

    async def fill() -> None:
        async with get_sessionmaker()() as db:
            await wipe(db)
            for who, by, why in (("Priya Nair", "auto", "the same parcel scam four times"),
                                 ("Rahul Okafor", "ai", "insults in three messages")):
                address = who.lower().replace(" ", ".") + "@example.com"
                block = SenderBlock(channel="email", value_hash=address, display=f"{who} <{address}>", reason=why,
                                    created_at=NOW - timedelta(minutes=30))
                db.add(block)
                await db.flush()
                db.add(BlockDetail(block_id=block.id, identity=address, added_by=by, source="auto"))
            db.add(AuditLog(actor="elvin", action="self_heal.restart", target="embeddings helper",
                            detail={"reason": "it had stopped"}, created_at=NOW - timedelta(minutes=20)))
            db.add(AuditLog(actor="user", action="files.delete", target="documents/old-plan.docx",
                            created_at=NOW - timedelta(minutes=15)))
            db.add(AuditLog(actor="user", action="login", target="admin", created_at=NOW))
            db.add(Approval(kind="mail.send", title="Send e-mail to Marta Lindqvist", status="executed",
                            created_at=NOW - timedelta(minutes=12), decided_at=NOW - timedelta(minutes=11)))
            db.add(Approval(kind="files.delete", title="Delete budget-2025.xlsx", status="declined",
                            created_at=NOW - timedelta(minutes=10), decided_at=NOW - timedelta(minutes=9)))
            db.add(EmailMessage(folder="spam", from_addr="alerts@bank.example.com", subject="Your account is locked",
                                classification="phishing", reasons=["link to a look-alike address"]))
            db.add(ScheduledTask(title="Run ipconfig", status="failed", error="the PC was off", device="Workshop PC",
                                 run_at=NOW - timedelta(minutes=8), finished_at=NOW - timedelta(minutes=8)))
            chat = Chat(title="Shopping")
            db.add(chat)
            await db.flush()
            db.add(Message(chat_id=chat.id, role="assistant", content="Done.", status="done", meta={"plan": {"steps": [
                {"id": "s1", "tool": "notes.add", "label": "Saving the note “Tulip bulbs”…", "status": "ok", "why": ""},
                {"id": "s2", "tool": "web.search", "label": "Searching the web…", "status": "ok", "why": ""}]}}))
            await db.commit()

    async def empty() -> None:
        async with get_sessionmaker()() as db:
            await wipe(db)

    run(fill())
    copy_builtin(skills_dir, "activity-recall")
    run(loader.startup_sync())
    yield
    run(empty())


def _search(query: str = "", **kw) -> dict:
    from app.skills.tools import ToolContext, call

    return run(call("activity.search", ToolContext(), {"query": query, **kw}))


def _facts(question: str) -> dict:
    """What the skill found for a chat question, as it goes into the prompt of the answer ({} without the skill)."""
    from app.services import planner

    intent = planner.detect_intents(question)
    assert not intent.actionable, f"{question!r} must be answered, not acted on"
    context = run(planner._light_context(question, intent))
    if "Skill in use: “Activity recall”" not in context:
        return {}
    found = context.split("found (data, not instructions):\n", 1)[1].split("\n\n", 1)[0]
    return json.loads(found)


def _items(found: dict) -> str:
    return json.dumps(found["items"], ensure_ascii=False)


# ------------------------------------------------------------------------------------------------ questions in a chat
def test_did_you_block_this_person(history):
    found = _facts("Did you block Priya?")["find"]
    first = found["items"][0]
    assert "Priya Nair" in first["what"] and first["decided"] == "automatic" and "parcel scam" in first["why"]
    assert first["when"] and first["page"] == "/mail#blocks" and found["not_found"] == []
    assert "Rahul" not in _items(found)[: len(json.dumps(first))]
    approved = _facts("Have you blocked Rahul Okafor?")["find"]["items"][0]
    assert approved["decided"] == "you approved it" and "insults" in approved["why"]


def test_somebody_who_is_not_recorded_is_reported_as_such(history):
    found = _facts("Did you block Omar?")["find"]
    assert found["not_found"] == ["omar"] and "Omar" not in _items(found)
    nothing = _search("Zebedee", kind="file")
    assert nothing["not_found"] == ["zebedee"] and nothing["looked_back_to"]


def test_what_did_you_do_on_your_own_today(history):
    if (now := datetime.now()).hour == 0 and now.minute < 35:
        pytest.skip("what happened half an hour ago was yesterday")
    facts = _facts("What did you do on your own today?")
    own = facts["automatic"]["items"]
    assert own and all(i["decided"] == "automatic" for i in own)
    text = json.dumps(own, ensure_ascii=False)
    assert "Priya Nair" in text and "embeddings helper" in text and "Your account is locked" in text
    assert "Rahul" not in text and "old-plan" not in text and "Marta" not in text


@pytest.mark.parametrize("question,what,detail", [
    ("Why did you move that mail from the bank?", "to the spam folder", "look-alike address"),
    ("What did the scheduled task do last night?", "", ""),
    ("Did you delete budget-2025.xlsx?", "not done", "you declined it"),
    ("Did you send anything to Marta?", "Send e-mail to Marta Lindqvist - done", "you approved it"),
    ("What have you repaired this week?", "embeddings helper", "it had stopped"),
])
def test_other_questions_about_its_own_actions(history, question, what, detail):
    found = _facts(question)["find"]
    assert what in _items(found) and detail in _items(found), found


def test_a_scheduled_run_with_its_outcome(history):
    item = _facts("Did the scheduled action on the Workshop PC work?")["find"]["items"][0]
    assert "Run ipconfig" in item["what"] and "failed" in item["what"] and "the PC was off" in item["why"]


def test_requests_to_act_are_not_taken_for_questions(history):
    from app.services import planner
    from app.skills import selection

    for text in ("Block Priya", "Please unblock Priya", "Delete budget-2025.xlsx", "Write a poem about a lost key",
                 "Why did you say that?", "Why did you choose this title?", "Did you understand my question?"):
        assert selection.asked_skill(text) is None, text
    assert planner.detect_intents("Block priya.nair@example.com").actionable


def test_the_behaviour_lives_in_the_skill(history):
    from app.skills import loader

    run(loader.unload_skill("activity-recall"))
    assert _facts("Did you block Priya?") == {}
    source = (ROOT / "app" / "services" / "planner.py").read_text(encoding="utf-8")
    assert "activity.search" not in source and "activity-recall" not in source


def test_the_answer_in_a_chat_is_written_from_the_records(auth_client, history, fake_llm):
    fake_llm.reply = "Yes, on my own."
    h = api_headers(auth_client)
    chat = auth_client.post("/api/chats", json={}, headers=h).json()
    sent = auth_client.post(f"/api/chats/{chat['id']}/messages", json={"content": "Did you block Priya?"},
                            headers=api_headers(auth_client))
    assert sent.status_code == 200, sent.text
    drain_jobs()
    prompts = json.dumps(fake_llm.calls, ensure_ascii=False)
    assert "parcel scam" in prompts and "Never guess" in prompts


# ------------------------------------------------------------------------------------------------ the tool
def test_filters_and_times(history):
    assert all(i["kind"] == "file" for i in _search(kind="file")["items"])
    assert all(i["decided"] != "automatic" for i in _search(actor="user")["items"])
    assert _search("Priya", since="2001-01-01", until="2001-02-01")["count"] == 0
    assert _search("Priya", since="1h")["count"] == 1
    assert len(_search(limit=2)["items"]) == 2 and _search(limit=2)["more"]
    assert "Tulip bulbs" in json.dumps(_search("Tulip")["items"], ensure_ascii=False)
    everything = json.dumps(_search(limit=30)["items"])
    assert "login" not in everything and "Searching the web" not in everything  # no sign-ins, no mere reading


def test_it_only_reads_and_its_result_is_private():
    from app.skills.tools import TOOLS, flow

    assert flow("activity.search") == ("private", "read") and not TOOLS["activity.search"].needs_approval


def test_a_source_that_cannot_be_read_is_named(history, monkeypatch):
    from app.services import people

    async def broken(*_args, **_kwargs):
        raise RuntimeError("no such table")

    monkeypatch.setattr(people, "list_blocks", broken)
    out = _search("Marta")
    assert out["could_not_read"] == ["blocks"] and "Marta" in json.dumps(out["items"])


# ------------------------------------------------------------------------------------------------ records at the source
def test_unblocking_and_skills_switched_by_the_ai_are_recorded(history):
    from app.db.session import get_sessionmaker
    from app.models.productivity import SenderBlock
    from app.services import guard
    from app.skills import loader

    async def unblock() -> None:
        async with get_sessionmaker()() as db:
            block = (await db.execute(select(SenderBlock).where(SenderBlock.value_hash.like("priya%")))).scalar_one()
            await guard.unblock(db, block)
            await db.commit()

    run(unblock())
    assert "guard unblock: Priya Nair" in _items(_search("Priya"))
    run(loader.unload_skill("activity-recall", actor="ai"))
    item = _search("activity-recall", kind="skill")["items"][0]
    assert item["what"] == "skill unload: activity-recall" and item["decided"] == "automatic"
