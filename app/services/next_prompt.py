"""The prompt the user will most likely send next, shown grey in the empty chat box ("ahead of time", like Claude
Code): Tab or → takes it.

A closing offer in the reply gives the suggestion directly (chat_service.suggest_follow_up). Otherwise the chat page
asks for one when a reply finishes (app/routers/next_prompt.py) and the fast model predicts it from the last turns.
Only the open chat asks, so replies nobody is looking at (the training run, background jobs) cost nothing. The answer
is kept in ``meta.suggestion``. No prediction while the PC is busy (resource governor) or the reply waits for an
approval or a question of its own."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import regex as re
from sqlalchemy import select

from app.core.config import env
from app.db.session import get_sessionmaker

logger = logging.getLogger(__name__)

__all__ = ["clean_prediction", "predict"]

ENABLED = env("NEXT_PROMPT_ENABLED", True, bool)
TIMEOUT_S = env("NEXT_PROMPT_TIMEOUT_S", 8, int)
TURNS = 6
TURN_CHARS = 700
MAX_CHARS = 110
_SYSTEM = (
    "Predict the next message the user will type in this chat. Reply with exactly that message and nothing else: one "
    f"line, at most {MAX_CHARS} characters, in the user's language and tone, written by the user (not by the "
    "assistant). Make it specific to this conversation: the next step of their task, a natural follow-up question, or "
    "their likely answer to the assistant's question. Never invent facts, names or numbers. If nothing is likely, "
    "reply NONE.")
#: a prediction that sounds like the assistant, or has blanks to fill in, is no use
_ASSISTANT_VOICE = re.compile(r"^(?:i can|i could|i'?ll|i will|would you|do you want|shall i|here (?:is|are)|sure|"
                              r"of course|certainly|let me)\b|\[[^\]]*\]|<[^>]*>|\bXXX?\b", re.I)


def clean_prediction(text: str | None, last_user: str = "") -> str | None:
    """The model's line if it is usable as the user's next message, else None."""
    line = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
    line = re.sub(r"^(?:user|next message|you)\s*:\s*", "", line, flags=re.I).strip(" \"'“”‘’*`")
    if not line or line.upper().rstrip(".") == "NONE" or len(line) < 4 or _ASSISTANT_VOICE.search(line):
        return None
    if len(line) > MAX_CHARS:
        cut = line[:MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:-")
        line = cut if len(cut) >= 20 else ""
    def norm(value: str) -> str:
        return " ".join(re.findall(r"\w+", value.lower()))
    return None if not line or norm(line) == norm(last_user) else line


def _busy() -> bool:
    from app.services.resource_governor import get_governor

    return str(get_governor().public().get("level") or "normal") != "normal"


async def predict(chat_id: int, message_id: int) -> str | None:
    """The suggestion for the chat's latest reply (cached on it), or None."""
    from app.models.chat import Message

    if not ENABLED:
        return None
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Message).where(Message.chat_id == chat_id).order_by(Message.id.desc())
                                 .limit(TURNS))).scalars().all()
        rows = [m for m in rows if m.role in ("user", "assistant")]
        if not rows or rows[0].id != message_id or rows[0].role != "assistant" or rows[0].status != "done":
            return None
        reply = rows[0]
        meta = dict(reply.meta or {})
        if meta.get("suggestion"):
            return str(meta["suggestion"])
        pending = any(isinstance(c, dict) and c.get("type") != "skill_suggestion"
                      and str(c.get("status") or "pending") == "pending" for c in meta.get("cards") or [])
        if meta.get("next_prompt") is False or pending or (meta.get("question") or {}).get("status") == "open":
            return None
        turns = [(m.role, " ".join((m.content or "").split())[:TURN_CHARS]) for m in reversed(rows)]
        last_user = next((text for role, text in reversed(turns) if role == "user"), "")
    if _busy():
        return None
    chat = "\n".join(f"{'User' if role == 'user' else 'Assistant'}: {text}" for role, text in turns)
    found = None
    try:
        from app.services.llm_router import get_router

        prompt = [{"role": "system", "content": _SYSTEM},
                  {"role": "user", "content": f"{chat}\n\nThe user's next message:"}]
        res = await asyncio.wait_for(get_router().chat(prompt, route="fast", effort="low", max_tokens=60,
                                                       temperature=0.3), timeout=TIMEOUT_S)
        found = clean_prediction(res.text, last_user)
    except Exception:  # a missing prediction is never worth an error
        logger.debug("no next-prompt prediction", exc_info=True)
        return None
    async with get_sessionmaker()() as db:
        row = await db.get(Message, message_id)
        if row is not None:
            row.meta = {**(row.meta or {}), **({"suggestion": found} if found else {"next_prompt": False})}
            await db.commit()
    return found


def public(value: Any) -> dict[str, Any]:
    return {"suggestion": value or None}
