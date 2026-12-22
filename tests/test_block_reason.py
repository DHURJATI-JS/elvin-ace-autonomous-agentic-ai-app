"""Every block keeps why it happened (Prompt 96): the user's own words, what Elvin saw in the messages, or the request
itself. It is shown before the user approves, stored encrypted, and told when the user asks later."""

from __future__ import annotations

import pytest
from sqlalchemy import select, text

from app.models.devices import BlockedClient, Device
from app.models.productivity import SenderBlock
from app.services import block_reason, guard, people
from app.services.block_reason import better, for_wellbeing, reason_for, why_said
from app.skills import tools as registry
from app.skills.tools import ToolContext
from tests.conftest import drain_jobs
from tests.test_people_block import (  # noqa: F401 - fixtures and helpers
    SCAM,
    _quiet,
    _tables,
    block_now,
    c,
    db_run,
    decide,
    pending,
    receive,
    run,
    tag,
)
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import llm  # noqa: F401 - fixture


@pytest.mark.parametrize(("request_", "why"), [
    ("block Rahul because he keeps sending nonsense", "he keeps sending nonsense"),
    ("Block +1 202 555 0100, it's a scam.", "it's a scam"),
    ("Block him. He threatened me!", "He threatened me"),
    ("can you block ads@example.com since they never stop please", "they never stop"),
    ("please block the number that spams me every day", "spams me every day"),
    ("block alex for sending me 20 memes a day", "sending me 20 memes a day"),
    ("block this spammer", "spammer"),
    ("block Rahul", ""), ("block Alex on WhatsApp as soon as possible", ""), ("block this person on instagram now", ""),
])
def test_the_reason_in_the_users_own_words(request_, why):
    assert why_said(request_) == why
    kept = reason_for("", request=request_)
    assert (why in kept) if why else kept == f"you asked for it in the chat: “{request_}”"


def test_a_reason_the_model_made_up_is_not_kept():
    seen = [{"quote": "Send the fee today", "why": "asks for money up front"}]
    assert reason_for("he is rude", request="block Rahul") == "you asked for it in the chat: “block Rahul”"
    assert reason_for("asks for money", request="block Rahul", evidence=seen).startswith("asks for money")
    assert reason_for("", request="block Rahul", evidence=seen) == "in their messages: asks for money up front"
    both = reason_for("", request="block Rahul because he bothers me", evidence=seen)
    assert "he bothers me" in both and "asks for money up front" in both
    assert reason_for() and reason_for(None, otherwise=block_reason.BY_HAND) == block_reason.BY_HAND


def test_a_better_reason_replaces_a_weak_one():
    asked = "you asked for it in the chat: “block Rahul”"
    assert better(asked, "you said: “he scams people”") == "you said: “he scams people”"
    assert better("spam", asked) == "spam" and better("", "spam") == "spam" and better("spam", "") == "spam"


def test_a_hidden_message_says_what_it_was_without_quoting_it():
    item = {"classification": "manipulation", "reasons": ["Threat wording", "Pressure"], "text": "I will find you"}
    assert for_wellbeing(item) == "hidden for your wellbeing: manipulation - Threat wording; Pressure"
    assert for_wellbeing({}) == "hidden for your wellbeing"


def ask(who: str, said: str, **args) -> None:
    out = run(registry.call("people.block", ToolContext(extra={"user_text": said}), {"who": who, **args}))
    assert out.get("status") == "awaiting_approval", out


def test_a_block_from_the_chat_keeps_the_why(c):  # noqa: F811
    address = f"pest.{tag()}@junk.example"
    ask(address, f"block {address} because he keeps sending nonsense", reason="he is dangerous")
    (card,) = pending()
    assert "**Why:** you said: “he keeps sending nonsense”" in card.summary  # seen before approving
    decide(c, card.id)
    (block,) = db_run(lambda db: people.find_blocks(db, address))
    assert block["reason"] == "you said: “he keeps sending nonsense”" and "dangerous" not in block["reason"]


def test_what_elvin_saw_is_the_reason_when_nobody_says_one(c):  # noqa: F811
    sender = f"prize.{tag()}@junk.example"
    receive((sender, "You won", SCAM), poll=False)
    ask("this spammer", "block this person")
    (card,) = pending()
    decide(c, card.id)
    (block,) = db_run(lambda db: people.find_blocks(db, sender))
    assert block["reason"].startswith("in their messages: ") and len(block["reason"]) > 25 and block["evidence"]


def test_no_way_to_block_goes_without_a_reason(c, monkeypatch):  # noqa: F811
    from app.services.settings_store import set_setting

    by_hand, named, auto = (f"{n}.{tag()}@junk.example" for n in ("hand", "named", "auto"))
    block_now(c, "email", by_hand)
    ask(named, f"block {named}")
    decide(c, pending()[-1].id)
    db_run(lambda db: set_setting(db, people.PREFS_SETTING, {"auto_block": True, "suggest": True}))
    receive((auto, "You won", SCAM))

    async def reasons(db):
        return [b.reason for b in (await db.execute(select(SenderBlock))).scalars()]

    assert all(db_run(reasons)), "a block without a reason"
    found = {a: db_run(lambda db, a=a: people.find_blocks(db, a))[0]["reason"] for a in (by_hand, named, auto)}
    assert found[by_hand] == block_reason.BY_HAND
    assert found[named] == f"you asked for it in the chat: “block {named}”"
    assert "in their messages" in found[auto] or "scam" in found[auto] or "phishing" in found[auto]
    with pytest.raises(guard.GuardError):  # nothing at all is refused, not stored without a name
        run(guard.request_block([]))


def test_reasons_are_stored_encrypted(c):  # noqa: F811
    address = f"secret.{tag()}@junk.example"
    ask(address, f"block {address} because he insulted my sister Zephyrine")
    decide(c, pending()[-1].id)

    async def raw(db):
        rows = (await db.execute(text("SELECT reason FROM sender_blocks"))).scalars().all()
        return " ".join(str(r) for r in rows)

    assert "Zephyrine" not in db_run(raw)
    for column in (Device.__table__.c.blocked_reason, BlockedClient.__table__.c.reason):
        assert type(column.type).__name__ == "EncryptedText"


def test_why_did_you_block_them_is_answered_from_the_records(c):  # noqa: F811
    from app.skills.activity_tools import search_activity

    address = f"why.{tag()}@junk.example"
    ask(address, f"block {address} because he keeps calling at night")
    decide(c, pending()[-1].id)
    found = run(search_activity(f"why did you block {address}?"))
    hit = next(i for i in found["items"] if i["kind"] == "block" and address in i["what"])
    assert "he keeps calling at night" in hit["why"] and hit["decided"] == "you asked for it in a chat"


def test_a_blocked_device_keeps_the_why_too(monkeypatch):
    from app.skills import device_tools

    async def target(device_id, client_id, session_id, ip):
        return {"target": "device", "device_id": 1}, "Old laptop (agent)", False

    asked = []

    async def create(kind, title, summary, **kw):
        asked.append((summary, kw["payload"]))
        return type("A", (), {"id": 5, "title": title})()

    async def nothing(*args, **kw):
        return None

    monkeypatch.setattr(device_tools, "_block_target", target)
    monkeypatch.setattr(device_tools, "create_approval", create)
    monkeypatch.setattr(device_tools, "planner_preapproval", nothing)
    monkeypatch.setattr(device_tools, "_say", nothing)
    ctx = ToolContext(extra={"user_text": "block my old laptop because it was stolen"})
    assert run(device_tools.device_block(ctx, device_id="old laptop"))["status"] == "awaiting_approval"
    summary, payload = asked[0]
    assert payload["reason"] == "you said: “it was stolen”" and "**Why:** you said: “it was stolen”" in summary


def test_the_chat_says_that_it_waits_not_shall_i_proceed(c, llm, fake_llm):  # noqa: F811
    """The dialog was open, and the model asked "Shall I proceed with blocking them?" (live, 2026-12-21): it had also
    planned to "record" the block."""
    address = f"waits.{tag()}@junk.example"
    said = f"block {address} because he keeps sending nonsense"
    llm.plan = plan(step("s1", "people.block", {"who": address}), step("s2", "activity.search", {"query": said}))
    fake_llm.reply = "I'm preparing to block them. Shall I proceed?"
    chat = new_chat(c)
    send(c, chat, said)
    drain_jobs()
    answer = assistants(c, chat)[-1]["content"]
    assert answer.startswith(f"I need your OK first: **Block this sender** (“{address}”)") and "Shall I" not in answer


@pytest.mark.parametrize(("said", "who", "platform"), [
    ("block pest@example.invalid because he keeps sending nonsense", "pest@example.invalid", None),
    ("Block +1 202 555 0100, it's a scam.", "+1 202 555 0100", None),
    ("please block @crypto_king on Instagram", "@crypto_king", "instagram"),
    ("block this spammer", "this spammer", None), ("can you block @junk.example please", "@junk.example", None),
    ("block Rahul because he is rude", "Rahul", None), ("Block Sam Field on WhatsApp", "Sam Field", "whatsapp"),
    ("block my old laptop", None, None), ("block youtube", None, None),
    ("Block YouTube because it distracts me", None, None),
    ("block ads on this page", None, None), ("block a@example.org and delete all mail from them", None, None),
])
def test_a_clear_block_needs_no_model(said, who, platform):
    """The model planned two needless look-ups next to it (training, 2026-12-21)."""
    from app.services.planner import detect_intents, rule_based_steps
    from app.skills import routing

    found = detect_intents(said)
    steps = [s for s in rule_based_steps(found, said, []) if s.tool == "people.block"]
    if who is None:
        assert not (steps and routing.direct(found.intents, said))
        return
    assert [s.tool for s in rule_based_steps(found, said, [])] == ["people.block"]
    assert routing.direct(found.intents, said)
    assert steps[0].args == {"who": who, **({"platform": platform} if platform else {})}
