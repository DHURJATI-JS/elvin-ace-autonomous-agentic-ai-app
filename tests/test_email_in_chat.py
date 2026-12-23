"""E-mails written in the chat: the text comes first, the recipient can come later. "Write a short, polite e-mail
declining a meeting" used to end with "No e-mail address known for unknown" and no text (live, 2026-12-20). The whole
e-mail stands in the answer word for word, "make it shorter" changes that draft, "send it to anna@..." asks first."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest

from app.db.session import get_sessionmaker
from app.models.productivity import Contact, EmailMessage
from app.services.productivity import addr_hash
from app.skills import loader
from app.skills import tools as registry
from app.skills.tools import ToolContext
from tests.conftest import drain_jobs
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import approvals, llm  # noqa: F401
from tests.test_skills_support import copy_builtin, run, skills_dir  # noqa: F401

MAIL = {"subject": "Friday's meeting",
        "body": "Hello [Name],\n\nthank you for the invitation. I have sent you my notes, but I cannot join on "
                "Friday.\n\nKind regards,\nAlex"}
SHORT = {"subject": "Friday's meeting", "body": "Hello [Name],\n\nI cannot join on Friday.\n\nAlex"}


@pytest.fixture
def writer(monkeypatch, auth_client, llm):
    """The scripted model; it also writes e-mails (``mail``) and changes them (``changed``)."""
    from app.services import llm_router

    scripted = llm_router.LLMRouter.json
    llm.mail, llm.changed, llm.whole, llm.asked = MAIL, SHORT, {}, []

    async def json_call(self, messages, **kw):
        system = str(messages[0]["content"])
        if system.startswith("You write e-mails"):
            llm.asked.append(str(messages[-1]["content"]))
            return copy.deepcopy(llm.mail)
        if system.startswith("You rewrite e-mails"):
            llm.asked.append(system + "\n" + str(messages[-1]["content"]))
            return copy.deepcopy(llm.changed)
        if system.startswith("You write the last message of a chat"):
            return copy.deepcopy(llm.whole[str(messages[-1]["content"]).rsplit("Last message: ", 1)[1]])
        return await scripted(self, messages, **kw)

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    return llm


def _call(name: str, args: dict[str, Any], said: str = "") -> dict[str, Any]:
    return run(registry.call(name, ToolContext(extra={"user_text": said} if said else {}), args))


def _row(draft_id: int) -> EmailMessage:
    async def get() -> EmailMessage:
        async with get_sessionmaker()() as db:
            return await db.get(EmailMessage, draft_id)
    return run(get())


# ------------------------------------------------------------------------------------------------- the tools
@pytest.mark.parametrize("to,said", [
    ("", "write a polite e-mail declining a meeting"),
    ("unknown", "write a polite e-mail declining a meeting"),
    ("Recipient", "write a polite e-mail declining a meeting"),
    ("[Recipient Name]", "write a polite e-mail declining a meeting"),
    ("recipient's email", "write a polite e-mail declining a meeting"),
    ("recipient@example.com", "write a polite e-mail declining a meeting"),
    ("Meeting Organizer <organizer@example.org>", "write a polite e-mail declining a meeting"),
])
def test_an_email_is_written_without_a_recipient(writer, to, said):
    out = _call("email.draft", {"intent": "decline the meeting on Friday", **({"to": to} if to else {})}, said)
    assert out["ok"] and out["body"] == MAIL["body"] and out["sent"] is False
    assert _row(out["draft_id"]).to_addrs == ""
    assert "no recipient yet" in out["message"] and "unknown_recipients" not in out
    assert out["draft"] == {"id": out["draft_id"], "title": "Friday's meeting"}


def test_a_name_without_an_address_is_told_and_used_for_the_text(writer):
    name = f"Landlord{uuid.uuid4().hex[:5]}"
    out = _call("email.draft", {"to": name, "intent": "the heating is broken"}, f"write to {name}: no heating")
    assert out["ok"] and out["unknown_recipients"] == [name] and _row(out["draft_id"]).to_addrs == ""
    assert f"No e-mail address is known for {name}" in out["message"] and f"Recipient(s): {name}" in writer.asked[-1]


def test_an_address_the_user_wrote_is_always_kept(writer):
    out = _call("email.draft", {"to": "someone@example.com", "intent": "say hello"}, "mail someone@example.com: hello")
    assert _row(out["draft_id"]).to_addrs == "someone@example.com" and "no recipient" not in out["message"]


def test_a_draft_is_changed_in_place(writer):
    first = _call("email.draft", {"intent": "decline the meeting on Friday"})
    out = _call("email.change", {"draft": first["draft_id"], "instruction": "shorter"})
    assert out["ok"] and out["draft_id"] == first["draft_id"] and out["body"] == SHORT["body"]
    assert "Extra instruction: shorter" in writer.asked[-1] and "keep the tone" in writer.asked[-1]
    named = _call("email.change", {"draft": "Friday's meeting", "to": "anna@example.org", "subject": "Friday"})
    row = _row(first["draft_id"])
    if named["ok"]:  # the words fit only this one; drafts of other tests may have the same subject
        assert (row.to_addrs, row.subject) == ("anna@example.org", "Friday")
    else:
        assert "Several drafts fit" in named["error"]
    assert _call("email.change", {"draft": first["draft_id"]})["ok"] is False  # nothing to change


def test_only_drafts_can_be_changed(writer):
    async def mail() -> int:
        async with get_sessionmaker()() as db:
            row = EmailMessage(folder="inbox", from_addr="x@example.net", to_addrs="me@example.org", subject="Hi",
                               body="text", read=False, classification="normal", reasons=[])
            db.add(row)
            await db.commit()
            return row.id

    received = run(mail())
    out = _call("email.change", {"draft": received, "instruction": "shorter"})
    assert out["ok"] is False and _row(received).body == "text"


def test_the_recipient_can_come_with_sending_and_it_always_asks(writer, auth_client):
    draft = _call("email.draft", {"intent": "decline the meeting on Friday"})["draft_id"]
    refused = _call("email.send", {"draft_id": draft})
    assert refused["ok"] is False and "no recipient yet" in refused["error"]
    nobody = _call("email.send", {"draft_id": draft, "to": f"Stranger{uuid.uuid4().hex[:5]}"})
    assert nobody["ok"] is False and "No e-mail address known" in nobody["error"]
    asked = _call("email.send", {"draft_id": draft, "to": "anna@example.org"})
    assert asked["ok"] and asked["sent"] is False and asked["status"] == "awaiting_approval"
    appr = next(a for a in approvals(auth_client) if a["id"] == asked["approval_id"])
    assert appr["kind"] == "mail.send" and "anna@example.org" in appr["summary"]
    assert MAIL["body"].splitlines()[2] in appr["preview"]["text"]


# ------------------------------------------------------------------------------------------------- in the chat
@pytest.mark.parametrize("said,found", [
    ("send it to anna@example.org", "anna@example.org"),
    ("Send e-mail draft 11 “Friday” to anna@example.org and bob@example.org.", "anna@example.org, bob@example.org"),
    ("send it to {name}", "{name} <{address}>"),
    ("please send it to {name} now", "{name} <{address}>"),
    ("send it to Nobody Iknow", ""), ("send it", ""),
])
def test_the_recipient_is_read_from_the_message_when_the_plan_left_it_out(writer, said, found):
    """"send it to anna@..." ended with "The e-mail has no recipient yet" (live, 2026-12-20)."""
    name = f"Rosa {uuid.uuid4().hex[:5].translate(str.maketrans('0123456789', 'ghijklmnop'))}"
    address = f"{name.lower().replace(' ', '.')}@example.org"

    async def contact() -> None:
        async with get_sessionmaker()() as db:
            db.add(Contact(name=name, email=address, email_hash=addr_hash(address)))
            await db.commit()

    run(contact())
    draft = _call("email.draft", {"intent": "decline the meeting on Friday"})["draft_id"]
    out = _call("email.send", {"draft_id": draft}, said.format(name=name))
    assert out["ok"] is bool(found) and _row(draft).to_addrs == found.format(name=name, address=address)


def test_the_text_is_written_from_the_users_own_words(writer):
    """"The heating has been broken since Monday" became "[Describe the issue briefly]" (live, 2026-12-20)."""
    _call("email.draft", {"intent": "heating is broken"}, "write to my landlord: the heating is broken since Monday")
    assert "broken since Monday" in writer.asked[-1]


def test_the_whole_email_is_in_the_answer_and_the_model_does_not_write_it_again(auth_client, writer, fake_llm):
    writer.plan = plan(step("s1", "email.draft", {"to": "unknown", "intent": "decline the meeting on Friday"}))
    fake_llm.reply = ("I've written a short, polite e-mail.\n\nSubject: Something else\n\nDear [Recipient],\nno.\n\n"
                      "Who should get it?")
    cid = new_chat(auth_client)
    send(auth_client, cid, "Write a short, polite e-mail declining a meeting invitation for Friday.")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["content"].startswith(
        "I've written a short, polite e-mail.\n\n**Friday's meeting**\n\n> Hello [Name],\n>\n> thank you for the "
        "invitation. I have sent you my notes, but I cannot join on Friday.\n>\n> Kind regards,\n> Alex\n\n"
        "Who should get it?"), a["content"]
    assert "Something else" not in a["content"] and "Correction" not in a["content"]  # "I have sent you" is the e-mail
    assert [(i["kind"], i["title"]) for i in a["meta"]["items"]] == [("e-mail draft", "Friday's meeting")]
    prompt = next(p for p in ("\n".join(str(m["content"]) for m in call) for call in fake_llm.calls)
                  if "Work done for this request" in p)
    assert "thank you for the invitation" not in prompt and "(shown to the user)" in prompt


@pytest.mark.parametrize("planned", [{"mode": "answer"}, None])
def test_write_an_email_is_always_a_draft(auth_client, writer, fake_llm, planned):
    """Training, 2026-12-21: the model wrote the e-mail into the answer instead of planning email.draft, so there was no
    draft, and "make it more formal" had nothing to change."""
    writer.plan = plan(**planned) if planned else {"mode": "tools", "steps": [{"tool": "email.nonsense", "args": {}}]}
    fake_llm.reply = "Subject: Friday\n\nHi, I can't come. Shall I send it?"
    cid = new_chat(auth_client)
    send(auth_client, cid, "Write a short, polite e-mail: I cannot come to the meeting on Friday.")
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    assert "email.draft" in reply["meta"]["tools"] and "I cannot join on Friday" in reply["content"]


@pytest.mark.parametrize(("text", "drafts"), [
    ("write an email to Sam that the report is delayed", {"to": "Sam"}),
    ("draft a mail to riley@example.org about the heating", {"to": "riley@example.org"}),
    ("how do I write an email?", None), ("write a python function that validates an email address", None),
    ("write a report on tea and email it to Ana", None), ("remind me to write an email to Anna", None),
])
def test_which_requests_write_an_email(text, drafts):
    from app.services.planner import detect_intents, rule_based_steps

    found = detect_intents(text)
    steps = [s for s in rule_based_steps(found, text, []) if s.tool == "email.draft"]
    assert ("write_email" in found.intents) is (drafts is not None)
    assert [{k: s.args.get(k) for k in drafts} for s in steps] == [drafts] if drafts else not steps


def test_make_it_shorter_changes_that_draft(auth_client, writer, fake_llm):
    writer.plan = plan(step("s1", "email.draft", {"intent": "decline the meeting on Friday"}))
    fake_llm.reply = "Here it is. Who should get it?"
    cid = new_chat(auth_client)
    send(auth_client, cid, "Write a polite e-mail declining the meeting on Friday")
    drain_jobs()
    draft = assistants(auth_client, cid)[-1]["meta"]["items"][0]["id"]
    full = f"Make e-mail draft {draft} “Friday's meeting” shorter"
    writer.whole["make it shorter"] = {"request": full, "kind": "act"}
    writer.plan = plan(step("s1", "email.change", {"draft": draft, "instruction": "shorter"}))
    fake_llm.reply = ("I've shortened it and added your name.\n\n**Draft: Friday's meeting**\n\n"
                      "⏳ Do you want to say who gets it?")
    send(auth_client, cid, "make it shorter")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["tools"] == ["email.change"] and "> I cannot join on Friday." in a["content"]
    assert a["content"].count("Friday's meeting**") == 1 and "~~" not in a["content"]
    assert "\n\nDo you want to say who gets it?" in a["content"]
    # sending asks with the title of the dialog ("Sending the e-mail" did not say to whom; live)
    writer.whole["send it to anna@example.org"] = {"request": f"Send e-mail draft {draft} to anna@example.org",
                                                   "kind": "act"}
    writer.plan = plan(step("s1", "email.send", {"draft_id": draft}))
    send(auth_client, cid, "send it to anna@example.org")
    drain_jobs()
    assert assistants(auth_client, cid)[-1]["content"].startswith(
        "I need your OK first: **Send e-mail to anna@example.org**")
    assert _row(draft).body == SHORT["body"]


def test_an_answer_that_quotes_the_whole_text_is_left_alone(auth_client, writer, fake_llm):
    writer.mail = {"subject": "Hi", "body": "Hello Sam,\nsee you soon.\nAlex"}
    writer.plan = plan(step("s1", "email.draft", {"intent": "see you soon"}))
    fake_llm.reply = "Your e-mail:\n\n> Hello Sam,\n> see you soon.\n> Alex\n\nDone."
    cid = new_chat(auth_client)
    send(auth_client, cid, "write an e-mail: see you soon")
    drain_jobs()
    assert assistants(auth_client, cid)[-1]["content"].count("see you soon.") == 1


def test_the_skill_itself_shows_the_email_too(auth_client, writer, fake_llm, skills_dir):
    copy_builtin(skills_dir, "email-assistant")
    run(loader.startup_sync())
    tag = uuid.uuid4().hex[:6]

    async def contact() -> None:
        async with get_sessionmaker()() as db:
            address = f"sam.{tag}@example.org"
            db.add(Contact(name=f"Sam {tag}", email=address, email_hash=addr_hash(address)))
            await db.commit()

    run(contact())
    writer.plan = {"mode": "skill", "skill": "email-assistant", "steps": [],
                   "inputs": {"to": f"Sam {tag}", "intent": "I cannot join on Friday"}}
    fake_llm.reply = "The e-mail to Sam is ready."
    cid = new_chat(auth_client)
    send(auth_client, cid, f"write an e-mail to Sam {tag} that I cannot join on Friday")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    content = a["content"]
    assert a["meta"]["skill"]["name"] == "email-assistant" and a["meta"]["items"][0]["kind"] == "e-mail draft"
    assert "> thank you for the invitation." in content and content.index("ready.") < content.index("> Hello")


def test_only_built_in_skills_can_put_a_text_into_answers():
    from app.skills import routing

    manifest = {"name": "my-mails", "title": "x", "tools": ["email.draft"], "triggers": {}, "routing": {
        "shows": {"email.draft": {"text": "body"}}}}
    assert any("shows" in p for p in routing._custom_problems(manifest, manifest["routing"]))
    assert routing.shown("email.draft", {"body": " text ", "subject": "S"}) == ("S", "text")
    assert routing.shown("web.fetch", {"body": "text"}) is None and routing.shown("email.draft", None) is None


# ------------------------------------------------------------------------------------------------- sending, only asked
UNASKED = ("Change e-mail draft 2 “Re: Meeting on Friday” to be more formal and suggest Tuesday instead",
           "Write a short, polite e-mail declining Friday's meeting", "Make e-mail draft 4 “Send the invoice” shorter",
           "write an e-mail to my landlord about the heating")
ASKED = ("Send e-mail draft 2 “Re: Meeting on Friday” to sam@example.com", "send it", "E-mail Sam that I am late",
         "write an e-mail to Sam declining the meeting", "draft an e-mail to anna@example.org about Friday",
         "forward it to my boss", "yes, please", "reply to the last e-mail from the school")


def test_sending_is_offered_only_when_the_words_ask_for_it():
    """"make it more formal and suggest Tuesday instead" was planned with sending the draft as well, which failed for
    want of a recipient (demo video, 2026-12-21): the e-mail skill offers email.send only when the user's own words
    ask for it, and a title in quotes is no such word."""
    from app.services import planner
    from app.skills import routing
    from tests.test_security_gates import plan_run

    for text in UNASKED:
        assert routing.unasked({"email.send", "email.change"}, text) == {"email.send"}, text
    for text in ASKED:
        assert not routing.unasked({"email.send", "email.change"}, text), text
    for text, offered in ((UNASKED[0], False), (ASKED[0], True), (ASKED[3], True)):
        run_ = plan_run(tuple(planner.detect_intents(text).intents))
        run_.user_text = text
        tools = run_.candidate_tools()
        assert ("email.send" in tools) is offered and "email.change" in tools, (text, tools)


def test_the_skill_sends_right_after_drafting_only_when_asked(writer, auth_client):
    """The skill's own "send right after drafting" input follows the same words."""
    from app.skills.handlers import email_assistant

    args = {"action": "draft", "to": "anna@example.org", "intent": "decline the meeting on Friday", "send": True}
    quiet = run(email_assistant.run(ToolContext(extra={"user_text": UNASKED[1]}), dict(args)))
    assert quiet["ok"] and "approval_id" not in quiet
    sent = run(email_assistant.run(ToolContext(extra={"user_text": "write it to anna@example.org and send it"}),
                                   dict(args)))
    assert sent["ok"] and sent["status"] == "awaiting_approval"
    assert next(a for a in approvals(auth_client) if a["id"] == sent["approval_id"])["kind"] == "mail.send"


def test_only_built_in_skills_say_which_words_ask_for_a_tool():
    from app.skills import routing

    manifest = {"name": "my-mails", "title": "x", "tools": ["email.send"], "triggers": {}, "routing": {
        "when_asked": {"email.send": ["\\bnever\\b"]}}}
    assert any("when_asked" in p for p in routing._custom_problems(manifest, manifest["routing"]))


def test_a_change_without_its_instruction_takes_the_users_words(writer):
    """The plan called email.change with the draft alone: "Say what to change", and the answer showed a text the model
    had made up and said it had updated the draft (live, 2026-12-21). The user's own words say how."""
    from app.services.planner import check_claims

    draft = _call("email.draft", {"intent": "decline the meeting on Friday"})["draft_id"]
    said = f"Change e-mail draft {draft} “Friday's meeting” to be more formal and suggest Tuesday instead"
    out = _call("email.change", {"draft": draft}, said)
    assert out["ok"] and "Extra instruction: be more formal and suggest Tuesday instead" in writer.asked[-1]
    assert _call("email.change", {"draft": draft}, f"Make e-mail draft {draft} shorter")["ok"]
    assert "Extra instruction: shorter" in writer.asked[-1]
    for said in ("", f"Send e-mail draft {draft} to anna@example.org", f"Change e-mail draft {draft}"):
        assert _call("email.change", {"draft": draft}, said)["ok"] is False, said
    assert check_claims("I've updated the email draft to be more formal.", [])  # nothing changed it
    assert not check_claims("I've updated the email draft to be more formal.", ["email.change"])


def test_sending_is_never_answered_with_words(auth_client, writer, fake_llm):
    """"send it to sam@example.com" was answered "I'll send the e-mail ... Please confirm." and no dialog came (demo
    video, 2026-12-21): the dialog is the confirmation, so the send step runs whatever the model says."""
    draft = _call("email.draft", {"intent": "decline the meeting on Friday"})["draft_id"]
    cid = new_chat(auth_client)
    writer.plan = plan(mode="answer")
    fake_llm.reply = "I'll send the e-mail to anna@example.org. Please confirm."
    send(auth_client, cid, f"Send e-mail draft {draft} “Friday's meeting” to anna@example.org")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert [s["tool"] for s in a["meta"]["plan"]["steps"]] == ["email.send"], a
    assert a["content"].startswith("I need your OK first: **Send e-mail to anna@example.org**"), a["content"]


@pytest.mark.parametrize("verb", ["Make", "Modify", "Adjust", "Rephrase"])
def test_changing_a_draft_is_never_answered_with_words(auth_client, writer, fake_llm, verb):
    """"make it more formal" was answered "I've revised the email ... It's updated in Drafts" with no tool at all
    (training, 2026-12-22): the change step runs whatever the model says, and such a claim is checked. The request
    in full may say "Modify e-mail draft 74 ..." as well (training, the same night)."""
    from app.services.planner import check_claims

    draft = _call("email.draft", {"intent": "decline the meeting on Friday"})["draft_id"]
    cid = new_chat(auth_client)
    writer.plan = plan(mode="answer")
    fake_llm.reply = "I've revised the email to be more formal. It's updated in Drafts."
    send(auth_client, cid, f"{verb} e-mail draft {draft} “Friday's meeting” to be more formal")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert [s["tool"] for s in a["meta"]["plan"]["steps"]] == ["email.change"], a
    assert f"Extra instruction: {verb} e-mail draft" in writer.asked[-1]
    assert check_claims("I've revised the email to be more formal.", [])
    assert not check_claims("I've revised the email to be more formal.", ["email.change"])
