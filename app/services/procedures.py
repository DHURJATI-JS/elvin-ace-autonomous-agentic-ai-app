"""Learned procedures (teach mode): when ``device.operate`` cannot find something, the user shows the steps once in a
"Show me the steps" chat card; they are saved (encrypted) for that app and goal and used automatically next time.

A step is one plain line the user typed. :func:`parse_step` turns it into one of the loop's actions - never into
code: ``click <text>``, ``press <keys>`` (checked like recipe keys: no command runners, lock or delete keys),
``type <text>`` (``type the message`` = the approved text), ``wait [seconds]``, ``focus``/``open`` the app. Anything
else is reported as not understood (nothing is guessed).
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.config import env
from app.db.session import get_sessionmaker
from app.models.procedures_models import LearnedProcedure

__all__ = ["MATCH_SCORE", "MAX_STEPS", "find_for", "goal_score", "parse_step", "procedure_dict", "request_steps",
           "save_steps", "validate_steps"]

#: Limits of one learned procedure (editable in .env).
MAX_STEPS = max(1, min(100, int(env("PROCEDURE_MAX_STEPS", 20, int))))
MAX_STEP_CHARS = 300
MAX_NOTE_CHARS = 1000
#: How alike two goals must be (normalised text) for a saved procedure to be used for a new request.
MATCH_SCORE = max(0.5, min(1.0, float(env("PROCEDURE_MATCH_SCORE", 0.72, float))))
_KEY_SPLIT = re.compile(r"\s*\+\s*|\s+(?=\w)")
_MESSAGE_WORDS = re.compile(r"^(?:the|my|this|your)?\s*(?:message|text|prompt|request|answer|input)(?:\s+text)?$|"
                            r"^\{\{?\s*(?:text|message)\s*\}?\}$", re.I)
_QUOTES = "\"'“”‘’`"


def _norm(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def app_key_of(app: Any) -> str:
    from app.services import devices as svc

    return svc.app_key(" ".join(str(app or "").split()))[:80]


def goal_score(a: Any, b: Any) -> float:
    """0..1: how alike two goals are (sequence ratio, or word overlap when that is higher)."""
    x, y = _norm(a), _norm(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    ratio = difflib.SequenceMatcher(None, x, y).ratio()
    wx, wy = set(x.split()), set(y.split())
    overlap = len(wx & wy) / max(1, len(wx | wy))
    return max(ratio, overlap)


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] in _QUOTES and text[-1] in _QUOTES:
        return text[1:-1].strip()
    return text


def parse_step(line: Any) -> tuple[str, Any]:
    """One taught line -> ``(kind, value)``: ("click", "Ask Claude"), ("keys", ["ctrl", "shift", "p"]),
    ("type_message", None), ("type", "Claude Code: Focus Input"), ("wait", 1.5), ("focus", None) or
    ("unknown", why)."""
    from app.services import devices as svc

    text = " ".join(str(line or "").split()).strip().rstrip(".")
    low = text.lower()
    if not text:
        return "unknown", "empty step"
    m = re.match(r"^(?:then\s+)?(?:wait|pause)(?:\s+(?:for\s+)?(\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)?)?$", low)
    if m:
        return "wait", min(10.0, float(m.group(1) or 1.0))
    m = re.match(r"^(?:then\s+)?(?:press|hit|use|push)\s+(?:the\s+)?(.+?)(?:\s+keys?)?$", text, re.I)
    if m:
        raw = _unquote(m.group(1)).lower().replace("control", "ctrl")
        keys = [k for k in _KEY_SPLIT.split(raw) if k and k not in ("and", "then")]
        problem = svc.recipe_key_problem(keys) if keys else "no keys"
        if problem:
            return "unknown", f"cannot press {raw!r}: {problem}"
        return "keys", [k.lower() for k in keys][:4]
    m = re.match(r"^(?:then\s+)?(?:type|enter|write|paste|put)\s+(?:in\s+)?(.+?)(?:\s+(?:in|into|there)\b.*)?$",
                 text, re.I)
    if m:
        value = _unquote(m.group(1))
        if _MESSAGE_WORDS.match(value):
            return "type_message", None
        if svc.SHELL_DANGER_RE.search(value) or svc.control_chars(value):
            return "unknown", "that text looks like a shell command or holds control keys"
        return "type", value[:200]
    m = re.match(r"^(?:then\s+)?(?:double[- ]?click|right[- ]?click|click|tap|select|choose|pick)\s+(?:on\s+)?"
                 r"(?:the\s+)?(.+?)(?:\s+(?:button|box|field|tab|icon|link|menu|item|option|input))?$", text, re.I)
    if m:
        return "click", _unquote(m.group(1))[:120]
    if re.match(r"^(?:then\s+)?(?:open|focus|switch\s+to|bring\s+up|activate|start|launch)\b", low):
        return "focus", None
    return "unknown", f"I don't understand “{text[:80]}” - start a step with click, press, type or wait"


def validate_steps(steps: Any) -> tuple[list[str], list[str]]:
    """Clean step lines (1..MAX_STEPS, each 1..MAX_STEP_CHARS) -> (steps, problems)."""
    if not isinstance(steps, list):
        return [], ["steps must be a list of lines"]
    clean = [" ".join(str(s or "").split())[:MAX_STEP_CHARS] for s in steps]
    clean = [s for s in clean if s]
    problems = []
    if not clean:
        problems.append("add at least one step")
    if len(clean) > MAX_STEPS:
        problems.append(f"at most {MAX_STEPS} steps")
    for i, line in enumerate(clean[:MAX_STEPS], 1):
        kind, why = parse_step(line)
        if kind == "unknown":
            problems.append(f"step {i}: {why}")
    return clean[:MAX_STEPS], problems


def procedure_dict(row: LearnedProcedure) -> dict[str, Any]:
    request = dict(row.request or {})
    return {"id": row.id, "app": row.app_key, "app_label": row.app_label or row.app_key, "goal": row.goal or "",
            "steps": list(row.steps or []), "note": row.note or "", "status": row.status,
            "device_id": row.device_id, "chat_id": row.chat_id, "uses": int(row.uses or 0),
            "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
            "created_at": row.created_at.isoformat() if getattr(row, "created_at", None) else None,
            "updated_at": row.updated_at.isoformat() if getattr(row, "updated_at", None) else None,
            "request": {k: request.get(k) for k in ("why", "saw", "submit", "has_text", "target") if k in request}}


async def find_for(app: Any, goal: Any) -> LearnedProcedure | None:
    """The saved procedure for this app whose goal is most alike (>= :data:`MATCH_SCORE`). Goals are encrypted:
    compared here, not in SQL."""
    key = app_key_of(app)
    if not key:
        return None
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(LearnedProcedure).where(LearnedProcedure.app_key == key,
                                                                LearnedProcedure.status == "saved")
                                 .order_by(LearnedProcedure.id.desc()).limit(200))).scalars().all()
    best, score = None, 0.0
    for row in rows:
        s = goal_score(row.goal, goal)
        if s > score and row.steps:
            best, score = row, s
    return best if score >= MATCH_SCORE else None


async def mark_used(procedure_id: int) -> None:
    async with get_sessionmaker()() as db:
        row = await db.get(LearnedProcedure, procedure_id)
        if row is not None:
            row.uses = int(row.uses or 0) + 1
            row.last_used_at = datetime.now(UTC)
            await db.commit()


async def request_steps(*, app: str, app_label: str, goal: str, device_id: int | None, chat_id: int | None,
                        request: dict[str, Any], user_id: int | None = None) -> LearnedProcedure:
    """Elvin got stuck: a "requested" row the chat card fills in (the run's text is kept to run it after approval)."""
    from app.services.realtime import sync

    async with get_sessionmaker()() as db:
        row = LearnedProcedure(app_key=app_key_of(app), status="requested", app_label=app_label[:80],
                               goal=goal[:500], steps=[], request=request, device_id=device_id, chat_id=chat_id)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        data = procedure_dict(row)
    await sync(user_id, "learned_procedure", "create", row.id, data)
    return row


async def save_steps(db: Any, row: LearnedProcedure, *, steps: list[str], app: str | None = None,
                     goal: str | None = None, note: str | None = None) -> LearnedProcedure:
    """Store the user's steps (validated) on ``row`` and mark it saved. Raises ValueError with the problems."""
    clean, problems = validate_steps(steps)
    if problems:
        raise ValueError("; ".join(problems))
    if app is not None and " ".join(app.split()):
        row.app_label = " ".join(app.split())[:80]
        row.app_key = app_key_of(app)
    if goal is not None and " ".join(goal.split()):
        row.goal = " ".join(goal.split())[:500]
    if note is not None:
        row.note = " ".join(note.split())[:MAX_NOTE_CHARS] or None
    row.steps = clean
    row.status = "saved"
    await db.commit()
    await db.refresh(row)
    return row
