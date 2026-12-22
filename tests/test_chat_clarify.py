"""Clarifying questions (app/services/clarify.py + planner section "Clarifying questions"): asks only when it cannot
decide and a wrong guess would matter, one poll per request; a picked option, "Other" or the user's own words in the
chat resume the original task with the results it already had; the model is told the request, what was done, the
question, the reason and the answer; later messages remember it; background jobs can ask too (``clarify.ask``)."""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select

from tests.conftest import api_headers, drain_jobs
from tests.test_devices_support import clean_devices  # noqa: F401  (fixture)
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_skills_support import clamav, copy_builtin, register_tool, skills_dir  # noqa: F401  (fixtures)

TEXT = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 500}}, "required": ["text"],
        "additionalProperties": False}
APP = {"type": "object", "properties": {"device": {"type": ["string", "integer"]}, "app": {"type": "string"}},
       "required": ["device", "app"], "additionalProperties": False}
REQUEST = "search the web for cats, echo it and open spotify on the pc"


class Tools:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any]]] = []

    def of(self, name: str) -> list[dict[str, Any]]:
        return [args for n, args in self.items if n == name]


@pytest.fixture
def tools(monkeypatch) -> Tools:
    calls = Tools()

    async def echo(ctx, text: str) -> dict:
        calls.items.append(("t.echo", {"text": text}))
        return {"ok": True, "echo": f"echo of {text}"}

    async def launch(ctx, device: Any, app: str) -> dict:
        calls.items.append(("device.launch_app", {"device": device, "app": app}))
        return {"ok": True, "device": device, "app": app, "message": f"{app} is open on {device}"}

    async def find(ctx, query: str, limit: int = 8) -> dict:
        calls.items.append(("contacts.find", {"query": query}))
        return {"ok": True, "items": [{"name": "Priya Sharma", "email": "priya.s@example.org"},
                                      {"name": "Priya Nair", "email": "priya.n@example.org"}]}

    async def note(ctx, to: str, text: str) -> dict:
        calls.items.append(("t.note", {"to": to, "text": text}))
        return {"ok": True, "to": to}

    register_tool(monkeypatch, "t.echo", echo, TEXT)
    register_tool(monkeypatch, "device.launch_app", launch, APP)
    register_tool(monkeypatch, "contacts.find", find, {"type": "object", "properties": {
        "query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]})
    register_tool(monkeypatch, "t.note", note, {"type": "object", "properties": {
        "to": {"type": "string"}, "text": {"type": "string"}}, "required": ["to", "text"]})
    return calls


@pytest.fixture
def two_pcs(auth_client, clean_devices) -> None:
    add_devices("Office PC", "Gaming PC")


def add_devices(*names: str, online: bool = True) -> None:
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run() -> None:
        async with get_sessionmaker()() as db:
            for name in names:
                db.add(Device(name=name, kind="agent", os="windows", hostname=name.upper().replace(" ", "-"),
                              token_hash=uuid.uuid4().hex, online=online, capabilities=["launch_app"]))
            await db.commit()

    asyncio.run(run())


@pytest.fixture(autouse=True)
def no_memories(client):
    from app.db.session import get_sessionmaker
    from app.models.memory import Memory

    async def run() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(Memory))
            await db.commit()

    asyncio.run(run())
    yield
    asyncio.run(run())


def ambiguous_plan() -> dict[str, Any]:
    return plan(step("s1", "t.echo", {"text": "cats"}), step("s2", "device.launch_app", {"device": "the pc",
                                                                                         "app": "spotify"}))


def ask_about_the_pc(client, fake_llm) -> tuple[int, dict[str, Any]]:
    fake_llm.json_reply = ambiguous_plan()
    cid = new_chat(client)
    send(client, cid, REQUEST)
    drain_jobs()
    return cid, assistants(client, cid)[-1]


def answer(client, cid: int, mid: int, status: int = 200, *, idem: str | None = None, **body: Any) -> dict[str, Any]:
    r = client.post(f"/api/chats/{cid}/messages/{mid}/answer", json=body,
                    headers=api_headers(client, idem or uuid.uuid4().hex))
    assert r.status_code == status, r.text
    return r.json()


def prompts(fake_llm, needle: str) -> list[str]:
    return [str(m["content"]) for call in fake_llm.calls for m in call if needle in str(m["content"])]


def messages(client, cid: int) -> list[dict[str, Any]]:
    return client.get(f"/api/chats/{cid}/messages?limit=100", headers=api_headers(client)).json()["items"]


# ------------------------------------------------------------------------------------------------- asking
def test_two_matching_devices_are_asked_about(auth_client, fake_llm, tools, two_pcs):
    _cid, asked = ask_about_the_pc(auth_client, fake_llm)
    question = asked["meta"]["question"]
    assert question["text"] == "Which device should I use?" and question["status"] == "open"
    assert [o["label"] for o in question["options"]] == ["Gaming PC", "Office PC"]
    assert all(o["description"] for o in question["options"])
    assert "fits 2 of your devices" in question["why"] and question["why"] in asked["content"]
    assert REQUEST in asked["content"]  # what it was supposed to be doing stays visible
    assert "Gaming PC · Office PC" in asked["content"]  # answerable where no card is shown (terminal, voice)
    assert tools.of("t.echo") and not tools.of("device.launch_app")  # nothing was opened on a guess
    steps = {s["tool"]: s["status"] for s in asked["meta"]["plan"]["steps"]}
    assert steps == {"t.echo": "ok", "device.launch_app": "waiting"}
    assert not asked["meta"].get("suggestion")
    # the saved task never reaches a browser
    assert not {"state", "choices", "user_id"} & set(question)


@pytest.mark.parametrize("names,ref", [(("Office PC",), "the pc"), (("Office PC", "Gaming PC"), "gaming pc")])
def test_one_fitting_device_is_never_asked_about(auth_client, clean_devices, fake_llm, tools, names, ref):
    add_devices(*names)
    fake_llm.json_reply = plan(step("s1", "device.launch_app", {"device": ref, "app": "spotify"}))
    cid = new_chat(auth_client)
    send(auth_client, cid, f"search the web for cats, then open spotify on {ref}")
    drain_jobs()
    assert "question" not in assistants(auth_client, cid)[-1]["meta"] and tools.of("device.launch_app")


def test_the_only_online_device_is_used_without_asking(auth_client, clean_devices, fake_llm, tools):
    add_devices("Office PC")
    add_devices("Gaming PC", online=False)
    _cid, reply = ask_about_the_pc(auth_client, fake_llm)
    assert "question" not in reply["meta"]
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]


def test_a_device_name_that_matches_nothing_is_asked_about(auth_client, clean_devices, fake_llm, tools):
    add_devices("Office PC")
    fake_llm.json_reply = plan(step("s1", "device.launch_app", {"device": "my lptop everydat", "app": "spotify"}))
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for cats and start spotify on my lptop everydat")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    question = asked["meta"]["question"]
    assert question["text"] == "Which device did you mean?" and "my lptop everydat" in question["why"]
    assert [o["label"] for o in question["options"]] == ["Office PC", "Don't do it"]  # the only one is no guess either
    answer(auth_client, cid, asked["id"], option="1")
    drain_jobs()
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]


def question_plan(text: str, confidence: Any = 20, options: list[Any] | None = None) -> dict[str, Any]:
    return plan(confidence=confidence, question={
        "text": text, "why": "It changes what I write.",
        "options": options or [{"label": "The meeting moved", "description": "a new time"},
                               {"label": "The meeting is cancelled", "description": "no new time"}]})


@pytest.mark.parametrize("text,confidence", [
    ("What tone should the e-mail have?", 10),  # trivia
    ("How many slides do you want?", 10),
    ("What is the file path of the report?", 10),  # a tool finds it
    ("Is your device online?", 10),
    ("Which device should I use?", 10),  # nothing is paired: no answer would help
    ("What should the e-mail say?", 90),  # sure enough: no question
])
def test_trivia_findable_facts_and_sure_plans_are_not_asked(auth_client, clean_devices, fake_llm, tools, text,
                                                            confidence):
    fake_llm.json_reply = question_plan(text, confidence)
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web for hiking boots")
    drain_jobs()
    assert "question" not in assistants(auth_client, cid)[-1]["meta"]


def test_a_missing_detail_is_asked_and_the_plan_is_made_again_with_the_answer(auth_client, fake_llm, tools):
    fake_llm.json_reply = question_plan("What should the e-mail say?")
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to Priya about the meeting")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    assert asked["meta"]["question"]["text"] == "What should the e-mail say?"
    fake_llm.calls.clear()
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "moved to Friday"}))
    fake_llm.reply = "The text is ready."
    answer(auth_client, cid, asked["id"], text="Tell her the meeting moved to Friday at 10, sorry for the late notice")
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    assert reply["content"].startswith("The text is ready.") and tools.of("t.echo") == [{"text": "moved to Friday"}]
    planner = prompts(fake_llm, "planner of Elvin Ace")[0]
    for part in ("Original request: “send an email to Priya about the meeting”", "What should the e-mail say?",
                 "Why you asked: It changes what I write.", "meeting moved to Friday at 10", "own words"):
        assert part in planner, part
    assert "\"question\": null" not in planner  # one question per request: the prompt no longer offers one


def test_a_message_without_words_is_asked_about_without_the_model(auth_client, fake_llm, tools):
    fake_llm.json_reply = None  # no plan needed to see what is missing
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to Priya")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    question = asked["meta"]["question"]
    assert question["text"] == "What should the e-mail to Priya say?" and len(question["options"]) == 3
    assert not prompts(fake_llm, "planner of Elvin Ace")
    fake_llm.json_reply = {"answers": True, "option": None}  # the chat box: the model reads the message as the answer
    send(auth_client, cid, "tell her I will be late for lunch")
    drain_jobs()
    told = prompts(fake_llm, "planner of Elvin Ace")[0]
    assert "tell her I will be late for lunch" in told and "Original request: “send an email to Priya”" in told
    assert next(m for m in messages(auth_client, cid)
                if m["id"] == asked["id"])["meta"]["question"]["answer"]["option"] is None


def test_a_reminder_without_a_time_is_asked_about(auth_client, fake_llm):
    from app.db.session import get_sessionmaker
    from app.models.productivity import Reminder

    async def reminders() -> list[str]:
        async with get_sessionmaker()() as db:
            return [r.text for r in (await db.execute(select(Reminder))).scalars()]

    before = len(asyncio.run(reminders()))
    cid = new_chat(auth_client)
    send(auth_client, cid, "remind me to call mum")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    assert asked["meta"]["question"]["text"] == "When should I remind you?"
    labels = [o["label"] for o in asked["meta"]["question"]["options"]]
    assert "Tomorrow morning" in labels and len(asyncio.run(reminders())) == before
    send(auth_client, cid, "friday at 5pm")  # its own words are a time: nothing has to read them
    drain_jobs()
    assert asyncio.run(reminders())[-1] == "call mum"
    send(auth_client, cid, "remind me to water the plants")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    answer(auth_client, cid, asked["id"], option="1")
    drain_jobs()
    assert asyncio.run(reminders())[-1] == "water the plants"


def test_a_plan_the_model_is_unsure_about_is_confirmed_before_it_acts(auth_client, fake_llm, tools):
    unsure = plan(step("s1", "t.note", {"to": "Sam", "text": "block"}), confidence=0.2)
    fake_llm.json_reply = unsure
    cid = new_chat(auth_client)
    send(auth_client, cid, "save a note and sort out the Sam thing")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    assert asked["meta"]["question"]["options"][0]["label"] == "Yes, do that" and not tools.of("t.note")
    send(auth_client, cid, "yes please")  # in the chat box, without the card
    drain_jobs()
    assert tools.of("t.note") == [{"to": "Sam", "text": "block"}]
    # "No, just answer me": nothing runs and the answer is given in words
    tools.items.clear()
    fake_llm.json_reply = unsure
    send(auth_client, cid, "save a note and sort out the other Sam thing")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    fake_llm.calls.clear()
    answer(auth_client, cid, asked["id"], option="2")
    drain_jobs()
    assert not tools.items and prompts(fake_llm, "Nothing was done and no tool runs now")


def test_two_contacts_with_that_name_are_asked_about(auth_client, fake_llm, tools):
    fake_llm.json_reply = plan(step("s1", "contacts.find", {"query": "Priya"}),
                               step("s2", "t.note", {"to": "{{steps.s1.items.0.email}}", "text": "hi"}))
    cid = new_chat(auth_client)
    send(auth_client, cid, "find Priya in my contacts and save a note for her")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    question = asked["meta"]["question"]
    assert question["text"] == "Which Priya do you mean?" and not tools.of("t.note")
    assert [o["label"] for o in question["options"]] == ["Priya Sharma", "Priya Nair"]
    answer(auth_client, cid, asked["id"], option="2")
    drain_jobs()
    # the search is not repeated; the step uses the second result (an approval asks because it sends private data)
    assert len(tools.of("contacts.find")) == 1
    reply = assistants(auth_client, cid)[-1]
    sent = tools.of("t.note") or [c for c in reply["meta"]["cards"] if "priya.n@example.org" in str(c)]
    assert sent or "priya.n@example.org" in approval_text(reply)


def approval_text(reply: dict[str, Any]) -> str:
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    ids = [c["approval_id"] for c in reply["meta"].get("cards") or [] if c.get("approval_id")]

    async def run() -> str:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Approval).where(Approval.id.in_(ids)))).scalars().all()
            return " ".join(str(r.payload) for r in rows)

    return asyncio.run(run())


# ------------------------------------------------------------------------------------------------- answering
def test_a_picked_option_resumes_the_task_with_the_earlier_results(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    office = next(o for o in asked["meta"]["question"]["options"] if o["label"] == "Office PC")
    fake_llm.calls.clear()
    fake_llm.reply = "Spotify is open on Office PC."
    res = answer(auth_client, cid, asked["id"], option=office["id"])
    assert res["user_message"]["content"] == "Office PC" and res["question"]["status"] == "answered"
    assert res["user_message"]["meta"]["answer_to"]["message_id"] == asked["id"]
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    assert reply["content"].startswith("Spotify is open on Office PC.") and reply["status"] == "done"
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]
    assert len(tools.of("t.echo")) == 1  # done before the question, not done again
    assert {s["tool"]: s["status"] for s in reply["meta"]["plan"]["steps"]} == {"t.echo": "ok",
                                                                                "device.launch_app": "ok"}
    told = prompts(fake_llm, "Work done for this request")[-1]
    for part in (f"Original request: “{REQUEST}”", "echo of cats", "Which device should I use?",
                 "Why you asked: “the pc” fits 2 of your devices",
                 "The user's answer (picked from your options): “Office PC”"):
        assert part in told, part
    shown = next(m for m in messages(auth_client, cid) if m["id"] == asked["id"])["meta"]["question"]
    assert shown["status"] == "answered" and shown["answer"]["label"] == "Office PC"


def test_other_text_is_used(auth_client, fake_llm, tools, two_pcs):
    # another device by name, in the text box: no new plan is needed
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    add_devices("Living room TV")
    answer(auth_client, cid, asked["id"], text="the living room tv")
    drain_jobs()
    assert tools.of("device.launch_app") == [{"device": "Living room TV", "app": "spotify"}]
    # an explanation: planned again with it, and the steps that already ran keep their results
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    tools.items.clear()
    fake_llm.calls.clear()
    fake_llm.json_reply = plan(step("s1", "device.launch_app", {"device": "Gaming PC", "app": "steam"}))
    said = "neither of them plays music, so start steam on the gaming one for my brother instead"
    answer(auth_client, cid, asked["id"], text=said)
    drain_jobs()
    assert tools.items == [("device.launch_app", {"device": "Gaming PC", "app": "steam"})]
    told = prompts(fake_llm, "Work done for this request")[-1]
    assert said in told and "in the user's own words" in told and "echo of cats" in told
    reply = assistants(auth_client, cid)[-1]
    assert [s["tool"] for s in reply["meta"]["plan"]["steps"]] == ["t.echo", "device.launch_app"]


def test_the_chat_box_answers_the_question_too(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    send(auth_client, cid, "the office one")
    drain_jobs()
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]
    rows = messages(auth_client, cid)
    assert next(m for m in rows if m["id"] == asked["id"])["meta"]["question"]["status"] == "answered"
    mine = next(m for m in rows if m["content"] == "the office one")
    assert mine["meta"]["answer_to"]["message_id"] == asked["id"]
    # a new request right after a question is a new request: the question stays open
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    fake_llm.json_reply = plan(step("s1", "t.echo", {"text": "boots"}))
    send(auth_client, cid, "search the web for hiking boots")
    drain_jobs()
    assert {"text": "boots"} in tools.of("t.echo")
    assert next(m for m in messages(auth_client, cid) if m["id"] == asked["id"])["meta"]["question"]["status"] == "open"


def test_regenerating_the_reply_uses_the_same_answer(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    answer(auth_client, cid, asked["id"], option="2")
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    r = auth_client.post(f"/api/chats/{cid}/messages/{reply['id']}/regenerate", json={"expected_below": 0},
                         headers=api_headers(auth_client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    drain_jobs()
    assert [c["device"] for c in tools.of("device.launch_app")] == ["Office PC", "Office PC"]
    assert len(tools.of("t.echo")) == 1 and "question" not in assistants(auth_client, cid)[-1]["meta"]
    # the answer itself edited and sent again: the task goes on with the new one
    mine = next(m for m in reversed(messages(auth_client, cid)) if m["role"] == "user")
    r = auth_client.post(f"/api/chats/{cid}/messages/{mine['id']}/regenerate",
                         json={"content": "the gaming one", "expected_below": 1},
                         headers=api_headers(auth_client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    drain_jobs()
    assert tools.of("device.launch_app")[-1]["device"] == "Gaming PC"
    shown = next(m for m in messages(auth_client, cid) if m["id"] == asked["id"])["meta"]["question"]
    assert shown["answer"]["label"] == "Gaming PC"  # what is remembered is the new answer


def test_a_chat_without_access_never_sees_names(auth_client, fake_llm, tools, two_pcs, monkeypatch):
    from app.services import api_scope

    monkeypatch.setattr(api_scope, "active_allows", lambda area: area not in ("devices", "contacts"))
    _cid, reply = ask_about_the_pc(auth_client, fake_llm)  # an API key's chat whose policy has no devices
    assert "question" not in reply["meta"] and "Gaming PC" not in str(reply)


def test_never_mind_drops_the_task(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    fake_llm.calls.clear()
    send(auth_client, cid, "never mind")
    drain_jobs()
    assert not tools.of("device.launch_app") and prompts(fake_llm, "no longer wants the task")
    assert next(m for m in messages(auth_client, cid)
                if m["id"] == asked["id"])["meta"]["question"]["status"] == "dropped"
    answer(auth_client, cid, asked["id"], 409, option="1")


def test_a_question_is_answered_only_once(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    key = uuid.uuid4().hex
    answer(auth_client, cid, asked["id"], option="1", idem=key)
    answer(auth_client, cid, asked["id"], 409, option="1", idem=key)  # a double click (the same submission)
    answer(auth_client, cid, asked["id"], 409, option="2")  # another device
    drain_jobs()
    assert len(tools.of("device.launch_app")) == 1
    assert len([m for m in messages(auth_client, cid) if m["role"] == "user"]) == 2


def test_bad_answers_and_strangers_are_refused(auth_client, client, fake_llm, tools, two_pcs):
    from app.db.session import get_sessionmaker
    from app.models.chat import Message

    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    answer(auth_client, cid, asked["id"], 422, option="4")
    answer(auth_client, cid, asked["id"], 422, text="   ")
    answer(auth_client, cid, asked["id"], 422, text="x" * 1001)
    other = new_chat(auth_client)
    answer(auth_client, other, asked["id"], 404, option="1")  # not a message of that chat
    answer(auth_client, cid, next(m["id"] for m in messages(auth_client, cid) if m["role"] == "user"), 404, option="1")
    r = auth_client.post(f"/api/chats/{cid}/messages/{asked['id']}/answer", json={"option": "1"})
    assert r.status_code == 403  # no CSRF token

    async def give_to_another_user() -> None:
        async with get_sessionmaker()() as db:
            row = await db.get(Message, asked["id"])
            row.meta = {**row.meta, "question": {**row.meta["question"], "user_id": 4242}}
            await db.commit()

    asyncio.run(give_to_another_user())
    answer(auth_client, cid, asked["id"], 404, option="1")
    auth_client.cookies.clear()
    r = client.post(f"/api/chats/{cid}/messages/{asked['id']}/answer", json={"option": "1"},
                    headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)
    assert not tools.of("device.launch_app")


def test_a_device_skill_asks_and_runs_again_with_the_answer(auth_client, fake_llm, tools, two_pcs, skills_dir,
                                                            monkeypatch):
    from app.skills import loader, registry
    from app.skills.device_tools import pick_device

    copy_builtin(skills_dir, "device-controller")
    asyncio.run(loader.startup_sync())
    ran: list[str] = []

    async def handler(ctx, args: dict[str, Any]) -> dict[str, Any]:
        device, _rest, error = await pick_device(args, "open spotify on the pc", ctx)
        if device is None:
            return {"ok": False, "error": error}
        ran.append(device.name)
        return {"ok": True, "summary": f"Spotify is open on {device.name}"}

    monkeypatch.setitem(registry.HANDLERS, "device-controller", handler)
    fake_llm.json_reply = plan(mode="skill", skill="device-controller",
                               inputs={"task": "launch", "app": "spotify", "device": "the pc"})
    cid = new_chat(auth_client)
    send(auth_client, cid, "open spotify on my pc and then check what is on its screen")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    assert asked["meta"]["question"]["text"] == "Which device should I use?" and not ran
    send(auth_client, cid, "gaming")
    drain_jobs()
    assert ran == ["Gaming PC"]
    assert assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"][0]["status"] == "ok"


def add_contacts(*people: tuple[str, str]) -> None:
    from app.db.session import get_sessionmaker
    from app.services import productivity as prod

    async def run() -> None:
        async with get_sessionmaker()() as db:
            for name, mail in people:
                await prod.create_contact(db, name=name, email=mail)
            await db.commit()

    asyncio.run(run())


@pytest.fixture
def two_sams(auth_client):
    from app.db.session import get_sessionmaker
    from app.models.productivity import Contact

    async def clear() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(Contact))
            await db.commit()

    asyncio.run(clear())
    add_contacts(("Sam Perera", "sam.p@example.org"), ("Sam Silva", "sam.s@example.org"),
                 ("Dana", "dana.home@example.org"), ("Dana", "dana.work@example.org"))
    yield
    asyncio.run(clear())


@pytest.mark.parametrize("tool,args,picked,expected", [
    ("email.draft", {"to": "Sam", "intent": "say hi"}, "Sam Silva", {"to": "Sam Silva <sam.s@example.org>"}),
    ("email.draft", {"to": "Dana, x@example.org", "intent": "hi"}, "Dana (dana.work@example.org)",
     {"to": "Dana <dana.work@example.org>, x@example.org"}),
    ("people.block", {"who": "Sam"}, "Sam Perera", {"who": "Sam Perera"}),
])
def test_a_name_that_fits_several_contacts(auth_client, fake_llm, two_sams, monkeypatch, tool, args, picked, expected):
    calls: list[dict[str, Any]] = []

    async def fn(ctx, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"ok": True}

    register_tool(monkeypatch, tool, fn, {"type": "object", "properties": {k: {"type": "string"} for k in args},
                                          "required": list(args)})
    fake_llm.json_reply = plan(step("s1", tool, args))
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to Sam about the party")
    drain_jobs()
    question = assistants(auth_client, cid)[-1]["meta"]["question"]
    option = next(o for o in question["options"] if o["label"] == picked)
    assert not calls and len(question["options"]) == 2
    answer(auth_client, cid, assistants(auth_client, cid)[-1]["id"], option=option["id"])
    drain_jobs()
    if not calls:  # the tool asks for approval itself: the approved arguments hold the chosen person
        assert next(iter(expected.values())) in approval_text(assistants(auth_client, cid)[-1])
    else:
        assert {**args, **expected} == calls[0]


@pytest.mark.parametrize("arg,text,to", [
    ("to", "use priya@work.example", "priya@work.example"), ("who", "+1 202 555 0143", "+1 202 555 0143"),
    ("who", "spam@example.org", "spam@example.org"), ("contact", "+1 202 555 0143 please", "+1 202 555 0143"),
    ("to", "the one from my old job who moved to Paris last year", None),
    ("when", "tomorrow at 9am", "tomorrow at 9am"), ("when", "no idea", None),
])
def test_an_other_answer_that_is_the_value_itself(auth_client, arg, text, to):
    from app.services import planner

    question = {"choices": {"1": {"set": {"arg": arg, "from": "Priya", "to": "x"}}}}
    found = asyncio.run(planner._own_words(question, text))
    assert (found or {"set": {"to": None}})["set"]["to"] == to


def test_files_with_the_same_name():
    from app.services import planner

    items = [{"id": 1, "name": "report.pdf", "folder": "documents"}, {"id": 2, "name": "notes.txt", "folder": "x"},
             {"id": 3, "name": "Report.pdf", "folder": "projects/kyoto"},
             {"id": 4, "name": "report.docx", "folder": "y"}]
    assert [i for i, _ in planner._same_name("file", items, "report", "send the report pdf to Sam", None)] == [0, 2]
    assert [i for i, _ in planner._same_name("file", items, "report", "send the report to Sam", None)] == [0, 2, 3]
    assert len(planner._same_name("file", items[1:], "notes", "send my notes", None)) == 1  # only one fits


def test_a_question_after_an_approval(auth_client, fake_llm, tools, two_pcs):
    fake_llm.json_reply = plan(step("s1", "t.gated", {"text": "x"}), step("s2", "device.launch_app",
                                                                         {"device": "the pc", "app": "spotify"}))

    async def gated(ctx, text: str) -> dict:
        tools.items.append(("t.gated", {"text": text}))
        return {"ok": True}

    from app.skills.tools import TOOLS, Tool

    TOOLS["t.gated"] = Tool("t.gated", "Needs a yes", gated, TEXT, "medium", True, None, "test")
    try:
        cid = new_chat(auth_client)
        send(auth_client, cid, "search the web for cats, do the gated thing and open spotify on the pc")
        drain_jobs()
        card = assistants(auth_client, cid)[-1]["meta"]["cards"][0]
        r = auth_client.post(f"/api/approvals/{card['approval_id']}", json={"approve": True},
                             headers=api_headers(auth_client))
        assert r.status_code == 200, r.text
        drain_jobs()
        asked = assistants(auth_client, cid)[-1]
        assert tools.of("t.gated") and not tools.of("device.launch_app")
        answer(auth_client, cid, asked["id"], option="2")
        drain_jobs()
        assert len(tools.of("t.gated")) == 1 and tools.of("device.launch_app") == [{"device": "Office PC",
                                                                                    "app": "spotify"}]
    finally:
        TOOLS.pop("t.gated", None)


# ------------------------------------------------------------------------------------------------- remembering
def test_later_messages_remember_the_exchange(auth_client, fake_llm, tools, two_pcs):
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    answer(auth_client, cid, asked["id"], option="2")
    drain_jobs()
    fake_llm.calls.clear()
    send(auth_client, cid, "thanks, which one did you pick and why did you ask me?")
    drain_jobs()
    call = next(c for c in fake_llm.calls if c[-1]["content"].startswith("thanks, which one"))
    history = "\n".join(str(m["content"]) for m in call)
    for part in ("Which device should I use?", "fits 2 of your devices", "Office PC", REQUEST):
        assert part in history, part
    # the next task of this chat: the planner knows the answer and the same question is not asked again
    tools.items.clear()
    fake_llm.calls.clear()
    fake_llm.json_reply = ambiguous_plan()
    send(auth_client, cid, "search the web for dogs, echo it and open spotify on the pc again")
    drain_jobs()
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]
    assert "question" not in assistants(auth_client, cid)[-1]["meta"]
    assert "Earlier in this chat you asked" in prompts(fake_llm, "planner of Elvin Ace")[0]


def test_a_lasting_preference_is_stored_and_settles_it_in_other_chats(auth_client, fake_llm, tools, two_pcs):
    from app.db.session import get_sessionmaker
    from app.services import lessons

    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    answer(auth_client, cid, asked["id"], text="always use my office PC for that")
    drain_jobs()
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]

    async def standing() -> list[Any]:
        async with get_sessionmaker()() as db:
            return await lessons.standing_instructions(db)

    rows = asyncio.run(standing())
    assert len(rows) == 1 and "Which device should I use?" in rows[0].content  # "that" still means something later
    tools.items.clear()
    _cid, reply = ask_about_the_pc(auth_client, fake_llm)  # a new chat
    assert "question" not in reply["meta"]
    assert tools.of("device.launch_app") == [{"device": "Office PC", "app": "spotify"}]


def test_an_answer_is_not_a_correction():
    from app.services import clarify, lessons

    question = clarify.new_question("device", "Which device should I use?", "Two fit.", [{"label": "A"},
                                                                                         {"label": "B"}],
                                    request="open it")
    assert "open it" in clarify.message_text(question)
    assert lessons.is_correction("no, it's the gaming pc", previous_reply="Which device should I use?")  # the trap
    # ... which learn_from_message does not fall into when the reply is a question (see test above: one memory only)


# ------------------------------------------------------------------------------------------------- limits
def test_limits(auth_client, fake_llm, tools, two_pcs, monkeypatch):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "clarify_questions_per_request", 0)
    _cid, reply = ask_about_the_pc(auth_client, fake_llm)
    assert "question" not in reply["meta"]  # switched off: the tool says itself what is unclear
    monkeypatch.setitem(LIMITS, "clarify_questions_per_request", 1)
    cid, asked = ask_about_the_pc(auth_client, fake_llm)
    add_devices("Kitchen PC", "Kitchen TV")
    fake_llm.json_reply = plan(step("s1", "device.launch_app", {"device": "kitchen", "app": "radio"}))
    answer(auth_client, cid, asked["id"], text="play the radio in the kitchen for the kids while I cook dinner tonight")
    drain_jobs()
    assert "question" not in assistants(auth_client, cid)[-1]["meta"]  # never a second question for one request


def test_the_confidence_threshold_is_editable(auth_client, fake_llm, tools, monkeypatch):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "clarify_confidence_pct", 10)
    fake_llm.json_reply = question_plan("What should the e-mail say?", 20)  # 20 % is sure enough now
    cid = new_chat(auth_client)
    send(auth_client, cid, "send an email to Priya about the meeting")
    drain_jobs()
    assert "question" not in assistants(auth_client, cid)[-1]["meta"]


# ------------------------------------------------------------------------------------------------- pure rules
@pytest.mark.parametrize("text,label", [
    ("the office one", "Office PC"), ("Office PC", "Office PC"), ("use my office pc please", "Office PC"),
    ("2", "Gaming PC"), ("the first one", "Office PC"), ("not the gaming one", "Office PC"),
    ("the pc", None), ("what's the weather?", None), ("open spotify on the office pc", None), ("both", None),
    ("the last one", "Gaming PC"), ("the one with the 3080", "Gaming PC"),
])
def test_matching_an_answer(text, label):
    from app.services import clarify

    options = [{"id": "1", "label": "Office PC", "description": "Windows"},
               {"id": "2", "label": "Gaming PC", "description": "Windows · RTX 3080"}]
    found = clarify.match_option(text, options)
    assert (found or {}).get("label") == label


@pytest.mark.parametrize("text,asked", [
    ("remind me to call mum", True), ("set a reminder for the dentist", True),
    ("can you remind me about the bill", True),
    ("remind me to take pills after lunch", False), ("remind me tomorrow to call mum", False),
    ("remind me to buy milk and open spotify", False), ("what are my reminders?", False),
])
def test_reminders_without_a_time(text, asked):
    from app.services import clarify

    assert clarify.reminder_without_time(text) is asked


@pytest.mark.parametrize("text,unsaid", [
    ("send an email to Priya", ("e-mail", "Priya")), ("please message Sam on WhatsApp", ("message", "Sam")),
    ("send Priya a quick message", ("message", "Priya")), ("email Priya that I'm late", None),
    ("write to my boss", ("message", "your boss")), ("email my report", None),
    ("send it to Sam", None), ("write me a message", None), ("send an email to bob@example.org saying hi", None),
])
def test_messages_without_a_text(text, unsaid):
    from app.services import clarify

    assert clarify.message_without_text(text) == unsaid


@pytest.mark.parametrize("value,expected", [(85, 0.85), ("40%", 0.4), (0.3, 0.3), ("low", 0.3), (None, None),
                                            ("?", None), (True, None), (-1, None)])
def test_confidence_spellings(value, expected):
    from app.services import clarify

    assert clarify.confidence_of(value) == expected


# ------------------------------------------------------------------------------------------------- background jobs
def test_a_background_job_asks_and_carries_on_with_the_answer(auth_client, fake_llm):
    from app.services import clarify

    seen: list[tuple[dict[str, Any], dict[str, Any]]] = []

    @clarify.answer_handler("test.retry")
    async def retry(ctx, state, given):
        await ctx.step("Trying it again…")
        seen.append((state, given))
        return {"ok": True, "text": f"It ran on {given['value'] or given['text']}."}

    cid = new_chat(auth_client)
    options = [{"label": "Office PC", "description": "online", "value": "dev-1"},
               {"label": "Gaming PC", "value": "dev-2"}]

    async def ask(**extra: Any) -> int | None:
        return await clarify.ask(cid, "Which device did you mean?", options,
                                 why="No device is called “my pc everydat”.", task_state={"task_id": 7},
                                 on_answer="test.retry", request="run ipconfig every day", key="scheduled:7", **extra)

    mid = asyncio.run(ask())
    assert mid and asyncio.run(ask()) == mid  # still open: not posted twice
    asked = assistants(auth_client, cid)[-1]
    assert asked["id"] == mid and "my pc everydat" in asked["content"]
    assert not {"state", "choices", "on_answer"} & set(asked["meta"]["question"])
    answer(auth_client, cid, mid, option="1")
    drain_jobs()
    assert seen == [({"task_id": 7}, {"option": "1", "label": "Office PC", "text": "Office PC", "value": "dev-1"})]
    reply = assistants(auth_client, cid)[-1]
    assert reply["content"] == "It ran on dev-1." and reply["status"] == "done"
    mid = asyncio.run(ask())  # answered: the same problem later may be asked about again
    send(auth_client, cid, "the gaming one")
    drain_jobs()
    assert seen[-1][1]["value"] == "dev-2" and assistants(auth_client, cid)[-1]["content"] == "It ran on dev-2."


def test_a_background_question_that_cannot_be_asked(auth_client, fake_llm, monkeypatch):
    from app.core.limits import LIMITS
    from app.services import clarify

    @clarify.answer_handler("test.broken")
    async def broken(ctx, state, given):
        raise RuntimeError("the disk is full")

    def ask(chat_id: int | None, options: list[Any], handler: str = "test.broken") -> int | None:
        return asyncio.run(clarify.ask(chat_id, "Which one?", options, why="Two fit.", task_state={},
                                       on_answer=handler))

    cid = new_chat(auth_client)
    assert ask(None, ["a", "b"]) is None and ask(10**8, ["a", "b"]) is None and ask(cid, ["a", "A"]) is None
    with pytest.raises(ValueError, match="no answer handler"):
        ask(cid, ["a", "b"], "test.unknown")
    mid = ask(cid, ["a", "b"])
    answer(auth_client, cid, mid, option="2")
    drain_jobs()
    reply = assistants(auth_client, cid)[-1]
    assert reply["status"] == "error" and "ran into a problem" in reply["content"]  # honest, and never run twice
    monkeypatch.setitem(LIMITS, "clarify_questions_per_request", 0)
    assert ask(cid, ["a", "b"]) is None
