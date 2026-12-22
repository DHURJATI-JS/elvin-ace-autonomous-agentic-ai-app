"""The failure playbook: every tool failure is kept in a structured form, the database concludes from the failures what
to do about each kind, and the next failure of that kind is handled by that instruction - exactly, without asking a
model to guess again.

**Record.** :func:`record_failure` stores one ``tool_failures`` row per failed tool call: the tool, the signature of
the error, the intents of the request, the argument that failed, and later what came of it (:func:`settle`): which
other way was tried, and whether it worked. A signature (:func:`signature_of`) keeps only words of a fixed, public
vocabulary; quoted values, names, numbers, addresses, paths and unknown words become placeholders. "No device matches
“my pc everydat”" and "No device matches 'office pc xyz'" are both ``no device matches <value>`` - and no signature
can hold anything personal. The raw error, the arguments and the fix are encrypted.

**Conclude.** :func:`conclude` groups the failures of one tool and signature by the fix that was tried. A fix that
worked at least ``PLAYBOOK_MIN_SUCCESSES`` times (2) and in ``PLAYBOOK_MIN_RATE_PCT`` % of its tries (70) becomes a
rule: the cause, the exact instruction and the action - which tool to call with which arguments, taken from the failed
call (``$url`` = the failed call's ``url``, ``$device|device`` = the paired device its words name), or a question for
the user. Common failures have a built-in rule from the start (:data:`BUILTINS`).

**Use.** The planner (section "Failure playbook") asks :func:`prescribe` first when a step failed; failed scheduled
actions get one more try the same way (:func:`scheduled_fix`). A rule changes nothing about safety: its steps pass the
same approval, data-flow and budget rules as every other step. What came of it moves the rule's confidence; below
``PLAYBOOK_DEMOTE_BELOW_PCT`` % (45) it is demoted and no longer used until new failures show that it works again. The
user can switch a rule off on the Memory page (app/routers/playbook.py).

**Answers.** When the user's answer to a question fixed a failure, :func:`learn_from_answer` records it: the same
failure then leads to that question at once, instead of a guess.

**Origin.** Failures in the AI training runs (``training_data.is_training_chat``) are marked "training". A rule that
the training runs alone support is training data and may be published (training/playbook.json); rules that needed the
user's own runs never are.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

import regex as re
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env
from app.db.session import get_sessionmaker
from app.models.playbook_models import PlaybookRule, ToolFailure
from app.services.realtime import sync

logger = logging.getLogger(__name__)

__all__ = ["BUILTINS", "Prescription", "ScheduledFix", "ScheduledQuestion", "applied", "conclude", "fix_of",
           "learn_from_answer", "prescribe", "record_failure", "rule_dict", "scheduled_fix", "set_enabled", "settle",
           "signature_of"]

ENABLED = env("PLAYBOOK_ENABLED", True, bool)
#: a fix becomes a rule after this many successes ...
MIN_SUCCESSES = env("PLAYBOOK_MIN_SUCCESSES", 2, int)
#: ... when it worked in at least this % of its tries
MIN_RATE_PCT = env("PLAYBOOK_MIN_RATE_PCT", 70, int)
#: a rule whose confidence falls below this % is demoted
DEMOTE_BELOW_PCT = env("PLAYBOOK_DEMOTE_BELOW_PCT", 45, int)
#: how long / how many failures are kept
KEEP_DAYS = env("PLAYBOOK_KEEP_DAYS", 180, int)
KEEP_ROWS = env("PLAYBOOK_KEEP_ROWS", 5000, int)
#: how much one outcome moves a rule's confidence (two failures in a row demote a built-in rule)
LEARNING_RATE = 0.3
BUILTIN_CONFIDENCE = 0.7
WAIT_MAX_S = 10.0
OPEN_HOURS = 24  # an open failure is settled within a day (an approval may take hours)
_prune_at = 0.0


def _now() -> datetime:
    return datetime.now(UTC)


# =============================================================================================== signatures
#: Every word a signature may hold. Anything else becomes ``<w>``: a name, a message or a file title never gets in.
WORDS = frozenset("""
    a about above accept accepted access account action active address admin administrator after again agent all allow
    answer answered answers connections office refuses reported reports
    allowed already an and another any api app are argument arguments as ask asked at authentication available back bad
    be because been before below binary block blocked body both browser busy button by bytes call called can cancelled
    cannot captcha certificate changed characters check clear click clicked clipboard close closed code column command
    complete configured confirm confirmed connect connected connection console contact content control copy could
    create created current damaged data database day days declined delete deleted denied detected device devices dialog
    did different directory disabled disk display dns do does domain done download downloaded driver due duplicate
    during each element elevated elevation empty enabled end endpoint enough enter entry error errors every exist
    exists exit expected expired extension failed failure feature field file files find finished first focus folder
    for forbidden format found free from full gateway get given gone got gpu group had handle has have header hour
    hourly host icon id if image in incomplete index input installed instead internal internet into invalid is issue it
    item its job key keyboard large last later least limit limited line link list load loaded loading local lock
    locked log login long longer lost mail main many match matches maximum may mean memory message minute missing mode
    model moment monitor more most mouse must name named need needed needs network never new no none not nothing now
    number of off offline on once one online only open opened operation option or other out output over page paired
    parameter parse part password path permission picture play port possible pressed private problem process program
    protected proxy public queue quota range rate reach reached read ready reason received recipient recycle refused
    registered rejected remote removed rendered reply request requested requests required requires reset resolve
    resolved resource response restart result results retry returned right rights route row run running same save saved
    screen screenshot scroll search second seconds see select selected send sender sent server service session set
    several sheet short should shown sign signed site size slow so some space start started state status step still stop
    stopped storage stream such support supported switched system tab table target temporarily text than that the their
    them then there these they this time timed timeout times title to token too tool total trusted try trying type
    typed unable unauthorized unavailable unexpected unknown unpaired unreachable unsupported until up update upload
    uploaded url use used user valid value version very video virus visible wait waiting want was way web went were
    what when which while will window windows with within without word words work working write written wrong yet you
    your zero attributeerror clienterror connectionerror connecterror connecttimeout httperror indexerror
    jsondecodeerror keyerror oserror permissionerror readtimeout runtimeerror timeouterror typeerror valueerror
""".split())  # noqa: SIM905 - readable as words

_QUOTED = re.compile(r"“[^”\n]*”|«[^»\n]*»|‘[^’\n]*’(?![\w])|\"[^\"\n]*\"|`[^`\n]*`|(?<!\w)'[^\n]*?'(?!\w)")
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,12}://\S+|\bwww\.\S+")
_EMAIL = re.compile(r"\S+@\S+")
_PATH = re.compile(r"(?<!\w)[A-Za-z]:[\\/]\S*|\\\\\S+|(?<![\w.])~?/?(?:[\w.-]+/)+[\w.-]*")
_IP = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![\w.])|(?<![\w:])(?:[0-9a-f]{0,4}:){3,7}[0-9a-f]{0,4}",
                 re.I)
_DOTTED = re.compile(r"\b[\w-]+(?:\.[\w-]+)+\b")  # host names, file names, tool names
_HTTP = re.compile(r"(?i)\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|code)\s*[:=#]?\s*([1-5]\d\d)\b")
_ID = re.compile(r"(?i)\b(?=[0-9a-f-]*\d)[0-9a-f]{8}(?:-?[0-9a-f]{4,}){1,4}\b|#\d+")
_NUMBER = re.compile(r"(?<![\w<])[-+]?\d[\d.,:/]*\s?(?:%|[a-z]{1,2}\b)?", re.I)
#: who the sentence is about ("Gaming PC is offline"): a name, whatever its words are
_SUBJECT = re.compile(r"^.{1,80}?(?=\s+(?:is|was|went|has\s+gone)\s+(?:now\s+|currently\s+)?(?:offline|unreachable|"
                      r"disconnected|blocked|busy|not\s+(?:paired|connected|reachable|online|responding)))", re.I)
_FIRST = re.compile(r"[.;!?](?=\s|$)|\s+[-–—]\s+|\n|\s+\(")
_TOKEN = re.compile(r"<[a-z]+>|http[1-5]\d\d|\p{L}+(?:['’]\p{L}+)?")
#: "can't", "didn't" -> "cannot", "did not": one spelling per failure
_NOT = ((re.compile(r"\bcan['’]t\b", re.I), "cannot"), (re.compile(r"\bwon['’]t\b", re.I), "will not"),
        (re.compile(r"(?<=\p{L})n['’]t\b", re.I), " not"))


def signature_of(error: Any, names: tuple[str, ...] = ()) -> str:
    """The error without its values (see the module docstring); "" when nothing recognisable is left."""
    text = " ".join(str(error or "").split())[:2000]
    for rx, plain in _NOT:
        text = rx.sub(plain, text)
    for name in names:  # this install's devices and contacts, longest first
        if name.casefold() in text.casefold():
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " <name> ", text, flags=re.I)
    for rx, label in ((_QUOTED, "<value>"), (_URL, "<url>"), (_EMAIL, "<mail>"), (_PATH, "<path>"), (_IP, "<ip>"),
                      (_ID, "<id>")):
        text = rx.sub(f" {label} ", text)
    text = _SUBJECT.sub("<name>", _HTTP.sub(lambda m: f" http{m.group(1)} ", text).strip())
    text = _NUMBER.sub(" <n> ", _DOTTED.sub(" <w> ", text))
    pieces = [p for p in _FIRST.split(text) if p and p.strip()]
    out = _words(pieces[0]) if pieces else []
    if len([t for t in out if t in WORDS or t.startswith("http")]) < 2 and len(pieces) > 1:
        out += _words(pieces[1])  # "ValueError. Something went wrong": the first part says too little
    while out and out[-1] == "<w>":
        out.pop()
    while out and out[0] == "<w>":
        out.pop(0)
    signature = " ".join(out)[:240].strip()
    return signature if re.search(r"\p{L}{2,}", re.sub(r"<\w+>", "", signature)) else ""


def _words(text: str) -> list[str]:
    out: list[str] = []
    for token in _TOKEN.findall(text):
        word = re.sub(r"['’]\p{L}+$", "", token.casefold())
        if not (word.startswith("<") or re.fullmatch(r"http\d{3}", word) or word in WORDS):
            word = "<w>"
        if not (word.startswith("<") and out and out[-1] == word):
            out.append(word)
    return out


_names_cache: tuple[float, tuple[str, ...]] = (0.0, ())


async def private_names() -> tuple[str, ...]:
    """Names of this install's devices and contacts (longest first; cached for a minute)."""
    global _names_cache
    if time.monotonic() - _names_cache[0] < 60 and _names_cache[0]:
        return _names_cache[1]
    from app.models.devices import Device
    from app.models.productivity import Contact

    async with get_sessionmaker()() as db:
        found = [*(await db.execute(select(Device.name))).scalars(), *(await db.execute(select(Device.hostname)))
                 .scalars(), *(await db.execute(select(Contact.name))).scalars()]
        await db.commit()
    names = {" ".join(str(n).split()) for n in found if n}
    out = tuple(sorted((n for n in names if len(n) >= 3), key=lambda n: (-len(n), n)))
    _names_cache = (time.monotonic(), out)
    return out


async def _signature(error: Any) -> str:
    try:
        names = await private_names()
    except Exception:  # the vocabulary alone keeps unknown words out
        logger.debug("names for failure signatures unavailable", exc_info=True)
        names = ()
    return signature_of(error, names)


def failed_arg(error: str, args: dict[str, Any] | None) -> str | None:
    """The argument the error is about: its value is quoted in the error, or its name is mentioned."""
    low = str(error or "").casefold()
    quoted = [q.strip("“”«»‘’\"`'").casefold() for q in _QUOTED.findall(str(error or ""))]
    for key, value in (args or {}).items():
        text = " ".join(str(value).split()).casefold() if isinstance(value, (str, int)) else ""
        if len(text) >= 2 and any(text == q or (len(q) >= 8 and text.startswith(q.rstrip("…"))) for q in quoted if q):
            return str(key)[:64]
    for key, value in (args or {}).items():
        if isinstance(value, str) and len(value) >= 4 and value.casefold() in low:
            return str(key)[:64]
    return next((str(k)[:64] for k in args or {} if re.search(rf"\b{re.escape(str(k))}\b", str(error or ""))), None)


# =============================================================================================== built-in rules
#: Never worked around, whatever a rule says: the user's decisions and the safety checks.
NEVER = re.compile(
    r"\b(?:declined|did\s+not\s+approve|not\s+approved?|said\s+no|needs?\s+(?:your|the\s+user'?s)\s+approval|"
    r"private\s+(?:address|network|tab)|network\s+guard|unsafe|is\s+blocked|step\s+budget|wrong\s+password|"
    r"refused:|not\s+on\s+the\s+allow-?list|only\s+allow-?listed)", re.I)


@dataclass(frozen=True)
class Builtin:
    """A rule shipped with the app. ``tools``: comma-separated patterns; ``match``: a regex on the signature."""

    key: str
    tools: str
    match: str
    signature: str
    cause: str
    instruction: str
    action: dict[str, Any]


def _again(**args: Any) -> dict[str, Any]:
    """The same tool once more, with the failed call's arguments and these changes."""
    return {"tool": "$tool", "args": {"*": "$*", **args}}


BUILTINS: tuple[Builtin, ...] = (
    Builtin("device-name-words", "device.*", r"^no device matches", "no device matches <value>",
            "The device name still had other words of the sentence in it (or a typo), so no paired device is called "
            "that.",
            "Run the same step again on the paired device that the words name (“my pc everyday” → “my pc”). If none "
            "fits, ask the user: “Which device did you mean?”",
            {"do": "use", "steps": [_again(device="$device|device")],
             "otherwise": {"do": "ask", "arg": "device", "question": "Which device did you mean?"}}),
    Builtin("device-offline", "device.*", r"\bis offline\b|\bwent offline\b|\bnot connected\b|\bno agent\b",
            "<name> is offline", "The Elvin agent on that device is not running, or the device is off.",
            "Do not try again and do not switch to another device. Tell the user to switch that device on (its Elvin "
            "agent must run), then to ask again.",
            {"do": "stop", "say": "switch that device on, then ask again"}),
    Builtin("file-access", "files.*,office.*,data.*", r"^not allowed yet\b", "not allowed yet",
            "The user has not confirmed this file for this chat yet.",
            "Ask for access to the file (files.request_access shows the user a preview), then run the same step again.",
            {"do": "use", "steps": [
                {"tool": "files.request_access", "args": {"file_id": "$file_id",
                                                          "purpose": "It is needed for what you asked."}}, _again()]}),
    Builtin("file-missing", "files.*,office.*,data.*",
            r"^(?:the |that )?(?:<w> )?file (?:not found|is missing|does not exist)|^no such file",
            "file not found", "The file was moved, renamed or deleted, or its number was guessed.",
            "Find the file by the name the user gave and let the user confirm it (files.request_access), then run the "
            "same step with it. Without a name, ask which file is meant - never guess a file number.",
            {"do": "use", "steps": [
                {"tool": "files.request_access", "args": {"file_id": "$*|file",
                                                          "purpose": "It looks like the file you mean."}},
                _again(file_id="$*|file")],
             "otherwise": {"do": "stop", "say": "say that the file was not found and ask for its exact name"}}),
    Builtin("web-forbidden", "web.fetch", r"\bhttp(?:401|403|406|451)\b|\bforbidden\b|\baccess denied\b|\bcaptcha\b",
            "http403", "The site refuses a plain download; it answers a real browser.",
            "Open the same address in the built-in browser (browser.open), then read the page (browser.read).",
            {"do": "use", "steps": [{"tool": "browser.open", "args": {"url": "$url"}},
                                    {"tool": "browser.read", "args": {"tab": "{{alt1.tab}}"}}]}),
    Builtin("web-not-found", "web.fetch,browser.open", r"\bhttp(?:404|410)\b|\bpage (?:not found|does not exist)\b",
            "http404", "That page does not exist (any more): the address was guessed or is out of date.",
            "Do not guess another address: search the web for what the address is about and read the best result.",
            {"do": "use", "steps": [{"tool": "web.search", "args": {"query": "$url|words"}},
                                    {"tool": "web.fetch", "args": {"url": "{{alt1.results.0.url}}"}}]}),
    Builtin("rate-limit", "web.fetch,browser.*,github.*,market.*,news.*,media.search_videos,api.*",
            r"\bhttp429\b|\brate limit|\btoo many requests\b", "http429",
            "Too many requests in a short time: the service only wants a pause.",
            "Wait a few seconds, then run exactly the same step once more.",
            {"do": "use", "wait_s": 5, "steps": [_again()]}),
    Builtin("send-limit", "email.*,social.*", r"\blimit reached\b", "<w> limit reached",
            "The hourly or daily sending limit is reached.",
            "Do not send it another way. Tell the user that the message is kept and can be sent when the limit allows.",
            {"do": "stop", "say": "tell the user the sending limit is reached and the message is kept for later"}),
    Builtin("no-answer", "*", r"^timed out\b|\btimeout\b|\btimeouterror\b|\b(?:read|connect)timeout\b",
            "timed out after <n>", "The service did not answer in time.",
            "Run the same step once more - only when it reads something, never when it changes or sends something.",
            {"do": "use", "reads_only": True, "wait_s": 2, "steps": [_again()]}),
    Builtin("admin-rights", "device.run_console",
            r"\badministrator\b|\belevat|\baccess is denied\b|\bpermission denied\b",
            "requires administrator rights", "The command needs administrator rights on that device.",
            "Run the same command again as administrator (elevated = true). The user approves it first.",
            {"do": "use", "steps": [_again(elevated=True)]}),
    Builtin("permission", "files.*,office.*,code.*,browser.*", r"\bpermission denied\b|\bpermissionerror\b|"
                                                               r"\baccess is denied\b|\bmissing permission\b",
            "permission denied", "The app or the account has no permission for this.",
            "Do not look for a way around it. Tell the user which permission is missing and where to allow it.",
            {"do": "stop", "say": "tell the user which permission is missing and where to allow it"}),
)


async def ensure_builtins(db: AsyncSession) -> dict[str, PlaybookRule]:
    """The built-in rules' rows (statistics and the user's switch): created when missing, their texts kept current."""
    keys = [f"builtin:{b.key}" for b in BUILTINS]
    rows = {r.key: r for r in (await db.execute(select(PlaybookRule).where(PlaybookRule.key.in_(keys)))).scalars()}
    missing = [b for b in BUILTINS if f"builtin:{b.key}" not in rows]
    if missing:
        try:
            async with db.begin_nested():
                for b in missing:
                    db.add(PlaybookRule(key=f"builtin:{b.key}", origin="builtin", confidence=BUILTIN_CONFIDENCE,
                                        tool=b.tools[:80], signature=b.signature, cause=b.cause,
                                        instruction=b.instruction, action=b.action))
        except IntegrityError:  # another process added them at this very moment
            logger.debug("built-in rules were added meanwhile")
        rows = {r.key: r for r in (await db.execute(select(PlaybookRule).where(PlaybookRule.key.in_(keys)))).scalars()}
    for b in BUILTINS:
        text = {"tool": b.tools[:80], "signature": b.signature, "cause": b.cause, "instruction": b.instruction,
                "action": b.action}
        for name, value in text.items():
            if getattr(rows[f"builtin:{b.key}"], name) != value:
                setattr(rows[f"builtin:{b.key}"], name, value)
    await db.flush()
    return rows


# =============================================================================================== recording
async def _origin(chat_id: int | None) -> str:
    from app.services.training_data import is_training_chat

    return "training" if await is_training_chat(chat_id) else "user"


async def record_failure(*, tool: str, error: Any, args: dict[str, Any] | None = None, chat_id: int | None = None,
                         intent: str = "") -> int | None:
    """Store one failed tool call (called by ``memory.record_error`` for every failed planner step, and by scheduled
    actions). Never raises."""
    from app.services import api_scope

    if not ENABLED or await api_scope.current(chat_id) is not None:  # failures in API chats teach nothing here
        return None
    try:
        raw = str(error or "")[:2000]
        signature = await _signature(raw)
        origin = await _origin(chat_id)
        kept = args if isinstance(args, dict) else {}
        async with get_sessionmaker()() as db:
            row = ToolFailure(tool=str(tool)[:80], signature=signature, intent=str(intent or "")[:80],
                              arg=failed_arg(raw, kept), raw=raw, args=_small(kept), origin=origin,
                              chat_id=int(chat_id) if chat_id else None)
            db.add(row)
            await db.flush()
            await _prune(db)
            await db.commit()
            return row.id
    except Exception:
        logger.warning("could not record the failure of %s", tool, exc_info=True)
        return None


async def note_intent(*, tool: str, error: Any, chat_id: int | None, intent: str) -> None:
    """What the request was about: the planner knows it, the failed tool does not."""
    signature = await _signature(error)
    async with get_sessionmaker()() as db:
        row = await _open_failure(db, tool, signature, chat_id)
        if row is not None and not row.intent:
            row.intent = intent[:80]
        await db.commit()


def _small(args: dict[str, Any]) -> dict[str, Any]:
    return {str(k)[:64]: v if isinstance(v, (int, float, bool)) or v is None else str(v)[:500]
            if not isinstance(v, (dict, list)) else json.loads(json.dumps(v, default=str)[:2000])
            if len(json.dumps(v, default=str)) <= 2000 else "…" for k, v in list(args.items())[:20]}


async def _prune(db: AsyncSession) -> None:
    global _prune_at
    if time.monotonic() - _prune_at < 3600 and _prune_at:
        return
    _prune_at = time.monotonic()
    old = delete(ToolFailure).where(ToolFailure.created_at < _now() - timedelta(days=KEEP_DAYS))
    await db.execute(old.execution_options(synchronize_session=False))
    newest = select(ToolFailure.id).order_by(ToolFailure.id.desc()).offset(max(1, KEEP_ROWS)).limit(1)
    cut = (await db.execute(newest)).scalar()
    if cut is not None:
        await db.execute(delete(ToolFailure).where(ToolFailure.id <= cut).execution_options(synchronize_session=False))


async def _open_failure(db: AsyncSession, tool: str, signature: str, chat_id: int | None) -> ToolFailure | None:
    since = _now() - timedelta(hours=OPEN_HOURS)
    where = [ToolFailure.tool == tool, ToolFailure.signature == signature, ToolFailure.outcome == "open",
             ToolFailure.created_at >= since]
    where.append(ToolFailure.chat_id == chat_id if chat_id else ToolFailure.chat_id.is_(None))
    return (await db.execute(select(ToolFailure).where(*where).order_by(ToolFailure.id.desc()).limit(1))
            ).scalars().first()


# =============================================================================================== fixes
#: Tools that only look: an answer is not fixed by them alone.
LOOKS = frozenset({"device.screenshot", "device.list", "browser.screenshot", "browser.scan", "browser.locate",
                   "browser.ocr", "browser.tabs", "system.status", "files.list"})
_COUNTS = frozenset({"limit", "offset", "max_chars", "max_width", "nth", "max_steps"})


def _enum(tool: str, name: str) -> list[Any]:
    from app.skills.tools import TOOLS

    spec = ((TOOLS[tool].params.get("properties") or {}).get(name) or {}) if tool in TOOLS else {}
    return list(spec.get("enum") or []) if isinstance(spec, dict) else []


def _leading(new: Any, old: Any) -> bool:
    a, b = str(new or "").casefold().split(), str(old or "").casefold().split()
    return bool(a) and len(a) < len(b) and b[: len(a)] == a


def _general(tool: str, name: str, value: Any, failed: dict[str, Any], earlier: list[str], request: str) -> Any:
    """One argument of a fix in general form, or None when it holds something specific."""
    if isinstance(value, str) and "{{" in value:
        out = value
        for number, sid in enumerate(earlier, 1):
            out = re.sub(rf"\bsteps\.{re.escape(sid)}(?=[.\[|\s}}])", f"alt{number}", out)
        return None if re.search(r"\b(?:steps|input|context)\.", out) else out
    if failed.get(name) == value:
        return f"${name}"
    if isinstance(value, bool) or (isinstance(value, int) and name in _COUNTS and 0 <= value <= 100_000):
        return value
    if isinstance(value, str) and value in _enum(tool, name):
        return value
    if name == "device" and _leading(value, failed.get(name)):
        return "$device|device"
    if isinstance(value, str) and len(value) >= 8 and value == request[: len(value)]:
        return "$request"
    same = next((k for k, v in failed.items() if isinstance(v, str) and len(v) >= 3 and v == value), None)
    return f"${same}" if same else None


def fix_of(tool: str, args: dict[str, Any], tried: list[tuple[str, str, dict[str, Any]]],
           request: str = "") -> dict[str, Any]:
    """The other way that was tried, in general form: ``tried`` = ``[(step id, tool, args)]``. Arguments come from the
    failed call (``$url``), the request (``$request``), an earlier step of the fix (``{{alt1.tab}}``) or are plain
    switches and choices of the tool. When one holds anything else (a search text, a title), only the tools are kept
    (``{"do": "hint"}``) and the model finds the arguments."""
    failed = args or {}
    steps, ids = [], []
    for sid, name, step_args in tried[:4]:
        same_tool = name == tool
        general: dict[str, Any] = {}
        for key, value in (step_args or {}).items():
            if same_tool and key in failed and failed[key] == value:
                continue  # "$*" brings it along
            found = _general(name, key, value, failed, ids, request)
            if found is None:
                return {"do": "hint", "tools": [t for _, t, _ in tried[:4]]}
            general[key] = found
        if same_tool:
            general = {"*": "$*", **general}
            dropped = sorted(k for k in failed if k not in (step_args or {}))
            steps.append({"tool": "$tool", "args": general, **({"drop": dropped} if dropped else {})})
        else:
            steps.append({"tool": name, "args": general})
        ids.append(sid)
    return {"do": "use", "steps": steps}


def fix_key(fix: dict[str, Any]) -> str:
    shape = {k: v for k, v in fix.items() if k in ("do", "steps", "tools", "arg", "wait_s")}
    blob = json.dumps(shape, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"{fix.get('do', 'use')}:{hashlib.sha256(blob.encode()).hexdigest()[:16]}"


async def settle(*, tool: str, error: Any, args: dict[str, Any] | None, chat_id: int | None, worked: bool,
                 tried: list[tuple[str, str, dict[str, Any]]] | None = None, via: str = "model", intent: str = "",
                 request: str = "", fix: dict[str, Any] | None = None) -> None:
    """What came of a failure: the fix that was tried (``tried`` steps, or a ready ``fix``) and whether it worked.
    Updates the rule that prescribed it, then concludes anew. Never raises."""
    from app.services import api_scope

    if not ENABLED or await api_scope.current(chat_id) is not None:
        return
    try:
        signature = await _signature(error)
        origin = await _origin(chat_id)
        fix = fix or (fix_of(tool, args or {}, tried, request) if tried else None)
        async with get_sessionmaker()() as db:
            row = await _open_failure(db, tool, signature, chat_id)
            if row is None:
                row = ToolFailure(tool=tool[:80], signature=signature, raw=str(error or "")[:2000],
                                  arg=failed_arg(str(error or ""), args), args=_small(args or {}), origin=origin,
                                  chat_id=int(chat_id) if chat_id else None)
                db.add(row)
            row.outcome, row.via = "fixed" if worked else "failed", "rule" if row.rule_id else via
            row.intent = str(intent or row.intent or "")[:80]
            if fix is not None:
                row.fix, row.fix_key = fix, fix_key(fix)
            await db.flush()
            rule = await db.get(PlaybookRule, row.rule_id) if row.rule_id else None
            if rule is not None:
                _score(rule, worked, row.id)
            if row.via != "rule" and fix is not None and signature:
                await conclude(db, tool, signature)
            await db.commit()
        await sync(None, "playbook", "update", None, {"tool": tool})
    except Exception:
        logger.warning("could not record what came of the failure of %s", tool, exc_info=True)


def _score(rule: PlaybookRule, worked: bool, failure_id: int) -> None:
    rule.tries = (rule.tries or 0) + 1
    rule.successes = (rule.successes or 0) + (1 if worked else 0)
    rule.confidence = round((1 - LEARNING_RATE) * float(rule.confidence or 0) + (LEARNING_RATE if worked else 0.0), 4)
    if worked and rule.status == "demoted" and rule.confidence * 100 >= DEMOTE_BELOW_PCT:
        rule.status, rule.demoted_at = "active", None
    elif rule.confidence * 100 < DEMOTE_BELOW_PCT and rule.status != "demoted":
        rule.status, rule.demoted_at, rule.evidence_after = "demoted", _now(), failure_id


# =============================================================================================== conclusions
def _meets(successes: int, tries: int) -> bool:
    return successes >= MIN_SUCCESSES and tries > 0 and successes * 100 >= MIN_RATE_PCT * tries


async def conclude(db: AsyncSession, tool: str, signature: str) -> list[PlaybookRule]:
    """Write (or strengthen) the rules the failures of this tool and signature support. A rule's evidence only counts
    failures since it was demoted: an old fix that stopped working must work again before it is used again."""
    since = _now() - timedelta(days=KEEP_DAYS)
    rows = (await db.execute(select(ToolFailure).where(
        ToolFailure.tool == tool, ToolFailure.signature == signature, ToolFailure.fix_key.is_not(None),
        ToolFailure.outcome.in_(("fixed", "failed")), ToolFailure.created_at >= since)
        .order_by(ToolFailure.id.desc()).limit(500))).scalars().all()
    groups: dict[str, list[ToolFailure]] = {}
    for row in rows:
        if row.via != "rule" and row.fix:
            groups.setdefault(str(row.fix_key), []).append(row)
    out = []
    for key, group in groups.items():
        rule_key = "learned:" + hashlib.sha256(f"{tool}\n{signature}\n{key}".encode()).hexdigest()[:24]
        rule = (await db.execute(select(PlaybookRule).where(PlaybookRule.key == rule_key))).scalar_one_or_none()
        if rule is not None:
            group = [r for r in group if r.id > (rule.evidence_after or 0)]
        successes, tries = sum(r.outcome == "fixed" for r in group), len(group)
        if not _meets(successes, tries):
            if rule is not None and rule.status == "active" and tries > int(rule.evidence_tries or 0):
                rule.status, rule.demoted_at = "demoted", _now()  # the newer failures no longer support it
                rule.evidence_after = group[0].id
            continue
        trained = [r for r in group if r.origin == "training"]
        from_training = _meets(sum(r.outcome == "fixed" for r in trained), len(trained))
        action = {k: v for k, v in (group[0].fix or {}).items() if k != "value"}  # never the user's own answer
        confidence = round((successes + 1) / (tries + 2), 4)
        if rule is None:
            rule = PlaybookRule(key=rule_key, origin="training" if from_training else "user", tool=tool,
                                signature=signature, cause=cause_of(signature), action=action,
                                instruction=describe(action)[:600], confidence=confidence)
            db.add(rule)
        elif rule.status == "demoted":
            rule.status, rule.demoted_at, rule.confidence = "active", None, confidence
        elif from_training and rule.origin == "user":
            rule.origin = "training"
        rule.evidence_tries, rule.evidence_successes = tries, successes
        out.append(rule)
    await db.flush()
    return out


_CAUSES = (
    (r"http(?:401|403)|forbidden|access denied|captcha", "The site or service refuses this kind of access."),
    (r"http(?:404|410)", "That page or item does not exist."),
    (r"http429|rate limit|too many requests", "Too many requests in a short time."),
    (r"http5\d\d", "The server had a problem."),
    (r"timed out|timeout", "No answer came in time."),
    (r"no device matches", "The device name did not fit any paired device."),
    (r"offline|not connected|unreachable", "The device or service is not connected."),
    (r"not on the screen|could not find|window (?:was )?not found|no such element", "What the step looked for was not "
                                                                                  "there."),
    (r"file not found|no such file|is missing", "The file is not where it was expected."),
    (r"permission|not allowed|denied|unauthorized", "A permission is missing."),
    (r"certificate|connection|could not be resolved|dns", "The address could not be reached."),
    (r"not found|does not exist|no such", "The thing the step asked for does not exist."),
    (r"invalid|argument|required|must", "The arguments did not fit the tool."),
)


def cause_of(signature: str) -> str:
    for pattern, cause in _CAUSES:
        if re.search(pattern, signature):
            return cause
    return f"The tool reported: {signature}."[:300]


def _arg_words(value: Any) -> str:
    if value == "$*":
        return "the same arguments"
    text = str(value)
    m = re.fullmatch(r"\$([\w]+|\*)(?:\|(\w+))?", text)
    if m:
        if m.group(1) == "request":
            return "the request"
        name = "the arguments" if m.group(1) == "*" else f"its `{m.group(1)}`"
        how = {"device": f"the paired device that {name} names", "words": f"what {name} is about",
               "file": "the file the user named"}.get(m.group(2) or "", name)
        return how if m.group(2) else f"the same `{m.group(1)}`"
    m = re.fullmatch(r"\{\{\s*alt(\d)\.([\w.]+)\s*\}\}", text)
    if m:
        return f"the {m.group(2).replace('.0.', ' ').replace('.', ' ')} from step {m.group(1)}"
    return f"`{json.dumps(value, ensure_ascii=False)}`"


def describe(action: dict[str, Any]) -> str:
    """The action as the exact instruction, in plain words."""
    if action.get("do") == "ask":
        return f"Ask the user: “{action.get('question') or question_for(action.get('arg'))}” Then run the same step " \
               "with the answer."
    if action.get("do") == "stop":
        return f"Do not try again: {action.get('say') or 'tell the user what went wrong'}."
    if action.get("do") == "hint":
        return f"Use {' then '.join(f'`{t}`' for t in action.get('tools') or [])} instead; the arguments depend on " \
               "the request."
    parts = []
    for step in action.get("steps") or []:
        args = step.get("args") or {}
        same = step.get("tool") == "$tool"
        changed = [f"`{k}` = {_arg_words(v)}" for k, v in args.items() if k != "*"]
        changed += [f"without `{k}`" for k in step.get("drop") or []]
        what = "run the same step again" if same else f"call `{step.get('tool')}`"
        parts.append(what + (f" with {', '.join(changed)}" if changed else ""))
    text = ", then ".join(parts) or "run the same step again"
    wait = f"Wait {int(action['wait_s'])} s, then " if action.get("wait_s") else ""
    return (wait + text if wait else text[:1].upper() + text[1:]) + "."


def question_for(arg: Any) -> str:
    return {"device": "Which device did you mean?", "file_id": "Which file did you mean?", "to": "Who should get it?",
            "contact": "Who do you mean?", "url": "Which page did you mean?"}.get(
        str(arg or ""), f"What should “{str(arg or 'it').replace('_', ' ')}” be?")


# =============================================================================================== using a rule
@dataclass
class Prescription:
    """A rule applied to one failure. ``kind`` "steps": call these (tool, args) in order, ``{{altN.field}}`` = the
    result of the N-th one; "ask": ask ``question`` with ``options`` (the planner's choice values); "stop": try
    nothing and say ``say``; "hint": the model finds the arguments, told what worked before."""

    kind: str
    rule_id: int
    cause: str
    instruction: str
    builtin: bool
    steps: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    wait_s: float = 0.0
    arg: str = ""
    question: str = ""
    options: list[dict[str, Any]] = field(default_factory=list)
    say: str = ""


async def _candidates(db: AsyncSession, tool: str, signature: str) -> list[PlaybookRule]:
    """The active rules for this failure, the surest first (a hint for the model last)."""
    builtins = await ensure_builtins(db)
    fitting = [builtins[f"builtin:{b.key}"] for b in BUILTINS
               if any(fnmatch.fnmatchcase(tool, p) for p in b.tools.split(",")) and re.search(b.match, signature)]
    learned = (await db.execute(select(PlaybookRule).where(
        PlaybookRule.tool == tool, PlaybookRule.signature == signature, PlaybookRule.origin != "builtin"))
    ).scalars().all()
    usable = [r for r in [*learned, *fitting] if r.enabled and r.status == "active"]
    return sorted(usable, key=lambda r: ((r.action or {}).get("do") == "hint", -float(r.confidence or 0), r.id))


async def prescribe(tool: str, error: Any, args: dict[str, Any], *, request: str = "",
                    rendered: dict[str, Any] | None = None, tainted: bool = False) -> Prescription | None:
    """The instruction of the best rule for this failure, filled in with the failed call's own arguments; None when no
    rule fits. ``args`` are the arguments as planned (templates kept, so data-flow rules still see them),
    ``rendered`` as they ran. ``tainted``: they carry private data - then nothing is derived from them. Whoever
    follows it says so with :func:`applied`, and what came of it with :func:`settle`."""
    from app.services import api_scope

    if not ENABLED or NEVER.search(str(error or "")) or await api_scope.current() is not None:
        return None
    signature = await _signature(error)
    if not signature:
        return None
    async with get_sessionmaker()() as db:
        rules = await _candidates(db, tool, signature)
        await db.commit()
    for rule in rules:
        action: dict[str, Any] | None = dict(rule.action or {})
        while action:
            made = await _concrete(action, rule, tool, args, rendered or args, request, tainted)
            if made is not None:
                return made
            action = action.get("otherwise")
    return None


async def applied(found: Prescription, *, tool: str, error: Any, chat_id: int | None, intent: str = "") -> None:
    """The rule is being followed for this failure (its outcome then counts for the rule)."""
    signature = await _signature(error)
    async with get_sessionmaker()() as db:
        rule = await db.get(PlaybookRule, found.rule_id)
        if rule is not None:
            rule.uses, rule.last_used_at = (rule.uses or 0) + 1, _now()
        row = await _open_failure(db, tool, signature, chat_id)
        if row is not None:
            row.rule_id, row.intent = found.rule_id, str(intent or row.intent or "")[:80]
        await db.commit()
    await sync(None, "playbook", "update", found.rule_id, {"tool": tool})


async def _concrete(action: dict[str, Any], rule: PlaybookRule, tool: str, args: dict[str, Any],
                    rendered: dict[str, Any], request: str, tainted: bool) -> Prescription | None:
    base = {"rule_id": rule.id, "cause": rule.cause, "instruction": rule.instruction,
            "builtin": rule.origin == "builtin"}
    do = action.get("do")
    if do == "stop":
        return Prescription("stop", say=str(action.get("say") or ""), **base)
    if do == "hint":
        return Prescription("hint", **base)
    if do == "ask":
        arg = str(action.get("arg") or "")
        options = await _options(tool, rule.signature, arg, args.get(arg))
        if len(options) < 2:
            return None
        return Prescription("ask", arg=arg, question=str(action.get("question") or question_for(arg)), options=options,
                            **base)
    if do != "use" or not action.get("steps"):
        return None
    if action.get("reads_only") and not only_reads(tool, rendered):
        return None
    steps = []
    for step in action["steps"]:
        name = tool if step.get("tool") == "$tool" else str(step.get("tool") or "")
        filled = await _fill(step.get("args") or {}, args, rendered, request, tainted)
        if filled is None:
            return None
        for key in step.get("drop") or []:
            filled.pop(key, None)
        if name == tool and filled == args and not action.get("wait_s"):
            return None  # the very same call again would fail the same way
        steps.append((name, filled))
    return Prescription("steps", steps=steps, wait_s=min(WAIT_MAX_S, float(action.get("wait_s") or 0)), **base)


def only_reads(tool: str, args: dict[str, Any]) -> bool:
    """This call looks something up and changes nothing."""
    from app.skills.tools import PUBLIC, READ, flow

    f = flow(tool, args)
    return f.effect == READ or (f.source == PUBLIC and tool.split(".")[0] in ("web", "browser", "market", "news"))


#: Looking something up too, although an address or a search text leaves the app (app/skills/tools.py: "egress").
_LOOK_UPS = frozenset({"web.search", "web.fetch", "browser.open", "browser.back", "media.search_videos"})


def looks_up(tool: str, args: dict[str, Any]) -> bool:
    """This call only finds something out: it reads, searches or opens a page."""
    return tool in _LOOK_UPS or only_reads(tool, args)


async def _fill(template: dict[str, Any], args: dict[str, Any], rendered: dict[str, Any], request: str,
                tainted: bool) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    if template.get("*") == "$*":
        out.update(args)
    for key, value in template.items():
        if key == "*":
            continue
        m = re.fullmatch(r"\$(\w+|\*)(?:\|(\w+))?", value) if isinstance(value, str) else None
        if m is None:
            out[key] = value
            continue
        name, how = m.group(1), m.group(2)
        if name == "request" and request:
            out[key] = request[:2000]
            continue
        if how is None:
            if args.get(name) in (None, ""):
                return None
            out[key] = args[name]
            continue
        if tainted:
            return None  # never build a new text from private data: the data-flow rules could not follow it
        made = await _derive(how, rendered if name == "*" else rendered.get(name), request)
        if made is None:
            return None
        out[key] = made
    return out


_FILE_NAME = re.compile(r"[\p{L}\p{N}][\p{L}\p{N} _()-]{0,80}?\.(?:docx?|xlsx?|pptx?|pdf|csv|txt|md|json|png|jpe?g|gif|"
                        r"webp|mp3|wav|mp4|mov|zip|html?|odt|ods|py|js|ts)\b", re.I)
_FILE_WORDS = re.compile(r"(?i)^(?:(?:please|the|my|a|an|open|read|show|file|find|edit|summari[sz]e|called|named|"
                         r"of|in|from|and|me)\s+)+")


async def _derive(how: str, value: Any, request: str) -> Any:
    """A new value made from the failed one: the paired device its words name, what an address is about, the file the
    user named."""
    text = " ".join(str(value or "").split()) if not isinstance(value, dict) else ""
    if how == "words":
        try:
            u = urlsplit(text)
        except ValueError:
            return None
        words = re.findall(r"\p{L}{2,}", re.sub(r"\.\w{2,5}$", "", unquote(u.path)))
        about = " ".join([*(w for w in (u.hostname or "").split(".")[:-1] if w not in ("www", "m")), *words])
        return about[:200].strip() or None
    if how == "device":
        return await _device_in(text)
    if how == "file":
        found = _FILE_NAME.search(" ".join(str(v) for v in value.values())) if isinstance(value, dict) else None
        found = found or _FILE_NAME.search(request)
        name = _FILE_WORDS.sub("", found.group(0)).strip() if found else ""
        return await _file_named(name) if name else None
    return None


async def _device_in(ref: str) -> Any:
    """The device this reference names when its leftover words are ignored. Only its own words count: another device
    that the request happens to mention ("not the gaming pc") is never picked."""
    from app.services import devices as svc

    words = ref.split()
    if not words or ref.isdigit():
        return None
    async with get_sessionmaker()() as db:
        rows = list((await db.execute(select(svc.Device).where(svc.Device.kind == "agent"))).scalars())
        for n in range(len(words) - 1, 0, -1):
            name = " ".join(words[:n])
            if svc.is_self_ref(name):
                return name  # the tool knows which device the user is on
            try:
                return (await svc.resolve_device(db, name)).name
            except svc.DeviceError:
                continue
        await db.commit()
    device, _ = svc.find_device_in_text(ref, rows)
    return device.name if device is not None and device.name.casefold() != ref.casefold() else None


async def _file_named(name: str) -> int | None:
    """The one file with that name ("report.docx")."""
    from app.services import file_index

    async with get_sessionmaker()() as db:
        items = await file_index.search_files(db, name, limit=5, snippets=False)
        await db.commit()
    stem = name.rpartition(".")[0].casefold()
    hits = [i for i in items if str(i.get("name") or "").casefold() == name.casefold()] or [
        i for i in items if stem and stem in str(i.get("name") or "").casefold()]
    return int(hits[0]["id"]) if len(hits) == 1 else None


async def _options(tool: str, signature: str, arg: str, given: Any) -> list[dict[str, Any]]:
    """The answers to offer: the devices that are online, or what the user answered to this failure before."""
    from app.services import clarify

    def option(label: Any, value: Any, description: str = "") -> dict[str, Any]:
        return {"label": str(label)[:80], "description": description,
                "value": {"set": {"arg": arg, "from": given, "to": value}}}

    if arg == "device":
        from app.services import devices as svc

        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(svc.Device).where(svc.Device.kind == "agent"))).scalars().all()
            await db.commit()
        online = sorted((d for d in rows if svc.device_online(d)), key=lambda d: (d.name.casefold(), d.id))
        names = [d.name for d in online]
        out = [option(d.name if names.count(d.name) == 1 else f"{d.name} (#{d.id})",
                      d.name if names.count(d.name) == 1 else d.id,
                      "the PC Elvin runs on" if svc.is_this_pc(d) else "") for d in online[: clarify.OPTIONS_MAX]]
        if len(out) == 1:
            out.append({"label": "None of them", "description": "Nothing is done", "value": {"go": False}})
        return out
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(ToolFailure).where(
            ToolFailure.tool == tool, ToolFailure.signature == signature, ToolFailure.via == "user",
            ToolFailure.outcome == "fixed").order_by(ToolFailure.id.desc()).limit(50))).scalars().all()
        await db.commit()
    values = [r.fix.get("value") for r in rows if r.fix and r.fix.get("arg") == arg and r.fix.get("value")]
    distinct = list(dict.fromkeys(str(v)[:80] for v in values))
    return [option(v, v, "your answer last time" if i == 0 else "") for i, v in enumerate(distinct[:4])]


async def learn_from_answer(*, tool: str, error: Any, args: dict[str, Any] | None, answer: dict[str, Any] | None,
                            worked: bool, chat_id: int | None = None, intent: str = "") -> None:
    """The user's answer to a question fixed this failure (or did not): ``args`` are the failed call's arguments (None:
    as recorded with the failure), ``answer`` the arguments that ran with the answer. From then on the same failure
    leads to that question. Use it from any question handler (``clarify.answer_handler``)::

        await playbook.learn_from_answer(tool="device.run_console", error=state["error"], args=state["args"],
                                         answer={**state["args"], "device": device}, worked=result["ok"],
                                         chat_id=state["chat_id"])
    """
    from app.services import api_scope

    if await api_scope.current(chat_id) is not None:
        return
    if args is None:
        signature = await _signature(error)
        async with get_sessionmaker()() as db:
            row = await _open_failure(db, tool, signature, chat_id)
            await db.commit()
        args = dict(row.args or {}) if row is not None else {}
    changed = {k: v for k, v in (answer or {}).items() if args.get(k) != v}
    arg = failed_arg(str(error or ""), args)
    arg = arg if arg in changed else next(iter(changed), arg)
    if not arg:
        return
    await settle(tool=tool, error=error, args=args, chat_id=chat_id, worked=worked, via="user", intent=intent,
                 fix={"do": "ask", "arg": arg, "value": str(changed.get(arg, ""))[:200]})


# =============================================================================================== training data
_PLACEHOLDER_ARG = re.compile(r"\$(?:\w{1,64}|\*)(?:\|(?:device|words|file))?|\{\{\s*alt[1-4]\.[\w.]{1,80}\s*\}\}")
_CHOICE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")  # one of the tool's own choices ("medium", "left")
_TOOL = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,40}){1,2}|\$tool")


def _clean_action(action: Any, tool: str) -> dict[str, Any] | None:
    """The action of an imported rule, or None: only references to the failed call, results of earlier steps, plain
    switches and the tools' own choices - never free text."""
    from app.skills.tools import TOOLS

    if not isinstance(action, dict):
        return None
    do = action.get("do")
    if do == "ask":
        arg = str(action.get("arg") or "")
        return {"do": "ask", "arg": arg} if re.fullmatch(r"[A-Za-z_]\w{0,63}", arg) else None
    if do == "hint":
        tools = [str(t) for t in action.get("tools") or []][:4]
        return {"do": "hint", "tools": tools} if tools and all(t in TOOLS for t in tools) else None
    if do != "use" or not isinstance(action.get("steps"), list) or not 1 <= len(action["steps"]) <= 4:
        return None
    steps = []
    for step in action["steps"]:
        name = step.get("tool") if isinstance(step, dict) else None
        args = step.get("args") if isinstance(step, dict) and isinstance(step.get("args"), dict) else None
        if args is None or not isinstance(name, str) or not (name == "$tool" or name in TOOLS):
            return None
        real = tool if name == "$tool" else name
        for key, value in args.items():
            ok = isinstance(value, bool) or (isinstance(value, int) and key in _COUNTS) or (isinstance(value, str) and (
                value == "$*" if key == "*" else _PLACEHOLDER_ARG.fullmatch(value) is not None
                or (_CHOICE.fullmatch(value) is not None and value in _enum(real, key))))
            if not ok or not re.fullmatch(r"\*|[A-Za-z_]\w{0,63}", str(key)):
                return None
        drop = step.get("drop") or []
        if not isinstance(drop, list) or not all(re.fullmatch(r"[A-Za-z_]\w{0,63}", str(d)) for d in drop):
            return None
        steps.append({"tool": name, "args": dict(args), **({"drop": [str(d) for d in drop]} if drop else {})})
    return {"do": "use", "steps": steps}


def imported_rule(item: dict[str, Any]) -> dict[str, Any] | None:
    """The row of a rule from training/playbook.json (validated like user input), or None."""
    tool, signature = str(item.get("tool") or ""), str(item.get("signature") or "")
    words = signature.split()
    if not _TOOL.fullmatch(tool) or tool == "$tool" or not signature or len(signature) > 240 or not all(
            w in WORDS or re.fullmatch(r"<[a-z]{1,6}>|http[1-5]\d\d", w) for w in words):
        return None
    action = _clean_action(item.get("action"), tool)
    if action is None:
        return None
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    try:
        tries = max(0, min(10_000, int(evidence.get("tries") or 0)))
        successes = max(0, min(tries, int(evidence.get("successes") or 0)))
    except (TypeError, ValueError):
        return None
    if not _meets(successes, tries):
        return None
    key = "learned:" + hashlib.sha256(f"{tool}\n{signature}\n{fix_key(action)}".encode()).hexdigest()[:24]
    return {"key": key, "origin": "import", "tool": tool, "signature": signature, "cause": cause_of(signature),
            "instruction": describe(action)[:600], "action": action, "evidence_tries": tries,
            "evidence_successes": successes, "confidence": round((successes + 1) / (tries + 2), 4)}


# =============================================================================================== scheduled actions
@dataclass
class ScheduledFix:
    """One more try of a failed scheduled step: ``calls`` in order (``{{altN.field}}`` from earlier ones)."""

    calls: list[tuple[str, dict[str, Any]]]
    wait_s: float
    instruction: str
    same_call: bool


@dataclass
class ScheduledQuestion:
    """The user has to decide before the step can run again: ``options`` as ``clarify.ask`` takes them; the answer is
    the new value of ``arg``."""

    rule: Prescription
    question: str
    options: list[dict[str, Any]]
    arg: str


def _confirm(made: Prescription, tool: str, args: dict[str, Any]) -> ScheduledQuestion | None:
    """A fix that needs the user's approval, as a question - when it changes one argument of the same step."""
    if len(made.steps) != 1 or made.steps[0][0] != tool:
        return None
    changed = {k: v for k, v in made.steps[0][1].items() if args.get(k) != v}
    if len(changed) != 1 or set(args) - set(made.steps[0][1]):
        return None
    [(arg, value)] = changed.items()
    text = f"Did you mean “{value}”?" if arg == "device" else f"Shall I try this? {made.instruction}"
    return ScheduledQuestion(made, text, [
        {"label": f"Yes, {value}" if arg == "device" else "Yes", "description": "You approve the exact action next",
         "value": {"set": {"arg": arg, "from": args.get(arg), "to": value}}},
        {"label": "No, leave it", "description": "Nothing is run", "value": {"go": False}}], arg)


async def scheduled_fix(tool: str, error: Any, args: dict[str, Any], *, approved: bool, request: str = "",
                        chat_id: int | None = None) -> ScheduledFix | ScheduledQuestion | str | None:
    """What a failed scheduled step may try once more: a :class:`ScheduledFix`, a :class:`ScheduledQuestion`, advice to
    add to the failure (a string), or None. A fix that runs at once needs no approval of its own; an ``approved``
    (risky) step may only be repeated exactly as the user approved it - anything else becomes a question."""
    made = await prescribe(tool, error, args, request=request)
    if made is None or made.kind == "hint":
        return None
    if made.kind == "stop":
        return made.say
    if made.kind == "ask":
        return ScheduledQuestion(made, made.question, made.options, made.arg)
    same = made.steps == [(tool, args)]
    again = f"ask again so you can approve it: {made.instruction}"
    if approved and not same:
        return _confirm(made, tool, args) or again
    if not same:
        from app.services.scheduled_tasks import ScheduleError, assess, clean_steps

        for name, call_args in made.steps:
            if "{{" in json.dumps(call_args):
                call_args = {k: v for k, v in call_args.items() if not (isinstance(v, str) and "{{" in v)}
                if name not in ("browser.read", "web.fetch"):
                    return None
            else:
                try:
                    clean = clean_steps([{"tool": name, "args": call_args}])
                    if assess(clean)["needs_approval"]:
                        return _confirm(made, tool, args) or again
                except ScheduleError:
                    return None
    await applied(made, tool=tool, error=error, chat_id=chat_id, intent="scheduled")
    return ScheduledFix(made.steps, made.wait_s, made.instruction, same)


def fill_results(args: dict[str, Any], results: list[Any]) -> dict[str, Any] | None:
    """``{{alt1.results.0.url}}`` -> the value in the first call's result (None: not there)."""
    out: dict[str, Any] = {}
    for key, value in args.items():
        m = re.fullmatch(r"\{\{\s*alt(\d)\.([\w.]+)\s*\}\}", value) if isinstance(value, str) else None
        if m is None:
            out[key] = value
            continue
        found: Any = results[int(m.group(1)) - 1] if int(m.group(1)) <= len(results) else None
        for part in m.group(2).split("."):
            found = found[int(part)] if isinstance(found, list) and part.isdigit() and int(part) < len(found) \
                else found.get(part) if isinstance(found, dict) else None
        if found in (None, ""):
            return None
        out[key] = found
    return out


# =============================================================================================== view
def rule_dict(rule: PlaybookRule) -> dict[str, Any]:
    tries = int(rule.tries or 0)
    return {
        "id": rule.id, "origin": rule.origin, "tool": rule.tool, "signature": rule.signature, "cause": rule.cause,
        "instruction": rule.instruction, "enabled": bool(rule.enabled), "status": rule.status,
        "confidence": round(float(rule.confidence or 0), 2), "uses": int(rule.uses or 0), "tries": tries,
        "successes": int(rule.successes or 0),
        "success_rate": round(100 * int(rule.successes or 0) / tries) if tries else None,
        "evidence": {"tries": int(rule.evidence_tries or 0), "successes": int(rule.evidence_successes or 0)},
        "last_used_at": rule.last_used_at.isoformat() if rule.last_used_at else None,
        "created_at": rule.created_at.isoformat() if rule.created_at else None,
    }


async def list_rules(db: AsyncSession, *, offset: int = 0, limit: int = 20) -> tuple[list[dict[str, Any]], bool]:
    await ensure_builtins(db)
    await db.commit()
    rows = (await db.execute(select(PlaybookRule).order_by(
        (PlaybookRule.origin == "builtin").asc(), PlaybookRule.uses.desc(), PlaybookRule.id)
        .offset(offset).limit(limit + 1))).scalars().all()
    return [rule_dict(r) for r in rows[:limit]], len(rows) > limit


async def statistics(db: AsyncSession, days: int = 30) -> dict[str, int]:
    """Counts of the last ``days`` days for the page's head line."""
    since = _now() - timedelta(days=days)
    rows = dict((await db.execute(select(ToolFailure.outcome, func.count()).where(ToolFailure.created_at >= since)
                                  .group_by(ToolFailure.outcome))).all())
    learned = int((await db.execute(select(func.count()).select_from(PlaybookRule)
                                    .where(PlaybookRule.origin != "builtin"))).scalar_one())
    return {"days": days, "failures": int(sum(rows.values())), "fixed": int(rows.get("fixed", 0)),
            "learned_rules": learned}


async def set_enabled(db: AsyncSession, rule_id: int, enabled: bool) -> PlaybookRule | None:
    """The user's switch. Switching a demoted rule on gives it a fresh start."""
    rule = await db.get(PlaybookRule, rule_id)
    if rule is None:
        return None
    if enabled and rule.status == "demoted":
        rule.status, rule.demoted_at, rule.confidence = "active", None, BUILTIN_CONFIDENCE
    rule.enabled = enabled
    await db.commit()
    return rule
