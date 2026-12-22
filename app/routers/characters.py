"""Characters page + APIs: personas that speak in their own (default or cloned) voice.

    GET    /characters                          page (nav "Create")
    GET    /api/characters                      ?q=&offset=&limit=
    POST   /api/characters                      multipart: name, persona, greeting, voice_mode (default|clone),
                                                kokoro_voice, consent, avatar (image), sample (16-bit PCM WAV 5-20 s)
    GET    /api/characters/{id}                 PATCH {name, persona, greeting, kokoro_voice}   DELETE
    POST   /api/characters/{id}/avatar          multipart avatar           GET -> the avatar image
    POST   /api/characters/{id}/voice           multipart sample + consent (clone / re-clone)
    DELETE /api/characters/{id}/voice           back to the default voice (cloned voice + sample deleted)
    POST   /api/characters/{id}/default         "Use in all chats": every chat without its own character speaks in
                                                this character's voice (Elvin Ace again when it is deleted)
    GET    /api/characters/{id}/sample          the stored voice sample (for playback on the page)

A character is put on a chat with ``PATCH /api/chats/{id}`` ``{"set_character": true, "character_id": ...}``.
Cloning needs explicit consent (checked here), a sample of the right length that Whisper turbo can understand, and
the voice runtime; deleting a character removes its voice from the voice library (the UI confirms first).

Elvin Ace (``"builtin": true``) is always there: it cannot be deleted or rewritten (403 with the reason), only its voice
can be changed or reset, and it does not count against the limit (``custom_total`` in the list).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.decorators.auth import CurrentUser
from app.services import workspace
from app.services.media import characters as svc
from app.services.media import common, voice
from app.services.media.common import MediaInputError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["characters"])
ROUTER_ORDER = 62
NAV = [{"label": "Characters", "href": "/characters", "icon": "users", "order": 20, "group": "Create"}]
SAMPLE_MAX_BYTES = 8 * 1024 * 1024


def _fail(exc: Exception) -> HTTPException:
    status = getattr(exc, "status_code", 422)
    return HTTPException(status if isinstance(status, int) else 422, str(exc))


async def _read(upload: UploadFile | None, limit: int, what: str) -> bytes | None:
    if upload is None:
        return None
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(512 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"The {what} is larger than {limit // (1024 * 1024)} MB.")
        chunks.append(chunk)
    data = b"".join(chunks)
    return data or None


@router.get("/characters", response_class=HTMLResponse, name="characters_page")
async def characters_page(user: CurrentUser) -> Response:
    return render("characters/index.html", {
        "title": "Characters", "consent_text": svc.CONSENT_TEXT,
        "features": {"voice": common.feature("voice"), "stt": common.feature("stt")},
        "limits": {"characters_total": LIMITS["characters_total"], "sample_min_s": LIMITS["voice_sample_min_s"],
                   "sample_max_s": LIMITS["voice_sample_max_s"], "avatar_mb": common.AVATAR_MAX_MB,
                   "persona_max": svc.PERSONA_MAX, "greeting_max": svc.GREETING_MAX, "name_max": svc.NAME_MAX},
        "kokoro_default": voice.kokoro_default_voice(), "kokoro_configured": bool(voice.kokoro_base()),
    })


class CharacterPatch(BaseModel):
    name: str | None = Field(default=None, max_length=svc.NAME_MAX)
    persona: str | None = Field(default=None, max_length=svc.PERSONA_MAX)
    greeting: str | None = Field(default=None, max_length=svc.GREETING_MAX)
    kokoro_voice: str | None = Field(default=None, max_length=64)


@router.get("/api/characters")
async def api_list(user: CurrentUser, q: str = "", offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=30, maximum=100)
    items, more, total = await svc.list_characters(off, lim, q[:80])
    return {**page(items, off, lim, more, total), "custom_total": await svc.custom_count()}


@router.post("/api/characters")
async def api_create(user: CurrentUser, name: str = Form(..., max_length=200),
                     persona: str = Form(..., max_length=svc.PERSONA_MAX + 200),
                     greeting: str = Form("", max_length=svc.GREETING_MAX + 100),
                     voice_mode: str = Form("default", max_length=12), kokoro_voice: str = Form("", max_length=64),
                     consent: bool = Form(False), avatar: UploadFile | None = File(None),
                     sample: UploadFile | None = File(None)) -> dict[str, Any]:
    avatar_bytes = await _read(avatar, common.AVATAR_MAX_MB * 1024 * 1024, "avatar")
    sample_bytes = await _read(sample, SAMPLE_MAX_BYTES, "voice sample")
    try:
        return await svc.create_character(name=name, persona=persona, greeting=greeting, voice_mode=voice_mode,
                                          kokoro_voice=kokoro_voice, consent=consent, avatar=avatar_bytes,
                                          sample=sample_bytes, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.get("/api/characters/{character_id}")
async def api_get(character_id: int, user: CurrentUser) -> dict[str, Any]:
    character = await svc.get_character(character_id)
    if character is None:
        raise HTTPException(404, "character not found")
    return svc.character_dict(character)


@router.patch("/api/characters/{character_id}")
async def api_patch(character_id: int, body: CharacterPatch, user: CurrentUser) -> dict[str, Any]:
    try:
        return await svc.update_character(character_id, body.model_dump(exclude_unset=True), user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.delete("/api/characters/{character_id}")
async def api_delete(character_id: int, user: CurrentUser) -> dict[str, Any]:
    """Called only after the page's confirmation dialog: the cloned voice, its sample and the avatar are deleted."""
    try:
        return await svc.delete_character(character_id, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.post("/api/characters/{character_id}/avatar")
async def api_avatar(character_id: int, user: CurrentUser, avatar: UploadFile = File(...)) -> dict[str, Any]:
    data = await _read(avatar, common.AVATAR_MAX_MB * 1024 * 1024, "avatar")
    if not data:
        raise HTTPException(422, "The avatar file is empty.")
    try:
        return await svc.set_avatar(character_id, data, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.post("/api/characters/{character_id}/voice")
async def api_clone(character_id: int, user: CurrentUser, sample: UploadFile = File(...),
                    consent: bool = Form(False)) -> dict[str, Any]:
    data = await _read(sample, SAMPLE_MAX_BYTES, "voice sample") or b""
    try:
        return await svc.set_clone(character_id, data, consent=consent, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.delete("/api/characters/{character_id}/voice")
async def api_unclone(character_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await svc.remove_clone(character_id, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


@router.post("/api/characters/{character_id}/default")
async def api_default(character_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await svc.set_default(character_id, user_id=user.id)
    except MediaInputError as exc:
        raise _fail(exc) from exc


async def _serve_file(file_id: int | None, media_type: str) -> Response:
    row = await common.get_file(file_id)
    if row is None or row.deleted:
        raise HTTPException(404, "file not found")
    try:
        path = common.file_path(row)
    except workspace.PathRejected as exc:
        raise HTTPException(404, "file not found") from exc
    if not path.is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(path, media_type=row.mime or media_type, headers={"Cache-Control": "private, max-age=300"})


@router.get("/api/characters/{character_id}/avatar")
async def api_get_avatar(character_id: int, user: CurrentUser) -> Response:
    character = await svc.get_character(character_id)
    if character is not None and not character.avatar_file_id and character.id == (await svc.ensure_builtin()).id:
        return FileResponse(get_settings().STATIC_DIR / "img" / "elvin-avatar.svg", media_type="image/svg+xml",
                            headers={"Cache-Control": "private, max-age=300"})
    if character is None or not character.avatar_file_id:
        raise HTTPException(404, "no avatar")
    return await _serve_file(character.avatar_file_id, "image/png")


@router.get("/api/characters/{character_id}/sample")
async def api_get_sample(character_id: int, user: CurrentUser) -> Response:
    character = await svc.get_character(character_id)
    if character is None or not character.voice_sample_file_id:
        raise HTTPException(404, "no voice sample")
    return await _serve_file(character.voice_sample_file_id, "audio/wav")
