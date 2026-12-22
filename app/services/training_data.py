"""Training data: what Elvin Ace learned or was taught that may ship with the code, in ``training/``.

**Export** (``scripts/export_training_data.py`` -> :func:`export_training`) reads through the app's database session
(read-only) and writes sanitized, deterministic JSON - sorted, stable ids, no timestamps, UTF-8, LF:

* ``knowledge.json`` - active knowledge items (scam / manipulation / phishing / site-flow techniques) learned from
  trusted feeds, taught by the user or AI-inferred and then approved. The built-in seeds stay in code
  (``app/services/knowledge.py``). Third-party text is never copied: a description that repeats the source article
  (rule-extracted feed items) is replaced by one written from our own indicators, and only the source URL is kept.
* ``skills/<name>.md`` + ``skills.json`` - custom skills that passed the validation pipeline.
* ``soak_cases.json`` - the prompt catalogue of the real-AI soak test (``scripts/stress/soak_cases.py``).
* ``lessons.json`` - corrections of wrong answers made in the AI training runs (scripts/stress/ai_soak.py): "error"
  memories tagged ``meta.origin = "training"`` (or whose correction is one of the soak test's own prompts).
* ``playbook.json`` - rules of the failure playbook (app/services/playbook.py) that the training runs alone support.
* ``corrections.json`` - ONLY with ``include_corrections=True``: the USER's corrections of wrong answers, after PII
  scrubbing (e-mail addresses, phone numbers, IP addresses, names from contacts, paths, this PC's user and host
  name, secrets). Never mixed with the two files above.

**The content filter.** Every item is checked before it is written (``scripts/check_publish_safe.py``
:func:`training_problems`, the check the publish test runs on ``training/`` again): one that holds a secret, a name of
a contact or device, an address, a phone number, a path or profanity is dropped, and the report counts what was
dropped and why, without showing it. Training lessons and rules must be clean as they are; knowledge, skills and the
user's corrections are scrubbed first (and dropped when they held a secret).

Never exported: personal memories (likes, dislikes, health, emotions, people, goals, routines, preferences and
standing instructions, facts about the user, chat summaries, skill usage), system/tool error lessons (runtime
diagnostics that quote requests and tool arguments), task patterns (the user's own repeated requests), chats, mail,
contacts, notes, reminders, the vault, files and devices. Every free-text field that is exported is scrubbed, and
the export report lists every exported item for review before it is committed.

**Import** (startup hook, :func:`import_training`) loads ``knowledge.json`` and, when present, ``lessons.json``,
``corrections.json`` and ``playbook.json`` into the database, idempotently. A ledger in ``app_settings`` remembers
each imported item and the fingerprint of the row as it was written: an item is inserted once; it is updated from a
newer training file only while its row is still exactly as imported; a row the user edited, rejected or deleted is
never touched again. The export leaves
``data/training-origin.json`` (ids only, never committed): the install that exported the data skips its own items,
so it never gets scrubbed copies of what it already has. Knowledge from a
trusted feed keeps ``source_kind="trusted_feed"`` and its source URLs; curated knowledge (taught or approved by the
maintainer) becomes ``source_kind="builtin"`` with its source URLs or "Elvin Ace training data" as provenance.
Recipes (``training/recipes/*.json``) are not copied into the database: the recipes service
(``app/services/recipes.py``) reads and validates them from the files; the importer only counts them.
``TRAINING_IMPORT=false`` switches the importer off.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib.util
import ipaddress
import json
import logging
import re
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from app.core.config import BASE_DIR, env
from app.core.limits import LIMITS, LimitExceeded, enforce_count, serialize_inserts
from app.db.session import get_sessionmaker
from app.models.memory import MEMORY_KINDS, KnowledgeItem, Memory, TaskPattern
from app.services import knowledge, vectors
from app.services.settings_store import get_setting, set_setting
from app.services.startup import on_startup

logger = logging.getLogger(__name__)

__all__ = ["ExportResult", "Scrubber", "export_training", "import_training", "load_recipes", "training_dir"]

FORMAT = "elvin-ace-training"
VERSION = 1
LICENSE_NOTE = ("MIT, like the code (see LICENSE). Source URLs point to third-party pages that keep their own "
                "terms; no third-party article text is included.")
LEDGER_KNOWLEDGE = "training.ledger.knowledge"
LEDGER_LESSONS = "training.ledger.lessons"
CURATED_REF = "Elvin Ace training data"
CORRECTION_WHERE = "user_correction"  # app.services.lessons.CORRECTION_WHERE
#: ``meta.origin`` of lessons (and the origin of failures and rules) made in an AI training run, never by the user
TRAINING_ORIGIN = "training"
#: How the training run (scripts/stress/ai_soak.py) names its projects and chats.
TRAINING_PROJECT = "AI soak test"
TRAINING_CHAT = "[soak]"
#: Knowledge domains about the user's own things: never exported.
PERSONAL_DOMAINS = {"device", "devices", "personal", "contacts", "people", "health", "vault", "files", "mail"}
ORIGINS = ("trusted_feed", "curated")
_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FILE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}\.md$")


def training_dir() -> Path:
    raw = env("TRAINING_DIR", "")
    path = Path(raw) if raw else BASE_DIR / "training"
    return path if path.is_absolute() else (BASE_DIR / path)


async def is_training_chat(chat_id: int | None, db: AsyncSession | None = None) -> bool:
    """Is this a chat of the AI training run (scripts/stress/ai_soak.py)? What is learned there is training data, kept
    apart from what the user's own chats taught."""
    if not chat_id:
        return False
    from app.models.chat import Chat, Project

    async def look(session: AsyncSession) -> bool:
        row = (await session.execute(select(Chat.title, Project.name).outerjoin(Project, Project.id == Chat.project_id)
                                     .where(Chat.id == int(chat_id)))).first()
        return row is not None and (str(row[0] or "").startswith(TRAINING_CHAT)
                                    or str(row[1] or "").startswith(TRAINING_PROJECT))

    if db is not None:
        return await look(db)
    async with get_sessionmaker()() as own:
        found = await look(own)
        await own.commit()
    return found


def _digest(text_value: str) -> str:
    return hashlib.sha256(text_value.encode("utf-8")).hexdigest()


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _dump(data: Any) -> str:
    """The on-disk JSON form: stable key order, 2-space indent, UTF-8 (not escaped), LF, final newline."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _norm_title(title: str) -> str:
    return " ".join((title or "").split()).casefold()


def knowledge_id(domain: str, title: str) -> str:
    """Stable id of a knowledge item: the same domain + title gives the same id on every install."""
    return "kn-" + _digest(f"{domain}\n{_norm_title(title)}")[:12]


# =============================================================================================== PII scrubbing
_RESERVED_MAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(?:example(?:\.com|\.org|\.net)?|test|invalid|localhost|local|"
                            r"internal)$")
_EMAIL = re.compile(r"(?<![\w.+%-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}"
                    r"[A-Za-z0-9])?\.)+[A-Za-z]{2,24}(?![\w-])")
_PHONES = (
    re.compile(r"(?<![\w+/=.#-])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}(?![\w/-])"),
    re.compile(r"(?<![\w.+/#-])(?:\(\d{3}\)\s?|\d{3}[.-])\d{3}[.-]\d{4}(?![\w.-]*\d)"),
    re.compile(r"(?<![\w.+/#-])0\d{2,4}[ -]\d{3,4}[ -]?\d{3,4}(?![\w.-]*\d)"),
    re.compile(r"(?<![\w.+/#-])[6-9]\d{4}[ -]\d{5}(?![\w.-]*\d)"),
)
_IPV4 = re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
                   r"(?![\w.]*\w)")
_WIN_PATH = re.compile(r"(?i)(?<![\w/])[a-z]:[\\/][^\s\"'`<>|*?]*")
_UNC_PATH = re.compile(r"(?<![\w])\\\\[\w.$-]+\\[^\s\"'`<>|*?]*")
_POSIX_HOME = re.compile(r"(?<![\w.])/(?:home|Users|root)/[^\s\"'`<>|*?]*")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@:]*(?::[^/\s@]*)?@")
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{22,255})\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-(?:ant-|proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9a-zA-Z]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|token)\b\s*[:=]\s*\S{6,}"),
)
#: Words that may be a contact's name but are also ordinary words in techniques ("Hi Mum" scams, "the bank"), and
#: the scrubber's own placeholder words (a contact called "Email" must not turn "[email]" into "[[name]]").
_COMMON_WORDS = {"mom", "mum", "dad", "mama", "papa", "mother", "father", "son", "daughter", "sister", "brother",
                 "wife", "husband", "boss", "work", "home", "office", "bank", "police", "support", "admin", "team",
                 "help", "info", "service", "unknown", "family", "friend", "group", "me", "you", "the", "and",
                 "email", "phone", "path", "name", "user", "host", "secret", "ip"}


def _fictional_phone(digits: str) -> bool:
    """555 exchange (North America), Ofcom's drama range +44 7700 900xxx, sequential or zero-filled numbers."""
    return digits[-7:-4] == "555" or digits.startswith("447700900") or "1234567" in digits or "000000" in digits


@dataclass
class Scrubber:
    """Replaces personal data in free text with ``[email]``, ``[phone]``, ``[ip]``, ``[path]``, ``[name]``,
    ``[user]``, ``[host]`` and ``[secret]``. ``names`` = contacts' names (and any other personal words)."""

    names: Iterable[str] = ()
    username: str = ""
    hostname: str = ""
    _names_rx: re.Pattern[str] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        words: set[str] = set()
        for name in self.names:
            name = " ".join(str(name or "").split())
            if len(name) >= 4 and name.casefold() not in _COMMON_WORDS:
                words.add(name)
            for part in re.split(r"[\s,.;:()/<>\"'-]+", name):
                if len(part) >= 3 and part[:1].isupper() and part.casefold() not in _COMMON_WORDS:
                    words.add(part)
        if words:
            alternatives = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
            self._names_rx = re.compile(rf"(?i)(?<![\w]){'(?:' + alternatives + ')'}(?![\w])")

    def __call__(self, value: str) -> str:
        if not value:
            return value
        out = value
        for rx in _SECRET_PATTERNS:
            out = rx.sub("[secret]", out)
        out = _URL_USERINFO.sub(r"\1", out)
        out = _EMAIL.sub(lambda m: m.group(0) if _RESERVED_MAIL.search(m.group(0)) else "[email]", out)
        out = _UNC_PATH.sub("[path]", out)
        out = _WIN_PATH.sub("[path]", out)
        out = _POSIX_HOME.sub("[path]", out)
        for rx in _PHONES:
            out = rx.sub(lambda m: m.group(0) if _fictional_phone(re.sub(r"\D", "", m.group(0))) or not
                         9 <= len(re.sub(r"\D", "", m.group(0))) <= 15 else "[phone]", out)
        out = _IPV4.sub(self._ip, out)
        # The host name first: it often contains the user name (DESKTOP-JDOE), which must not split it.
        for word, label in ((self.hostname, "[host]"), (self.username, "[user]")):
            if word and len(word) >= 3 and word.casefold() not in {"admin", "user", "root", "runner", "localhost"}:
                out = re.sub(rf"(?i)(?<![\w]){re.escape(word)}(?![\w])", label, out)
        if self._names_rx is not None:
            out = self._names_rx.sub("[name]", out)
        return out

    @staticmethod
    def _ip(m: re.Match[str]) -> str:
        try:
            addr = ipaddress.ip_address(m.group(0))
        except ValueError:
            return m.group(0)
        if addr.is_loopback or addr.is_unspecified or any(addr in ipaddress.ip_network(n) for n in (
                "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")):
            return m.group(0)
        return "[ip]"


def clean_source_urls(ref: str | None) -> list[str]:
    """The http(s) URLs of a ``source_ref`` (space separated), without credentials, query or fragment."""
    out: list[str] = []
    for part in (ref or "").split():
        try:
            u = urlsplit(part)
            if u.scheme not in ("http", "https") or not u.hostname:
                continue
            host = u.hostname + (f":{u.port}" if u.port else "")  # .port raises on a malformed port
        except ValueError:
            continue
        url = urlunsplit((u.scheme, host, u.path, "", ""))
        if url not in out:
            out.append(url[:300])
    return out


# =============================================================================================== export
@dataclass
class ExportResult:
    out_dir: Path
    written: list[str] = field(default_factory=list)     # files whose content changed
    unchanged: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)    # every exported item, for the review list
    excluded: dict[str, int] = field(default_factory=dict)       # what was left out, counted (never shown)
    dropped: dict[str, dict[str, int]] = field(default_factory=dict)  # file -> {why: items dropped by the filter}
    notes: list[str] = field(default_factory=list)

    def report(self) -> str:
        lines = ["# Training data export - review before committing", "",
                 f"Output folder: {self.out_dir.name}/ · changed: {len(self.written)} · unchanged: "
                 f"{len(self.unchanged)} · removed: {len(self.removed)}", ""]
        for name in self.written:
            lines.append(f"* wrote {name}")
        for name in self.removed:
            lines.append(f"* removed {name}")
        lines += ["", f"## Exported items ({len(self.items)})", ""]
        by_file: dict[str, list[dict[str, Any]]] = {}
        for item in self.items:
            by_file.setdefault(item["file"], []).append(item)
        for name in sorted(by_file):
            lines.append(f"### {name} ({len(by_file[name])})")
            for item in by_file[name]:
                note = f" - {'; '.join(item['notes'])}" if item.get("notes") else ""
                lines.append(f"* `{item['id']}` {item['label']}{note}")
            lines.append("")
        if self.dropped:
            total = sum(n for reasons in self.dropped.values() for n in reasons.values())
            lines.append(f"## Dropped by the content filter ({total} - the text is not shown)")
            for name in sorted(self.dropped):
                for why, n in sorted(self.dropped[name].items()):
                    lines.append(f"* {name}: {n} item(s) with {why}")
            lines.append("")
        lines.append("## Not exported (personal or unreviewed - counted, never read into the export)")
        for key in sorted(self.excluded):
            lines.append(f"* {key}: {self.excluded[key]}")
        if self.notes:
            lines += ["", "## Notes", *[f"* {n}" for n in self.notes]]
        return "\n".join(lines) + "\n"


def publish_check() -> Any:
    """``scripts/check_publish_safe.py`` as a module: one set of patterns for the export and for the check before
    publishing."""
    cached = sys.modules.get("_elvin_publish_check")
    if cached is None:
        path = BASE_DIR / "scripts" / "check_publish_safe.py"
        spec = importlib.util.spec_from_file_location("_elvin_publish_check", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        cached = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cached  # dataclasses look their module up while the class is created
        spec.loader.exec_module(cached)
    return cached


class ContentFilter:
    """Why an item must not be published: its texts are checked like ``scripts/check_publish_safe.py`` checks
    ``training/``, with the names of this install's contacts and devices and this PC's own names."""

    def __init__(self, names: Iterable[str], scrub: Scrubber, *, username: str = "", hostname: str = "") -> None:
        self.check = publish_check()
        self.profanity = self.check.Profanity()
        self.names = self.check.NameDigests.of(names, salt=uuid.uuid4().hex)
        self.identity = self.check.Identity(username=username, hostname=hostname)
        self.scrub = scrub

    def problems(self, value: Any, *, strict: bool = True) -> list[str]:
        """The reasons, worded for the report ("a secret", "profanity"...); ``strict``: the scrubber must have nothing
        to replace either."""
        found = []
        for text_value in self.check._json_strings(value):  # noqa: SLF001 - the check's own walk over an item
            here = [what for what, _, _ in self.check.training_problems(
                text_value, profanity=self.profanity, names=self.names, identity=self.identity)]
            if strict and not here and self.scrub(text_value) != text_value:
                here.append("personal data")
            found += here
        words = {"secret": "a secret", "secret in words": "a secret", "profanity": "profanity"}
        return sorted({words.get(w, f"personal data ({w})" if w != "personal data" else w) for w in found})


@dataclass
class _Ctx:
    scrub: Scrubber
    result: ExportResult
    filter: ContentFilter

    def keep(self, file: str, item: Any, *, strict: bool, raw: Any = None) -> bool:
        """False (and counted) when the item must not be published. ``raw``: its text before scrubbing - an item that
        held a secret is dropped, not repaired."""
        reasons = self.filter.problems(item, strict=strict)
        if raw is not None and "a secret" not in reasons and "a secret" in self.filter.problems(raw, strict=False):
            reasons.append("a secret")
        if not reasons:
            return True
        counts = self.result.dropped.setdefault(file, {})
        why = " and ".join(sorted({"personal data" if r.startswith("personal data") else r for r in reasons}))
        counts[why] = counts.get(why, 0) + 1
        return False

    def clean(self, value: Any, notes: list[str], what: str, limit: int = 4000) -> str:
        raw = " ".join(str(value or "").split()) if what != "multiline" else str(value or "").strip()
        out = self.scrub(raw)[:limit]
        if out != raw[:limit]:
            notes.append(f"personal data removed from {what}")
        return out


async def _read_only(db: AsyncSession) -> None:
    """The export never writes: PostgreSQL gets a read-only transaction, SQLite ``query_only`` on the session's
    connection (switched off again by :func:`_end_read_only` before the connection goes back to the pool)."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(text("SET TRANSACTION READ ONLY"))
    elif dialect == "sqlite":
        await db.execute(text("PRAGMA query_only = ON"))


async def _end_read_only(db: AsyncSession) -> None:
    try:
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("PRAGMA query_only = OFF"))  # same transaction = same connection
    finally:
        await db.rollback()


def _count(result: ExportResult, key: str, n: int = 1) -> None:
    result.excluded[key] = result.excluded.get(key, 0) + n


async def _contact_names(db: AsyncSession) -> list[str]:
    from app.models.productivity import Contact

    return [n for n in (await db.execute(select(Contact.name))).scalars() if n]


async def _device_names(db: AsyncSession) -> list[str]:
    from app.models.devices import Device

    rows = (await db.execute(select(Device.name, Device.hostname))).all()
    return [n for row in rows for n in row if n]


def _copied_from_source(description: str, article_texts: list[str]) -> bool:
    """Does the description repeat the source article (a copied summary rather than our own words)?"""
    desc = " ".join(description.split()).casefold()
    if len(desc) < 30:
        return False
    for article in article_texts:
        art = " ".join(article.split()).casefold()
        if not art:
            continue
        if desc in art or art in desc:
            return True
        if SequenceMatcher(None, desc[:1500], art[:1500], autojunk=False).ratio() >= 0.6:
            return True
    return False


def _own_description(title: str, domain: str, sources: list[str], signals: list[str]) -> str:
    hosts = sorted({urlsplit(u).hostname or "" for u in sources} - {""})
    text_value = f"{title}: a {domain} technique"
    if hosts:
        text_value += f" described by {', '.join(hosts[:3])} (see the source)"
    text_value += "."
    if signals:
        text_value += f" Red flags: {'; '.join(signals[:5])}."
    return text_value[:4000]


async def _export_knowledge(db: AsyncSession, ctx: _Ctx) -> list[dict[str, Any]]:
    from app.models.insights import NewsItem

    res = ctx.result
    rows = (await db.execute(select(KnowledgeItem).options(defer(KnowledgeItem.embedding))
                             .order_by(KnowledgeItem.id))).scalars().all()
    seeds = {(s["domain"], _norm_title(s["title"])) for s in knowledge.SEEDS}
    wanted_urls = {u for r in rows if r.source_kind == "trusted_feed" for u in clean_source_urls(r.source_ref)}
    articles: dict[str, list[str]] = {}
    if wanted_urls:
        for news in (await db.execute(select(NewsItem.url, NewsItem.title, NewsItem.summary))).all():
            url = (clean_source_urls(news.url) or [""])[0]
            if url in wanted_urls:
                articles.setdefault(url, []).append(f"{news.title or ''}\n{news.summary or ''}")
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = (row.domain, _norm_title(row.title))
        if row.status != "active":
            _count(res, f"knowledge ({row.status}: not reviewed or switched off)")
            continue
        if row.source_kind == "builtin" and key in seeds:
            continue  # shipped in code (app/services/knowledge.py SEEDS)
        if row.domain in PERSONAL_DOMAINS or row.skill == "device-controller":
            _count(res, "knowledge about the user's own devices/data")
            continue
        notes: list[str] = []
        origin = "trusted_feed" if row.source_kind == "trusted_feed" else "curated"
        sources = clean_source_urls(row.source_ref)
        raw_ind = dict(row.indicators or {})
        title = ctx.clean(row.title, notes, "the title", 200)
        description = ctx.clean(row.description, notes, "the description")
        scrubbed_ind: dict[str, Any] = {}
        for k in knowledge.INDICATOR_KEYS:
            values = [str(v) for v in raw_ind.get(k) or [] if isinstance(v, str)]
            if k == "patterns":
                kept = [p for p in values if ctx.scrub(p) == p]
                if len(kept) != len(values):
                    notes.append(f"{len(values) - len(kept)} pattern(s) with personal data dropped")
                scrubbed_ind[k] = kept
            else:
                scrubbed_ind[k] = [ctx.clean(v, notes, f"indicators.{k}", 300) for v in values]
        if origin == "trusted_feed":
            # Copied text: marked as rule-extracted, a near-copy of the stored article, or - once the article was
            # pruned (NEWS_RETENTION_DAYS) - stored with the rule extractor's low trust (0.6, below activation).
            texts = [a for u in sources for a in articles.get(u, [])]
            copied = (raw_ind.get("extracted_by") == "rules" or _copied_from_source(row.description or "", texts)
                      or (not texts and float(row.trust or 0) < knowledge.ACTIVE_TRUST))
            if copied:
                description = _own_description(title, row.domain, sources, scrubbed_ind.get("signals") or [])
                scrubbed_ind["phrases"] = []
                scrubbed_ind["examples"] = []
                notes.append("copied article text replaced by our own description (source URL kept)")
        indicators, rejected = knowledge.clean_indicators(scrubbed_ind)
        if rejected:
            notes.append(f"{len(rejected)} unsafe pattern(s) dropped")
        if not 3 <= len(title) <= 200 or len(description) < 10:
            res.notes.append(f"knowledge item #{row.id} skipped: title/description too short after cleaning")
            continue
        if not ctx.keep("knowledge.json", [title, description, indicators], strict=False,
                        raw=[row.title, row.description, raw_ind]):
            continue
        kid = knowledge_id(row.domain, title)
        if kid in out:
            res.notes.append(f"knowledge item #{row.id} skipped: same domain and title as {kid}")
            continue
        skill = row.skill if row.skill and _SKILL_NAME.match(row.skill) else None
        out[kid] = {"id": kid, "domain": row.domain, "title": title, "description": description,
                    "indicators": indicators,
                    "severity": row.severity if row.severity in knowledge.SEVERITIES else "medium",
                    "skill": skill,
                    "provenance": {"origin": origin, "sources": sources, "trust": round(float(row.trust or 0), 3)}}
        where = ", ".join(urlsplit(u).hostname or "" for u in sources[:2])
        kind = "trusted feed" if origin == "trusted_feed" else "curated"
        res.items.append({"file": "knowledge.json", "id": kid, "notes": notes,
                          "label": f"[{row.domain}] {title} ({kind}{', ' + where if where else ''})"})
    return sorted(out.values(), key=lambda r: (r["domain"], _norm_title(r["title"]), r["id"]))


def lesson_content(question: str, reply: str, correction: str) -> str:
    """The lesson text, in the words app/services/lessons.py uses for a user's correction."""
    said = f"I answered “{reply}”" if reply else "my answer was wrong"
    return f"When the user asked “{question}”, {said}, and the user corrected me: “{correction}”."


def _same_text(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def training_corrections(path: Path | None = None) -> set[str]:
    """What the soak test says when it corrects an answer (its own prompts): lessons stored before the chats were
    tagged are recognised by them. Clipped like app/services/lessons.py stores them."""
    path = path or BASE_DIR / "scripts" / "stress" / "soak_cases.py"
    try:
        cases = _load_soak_module(path).catalogue()
    except Exception:
        logger.warning("the soak test's corrections could not be read", exc_info=True)
        return set()
    return {_same_text(c.correction)[:1199] for c in cases if getattr(c, "correction", None)}


async def _export_lessons(db: AsyncSession, ctx: _Ctx, include: bool,
                          soak_path: Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(lessons of the training runs, the user's own corrections)`` - two files, never mixed. The wrong answers of
    the training runs are left out: they were written with the user's memories in the prompt."""
    res = ctx.result
    counts = dict((await db.execute(select(Memory.kind, func.count()).group_by(Memory.kind))).all())
    for kind, n in sorted(counts.items()):
        if kind != "error":
            res.excluded[f"memories: {MEMORY_KINDS.get(kind, kind)} (personal)"] = int(n)
    errors = (await db.execute(select(Memory).options(defer(Memory.embedding)).where(Memory.kind == "error")
                               .order_by(Memory.id))).scalars().all()
    corrections = [m for m in errors if (m.meta or {}).get("where") == CORRECTION_WHERE and m.invalidated_at is None]
    system = len(errors) - len(corrections)
    if system:
        res.excluded["memories: system/tool error lessons (runtime diagnostics)"] = system
    known = training_corrections(soak_path) if corrections else set()
    trained: dict[str, dict[str, Any]] = {}
    own: dict[str, dict[str, Any]] = {}
    skipped = 0
    for mem in corrections:
        meta = mem.meta or {}
        is_training = meta.get("origin") == TRAINING_ORIGIN or _same_text(meta.get("correction"))[:1199] in known
        if not is_training and not include:
            skipped += 1
            continue
        file = "lessons.json" if is_training else "corrections.json"
        raw = [meta.get("question"), meta.get("correction"), *([] if is_training else [meta.get("reply")])]
        notes: list[str] = []
        if is_training:  # clean as it is, or not at all
            question, reply = " ".join(str(meta.get("question") or "").split())[:400], ""
            correction = " ".join(str(meta.get("correction") or "").split())[:1200]
        else:
            question = ctx.clean(meta.get("question"), notes, "the question", 400)
            reply = ctx.clean(meta.get("reply"), notes, "the wrong reply", 800)
            correction = ctx.clean(meta.get("correction"), notes, "the correction", 1200)
        if not correction:
            continue
        if not ctx.keep(file, [question, reply, correction], strict=is_training, raw=raw):
            continue
        lid = "ls-" + _digest(f"{question}\n{correction}")[:12]
        kind = TRAINING_ORIGIN if is_training else CORRECTION_WHERE
        target = trained if is_training else own
        if lid in target:
            continue
        target[lid] = {"id": lid, "kind": kind, "question": question, "wrong_reply": reply, "correction": correction}
        res.items.append({"file": file, "id": lid, "notes": notes,
                          "label": f"correction: {correction[:90]}{'…' if len(correction) > 90 else ''}"})
    if skipped:
        res.excluded["memories: user-correction lessons (export with --include-corrections)"] = skipped
    return sorted(trained.values(), key=lambda r: r["id"]), sorted(own.values(), key=lambda r: r["id"])


def playbook_id(tool: str, signature: str, action: dict[str, Any]) -> str:
    return "pb-" + _digest(f"{tool}\n{signature}\n{_canonical(action)}")[:12]


async def _export_playbook(db: AsyncSession, ctx: _Ctx) -> list[dict[str, Any]]:
    """Rules the training runs alone support (and rules imported from training/ before). Built-in rules ship in code;
    a rule that needed the user's own runs is theirs."""
    from app.models.playbook_models import PlaybookRule

    rows = (await db.execute(select(PlaybookRule).order_by(PlaybookRule.id))).scalars().all()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.origin == "builtin":
            continue
        if row.origin not in (TRAINING_ORIGIN, "import"):
            _count(ctx.result, "failure playbook: rules learned from the user's own runs")
            continue
        if not row.enabled:
            _count(ctx.result, "failure playbook: rules switched off by the user")
            continue
        item = {"tool": row.tool, "signature": row.signature, "cause": row.cause, "instruction": row.instruction,
                "action": row.action or {}}
        if not ctx.keep("playbook.json", item, strict=True):
            continue
        rid = playbook_id(row.tool, row.signature, row.action or {})
        out[rid] = {"id": rid, **item, "evidence": {"tries": int(row.evidence_tries or 0),
                                                    "successes": int(row.evidence_successes or 0)}}
        ctx.result.items.append({"file": "playbook.json", "id": rid, "notes": [],
                                 "label": f"{row.tool}: {row.signature} -> {row.instruction[:90]}"})
    return sorted(out.values(), key=lambda r: (r["tool"], r["signature"], r["id"]))


async def _export_skills(db: AsyncSession, ctx: _Ctx) -> tuple[list[dict[str, Any]], dict[str, str]]:
    from app.models.skills import Skill
    from app.skills import loader

    rows = (await db.execute(select(Skill).options(defer(Skill.embedding)).where(Skill.builtin.is_(False))
                             .order_by(Skill.name))).scalars().all()
    index: list[dict[str, Any]] = []
    files: dict[str, str] = {}
    for row in rows:
        if row.status not in ("loaded", "unloaded"):
            _count(ctx.result, f"custom skills ({row.status}: did not pass the pipeline)")
            continue
        try:
            data = loader.abs_path(row.path).read_bytes()
        except (OSError, ValueError):
            ctx.result.notes.append(f"custom skill {row.name}: file missing - not exported")
            continue
        if hashlib.sha256(data).hexdigest() != row.checksum:
            ctx.result.notes.append(f"custom skill {row.name}: file changed since it was verified - not exported")
            continue
        notes: list[str] = []
        raw = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        body = "\n".join(ctx.scrub(line) for line in raw.split("\n"))
        if body != raw:
            notes.append("personal data removed (re-run Verify & import after copying it into skills/custom)")
        name = row.name if _SKILL_NAME.match(row.name or "") else None
        if name is None:
            continue
        if not ctx.keep("skills.json", [row.title, body], strict=False, raw=[row.title, raw]):
            continue
        filename = f"{name}.md"
        files[filename] = body if body.endswith("\n") else body + "\n"
        manifest = row.manifest or {}
        index.append({"name": name, "file": f"skills/{filename}", "version": row.version, "title": row.title,
                      "category": row.category, "tools": [str(t) for t in manifest.get("tools") or []],
                      "sha256": _digest(files[filename])})
        ctx.result.items.append({"file": "skills.json", "id": name, "notes": notes,
                                 "label": f"{row.title} (v{row.version}, tools: "
                                          f"{', '.join(index[-1]['tools'][:4]) or 'none'})"})
    return sorted(index, key=lambda r: r["name"]), files


# ----------------------------------------------------------------------------------------------- soak cases
def _regex(p: re.Pattern[str]) -> dict[str, Any]:
    flags = "".join(c for f, c in ((re.I, "i"), (re.M, "m"), (re.S, "s"), (re.X, "x")) if p.flags & f)
    return {"regex": p.pattern, "flags": flags}


def _strings_of(code: Any) -> list[str]:
    out: list[str] = []
    for const in getattr(code, "co_consts", ()) or ():
        if isinstance(const, str) and const.strip() and const != getattr(code, "co_name", None):
            out.append(const)
        elif hasattr(const, "co_consts"):
            out.extend(_strings_of(const))
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, re.Pattern):
        return _regex(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_jsonable(v) for v in items]
    if callable(value):
        return describe_check(value)
    return repr(value)


def describe_check(fn: Callable[..., Any]) -> dict[str, Any]:
    """A soak-test check as data: the helper that built it (has, lacks, used, created ...) and its arguments, read
    from the closure. A hand-written check (``custom``) is described by its name and the texts it contains."""
    qual = getattr(fn, "__qualname__", "") or ""
    code = getattr(fn, "__code__", None)
    if ".<locals>." not in qual:  # a plain function: hand-written logic
        return {"function": getattr(fn, "__name__", "?"), "doc": (fn.__doc__ or "").strip() or None,
                "strings": _strings_of(code) if code else []}
    out: dict[str, Any] = {"check": qual.split(".<locals>.")[0]}
    cells = dict(zip(getattr(code, "co_freevars", ()), getattr(fn, "__closure__", None) or (), strict=False))
    for name, cell in sorted(cells.items()):
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        if name == "fn" and callable(value):
            inner = getattr(value, "__code__", None)
            out["function"] = getattr(value, "__name__", "?")
            out["strings"] = _strings_of(inner) if inner else []
            continue
        out[name] = _jsonable(value)
    # "rx" holds the compiled patterns (alone, or as (compiled, source) pairs): one "regex" key with the flags,
    # instead of a second, flag-less copy in "patterns".
    if "rx" in out:
        compiled = out.pop("rx")
        if isinstance(compiled, list):
            compiled = [c[0] if isinstance(c, list) and c and isinstance(c[0], dict) else c for c in compiled]
            if [c.get("regex") for c in compiled if isinstance(c, dict)] == out.get("patterns"):
                out.pop("patterns")
        out["regex"] = compiled
    return out


def _load_soak_module(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("_elvin_soak_cases_export", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the class is created
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def export_soak_cases(path: Path | None = None) -> dict[str, Any]:
    path = path or BASE_DIR / "scripts" / "stress" / "soak_cases.py"
    module = _load_soak_module(path)
    cases = []
    for case in module.catalogue():
        data: dict[str, Any] = {}
        for f in dataclasses.fields(case):
            value = getattr(case, f.name)
            if f.name == "turns":
                turns = []
                for turn in value:
                    t: dict[str, Any] = {}
                    for tf in dataclasses.fields(turn):
                        tv = getattr(turn, tf.name)
                        if tf.name == "prompt":
                            t["prompts"] = list(tv) if isinstance(tv, (list, tuple)) else [tv]
                        elif tf.name == "checks":
                            t["checks"] = [describe_check(c) for c in tv]
                        else:
                            t[tf.name] = _jsonable(tv)
                    turns.append(t)
                data["turns"] = turns
            elif f.name == "reprobe_checks":
                data["reprobe_checks"] = [describe_check(c) for c in value or []]
            elif f.name == "cat":
                data["category"] = value
            else:
                data[f.name] = _jsonable(value)
        cases.append(data)
    return {"format": f"{FORMAT}/soak-cases", "version": VERSION,
            "about": "Prompts of the real-AI soak test with the automatic checks of each answer. Generated from "
                     "scripts/stress/soak_cases.py by scripts/export_training_data.py - edit the Python file, not "
                     "this one. Regex checks use Python re syntax; flags: i = ignore case, s = dot matches newline, "
                     "m = multiline.",
            "license": "MIT, like the code (see LICENSE).",
            "source": "scripts/stress/soak_cases.py",
            "markers": {"mark": getattr(module, "MARK", None), "contact": getattr(module, "CONTACT", None)},
            "cases": cases}


# ----------------------------------------------------------------------------------------------- writing
def _write(path: Path, content: str, result: ExportResult) -> None:
    rel = path.relative_to(result.out_dir).as_posix()
    data = content.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        result.unchanged.append(rel)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    result.written.append(rel)


def _remove(path: Path, result: ExportResult) -> None:
    if path.is_file():
        path.unlink()
        result.removed.append(path.relative_to(result.out_dir).as_posix())


def _envelope(kind: str, about: str, items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"format": f"{FORMAT}/{kind}", "version": VERSION, "about": about, "license": LICENSE_NOTE,
            "generated_by": "scripts/export_training_data.py", "items": items, **extra}


def origin_file() -> Path:
    """``data/training-origin.json``: the ids this install exported (never committed - data/ is ignored)."""
    from app.core.config import get_settings

    return Path(get_settings().DATA_DIR) / "training-origin.json"


def names_file() -> Path:
    """``data/private-names.json``: digests of the contact and device names for scripts/check_publish_safe.py."""
    return origin_file().with_name("private-names.json")


def read_origin(path: Path | None) -> set[str]:
    if path is None or not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(i) for i in data.get("ids") or []} if isinstance(data, dict) else set()


def _mark_origin(path: Path | None, ids: Iterable[str]) -> None:
    """Remember which training ids came from THIS install, so its own importer never loads them back as scrubbed
    copies (a title with a contact's name exported as "[name]" would otherwise come back as a second item)."""
    if path is None:
        return
    known = read_origin(path)
    merged = known | set(ids)
    if not merged or merged == known:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump({"about": "Training ids exported from this install (scripts/export_training_data.py). "
                                    "The startup importer skips them here; other installs load them.",
                           "ids": sorted(merged)}), encoding="utf-8", newline="\n")


async def export_training(out_dir: Path | None = None, *, include_corrections: bool = False,
                          session_factory: async_sessionmaker[AsyncSession] | None = None,
                          soak_cases_path: Path | None = None, scrubber: Scrubber | None = None,
                          include_soak_cases: bool = True, origin: Path | bool | None = True,
                          names_to: Path | None = None) -> ExportResult:
    """Write the training files (see the module docstring). Deterministic: the same database gives the same bytes;
    unchanged files are not rewritten. Reads only - the database is never written to. ``origin``: where the
    exported ids are remembered for this install's importer (True = data/training-origin.json, False/None = not).
    ``names_to``: where the digests of the contact and device names go (default with ``origin=True``:
    data/private-names.json), so the publish check finds a name that a later edit puts into training/."""
    out = (out_dir or training_dir()).resolve()
    result = ExportResult(out_dir=out)
    factory = session_factory or get_sessionmaker()
    async with factory() as db:
        await _read_only(db)
        try:
            import getpass
            import socket

            try:
                user = getpass.getuser()
            except (OSError, KeyError):
                user = ""
            host = socket.gethostname().split(".")[0]
            contacts, devices = await _contact_names(db), await _device_names(db)
            if scrubber is None:
                scrubber = Scrubber(names=contacts, username=user, hostname=host)
            ctx = _Ctx(scrubber, result, ContentFilter([*contacts, *devices], scrubber, username=user, hostname=host))
            knowledge_items = await _export_knowledge(db, ctx)
            lessons, corrections = await _export_lessons(db, ctx, include_corrections, soak_cases_path)
            rules = await _export_playbook(db, ctx)
            skills_index, skill_files = await _export_skills(db, ctx)
            result.excluded["task patterns (the user's own repeated requests)"] = int(
                (await db.execute(select(func.count()).select_from(TaskPattern))).scalar_one())
        finally:
            await _end_read_only(db)

    _write(out / "knowledge.json", _dump(_envelope(
        "knowledge",
        "Knowledge items (scam / manipulation / phishing / site-flow techniques) Elvin Ace learned and a person "
        "reviewed. Loaded at startup by app/services/training_data.py; the built-in seeds live in "
        "app/services/knowledge.py.", knowledge_items)), result)
    for name, kind, about, items in (
            ("lessons.json", "lessons", "Corrections of wrong answers made in the AI training runs "
             "(scripts/stress/ai_soak.py) - never the user's own. Loaded at startup as \"error\" memories (lessons).",
             lessons),
            ("playbook.json", "playbook", "What to do when a tool fails: rules the AI training runs concluded "
             "(app/services/playbook.py). \"$url\" = the failed call's argument \"url\", \"{{alt1.x}}\" = field x of "
             "the first step's result. Cause and instruction are for people: the app writes its own from the action.",
             rules)):
        if items:
            _write(out / name, _dump(_envelope(kind, about, items)), result)
        else:
            _remove(out / name, result)
    if include_corrections:
        _write(out / "corrections.json", _dump(_envelope(
            "lessons", "The user's own corrections of wrong answers (opt-in, personal data removed). Loaded at startup "
            "as \"error\" memories (lessons).", corrections)), result)
    else:
        _remove(out / "corrections.json", result)
    skills_dir = out / "skills"
    _write(out / "skills.json", _dump(_envelope(
        "skills", "Custom skills that passed the validation pipeline. Not loaded automatically: copy a file into "
        "skills/custom/ and use 'Verify & import' on the Skills page (virus scan, integrity checks, dry-run, "
        "approval).", skills_index)), result)
    for filename, body in sorted(skill_files.items()):
        _write(skills_dir / filename, body, result)
    if skills_dir.is_dir():
        for stale in sorted(skills_dir.glob("*.md")):
            if stale.name not in skill_files and _FILE_NAME.match(stale.name):
                _remove(stale, result)
    if include_soak_cases:
        soak = export_soak_cases(soak_cases_path)
        soak["cases"] = [c for c in soak["cases"] if ctx.keep("soak_cases.json", c, strict=False)]
        _write(out / "soak_cases.json", _dump(soak), result)
        for case in soak["cases"]:
            result.items.append({"file": "soak_cases.json", "id": case["id"], "notes": [],
                                 "label": f"[{case.get('category')}] {case['turns'][0]['prompts'][0][:90]}"})
    marker = origin_file() if origin is True else (origin or None)
    _mark_origin(marker, [i["id"] for i in [*knowledge_items, *lessons, *corrections, *rules]])
    digests = names_to or (names_file() if origin is True else None)
    if digests is not None:
        digests.parent.mkdir(parents=True, exist_ok=True)
        digests.write_text(ctx.filter.names.dump(), encoding="utf-8", newline="\n")
    return result


# =============================================================================================== import
def load_recipes(folder: Path | None = None) -> tuple[int, int]:
    """(valid, invalid) recipes in ``training/recipes``. Recipes are not copied into the database: the recipes
    service (``app/services/recipes.py``) reads, validates and caches them from the files whenever they are used;
    this only reports what it finds."""
    folder = folder or training_dir() / "recipes"
    if not folder.is_dir():
        return 0, 0
    try:
        from app.services import recipes as recipes_svc

        valid, errors = recipes_svc.load_dir(folder)
    except Exception:  # the recipes service is optional for the importer
        logger.warning("could not read the recipes in %s", folder.name, exc_info=True)
        return 0, 0
    return len(valid), len(errors)


def _load_items(path: Path, kind: str) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != f"{FORMAT}/{kind}":
        raise ValueError(f"{path.name}: not an {FORMAT}/{kind} file")
    if int(data.get("version") or 0) > VERSION:
        raise ValueError(f"{path.name}: version {data.get('version')} is newer than this app understands")
    items = data.get("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def stored_knowledge(item: dict[str, Any]) -> dict[str, Any] | None:
    """The row a training knowledge item becomes (validated like user input: the file comes from a repository).
    None when the item is invalid."""
    domain = str(item.get("domain") or "").strip().lower()
    title = " ".join(str(item.get("title") or "").split())
    description = str(item.get("description") or "").strip()
    prov = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
    origin = prov.get("origin")
    if (not knowledge.DOMAIN_RE.match(domain) or not 3 <= len(title) <= 200 or not 10 <= len(description) <= 4000
            or origin not in ORIGINS or domain in PERSONAL_DOMAINS):
        return None
    try:
        trust = max(0.0, min(1.0, float(prov.get("trust", 0.8))))
    except (TypeError, ValueError):
        return None
    sources = clean_source_urls(" ".join(str(s) for s in prov.get("sources") or [] if isinstance(s, str)))
    indicators, _rejected = knowledge.clean_indicators(item.get("indicators") if isinstance(
        item.get("indicators"), dict) else {})
    skill = item.get("skill")
    severity = item.get("severity") if item.get("severity") in knowledge.SEVERITIES else "medium"
    ref = " ".join(sources)
    while len(ref) > 500 and " " in ref:
        ref = ref.rsplit(" ", 1)[0]
    return {"domain": domain, "title": title, "description": description, "indicators": indicators,
            "severity": severity, "skill": skill if isinstance(skill, str) and _SKILL_NAME.match(skill) else None,
            "trust": round(trust, 3), "source_kind": "trusted_feed" if origin == "trusted_feed" else "builtin",
            "source_ref": ref[:500] or CURATED_REF, "status": "active"}


def _row_state(row: KnowledgeItem) -> dict[str, Any]:
    return {"domain": row.domain, "title": row.title, "description": row.description,
            "indicators": row.indicators or {}, "severity": row.severity, "skill": row.skill,
            "trust": round(float(row.trust or 0), 3), "source_kind": row.source_kind, "source_ref": row.source_ref,
            "status": row.status}


def _fp(state: dict[str, Any]) -> str:
    return _digest(_canonical(state))


@dataclass
class _Plan:
    tid: str
    state: dict[str, Any]
    row_id: int | None = None  # None = insert


async def _import_knowledge(factory: async_sessionmaker[AsyncSession], items: list[dict[str, Any]],
                            stats: dict[str, int], own: set[str]) -> bool:
    """Returns True when rows were written without an embedding (the caller may start the backfill). ``own``: ids
    this install exported itself - never loaded back."""
    if not items:
        return False
    wanted: dict[str, dict[str, Any]] = {}
    for item in items:
        state = stored_knowledge(item)
        tid = str(item.get("id") or "")
        if state is None or not tid:
            stats["knowledge_invalid"] += 1
            continue
        if tid in own:
            stats["knowledge_from_this_install"] += 1
            continue
        wanted.setdefault(tid, state)
    seeds = {(s["domain"], _norm_title(s["title"])) for s in knowledge.SEEDS}

    async def plan(db: AsyncSession) -> tuple[list[_Plan], dict[str, Any], dict[str, int]]:
        ledger = copy.deepcopy(await get_setting(db, LEDGER_KNOWLEDGE) or {})
        existing = {(d, _norm_title(t)) for d, t in (await db.execute(
            select(KnowledgeItem.domain, KnowledgeItem.title))).all()}
        todo: list[_Plan] = []
        seen = dict.fromkeys(("knowledge_kept_user_version", "knowledge_unchanged", "knowledge_already_known"), 0)
        for tid, state in sorted(wanted.items()):
            entry = ledger.get(tid)
            if entry:
                row = await db.get(KnowledgeItem, int(entry.get("row") or 0)) if entry.get("row") else None
                if row is None or _fp(_row_state(row)) != entry.get("fp"):
                    seen["knowledge_kept_user_version"] += 1  # deleted or edited by the user: theirs now
                elif _fp(state) != entry.get("fp"):
                    todo.append(_Plan(tid, state, row.id))
                else:
                    seen["knowledge_unchanged"] += 1
                continue
            key = (state["domain"], _norm_title(state["title"]))
            if key in seeds or key in existing:
                seen["knowledge_already_known"] += 1  # the user's own item or a built-in seed wins
                continue
            todo.append(_Plan(tid, state))
        return todo, ledger, seen

    def count(seen: dict[str, int]) -> None:
        for key, n in seen.items():
            stats[key] += n

    async with factory() as db:
        todo, _, seen = await plan(db)
    if not todo:
        count(seen)
        return False
    texts = [f"{p.state['title']}. {p.state['description']}\n{', '.join(p.state['indicators'].get('phrases') or [])}"
             for p in todo]
    vecs = await knowledge.bounded(vectors.embed_documents(texts, [p.state["domain"] for p in todo]), 10.0,
                                   "training knowledge embeddings") or [None] * len(todo)
    vec_of = {p.tid: v for p, v in zip(todo, vecs, strict=True)}
    missing_vectors = False
    async with factory() as db:
        await serialize_inserts(db, KnowledgeItem)  # PostgreSQL: one importer at a time (several app processes)
        todo, ledger, seen = await plan(db)  # again, inside the lock: another process may have imported meanwhile
        count(seen)
        total = int((await db.execute(select(func.count()).select_from(KnowledgeItem))).scalar_one())
        for p in todo:
            vec = vec_of.get(p.tid)
            missing_vectors = missing_vectors or vec is None
            if p.row_id is None:
                if total >= LIMITS["knowledge_items"]:
                    stats["knowledge_limit"] += 1
                    continue
                row = KnowledgeItem(**p.state, embedding=vec)
                db.add(row)
                await db.flush()
                total += 1
                stats["knowledge_added"] += 1
            else:
                row = await db.get(KnowledgeItem, p.row_id)
                if row is None:
                    continue
                for k, v in p.state.items():
                    setattr(row, k, v)
                row.embedding = vec
                stats["knowledge_updated"] += 1
            ledger[p.tid] = {"row": row.id, "fp": _fp(p.state)}
        await set_setting(db, LEDGER_KNOWLEDGE, ledger)
        await db.commit()
    return missing_vectors


def stored_lesson(item: dict[str, Any]) -> dict[str, Any] | None:
    question = " ".join(str(item.get("question") or "").split())[:400]
    reply = " ".join(str(item.get("wrong_reply") or "").split())[:800]
    correction = " ".join(str(item.get("correction") or "").split())[:1200]
    kind = item.get("kind")
    if kind not in (CORRECTION_WHERE, TRAINING_ORIGIN) or len(correction) < 3:
        return None
    meta = {"where": CORRECTION_WHERE, "question": question, "reply": reply, "correction": correction}
    if kind == TRAINING_ORIGIN:
        meta["origin"] = TRAINING_ORIGIN  # stays training data in this install too
    return {"content": lesson_content(question, reply, correction)[:4000], "meta": meta}


async def _import_playbook(factory: async_sessionmaker[AsyncSession], items: list[dict[str, Any]],
                           stats: dict[str, int]) -> None:
    """Rules from ``playbook.json``: only their action is taken (validated), cause and instruction are written anew by
    the app. A rule this install has already (also one the user switched off) is left as it is."""
    from app.models.playbook_models import PlaybookRule
    from app.services import playbook

    wanted: dict[str, dict[str, Any]] = {}
    for item in items:
        rule = playbook.imported_rule(item)
        if rule is None:
            stats["rules_invalid"] += 1
        else:
            wanted.setdefault(rule["key"], rule)
    if not wanted:
        return
    async with factory() as db:
        await serialize_inserts(db, PlaybookRule)
        have = set((await db.execute(select(PlaybookRule.key).where(PlaybookRule.key.in_(wanted)))).scalars())
        stats["rules_unchanged"] += len(have)
        for key, rule in sorted(wanted.items()):
            if key not in have:
                db.add(PlaybookRule(**rule))
                stats["rules_added"] += 1
        await db.commit()


async def _import_lessons(factory: async_sessionmaker[AsyncSession], items: list[dict[str, Any]],
                          stats: dict[str, int], own: set[str]) -> None:
    wanted = {}
    for item in items:
        state = stored_lesson(item)
        tid = str(item.get("id") or "")
        if state is None or not tid:
            stats["lessons_invalid"] += 1
            continue
        if tid in own:  # this install's own corrections: it has them already (unscrubbed)
            stats["lessons_from_this_install"] += 1
            continue
        wanted.setdefault(tid, state)
    if not wanted:
        return
    async with factory() as db:
        ledger = await get_setting(db, LEDGER_LESSONS) or {}
    todo = [tid for tid in sorted(wanted) if tid not in ledger]
    stats["lessons_unchanged"] += len(wanted) - len(todo)
    if not todo:
        return
    vecs = await vectors.embed_documents_bounded([wanted[t]["content"] for t in todo],
                                                 titles=[MEMORY_KINDS["error"]] * len(todo), timeout=10.0)
    async with factory() as db:
        await serialize_inserts(db, Memory)
        ledger = copy.deepcopy(await get_setting(db, LEDGER_LESSONS) or {})
        for tid, vec in zip(todo, vecs, strict=True):
            if tid in ledger:
                continue
            try:
                await enforce_count(db, Memory, "memories_total", what="memories")
            except LimitExceeded:
                stats["lessons_limit"] += 1
                break
            state = wanted[tid]
            mem = Memory(kind="error", content=state["content"], meta={**state["meta"], "training_id": tid},
                         importance=0.85, confidence=0.9, source="import", embedding=vec)
            db.add(mem)
            await db.flush()
            ledger[tid] = {"row": mem.id}
            stats["lessons_added"] += 1
        await set_setting(db, LEDGER_LESSONS, ledger)
        await db.commit()


async def import_training(folder: Path | None = None, *,
                          session_factory: async_sessionmaker[AsyncSession] | None = None,
                          origin: Path | bool | None = True) -> dict[str, int]:
    """Load ``knowledge.json``, ``lessons.json``, ``corrections.json`` and ``playbook.json`` from ``folder`` (default:
    training/). Idempotent; see the module docstring for what is (never) overwritten. Items this install exported
    itself (``origin``, default data/training-origin.json) are skipped. Returns counters."""
    folder = folder or training_dir()
    stats: dict[str, int] = dict.fromkeys((
        "knowledge_added", "knowledge_updated", "knowledge_unchanged", "knowledge_already_known",
        "knowledge_kept_user_version", "knowledge_from_this_install", "knowledge_invalid", "knowledge_limit",
        "lessons_added", "lessons_unchanged", "lessons_from_this_install", "lessons_invalid", "lessons_limit",
        "rules_added", "rules_unchanged", "rules_invalid",
        "recipes", "recipes_invalid"), 0)
    if not folder.is_dir():
        return stats
    factory = session_factory or get_sessionmaker()
    own = read_origin(origin_file() if origin is True else (origin or None))
    missing_vectors = await _import_knowledge(factory, _load_items(folder / "knowledge.json", "knowledge"), stats,
                                              own)
    lessons = [i for name in ("lessons.json", "corrections.json") for i in _load_items(folder / name, "lessons")]
    await _import_lessons(factory, lessons, stats, own)
    await _import_playbook(factory, _load_items(folder / "playbook.json", "playbook"), stats)
    stats["recipes"], stats["recipes_invalid"] = load_recipes(folder / "recipes")
    if missing_vectors and session_factory is None:
        from app.services.bg import spawn

        spawn(knowledge.backfill_embeddings(), "knowledge-embed-backfill")
    return stats


@on_startup
async def _import_on_startup(settings: Any) -> None:
    if not env("TRAINING_IMPORT", True, bool):
        return
    try:
        stats = await import_training()
    except Exception:
        logger.exception("loading training/ failed")
        return
    added = stats["knowledge_added"] + stats["knowledge_updated"] + stats["lessons_added"] + stats.get("rules_added", 0)
    if added:
        from app.services.activity import log_activity
        from app.services.realtime import sync

        await sync(None, "knowledge", "bulk", None, {"training": stats})
        await log_activity(f"Training data loaded: {stats['knowledge_added']} knowledge item(s) added, "
                           f"{stats['knowledge_updated']} updated, {stats['lessons_added']} lesson(s), "
                           f"{stats.get('rules_added', 0)} failure rule(s)",
                           source="knowledge")
