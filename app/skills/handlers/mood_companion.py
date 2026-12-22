"""Built-in skill handler ``mood-companion``: mood-aware music and videos, and "tell me what to do today".

* "tell me what to do today" / "plan my day" -> ``mood.today`` (current mood from the 6-hour scope memory, which is
  invalidated when the mood improved in any chat; to-dos, reminders, recent chats, preferences; careful wording for
  sensitivities such as PTSD; not medical advice).
* "play something calming" / "I'm stressed, put on some music" -> ``media.play`` (library by mood tags first, then
  YouTube; "on my <device>" plays it on another device through the device tools).
* "find relaxing videos" -> ``media.search_videos``; anything else -> suggestions for the current mood.

Args: ``request`` (or instruction / text...), optional ``action`` (today|play|videos|suggest), ``mood``, ``query``,
``kind`` (music|video), ``device``.
"""

from __future__ import annotations

import logging
from typing import Any

import regex as re

from app.services.media import common, mood
from app.services.media.common import Reporter
from app.skills import routing
from app.skills.handlers.media_generator import request_text
from app.skills.registry import skill_handler
from app.skills.tools import TOOLS, ToolContext

logger = logging.getLogger(__name__)

__all__ = ["detect_action", "detect_mood_word", "run_mood_companion"]


def detect_action(text: str) -> str:
    """What the request wants. The words for it are in skills/builtin/mood-companion.md (routing "phrases")."""
    asks = routing.rules("mood-companion").phrases
    return next((action for action in ("today", "play", "videos") if asks[action].search(text or "")), "suggest")


def detect_mood_word(text: str) -> str | None:
    """How the user feels ("stressed") wins over what they ask for ("calm"); "mind altering" / "mood lifting"
    means "change my mood for the better" and returns "mood-lifting" (resolved against the current mood)."""
    lowered = (text or "").lower()
    feelings = [*mood.CALM_LABELS, *mood.LOW_LABELS, *mood.TIRED_LABELS, "bored"]
    for word in sorted(set(feelings), key=lambda w: (-len(w), w)):
        if re.search(rf"\b{re.escape(word)}\b", lowered) and not re.search(rf"\bnot {re.escape(word)}\b", lowered):
            return word
    wishes = [w for w in (*mood.MOOD_WORDS, *common.MOODS) if w not in ("mind-altering", "mood-lifting")]
    for word in sorted(set(wishes), key=lambda w: (-len(w), w)):
        if re.search(rf"\b{re.escape(word)}\b", lowered):
            return word
    return "mood-lifting" if routing.rules("mood-companion").phrases["better_mood"].search(lowered) else None


def _query(text: str, mood_word: str | None, device: str | None) -> str | None:
    asks = routing.rules("mood-companion").phrases
    value = text or ""
    if device:
        value = asks["on_device"].sub("", value)
    if mood_word:
        value = re.sub(rf"\b{re.escape(mood_word)}\b", " ", value, flags=re.I)
    value = asks["filler"].sub(" ", value)
    value = " ".join(re.sub(r"[^\w' -]", " ", value).split())
    return value[:80] if len(value) >= 3 else None


@skill_handler("mood-companion")
async def run_mood_companion(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = dict(args or {})
    text = request_text(args, ctx)
    action = str(args.get("action") or detect_action(text)).lower()
    mood_word = args.get("mood") or detect_mood_word(text)
    if mood_word == "mood-lifting":  # follow the current (scope) mood; without one, something uplifting
        mood_word = None if (await mood.mood_context())["mood"] else "uplifting"
    asks = routing.rules("mood-companion").phrases
    device = args.get("device")
    if not device and "device.open_url" in TOOLS:
        m = asks["on_device"].search(text)
        if m and not asks["no_device"].search(m.group("device")):
            device = m.group("device").strip()
    reporter = Reporter(ctx, source="mood")
    if action == "today":
        plan = await mood.today_plan(reporter)
        artifacts = [{"type": "link", "url": m.get("external_url") or m.get("url"), "title": f"▶ {m['title']}"}
                     for m in plan.get("media", []) if m.get("external_url") or m.get("url")]
        return {**plan, "action": "today", "artifacts": artifacts, "message": plan["markdown"]}
    query = args.get("query") or _query(text, mood_word, device)
    kind = args.get("kind") or ("video" if asks["videos"].search(text or "") else None)
    if action == "play":
        result = await mood.play(query=query, mood=mood_word, kind=kind, device=device, reporter=reporter,
                                 tool_ctx=ctx)
        return {**result, "action": "play"}
    result = await mood.suggestions(mood=mood_word, query=query, kind="video" if action == "videos" else kind,
                                    youtube_limit=5)
    artifacts = [{"type": "link", "url": i.get("external_url") or i["url"], "title": f"▶ {i['title']}",
                  "media_id": i["id"]} for i in result["library"][:3] if i.get("external_url") or i.get("url")]
    if result["library"] and result["library"][0]["kind"] == "music" and result["library"][0].get("file_id"):
        first = result["library"][0]
        artifacts[0] = {"type": "audio", "url": first["url"], "title": first["title"], "media_id": first["id"]}
    artifacts += [{"type": "link", "url": v["url"], "title": f"▶ {v['title']}", "embed_url": v["embed_url"]}
                  for v in result["videos"][:4]]
    lines = [f"Something {result['label']} - {result['why']}."]
    if result["library"]:
        lines.append("From your library: " + ", ".join(i["title"] for i in result["library"][:3]) + ".")
    if result["videos"]:
        lines.append("On YouTube: " + "; ".join(v["title"] for v in result["videos"][:3]) + ".")
    if not result["library"] and not result["videos"]:
        lines.append("I could not find anything right now" + (f" ({result['youtube_error']})"
                                                               if result.get("youtube_error") else "") + ".")
    return {**result, "ok": bool(result["library"] or result["videos"]), "action": action, "artifacts": artifacts,
            "message": " ".join(lines), "disclaimer": mood.DISCLAIMER}
