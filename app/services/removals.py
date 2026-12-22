"""Deleting what belongs to the user when they tell the AI to: "delete the song Calm Piano", "forget what I said about
my old job", "remove the last three pictures", "delete the finished to-dos".

Always two steps:

1. :func:`find` works out which things are meant: by number, by the words of their name, "the last one", "all", "the
   finished ones", "from yesterday". It changes nothing.
2. The user sees exactly these things in the approval dialog, one line with a tick each (app/skills/delete_tools.py),
   and :func:`remove` deletes the ones that stay ticked. Nothing else in the app deletes for the AI.

Files go to the recycle bin and can be restored; so do the music, pictures and videos of the media library, because
they are files (the library hides them while they are in the bin, and shows them again when they are restored).
Everything else is gone for good: the dialog says so, and more than ``LIMITS["delete_without_password"]`` of them need
the password.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.models.memory import MEMORY_KINDS, Memory
from app.models.productivity import Contact, Note, Reminder, Todo
from app.services import data_tables as names
from app.services.realtime import sync

logger = logging.getLogger(__name__)

__all__ = ["KINDS", "Found", "Kind", "Thing", "bring_back", "find", "remove"]

LOOK_AT = 5000  # newest rows whose names are compared with the user's words
#: How many are offered when it is not clear which one is meant ("delete my song").
CHOICES = 10
#: What the app notes about its own work, not about the user: never part of "everything you know about me".
_OWN_MEMORIES = ("error", "skill_usage")


@dataclass(frozen=True)
class Kind:
    one: str  # "song"
    many: str  # "songs"
    model: Any
    #: What the user's words are compared with, the name first; the next ones only when it does not fit.
    names: Callable[[Any], Sequence[str]]
    detail: Callable[[Any], str]
    entity: str  # live updates (core/realtime)
    link: str  # its page
    #: Words that only say what kind of thing is meant ("the song ...").
    nouns: str
    where: Callable[[], list[Any]] = list
    finished: Callable[[], Any] | None = None  # "the finished ones"
    restorable: bool = False


@dataclass
class Thing:
    id: int
    name: str
    detail: str = ""
    on: bool = True  # ticked when the dialog opens
    why: str = ""


@dataclass
class Found:
    kind: Kind
    things: list[Thing] = field(default_factory=list)
    #: more of them fit than one dialog holds
    more: int = 0
    #: what did not fit, for the answer ("" when things were found)
    problem: str = ""

    @property
    def ticked(self) -> list[Thing]:
        return [t for t in self.things if t.on]


# ------------------------------------------------------------------------------------------------ the kinds
def _clip(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def _day(value: datetime | None) -> str:
    when = _aware(value)
    return when.astimezone().strftime("%d %b %Y").lstrip("0") if when else ""


def _parts(*parts: Any) -> str:
    return " · ".join(str(p) for p in parts if p)


def _stem(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


def _file_detail(row: WorkspaceFile) -> str:
    folder = row.path.rsplit("/", 1)[0] if "/" in row.path else ""
    size = row.size or 0
    return _parts(
        folder, f"{size / 1048576:.1f} MB" if size >= 1048576 else f"{max(1, size // 1024)} KB", _day(row.created_at)
    )


def _media_detail(item: MediaItem) -> str:
    seconds = (item.meta or {}).get("duration") or (item.meta or {}).get("seconds")
    length = f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if isinstance(seconds, int | float) and seconds else ""
    label = {"music": "music", "image": "picture", "video": "video", "link": "saved video link"}.get(
        item.kind, item.kind
    )
    return _parts(label, length, _day(item.created_at))


def _media(one: str, many: str, nouns: str, *kinds: str) -> Kind:
    return Kind(
        one,
        many,
        MediaItem,
        lambda m: [m.title or "", " ".join(m.tags or [])],
        _media_detail,
        "media",
        "/media",
        nouns,
        where=lambda: [MediaItem.kind.in_(kinds), *_in_library()],
        restorable=True,
    )


def _in_library() -> list[Any]:
    from app.services.media.library import not_in_bin

    return [not_in_bin()]


_SONG = r"songs?|music|tracks?|tunes?|melod(?:y|ies)|beats?|pieces?|compositions?"
_PICTURE = (
    r"pictures?|images?|photos?|pics?|drawings?|paintings?|illustrations?|artworks?|covers?(?:\s+(?:art|images?))?"
)
_VIDEO = r"videos?|clips?|movies?|films?"

KINDS: dict[str, Kind] = {
    "file": Kind(
        "file",
        "files",
        WorkspaceFile,
        lambda f: [f.name, _stem(f.name), f.path],
        _file_detail,
        "file",
        "/files",
        r"files?|documents?|docs?|pdfs?|spreadsheets?|sheets?|presentations?|slides?|decks?",
        where=lambda: [WorkspaceFile.deleted.is_(False)],
        restorable=True,
    ),
    "music": _media("song", "songs", _SONG, "music"),
    "image": _media("picture", "pictures", _PICTURE, "image"),
    "video": _media("video", "videos", _VIDEO, "video", "link"),
    "media": _media("item", "items", rf"{_SONG}|{_PICTURE}|{_VIDEO}|media|items?", "music", "image", "video", "link"),
    "memory": Kind(
        "memory",
        "memories",
        Memory,
        lambda m: [m.content],
        lambda m: _parts(MEMORY_KINDS.get(m.kind, m.kind), _day(m.created_at)),
        "memory",
        "/memory",
        r"memor(?:y|ies)|facts?|things?",
        where=lambda: [Memory.kind.not_in(_OWN_MEMORIES)],
    ),
    "note": Kind(
        "note",
        "notes",
        Note,
        lambda n: [n.title or _clip(n.body, 80), n.body or ""],
        lambda n: _parts(_clip(n.body, 60) if n.title else "", _day(n.created_at)),
        "note",
        "/notes",
        r"notes?",
    ),
    "to-do": Kind(
        "to-do",
        "to-dos",
        Todo,
        lambda t: [t.title],
        lambda t: _parts("done" if t.done else "", _day(t.created_at)),
        "todo",
        "/todos",
        r"to-?\s?dos?|todos?|tasks?|items?|entr(?:y|ies)",
        finished=lambda: Todo.done.is_(True),
    ),
    "reminder": Kind(
        "reminder",
        "reminders",
        Reminder,
        lambda r: [r.text],
        lambda r: _parts("done" if r.done else "", _day(r.remind_at)),
        "reminder",
        "/reminders",
        r"reminders?|alarms?",
        finished=lambda: Reminder.done.is_(True),
    ),
    "contact": Kind(
        "contact",
        "contacts",
        Contact,
        lambda c: [c.name],
        lambda c: _parts(c.email, c.phone),
        "contact",
        "/contacts",
        r"contacts?|people|persons?|numbers?",
    ),
}


# ------------------------------------------------------------------------------------------------ what was said
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_ALL = re.compile(r"\b(?:all|every(?:thing)?|each|entire|whole|both)\b", re.I)
_NEWEST = re.compile(
    r"\b(?:the\s+)?(?:last|latest|newest|most\s+recent)\b(?:\s+(?P<n>\d{1,3}|" + "|".join(_NUMBERS) + r")\b)?", re.I
)
_OLDEST = re.compile(r"\b(?:the\s+)?(?:oldest|first)\b(?:\s+(?P<n>\d{1,3}|" + "|".join(_NUMBERS) + r")\b)?", re.I)
_FINISHED = re.compile(r"\b(?:done|finished|completed?|ticked(?:\s+off)?|expired|past)\b", re.I)
_PERIOD = re.compile(
    r"\b(?:from|of|since|made|created|generated|added|saved)?\s*(?:"
    r"(?P<day>today|tonight|this\s+(?:morning|afternoon|evening)|yesterday|last\s+night)|"
    r"(?P<span>this|last|past)\s+(?:(?P<many>\d{1,3})\s+)?(?P<unit>hour|day|week|month|year)s?|"
    r"older\s+than\s+(?P<older>\d{1,3}|an?|one|" + "|".join(_NUMBERS) + r")\s+(?P<older_unit>day|week|month|year)s?)\b"
    r"(?:\s+old)?",
    re.I,
)
#: Words around a name that do not belong to it
_AROUND = re.compile(
    r"\b(?:please|the|an?|my|our|your|this|that|these|those|it|them|of|about|on|for|from|with|in|to|by|and|which|what|"
    r"called|named|titled|entitled|library|list|collection|workspace|folder|app|chat|just|you|i|we|me|made|created|"
    r"generated|saved|ones?|now|again|only|old|there|is|are|was|were|have|has|had|any|some)\b",
    re.I,
)
_LEAD_IN = re.compile(
    r"^(?:(?:please|the|an?|about|of|on|that|which|what|from|for|with|to|regarding|all|every(?:thing)?|anything|your|"
    r"called|named|titled)\s+)+",
    re.I,
)
_WHOLE_LIST = re.compile(r"\b(?:list|library|collection|address\s+book|memory)\b", re.I)
_QUOTED = re.compile(r"[“\"„«](?P<name>[^”\"“»\n]{1,200})[”\"“»]|(?<!\w)['‘](?P<single>[^'’\n]{2,200})['’](?!\w)")
_ITEM_NUMBER = re.compile(
    r"^\W*(?:[\p{L}-]+\s+){0,2}?(?:no\.?\s*|number\s+|#\s*)?(?P<id>\d{1,12})(?:\W*|\s*[“\"'(].*)$", re.S
)


@dataclass
class Said:
    """What "the last three songs about rain" says."""

    ids: list[int] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    #: everything after "the song": a thing of exactly this name is meant, also when it is called "Yesterday"
    literal: str = ""
    every: bool = False
    newest: int = 0
    oldest: int = 0
    finished: bool = False
    after: datetime | None = None
    before: datetime | None = None
    plural: bool = False

    @property
    def clear(self) -> bool:
        """Does it name something, or only a kind of thing ("my song")?"""
        return bool(
            self.ids
            or self.names
            or self.every
            or self.newest
            or self.oldest
            or self.finished
            or self.after
            or self.before
        )


def _count(m: re.Match[str], plural: bool) -> int:
    said = (m.group("n") or "").lower()
    return int(said) if said.isdigit() else _NUMBERS.get(said, CHOICES if plural else 1)


def _time_limits(text: str, now: datetime) -> tuple[datetime | None, datetime | None, str]:
    """(after, before, the text without it) of "from yesterday", "this week", "older than 3 months"."""
    m = _PERIOD.search(text)
    if m is None:
        return None, None, text
    rest = f"{text[: m.start()]} {text[m.end() :]}"
    days = {"hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}
    midnight = now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    if older := m.group("older"):
        n = int(older) if older.isdigit() else _NUMBERS.get(older.lower(), 1)
        return None, now - timedelta(days=n * days[m.group("older_unit").lower()]), rest
    if day := (m.group("day") or "").lower():
        return (
            (midnight - timedelta(days=1), midnight, rest)
            if day in ("yesterday", "last night")
            else (midnight, None, rest)
        )
    unit, span = m.group("unit").lower(), m.group("span").lower()
    if span == "this" and unit != "hour":
        start = {
            "day": midnight,
            "week": midnight - timedelta(days=midnight.weekday()),
            "month": midnight.replace(day=1),
            "year": midnight.replace(month=1, day=1),
        }[unit]
        return start, None, rest
    return now - timedelta(days=int(m.group("many") or 1) * days[unit]), None, rest


def read(which: Any, kind: Kind, now: datetime | None = None) -> Said:
    """What the user (or the model for them) said about which things are meant."""
    now = now or datetime.now(UTC)
    if isinstance(which, bool) or which is None:
        return Said()
    if isinstance(which, int):
        return Said(ids=[which])
    if isinstance(which, (list, tuple)):
        out = Said(plural=len(which) > 1)
        for one in list(which)[:500]:
            part = read(one, kind, now)
            out.ids += part.ids
            out.names += part.names
            out.every |= part.every
        return out
    text = " ".join(str(which).split())
    number = _ITEM_NUMBER.match(text)
    if number is not None:
        return Said(ids=[int(number.group("id"))])
    if quoted := [(m.group("name") or m.group("single")).strip() for m in _QUOTED.finditer(text)]:
        return Said(names=[q for q in quoted if q], plural=len(quoted) > 1)
    if kind.model is WorkspaceFile and (
        files := re.findall(r"[\w()&+,-][\w ()&+,.'-]{0,120}?\.[A-Za-z0-9]{1,5}\b", text)
    ):
        # "the file Budget 2026.xlsx": a file's name is never taken apart
        plain = [
            re.sub(rf"^(?:(?:the|my|this|that|and|{kind.nouns}|called|named)\s+)+", "", f, flags=re.I) for f in files
        ]
        return Said(names=plain, plural=len(plain) > 1)
    out = Said(
        plural=bool(
            re.search(rf"\b(?:{kind.nouns})\b", text, re.I) and not re.search(rf"\b{re.escape(kind.one)}\b", text, re.I)
        )
    )
    out.literal = re.sub(
        rf"^(?:(?:the|my|our|this|that|{kind.nouns}|called|named|titled)\s+)+", "", text, flags=re.I
    ).strip()
    whole = text
    out.after, out.before, text = _time_limits(text, now)
    if kind.finished is not None and _FINISHED.search(text):
        out.finished, text = True, _FINISHED.sub(" ", text)
    if m := _NEWEST.search(text):
        out.newest, text = _count(m, out.plural), _NEWEST.sub(" ", text)
    elif m := _OLDEST.search(text):
        out.oldest, text = _count(m, out.plural), _OLDEST.sub(" ", text)
    if _ALL.search(text):
        out.every, text = True, _ALL.sub(" ", text)
    left = re.sub(rf"\b(?:{kind.nouns})\b", " ", text, flags=re.I)
    words = " ".join(re.findall(r"[\p{L}\p{N}][\p{L}\p{N}'’&.+-]*", left))
    if _AROUND.sub(" ", words).strip():
        if kind.model is Memory:  # "that my last job was in the harbour": a fact, not a choice among memories
            topic = re.sub(rf"\b(?:{kind.nouns})\b", " ", whole, flags=re.I)
            return Said(names=[_LEAD_IN.sub("", " ".join(topic.split()))], plural=True)
        out.names = [_LEAD_IN.sub("", words) or words]
    elif _WHOLE_LIST.search(whole) or (kind.model is Memory and re.search(r"\b(?:me|myself|know)\b", whole, re.I)):
        out.every = True  # "my to-do list", "what you know about me"
    out.plural |= out.every or out.newest > 1 or out.oldest > 1 or out.finished
    return out


# ------------------------------------------------------------------------------------------------ finding
def _name(kind: Kind, row: Any) -> str:
    return _clip(next((n for n in kind.names(row) if n and n.strip()), "") or f"{kind.one} {row.id}", 160)


def _by_name(kind: Kind, rows: Sequence[Any], words: str) -> list[Any]:
    """The rows the words name: first by their name, then by what else belongs to them (tags, the text of a note)."""
    core = " ".join(w for w in words.split() if not _AROUND.fullmatch(w)) or words
    texts = [list(kind.names(r)) for r in rows]
    for wanted in dict.fromkeys((words, core)):
        for level in range(max((len(t) for t in texts), default=0)):
            there = [(r, t[level]) for r, t in zip(rows, texts, strict=True) if level < len(t) and t[level].strip()]
            if found := names.match_name(wanted, [text for _row, text in there]):
                return [there[i][0] for i in found]
    want = set(names.stems(core, noise=False))
    return [r for r, t in zip(rows, texts, strict=True) if want and want <= set(names.stems(" ".join(t)))]


async def _newest(db: AsyncSession, kind: Kind, where: list[Any]) -> list[Any]:
    stmt = select(kind.model).where(*where).order_by(kind.model.created_at.desc(), kind.model.id.desc())
    return list((await db.execute(stmt.limit(LOOK_AT))).scalars())


async def find(db: AsyncSession, kind: Kind, which: Any, *, plural: bool = False, now: datetime | None = None) -> Found:
    """The things ``which`` means, newest first. ``plural``: the request speaks of several ("my songs about rain")."""
    now = now or datetime.now(UTC)
    said = read(which, kind, now)
    out, limit = Found(kind), max(1, LIMITS["delete_items_per_request"])
    plural = plural or said.plural
    if said.ids:
        rows = list(
            (
                await db.execute(
                    select(kind.model)
                    .where(kind.model.id.in_(said.ids[:500]), *kind.where())
                    .order_by(kind.model.id.desc())
                )
            ).scalars()
        )
        if not rows and not said.names:
            out.problem = f"There is no {kind.one} with the number {', '.join(map(str, said.ids[:5]))}."
        out.things = [Thing(r.id, _name(kind, r), kind.detail(r)) for r in rows[:limit]]
        if not said.names:
            return out
    if kind.model is Memory and said.names:
        return await _memories(db, kind, said, out, limit)
    where = [
        *kind.where(),
        *([kind.finished()] if said.finished and kind.finished else []),
        *([kind.model.created_at >= said.after] if said.after else []),
        *([kind.model.created_at < said.before] if said.before else []),
    ]
    rows = await _newest(db, kind, where)
    if said.literal:
        title = names.stems(said.literal, noise=False)
        same = [r for r in await _newest(db, kind, kind.where()) if names.stems(_name(kind, r), noise=False) == title]
        if same:
            only = len(same) == 1 or plural
            out.things += [Thing(r.id, _name(kind, r), kind.detail(r), on=only) for r in same[:limit]]
            return out
    if said.names:
        hits: list[Any] = []
        for words in said.names:
            hits += [r for r in _by_name(kind, rows, words) if r not in hits]
        if not hits and not out.things:
            near = "; ".join(f"“{_name(kind, r)[:60]}”" for r in rows[:5])
            out.problem = f"No {kind.one} fits “{_clip(' / '.join(said.names), 80)}”." + (
                f" The newest {kind.many}: {near}." if near else f" There are no {kind.many}."
            )
            return out
        rows = hits
    if not rows and not out.things:
        out.problem = f"There are no {'such ' if said.clear else ''}{kind.many}."
        return out
    if said.newest or said.oldest:
        rows = rows[: said.newest] if said.newest else rows[::-1][: said.oldest]
    sure = len(rows) == 1 or (said.clear and plural) or len(said.names) >= len(rows)
    if not sure:  # "delete my song", or three songs of that name: the user ticks the one that is meant
        rows, out.more = rows[:CHOICES], 0
    else:
        rows, out.more = rows[: limit - len(out.things)], max(0, len(rows) - (limit - len(out.things)))
    have = {t.id for t in out.things}
    out.things += [Thing(r.id, _name(kind, r), kind.detail(r), on=sure) for r in rows if r.id not in have]
    return out


async def _memories(db: AsyncSession, kind: Kind, said: Said, out: Found, limit: int) -> Found:
    """Memories are found by what they are about: the same search as "Forget" on the Memory page."""
    from app.services.memory import find_about

    have = {t.id for t in out.things}
    for topic in said.names:
        hits, total = await find_about(db, topic, limit=limit)
        hits = [h for h in hits if h[0].kind not in _OWN_MEMORIES and h[0].id not in have]
        mentions = any(score >= 1.0 for _row, _why, score in hits)
        for n, (row, why, score) in enumerate(hits):
            # what only sounds alike is offered, not ticked - unless nothing mentions it and this one comes closest
            on = score >= 1.0 or (not mentions and n == 0)
            out.things.append(Thing(row.id, _name(kind, row), kind.detail(row), on=on, why=why))
            have.add(row.id)
        out.more = max(out.more, total - len(hits))
    if not out.things:
        out.problem = f"I remember nothing about “{_clip(' / '.join(said.names), 80)}”."
    return out


# ------------------------------------------------------------------------------------------------ deleting
async def remove(db: AsyncSession, kind: Kind, ids: Sequence[int], *, user_id: int | None = None) -> dict[str, Any]:
    """Delete exactly these things (the user has just approved this list), and say which went and which did not."""
    from app.services import file_ops
    from app.services.notifications import audit

    gone, failed = [], []
    for item_id in dict.fromkeys(int(i) for i in ids):
        row = await db.get(kind.model, item_id)
        if row is None or (kind.model is WorkspaceFile and row.deleted):
            continue  # gone already: what the user wanted
        name = _name(kind, row)
        try:
            if kind.model is WorkspaceFile:
                await file_ops.trash_file(db, row, user_id=user_id, by="ai")
            elif kind.model is MediaItem:
                await _remove_media(db, row, user_id)
            else:
                await db.delete(row)
                await db.commit()
                await sync(user_id, kind.entity, "delete", item_id)
            gone.append(name)
        except file_ops.FileOpError as exc:  # e.g. open in another program
            failed.append(f"“{name}”: {exc}")
    if kind.model is Memory and gone:  # like the Memory page; the approval itself is on record for every kind
        await audit("memory.forget", counted(kind, len(gone)), {"count": len(gone)})
    return {
        "ok": bool(gone) or not failed,
        "deleted": len(gone),
        "names": gone[:50],
        "failed": failed[:20],
        "message": told(kind, gone, failed),
    }


async def _remove_media(db: AsyncSession, item: MediaItem, user_id: int | None) -> None:
    from app.services import file_ops
    from app.services.media import library

    file = await db.get(WorkspaceFile, item.file_id) if item.file_id else None
    if file is None or file.deleted:  # a saved link, or an entry whose file is gone: there is only the entry
        await library.remove_item(item.id, user_id=user_id)
        return
    await file_ops.trash_file(db, file, user_id=user_id, by="ai")  # out of the library while it is in the bin


def counted(kind: Kind, n: int) -> str:
    return f"{n} {kind.one if n == 1 else kind.many}"


def told(kind: Kind, gone: Sequence[str], failed: Sequence[str] = ()) -> str:
    """What happened, in words: this is the answer in the chat. It quotes the things, so it goes nowhere else."""
    if not gone and not failed:
        return f"The {kind.many if kind.many != 'items' else 'things'} were already gone."
    parts = []
    if gone:
        shown = ", ".join(f"“{n}”" for n in gone[:8]) + (f" and {len(gone) - 8} more" if len(gone) > 8 else "")
        parts.append(
            f"Deleted the {kind.one} {shown}." if len(gone) == 1 else f"Deleted {counted(kind, len(gone))}: {shown}."
        )
        if kind.restorable:
            them = "It is" if len(gone) == 1 else "They are"
            parts.append(
                f"{them} in the [recycle bin](/files?view=recycle) for {LIMITS['recycle_days']} days, where you can "
                "restore " + ("it." if len(gone) == 1 else "them.")
            )
        elif kind.model is Memory:
            parts.append(
                "The chats in which you said it are still there; delete those as well if you want it gone everywhere."
            )
    if failed:
        parts.append("Not deleted - " + "; ".join(failed[:8]) + ".")
    return " ".join(parts)


# ------------------------------------------------------------------------------------------------ bringing back
#: What went into the recycle bin within this time belongs to one deletion ("bring them back").
_ONE_GO = timedelta(seconds=90)


async def bring_back(db: AsyncSession, which: Any, *, user_id: int | None = None) -> dict[str, Any]:
    """Files (and the songs, pictures and videos of the library) out of the recycle bin: by name, "all", or - when no
    name is said - what was deleted last. Needs no approval: nothing is lost by it."""
    from app.services import file_ops

    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined")
    rows = list(
        (
            await db.execute(stmt.order_by(WorkspaceFile.deleted_at.desc(), WorkspaceFile.id.desc()).limit(LOOK_AT))
        ).scalars()
    )
    if not rows:
        return {"ok": False, "retryable": False, "error": "The recycle bin is empty - there is nothing to bring back."}
    items = (
        await db.execute(select(MediaItem.file_id, MediaItem.title).where(MediaItem.file_id.in_([r.id for r in rows])))
    ).all()
    titles = {file_id: title for file_id, title in items}
    kind = Kind(
        "file",
        "files",
        WorkspaceFile,
        lambda f: [titles.get(f.id) or f.name, f.name, _stem(f.name)],
        _file_detail,
        "file",
        "/files",
        rf"{KINDS['file'].nouns}|{KINDS['media'].nouns}|deleted|recycle\s+bin|trash(?:ed)?|bin|back",
    )
    said = read(which, kind)
    if said.ids:
        chosen = [r for r in rows if r.id in said.ids]
    elif said.names:
        chosen = []
        for words in said.names:
            chosen += [r for r in _by_name(kind, rows, words) if r not in chosen]
        if len(chosen) > 1 and not said.plural:
            chosen = chosen[:1]  # several of that name were deleted: the one that went last
    elif said.every:
        chosen = rows
    else:
        last = _aware(rows[0].deleted_at) or datetime.now(UTC)
        together = [r for r in rows if last - (_aware(r.deleted_at) or last) <= _ONE_GO]
        chosen = together[: said.newest] if said.newest else together
    if not chosen:
        near = ", ".join(f"“{_name(kind, r)}”" for r in rows[:6])
        return {"ok": False, "retryable": False, "error": f"That is not in the recycle bin. Deleted last: {near}."}
    back, failed = [], []
    for row in chosen[: LIMITS["delete_items_per_request"]]:
        name = _name(kind, row)
        try:
            await file_ops.restore_from_trash(db, row, user_id=user_id)
            back.append(name)
        except file_ops.FileOpError as exc:
            failed.append(f"“{name}”: {exc}")
    shown = ", ".join(f"“{n}”" for n in back[:8]) + (f" and {len(back) - 8} more" if len(back) > 8 else "")
    parts = [f"Back again: {shown}."] if back else []
    if failed:
        parts.append("Not restored - " + "; ".join(failed[:8]) + ".")
    return {
        "ok": bool(back),
        "restored": len(back),
        "names": back[:50],
        "failed": failed[:20],
        "message": " ".join(parts),
        **({} if back else {"error": " ".join(parts)}),
    }
