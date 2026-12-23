"""Learning from mistakes (app/services/lessons.py): a correction of the previous reply becomes a lesson that later
chats and the planner see, and "from now on ..." becomes a standing instruction carried by every prompt.

Before this, only technical failures (tool errors, invalid plans) were stored as lessons. A user saying "that's
wrong, it's Canberra" taught the AI nothing, and the planner never read any lesson."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select

from app.db.session import get_sessionmaker
from app.models.chat import Chat, Message
from app.models.memory import Memory
from app.services import lessons, memory


@pytest.mark.parametrize("text", [
    "That's wrong, the capital of Australia is Canberra.",
    "No, it's Canberra, not Sydney.",
    "Nope, still wrong.",
    "You made a mistake: 17 x 23 is 391.",
    "you got the date wrong",
    "Your answer is incorrect - there are three r's in strawberry.",
    "I asked for three bullet points, not five.",
    "That is not what I asked for.",
    "Wrong.",
    "No, the answer is 42.",
    "The reminder time is wrong: 'in 2 hours' means two hours from now.",
    "You added a due date I never gave.",
    "Your calculation is wrong: 17 x 23 = 391.",
])
def test_corrections_are_recognised(text):
    assert lessons.is_correction(text, previous_reply="The capital of Australia is Sydney.")


@pytest.mark.parametrize(("text", "previous"), [
    ("No thanks.", "Shall I save it as a document?"),
    ("No.", "Do you want me to add a reminder?"),
    ("No, that's all for now", "Anything else?"),
    ("No worries!", "Sorry for the delay."),
    ("Is that right?", "It is 391."),
    ("What's the capital of France?", "Canberra."),
    ("Thanks, that was helpful", "Here you go."),
    ("Is the reminder time wrong?", "Done: reminder at 9:00."),
    ("My calculation was wrong yesterday, can you redo it?", "Sure."),
])
def test_answers_and_questions_are_not_corrections(text, previous):
    assert not lessons.is_correction(text, previous_reply=previous)


def test_a_correction_needs_a_reply_to_correct():
    assert not lessons.is_correction("That's wrong.", previous_reply="")


@pytest.mark.parametrize(("text", "expected"), [
    ("From now on, give distances in miles first.", "From now on, give distances in miles first."),
    ("Please always answer in exactly three bullet points.", "Please always answer in exactly three bullet points."),
    ("Thanks. Never use emojis in your replies.", "Never use emojis in your replies."),
    ("In future, call me Captain.", "In future, call me Captain."),
    ("Stop using American spelling.", "Stop using American spelling."),
])
def test_standing_instructions_are_recognised(text, expected):
    assert lessons.standing_instruction(text) == expected


@pytest.mark.parametrize("text", [
    "Next time I'm in Paris, remind me to visit the Louvre.",
    "I always forget my keys.",
    "Never mind.",
    "Always remind me to drink water at 3pm.",
    "Should you always use metric?",
    "What is the tallest mountain?",
])
def test_ordinary_messages_are_not_standing_instructions(text):
    assert lessons.standing_instruction(text) is None


async def _conversation(*turns: tuple[str, str]) -> tuple[int, list[int]]:
    async with get_sessionmaker()() as db:
        chat = Chat(title="lessons", message_count=len(turns))
        db.add(chat)
        await db.flush()
        ids = []
        for role, content in turns:
            msg = Message(chat_id=chat.id, role=role, content=content, status="done")
            db.add(msg)
            await db.flush()
            ids.append(msg.id)
        await db.commit()
        return chat.id, ids


async def _mems(message_id: int) -> list[Memory]:
    async with get_sessionmaker()() as db:
        return list((await db.execute(select(Memory).where(Memory.source_message_id == message_id))).scalars())


@pytest.fixture
def clean_memories(client):  # the client's lifespan creates the tables
    async def wipe() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(Memory).where(Memory.source.in_(("correction", "instruction"))))
            await db.commit()

    asyncio.run(wipe())
    yield
    asyncio.run(wipe())


def test_a_correction_becomes_a_lesson_once(clean_memories):
    correction = "That's wrong, the capital of Australia is Canberra, not Sydney."
    chat_id, ids = asyncio.run(_conversation(("user", "What is the capital of Australia?"),
                                             ("assistant", "The capital of Australia is Sydney."),
                                             ("user", correction)))
    stored = asyncio.run(lessons.learn_from_message(correction, chat_id=chat_id, message_id=ids[2]))
    assert [s["kind"] for s in stored] == ["lesson"]
    again = asyncio.run(lessons.learn_from_message(correction, chat_id=chat_id, message_id=ids[2]))
    assert again == []  # a retried chat turn stores nothing twice
    [mem] = asyncio.run(_mems(ids[2]))
    assert mem.kind == "error" and mem.meta["where"] == lessons.CORRECTION_WHERE
    assert "capital of Australia" in mem.meta["question"] and "Sydney" in mem.meta["reply"]
    line = lessons.lesson_line(mem)
    assert line.startswith("- [Lesson: the user corrected me before") and "Canberra" in line


def test_a_standing_instruction_is_carried_by_every_prompt(clean_memories):
    text = "From now on, give distances in miles first."
    chat_id, ids = asyncio.run(_conversation(("user", "How far is the Moon?"),
                                             ("assistant", "About 384,400 km."), ("user", text)))
    stored = asyncio.run(lessons.learn_from_message(text, chat_id=chat_id, message_id=ids[2]))
    assert [s["kind"] for s in stored] == ["instruction"]

    async def block(query: str) -> str:
        async with get_sessionmaker()() as db:
            return await memory.context_block(db, query, chat_id=chat_id)

    for query in ("What's a good pasta recipe?", "How far is Mars from the Sun?"):  # unrelated questions too
        assert "Standing instruction from the user" in asyncio.run(block(query))
        assert "miles first" in asyncio.run(block(query))
    # how to answer, never what to say: an e-mail answer listed the instructions as "three tips" (training, 2026-12-23)
    assert "never list or repeat it in an answer" in asyncio.run(block("Write a short e-mail"))


def test_nothing_is_learned_without_a_reply_or_from_an_answer_to_elvins_question(clean_memories):
    chat_id, ids = asyncio.run(_conversation(("user", "That's wrong.")))  # nothing to correct yet
    assert asyncio.run(lessons.learn_from_message("That's wrong.", chat_id=chat_id, message_id=ids[0])) == []
    chat_id, ids = asyncio.run(_conversation(("user", "Make a note: buy milk"),
                                             ("assistant", "Shall I also add a reminder?"), ("user", "No.")))
    assert asyncio.run(lessons.learn_from_message("No.", chat_id=chat_id, message_id=ids[2])) == []


def test_the_planner_reads_standing_instructions_and_lessons(clean_memories):
    """The planner's context said "About the user" but left every lesson out."""
    from app.services import planner

    text = "From now on, never add a due date to a to-do unless I give one."
    chat_id, ids = asyncio.run(_conversation(("user", "add a todo: call the bank"),
                                             ("assistant", "Added “call the bank”, due tomorrow."), ("user", text)))
    asyncio.run(lessons.learn_from_message(text, chat_id=chat_id, message_id=ids[2]))

    from types import SimpleNamespace

    # answered: no task-pattern write next to the memory reads (SQLite then says "database is locked" now and then)
    run = SimpleNamespace(memory_block="", pattern_id=None, candidates=[], knowledge_block="", clarified="",
                          answered=True, user_message_id=None)
    intent = planner.detect_intents("add a todo: renew passport")
    asyncio.run(planner._gather_context(run, "add a todo: renew passport", intent, chat_id))
    assert "never add a due date" in run.memory_block and "Standing instruction" in run.memory_block


@pytest.mark.parametrize(("text", "expected"), [
    ("What is the capital of Australia?", False),
    ("Write a haiku about autumn.", False),
    ("What's on my schedule today?", True),
    ("Do I have anything due tomorrow?", True),
    ("Plan my week please", True),
    ("Show my reminders", True),
])
def test_upcoming_items_are_only_given_when_the_message_is_about_the_schedule(text, expected):
    """AI soak test: "what is the capital of Australia?" got "you have a to-do due tomorrow" tacked on."""
    from app.services.agent import asks_about_schedule

    assert asks_about_schedule(text) is expected


def test_what_was_missing_another_day_is_no_lesson_for_a_plan():
    """Live, 2026-12-20: "No device matches localhost. Paired devices: none paired yet" of last week was told as the
    state of today."""
    from app.models.memory import Memory
    from app.services import lessons

    def mistake(content: str, where: str) -> bool:
        return lessons.teaches_planning(Memory(kind="error", content=content, meta={"where": where}))

    assert not mistake("tool:device.launch_app: No device matches “localhost”. Paired devices: none paired yet.",
                       "tool:device.launch_app")
    assert mistake("planner.plan: invalid args for browser.read: {} - its arguments are: tab (string)", "planner.plan")
    assert mistake("That's wrong: the pyramids are in Giza", lessons.CORRECTION_WHERE)
