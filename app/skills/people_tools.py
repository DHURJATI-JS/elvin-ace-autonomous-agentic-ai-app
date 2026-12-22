"""Chat tools for the block list: ``people.block`` [A], ``people.unblock`` and ``people.blocked``.

"block this spammer", "block +1 202 555 0100", "unblock Alex", "who have I blocked?". Blocking always ends in the
``guard.block`` approval (it shows exactly who, why and what happens); unblocking only makes things lighter and runs
directly. An unclear name is asked back, never guessed (``app.services.people.resolve_targets``).
"""

from __future__ import annotations

import logging
from typing import Any

from app.db.session import get_sessionmaker
from app.models.productivity import SenderBlock
from app.services import guard, people
from app.services.realtime import sync
from app.skills import tools as registry
from app.skills.tools import EGRESS, PRIVATE, READ, Flow, ToolContext, tool, user_text

logger = logging.getLogger(__name__)

_PLATFORMS = [c for c in guard.CHANNELS if c not in ("domain", "phone", "other")]
registry.FLOWS.setdefault("people.block", Flow(None, EGRESS))
registry.FLOWS.setdefault("people.unblock", Flow(None, EGRESS))
registry.FLOWS.setdefault("people.blocked", Flow(PRIVATE, READ))


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


@tool("people.block", "Block a person or sender: an e-mail address, @domain, phone number, handle + platform, contact "
      "or chat name, or 'this spammer' (the last one flagged). Always asks the user first.", category="comms",
      risk="medium",
      params=_schema({"who": {"type": "string", "maxLength": 320},
                      "platform": {"enum": _PLATFORMS},
                      "reason": {"type": "string", "maxLength": 300,
                                 "description": "why, in the user's words; leave it out when they gave none"}},
                     ["who"]))
async def people_block(ctx: ToolContext, who: str, platform: str | None = None,
                       reason: str | None = None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        targets, problem = await people.resolve_targets(db, who, platform)
        listed = [t for t in targets if await guard.is_blocked(db, t.channel, t.address)]
        await db.commit()
    if problem:
        return {"ok": False, "blocked": False, "error": problem}
    todo = [t for t in targets if t not in listed or t.sites]
    if not todo:
        return {"ok": True, "blocked": True, "already": True,
                "message": f"{targets[0].display} is already on your block list."}
    try:
        appr = await guard.request_block(
            [{"channel": t.channel, "address": t.address, "display": t.display, "reason": reason or "",
              "evidence": t.evidence, "sites": t.sites, "contact": t.contact, "source": "chat"} for t in todo],
            chat_id=ctx.chat_id, skill=ctx.skill or "social-guard", request=user_text(ctx))
    except guard.GuardError as exc:
        return {"ok": False, "blocked": False, "error": str(exc)}
    return {"ok": True, "blocked": False, "status": "awaiting_approval", "approval_id": appr.id,
            "who": [{"display": t.display, "kind": people.KINDS.get(t.channel, t.channel), "also_on": t.sites}
                    for t in todo], "names": [t.display for t in todo],
            "message": "Waiting for your approval - nobody is blocked yet."}


@tool("people.unblock", "Take someone off the block list (address, domain, number, handle or name). Their mail "
      "returns to the inbox.", category="comms",
      params=_schema({"who": {"type": "string", "minLength": 1, "maxLength": 320}}, ["who"]))
async def people_unblock(ctx: ToolContext, who: str) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        found = await people.find_blocks(db, who)
        person = {f["display"].split(" (")[0].lower() for f in found}
        if len(found) > 1 and len(person) > 1:
            names = ", ".join(f"{people.plain(f['display'], 60)} ({f['kind']})" for f in found[:8])
            return {"ok": False, "unblocked": False, "error": f"Several entries match: {names}. Which one?"}
        if not found:
            await db.commit()
            return {"ok": False, "unblocked": False, "error": f"“{people.plain(who, 60)}” is not on your block list."}
        infos = [await guard.unblock(db, b) for f in found if (b := await db.get(SenderBlock, f["id"])) is not None]
        await db.commit()
    for info in infos:
        await sync(ctx.user_id, "sender_block", "delete", info["id"], {"id": info["id"]})
    await sync(ctx.user_id, "email", "bulk", None, {"reason": "unblock"})
    sites = sorted({guard.PLATFORM_NAMES.get(p, p) for i in infos for p in i["still_blocked_on"]})
    note = f" They are still blocked on {', '.join(sites)} itself: unblock them there." if sites else ""
    return {"ok": True, "unblocked": True, "who": [i["display"] for i in infos],
            "message": f"Unblocked {', '.join(people.plain(i['display'], 60) for i in infos)}.{note}"}


@tool("people.blocked", "Who the user has blocked: kind, reason, who added it and when (newest first).",
      category="comms",
      params=_schema({"query": {"type": "string", "maxLength": 200},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, []))
async def people_blocked(ctx: ToolContext, query: str = "", limit: int = 20) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        items, more = await people.list_blocks(db, q=query, limit=limit)
        total = sum((await people.counts(db)).values())
        await db.commit()
    rows = [{"who": i["display"], "kind": i["kind"], "reason": i["reason"], "added_by": i["added_by_label"],
             "since": i["created_at"], "on_the_site": {p: s.get("status") for p, s in i["sites"].items()}}
            for i in items]
    return {"ok": True, "count": len(rows), "total": total, "more": more, "items": rows,
            "message": f"{total} blocked." if total else "Nobody is blocked.",
            "artifacts": [{"type": "link", "url": "/mail#blocks", "title": "Blocked people"}]}


# "Block this spammer", "unblock Alex", "who have I blocked?": the phrases, tools and wording are in the routing of the
# skill social-guard (skills/builtin/social-guard.md).
