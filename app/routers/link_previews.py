"""Previews of the links in a reply: cards for web pages, players for videos (app/services/link_previews.py).

    GET  /api/chats/{chat}/messages/{message}/links        the previews of a finished reply ({"enabled", "items"})
    POST /api/chats/{chat}/messages/{message}/links/{key}  read a link that waits for a click ("Show preview")
    GET  /api/link-previews/{key}/image                    the picture, checked and drawn again as WebP
    GET  /api/link-previews/{key}/video                    a direct .mp4 / .webm file, passed on part by part
    GET  /api/settings/link-previews                       the switch (Settings -> Links and videos); PUT changes it

Everything needs a login. Only addresses found in a reply (or named by such a page) are ever fetched, through
``safe_http`` - there is no way to have this server fetch an address of the caller's choice.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import regex
from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, StrictBool

from app.core.limits import LIMITS
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import link_previews
from app.services.link_previews import SETTING
from app.services.link_previews import switched_on as previews_on
from app.services.realtime import sync
from app.services.settings_store import get_setting, set_setting

router = APIRouter(tags=["chat"])

Key = Path(pattern=r"^[0-9a-f]{40}$")


@router.get("/api/chats/{chat_id}/messages/{message_id}/links", name="reply_links")
async def api_reply_links(chat_id: int, message_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    on = await previews_on(db)
    await db.commit()  # no database connection is held while pages are read
    items = await link_previews.for_reply(chat_id, message_id) if on else []
    if items is None:
        raise HTTPException(404, "message not found")
    return {"enabled": on, "items": items}


@router.post("/api/chats/{chat_id}/messages/{message_id}/links/{key}", name="reply_link_show")
async def api_show_link(chat_id: int, message_id: int, user: CurrentUser, db: DbSession,
                        key: str = Key) -> dict[str, Any]:
    on = await previews_on(db)
    await db.commit()
    if not on:
        raise HTTPException(409, "Previews of links are switched off in Settings.")
    return {"item": await link_previews.load_one(chat_id, message_id, key)}


@router.get("/api/link-previews/{key}/image", name="link_preview_image")
async def api_image(user: CurrentUser, db: DbSession, key: str = Key) -> Response:
    on = await previews_on(db)
    await db.commit()
    data = await link_previews.picture(key) if on else None
    if data is None:
        raise HTTPException(404, "no picture")
    return Response(data, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})


def _range(value: str | None, size: int) -> tuple[int, int] | None:
    """The bytes a ``Range`` header asks for (the first and last one, both included). None: the whole file."""
    m = regex.fullmatch(r"bytes=(\d*)-(\d*)", (value or "").strip())
    if m is None or not (m[1] or m[2]):
        return None  # no range, or several ranges at once: the whole file is a valid answer
    start, end = (int(m[1]), int(m[2] or size - 1)) if m[1] else (max(0, size - int(m[2])), size - 1)
    end = min(end, size - 1)
    if start > end:
        raise HTTPException(416, "range not satisfiable", headers={"Content-Range": f"bytes */{size}"})
    return start, end


@router.get("/api/link-previews/{key}/video", name="link_preview_video")
async def api_video(request: Request, user: CurrentUser, db: DbSession, key: str = Key) -> Response:
    on = await previews_on(db)
    await db.commit()
    info = await link_previews.video_file(key) if on else None
    if info is None:
        raise HTTPException(404, "no video")
    size = info["size"]
    wanted = _range(request.headers.get("range"), size)
    start, end = wanted or (0, size - 1)
    parts = link_previews.read_file(info["url"], start, end, size)
    try:
        first = await anext(parts)  # before the answer starts: a host that fails is an error, not half a video
    except link_previews.NoPreview as exc:
        raise HTTPException(502, "The site of this video does not answer right now.") from exc

    async def body() -> AsyncIterator[bytes]:
        yield first
        async for part in parts:
            yield part

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1),
               "Cache-Control": "private, max-age=3600",
               "Content-Disposition": link_previews.content_disposition(info["title"])}
    if wanted:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(body(), 206 if wanted else 200, headers, info["mime"])


# ------------------------------------------------------------------------------------------------ the switch
class Switch(BaseModel):
    enabled: StrictBool


@router.get("/api/settings/link-previews", name="link_previews_setting")
async def api_get_switch(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return {"enabled": bool(await get_setting(db, SETTING, True)),
            "per_message": LIMITS["link_previews_per_message"]}


@router.put("/api/settings/link-previews", name="link_previews_set")
async def api_set_switch(body: Switch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await set_setting(db, SETTING, body.enabled)
    await db.commit()
    await sync(user.id, "settings", "update", None, {"link_previews": body.enabled})
    return {"ok": True, "enabled": body.enabled}
