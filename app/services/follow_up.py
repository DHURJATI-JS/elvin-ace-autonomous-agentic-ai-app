"""What a short message refers to: "make it 5 pm instead", "and bread too", "save that as a note", "yes".

The planner works on one request, but in a chat many messages only make sense together with the ones before them. At the
start of a turn ``planner.maybe_run`` asks this module:

* :func:`load` - what came before in this chat: the user's own last requests, the things the last replies made or listed
  with their numbers (reminder 57 “call the dentist”), the tools that ran, and the last answer.
* :func:`complete` - the message as a request that can be understood alone ("change my reminder to call the dentist to
  tomorrow at 5 pm"). One small model call, only when :func:`leans` says that the message needs something earlier.
* :func:`prompt_lines` - the same knowledge for the planner's prompt.
* The last answer is an earlier result for the steps of the plan: ``{{steps.last.text}}``.

**Safety.** An answer can quote web pages, mails and files. Neither the model call here nor the planner ever sees one:
they get the user's own words, tool names and the names of the user's own things. A request the model completed must not
contain a number, an address or a link that the user did not give (:func:`faithful`). The approval rules treat
``steps.last`` like private data. The chat keeps every message exactly as it was typed."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import regex as re
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.chat import Message

logger = logging.getLogger(__name__)

__all__ = ["NOTHING_NEW", "STEP", "Complete", "Earlier", "complete", "edits", "faithful", "items_from", "leans", "load",
           "plainly", "prompt_lines", "put_answer", "works_on_the_answer"]

#: The id under which the last answer is an earlier result: ``{{steps.last.text}}``.
STEP = "last"
#: For the answer to a follow-up that could not be written in full after a reply that looked something up: "and
#: tomorrow?" after the weather in Oslo got a made-up forecast (training, 2026-12-22).
NOTHING_NEW = ("This message goes on with the chat, but nothing new was looked up for it. Use only what the earlier "
               "answers of this chat say. Never make up figures, forecasts, prices, dates or other facts that are not "
               "there. When the answer needs new data, say in one sentence that you could not look it up and ask the "
               "user to ask again in full.")
LOOK_BACK = 10  # messages of this chat that are looked at
REQUESTS, REQUEST_CHARS = 3, 400
ITEMS, TITLE_CHARS = 12, 80
ANSWER_CHARS = 20_000
MESSAGE_WORDS = 40  # longer messages explain themselves
TIMEOUT_S = 25.0  # usually 2-3 s; when the PC is busy a late answer is better than a wrong one

# =========================================================================== what the replies made or listed
#: Key of a tool result -> what the thing is called. Only the user's own things: never mail, web pages or other people's
#: texts, because their names would be somebody else's words in the planner's prompt.
KINDS = {"reminder": "reminder", "reminders": "reminder", "todo": "to-do", "todos": "to-do", "note": "note",
         "notes": "note", "contact": "contact", "contacts": "contact", "table": "table", "tables": "table",
         "plan": "plan", "task": "scheduled task", "product": "tracked product", "products": "tracked product",
         "draft": "e-mail draft", "file": "file", "files": "file"}
#: Tools whose ``items`` are the user's own things. Of the media library each entry says itself what it is (MEDIA).
LISTS = {"todo.list": "to-do", "notes.search": "note", "contacts.find": "contact", "schedule.list": "scheduled task",
         "music.generate": "song", "image.generate": "picture", "media.library": "media"}
MEDIA = {"music": "song", "image": "picture", "video": "video", "link": "video"}
#: Results that name one thing by a number of their own.
NUMBERS = {"table_id": "table", "plan_id": "plan", "viz_id": "chart", "file_id": "file"}
_TITLES = ("title", "name", "text", "filename")


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _named(data: dict[str, Any], keys: tuple[str, ...] = _TITLES) -> str:
    return next((_clip(data[k], TITLE_CHARS) for k in keys if isinstance(data.get(k), str) and data[k].strip()), "")


def _item(kind: str, data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict) or not isinstance(data.get("id"), int) or isinstance(data.get("id"), bool):
        return None
    title = _named(data)
    if not title:
        return None
    out = {"kind": kind, "id": data["id"], "title": title}
    when = data.get("description") if kind == "reminder" else data.get("due_text") or data.get("due")
    if isinstance(when, str) and when.strip():
        out["when"] = _clip(when, 60)
    return out


def items_from(results: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    """What a reply made, changed or listed, in order: ``(tool, result)`` pairs -> ``[{"kind", "id", "title"}]``.
    The reply keeps it (``meta["items"]``), so "the second one" and "that reminder" can be looked up later."""
    out: list[dict[str, Any]] = []

    def add(found: dict[str, Any] | None) -> None:
        if found and not any(o["kind"] == found["kind"] and o["id"] == found["id"] for o in out):
            out.append(found)

    for tool, result in results:
        if not isinstance(result, dict) or result.get("ok") is False:
            continue
        for key, value in result.items():
            if key in KINDS:
                for one in (value if isinstance(value, list) else [value])[:ITEMS]:
                    add(_item(KINDS[key], one))
            elif key == "items" and tool in LISTS and isinstance(value, list):
                for one in value[:ITEMS]:
                    kind = MEDIA.get(str(one.get("kind")), LISTS[tool]) if isinstance(one, dict) else LISTS[tool]
                    add(_item(kind, one))
            elif key in NUMBERS and isinstance(value, int) and not isinstance(value, bool):
                name = _named(result, (NUMBERS[key], *_TITLES))  # tables: {"table": "Monthly bills", "table_id": 1}
                add(_item(NUMBERS[key], {"id": value, "title": name}))
    return out[:ITEMS]


# =========================================================================== what came before
@dataclass
class Earlier:
    """The chat before this message."""

    #: the user's own last requests, oldest first
    requests: list[str] = field(default_factory=list)
    #: things of the last replies, the newest reply first
    items: list[dict[str, Any]] = field(default_factory=list)
    #: of the last reply
    tools: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    answer: str = ""
    #: the closing offer of the last reply, as the user would accept it ("generate a cover image for this track")
    offer: str = ""
    #: what the last reply asked at its end ("Which city?"): a short message answers it
    asked: str = ""
    #: the one thing the last reply made or changed; None when it was none or several
    one: dict[str, Any] | None = None
    #: what "the first one" and "the last one" count: the last list that was shown, or the things of one kind that
    #: single replies made, in the order they came
    counted: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.requests)

    def result(self) -> dict[str, Any]:
        """The last answer as an earlier result (``steps.last``)."""
        return {"ok": True, "text": self.answer, "short": self.answer[:1500]}


_OFFER_LINE = re.compile(r"(?:^|\n|(?<=[.!?…*)]\s))[^\n.!?]{0,40}\b(?:shall|should|can|may|would\s+you|do\s+you|"
                         r"want\s+me)\b[^\n?]{3,200}\?\s*$", re.I)
_APP_LINES = re.compile(r"(?m)^\s*(?:>\s*⚠️.*|\[(?:Table|Note|Reminder|To-do|Plan|Chart|File)[^\]]*\]\(/[^)]*\)\s*)$")


_ASKS = re.compile(r"(?:^|\n|(?<=[.!?…*)_]\s))(?P<q>[^\n.!?]{3,160}\?|(?:please\s+)?(?:name|tell\s+me|give\s+me|say|"
                   r"choose|pick|let\s+me\s+know)\b[^\n.!?]{3,160}[.?]?)\s*$", re.I)


def question_of(text: str) -> str:
    """What an answer asks the user at its end: "Which city are you in?"; "" when it asks nothing. The disclaimer of a
    skill and the links of the app do not count."""
    plain = _APP_LINES.sub("", re.sub(r"~~.*?~~|\n\s*_[^_\n]+_\s*$", "", text or "", flags=re.S)).strip()
    m = _ASKS.search(plain[-400:])
    return _clip(re.sub(r"https?://\S+|\S+@\S+", "", m.group("q")), 160) if m else ""


_INTRO = re.compile(r"^\W*(?:sure|okay|ok|of\s+course|certainly|here\s+(?:is|are|you\s+go)|here'?s)\b[^\n]{0,160}:"
                    r"\s*\n+", re.I)


def clean_answer(text: str) -> str:
    """The answer itself: without "Here are two lines about ...:", the closing offer ("Shall I ...?"), struck-out
    claims, notes, links and disclaimers of the app."""
    out = _APP_LINES.sub("", re.sub(r"~~.*?~~|\n\s*_[^_\n]{20,}_\s*$", "", text or "", flags=re.S)).strip()
    out = _INTRO.sub("", out).strip() or out
    cut = _OFFER_LINE.sub("", out).strip()
    return (cut or out)[:ANSWER_CHARS]


async def load(chat_id: int, before_id: int | None) -> Earlier:
    """What came before message ``before_id`` in this chat. Never breaks the turn."""
    found = Earlier()
    try:
        async with get_sessionmaker()() as db:
            stmt = select(Message).where(Message.chat_id == chat_id, Message.role.in_(("user", "assistant")))
            if before_id:
                stmt = stmt.where(Message.id < before_id)
            rows = list((await db.execute(stmt.order_by(Message.id.desc()).limit(LOOK_BACK))).scalars())
            await db.commit()
    except Exception:  # a message is understood without the chat, too
        logger.warning("the earlier messages of chat %s could not be read", chat_id, exc_info=True)
        return found
    read_as: dict[str, str] = {}  # what a follow-up was understood as is kept on the reply to it
    listed = False
    for msg in rows:  # newest first
        meta = msg.meta if isinstance(msg.meta, dict) else {}
        if msg.role == "user":
            if len(found.requests) < REQUESTS and (msg.content or "").strip():
                found.requests.insert(0, _clip(read_as.get(str(msg.id)) or msg.content, REQUEST_CHARS))
            continue
        if meta.get("read_as") and meta.get("reply_to"):
            read_as[str(meta["reply_to"])] = str(meta["read_as"])
        if not found.answer and msg.status == "done" and (msg.content or "").strip():
            found.answer = clean_answer(msg.content)
            found.tools = [str(t) for t in meta.get("tools") or [] if isinstance(t, str)][:8]
            found.intents = [str(i) for i in meta.get("intents") or [] if isinstance(i, str)][:6]
            offer = str(meta.get("suggestion") or "")
            found.offer = _clip(re.sub(r"^yes,\s*", "", offer, flags=re.I), 200)
            found.asked = question_of(msg.content)
            made = [i for i in meta.get("items") or [] if isinstance(i, dict) and i.get("kind") and i.get("id")]
            found.one = made[0] if len(made) == 1 else None
        mine = [i for i in meta.get("items") or [] if isinstance(i, dict) and i.get("kind") and i.get("id")]
        if mine and not listed:
            if len(mine) > 1:  # a list counts alone: "the second one too" after its first was marked as done
                of_it = all(any(i["id"] == m["id"] and i["kind"] == m["kind"] for m in mine) for i in found.counted)
                found.counted, listed = mine if of_it else found.counted, True
            elif not found.counted or found.counted[0]["kind"] == mine[0]["kind"]:
                found.counted = [mine[0], *(i for i in found.counted if i["id"] != mine[0]["id"])]
        for item in mine:
            if len(found.items) < ITEMS and not any(
                    i["kind"] == item["kind"] and i["id"] == item["id"] for i in found.items):
                found.items.append(item)
    return found


# =========================================================================== does the message need it?
_REACTION = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|oh|ah|hm+|yes|no)[\s,.!]+)?(?:thanks?(?:\s+(?:you|a\s+lot|so\s+much))?|thx|ty|cool|nice|great|"
    r"perfect|awesome|wow|lol|haha+|good(?:\s+job)?|well\s+done|hi|hello|hey|bye|good\s+(?:morning|night|evening)|"
    r"no(?:\s+thanks?)?|nope|never\s*mind|stop|got\s+it|i\s+see)\W*$", re.I)
_YES = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|sure|ok(?:ay)?|please|go\s+ahead|do\s+(?:it|that|so)|of\s+course|absolutely|definitely|"
    r"sounds\s+good|why\s+not|y)(?:[\s,.!]+(?:please|do\s+(?:it|that|so)|go\s+ahead|sure|thanks?|you\s+can))*\W*$",
    re.I)
#: "this PC", "this week", "is there a ...", "it is raining": these words point to nothing said before
_NO_REFERENCE = re.compile(
    r"\b(?:this|that)\s+(?:pc|computer|laptop|machine|device|phone|app|chat|week(?:end)?|month|year|morning|afternoon|"
    r"evening|day|time|moment|season|quarter)\b|\b(?:is|are|was|were|will|if|what|how\s+many)\s+(?:\w+\s+){0,2}there\b|"
    r"\bthere\s+(?:is|are|was|were|will|'s)\b|\b(?:what|who|how)\s+is\s+it\s+(?:called|like)\b|"
    r"\bit(?:'s|\s+is|\s+was|\s+will\s+be|\s+will)?\s+(?:rain\w*|snow\w*|cold|hot|warm|late|early|\d)|"
    r"\bmake\s+(?:it\s+)?sure\b|\b(?:my|your|the|a)\s+other\b|\bone\s+(?:of|day|time|hour|minute|week|month|year)\b|"
    r"\b(?:at\s+)?the\s+same\s+time\b|"
    r"\bthat(?=\s+(?:i|you|he|she|it|we|they|is|are|was|has|have|can|will|fits?|works?)\b)|"
    # "remember that my sister lives in Graz": a sentence follows, nothing said before is meant
    r"\b(?:remember|forget|note|know|think|say|said|tell|told|hope|believe|means?|notice|mention|sure|so|fact)\s+"
    r"(?:(?:me|you|him|her|us|them)\s+)?that(?=\s+(?:my|your|our|his|her|their|its|the|a|an|all|every|no|some|most|"
    r"many|on|in|at|when|if|after|there)\s)", re.I)
_REFERS = re.compile(
    r"\b(?:it|its|that|this|them|those|these|they|one|ones|same|again|instead|another|else|too|as\s+well|"
    r"former|latter|above|previous|the\s+(?:first|second|third|fourth|fifth|last|next|other|whole|rest)(?:\s+\w+)?)\b",
    re.I)
_GOES_ON = re.compile(r"^\W*(?:and|also|but|or|then|plus|now|actually|no,?\s+\w+|wait|what\s+about|how\s+about|same|"
                      r"only|just)\b", re.I)
#: "add water 450", "remove the last row", "rename": an edit of something that the message does not name
_EDIT = re.compile(
    r"^\W*(?:(?:please|pls|now|then|ok(?:ay)?)[\s,]+)*(?:add|put|insert|include|remove|delete|drop|take\s+(?:out|off)|"
    r"change|update|replace|rename|move|set|raise|lower|increase|decrease|sort|order|group|total|sum|shorten|expand|"
    r"extend|continue|translate|convert|mark|undo|cancel|postpone|reschedule|finish|complete)\b|"
    # "a bit more formal please", "even shorter": how the last thing should change (training, 2026-12-23: "a bit more
    # formal please" was answered with a made-up "revised draft" and the draft stayed as it was)
    r"^\W*(?:(?:please|pls|now|then|ok(?:ay)?|and)[\s,]+)*(?:(?:(?:a\s+)?(?:bit|little|lot|tad)|much|even|way|slightly|"
    r"somewhat|far)\s+)?(?:more|less)\s+(?!(?:and|than|or|of)\b)\p{L}{3,}(?:[\s,]+\p{L}+){0,3}\W*$|"
    r"^\W*(?:(?:a\s+)?(?:bit|little|tad)|much|even|way|slightly|far)\s+\p{L}{2,}(?:er|ier)\b(?:[\s,]+\p{L}+){0,3}\W*$",
    re.I)
_NAMES_ITS_PLACE = re.compile(
    r"\b(?:to|in|into|on|from|of)\s+(?:my|the|our|a|an)\s+\w|\b(?:to-?dos?|reminders?|notes?|contacts?|calendar|"
    r"playlist|e-?mails?|files?|folder)\b", re.I)


_ON_ITS_OWN = re.compile(
    r"^\W*(?:(?:please|pls|elvin|hey|can|could|you)[\s,]+)*(?:open|close|play|pause|run|start|launch|show|list|search|find|"
    r"google|draw|paint|write|make|create|generate|compose|read|send|call|text|email|mail|check|tell|give|explain|"
    r"summari[sz]e|plan|book|buy|order|track|block|unblock|save|turn|shut|lock|mute|unmute|restart|reboot|update|help|"
    r"who|what|where|when|why|which|how|is|are|do|does|did|was|were)\b", re.I)


def leans(text: str, earlier: Earlier) -> bool:
    """Does this message need what was said before? Cheap rules; the model decides what it stands for."""
    raw = (text or "").strip()
    words = len(raw.split())
    if not earlier or not words or words > MESSAGE_WORDS or _REACTION.match(raw):
        return False
    if _YES.match(raw):
        return bool(earlier.offer)
    plain = _NO_REFERENCE.sub(" ", raw)
    if _GOES_ON.match(raw) or _REFERS.search(plain):
        return True
    if _EDIT.match(raw) and (earlier.items or earlier.tools) and not _NAMES_ITS_PLACE.search(raw):
        return True
    if earlier.asked and words <= 6 and not _ON_ITS_OWN.match(raw):
        return True  # "Which city?" - "Graz"
    # "5 pm", "in euros", "louder", "tomorrow?" - not "open YouTube" or "who is Ada?"
    return words <= 3 and bool(earlier.tools) and not raw.endswith(("!", ":")) and not _ON_ITS_OWN.match(raw)


# =========================================================================== the message in full
_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["request", "kind"],
    "properties": {"request": {"type": "string", "minLength": 1, "maxLength": 700},
                   "kind": {"enum": ["act", "ask", "talk"]}}}
_SYSTEM = (
    "You write the last message of a chat as ONE complete request. Someone who has not read the chat must understand "
    "it: what it is about, which thing, which place, which day. Fill that in from the earlier requests and the list of "
    "things, and from nothing else. Keep the person's own voice, language, numbers and names. What the last message "
    "changes replaces the old detail; the rest stays. Changing a thing that exists stays a change of that thing. When "
    "they mean what the assistant wrote, call it \"your last answer\". Never answer the message. Reply ONLY with JSON: "
    '{"request": "...", "kind": "act" (do, make, change, send, open or look something up), "ask" (a question) or '
    '"talk"}')
#: How it is done, as a dialogue: a small model copies the pattern better than it follows rules.
_EXAMPLES: tuple[tuple[str, str, str], ...] = (
    ("1. hotels in Paris next weekend", "and Rome?", '{"request": "Hotels in Rome next weekend", "kind": "act"}'),
    ("1. remind me to phone Ana tomorrow at 3 pm\nThings from the last replies: reminder 8 “phone Ana” (tomorrow at "
     "15:00).", "make it 4 pm instead",
     '{"request": "Change reminder 8 “phone Ana” to tomorrow at 4 pm", "kind": "act"}'),
    ("1. store my trip costs: bus 4, lunch 11\nThings from the last replies: table 3 “Trip costs”.",
     "put tea 2 in and sort it", '{"request": "Put tea 2 in table 3 “Trip costs” and sort it", "kind": "act"}'),
    ("1. what do I have to do today?\nThings from the last replies: to-do 5 “wash the car”; to-do 6 “pay the rent”.",
     "the second one is done", '{"request": "Mark to-do 6 “pay the rent” as done", "kind": "act"}'),
    ("1. how do I cook rice?", "save that as a note",
     '{"request": "Save your last answer about how to cook rice as a note", "kind": "act"}'),
    ("1. will it be sunny at the weekend?\nThe assistant asked: “Which city is it about?”", "Graz",
     '{"request": "Will it be sunny in Graz at the weekend?", "kind": "ask"}'),
    ("1. add a to-do to pay the rent by Friday", "and one to wash the car",
     '{"request": "Add a to-do to wash the car", "kind": "act"}'),
    ("1. convert 3 kg to pounds", "and 10?", '{"request": "Convert 10 kg to pounds", "kind": "ask"}'),
    ("1. paint a blue door\nThe assistant offered: “paint it with a cat in front”.", "yes please",
     '{"request": "Paint a blue door with a cat in front", "kind": "act"}'))
_HARD = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.]+|\d+(?:[.,:]\d+)*")


@dataclass(frozen=True)
class Complete:
    """The message as it was understood."""

    text: str
    kind: str = "act"

    @property
    def act(self) -> bool:
        return self.kind == "act"


def _describe(item: dict[str, Any]) -> str:
    when = f" ({item['when']})" if item.get("when") else ""
    return f"{item['kind']} {item['id']} “{item['title']}”{when}"


#: Words of a follow-up that may be gone when it is written in full
_SMALL = frozenset("""
    make made instead what about also please same again change that this those these them they then with from have want
    like just only actually wait would could should more another other else well plus your mine second first third last
    next previous item thing things into when where which than very really maybe sure okay
""".split())  # noqa: SIM905 - readable as words


def _kept(text: str, full: str) -> bool:
    """Most of the words that matter in the message are still there (by their first letters: "bills" = "bill")."""
    words = {w for w in re.findall(r"\p{L}{4,}", text.lower()) if w not in _SMALL}
    there = full.lower()
    return not words or sum(w[:4] in there for w in words) >= 0.6 * len(words)


#: Words a completed request may bring along: what the thing is called and what is done with it
_OURS = frozenset("""
    change move moved reschedule postpone push cancel stop delete remove update edit rename mark done finished complete
    reminder reminders task todo to-do list note notes contact table chart graph file document slides sheet spreadsheet
    image picture photo drawing song music track message mail email answer last your show open save send add put create
    make draw paint write translate convert shorten summarize summarise explain tell give find search look compare check
    play read about called named version text with from into between during after before until instead same the rows row
    column item entry date time day week month year next price prices cost due
    today tonight tomorrow yesterday noon midnight morning afternoon evening night weekend monday tuesday wednesday
    thursday friday saturday sunday january february march april may june july august september october november
    december
    will going been being does doing there here some much many each every both still
    modify modified rewrite rewritten revise revised reword reworded rephrase rephrased adjust adjusted alter altered
    amend amended polish polished tweak redo improve improved lengthen simplify tone style wording
""".split())  # noqa: SIM905 - readable as words


def _new_words(full: str, given: str) -> set[str]:
    """Words of the completed request that nobody said and that are no ordinary word for such a request."""
    known = {w[:4] for w in re.findall(r"\p{L}{3,}", given)}
    return {w for w in re.findall(r"\p{L}{4,}", full.lower()) if w[:4] not in known and w not in _OURS
            and w not in _SMALL}


def _in_front(text: str, full: str) -> bool:
    """The message came back word for word with another request before it: "Remember that ..." became "Update note 61
    ... and remember that ...", and the note was changed (live, 2026-12-21)."""
    said, whole = (re.findall(r"[\p{L}\p{N}']+", s.lower()) for s in (text, full))
    before = whole[: -len(said)] if len(said) > 2 and whole[-len(said):] == said else []
    return len(before) > 1 and before[-1] in ("and", "then", "also")


def faithful(full: str, text: str, earlier: Earlier) -> bool:
    """Nothing invented and nothing lost: every number, address and link of the completed request comes from the user's
    messages or from the names of the user's things; the numbers and the words of the last message are still there.
    The names of the tools of the last reply are no invention either: "and tomorrow?" after the weather in Oslo is
    "What will the weather be in Oslo tomorrow?" (refused, it was answered with a made-up forecast; training,
    2026-12-22)."""
    if not _kept(text, full) or _in_front(text, full):
        return False
    tools = (re.sub(r"[._]", " ", t) for t in earlier.tools)  # "weather.forecast": the app's words, never a page's
    given = " ".join([text, earlier.offer, *earlier.requests, *(_describe(i) for i in earlier.items), *tools]).lower()
    if _new_words(full, given):
        return False
    known = {h.strip(".,:") for h in _HARD.findall(given)}
    used = {h.strip(".,:") for h in _HARD.findall(full.lower())}
    return used <= known and {h.strip(".,:") for h in _HARD.findall(text.lower())} <= used | _clock(text, full)


def _clock(text: str, full: str) -> set[str]:
    """"5" of "5 pm" may come back as "5:00"; "17:00" as "17"."""
    return {h for h in (x.strip(".,:") for x in _HARD.findall(text.lower()))
            if re.search(rf"\b{re.escape(h.split(':')[0])}(?::00)?\b", full)}


def _before(earlier: Earlier) -> str:
    lines = [f"{n}. {r}" for n, r in enumerate(earlier.requests, 1)]
    if earlier.items:
        lines.append("Things from the last replies: " + "; ".join(_describe(i) for i in earlier.items) + ".")
    if earlier.offer:
        lines.append(f"The assistant offered: “{earlier.offer}”.")
    elif earlier.asked:
        lines.append(f"The assistant asked: “{earlier.asked}”")
    return "\n".join(lines)


def _messages(text: str, earlier: Earlier) -> list[dict[str, Any]]:
    out = [{"role": "system", "content": _SYSTEM}]
    for before, last, reply in (*_EXAMPLES, (_before(earlier), text, "")):
        out.append({"role": "user", "content": f"Earlier requests:\n{before}\nLast message: {last}"})
        if reply:
            out.append({"role": "assistant", "content": reply})
    return out


#: "make it 5 pm instead", "no, friday", "push it back by an hour", "cancel that", "that one is done"
_FIRST = r"^\W*(?:(?:no|ok(?:ay)?|actually|sorry|wait|please|and|or|better|rather|hmm|oh)[\s,]{1,3}){0,2}"
_LAST = r"(?:\s+(?:instead|please|then|rather|thanks?))?\W*$"
_TO_WHEN = re.compile(_FIRST + r"(?:(?:make|change|move|set|push|put|shift)\s+(?:it|that|this)\s+)?"
                      r"(?:(?:to|at|for|on)\s+)?(?P<when>\S.{1,40}?)" + _LAST, re.I)
_BY_HOW_MUCH = re.compile(_FIRST + r"(?:push|move|shift|delay|postpone)\s+(?:it|that|this)\s+(?:back\s+)?by\s+"
                          r"(?P<much>\S.{1,30}?)" + _LAST, re.I)
_CANCEL = re.compile(_FIRST + r"(?:cancel|stop|drop)\s+(?:it|that|this|that\s+one|the\s+reminder)" + _LAST, re.I)
_DELETE = re.compile(_FIRST + r"(?:(?:can|could)\s+you\s+)?(?:(?:delete|remove|erase|trash|discard)\s+(?:it|that|this)"
                     r"(?:\s+one)?|get\s+rid\s+of\s+(?:it|that|this)(?:\s+one)?|throw\s+(?:it|that|this)\s+(?:away|out))"
                     r"(?:\s+again)?" + _LAST, re.I)
_IS_DONE = re.compile(_FIRST + r"(?:(?:mark|tick)\s+(?:it|that|this)(?:\s+(?:as\s+)?(?:done|off|complete))|"
                      r"(?:it|that|this)(?:'s|\s+is|\s+one\s+is)\s+done)" + _LAST, re.I)


_ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4,
             "last": -1}
_THE_NTH = re.compile(r"\bthe\s+(?P<n>first|second|third|fourth|fifth|last|1st|2nd|3rd|4th)"
                      r"(?:\s+(?:one|reminder|to-?do|task|note|song|track|picture|image|video|file))?\b"
                      r"(?!\s+(?:of|week|day|month|\d|song|track|picture|image|video|file|note|reminder|to-?do))", re.I)
#: "bring it back" after something went into the recycle bin
_UNDO = re.compile(_FIRST + r"(?:(?:can|could)\s+you\s+)?(?:undo(?:\s+(?:it|that|this|the\s+delet\w+))?|"
                   r"(?:restore|undelete|recover)\s+(?:it|that|this|them|those)(?:\s+one)?|"
                   r"(?:bring|get|put)\s+(?:it|that|this|them|those)(?:\s+one)?\s+back)" + _LAST, re.I)
_BIN_TOOLS = {"files.delete", "media.delete"}
#: What "delete it" can mean: each has a tool that asks first (app/skills/delete_tools.py)
_DELETABLE = ("reminder", "to-do", "note", "contact", "file", "song", "picture", "video")


def plainly(text: str, earlier: Earlier) -> Complete | None:
    """The message in full without a model, when only one thing can be meant: the last reply set one reminder, and the
    message is nothing but a new time for it, or "the first one is done" after two to-dos (the model took the newest
    one; training, 2026-12-20). The same every time, and it works while the model is away."""
    one, raw = earlier.one, (text or "").strip()
    if _UNDO.match(raw) and _BIN_TOOLS & set(earlier.tools):
        return Complete("Restore what was just deleted from the recycle bin")
    if m := _THE_NTH.search(raw):
        at = _ORDINALS[m.group("n").lower()]
        one = earlier.counted[at] if len(earlier.counted) > max(at, 0) else None
        raw = f"{raw[:m.start()]}that{raw[m.end():]}"
    if not one or len(raw.split()) > 12:
        return None
    what = f"{one['kind']} {one['id']} “{one['title']}”"
    if _DELETE.match(raw):
        return Complete(f"Delete {what}") if one["kind"] in _DELETABLE else None
    if one["kind"] not in ("reminder", "to-do"):
        return None
    if m := _BY_HOW_MUCH.match(raw):
        return Complete(f"Move {what} by {m.group('much')}") if one["kind"] == "reminder" else None
    if _CANCEL.match(raw):
        return Complete(f"Cancel {what}") if one["kind"] == "reminder" else None
    if _IS_DONE.match(raw):
        return Complete(f"Mark {what} as done") if one["kind"] == "to-do" else None
    m = _TO_WHEN.match(raw)
    if m is None:
        return None
    when = m.group("when").strip(" ,.")
    said = said_time(when)  # every word of it has to be the time: "make it shorter" and "friday with Anna" are not
    return Complete(f"Change {what} to {when}") if said and _same_words(said, when) else None


def _same_words(a: str, b: str) -> bool:
    return sorted(re.findall(r"\w+", a.lower())) == sorted(re.findall(r"\w+", b.lower()))


def put_together(text: str, earlier: Earlier) -> Complete | None:
    """Without a model: the reply to a question of the last answer goes next to the request it is about ("what is the
    weather?" - "Graz"). Alone, "Graz" was answered with made-up weather and a made-up link (live, 2026-12-20)."""
    if not earlier.asked or not earlier.requests or len(text.split()) > 5 or _YES.match(text) or _REACTION.match(text) \
            or edits(text) or _REFERS.search(text):  # "make it 5 pm instead" is no answer to "Any notes for it?"
        return None
    return Complete(f"{earlier.requests[-1].rstrip(' .?!')} - {text}", "ask")


def said_time(text: str) -> str:
    """The day or time a message names: "make it 5 pm instead" -> "5 pm"; "" when there is none."""
    from app.services import reminders as rem

    return " ".join(rem._scan(rem.fix_time_typos(text or "")).matched)  # noqa: SLF001 - same package


def edits(text: str) -> bool:
    """"add water 450", "and bread too": goes on with what the last reply did."""
    return bool(_EDIT.match(text or "") or _GOES_ON.match(text or ""))


#: Work on the last answer itself, as :func:`complete` writes it: "Translate your last answer, the poem about rain,
#: into German"
_ON_THE_ANSWER = re.compile(
    r"^\W*(?:please\s+)?(?:translate|summari[sz]e|shorten|lengthen|expand|rewrite|rephrase|reword|paraphrase|simplify|"
    r"explain|continue|improve|polish|correct|proof-?read)\b[^.!?\n]{0,40}?\b(?:your|the)\s+(?:last|previous)\s+"
    r"(?:answer|reply|response|message|text)\b", re.I)


def works_on_the_answer(text: str) -> bool:
    """"Translate your last answer into German": the answer model does it with the chat, it needs no tool. The model
    that guesses intents took it for a web search and a voice output (training, 2026-12-23). A request that needs a
    tool as well ("... and save it as a note") is matched by that skill's words first."""
    return bool(_ON_THE_ANSWER.match(text or ""))


async def complete(text: str, earlier: Earlier) -> Complete | None:
    """The message as a request that stands alone; None when no model can tell in time (ask :func:`leans` first)."""
    from app.services.llm_router import LLMUnavailable, StreamBroken, get_router

    router = get_router()
    if not any(p.available() for p in router.chain("fast")):
        return None
    try:
        data = await asyncio.wait_for(router.json(_messages(text, earlier), schema=_SCHEMA, route="fast", effort="low",
                                                  retries=0, max_tokens=220), timeout=TIMEOUT_S)
    except (TimeoutError, LLMUnavailable, StreamBroken, ValueError) as exc:
        logger.info("a follow-up was read without the chat before it (%s)", type(exc).__name__)
        return None
    full = " ".join(str((data or {}).get("request") or "").split())
    if len(full) > 2 and full[0] in "“\"'" and full[-1] in "”\"'" and not re.search(r"[“”\"]", full[1:-1]):
        full = full[1:-1]  # the whole request in quotation marks
    if not full or not faithful(full, text, earlier):
        logger.info("a completed follow-up added or lost something - using the message as it is")
        return None
    return Complete(full, str(data.get("kind") or "act"))


# =========================================================================== for the planner's prompt
def prompt_lines(earlier: Earlier | None) -> list[str]:
    """What the planning model is told about the chat so far."""
    if not earlier:
        return []
    out = ["Earlier in this chat the user asked: " + " / ".join(f"“{_clip(r, 160)}”" for r in earlier.requests[-2:])]
    if earlier.items:
        out.append("Things from the last replies, with the number to use for them: "
                   + "; ".join(_describe(i) for i in earlier.items)
                   + ". To change one of them use a tool that changes it (reminder.change, todo.change, notes.change, "
                     "contacts.change, email.change, tables.update_rows), never one that adds a new one.")
    if earlier.answer:
        out.append(f"Your last answer ({len(earlier.answer)} characters) is available as {{{{steps.{STEP}.text}}}}. "
                   "When the user wants that answer saved, sent, translated or turned into something, put this "
                   "reference where its text belongs. Never write the text yourself: you do not see it here.")
    return out


#: Where the text of an answer goes, per tool
_TEXT_ARGS = {"notes.add": "body", "notes.change": "add", "files.create": "content", "memory.remember": "content",
              "office.create_document": "brief", "office.create_slides": "brief", "office.create_sheet": "brief",
              "email.draft": "intent"}
_MEANS_ANSWER = re.compile(r"\b(?:your|the|my|that|this)\s+(?:last|previous|latest|above)\s+(?:answer|reply|message|"
                           r"text|response)\b", re.I)


_TOPIC = re.compile(r"\b(?:answer|reply|message|text|response)\b[\s,]+(?:about\s+|on\s+|with\s+|the\s+)?"
                    r"(?P<t>.{3,120}?)[\s,]*(?:\b(?:as|into|in|to)\s+(?:a|an|my|the|your)\b[^,]*)?[\s.!]*$", re.I)


def put_answer(tool: str, args: dict[str, Any], request: str, earlier: Earlier | None) -> dict[str, Any]:
    """The request is about the last answer, but the step only names it ("body": "your last answer"): the real text
    takes its place. A step that uses the reference already stays as it is."""
    key = _TEXT_ARGS.get(tool)
    if key is None or earlier is None or not earlier.answer or not _MEANS_ANSWER.search(request):
        return args
    value = str(args.get(key) or "")
    if "{{" in value or (value.strip() and not _MEANS_ANSWER.search(value)):
        return args
    out = {**args, key: f"{{{{steps.{STEP}.{'short' if tool == 'email.draft' else 'text'}}}}}"}
    title = str(args.get("title") or "").strip()
    if tool == "notes.add" and (not title or _MEANS_ANSWER.search(title)):
        topic = _TOPIC.search(request)  # "your last answer, the haiku about rain in Kyoto, as a note"
        first = re.split(r"[.!?:\n]", earlier.answer.strip(" *#_>-"), maxsplit=1)[0]
        name = _clip(topic.group("t") if topic else first, 60).strip(" ,") or "Note"
        out["title"] = name[0].upper() + name[1:]
    return out
