"""Speech in and out for every page.

    POST /api/voice/speak          {text, character_id?, chat_id?, voice?} -> audio
                                   Who speaks: character_id, else the chat's character, else the default character of
                                   the Characters page (Elvin Ace when none was chosen). Its cloned voice (voice
                                   runtime) -> Kokoro (a failed clone: in Elvin Ace's voice + X-Voice-Note) -> 503
                                   (the browser then speaks with speechSynthesis). Headers: X-Voice-Engine/-Name/-Note
    POST /api/voice/transcribe     multipart file (<= 25 MB) + language? -> {"text", "language", "duration"}
                                   via the voice server's Whisper large-v3-turbo; 503 when unavailable (the browser
                                   falls back to its own SpeechRecognition)
    GET  /api/voice/status         stt / voice availability, runtime state, Kokoro configured, sample limits
    POST /api/voice/warm           start loading the voice runtime in the background (the mic button calls it)
    GET  /api/voice/kokoro-voices  Kokoro voices for the character form
    GET  /api/voice/clips/{id}     speech clips saved by the voice.speak tool
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.core.limits import LIMITS
from app.decorators.auth import CurrentUser
from app.services import workspace
from app.services.media import characters as characters_svc
from app.services.media import common, voice

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/voice", tags=["voice"])
ROUTER_ORDER = 61


class SpeakBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    character_id: int | None = None
    chat_id: int | None = None
    voice: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_.+-]+$")


def _header(value: str) -> str:
    return value.encode("ascii", "replace").decode("ascii")[:300]


@router.post("/speak")
async def speak(body: SpeakBody, user: CurrentUser) -> Response:
    if body.character_id:
        character = await characters_svc.get_character(body.character_id)
        if character is None:
            raise HTTPException(404, "character not found")
    else:
        character = await characters_svc.speaking_character(body.chat_id)
    fallback = await characters_svc.elvin_voice() if character.voice_mode == "clone" else None
    # An explicit character (e.g. "preview voice") may wait longer for the cloned voice to load.
    wait = voice.SPEAK_WAIT_S * 2 if body.character_id else None
    try:
        result = await voice.speak(body.text, character=character, voice=body.voice, wait_s=wait,
                                   fallback_voice=fallback)
    except voice.VoiceRejected as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except voice.VoiceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    headers = {"X-Voice-Engine": result.engine, "X-Voice-Name": _header(result.voice), "Cache-Control": "no-store"}
    if result.note:
        headers["X-Voice-Note"] = _header(result.note)
    return Response(result.audio, media_type=result.mime, headers=headers)


async def _read_capped(upload: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(1024 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"The audio is larger than {limit // (1024 * 1024)} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/transcribe")
async def transcribe(user: CurrentUser, file: UploadFile = File(...),
                     language: str = Form("", max_length=16)) -> dict[str, Any]:
    status = common.feature("stt")
    if not status.get("available"):
        raise HTTPException(503, f"Whisper turbo is not available: {status.get('reason') or 'not configured'}")
    data = await _read_capped(file, voice.MAX_STT_BYTES)
    try:
        return await voice.transcribe(data, filename=file.filename or "speech.wav", language=language)
    except voice.VoiceRejected as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except voice.VoiceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/status")
async def status(user: CurrentUser) -> dict[str, Any]:
    return {"stt": common.feature("stt"), "voice": common.feature("voice"), "runtime": voice.runtime_state(),
            "kokoro": {"configured": bool(voice.kokoro_base()), "default_voice": voice.kokoro_default_voice()},
            "limits": {"sample_min_s": LIMITS["voice_sample_min_s"], "sample_max_s": LIMITS["voice_sample_max_s"],
                       "stt_max_mb": voice.MAX_STT_BYTES // (1024 * 1024), "tts_max_chars": voice.MAX_TTS_CHARS}}


@router.post("/warm")
async def warm(user: CurrentUser) -> dict[str, Any]:
    status = common.feature("stt")
    if not status.get("available"):
        return {"state": "unavailable", "reason": status.get("reason")}
    state = voice.runtime_state()
    if state != "running":
        voice.warm_voice()
        state = "starting"
    return {"state": state}


@router.get("/kokoro-voices")
async def kokoro_voices(user: CurrentUser) -> dict[str, Any]:
    voices, reachable = await voice.kokoro_voices()
    return {"voices": voices, "reachable": reachable, "default": voice.kokoro_default_voice()}


@router.get("/clips/{file_id}")
async def clip(file_id: int, user: CurrentUser) -> Response:
    row = await common.get_file(file_id)
    if row is None or row.deleted or (row.meta or {}).get("kind") != "speech":
        raise HTTPException(404, "clip not found")
    try:
        path = common.file_path(row)
    except workspace.PathRejected as exc:
        raise HTTPException(404, "clip not found") from exc
    if not path.is_file():
        raise HTTPException(404, "clip not found")
    return FileResponse(path, media_type=row.mime or "audio/mpeg", headers={"Cache-Control": "private, max-age=600"})
