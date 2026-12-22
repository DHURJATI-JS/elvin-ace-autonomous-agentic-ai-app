"""Clarifying questions: one short poll when Elvin really cannot decide and a wrong guess would matter.

The planner asks (app/services/planner.py, section "Clarifying questions") when

* several targets match: two devices, two contacts with that name, several files called the same - or a device name
  matches none (a typo: "my pc everydat");
* a detail only the user knows is missing, or the request could mean two different actions (the model says so in its
  plan: ``question``), or the model rates its own plan below LIMITS["clarify_confidence_pct"] (``confidence``).

It never asks what a tool can find out, and never about style or other trivia (:func:`not_worth_asking`). At most
LIMITS["clarify_questions_per_request"] question(s) per request.

The question lives on the assistant message as ``meta.question``::

    {"id", "kind", "key", "text", "why", "request", "options": [{"id": "1", "label", "description"}],
     "status": "open" | "answered" | "dropped", "answer": {"option", "label", "text", "message_id"},
     "user_id", "asked_at", "state": {...the saved task...}, "choices": {"1": <what option 1 changes>}}

``state`` and ``choices`` stay on the server (:func:`public_meta`). The user picks an option, writes their own
explanation ("Other") or simply answers in the chat ("the office one"). Their answer is an ordinary user message with
``meta.answer_to = {"message_id", "question_id", "option"}``; the chat turn that answers it finds the saved task and
carries on (``planner._resume_question``). The question, the reason and the answer stay in the conversation, later
requests in that chat get them as context (:func:`earlier_block`), and an answer such as "always use my office PC for
that" becomes a standing instruction (app/services/lessons.py) that settles the same question next time
(:func:`known_choice`).

**Asking from anywhere** (a background job that cannot fix a problem itself): :func:`ask` posts the same poll card
in a chat and saves ``task_state`` with it; the handler named by ``on_answer`` gets that state and the answer, and
carries on. Example - a scheduled action whose device name matched nothing asks which device was meant, then runs
again::

    from app.services import clarify

    @clarify.answer_handler("scheduled.retry")
    async def _retry(ctx, state, answer):            # in the chat turn of the answer: ctx.step(...) shows progress
        device = answer["value"] or answer["text"]   # the picked option's value, or the user's own words
        result = await run_again(state["task_id"], device=device)
        return {"ok": result["ok"], "text": f"It ran on {device}." if result["ok"] else result["error"]}

    message_id = await clarify.ask(
        task.chat_id, "Which device did you mean?",
        [{"label": "Office PC", "description": "online", "value": "Office PC"},
         {"label": "Gaming PC", "value": "Gaming PC"}],
        why="“Run ipconfig” could not run: no device is called “my pc everydat”.",
        task_state={"task_id": task.id}, on_answer="scheduled.retry",
        request=task.title, key=f"scheduled:{task.id}", user_id=task.user_id)
    if message_id is None:  # no chat, or questions are switched off: report the failure as before
        ...

The handler returns the reply: text (Markdown) or ``{"ok", "text", "artifacts"?, "cards"?}``. It must say honestly
what happened; an exception becomes an honest error reply. Register it at import time in a module the app loads at
startup (like ``job_handler``). ``task_state`` must be JSON-serialisable; it is stored encrypted and never sent to a
browser. While a question with the same ``key`` is still open in that chat, :func:`ask` does not post a second one.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import regex
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.chat import Message

logger = logging.getLogger(__name__)

OPEN, ANSWERED, DROPPED = "open", "answered", "dropped"
OPTIONS_MIN, OPTIONS_MAX = 2, 4
TEXT_CHARS, WHY_CHARS, LABEL_CHARS, DESCRIPTION_CHARS = 200, 300, 80, 140
#: Longest "Other" explanation.
ANSWER_CHARS = 1000
#: A question stays answerable from the chat box ("the office one") for this many messages; its card always is.
LOOK_BACK = 8
#: Answered questions of this chat that later requests carry as context.
EARLIER_MAX = 3
EARLIER_MESSAGES = 60
#: Never sent to a client: the saved task and what each option changes in it.
PRIVATE_KEYS = ("state", "choices", "user_id", "on_answer")


def clip(text: Any, limit: int) -> str:
    one = " ".join(str(text or "").split())
    return one if len(one) <= limit else one[: limit - 1].rstrip() + "…"


# ------------------------------------------------------------------------------------------------ the question
def new_question(kind: str, text: str, why: str, options: list[dict[str, Any]], *, request: str,
                 key: str = "", index: int = 0) -> dict[str, Any]:
    """A question to ask now. ``options``: ``{"label", "description"?, "value"?}`` (``value``: what picking it changes
    in the saved task, see ``planner._apply_choice``); ``key`` names the ambiguity ("device", "contact:priya") so an
    earlier answer can settle it; ``index`` is the step that waits for the answer."""
    shown, choices = [], {}
    for number, option in enumerate(options[:OPTIONS_MAX], 1):
        oid = str(number)
        shown.append({"id": oid, "label": clip(option.get("label"), LABEL_CHARS),
                      "description": clip(option.get("description"), DESCRIPTION_CHARS)})
        if option.get("value") is not None:
            choices[oid] = option["value"]
    return {"id": uuid.uuid4().hex[:16], "kind": kind, "key": key, "text": clip(text, TEXT_CHARS),
            "why": clip(why, WHY_CHARS), "request": clip(request, 400), "options": shown, "choices": choices,
            "status": OPEN, "asked_at": datetime.now(UTC).isoformat(), "index": index}


def question_of(message: Message | None) -> dict[str, Any] | None:
    """The clarifying question an assistant message asks, or None."""
    meta = message.meta if message is not None and isinstance(message.meta, dict) else {}
    question = meta.get("question")
    return question if isinstance(question, dict) and question.get("id") and question.get("text") else None


def public_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Message meta as clients see it: a question without its saved task."""
    meta = meta or {}
    question = meta.get("question")
    if not isinstance(question, dict):
        return meta
    return {**meta, "question": {k: v for k, v in question.items() if k not in PRIVATE_KEYS}}


def message_text(question: dict[str, Any]) -> str:
    """What the assistant message says: the question, why it is asked, the options and what it is for. It stays in
    the conversation, so the model still knows all of it later - and it can be answered where no card is shown (the
    terminal, the browser's AI panel, a voice chat)."""
    options = " · ".join(o["label"] for o in question.get("options") or [])
    return (f"**{question['text']}**\n\n{question['why']}\n\n_{options} - or tell me in your own words._\n\n"
            f"As soon as you answer I carry on with: “{clip(question['request'], 240)}”")


# ------------------------------------------------------------------------------------- the model's own question
#: Added to the planner's JSON plan (lenient: checked by :func:`from_model`, a slip must never cost the plan).
PLAN_FIELDS: dict[str, Any] = {
    "confidence": {"type": ["number", "string", "null"]},
    "question": {"type": ["object", "string", "null"]},
}

#: What a tool can find out (never asked).
_FINDABLE = regex.compile(
    r"\b(?:which|what)\s+(?:is\s+(?:the|your)\s+)?(?:window|tab|button|process(?:es)?|coordinates?|position|"
    r"(?:file|folder|full|exact|project)\s+path|path|file\s+name|ip(?:\s+address)?|url|web\s+address|"
    r"operating\s+system|version|current\s+\w+|time|date|day|weather|temperature|price)\b"
    r"|\bwhere\s+(?:is|are|can\s+i\s+find)\s+(?:the|your)\s+(?:\w+\s+){0,2}(?:file|folder|window|button|app|document)s?\b"
    r"|\b(?:is|are)\s+(?:the|your)\s+(?:\w+\s+){1,3}(?:online|open|installed|connected|running|paired)\b"
    r"|\bdo\s+you\s+have\s+(?:the\s+)?(?:\w+\s+){1,3}(?:installed|open|running)\b", regex.I)
#: Style and other details with a sensible default (never asked).
_TRIVIA = regex.compile(
    r"\b(?:tone|style|font|formatting|format|layout|theme|template|emojis?|greeting|sign-?off|formal|casual|"
    r"colou?r\s+(?:scheme|palette|theme)|aspect\s+ratio|resolution|title|caption|subject\s+line|file\s+name|"
    r"how\s+(?:long|detailed|short)|how\s+many\s+(?:words|slides|pages|paragraphs|bullets?|points|sentences|images|"
    r"rows|columns|results|options|ideas|examples))\b"
    r"|\b(?:anything\s+else|shall\s+i\s+(?:start|proceed|continue|go\s+ahead)|are\s+you\s+sure|ready\s+to)\b", regex.I)
ASKS_DEVICE = regex.compile(r"\b(?:which|what)\s+(?:of\s+your\s+)?(?:device|pc|computer|laptop|machine)s?\b|"
                            r"\bon\s+which\s+(?:device|pc|computer|laptop|machine)\b", regex.I)
_NO_ANSWER_LABEL = regex.compile(r"^(?:other|others|something\s+else|none(?:\s+of\s+(?:these|the\s+above))?|not\s+sure|"
                                 r"i\s+don'?t\s+know|unknown|n/?a|any|custom|specify)\b", regex.I)


def confidence_of(value: Any) -> float | None:
    """The model's confidence as 0..1 ("85", 85, "85%", 0.85 and "high" / "low" are understood)."""
    words = {"very low": 0.1, "low": 0.3, "medium": 0.6, "high": 0.85, "very high": 0.95}
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip().lower().rstrip("%").strip()
        if text in words:
            return words[text]
        try:
            value = float(text)
        except ValueError:
            return None
    number = float(value)
    if number != number or number < 0:  # NaN / nonsense
        return None
    return min(1.0, number / 100 if number > 1 else number)


def from_model(raw: Any) -> dict[str, Any] | None:
    """The question inside a plan, tidied: ``{"text", "why", "options": [{"label", "description"}]}``; None when it is
    not a usable poll (no text, fewer than two concrete and different options)."""
    if not isinstance(raw, dict):
        return None
    text = clip(raw.get("text") or raw.get("question"), TEXT_CHARS)
    if len(text) < 6:
        return None
    options, seen = [], set()
    for item in raw.get("options") if isinstance(raw.get("options"), list) else []:
        label = item.get("label") or item.get("text") or item.get("name") if isinstance(item, dict) else item
        label = clip(label, LABEL_CHARS) if isinstance(label, (str, int, float)) else ""
        norm = " ".join(_words(label))
        if not norm or norm in seen or _NO_ANSWER_LABEL.match(label):
            continue  # "Other" is always on the card: never one of the concrete options
        seen.add(norm)
        options.append({"label": label,
                        "description": clip(item.get("description") if isinstance(item, dict) else "",
                                             DESCRIPTION_CHARS)})
    if len(options) < OPTIONS_MIN:
        return None
    why = clip(raw.get("why") or raw.get("reason"), WHY_CHARS)
    return {"text": text if text.endswith("?") else f"{text.rstrip('.:')}?", "why": why,
            "options": options[:OPTIONS_MAX]}


def not_worth_asking(text: str) -> str | None:
    """Why a question is not asked: a tool can find the answer, or it is a detail with a sensible default."""
    if _FINDABLE.search(text or ""):
        return "a tool can find that out"
    if _TRIVIA.search(text or ""):
        return "that has a sensible default"
    return None


# ------------------------------------------------------------------------------- details a request needs (rules)
_POLITELY = (r"^\s*(?:(?:hey|hi|ok(?:ay)?)\s+(?:elvin|ace)[\s,!.]+)?(?:please\s+|pls\s+)?"
             r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|i\s+(?:want|need|would\s+like)\s+(?:you\s+)?to\s+)?")
#: Names who it is for and nothing else: "send an email to Priya", "message Sam on WhatsApp".
_NO_CONTENT = regex.compile(
    _POLITELY + r"(?:(?:send|write|draft|compose)\s+(?:an?\s+|the\s+|my\s+)?(?:new\s+|quick\s+|short\s+)?"
    r"(?P<what>e-?mail|mail|message|whatsapp(?:\s+message)?|telegram(?:\s+message)?|text(?:\s+message)?)\s+to|"
    r"write\s+to|(?P<verb>e-?mail|message|text|whatsapp))\s+(?P<who>[^.?!,;:\n]{1,60}?)"
    r"(?:\s+(?:on|via|by|over)\s+(?:whatsapp|telegram|e-?mail))?(?:\s+(?:please|for\s+me))*\s*[.!?]*\s*$", regex.I)
_NO_CONTENT_2 = regex.compile(  # the same the other way round: "send Priya an email"
    _POLITELY + r"(?:send|write)\s+(?P<who>[^.?!,;:\n]{1,60}?)\s+(?:an?\s+)(?:new\s+|quick\s+|short\s+)?"
    r"(?P<what>e-?mail|mail|message|whatsapp(?:\s+message)?|telegram(?:\s+message)?|text(?:\s+message)?)"
    r"(?:\s+(?:please|for\s+me))*\s*[.!?]*\s*$", regex.I)
#: The "who" also says what ("Priya that I'm late"), or points at something said before ("it", "them all").
_HAS_CONTENT = regex.compile(r"\b(?:that|about|saying|says?|asking|ask|telling|tell|with|regarding|re|and|because|if|"
                             r"it|this|all|everyone|back|when|to)\b|[\"“”]", regex.I)
#: "my boss" is a person, "my report" is what to send (then who it is for is missing: not asked here).
_MINE = regex.compile(r"^(?:my|our)\s+(?!(?:\w+\s+)?(?:boss|manager|m[ou]m|mother|dad|father|parents?|wife|husband|"
                      r"partner|girlfriend|boyfriend|fianc[eé]e?|brother|sister|son|daughter|cousin|uncle|aunt|"
                      r"grandma|grandpa|friends?|landlord|landlady|doctor|dentist|teacher|professor|tutor|lawyer|"
                      r"accountant|colleagues?|co-?workers?|neighbou?rs?|flatmates?|roommates?|team|clients?|"
                      r"customers?|assistant)\b)", regex.I)
_REMIND = regex.compile(_POLITELY + r"(?:remind\s+me\s+(?:to|about|of|that)|(?:set|create|add|make)\s+(?:up\s+)?"
                        r"(?:me\s+)?(?:an?\s+)?(?:new\s+)?reminder\s+(?:to|for|about))\s+\S", regex.I)
#: Any hint of when ("after lunch", "before the meeting"): the model reads it, nothing is asked.
_TIMEISH = regex.compile(
    r"\d|\b(?:today|tonight|tomorrow|morning|noon|afternoon|evening|night|midnight|later|soon|after|before|until|till|"
    r"when(?:ever)?|by|once|every|each|daily|weekly|hourly|monthly|hours?|minutes?|mins?|days?|weeks?|months?|next|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?|weekends?|o'?clock|while|as\s+soon\s+as)\b", regex.I)
_AND_ALSO = regex.compile(r"\b(?:and|then)\s+(?:then\s+|also\s+)?(?:open|send|play|search|create|make|start|turn|show|"
                          r"find|write|draft|e-?mail|add|tell|set)\b", regex.I)


def message_without_text(request: str) -> tuple[str, str] | None:
    """("e-mail", "Priya") for "send an email to Priya": who it is for, but not a word about what it should say."""
    m = _NO_CONTENT.match(request or "") or _NO_CONTENT_2.match(request or "")
    who = m.group("who").strip() if m is not None else ""
    if m is None or _HAS_CONTENT.search(who) or _MINE.match(who) or who.lower() in ("me", "us", "myself"):
        return None
    how = str(m.group("what") or m.groupdict().get("verb") or "").lower()
    return "e-mail" if "mail" in how else "message", regex.sub(r"(?i)^my\s", "your ", who)


def reminder_without_time(request: str) -> bool:
    """"Remind me to call mum": nothing in it hints at when (and it asks for nothing else)."""
    text = request or ""
    return bool(len(text) <= 300 and _REMIND.match(text) and not _TIMEISH.search(text) and not _AND_ALSO.search(text))


# ------------------------------------------------------------------------------------------ matching an answer
_WORD = regex.compile(r"[\p{L}\p{N}]+")
_FILLER = frozenset(_WORD.findall(
    "a an the one ones this that these those it its my our your his her their please pls thanks thank you use using "
    "used on in at to of from with for by is are be was and or i im id d m s ll want would like prefer pick choose "
    "select take go do just then so ok okay yes yeah yep sure option number answer mean meant let lets us me always "
    "every time now here open should"))
_ORDINALS = {"1": 1, "first": 1, "1st": 1, "2": 2, "second": 2, "2nd": 2, "3": 3, "third": 3, "3rd": 3, "4": 4,
             "fourth": 4, "4th": 4}
_ORDINAL = regex.compile(r"^\s*(?:the\s+|option\s+|number\s+|no\.?\s*|#\s*)*(?P<n>[1-4]|first|1st|second|2nd|third|3rd|"
                         r"fourth|4th|last)(?:\s+(?:one|option))?\s*(?:please)?[\s.!)]*$", regex.I)
_NEGATED = regex.compile(r"\b(?:not|never|don'?t|doesn'?t|isn'?t|no\s+longer|except|but\s+not|other\s+than|avoid|"
                         r"anything\s+but)\b", regex.I)
_YES = regex.compile(r"^\s*(?:yes|yeah|yep|yup|sure|ok(?:ay)?|correct|right|exactly|go\s+ahead|do\s+(?:it|that)|"
                     r"please\s+do)\b(?:[\s,]+(?:please|do\s+(?:it|that)|go\s+ahead|that'?s\s+(?:right|it)|correct|exactly))*[\s.!]*$",
                     regex.I)
_NO = regex.compile(r"^\s*(?:no|nope|nah)\b(?:[\s,]+(?:just\s+answer(?:\s+me)?|don'?t(?:\s+do\s+(?:it|that))?))?"
                    r"[\s.!]*$", regex.I)
_DROP = regex.compile(
    r"^\s*(?:never\s*mind|nvm|forget\s+(?:it|that|about\s+(?:it|that))|cancel(?:\s+(?:it|that|this))?|stop(?:\s+it)?|"
    r"leave\s+it|drop\s+it|skip\s+(?:it|that)|don'?t\s+bother|no(?:pe)?[\s,]+(?:thanks|thank\s+you|never\s*mind|"
    r"forget\s+it|leave\s+it|cancel))(?:[\s,]+(?:please|thanks|thank\s+you|then))*[\s.!]*$", regex.I)


def _words(text: Any) -> list[str]:
    return [w.lower() for w in _WORD.findall(str(text or ""))]


def drops_task(text: str) -> bool:
    """"Never mind" / "forget it": the user no longer wants the task."""
    return bool(_DROP.match(text or ""))


def _named(words: set[str], options: list[dict[str, Any]], *, descriptions: bool = False) -> list[dict[str, Any]]:
    """The option(s) these words name best: most of the option's own words, at least one of which is not shared by
    every option ("pc" names neither of "Office PC" and "Gaming PC")."""
    own = [set(_words(o["label"])) | (set(_words(o.get("description"))) if descriptions else set()) for o in options]
    shared = set.intersection(*own) if own else set()
    scores = [len(words & tokens) if (words & tokens) - shared else 0 for tokens in own]
    best = max(scores, default=0)
    return [o for o, score in zip(options, scores, strict=True) if best and score == best]


def match_option(text: str, options: list[dict[str, Any]], *, kind: str = "") -> dict[str, Any] | None:
    """The option a free-text answer clearly means, or None: its label, its number ("2", "the second one"), or words
    that only fit one option and say nothing else ("the office one"). "Not the gaming one" of two options means the
    other. Anything that adds its own information is an explanation, not a pick: None."""
    raw = " ".join(str(text or "").split())
    if not raw or not options or len(raw) > 200:
        return None
    normal = _words(raw)
    for option in options:
        if normal == _words(option["label"]):
            return option
    if kind == "confirm" and len(options) >= 2:
        if _YES.match(raw):
            return options[0]
        if _NO.match(raw):
            return options[1]
    labels_with = [o for o in options if len(normal) == 1 and normal[0] in _words(o["label"])]
    if len(labels_with) == 1:  # "2" means "2 days" before it means the second option
        return labels_with[0]
    m = _ORDINAL.match(raw)
    if m:
        word = m.group("n").lower()
        position = len(options) if word == "last" else _ORDINALS[word]
        return options[position - 1] if position <= len(options) else None
    negated = bool(_NEGATED.search(raw))
    content = {w for w in normal if w not in _FILLER}
    if negated:
        content -= set(_words(" ".join(_NEGATED.findall(raw)))) | {"t", "no", "but"}
    if not content:
        return None
    for with_descriptions in (False, True):
        named = _named(content, options, descriptions=with_descriptions)
        if not named:
            continue
        if negated:
            rest = [o for o in options if o not in named]
            return rest[0] if len(named) >= 1 and len(rest) == 1 else None
        if len(named) != 1:
            return None
        own = set(_words(named[0]["label"])) | set(_words(named[0].get("description")))
        if content <= own:
            return named[0]
    return None


def mentioned_option(text: str, options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one option a longer sentence names ("always use my office PC for that", "never on my gaming pc")."""
    words = {w for w in _words(text) if w not in _FILLER}
    named = _named(words, options)
    if _NEGATED.search(text or "") and named:
        rest = [o for o in options if o not in named]
        return rest[0] if len(rest) == 1 else None
    return named[0] if len(named) == 1 else None


# ------------------------------------------------------------------------------------- what the model is told
def context_block(question: dict[str, Any], answer: dict[str, Any], *, request: str, done: list[str]) -> str:
    """The whole story for the model that carries on: the original request, what was done, the question, why it was
    asked, and the answer."""
    options = "; ".join(o["label"] for o in question.get("options") or [])
    said = clip(answer.get("text") or answer.get("label"), ANSWER_CHARS)
    how = "picked from your options" if answer.get("option") else "in the user's own words"
    lines = ["## The user answered your question - carry on with the original request",
             f"Original request: “{clip(request, 1200)}”",
             "Done before you asked:" + ("\n" + "\n".join(done) if done else " nothing yet."),
             f"You asked: “{question['text']}”" + (f" (options: {options})" if options else ""),
             f"Why you asked: {question['why']}",
             f"The user's answer ({how}): “{said}”",
             "Use this answer to finish the original request. Do not ask this again."]
    return "\n".join(lines)


def _exchange_line(question: dict[str, Any]) -> str:
    answer = question.get("answer") or {}
    said = clip(answer.get("text") or answer.get("label"), 240)
    return (f"- For “{clip(question.get('request'), 160)}” you asked “{question['text']}” "
            f"({clip(question['why'], 160)}) - the user answered: “{said}”")


async def _answered(db: AsyncSession, chat_id: int, before_id: int | None) -> list[dict[str, Any]]:
    """The newest answered questions of a chat (newest first)."""
    stmt = select(Message.meta).where(Message.chat_id == chat_id, Message.role == "assistant")
    if before_id:
        stmt = stmt.where(Message.id < before_id)
    metas = (await db.execute(stmt.order_by(Message.id.desc()).limit(EARLIER_MESSAGES))).scalars().all()
    found = [m["question"] for m in metas if isinstance(m, dict) and isinstance(m.get("question"), dict)]
    return [q for q in found if q.get("status") == ANSWERED and q.get("text")][:EARLIER_MAX]


async def earlier_block(chat_id: int, before_id: int | None) -> str:
    """Questions answered earlier in this chat, for the planner of a later request ("" when there are none)."""
    async with get_sessionmaker()() as db:
        answered = await _answered(db, chat_id, before_id)
        await db.commit()
    if not answered:
        return ""
    return ("Earlier in this chat you asked the user and they answered - use it and do not ask the same again:\n"
            + "\n".join(_exchange_line(q) for q in reversed(answered)))


async def known_choice(key: str, options: list[dict[str, Any]], *, chat_id: int, before_id: int | None,
                       standing: bool = True) -> tuple[dict[str, Any], str] | None:
    """The option that is settled already - ``(option, how it is known)``: the user's answer to the same question
    earlier in this chat, else (``standing``) a standing instruction ("always use my office PC for that"). None: ask."""
    from app.services import lessons

    async with get_sessionmaker()() as db:
        answered = await _answered(db, chat_id, before_id)
        instructions = await lessons.standing_instructions(db) if standing else []
        await db.commit()
    for question in answered:
        if question.get("key") != key:
            continue
        answer = question.get("answer") or {}
        said = str(answer.get("label") or answer.get("text") or "")
        picked = match_option(said, options) or mentioned_option(said, options)
        if picked is not None:
            return picked, "as you answered earlier in this chat"
    for mem in instructions:  # newest first; only the user's own words count, not the question they answered
        meta = mem.meta or {}
        picked = mentioned_option(str(meta.get("said") or meta.get("instruction") or mem.content), options)
        if picked is not None:
            return picked, "as you told me to"
    return None


def with_answer(request: str, answer: str) -> str:
    """The request with what the user added, as one sentence a planner (or a parser of times and names) can read:
    "remind me to call mum - tomorrow at 9"."""
    return f"{str(request or '').rstrip(' .!?,;:')} - {str(answer or '').strip()}"


# --------------------------------------------------------------------------------------------- answering
@dataclass
class Answered:
    """A clarifying question with the answer that was just given."""

    message_id: int
    question: dict[str, Any]
    answer: dict[str, Any] = field(default_factory=dict)
    dropped: bool = False


def option_of(question: dict[str, Any], option_id: Any) -> dict[str, Any] | None:
    return next((o for o in question.get("options") or [] if o.get("id") == str(option_id or "")), None)


def answer_dict(question: dict[str, Any], *, option_id: str | None = None, text: str = "") -> dict[str, Any]:
    """``{"option", "label", "text"}``: a picked option, or the user's own words (mapped to an option when they
    clearly mean one)."""
    said = str(text or "").strip()[:ANSWER_CHARS]
    option = option_of(question, option_id) if option_id else match_option(said, question.get("options") or [],
                                                                           kind=question.get("kind") or "")
    return {"option": option["id"] if option else None, "label": option["label"] if option else None,
            "text": said or (option["label"] if option else "")}


async def locked_message(db: AsyncSession, message_id: int) -> Message | None:
    """The message row, locked until this transaction ends (PostgreSQL) and read fresh: of two answers sent at the
    same moment, the second sees that the question is answered."""
    return (await db.execute(select(Message).where(Message.id == message_id).with_for_update()
                             .execution_options(populate_existing=True))).scalar_one_or_none()


def settle(message: Message, answer: dict[str, Any], *, status: str = ANSWERED) -> bool:
    """Write the answer on the question (in the caller's transaction). False: it was not open any more."""
    question = question_of(message)
    if question is None or question.get("status") != OPEN:
        return False
    message.meta = {**(message.meta or {}), "question": {**question, "status": status, "answer": answer,
                                                         "answered_at": datetime.now(UTC).isoformat()}}
    return True


def reopen(message: Message, question_id: str) -> None:
    """The answer could not be processed (its reply never started): the question can be answered again."""
    question = question_of(message)
    if question is not None and question.get("id") == question_id:
        kept = {k: v for k, v in question.items() if k not in ("answer", "answered_at")}
        message.meta = {**(message.meta or {}), "question": {**kept, "status": OPEN}}


async def open_question(db: AsyncSession, chat_id: int, before_id: int) -> tuple[Message, bool] | None:
    """The newest question of the chat that still waits for an answer, among the last messages before ``before_id`` -
    and whether it is the very last message before it."""
    rows = (await db.execute(select(Message).where(Message.chat_id == chat_id, Message.id < before_id)
                             .order_by(Message.id.desc()).limit(LOOK_BACK))).scalars().all()
    for position, message in enumerate(rows):
        question = question_of(message) if message.role == "assistant" else None
        if question is not None and question.get("status") == OPEN:
            return message, position == 0
    return None


# ------------------------------------------------------------------------------------- asking from anywhere
#: ``await handler(ctx, task_state, answer)`` -> the reply (text, or {"ok", "text", "artifacts"?, "cards"?}).
#: ``answer``: {"option": "1" | None, "label": str | None, "text": str, "value": the picked option's value | None}.
AnswerHandler = Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[Any]]
_HANDLERS: dict[str, AnswerHandler] = {}


def answer_handler(name: str) -> Callable[[AnswerHandler], AnswerHandler]:
    """Register the function that carries on after :func:`ask` (by name: the question survives a restart)."""
    def register(fn: AnswerHandler) -> AnswerHandler:
        _HANDLERS[name] = fn
        return fn
    return register


def handler_for(name: Any) -> AnswerHandler | None:
    return _HANDLERS.get(str(name or ""))


async def ask(chat_id: int | None, text: str, options: list[Any], *, why: str, task_state: dict[str, Any],
              on_answer: str, request: str = "", key: str = "", user_id: int | None = None,
              notify: bool = True) -> int | None:
    """Ask the user something from a background job (see the module docstring for an example). Posts the poll card as
    an assistant message of ``chat_id`` and returns its id; the job ends and ``on_answer`` carries on later.

    ``options``: 2-4 texts or ``{"label", "description"?, "value"?}`` ("Other" is always offered as well). ``request``
    is what the task was about, shown with the question. None when nothing was asked: no (existing) chat, fewer than
    two different options, or LIMITS["clarify_questions_per_request"] = 0 - then report the problem as usual."""
    from app.core.limits import LIMITS, LimitExceeded
    from app.models.chat import Chat
    from app.services import chat_service
    from app.services.notifications import notify as send_notification
    from app.services.realtime import sync

    if handler_for(on_answer) is None:
        raise ValueError(f"no answer handler called {on_answer!r} - register it with @clarify.answer_handler")
    given = [dict(o) if isinstance(o, dict) else {"label": str(o)} for o in options]
    distinct = {" ".join(_words(o.get("label"))): o for o in reversed(given) if _words(o.get("label"))}
    given = [o for o in given if any(o is kept for kept in distinct.values())]
    if not chat_id or len(given) < OPTIONS_MIN or LIMITS["clarify_questions_per_request"] < 1:
        return None
    question = new_question("job", text, why, given, request=request or text, key=key)
    question.pop("index")
    question.update({"on_answer": on_answer, "user_id": user_id,
                     "state": json.loads(json.dumps(task_state, ensure_ascii=False))})
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, int(chat_id))
        if chat is None:
            return None
        if key:
            newest = (await db.execute(select(Message.id, Message.meta).where(
                Message.chat_id == chat.id, Message.role == "assistant").order_by(Message.id.desc())
                .limit(EARLIER_MESSAGES))).all()
            for message_id, meta in newest:
                asked = meta.get("question") if isinstance(meta, dict) else None
                if isinstance(asked, dict) and asked.get("status") == OPEN and asked.get("key") == key:
                    return int(message_id)  # still waiting for the answer to this very question
        try:
            message = await chat_service.add_message(db, chat, "assistant", message_text(question),
                                                     meta={"question": question})
        except LimitExceeded:
            return None
        await db.commit()
        shown, chat_shown = chat_service.message_dict(message), chat_service.chat_dict(chat)
    await sync(user_id, "message", "create", shown["id"], shown)
    await sync(user_id, "chat", "update", chat_shown["id"], chat_shown)
    if notify:
        await send_notification(f"Elvin needs an answer: {question['text']}", question["why"], level="warn",
                                kind="question", link=f"/chat/{chat_id}", user_id=user_id)
    return int(shown["id"])
