"""The top bar's devices panel (app/static/js/devices-panel.js): every signed-in browser and paired computer, and
how the AI recognises them right now. Read-only and login-only: these endpoints never create approvals, pairing
codes or cards, and write nothing (the Devices page, app/routers/devices.py, does the managing).

* ``GET /api/devices/recognition`` - this browser, what "this device" / "my device" / "my PC" / "here" mean when the
  user chats from it, the paired computers with the phrases that pick each one, the counts and notes.
* ``GET /api/devices/recognition/sessions`` - the signed-in browsers (paged like every list: ``offset`` / ``limit``,
  ``page()``), each with what "this device" means when the user chats from that browser.

Both ask the planner's own resolver with the origin a chat message from this browser would record
(app/routers/chat.py ``message_origin``); the model is built in app/services/device_recognition.py.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.routers.chat import message_origin
from app.routers.devices import _current_session_id
from app.services import device_recognition as recognition

router = APIRouter(tags=["devices"])
ROUTER_ORDER = 59  # before app/routers/devices.py (60): no path is shared, the order only keeps them together


@router.get("/api/devices/recognition")
async def api_recognition(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return await recognition.snapshot(db, user.id, origin=message_origin(request),
                                      session_id=_current_session_id(request))


@router.get("/api/devices/recognition/sessions")
async def api_recognition_sessions(request: Request, user: CurrentUser, db: DbSession, offset: int = 0,
                                   limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20)
    items, more = await recognition.sessions(db, user.id, origin=message_origin(request),
                                             session_id=_current_session_id(request), offset=off, limit=lim)
    return page(items, off, lim, more)
