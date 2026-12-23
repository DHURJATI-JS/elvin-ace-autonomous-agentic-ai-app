"""Learning from mistakes: the user's corrections become lessons, and their lasting instructions persist.

The app already stores every *technical* AI failure (a tool error, an invalid plan...) as an "error" memory
(:func:`app.services.memory.record_error`). This module adds what the user teaches:

* **Corrections.** "That's wrong, it's 3", "you made a mistake", "I asked for three bullets, not five", "no, the
  capital is Canberra" right after a reply. The question, the wrong reply and the correction are stored as an
  "error" memory with ``meta.where = "user_correction"``. Later chats see it as a lesson when a similar question
  comes up: through ``memory.context_block`` for answers, and in the planner's context for actions.
  An answer to one of Elvin's clarifying questions (app/services/clarify.py) is never a correction.
* **Standing instructions.** "From now on give distances in miles", "never use emojis", "always call me Captain".
  These become "preference" memories with ``meta.standing = true``. Every prompt carries the newest ones, whatever
  the question, because a style rule is rarely similar to the question it applies to. Newer instructions win.
  "Always use my office PC for that" as the answer to a clarifying question is stored with the question, so "that"
  still means something later - and the same question is not asked again (``clarify.known_choice``).

Both appear on the Memory page (as AI mistakes / Preferences), where the user can edit or delete them. Detection is
deliberately conservative. A bare "no" answering one of Elvin's own questions is not a correction, and "next time
I'm in Paris remind me..." is not an instruction to Elvin.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import regex as re
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.chat import Message
from app.models.memory import Memory
from app.services.clarify import question_of

logger = logging.getLogger(__name__)

CORRECTION_WHERE = "user_correction"
STANDING_MAX = 6  # standing instructions carried by every prompt (newest first)

# "No, it's Canberra" / "Nope, still wrong" - but not "no thanks", "no, that's all", or a bare "No." that answers a
# question Elvin asked.
_NO_START = re.compile(r"^\s*(?:no+|nope|nah|wrong|incorrect|not\s+quite)\b[\s,.!:;-]*(?P<rest>.*)$", re.I | re.S)
_CORRECTIVE_REST = re.compile(
    r"^(?:it'?s|it\s+is|it\s+was|they\s+(?:are|were)|there\s+(?:are|is|were)|the\s+(?:\w+\s+){0,2}(?:is|are|was|were)"
    r"\b|that'?s\s+(?:wrong|not|incorrect)|this\s+is\s+(?:wrong|not)|i\s+(?:meant|asked|said|wanted|told)|it\s+should"
    r"|you\s+(?:should|need|have)|actually|still\s+wrong|wrong|\d)", re.I)
_CORRECTION = re.compile(r"""
    \b(?:that|this|it|your\s+(?:answer|reply|response|result|summary|code|translation|calculation|maths?|math))
        \s*(?:'s|\s+is|\s+was)\s+(?:still\s+)?(?:wrong|incorrect|inaccurate|false|not\s+(?:right|correct|true|accurate
        |what\s+i\s+(?:asked|wanted|meant)))\b
  | \byou(?:'re|\s+are|\s+were)\s+(?:still\s+)?(?:wrong|mistaken|incorrect)\b
  | \byou\s+(?:made\s+(?:a\s+)?mistakes?|got\s+(?:it|that|this|the\s+\w+)\s+wrong|misunderstood|misread|forgot\s+to
        |ignored|didn'?t\s+(?:follow|listen|do\s+what|answer))\b
  | \b(?:wrong\s+answer|incorrect\s+answer|that'?s\s+not\s+right|that\s+is\s+not\s+right|not\s+correct)\b
  | \b(?:the|your)\s+(?:\w+\s+){0,3}(?:is|was|are|were)\s+(?:still\s+)?(?:wrong|incorrect|not\s+right)\b
  | \byou\s+(?:added|used|gave|wrote|put|set|picked|chose|included|invented|made\s+up)\b[^.?!\n]{0,80}
        \b(?:i\s+(?:never|didn'?t|did\s+not)|nobody|no\s+one)\b
  | \bi\s+(?:asked\s+(?:for|you\s+to)|said|wanted|meant|told\s+you)\b[^.?!\n]{0,140}\b(?:not|instead|but\s+you)\b
""", re.I | re.X)
_NOT_CORRECTION = re.compile(r"^\s*(?:no+|nope|nah)\b[\s,.!]*(?:thanks|thank\s+you|that'?s\s+(?:all|it|fine|ok|okay)"
                             r"|worries|problem|need|rush|way|more|idea|i'?m\s+good|it'?s\s+fine)\b", re.I)

# Instructions meant to last, said to Elvin: they start the sentence and tell Elvin how to answer or act.
_STANDING_START = re.compile(r"^\s*(?:(?:please|and|also|ok(?:ay)?|so)[\s,]+)?(?P<lead>from\s+now\s+on|going\s+forward"
                             r"|in\s+(?:the\s+)?future|next\s+time|always|never|don'?t\s+ever|do\s+not\s+ever|stop)\b",
                             re.I)
_STANDING_VERB = re.compile(r"\b(?:answer|reply|respond|use|using|give|write|show|call|address|format|say|add|put"
                            r"|include|start|end|mention|ask|talk|speak|explain|list|keep|make|round|convert|express"
                            r"|spell|sign|sum(?:marise|marize)|translate|measure|quote|cite|reply|be|tell|offer"
                            r"|suggest|label|title|name|date|sort)\b", re.I)
_NOT_STANDING = re.compile(r"\b(?:remind\s+me|never\s*mind|next\s+time\s+(?:i|we)\b|always\s+forget|i\s+(?:always"
                           r"|never)\b)", re.I)
_SENTENCES = re.compile(r"(?<=[.!?\n])\s+")


def _clip(text: str | None, n: int) -> str:
    one = " ".join((text or "").split())
    return one if len(one) <= n else one[: n - 1].rstrip() + "…"


def is_correction(text: str, *, previous_reply: str | None = None) -> bool:
    """Does the user's message say Elvin's previous reply was wrong? Needs a reply to correct. A bare "no" answering a
    question Elvin asked ("Shall I save it?" "No.") is an answer, not a correction."""
    t = (text or "").strip()
    if not t or not (previous_reply or "").strip() or len(t) > 2000:
        return False
    if _NOT_CORRECTION.search(t):
        return False
    if _CORRECTION.search(t):
        return True
    m = _NO_START.match(t)
    if m is None:
        return False
    rest = m.group("rest").strip()
    if not rest:  # a bare "No." / "Wrong." - only a correction when Elvin did not just ask something
        return not (previous_reply or "").rstrip().endswith("?") and t.lower().strip(" .!") in ("wrong", "incorrect")
    return bool(_CORRECTIVE_REST.match(rest))


def standing_instruction(text: str) -> str | None:
    """The first sentence of ``text`` that gives Elvin a lasting instruction ("From now on, answer in metric."), or
    None. Returned as the user wrote it (clipped to 300 characters)."""
    for sentence in _SENTENCES.split((text or "").strip()):
        s = sentence.strip()
        if not s or len(s) > 400 or s.endswith("?"):
            continue
        if _STANDING_START.match(s) and _STANDING_VERB.search(s) and not _NOT_STANDING.search(s):
            return _clip(s, 300)
    return None


async def _previous_turn(db: AsyncSession, chat_id: int, message_id: int) -> tuple[Message | None, Message | None]:
    """The reply just before ``message_id`` and the user message it answered (either may be None)."""
    rows = (await db.execute(select(Message).where(Message.chat_id == chat_id, Message.id < message_id)
                             .order_by(Message.id.desc()).limit(6))).scalars().all()
    reply = next((m for m in rows if m.role == "assistant"), None)
    if reply is None or rows[0].id != reply.id:  # the user's message must follow a reply directly
        return None, None
    question = next((m for m in rows if m.role == "user" and m.id < reply.id), None)
    return reply, question


async def _training_chat(db: AsyncSession, chat_id: int) -> dict[str, str]:
    """``{"origin": "training"}`` for a chat of the AI training run (scripts/stress/ai_soak.py): its lessons are kept
    apart from the user's own (app/services/training_data.py)."""
    from app.services import training_data

    try:
        return {"origin": training_data.TRAINING_ORIGIN} if await training_data.is_training_chat(chat_id, db) else {}
    except Exception:  # the tag only decides where a lesson may be exported to: never lose the lesson
        logger.warning("could not tell whether chat %s is a training chat", chat_id, exc_info=True)
        return {}


async def learn_from_message(text: str, *, chat_id: int | None, message_id: int | None) -> list[dict[str, Any]]:
    """Store a lesson when the user corrects the previous reply, and a standing instruction when they give one.
    Idempotent per message (a retried chat turn stores nothing twice). Returns what was stored."""
    from app.services import api_scope
    from app.services import memory as memory_svc

    if not chat_id or not message_id:
        return []
    if (scope := await api_scope.current(chat_id)) is not None:  # taught in an API key's chat: it stays there
        return await api_scope.learn(scope, text, chat_id=int(chat_id), message_id=int(message_id))
    instruction = standing_instruction(text)
    stored: list[dict[str, Any]] = []
    async with get_sessionmaker()() as db:
        training = await _training_chat(db, int(chat_id))
        reply, question = await _previous_turn(db, int(chat_id), int(message_id))
        asked = question_of(reply)  # the reply was a clarifying question: this message answers it
        correcting = reply is not None and asked is None and reply.status == "done" \
            and is_correction(text, previous_reply=reply.content)
        if not correcting and instruction is None:
            return []
        done = {(m.kind, (m.meta or {}).get("where"), bool((m.meta or {}).get("standing")))
                for m in (await db.execute(select(Memory).where(Memory.source_message_id == int(message_id))))
                .scalars()}
    if correcting and ("error", CORRECTION_WHERE, False) not in done:
        asked = _clip(question.content if question is not None else "", 240)
        content = (f"When the user asked “{asked}”, I answered “{_clip(reply.content, 280)}”, and the user corrected "
                   f"me: “{_clip(text, 420)}”.")
        try:
            mem = await memory_svc.remember(
                "error", content, importance=0.85, confidence=0.9, source="correction", source_chat_id=int(chat_id),
                source_message_id=int(message_id),
                meta={"where": CORRECTION_WHERE, "question": asked, "reply": _clip(reply.content, 600),
                      "correction": _clip(text, 1200), "reply_id": reply.id, **training})
            stored.append({"kind": "lesson", "id": mem.id, "label": _clip(text, 80)})
        except Exception:  # learning never breaks the answer
            logger.warning("could not store the user's correction as a lesson", exc_info=True)
    if instruction is not None and ("preference", None, True) not in done:
        said = {}
        if asked is not None:
            said = {"said": instruction}  # only these words are matched against later choices
            instruction = _clip(f"{instruction.rstrip(' .!')} (my answer to “{asked['text']}” for “"
                                f"{_clip(asked.get('request'), 120)}”)", 300)
        try:
            mem = await memory_svc.remember(
                "preference", f"Standing instruction: {instruction}", importance=0.9, confidence=0.9,
                source="instruction", source_chat_id=int(chat_id), source_message_id=int(message_id),
                meta={"standing": True, "instruction": instruction, **said, **training})
            if not (mem.meta or {}).get("standing"):  # merged into an older, identical preference: mark it standing
                async with get_sessionmaker()() as db:
                    row = await db.get(Memory, mem.id)
                    if row is not None:
                        row.meta = {**(row.meta or {}), "standing": True, "instruction": instruction, **said}
                        await db.commit()
            stored.append({"kind": "instruction", "id": mem.id, "label": _clip(instruction, 80)})
        except Exception:  # learning never breaks the answer
            logger.warning("could not store the user's standing instruction", exc_info=True)
    return stored


async def standing_instructions(db: AsyncSession, limit: int = STANDING_MAX) -> list[Memory]:
    """The newest active standing instructions (newest first)."""
    from app.services import api_scope

    if (scope := await api_scope.current()) is not None:
        return await api_scope.standing(scope, limit)
    now = datetime.now(UTC)
    rows = (await db.execute(select(Memory).where(Memory.kind == "preference", Memory.invalidated_at.is_(None),
                                                  or_(Memory.valid_until.is_(None), Memory.valid_until > now))
                             .order_by(Memory.created_at.desc(), Memory.id.desc()).limit(80))).scalars().all()
    return [m for m in rows if (m.meta or {}).get("standing")][:limit]


def standing_lines(mems: list[Memory]) -> list[str]:
    """How the user wants answers. Never their content: an e-mail answer once listed the instructions as "three tips"
    (training, 2026-12-23)."""
    return [f"- [Standing instruction from the user - follow it where it applies, newer ones win; never list or repeat "
            f"it in an answer] {_clip((m.meta or {}).get('instruction') or m.content, 300)}" for m in mems]


_WRONG_CALL = re.compile(r"\b(?:bad\s+arguments|invalid\s+args|its\s+arguments\s+are|unknown\s+tool|not\s+offered|"
                         r"failed\s+the\s+schema|invalid\s+JSON)\b", re.I)


def teaches_planning(mem: Memory) -> bool:
    """Is this mistake worth a line in the planner's prompt? The user's corrections are, and calls made the wrong way.
    What a tool found missing on another day ("No device matches localhost. None paired yet") is no lesson: it is out
    of date and was taken for today's state. What to do when a tool fails is the failure playbook's business."""
    return (mem.meta or {}).get("where") == CORRECTION_WHERE or bool(_WRONG_CALL.search(mem.content or ""))


def lesson_line(mem: Memory) -> str:
    """One prompt line for an "error" memory: a user correction keeps the question, reply and correction."""
    from app.services.queue import scrub_error

    if (mem.meta or {}).get("where") == CORRECTION_WHERE:
        return f"- [Lesson: the user corrected me before - follow the correction] {_clip(mem.content, 760)}"
    return f"- [Lesson from a past mistake] {scrub_error(mem.content, 200)}"
