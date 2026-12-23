"""Built-in skill handlers called the way the planner calls them: ``{"request": <user text>, **manifest inputs}``
(reminder-scheduler / email-assistant / social-guard), plus the comms tools through the tool registry."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from app.db.session import get_sessionmaker
from app.models.productivity import Contact
from app.services import guard
from app.services.productivity import addr_hash
from app.skills import tools as registry
from app.skills.registry import get_handler
from app.skills.tools import ToolContext


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


def _run(name: str, args: dict) -> dict:
    handler = get_handler(name)
    assert handler is not None, name
    return asyncio.run(handler(ToolContext(skill=name), args))


def test_reminder_scheduler_tasks():
    tag = uuid.uuid4().hex[:6]
    r = _run("reminder-scheduler", {"request": f"remind me to call mom {tag} tomorrow at 9am", "task": "remind"})
    assert r["ok"] and r["reminder"]["text"] == f"call mom {tag}" and "09:00" in r["reminder"]["description"]
    r = _run("reminder-scheduler", {"request": "x", "task": "remind", "text": f"water plants {tag}",
                                    "when": "every monday 8:00"})
    assert r["ok"] and r["reminder"]["repeat"] == "weekly"
    r = _run("reminder-scheduler", {"request": "remind me sometime", "task": "remind"})
    assert r["ok"] is False and "when" in r["error"].lower()
    t = _run("reminder-scheduler", {"request": "add a todo", "task": "todo", "text": f"renew passport {tag}",
                                    "due": "friday 5pm"})
    assert t["ok"] and t["todo"]["due_at"]
    listing = _run("reminder-scheduler", {"request": "what's open?", "task": "list"})
    assert listing["ok"] and f"renew passport {tag}" in [x["title"] for x in listing["todos"]]
    assert f"call mom {tag}" in listing["summary"]
    done = _run("reminder-scheduler", {"request": "done", "task": "complete", "todo_id": t["todo"]["id"]})
    assert done["ok"] and done["todo"]["done"] is True
    tool = asyncio.run(registry.call("reminder.add", ToolContext(), {"text": f"stretch {tag} every 2 hours"}))
    assert tool["ok"] and tool["reminder"]["repeat"] == "every:2h"
    up = asyncio.run(registry.call("reminder.upcoming", ToolContext(), {"hours": 34}))  # just after midnight
    assert up["ok"] and any(f"call mom {tag}" == x["text"] for x in up["reminders"])


def test_email_assistant_resolves_contact_names_and_asks_before_sending(fake_llm):
    tag = uuid.uuid4().hex[:6]
    email = f"priya.{tag}@example.org"

    async def contact() -> None:
        async with get_sessionmaker()() as db:
            db.add(Contact(name=f"Priya {tag}", email=email, email_hash=addr_hash(email)))
            await db.commit()

    asyncio.run(contact())
    fake_llm.json_reply = {"subject": "Friday meeting", "body": "Hi Priya,\n\ncould we meet on Friday?\n\nBest"}
    r = _run("email-assistant", {"request": "write to priya", "to": f"Priya {tag}",
                                 "intent": "ask to move the meeting to Friday", "send": True})
    assert r["ok"] and r["sent"] is False and r["status"] == "awaiting_approval" and r["approval_id"]
    assert r["subject"] == "Friday meeting"
    missing = _run("email-assistant", {"request": "x", "to": f"Nobody {tag}", "intent": "hello there"})
    assert missing["ok"] and missing["unknown_recipients"] == [f"Nobody {tag}"]  # written, without an address
    assert "no recipient yet" in missing["message"]
    tool = asyncio.run(registry.call("email.draft", ToolContext(), {"to": email, "intent": "say thanks for lunch"}))
    assert tool["ok"] and tool["draft_id"] and tool["sent"] is False
    sent = asyncio.run(registry.call("email.send", ToolContext(), {"draft_id": tool["draft_id"]}))
    assert sent["ok"] and sent["sent"] is False and sent["status"] == "awaiting_approval"
    triage = asyncio.run(registry.call("email.triage", ToolContext(), {"limit": 5}))
    assert triage["ok"] and "summary" in triage


def test_social_guard_tasks(monkeypatch):
    async def none(db):
        return []

    monkeypatch.setattr(guard, "sensitivities", none)
    r = _run("social-guard", {"request": "is this a scam?", "task": "check",
                              "text": "Congratulations! You have won a prize, pay the processing fee by gift card."})
    assert r["ok"] and r["classification"] == "scam" and r["reasons"]
    calls = []

    async def fake_learn(ctx, **args):
        calls.append(args)
        return {"ok": True, "id": 1, "status": "pending"}

    schema = {"type": "object", "properties": {k: {} for k in ("domain", "title", "description", "indicators",
                                                               "source_kind", "source_ref")}}
    monkeypatch.setitem(registry.TOOLS, "knowledge.learn", registry.Tool("knowledge.learn", "fake", fake_learn, schema))
    taught = _run("social-guard", {"request": "This is a new manipulation technique: they pretend to be my bank "
                                   "and say \"your card is blocked\"", "task": "check"})
    assert taught["ok"] and taught["status"] == "pending" and calls[0]["domain"] == "manipulation"
    assert "your card is blocked" in calls[0]["indicators"]["phrases"]
    blocked = _run("social-guard", {"request": "block them", "task": "block", "platform": "email",
                                    "address": f"spam.{uuid.uuid4().hex[:6]}@example.com", "reason": "spam"})
    assert blocked["ok"] and blocked["status"] == "awaiting_approval" and blocked["blocked"] is False
    unsupported = _run("social-guard", {"request": "scan insta", "task": "scan_social", "platform": "instagram"})
    assert unsupported["ok"] is False and "WhatsApp" in unsupported["error"]


@pytest.mark.parametrize(("text", "when", "expected_text"), [
    ("Remind me to call mom tomorrow at 9am", "tomorrow at 9am", "call mom"),
    ("remind me in 20 minutes to check the oven", "in 20 minutes", "check the oven"),
    ("Buy flowers for Anna", "friday 5pm", "Buy flowers for Anna"),
    ("please remind me to stretch", "in 1 hour", "stretch"),
])
def test_reminder_tool_cleans_the_planners_text(text, when, expected_text):
    r = asyncio.run(registry.call("reminder.add", ToolContext(), {"text": text, "when": when}))
    assert r["ok"] and r["reminder"]["text"] == expected_text, r


def test_a_name_finds_that_person_and_nobody_else():
    """"What is Soaktest Nobody's phone number?" was answered with Soaktest Riley's number (training, 2026-12-22): a
    contact that only shares a word, or a word in its notes, is another person."""
    tag = uuid.uuid4().hex[:6].translate(str.maketrans("0123456789", "ghijklmnop"))

    async def add() -> None:
        async with get_sessionmaker()() as db:
            db.add(Contact(name=f"Zed{tag} Riley", phone="555-0142", notes="nobody knows him"))
            db.add(Contact(name=f"Zed{tag} Nobodyson", phone="555-0199"))
            await db.commit()

    asyncio.run(add())
    find = lambda q: asyncio.run(registry.call("contacts.find", ToolContext(), {"query": q}))  # noqa: E731
    nobody = find(f"Zed{tag} Nobody")
    assert nobody["count"] == 0 and nobody["items"] == [] and "These are other people" in nobody["message"]
    assert f"Zed{tag} Riley" in nobody["other_people"]
    riley = find(f"Zed{tag} Riley")
    assert [c["name"] for c in riley["items"]] == [f"Zed{tag} Riley"] and riley["items"][0]["phone"] == "555-0142"
    assert {c["name"] for c in find(f"Zed{tag}")["items"]} == {f"Zed{tag} Riley", f"Zed{tag} Nobodyson"}
    assert find("nobody knows")["count"] >= 1  # words that are no name still search the notes
