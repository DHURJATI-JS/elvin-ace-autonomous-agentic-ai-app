"""What each skill says about its own requests. The planner (app/services/planner.py) has no such rules of its own.

The front matter of a skill can have a ``routing`` object (schema: app/skills/schema.py, how to write one:
docs/SKILL_CURATION_GUIDE.md, "Routing"):

* ``intents`` - the kinds of request the skill serves: patterns that recognise them, the tools the planner may offer,
  and what makes a message a request instead of a question;
* ``steps`` - quick steps: simple requests become tool calls without the AI model, with what the patterns found;
* ``labels`` - what the steps timeline says while a tool runs;
* ``limits`` - what the skill cannot do, answered directly;
* ``words`` - word lists, used in the patterns as ``<<name>>``;
* ``phrases``, ``names`` - what the Python part of a built-in skill looks for in a request (:func:`rules`).

Which skills count: a built-in skill when its file is the one this version shipped (app/skills/builtin.lock.json) or
when it is loaded. It does not matter whether the user switched it off: its tools still belong to the app. A custom
skill counts while it is loaded, so after every check. Its patterns have a short time limit, it offers only its own
tools under one intent named like the skill, and it cannot use the fields for built-in skills. A custom skill without
a ``routing`` object gets one from its trigger phrases.

Some rules need data that no pattern can hold, such as the saved procedures or the names of the registered AI models.
Those are the functions in :data:`HOOKS`; only a built-in skill can name one.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from re import _parser  # the pattern parser: finds the words a match must contain (see _must_have)
from typing import Any

import regex

from app.core.config import BASE_DIR
from app.skills import registry
from app.skills import schema as S

logger = logging.getLogger(__name__)

#: Name in a skill file -> the function behind it, "module:function". They are loaded when first needed.
HOOKS: dict[str, str] = {
    # matcher(text): truthy when the message is this kind of request
    "procedures": "app.services.recipes:strong_match",
    "device_tasks": "app.services.device_intents:parse",
    # words(): the names for a pattern with <<@name>>
    "ai_models": "app.skills.models_tools:model_names",
    # plan(text): [(tool, arguments, why), ...]
    "system_reports": "app.services.system_diag:plan_steps",
    "chart_from_text": "app.services.chart_requests:chart_steps",
    # planner(text): a plan made by rules, an object with ``steps`` and ``hint``, or None
    "easy_device_plan": "app.services.device_intents:plan",
    # check(text, found): values for the reply, None when the limit does not apply
    "no_agent_there": "app.skills.device_tools:no_agent_there",
}
SHIPPED = BASE_DIR / "skills" / "builtin"
LOCK = Path(__file__).with_name("builtin.lock.json")
RANK = 500  # of an intent or quick step that names none; a custom skill always comes after the built-in ones
PATTERN_TIMEOUT_S = 0.25
CUSTOM_TIMEOUT_S = 0.02
CUSTOM_TEXT = 4000  # characters of a message a custom skill's patterns look at
MAX_EXPANDED = 6000  # characters of a pattern with its word lists put in
BUILTIN_ONLY = {
    "intents": ("rank", "matcher", "planner", "covers", "instead_of", "route", "web", "knowledge", "must_run",
                "explicit", "never_adds", "runs", "mask", "no_delete", "direct"),
    "steps": ("rank", "plan"), "": ("phrases", "names", "adds", "full_results", "answers", "shows", "limits", "notes",
                                    "research", "when_asked")}
#: Messages no custom skill may take: a pattern that matches one of these is too broad.
EVERYDAY = ("hello", "hi, how are you?", "thanks, that helped", "what is the capital of France?", "tell me a joke",
            "why is the sky blue?", "can you help me with something?", "what can you do?", "open the window please",
            "write a short text about the sea", "what time is it?", "who won the match yesterday?", "I am tired today",
            "explain how a bicycle works", "please do it", "yes", "what do you think about this?", "make it shorter")

#: Ordinary sentences that ask for nothing: an intent whose messages are "always" requests must not match one of them.
STATEMENTS = (
    "My flight from Rome was delayed.", "I stayed in a lovely hotel in Vienna last year.", "I am tired today.",
    "We had dinner in a nice restaurant in Porto yesterday.", "My phone is two years old.", "The news was sad.",
    "The song on the radio was nice.", "She sent me an e-mail yesterday.", "The picture in the hall is old.",
    "My laptop is on the table.", "He works in a shop in Oslo.", "The file was on my desk.",
    "Our new café opens on 14 March with 28 seats.", "The bus from work was late again.")

_WORDS = re.compile(r"<<(@?)([a-z][a-z0-9_]{0,31})>>")
_EXPR = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
NEVER = regex.compile("(?!)")
#: Letters that match an ASCII letter when case is ignored but are not its lower-case form: no quick pre-check then.
_ODD_CASE = re.compile("[ſKıİ]")


# =========================================================================== patterns
def _quality(words: set[str]) -> tuple[int, int]:
    """How well a set of words rules messages out: long words first, then few of them."""
    return min(6, min(map(len, words))), -len(words)


def _must_have(tree: Any) -> set[str] | None:
    """Words of which every match contains at least one (lower case), or None when that is not certain."""
    best: set[str] | None = None
    run: list[str] = []

    def offer(words: set[str] | None) -> None:
        nonlocal best
        if words and all(len(w) > 1 and w.isascii() for w in words) and (
                best is None or _quality(words) > _quality(best)):
            best = words

    for op, arg in tree:
        kind = str(op)
        if kind == "LITERAL":
            run.append(chr(arg).lower())
            continue
        if run:
            offer({"".join(run)})
            run = []
        if kind == "SUBPATTERN":
            offer(_must_have(arg[-1]))
        elif kind == "ATOMIC_GROUP":
            offer(_must_have(arg))
        elif kind == "BRANCH":
            parts = [_must_have(part) for part in arg[1]]
            offer(set().union(*parts) if all(parts) else None)  # type: ignore[arg-type]
        elif kind in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT") and arg[0] >= 1:
            offer(_must_have(arg[2]))
    if run:
        offer({"".join(run)})
    return best


@dataclass(frozen=True, slots=True)
class Pattern:
    """A compiled pattern with a quick pre-check: hundreds of patterns run on every message, few of them can match."""

    source: str
    rx: Any
    words: tuple[str, ...] | None

    def search(self, message: Message, timeout: float = PATTERN_TIMEOUT_S) -> Any:
        low = message.low
        if self.words is not None and low is not None and not any(w in low for w in self.words):
            return None
        try:
            return self.rx.search(message.text, timeout=timeout)
        except TimeoutError:
            logger.warning("a trigger pattern took too long and was skipped: %s", self.source[:80])
            return None


class Message:
    """A chat message while the skills look at it."""

    __slots__ = ("low", "text")

    def __init__(self, text: str) -> None:
        self.text = text
        self.low = None if _ODD_CASE.search(text) else text.lower()


@lru_cache(maxsize=4096)
def compiled(source: str) -> Pattern:
    """A pattern without word lists (they are put in by :func:`expand` first). Raises ValueError."""
    try:
        rx = regex.compile(source, regex.I)
    except regex.error as exc:
        raise ValueError(f"pattern /{source[:60]}/ does not compile: {exc}") from exc
    try:
        words = _must_have(_parser.parse(source, re.I))
    except Exception:  # noqa: BLE001 - valid for ``regex`` but not for ``re``: no pre-check
        words = None
    return Pattern(source, rx, tuple(sorted(words, key=len)) if words else None)


def expand(source: str, words: dict[str, list[str]], depth: int = 0) -> str:
    """Put the word lists into a pattern. ``<<@name>>`` (live names, :func:`_live`) stays as it is."""
    def put(m: re.Match[str]) -> str:
        if m.group(1):
            return m.group(0)
        if m.group(2) not in words:
            raise ValueError(f"there is no word list “{m.group(2)}”")
        if depth >= 3:
            raise ValueError("word lists use each other too deeply")
        return "(?:" + "|".join(expand(w, words, depth + 1) for w in words[m.group(2)]) + ")"

    out = _WORDS.sub(put, source)
    if len(out) > MAX_EXPANDED:
        raise ValueError(f"pattern /{source[:40]}/ is longer than {MAX_EXPANDED} characters with its word lists")
    return out


@dataclass(frozen=True, slots=True)
class LivePattern:
    """A pattern with names that change while the app runs (``<<@ai_models>>``): compiled again when they change."""

    source: str

    def search(self, message: Message, timeout: float = PATTERN_TIMEOUT_S) -> Any:
        return compiled(_WORDS.sub(lambda m: _live(m.group(2)), self.source)).search(message, timeout)


def _live(name: str) -> str:
    try:
        names = sorted({" ".join(str(n).lower().split()) for n in hook(name)()} - {""}, key=len, reverse=True)
    except Exception:
        logger.debug("the names for <<@%s>> could not be read", name, exc_info=True)
        names = []
    return "(?:" + "|".join(r"\s+".join(map(regex.escape, n.split())) for n in names) + ")" if names else "(?!)"


def _patterns(sources: Sequence[str], words: dict[str, list[str]]) -> tuple[Any, ...]:
    out = []
    for source in sources:
        full = expand(source, words)
        out.append(LivePattern(full) if _WORDS.search(full) else compiled(full))
    return tuple(out)


def hook(name: str) -> Callable[..., Any]:
    """The function behind a hook name. Raises KeyError / ImportError / AttributeError when there is none."""
    module, _, attr = HOOKS[name].partition(":")
    return getattr(importlib.import_module(module), attr)


# =========================================================================== templates of quick steps and replies
class Missing(ValueError):
    """A value the template needs is not there."""


def _sentence(value: Any, _arg: Any) -> str:
    text = str(value)
    return text[:1].upper() + text[1:]


def _proper_name(value: Any, arg: Any) -> str:
    """As typed; typed in lower case it gets capitals: "elden ring" -> "Elden Ring". ``arg``: words all in capitals."""
    words = str(value).split()
    if str(value) != str(value).lower():
        return " ".join(words)
    short = set(str(arg or "").lower().split())
    return " ".join(w.upper() if w in short or re.fullmatch(r"[ivx]+", w) else
                    w if i and w in ("of", "the", "from", "by") else w[:1].upper() + w[1:] for i, w in enumerate(words))


def _memory_kind(value: Any, _arg: Any) -> str:
    from app.services.memory import classify_kind

    return classify_kind(str(value))


def _number(value: Any, _arg: Any) -> int | float:
    """"1,000" -> 1000, "7.5" -> 7.5"""
    found = float(str(value).replace(",", "").strip(" .%$€£₹"))
    return int(found) if found == int(found) else found


#: ``{{found.day|default:3}}``: what can follow a value. ``cut`` keeps the first characters, ``const`` gives a fixed
#: value when there is one, ``trim`` removes spaces and punctuation around it, ``sentence`` starts with a capital,
#: ``name`` writes a title the usual way, ``number`` makes "1,000" a number.
FILTERS: dict[str, Callable[[Any, Any], Any]] = {
    "trim": lambda value, _arg: str(value).strip(" ,.;:"),
    "cut": lambda value, arg: str(value)[: int(arg)], "const": lambda _value, arg: arg,
    "upper": lambda value, _arg: str(value).upper(), "lower": lambda value, _arg: str(value).lower(),
    "sentence": _sentence, "name": _proper_name, "memory_kind": _memory_kind, "number": _number}


def _parse(expr: str) -> tuple[list[str], list[tuple[str, Any]]]:
    path, *rest = S.split_pipes(expr)
    if not re.fullmatch(r"(?:request|rest|attachments|pictures|documents|found)(?:\.[A-Za-z0-9_]+)?", path):
        raise ValueError(f"unknown value {{{{{path}}}}} (allowed: request, rest, found.<group>, attachments, pictures, "
                         "documents)")
    filters = []
    for part in rest:
        name, _, arg = part.partition(":")
        if name != "default" and name not in FILTERS:
            raise ValueError(f"unknown filter '{name}' (allowed: default, {', '.join(FILTERS)})")
        try:
            filters.append((name, json.loads(arg) if arg.strip() else None))
        except ValueError:
            raise ValueError(f"filter '{name}' needs a JSON value after the colon") from None
    return path.split("."), filters


def _value(expr: str, values: dict[str, Any]) -> Any:
    path, filters = _parse(expr)
    value: Any = values.get(path[0])
    if len(path) > 1:
        key = path[1]
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, (list, tuple)) and key.isdigit():
            value = value[int(key)] if int(key) < len(value) else None
        else:
            value = None
    for name, arg in filters:
        if name == "default":
            value = arg if value in (None, "") else value
        elif value not in (None, ""):
            value = FILTERS[name](value, arg)
    return value


def render(value: Any, values: dict[str, Any]) -> Any:
    """Fill the templates. A value that is one template keeps its type and is None when there is nothing for it; a
    template inside a longer text must have something (:class:`Missing`)."""
    if isinstance(value, dict):
        return {k: v for k, raw in value.items() if (v := render(raw, values)) is not None}
    if isinstance(value, list):
        return [v for raw in value if (v := render(raw, values)) is not None]
    if not isinstance(value, str):
        return value
    whole = _EXPR.fullmatch(value.strip())
    if whole:
        return _value(whole.group(1), values)

    def put(m: re.Match[str]) -> str:
        found = _value(m.group(1), values)
        if found is None:
            raise Missing(m.group(1))
        return str(found)

    return _EXPR.sub(put, value)


# =========================================================================== what one skill declares
@dataclass(slots=True)
class Route:
    """One kind of request (``routing.intents``)."""

    name: str
    skill: str
    spec: dict[str, Any]
    rank: int
    builtin: bool
    patterns: tuple[Any, ...]
    unless: tuple[Any, ...]
    request_if: tuple[Any, ...]
    request_if_verb: tuple[Any, ...]
    direct_unless: tuple[Any, ...] = ()

    def matches(self, message: Message) -> bool:
        limit = PATTERN_TIMEOUT_S
        if not self.builtin:
            limit = CUSTOM_TIMEOUT_S
            message = message if len(message.text) <= CUSTOM_TEXT else Message(message.text[:CUSTOM_TEXT])
        found = any(p.search(message, limit) for p in self.patterns) or self._matcher(message.text)
        return bool(found) and not any(p.search(message, limit) for p in self.unless)

    def _matcher(self, text: str) -> bool:
        name = self.spec.get("matcher") if self.builtin else None
        if not name:
            return False
        try:
            return bool(hook(name)(text))
        except Exception:
            logger.warning("the trigger “%s” of the skill %s failed", name, self.skill, exc_info=True)
            return False


@dataclass(slots=True)
class QuickStep:
    """A tool call for a simple request (``routing.steps``)."""

    skill: str
    spec: dict[str, Any]
    rank: int
    intents: frozenset[str]
    find: tuple[Any, ...]
    maybe: tuple[Any, ...]
    unless: tuple[Any, ...]
    strip: tuple[Any, ...]  # patterns, or "{{found.<group>}}" for the words of a group

    def applies(self, names: Collection[str], planned: Collection[str], files: dict[str, list[int]]) -> bool:
        spec = self.spec
        wanted = set(spec.get("unless_planned") or ())
        return bool(self.intents & set(names)) and set(spec.get("with") or ()) <= set(names) \
            and not set(spec.get("without") or ()) & set(names) \
            and not ("*" in wanted and planned) and not wanted & set(planned) \
            and all(bool(files["attachments"]) is (w == "attachments") if w.endswith("attachments") else bool(files[w])
                    for w in spec.get("when") or ())

    def plan(self, message: Message, request: Message, files: dict[str, list[int]]) -> list[tuple[str, dict, str]]:
        """``[(tool, arguments, why)]``, empty when the message does not have what the step needs."""
        if any(p.search(message) for p in self.unless):
            return []
        if self.spec.get("plan"):
            return list(hook(self.spec["plan"])(request.text))
        found: dict[str, Any] = {}
        for pattern in self.find:
            m = pattern.search(message)
            if m is None:
                return []
            found.update(m.groupdict())
        for pattern in self.maybe:
            m = pattern.search(message)
            found.update(m.groupdict() if m is not None else {})
        found = {k: " ".join(v.split()) for k, v in found.items() if v is not None}
        values = {"request": request.text, "found": found, "rest": self._rest(request.text, found), **files}
        try:
            return [(self.spec["tool"], render(self.spec.get("args") or {}, values), self.spec.get("why") or "")]
        except Missing:
            return []

    def _rest(self, text: str, found: dict[str, Any]) -> str:
        """The request without what ``strip`` names ("make a note: buy tea" -> "buy tea"); the request when nothing is
        left."""
        rest = text
        for part in self.strip:
            if isinstance(part, str):
                words = str(_value(_EXPR.fullmatch(part).group(1), {"found": found}) or "")  # type: ignore[union-attr]
                rest = rest.replace(words, " ") if words else rest
            else:
                rest = part.rx.sub("", rest, count=1)
            rest = " ".join(rest.split())
        return rest or text


@dataclass(slots=True)
class Limit:
    """Something the skill cannot do (``routing.limits``)."""

    spec: dict[str, Any]
    patterns: tuple[Any, ...]
    unless: tuple[Any, ...]

    def found(self, message: Message) -> dict[str, Any] | None:
        m = next((m for p in self.patterns if (m := p.search(message)) is not None), None)
        if m is None or any(p.search(message) for p in self.unless):
            return None
        return {k: " ".join(v.split()) for k, v in m.groupdict().items() if v}


@dataclass(slots=True)
class Routing:
    """The ``routing`` of one skill, ready to use."""

    skill: str
    builtin: bool
    routes: list[Route] = field(default_factory=list)
    steps: list[QuickStep] = field(default_factory=list)
    limits: list[Limit] = field(default_factory=list)
    labels: dict[str, Any] = field(default_factory=dict)
    notes: list[dict[str, Any]] = field(default_factory=list)
    adds: frozenset[str] = frozenset()
    full_results: frozenset[str] = frozenset()
    #: tools whose message is the whole answer ("23 × 17 = 391"): no model writes one
    answers: frozenset[str] = frozenset()
    #: tool -> which parts of its result are a text for the user: {"text": "body", "title": "subject"}
    shows: dict[str, dict[str, str]] = field(default_factory=dict)
    research: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    #: tool -> the words that ask for it: offered only when the user's own words match one ("send" for email.send)
    when_asked: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    #: for the skill's functions in HOOKS: compiled patterns, word -> value tables and word lists, by name. A name the
    #: file does not have is a pattern that never matches or an empty table.
    phrases: dict[str, Any] = field(default_factory=lambda: defaultdict(lambda: NEVER))
    names: dict[str, dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    words: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))


def from_triggers(manifest: dict[str, Any]) -> dict[str, Any]:
    """The routing of a custom skill that has none: its trigger patterns and its phrases of two or more words. A single
    word ("recipe") is too little to make a message a request for this skill, and so is a pattern that takes everyday
    messages. A skill without tools has nothing to do: it shapes a plain answer (app/skills/selection.py)."""
    if not manifest.get("tools"):
        return {}
    triggers = manifest.get("triggers") or {}
    phrases = [k for k in triggers.get("keywords") or [] if len(k.split()) > 1]
    patterns = [r"(?<!\w)" + r"\s+".join(map(regex.escape, k.split())) + r"(?!\w)" for k in phrases]
    patterns += [p for p in triggers.get("patterns") or [] if not _everyday(p)]
    return {"intents": [{"intent": manifest["name"], "about": manifest["title"], "patterns": patterns,
                         "tools": list(manifest["tools"])}]}


@lru_cache(maxsize=2048)
def _everyday(pattern: str) -> bool:
    """Does a custom skill's trigger pattern match an everyday message, such as "write a short text about the sea"?"""
    try:
        rule = compiled(pattern)
    except ValueError:
        return True
    return any(rule.search(Message(text), CUSTOM_TIMEOUT_S) for text in EVERYDAY)


def build(manifest: dict[str, Any], *, builtin: bool) -> Routing:
    """Compile a skill's ``routing``. Raises ValueError when something in it cannot work."""
    name = manifest["name"]
    spec = manifest.get("routing") or ({} if builtin else from_triggers(manifest))
    words = spec.get("words") or {}

    def patterns(value: dict[str, Any], key: str) -> tuple[Any, ...]:
        return _patterns(value.get(key) or (), words)

    def strip(parts: Sequence[str]) -> tuple[Any, ...]:
        return tuple(p if _EXPR.fullmatch(p) else _patterns([p], words)[0] for p in parts)

    out = Routing(name, builtin, labels=dict(spec.get("labels") or {}), notes=list(spec.get("notes") or ()),
                  adds=frozenset(spec.get("adds") or ()), full_results=frozenset(spec.get("full_results") or ()),
                  answers=frozenset(spec.get("answers") or ()), shows=dict(spec.get("shows") or {}),
                  research={k: _patterns(v, words) for k, v in (spec.get("research") or {}).items()},
                  when_asked={k: _patterns(v, words) for k, v in (spec.get("when_asked") or {}).items()})
    out.phrases.update({k: compiled(expand(v, words)).rx for k, v in (spec.get("phrases") or {}).items()})
    out.names.update(spec.get("names") or {})
    out.words.update(words)
    for route in spec.get("intents") or ():
        out.routes.append(Route(
            route["intent"], name, route, int(route.get("rank", RANK)) if builtin else 1000, builtin,
            patterns(route, "patterns"), patterns(route, "unless"), patterns(route, "request_if"),
            patterns(route, "request_if_verb"), patterns(route.get("direct") or {}, "unless")))
    for step in spec.get("steps") or ():
        wanted = step["intent"] if isinstance(step["intent"], list) else [step["intent"]]
        out.steps.append(QuickStep(
            name, step, int(step.get("rank", RANK)) if builtin else 1000, frozenset(wanted), patterns(step, "find"),
            patterns(step, "maybe"), patterns(step, "unless"), strip(step.get("strip") or ())))
    for limit in spec.get("limits") or ():
        out.limits.append(Limit(limit, patterns(limit, "patterns"), patterns(limit, "unless")))
    return out


# =========================================================================== all skills together
class Index:
    """The routing of every skill that counts, in the order the planner uses it. ``reserved``: intents a custom skill
    cannot have, such as "web" or "tables"; a skill with such a name gets "web-skill"."""

    def __init__(self, parts: Sequence[Routing], reserved: Collection[str] = ()) -> None:
        self.skills = {p.skill: p for p in parts}
        self.routes: dict[str, Route] = {}
        for route in sorted((r for p in parts for r in p.routes), key=lambda r: (r.rank, not r.builtin, r.skill)):
            if not route.builtin and (route.name in self.routes or route.name in reserved):
                route.name = f"{route.name}-skill"
            if self.routes.setdefault(route.name, route) is not route:
                logger.warning("two skills declare the intent %s: %s is used, not %s", route.name,
                               self.routes[route.name].skill, route.skill)
        renamed = {r.skill: r.name for r in self.routes.values() if not r.builtin}
        self.steps = sorted((s if s.skill not in renamed else replace(s, intents=frozenset({renamed[s.skill]}))
                             for p in parts for s in p.steps), key=lambda s: (s.rank, s.skill))
        self.limits = [limit for p in parts for limit in p.limits]
        self.notes = [note for p in parts for note in p.notes]
        #: a custom skill can give a tool wording that has none, never change what the app says about a tool
        self.labels = {tool: text for p in sorted(parts, key=lambda p: p.builtin) for tool, text in p.labels.items()}
        self.adds = frozenset().union(*(p.adds for p in parts))
        self.full_results = frozenset().union(*(p.full_results for p in parts))
        self.answers = frozenset().union(*(p.answers for p in parts))
        self.shows = {tool: keys for p in parts for tool, keys in p.shows.items()}
        self.research = next((p.research for p in parts if p.research), {})
        self.when_asked: dict[str, tuple[Any, ...]] = {}
        for part in (p for p in parts if p.builtin):
            for tool, rules in part.when_asked.items():
                self.when_asked[tool] = self.when_asked.get(tool, ()) + rules


_INDEX: Index | None = None
_SEEN: tuple[Any, ...] = ()
_FILES: dict[str, tuple[tuple[int, int, str], dict[str, Any] | None]] = {}
#: The same tables for the planner and the modules that add to them (data tables); :func:`sync` keeps them up to date.
INTENT_TOOLS: dict[str, list[str]] = {}
STEP_LABELS: dict[str, Any] = {}
_OWN_INTENTS: set[str] = set()  # the entries that come from skills
_OWN_LABELS: set[str] = set()


def _shipped_manifest(name: str, sha256: str) -> dict[str, Any] | None:
    """The manifest of a built-in skill, read from its file when that is exactly the one this version shipped."""
    path = SHIPPED / f"{name}.md"
    try:
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size, sha256)
        if name in _FILES and _FILES[name][0] == key:
            return _FILES[name][1]
        data = path.read_bytes()
    except OSError:
        logger.error("the built-in skill %s is missing: its requests are not recognised", name)
        return None
    manifest = None
    if hashlib.sha256(data).hexdigest() == sha256:
        manifest = json.loads(S.split_front_matter(data.decode("utf-8"))[0])
    else:
        logger.error("%s is not the file this version shipped: its requests are not recognised until it is locked "
                     "again (scripts/lock_builtin_skills.py) or re-trusted on the Skills page", path.name)
    _FILES[name] = (key, manifest)
    return manifest


def _shipped() -> dict[str, str]:
    """``name -> SHA-256`` of the built-in skills of this version (always the real ones, whatever folder is used)."""
    try:
        skills = json.loads(LOCK.read_text(encoding="utf-8"))["skills"]
        return {str(name): str(entry["sha256"]) for name, entry in skills.items()}
    except (OSError, ValueError, KeyError, TypeError):
        logger.exception("cannot read %s: no built-in skill is recognised", LOCK.name)
        return {}


def _manifests() -> Iterator[tuple[dict[str, Any], bool]]:
    loaded = {s.name: s for s in list(registry.LOADED.values())}
    for name, sha256 in _shipped().items():
        skill = loaded.pop(name, None)
        manifest = skill.manifest if skill is not None and skill.builtin else _shipped_manifest(name, sha256)
        if manifest is not None:
            yield manifest, True
    for _, skill in sorted(loaded.items()):
        yield skill.manifest, skill.builtin


def sync() -> Index:
    """The current index; built again when a skill was loaded, unloaded or changed."""
    global _INDEX, _SEEN
    seen = tuple((name, s.checksum, id(s)) for name, s in list(registry.LOADED.items()))
    if _INDEX is not None and seen == _SEEN:
        return _INDEX
    parts = []
    for manifest, builtin in _manifests():
        try:
            parts.append(build(manifest, builtin=builtin))
        except (ValueError, KeyError, TypeError):
            logger.exception("the routing of the skill %s cannot be used", manifest.get("name"))
    index = Index(parts, {*S.INTENTS, *(set(INTENT_TOOLS) - _OWN_INTENTS)})
    _share(INTENT_TOOLS, _OWN_INTENTS, {n: list(r.spec.get("tools") or []) for n, r in index.routes.items()})
    _share(STEP_LABELS, _OWN_LABELS, index.labels)
    _INDEX, _SEEN = index, seen
    return index


def _share(table: dict[str, Any], own: set[str], new: dict[str, Any]) -> None:
    """Put the skills' entries into a table that modules add to as well. An entry of a module never changes."""
    for key in own - set(new):
        table.pop(key, None)
    own &= set(new)
    for key, value in new.items():
        if key in own or key not in table:
            table[key] = value
            own.add(key)


def rules(skill: str) -> Routing:
    """The routing of one built-in skill, for its functions in :data:`HOOKS` (empty when the file is not trusted)."""
    return sync().skills.get(skill) or Routing(skill, True)


# =========================================================================== what the planner asks
def match(text: str, extra: Sequence[tuple[str, Any]] = ()) -> list[str]:
    """The intents of a message, in order: the skills' own, then ``extra`` rules (``(name, rule with .search)``), then
    those only the user's own words can ask for (``explicit``: "remember that ...")."""
    index, message = sync(), Message(text)
    found = [r for r in index.routes.values() if r.matches(message)]
    names = [r.name for r in found if not r.spec.get("explicit")]
    names += [name for name, rule in extra if name not in names and rule.search(text)]
    for route in found:  # "delete the song Rain Walk": the words of a name are no question about the weather
        rule = route.spec.get("direct") or {}
        if rule.get("alone") and not any(p.search(message) for p in route.direct_unless):
            return [route.name, *(n for n in names if n in rule["with"])]
    for route in found:  # "the price of Apple stock" is a market quote, not product tracking
        names = [n for n in names if n not in (route.spec.get("instead_of") or ())]
    for route in index.routes.values():  # a picture and music asked for together: both, after everything else
        parts = route.spec.get("covers") or ()
        if parts and (route.name in names or all(p in names for p in parts)):
            names = [n for n in [*names, *([] if route.name in names else [route.name])] if n not in parts] + [*parts]
    return list(dict.fromkeys([*names, *(r.name for r in found if r.spec.get("explicit"))]))


def _spec(name: str) -> dict[str, Any]:
    route = sync().routes.get(name)
    return route.spec if route is not None else {}


def is_tool(name: str) -> bool:
    """Can this intent make a message a request? "code" and "skill" only colour the answer."""
    return _spec(name).get("request") != "never"


def asked_in_so_many_words(names: Collection[str]) -> bool:
    return any(_spec(n).get("explicit") for n in names)


def is_request(names: Collection[str], text: str, signals: Collection[str]) -> bool:
    """Is the message a request because of one of its intents, whether or not it has an action verb?"""
    index, message = sync(), Message(text)
    for name in names:
        route = index.routes.get(name)
        if route is not None and is_tool(name) and (
                route.spec.get("request") == "always" or set(route.spec.get("request_when") or ()) & set(signals)
                or any(p.search(message) for p in route.request_if)):
            return True
    return False


def is_request_with_verb(names: Collection[str], text: str) -> bool:
    """The same for intents that only colour the answer, when the message has an action verb ("load the ... skill")."""
    index, message = sync(), Message(text)
    return any(p.search(message) for n in names if n in index.routes for p in index.routes[n].request_if_verb)


def without_masked(text: str) -> str:
    """The text without phrases that only look like an action ("load test"): for the search for action verbs."""
    for route in sync().routes.values():
        if route.spec.get("mask"):
            for pattern in route.patterns:
                text = pattern.rx.sub(" ", text)
    return text


def answer_route(names: Collection[str]) -> str | None:
    """The kind of model a plain answer about this needs ("code"), None for the usual one."""
    return next((r for n in names if (r := _spec(n).get("route"))), None)


def may_look_up(name: str) -> bool:
    """May a web search join a message with this intent? Not if it is about the user's own things or makes something."""
    route = sync().routes.get(name)
    return name == "general" or (route is not None and (not route.builtin or route.spec.get("web") in ("join", "own")))


def never_look_up(names: Collection[str]) -> bool:
    """Feelings and the like are never sent to a search engine, also not with the "Search the web" toggle."""
    return any(_spec(n).get("web") == "never" for n in names)


def own_research(names: Collection[str]) -> bool:
    """One of these intents has tools of its own for current facts (news, quotes, trips)."""
    return any(_spec(n).get("web") == "own" for n in names)


def knowledge(names: Collection[str], *, plan: bool = False) -> bool:
    """Should what the app learned about tricks and techniques be in the prompt?"""
    return any(_spec(n).get("knowledge") in (("answers", "plans") if plan else ("answers",)) for n in names)


def notes(names: Collection[str]) -> list[str]:
    """What the skills want the planning model to know for these intents."""
    return [n["text"] for n in sync().notes if set(n["intents"]) & set(names)]


def must_run(names: Collection[str], *, adding: bool, explicit: bool) -> list[str]:
    """Intents that only a real tool call fulfils, never a plain answer ("make a note ...", "remember ...")."""
    out = []
    for name in names:
        rule = _spec(name).get("must_run")
        if (rule == "adding" and adding) or (rule == "always" and explicit):
            out.append(name)
    return out


def makes(names: Collection[str], *, asked: bool) -> bool:
    """Does one of these intents stand for things the app makes (a chart, a picture), so that a request to make one is
    never answered with words? ``asked``: the message begins with "make", "create" ...; an intent whose patterns say
    it all ("write an e-mail ...", ``must_run: "matched"``) does not need that."""
    rules = {_spec(name).get("must_run") for name in names}
    return "matched" in rules or (asked and "making" in rules)


def runs_skill(names: Collection[str]) -> str | None:
    """The skill that answers this request itself, without a plan of the model ("flights from Delhi to Goa")."""
    index = sync()
    for name in names:
        route = index.routes.get(name)
        if route is not None and route.spec.get("runs") and not set(names) - {name, "web", "general"}:
            return route.skill
    return None


#: A title or text in quotes is a name, never the user asking: a draft called “Send the invoice” asks for nothing
_QUOTED = regex.compile(r"“[^”\n]{0,300}”|„[^“”\n]{0,300}[“”]|«[^»\n]{0,300}»|\"[^\"\n]{0,300}\"")


def unasked(tools: Collection[str], text: str) -> set[str]:
    """The tools among these that only the user's own words can ask for (``when_asked``: "send" for email.send), when
    the request does not: "make it more formal" was planned with sending the draft as well (live, 2026-12-21)."""
    rules = sync().when_asked
    if not rules or not tools:
        return set()
    message = Message(_QUOTED.sub("“…”", text or ""))
    return {t for t in tools if t in rules and not any(p.search(message) for p in rules[t])}


def never_adds(names: Collection[str]) -> bool:
    """Is it about something that exists already ("move my reminder")? Then nothing that adds a new one may run."""
    return any(_spec(n).get("never_adds") for n in names)


def no_delete(names: Collection[str]) -> list[dict[str, str]]:
    """The things among these intents that no tool deletes: ``what`` they are, and the ``page`` (``link``) that does."""
    return [spec for n in names if (spec := _spec(n).get("no_delete"))]


def shown(tool: str, result: Any) -> tuple[str, str] | None:
    """``(title, text)`` when a result is a text for the user, like an e-mail a tool wrote ("shows"): the planner puts
    it under the answer word for word. ``tool`` can be a whole skill ("skill:<name>")."""
    if not isinstance(result, dict):
        return None
    index = sync()
    if tool.startswith("skill:"):
        part = index.skills.get(tool.removeprefix("skill:"))
        found = list(part.shows.values()) if part is not None else []
    else:
        found = [index.shows[tool]] if tool in index.shows else []
    for keys in found:
        text = result.get(keys["text"])
        if isinstance(text, str) and text.strip():
            return " ".join(str(result.get(keys.get("title", "")) or "").split()), text.strip()
    return None


def step_tools(name: str) -> set[str]:
    """The tools of the quick steps of one intent."""
    return {s.spec["tool"] for s in sync().steps if name in s.intents and s.spec.get("tool")}


def for_the_model() -> list[str]:
    """The intents the model may choose from when the patterns were not sure: the built-in skills' own."""
    return [name for name, route in sync().routes.items() if route.builtin and is_tool(name)]


async def easy_plan(text: str) -> Any:
    """The plan of a skill with rules of its own for easy requests ("open YouTube"), or None."""
    for route in sync().routes.values():
        name = route.spec.get("planner") if route.builtin else None
        if name and (plan := await hook(name)(text)) is not None:
            return plan
    return None


def direct(names: Collection[str], text: str) -> bool:
    """Do the quick steps alone know the plan, so that no model call is needed?"""
    index, message = sync(), Message(text)
    for name in names:
        route = index.routes.get(name)
        rule = route.spec.get("direct") if route is not None else None
        if rule and not set(names) - {name, *rule["with"]} and not any(p.search(message) for p in route.direct_unless):
            return True
    return False


def quick_steps(names: Collection[str], text: str, *, attachments: Sequence[int] = (), pictures: Sequence[int] = (),
                adding: bool = True, explicit: bool = True, planned: Collection[str] = (),
                ranks: range = range(1, 1001)) -> Iterator[tuple[str, dict[str, Any], str]]:
    """``(tool, arguments, why)`` for a simple request. The caller adds each one it accepts to ``planned`` before it
    asks for the next: some steps only stand in for another. ``adding``: False when the user wants to read or delete.
    ``ranks``: only the steps in this part of the order."""
    index = sync()
    message, request = Message(text), Message(" ".join(text.split()))
    files = {"attachments": list(attachments), "pictures": list(pictures),
             "documents": [a for a in attachments if a not in set(pictures)]}
    for step in index.steps:
        if step.rank not in ranks or not step.applies(names, planned, files) \
                or (step.spec.get("tool") in index.adds and not adding):
            continue
        if not explicit and all(_spec(n).get("explicit") for n in step.intents):
            continue  # the model only guessed that the user wants this
        try:
            yield from step.plan(message, request, files)
        except Exception:  # one skill's mistake must not stop the others
            logger.exception("a quick step of the skill %s failed", step.skill)


def arguments(tool: str, text: str) -> dict[str, Any] | None:
    """The arguments the quick steps would give this tool for a text, whatever its intents."""
    message, request = Message(text), Message(" ".join(text.split()))
    files: dict[str, list[int]] = {"attachments": [], "pictures": [], "documents": []}
    for step in sync().steps:
        if step.spec.get("tool") == tool and (found := step.plan(message, request, files)):
            return found[0][1]
    return None


def tool_label(template: Any, args: dict[str, Any]) -> str | None:
    """One text of ``labels``: the first variant whose ``if`` fits the arguments."""
    if template is None or isinstance(template, str):
        return template
    for variant in template:
        conditions = variant.get("if") or {}
        if all(_holds(args, path, want) for path, want in conditions.items()):
            return variant["text"]
    return None


def _holds(args: dict[str, Any], path: str, want: Any) -> bool:
    value: Any = args
    for key in path.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return bool(value) if want is True else value == want


def research(part: str, text: str) -> Any:
    """The match of one of the web research rules (``routing.research`` of the skill that browses the web), or None."""
    message = Message(text)
    return next((m for p in sync().research.get(part) or () if (m := p.search(message)) is not None), None)


def cannot(text: str) -> str | None:
    """The direct answer to a request no skill can do, or None. A long message is never such a simple order."""
    message = Message(" ".join((text or "").split()))
    if not message.text or len(message.text) > 600:
        return None
    for limit in sync().limits:
        if not limit.spec.get("check") and (found := limit.found(message)) is not None:
            return render(limit.spec["reply"], {"found": found})
    return None


async def cannot_here(text: str) -> str | None:
    """The same for limits that depend on the user's setup, such as which devices are paired."""
    message = Message(" ".join((text or "").split()))
    for limit in sync().limits:
        if limit.spec.get("check") and (found := limit.found(message)) is not None:
            more = await hook(limit.spec["check"])(text, found)
            if more is not None:
                return render(limit.spec["reply"], {"found": {**found, **more}})
    return None


# =========================================================================== checks before a skill may load
def problems(manifest: dict[str, Any], *, builtin: bool, unsafe: Callable[..., str | None],
             tool_exists: Callable[[str], bool], asks_first: Callable[[str], bool]) -> list[str]:
    """Why a skill's ``routing`` cannot be used (empty: it can). ``unsafe(pattern, max_chars)`` is the ReDoS check,
    ``asks_first(tool)`` tells whether a tool can need an approval."""
    spec = manifest.get("routing")
    if not spec:
        return []
    out: list[str] = []
    words = spec.get("words") or {}
    own = set(manifest.get("tools") or [])
    for where, value, key in _pattern_places(spec):
        for source in value.get(key) or ():
            if key == "strip" and _EXPR.fullmatch(source):
                continue
            try:
                full = _WORDS.sub("x", expand(source, words))
                why = unsafe(full, MAX_EXPANDED)
            except ValueError as exc:
                why = str(exc)
            if why:
                out.append(f"{where} {key} /{source[:40]}/: {why}")
    if out:
        return out[:8]
    for tool in sorted(_named_tools(spec)):
        if not tool_exists(tool):
            out.append(f"the tool {tool} does not exist")
        elif not builtin and tool not in own:
            out.append(f"{tool} is not one of the skill's own tools")
    if not builtin:
        out += _custom_problems(manifest, spec)
        out += [f"{tool} asks for approval, so a custom skill cannot change its wording" for tool in spec.get("labels")
                or () if tool_exists(tool) and asks_first(tool)]
    try:
        ready = build(manifest, builtin=builtin)
    except (ValueError, KeyError) as exc:
        return [*out, str(exc)][:8]
    for tool, label in (spec.get("labels") or {}).items():
        texts = [label] if isinstance(label, str) else [variant["text"] for variant in label]
        odd = [p for text in texts for p in re.findall(r"\{([^{}]*)\}", text)
               if not re.fullmatch(r"[a-z][a-z0-9_]*", p)]
        out += [f"the wording of {tool}: “{{{p}}}” is not the name of an argument" for p in odd[:1]]
    for step in ready.steps:
        where = f"step {step.spec.get('tool') or step.spec.get('plan')}"
        out += _template_problems(step.spec, step.find + step.maybe, where)
    for limit in ready.limits:
        groups = None if limit.spec.get("check") else limit.patterns
        out += _template_problems(limit.spec, groups, "limit", keys=("reply",))
        out += [f"the limit does not answer its example “{e[:60]}”" for e in limit.spec.get("examples") or ()
                if limit.found(Message(e)) is None]
    for route in ready.routes:
        if not route.patterns and not route.spec.get("matcher"):
            out.append(f"{route.name}: no patterns")
        if route.spec.get("request") == "always":
            out += [f"{route.name}: “always” would make a request of the ordinary sentence “{text}”"
                    for text in STATEMENTS if route.matches(Message(text))][:1]
        out += [f"{route.name}: there is no {key} “{route.spec[key]}”" for key in ("matcher", "planner")
                if route.spec.get(key) and route.spec[key] not in HOOKS]
        if not any(isinstance(p, LivePattern) for p in route.patterns) and not route.spec.get("matcher"):
            out += [f"{route.name}: its patterns do not match its example “{e[:60]}”"
                    for e in route.spec.get("examples") or () if not route.matches(Message(e))]
    return out[:8]


def _pattern_places(spec: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any], str]]:
    for route in spec.get("intents") or ():
        for key in ("patterns", "unless", "request_if", "request_if_verb"):
            yield str(route.get("intent")), route, key
        yield str(route.get("intent")), route.get("direct") or {}, "unless"
    for step in spec.get("steps") or ():
        for key in ("find", "maybe", "unless", "strip"):
            yield f"step {step.get('tool') or step.get('plan')}", step, key
    for limit in spec.get("limits") or ():
        for key in ("patterns", "unless"):
            yield "limit", limit, key
    for key in spec.get("research") or {}:
        yield "research", spec["research"], key
    for key in spec.get("when_asked") or {}:
        yield "when_asked", spec["when_asked"], key
    for name, source in (spec.get("phrases") or {}).items():
        yield "phrases", {name: [source]}, name


def _named_tools(spec: dict[str, Any]) -> set[str]:
    tools = {t for r in spec.get("intents") or () for t in r.get("tools") or ()}
    tools |= {s["tool"] for s in spec.get("steps") or () if s.get("tool")}
    return tools.union(*(spec.get(key) or () for key in ("labels", "adds", "full_results", "answers", "shows",
                                                         "when_asked")))


def _custom_problems(manifest: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    """What only built-in skills may declare, and patterns that would take everyday messages."""
    out = [f"“{key}” is for built-in skills only" for key in BUILTIN_ONLY[""] if key in spec]
    for part in ("intents", "steps"):
        for item in spec.get(part) or ():
            out += [f"“{key}” in {part} is for built-in skills only" for key in BUILTIN_ONLY[part] if key in item]
    for route in spec.get("intents") or ():
        if route["intent"] != manifest["name"]:
            out.append(f"the intent of a custom skill has the skill's own name: {manifest['name']}")
    if out:
        return out
    ready = build(manifest, builtin=False)
    for text in EVERYDAY:
        if any(r.matches(Message(text)) for r in ready.routes):
            out.append(f"too broad: it takes an everyday message, “{text}”")
            break
    if not any(r.spec.get("patterns") for r in ready.routes):
        out.append("needs at least one pattern")
    return out


def _template_problems(spec: dict[str, Any], patterns: Sequence[Any] | None, where: str,
                       keys: Sequence[str] = ("args", "strip")) -> list[str]:
    """Templates that name a value the step cannot have. ``patterns`` None: the values come from a check."""
    groups = None if patterns is None else {g for p in patterns for g in p.rx.groupindex} \
        if not any(isinstance(p, LivePattern) for p in patterns) else None
    out = []
    for text in _texts({k: spec.get(k) for k in keys}):
        for m in _EXPR.finditer(text):
            try:
                path, _ = _parse(m.group(1))
            except ValueError as exc:
                out.append(f"{where}: {exc}")
                continue
            if path[0] == "found" and (len(path) < 2 or (groups is not None and path[1] not in groups)):
                out.append(f"{where}: no pattern has a group named “{path[-1]}”")
    if "args" in keys and not spec.get("plan"):
        if not spec.get("tool"):
            out.append(f"{where}: names no tool")
    elif spec.get("plan") and spec["plan"] not in HOOKS:
        out.append(f"{where}: there is no plan “{spec['plan']}”")
    return out


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _texts(v)
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v)
