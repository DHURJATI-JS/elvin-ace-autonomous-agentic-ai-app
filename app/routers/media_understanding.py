"""Video / audio understanding API (app/services/media_understanding.py) and this device's media limits.

    GET  /api/media-understanding/limits             device profile, media limits (formulas from .env), decoder
    POST /api/media-understanding/limits/recompute   re-read .env and the device, compute the limits again
    GET  /api/media-understanding/files/{id}         the saved timeline of a Files item ({"cached": false} if none)
    POST /api/media-understanding/files/{id}         read a Files item as a background job -> {"job_id"}
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import media_understanding as mu
from app.services.device_profile import media_limits
from app.services.queue import enqueue

router = APIRouter(prefix="/api/media-understanding", tags=["media"])


def _limits_payload() -> dict[str, Any]:
    from app.services.media import common

    stt = common.feature("stt")
    return {**media_limits().as_dict(), "decoder": mu.decoder_status(),
            "speech_to_text": {"available": bool(stt.get("available")), "reason": stt.get("reason") or ""}}


@router.get("/limits")
async def media_limits_api(user: CurrentUser) -> dict[str, Any]:
    return _limits_payload()


@router.post("/limits/recompute")
async def media_limits_recompute(user: CurrentUser) -> dict[str, Any]:
    await asyncio.to_thread(lambda: media_limits().compute(reload_env=True))
    return _limits_payload()


async def _cached(sha: str) -> dict[str, Any] | None:
    try:
        return await asyncio.to_thread(mu.load_cached, sha)
    except mu.MediaError:  # not a content hash: nothing saved for it
        return None


async def _row(db: DbSession, file_id: int) -> Any:
    rows = await mu.media_rows(db, [file_id])
    if not rows:
        raise HTTPException(404, "That file is not an audio or video file in the workspace (or it is in the "
                                 "recycle bin).")
    return rows[0]


@router.get("/files/{file_id}")
async def media_timeline_get(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, file_id)
    result = await _cached(row.sha256)
    if result is None:
        return {"cached": False, "file_id": row.id}
    return {"cached": True, "file_id": row.id, "text": mu.timeline_text(result, max_chars=100_000), **result}


@router.post("/files/{file_id}")
async def media_timeline_start(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, file_id)
    try:
        await mu.check_attachments(db, [row.id])
    except mu.MediaTooLong as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if await _cached(row.sha256) is not None:
        return {"cached": True, "file_id": row.id, "job_id": None}
    job_id = await enqueue("media.understand", {"file_id": row.id}, title=f"Read “{row.name[:60]}”",
                           user_id=user.id)
    return {"cached": False, "file_id": row.id, "job_id": job_id}
