"""``activity.search``: what Elvin did, read from the records the app already keeps of its own actions. Read-only.

Sources (nothing is written, nothing is inferred):

* the block list with who decided each block, why and the quotes behind it (app/services/people.py),
* the audit log: files, mail and messages sent, devices, repairs of its own connections, skills, memories...,
* approvals with the user's decision, scheduled actions with their outcome,
* mail the guard put into spam, quarantine or the blocked folder, with its reasons,
* the steps that changed something in chats.

Every record says who decided: ``automatic`` (nobody was asked), ``you approved it``, ``you declined it``, ``you did it
yourself``, ``you asked for it in a chat``. The result also lists the words of the question that appear in no record at
all (``not_found``), so an answer can say "there is no record of that" instead of guessing. How to talk about it and
how to undo things is written in the skill (skills/builtin/activity-recall.md), not here.

The result is private data: the planner asks before anything taken from it leaves the app (tools.FLOWS).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any

import regex
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Message
from app.models.productivity import AuditLog, EmailMessage
from app.models.scheduled_models import ScheduledTask
from app.services.approvals import told
from app.skills.tools import EGRESS, FLOWS, PRIVATE, PUBLIC, READ, REPORTS, Flow, ToolContext, flow, tool

logger = logging.getLogger(__name__)

__all__ = ["KINDS", "search_activity"]

KINDS = ("block", "mail", "message", "file", "device", "schedule", "repair", "skill", "memory", "code", "other")
AUTOMATIC, APPROVED, DECLINED, YOURSELF = "automatic", "you approved it", "you declined it", "you did it yourself"
IN_CHAT = "you asked for it in a chat"
#: Page that shows (and can undo) a kind of record.
PAGES = {"block": "/mail#blocks", "mail": "/mail", "message": "/browser", "file": "/files", "device": "/devices",
         "schedule": "/scheduled", "repair": "/system", "skill": "/skills", "memory": "/memory", "code": "/code"}
DAYS = env("ACTIVITY_SEARCH_DAYS", 90, int)  # how far back it looks when no time is given
MAX_ROWS = 2000  # per source, newest first
_KIND_OF = {"guard": "block", "mail": "mail", "email": "mail", "social": "message", "files": "file", "file": "file",
            "media": "file", "integrity": "file", "device": "device", "client": "device", "extension": "device",
            "self_heal": "repair", "skill": "skill", "skills": "skill", "memory": "memory", "code": "code",
            "github": "code", "schedule": "schedule", "scheduled": "schedule", "system": "repair"}
_NOT_ACTIONS = ("login", "auth.", "api_key.", "session.")  # sign-ins and keys are not things Elvin did
_STOP = frozenset((
    "a", "about", "after", "all", "an", "and", "any", "anyone", "anything", "are", "asking", "at", "automatically",
    "been", "before", "by", "can", "could", "did", "do", "does", "doing", "done", "elvin", "ever", "everything",
    "for", "from", "had", "has", "have", "he", "her", "him", "his", "how", "i", "in", "is", "it", "its", "last", "me",
    "my", "night", "of", "on", "or", "our", "own", "person", "please", "recently", "she", "someone", "something",
    "tell", "than", "that", "the", "their", "them", "then", "there", "these", "they", "thing", "things", "this",
    "those", "today", "to", "us", "was", "we", "week", "were", "what", "when", "where", "which", "who", "whom", "why",
    "will", "with", "without", "yesterday", "you", "your", "yourself", "ai",
))
_SAME = {"sent": "send", "ran": "run", "wrote": "write", "written": "write", "made": "make", "hid": "hide",
         "hidden": "hide", "e-mail": "mail", "email": "mail", "emails": "mail"}
_TOKEN = regex.compile(r"[\p{L}\p{N}][\p{L}\p{N}_.@+'’-]*")


@dataclass
class Event:
    at: datetime
    kind: str
    what: str
    decided: str
    why: str = ""
    extra: str = ""  # more words to find it by (never shown)

    def words(self) -> set[str]:
        return {w for w in _words(f"{self.kind} {self.what} {self.why} {self.extra}", keep_stop=True)}

    def public(self, zone: tzinfo) -> dict[str, Any]:
        out = {"when": self.at.astimezone(zone).strftime("%Y-%m-%d %H:%M"), "what": self.what[:220],
               "decided": self.decided, "why": self.why[:220], "kind": self.kind, "page": PAGES.get(self.kind)}
        return {k: v for k, v in out.items() if v}


def _utc(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def _stem(word: str) -> str:
    word = _SAME.get(word, word)
    for ending in ("ing", "ed", "es", "s", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    return word


def _words(text: str, *, keep_stop: bool = False) -> list[str]:
    """Comparable words of a text, parts of addresses and file names included ("report.docx" -> report.docx, report)."""
    out: list[str] = []
    for raw in _TOKEN.findall((text or "").lower()):
        token = regex.sub(r"['’]s$", "", raw.strip(".-_'’"))
        for part in [token, *(p for p in regex.split(r"[@._+-]", token) if len(p) >= 3 and p != token)]:
            if len(part) >= 2 and (keep_stop or part not in _STOP) and (s := _stem(part)) not in out:
                out.append(s)
    return out


def _moment(text: str | None, zone: tzinfo, *, end: bool) -> datetime | None:
    """A time given by the model or found in a question: ISO 8601, "today", "yesterday", "last night", "12h", "7d"."""
    value = (text or "").strip().lower()
    if not value:
        return None
    now = datetime.now(zone)
    day = datetime.combine(now.date(), time.min, zone)
    spans = {"today": (day, now), "yesterday": (day - timedelta(days=1), day),
             "last night": (day - timedelta(hours=6), day + timedelta(hours=8)),
             "this week": (day - timedelta(days=7), now), "last week": (day - timedelta(days=14), now)}
    if value in spans:
        return spans[value][1 if end else 0]
    if m := regex.fullmatch(r"(\d{1,4})\s*([hd])", value):
        return now - timedelta(**{"hours" if m.group(2) == "h" else "days": int(m.group(1))})
    try:
        parsed = datetime.fromisoformat(value.replace("z", "+00:00"))
    except ValueError:
        return None
    if len(value) <= 10 and end:
        parsed += timedelta(days=1)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def _kind(action: str) -> str:
    return _KIND_OF.get(action.removeprefix("tool:").split(".", 1)[0], "other")


def _plain(value: Any, limit: int = 200) -> str:
    text = regex.sub(r"[*_`>#]+", "", str(value or ""))
    return " ".join(text.split())[:limit]


# --------------------------------------------------------------------------- the sources
async def _blocks(db: AsyncSession, words: list[str]) -> list[Event]:
    from app.services import people

    items, _more = await people.list_blocks(db, limit=500)
    known = {i["id"]: "" for i in items}
    for word in words[:4]:  # a contact's name finds the blocks of their addresses and numbers
        for hit in await people.find_blocks(db, word):
            known[hit["id"]] = f"{known.get(hit['id'], '')} {word}"
            items += [hit] if hit["id"] not in {i["id"] for i in items} else []
    decided = {"auto": AUTOMATIC, "ai": APPROVED, "user": YOURSELF}
    out = []
    for i in items:
        quotes = "; ".join(str(q.get("quote") or q.get("text") or "") for q in i["evidence"][:2] if isinstance(q, dict))
        sites = ", ".join(f"{p}: {s.get('status')}" for p, s in i["sites"].items())
        out.append(Event(datetime.fromisoformat(i["created_at"]) if i["created_at"] else datetime.now(UTC), "block",
                         f"blocked {i['display']} ({i['kind']})" + (f"; on the site itself - {sites}" if sites else ""),
                         IN_CHAT if i["added_by"] == "user" and i.get("source") == "chat" else
                         decided.get(i["added_by"], YOURSELF),
                         _plain("; ".join(p for p in (i["reason"], quotes and f"they wrote: {quotes}") if p), 300),
                         f"{i['identity']} {known[i['id']]} {quotes}"))
    return out


async def _audit(db: AsyncSession, since: datetime) -> list[Event]:
    rows = (await db.execute(select(AuditLog).where(AuditLog.created_at >= since)
                             .order_by(AuditLog.id.desc()).limit(MAX_ROWS))).scalars()
    out = []
    for r in rows:
        if r.action.startswith(_NOT_ACTIONS) or r.action == "guard.block":  # the block list has it, with the reason
            continue
        detail = {k: v for k, v in (r.detail or {}).items() if v not in (None, "", [], {})}
        approved = bool(detail.pop("approval_id", None))
        by = AUTOMATIC if r.actor in ("ai", "elvin", "system") else YOURSELF
        if r.actor.startswith("device"):
            by = f"from {r.actor}"
        name = regex.sub(r"[._]+", " ", r.action)
        out.append(Event(_utc(r.created_at) or since, _kind(r.action), f"{name}: {r.target}" if r.target else name,
                         APPROVED if approved else by, _plain("; ".join(f"{k} {v}" for k, v in detail.items()))))
    return out


async def _approvals(db: AsyncSession, since: datetime) -> list[Event]:
    rows = (await db.execute(select(Approval).where(Approval.created_at >= since)
                             .order_by(Approval.id.desc()).limit(MAX_ROWS))).scalars()
    state = {"executed": ("done", APPROVED), "approved": ("approved, not finished", APPROVED),
             "failed": ("it was tried and failed", APPROVED), "declined": ("not done", DECLINED),
             "expired": ("not done", "you did not answer in time"),
             "pending": ("not done yet", "waits for your approval")}
    out = []
    for a in rows:
        done, decided = state.get(a.status, (a.status, ""))
        error = (a.result or {}).get("error") if isinstance(a.result, dict) else None
        what, why = f"{_plain(a.title)} - {done}", _plain(error or a.summary)
        things = [str(i.get("label") or "") for i in ((a.preview or {}).get("pick") or {}).get("items") or []
                  if i.get("on")]
        if things:  # a request to delete: which things, and whether they can be restored (app/skills/delete_tools.py)
            said = regex.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", told(a)) if a.status == "executed" else ""
            what, why = (_plain(said, 220), "") if said else (
                f"{what}: {_plain(', '.join(f'“{t}”' for t in things[:5]), 160)}", _plain(error))
        out.append(Event(_utc(a.decided_at or a.created_at) or since, _kind(a.kind), what, decided, why,
                         f"{a.kind} {a.skill or ''} {' '.join(things[:20])} deleted"
                         if things else f"{a.kind} {a.skill or ''}"))
    return out


async def _scheduled(db: AsyncSession, since: datetime) -> list[Event]:
    rows = (await db.execute(select(ScheduledTask).where(ScheduledTask.run_at >= since)
                             .order_by(ScheduledTask.run_at.desc()).limit(MAX_ROWS))).scalars()
    out = []
    for t in rows:
        steps = [_plain(s.get("summary") or s.get("message") or s.get("label"), 120)
                 for s in (t.result or {}).get("steps") or [] if isinstance(s, dict)]
        out.append(Event(_utc(t.finished_at or t.run_at) or since, "schedule",
                         f"scheduled action “{_plain(t.title, 120)}”" + (f" on {t.device}" if t.device else "")
                         + f": {t.status}", "you approved it when it was scheduled" if t.approval_id else
                         "you scheduled it", _plain(t.error) or "; ".join(s for s in steps if s)[:220],
                         " ".join(str(s.get("tool") or "") for s in t.steps or [] if isinstance(s, dict))))
    return out


async def _sorted_mail(db: AsyncSession, since: datetime) -> list[Event]:
    rows = (await db.execute(select(EmailMessage).where(
        EmailMessage.folder.in_(("quarantine", "spam", "blocked")), EmailMessage.updated_at >= since)
        .order_by(EmailMessage.id.desc()).limit(500))).scalars()
    return [Event(_utc(m.updated_at) or since, "mail", f"moved the mail “{_plain(m.subject, 100)}” from "
                  f"{_plain(m.from_addr, 80)} to the {m.folder} folder", AUTOMATIC,
                  _plain(f"{m.classification}: {'; '.join(m.reasons or [])}" if m.reasons else m.classification))
            for m in rows]


async def _chat_steps(db: AsyncSession, since: datetime) -> list[Event]:
    """Steps that changed something, from the newest replies (what the user asked for in a chat)."""
    rows = (await db.execute(select(Message).where(Message.role == "assistant", Message.created_at >= since)
                             .order_by(Message.id.desc()).limit(400))).scalars()
    out = []
    for m in rows:
        plan = (m.meta or {}).get("plan") or {}
        for s in plan.get("steps") or []:
            if not isinstance(s, dict) or s.get("status") != "ok" or s.get("approval_id"):
                continue  # approved steps are among the approvals
            name = str(s.get("tool") or "")
            moves = flow(name)
            if moves.effect == READ or (moves.effect == EGRESS and moves.source == PUBLIC):
                continue
            kind = "skill" if name.startswith("skill:") else _kind(name)
            out.append(Event(_utc(m.created_at) or since, kind, _plain(s.get("label") or name).rstrip("…"), IN_CHAT,
                             _plain(s.get("why")), f"{name} {plan.get('skill') or ''}"))
    return out


async def search_activity(query: str = "", *, actor: str = "any", kind: str = "", since: str = "", until: str = "",
                          limit: int = 12) -> dict[str, Any]:
    from app.services.reminders import user_zone

    zone = await user_zone()
    named = next((w for w in ("last night", "yesterday", "today", "this week", "last week")
                  if regex.search(rf"\b{w}\b", query.lower())), "")
    start = _moment(since or named, zone, end=False) or datetime.now(zone) - timedelta(days=max(1, DAYS))
    stop = _moment(until or ("" if since else named), zone, end=True) or datetime.now(zone) + timedelta(minutes=1)
    wanted = _words(query)
    events: list[Event] = []
    unread: list[str] = []
    for source in (_blocks, _audit, _approvals, _scheduled, _sorted_mail, _chat_steps):
        try:
            async with get_sessionmaker()() as db:
                events += await (source(db, wanted) if source is _blocks else source(db, start.astimezone(UTC)))
        except Exception:
            logger.exception("activity source %s could not be read", source.__name__)
            unread.append(source.__name__.strip("_").replace("_", " "))
    events = [e for e in events if start <= e.at <= stop and (not kind or e.kind == kind)]
    if actor == "ai":
        events = [e for e in events if e.decided == AUTOMATIC]
    elif actor == "user":
        events = [e for e in events if e.decided != AUTOMATIC]
    having = [(e, e.words()) for e in events]
    rare = {w: 1.0 / (1 + sum(1 for _, ws in having if w in ws)) for w in wanted}
    missing = [w for w in wanted if not any(w in ws for _, ws in having)]
    hits = [(sum(rare[w] for w in wanted if w in ws), e) for e, ws in having]
    if any(score > 0 for score, _ in hits):  # something matches: only records that share a word with the question
        hits = [h for h in hits if h[0] > 0]
    hits.sort(key=lambda h: (h[0], h[1].at), reverse=True)
    shown = [e for _, e in hits[:limit]]
    original = {_stem(p): p for p in _TOKEN.findall(query.lower())}
    out = {"ok": True, "count": len(hits), "looked_back_to": start.strftime("%Y-%m-%d %H:%M"),
           "not_found": [original.get(w, w) for w in missing], "items": [e.public(zone) for e in shown],
           "more": len(hits) > len(shown)}
    if unread:
        out["could_not_read"] = unread
    return out


@tool("activity.search", "What Elvin itself did, from its own records: blocked people, mail moved, messages, files, "
      "scheduled runs, repairs, approvals and their decisions - when, why, and whether it was automatic or approved. "
      "Only for a question about the past: everything is recorded by itself.", category="activity", params={
          "type": "object", "additionalProperties": False, "properties": {
              "query": {"type": "string", "maxLength": 2000,
                        "description": "A person, file or device, or the whole question; unmatched words are listed"},
              "actor": {"enum": ["any", "ai", "user"], "default": "any",
                        "description": "ai: only what was automatic, without asking anybody"},
              "kind": {"enum": list(KINDS)},
              "since": {"type": "string", "maxLength": 40,
                        "description": "ISO time, today, yesterday, last night, 12h or 7d (default: 90 days)"},
              "until": {"type": "string", "maxLength": 40},
              "limit": {"type": "integer", "minimum": 1, "maximum": 30}}})
async def activity_search(ctx: ToolContext, query: str = "", actor: str = "any", kind: str = "", since: str = "",
                          until: str = "", limit: int = 12) -> dict[str, Any]:
    return await search_activity(query, actor=actor, kind=kind, since=since, until=until, limit=limit)


FLOWS.setdefault("activity.search", Flow(PRIVATE, READ))
REPORTS.add("activity.search")
