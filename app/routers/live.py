"""Live talk + immersive mode (ported from NEURONYX's /live and /immersive).

    GET /live              hands-free voice conversation: VAD in an AudioWorklet, barge-in, sentence-by-sentence speech,
                           open mic / push-to-talk, "mic while Elvin speaks" modes, camera snapshots and screenshots for
                           the AI, the 5-second voice Accept / Decline layer in front of the approval dialog
    GET /live/immersive    the same conversation in a WebXR scene (VR / passthrough on a headset such as Quest 3);
                           desktop: a drag-to-orbit 3D view; without WebGL: the 2D ambient view

No new APIs: speech goes through POST /api/voice/transcribe + /api/voice/speak (browser speech as the fallback), every
turn through POST /api/chats/{id}/messages (pictures in its ``images`` field, so they get the chat's own image checks),
replies stream from Socket.IO ``job.delta``, and decisions through POST /api/approvals/{id} - the voice layer never
replaces the server-side approval.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response

from app.core.limits import LIMITS
from app.core.templating import render
from app.decorators.auth import CurrentUser
from app.services.llm_router import EFFORTS
from app.services.media import common, voice

router = APIRouter(tags=["live"])
ROUTER_ORDER = 63
NAV = [{"label": "Live talk", "href": "/live", "icon": "mic", "order": 15, "group": "Work"}]

#: Seconds the live page asks (Accept / Decline, a spoken "cancel" declines) before the standard approval dialog opens.
ACTION_WAIT_S = 5
#: Pictures per turn and their size caps: the chat API's own limits (app/services/chat_pictures.py checks them).
IMAGES_PER_TURN = int(LIMITS.get("chat_pictures_per_message", 6))
PICTURE_MB = int(LIMITS.get("chat_picture_mb", 8))
PICTURES_TOTAL_MB = int(LIMITS.get("chat_pictures_total_mb", 16))


def live_config() -> dict[str, Any]:
    """What the live pages need to start: speech availability (with the reason when missing) and limits."""
    return {
        "action_wait_s": ACTION_WAIT_S,
        "stt": common.feature("stt"),
        "voice": common.feature("voice"),
        "kokoro": {"configured": bool(voice.kokoro_base()), "default_voice": voice.kokoro_default_voice()},
        "efforts": list(EFFORTS),
        "limits": {"message_chars": LIMITS["message_chars"], "images_per_turn": IMAGES_PER_TURN,
                   "picture_mb": PICTURE_MB, "pictures_total_mb": PICTURES_TOTAL_MB},
    }


@router.get("/live", response_class=HTMLResponse, name="live_page")
async def live_page(user: CurrentUser) -> Response:
    return render("live/index.html", {"title": "Live talk", "config": live_config()})


@router.get("/live/immersive", response_class=HTMLResponse, name="live_immersive_page")
async def immersive_page(user: CurrentUser) -> Response:
    return render("live/immersive.html", {"title": "Immersive", "config": live_config()})
