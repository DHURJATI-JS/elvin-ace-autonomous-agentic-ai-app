"""Understand messy prompts: a spelling-corrected COPY of a message, used only to read what the user wants (intents,
rules, times, tools). The message itself is never changed: it is shown, stored, quoted and saved exactly as typed.

``correct("run sfc scannow on my pc everydat")`` -> "run sfc scannow on my pc everyday"

Built on symspellpy (MIT) with its bundled English frequency list, plus the app's own vocabulary (commands, apps,
features) and the user's names (devices, contacts) so those are never "corrected". Left alone: anything quoted or in
code, URLs, e-mail addresses, paths, @handles, words with digits, capitals inside a word or written in capitals, and
every word the dictionary knows. A correction must be close (one edit, or two in a longer common word)."""

from __future__ import annotations

import importlib.resources
import logging
import threading
import time
from collections.abc import Iterable
from typing import Any

import regex as re

from app.services.startup import on_startup

logger = logging.getLogger(__name__)

__all__ = ["correct", "corrections", "in_english", "load_names", "warm_up"]

#: words of this app and of the PC world that an English word list does not know
APP_WORDS = frozenset("""
    elvin gemma qwen claude codex gemini chatgpt copilot vscode vs scannow verifyonly sfc dism chkdsk ipconfig netstat
    tracert nslookup systeminfo getmac whoami ping cmd powershell notepad wifi bluetooth usb gpu cpu ram vram ssd hdd
    api url html css javascript typescript python sql json csv pdf docx xlsx pptx excel powerpoint spreadsheet
    spreadsheets todo todos whatsapp youtube gmail github gitlab reddit spotify netflix discord slack zoom telegram
    instagram facebook tiktok linkedin chrome firefox edge postgres redis docker localhost login logout signup
    reboot unmute wallpaper screenshot screenshots playlist livestream podcast chatbot chatbots emoji emojis
    lisbon bitcoin ethereum nasdaq app apps tab tabs desktop laptop printer router gateway reranker embeddings
    min mins sec secs hr hrs am pm jan feb mar apr jun jul aug sep sept oct nov dec mon tue tues wed thu thur
    thurs fri sat sun mondays tuesdays wednesdays thursdays fridays saturdays sundays
    calculator calc pls thx ok okay hi hello hey yeah yep nope lol btw asap fyi
""".split())  # noqa: SIM905 - readable as words
#: chat shorthand -> the word it stands for (only for understanding)
SLANG = {"u": "you", "ur": "your", "pls": "please", "plz": "please", "plse": "please", "thru": "through",
         "tmrw": "tomorrow", "tmr": "tomorrow", "tmrow": "tomorrow", "2moro": "tomorrow", "rn": "right now",
         "bcz": "because", "bcoz": "because", "cuz": "because", "cant": "can't", "dont": "don't", "doesnt": "doesn't",
         "didnt": "didn't", "isnt": "isn't", "wont": "won't", "im": "i'm", "ive": "i've", "whats": "what's",
         "hows": "how's", "wheres": "where's", "alot": "a lot", "gonna": "going to", "wanna": "want to",
         "gimme": "give me", "lemme": "let me", "dayly": "daily", "wif": "wifi",
         # slips that are too short to look up, or that happen to be rare words themselves ("wat" is a temple)
         "teh": "the", "hte": "the", "tge": "the", "wat": "what", "wht": "what", "waht": "what", "wut": "what",
         "whta": "what", "hwat": "what", "wich": "which", "wen": "when", "wher": "where", "whre": "where", "hw": "how",
         "yuo": "you", "ypu": "you", "cna": "can", "jst": "just", "jsut": "just", "abt": "about", "ppl": "people",
         "tmw": "tomorrow", "tomoro": "tomorrow", "tonite": "tonight", "nite": "night", "gud": "good", "dis": "this",
         "shud": "should", "cud": "could", "wud": "would", "evry": "every", "bday": "birthday", "thier": "their",
         "nothin": "nothing", "somethin": "something", "goin": "going", "doin": "doing", "fone": "phone"}
#: Slips only the words around them give away: "rite now", "how r u", "teh wether in my city", "ad milk to my list"
_PHRASES: tuple[tuple[Any, str], ...] = tuple((re.compile(p, re.I), word) for p, word in (
    (r"\brite(?=\s+(?:now|away|here|there|after|before)\b)", "right"),
    (r"\br(?=\s+(?:u|you|we|they|there|the|my|these|those|any)\b)", "are"),
    (r"(?<=\b(?:the|teh|hte|todays?|today's|hows?|how's|whats?|what's|is|check|current|local)\s+(?:the\s+|teh\s+)?)wether\b",
     "weather"),
    (r"\bwether(?=\s+(?:in|today|todays|tomorrow|tonight|now|f\w*cast\w*|right|rite|for|at|this|like|outside|here)\b)",
     "weather"),
    (r"\bwether\b", "whether"),
    (r"(?<=^\W*(?:(?:please|pls|plz|and|also)\W+)?)ad(?=\s+\S+.*\s(?:to|in|on)\s)", "add")))
_KEEP = re.compile(r"""```.*?(?:```|\Z)|`[^`]*`|"[^"\n]*"|“[^”\n]*”|https?://\S+|www\.\S+|\S+@\S+|[A-Za-z]:\\\S*|
                       \S*[\\/]\S*|[@#]\w+|\b\w*\d\w*\b|\b\w+(?:\.\w+)+\b""", re.X | re.S)
_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
_LOCK = threading.Lock()
_SYM: Any = None
_NAMES: frozenset[str] = frozenset()
_NAMES_AT = 0.0
NAMES_TTL_S = 60.0


def _engine() -> Any:
    """The shared SymSpell engine (loaded once, a few seconds; None when symspellpy is not installed)."""
    global _SYM
    if _SYM is None:
        with _LOCK:
            if _SYM is None:
                try:
                    from symspellpy import SymSpell
                except ImportError:
                    logger.info("symspellpy is not installed: prompts are read without spelling help")
                    _SYM = False
                    return None
                sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
                path = importlib.resources.files("symspellpy") / "frequency_dictionary_en_82_765.txt"
                sym.load_dictionary(str(path), term_index=0, count_index=1)
                for word in APP_WORDS:
                    sym.create_dictionary_entry(word, 5_000_000_000)  # common here, rare in general English
                _SYM = sym
    return _SYM or None


def warm_up() -> None:
    """Load the word list in the background so the first message does not wait for it."""
    threading.Thread(target=_engine, name="text-fix-warm-up", daemon=True).start()


@on_startup
async def _start(settings: Any) -> None:
    warm_up()


async def load_names() -> None:
    """The user's own names (devices, contacts, blocked people) are never corrected; refreshed once a minute."""
    global _NAMES, _NAMES_AT
    if time.monotonic() - _NAMES_AT < NAMES_TTL_S and _NAMES_AT:
        return
    _NAMES_AT = time.monotonic()
    words: set[str] = set()
    try:
        from sqlalchemy import select

        from app.db.session import get_sessionmaker
        from app.models.devices import Device

        async with get_sessionmaker()() as db:
            names = list((await db.execute(select(Device.name).limit(200))).scalars())
            try:
                from app.models.productivity import Contact, SenderBlock

                names += list((await db.execute(select(Contact.name).limit(2000))).scalars())
                names += list((await db.execute(select(SenderBlock.display).limit(2000))).scalars())
            except Exception:
                logger.debug("contact names not loaded", exc_info=True)
        for name in names:
            words.update(w.lower() for w in _WORD.findall(str(name or "")))
        _NAMES = frozenset(words)
    except Exception:
        logger.debug("names for spelling help not loaded", exc_info=True)


def _fix_word(word: str, sym: Any, keep: frozenset[str], *, first: bool) -> str | None:
    if word[0].isupper() and not first:
        return None  # "Email Aravind": a capital inside a sentence is a name
    low = word.lower().replace("’", "'")
    if low in SLANG:
        return SLANG[low]
    if len(low) < 4 or low in keep or low in _NAMES or low in APP_WORDS:
        return None
    if any(c.isupper() for c in word[1:]):  # ABC, iPhone, McCartney
        return None
    if low in sym.words:
        return None
    from symspellpy import Verbosity

    distance = 1 if len(low) < 6 else 2
    hits = sym.lookup(low, Verbosity.CLOSEST, max_edit_distance=distance, include_unknown=False)
    if not hits:
        return None
    best = hits[0]
    if (best.distance == 2 and best.count < 300_000) or best.count < 20_000:
        return None  # a rare or far word is more likely a name than a typo
    return best.term


def corrections(text: str, keep: Iterable[str] = ()) -> list[tuple[str, str]]:
    """The (as typed, as understood) pairs of :func:`correct`."""
    return [pair for _span, pair in _find(text, frozenset(k.lower() for k in keep))]


def _find(text: str, keep: frozenset[str]) -> list[tuple[tuple[int, int], tuple[str, str]]]:
    sym = _engine()
    if sym is None or not text or len(text) > 6000:
        return []
    held = [m.span() for m in _KEEP.finditer(text)]
    out = []
    for pattern, word in _PHRASES:
        for m in pattern.finditer(text):
            if not any(a < m.end() and m.start() < b for a, b in held):
                out.append((m.span(), (m.group(0), word)))
                held.append(m.span())
    for m in _WORD.finditer(text):
        if any(a < m.end() and m.start() < b for a, b in held):
            continue
        first = not text[:m.start()].strip(" \n\t([{*-•>\"'") or text[:m.start()].rstrip()[-1:] in ".!?:"
        fixed = _fix_word(m.group(0), sym, keep, first=first)
        if fixed and fixed != m.group(0).lower():
            out.append((m.span(), (m.group(0), fixed)))
    return sorted(out)


def correct(text: str, keep: Iterable[str] = ()) -> str:
    """``text`` as the user most likely meant it, for matching rules - never for showing or saving."""
    found = _find(text or "", frozenset(k.lower() for k in keep))
    if not found:
        return text
    out, pos = [], 0
    for (start, end), (_typed, fixed) in found:
        out += [text[pos:start], fixed]
        pos = end
    out.append(text[pos:])
    return "".join(out)


_ANY_WORD = re.compile(r"(?<![\w.@/\\-])\p{L}+(?:['’]\p{L}+)?(?![\w@/\\])")
_ADDRESS = re.compile(r"https?://\S+")


_NAMED_THINGS = re.compile(r"[“\"„«][^”\"“»\n]{1,200}[”\"“»]|[\w()-]+\.[A-Za-z0-9]{2,5}\b|"
                    r"(?<=[\p{L}\p{N},;:]\s)\p{Lu}[\p{L}'’-]+")


def in_english(text: str) -> bool:
    """Is this message written in English? The app's own ready-made sentences are English: to everybody else the model
    answers, in their language. False when it cannot be told. Names do not count: not what stands in quotation marks,
    no file name, and no capitalised word inside a sentence ("delete note 61 “zz”", "delete the file Prallhans.txt")."""
    sym = _engine()
    plain = _ADDRESS.sub(" ", text or "")
    words = _ANY_WORD.findall(_NAMED_THINGS.sub(" ", plain)) or _ANY_WORD.findall(plain)
    words = [w.lower().replace("’", "'") for w in words][:60]
    if sym is None or not words:
        return False
    known = sum(w in sym.words or w in SLANG or w.split("'")[0] in sym.words for w in words)
    return known >= 0.7 * len(words)
