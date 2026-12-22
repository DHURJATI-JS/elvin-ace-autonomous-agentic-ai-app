"""What worked on a web site, remembered as a hint in words - never as steps to repeat.

After a goal was reached, :func:`learned` keeps the way there as landmarks ("menu button at the top left" -> "link in
the opened menu") and where the site's main features are. The navigator tells the model about it on the next visit and
prefers matching candidates, but finds everything again on the page as it is now; when the site looks different the
hint is replaced (``changes``), and after two runs in a row that missed, the path is dropped.

Every stored word comes from navmap's fixed vocabulary; anything else is left out here. So a hint cannot hold page
text, link names, addresses, selectors or what the user typed, whoever calls this.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from itertools import product
from typing import Any

from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.browser_models import SiteHint
from app.services.browser.navmap import FEATURES, WHAT, WHERE, in_words
from app.services.browser.selectors import normal_site

logger = logging.getLogger(__name__)

__all__ = ["KINDS", "learned", "missed", "public", "recall", "rows"]

KINDS = ("find", "open", "setting", "account")
PATH_MAX = 8
MISSES_MAX = 2
_ALLOWED = frozenset(in_words(what, where) for what, where in product(WHAT, WHERE))


def _path(steps: Any) -> list[str]:
    return [s for s in steps or [] if s in _ALLOWED][:PATH_MAX]


def public(hint: SiteHint) -> dict[str, Any]:
    return {"id": hint.id, "site": hint.site, "goal_kind": hint.goal_kind, "route": hint.route, "path": hint.path,
            "landmarks": hint.landmarks, "uses": hint.uses, "changes": hint.changes,
            "updated_at": (hint.updated_at.replace(tzinfo=hint.updated_at.tzinfo or UTC)).isoformat()
            if hint.updated_at else None}


async def rows(db: Any) -> list[SiteHint]:
    """Every hint, newest first (the site is encrypted: callers match it in Python; the table is small)."""
    return list((await db.execute(select(SiteHint).order_by(SiteHint.updated_at.desc(), SiteHint.id.desc())
                                  .limit(LIMITS["site_hints_total"] + 50))).scalars().all())


async def recall(site: str, goal_kind: str) -> list[dict[str, Any]]:
    """The hints for this kind of goal on this site, the most used first. Never breaks a run."""
    host = normal_site(site)
    try:
        async with get_sessionmaker()() as db:
            found = [h for h in await rows(db) if h.site == host and h.path]
            await db.commit()
    except Exception:
        logger.exception("site hints could not be read")
        return []
    found.sort(key=lambda h: (h.goal_kind != goal_kind, h.misses, -h.uses))
    return [public(h) for h in found[:3]]


async def learned(site: str, goal_kind: str, path: list[str], landmarks: dict[str, str]) -> None:
    """The goal was reached this way: keep it, or bring the existing hint up to date. Never breaks a run."""
    host, steps = normal_site(site), _path(path)
    if not host or not steps or goal_kind not in KINDS:
        return
    marks = {k: v for k, v in (landmarks or {}).items() if k in FEATURES and v in _ALLOWED}
    route = "search" if any("search" in s for s in steps) else "browse"
    try:
        async with get_sessionmaker()() as db:
            every = await rows(db)
            hint = next((h for h in every if (h.site, h.goal_kind, h.route) == (host, goal_kind, route)), None)
            if hint is None:
                db.add(SiteHint(site=host, goal_kind=goal_kind, route=route, path=steps, landmarks=marks))
                for old in every[max(1, LIMITS["site_hints_total"]) - 1:]:
                    await db.delete(old)
            else:
                if hint.path != steps:
                    hint.path, hint.changes = steps, hint.changes + 1
                hint.landmarks = marks
                hint.uses, hint.misses, hint.updated_at = hint.uses + 1, 0, datetime.now(UTC)
            await db.commit()
    except Exception:
        logger.exception("site hint could not be saved")


async def missed(site: str, goal_kind: str) -> None:
    """A run with a hint did not reach its goal: the second time in a row the path is forgotten."""
    host = normal_site(site)
    try:
        async with get_sessionmaker()() as db:
            for hint in await rows(db):
                if (hint.site, hint.goal_kind) == (host, goal_kind):
                    hint.misses += 1
                    if hint.misses >= MISSES_MAX:
                        hint.path = []
            await db.commit()
    except Exception:
        logger.exception("site hint could not be updated")
