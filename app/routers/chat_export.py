"""Chat export: ``GET /api/chats/{chat_id}/export?format=md|txt|json`` -> a file download.

The chat is decrypted through the ORM for the signed-in owner only (app/services/chat_export.py); the response is
never cached. Used by the Ctrl+K action "Export this chat", the terminal's ``export`` command and the chat page.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import chat_export

router = APIRouter(tags=["chat"])


@router.get("/api/chats/{chat_id}/export")
async def api_export_chat(chat_id: int, user: CurrentUser, db: DbSession,
                          fmt: str = Query("md", alias="format", max_length=12)) -> Response:
    normal = chat_export.normalize_format(fmt)
    if normal is None:
        raise HTTPException(422, "format must be md (Markdown), txt (plain text) or json")
    try:
        out = await chat_export.export_chat(db, chat_id, normal)
    except LookupError as exc:
        raise HTTPException(404, "chat not found") from exc
    return Response(out.body, media_type=out.media_type, headers={
        "Content-Disposition": f'attachment; filename="{out.filename}"',
        "Cache-Control": "no-store, private",
        "X-Content-Type-Options": "nosniff",
    })
