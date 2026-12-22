"""POST /api/chats/{chat}/messages/{message}/next-prompt - the suggested next message for the open chat's latest reply
(app/services/next_prompt.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.chat import Message
from app.services import next_prompt

router = APIRouter(tags=["chat"])


@router.post("/api/chats/{chat_id}/messages/{message_id}/next-prompt", name="next_prompt")
async def api_next_prompt(chat_id: int, message_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    msg = await db.get(Message, message_id)
    if msg is None or msg.chat_id != chat_id:
        raise HTTPException(404, "message not found")
    return next_prompt.public(await next_prompt.predict(chat_id, message_id))
