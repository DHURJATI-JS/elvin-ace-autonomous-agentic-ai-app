"""Built-in skill handler ``media-generator``: understands when to make music, an image or both.

"make a calm lofi track with cover art" -> both (music first, then its cover: one GPU hand-over ACE-Step -> FLUX),
"draw a cat astronaut" -> image, "compose a song about rain" -> music, "play some calm music" -> nothing generated
(playback belongs to the mood companion). Rules decide clear cases, the LLM (strict JSON) refines prompts and settles
ambiguous ones; explicit arguments (mode, count, aspect, duration, instrumental, lyrics, title, purpose) always win.
Optional runtimes that are not installed are reported per medium - the other medium is still generated.

Args: ``request`` (or instruction / prompt / text...), optional ``mode`` (image|music|both), ``count``, ``aspect``,
``duration``, ``instrumental``, ``lyrics``, ``title``, ``purpose``.
"""

from __future__ import annotations

import logging
from typing import Any

from app.services.media import intent
from app.services.media.common import Reporter
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

logger = logging.getLogger(__name__)

__all__ = ["OVERRIDE_KEYS", "request_text", "run_media_generator"]

TEXT_KEYS = ("request", "instruction", "prompt", "query", "text", "goal", "task", "message", "user_text")
OVERRIDE_KEYS = ("mode", "count", "aspect", "duration", "instrumental", "lyrics", "title", "purpose")


def request_text(args: dict[str, Any], ctx: ToolContext | None = None) -> str:
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = (ctx.extra if ctx else {}) or {}
    value = extra.get("user_text") if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) else ""


@skill_handler("media-generator")
async def run_media_generator(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = dict(args or {})
    text = request_text(args, ctx)
    if not text:
        return {"ok": False, "error": "Tell me what to create - e.g. 'a calm lofi track with cover art'."}
    overrides = {k: args[k] for k in OVERRIDE_KEYS if args.get(k) not in (None, "")}
    reporter = Reporter(ctx, source="media")
    await reporter.step("Working out whether you want an image, music or both…")
    plan = await intent.build_plan(text, overrides=overrides, default_mode="image")
    result = await intent.run_plan(plan, reporter)
    if plan.mode == "none":
        result["suggest_skill"] = "mood-companion"
        result["suggest_tool"] = "media.play"
    return result
