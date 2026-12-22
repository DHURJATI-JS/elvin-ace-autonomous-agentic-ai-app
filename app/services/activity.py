"""Progressive logs for the in-app terminal: "thinking...", "connecting to device X", "rendering image 2/4"...

Every line is stored (job_logs) and pushed live to all devices (Socket.IO event ``terminal``), so the user
always sees that the app is working. Use from anywhere::

    await log_activity("Connecting to device Gaming-PC", source="devices", job_id=ctx.job_id)
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any

from app.db.session import get_sessionmaker
from app.models.jobs import JobLog
from app.services.realtime import emit_user

logger = logging.getLogger(__name__)

LEVELS = ("debug", "info", "step", "warn", "error", "ok")
#: Job -> its last step line. "Connecting to device ..." came once for every click of one action, and from the tool and
#: the device service each time (live, 2026-12-20): a line that repeats is written once.
_LAST_STEP: OrderedDict[str, str] = OrderedDict()


def _repeats(job_id: str, message: str) -> bool:
    if _LAST_STEP.get(job_id) == message:
        return True
    _LAST_STEP[job_id] = message
    _LAST_STEP.move_to_end(job_id)
    while len(_LAST_STEP) > 500:
        _LAST_STEP.popitem(last=False)
    return False


async def log_activity(message: str, *, level: str = "info", source: str = "system", job_id: str | None = None,
                       user_id: int | None = None, persist: bool = True, extra: dict[str, Any] | None = None) -> None:
    level = level if level in LEVELS else "info"
    message = message[:2000]
    if level == "step" and job_id and _repeats(job_id, message):
        return
    if persist:
        try:
            async with get_sessionmaker()() as db:
                db.add(JobLog(job_id=job_id, level=level, source=source[:40], message=message))
                await db.commit()
        except Exception:  # the terminal must never break the caller
            logger.debug("could not store activity line", exc_info=True)
    payload = {"t": time.time(), "level": level, "source": source, "job_id": job_id, "message": message}
    if extra:
        payload["extra"] = extra
    await emit_user(user_id, "terminal", payload)
