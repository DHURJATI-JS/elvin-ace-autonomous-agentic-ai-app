"""Built-in skill handler ``character-voice``: role-play characters that speak in their own (cloned) voice.

* "talk as Captain Nova" / "use the Nova character" -> puts the character on this chat (persona + voice);
  "stop role-play" / "be yourself" -> removes it.
* "say 'good morning' in Nova's voice" / "read this aloud" -> ``voice.speak`` (cloned voice via the voice server
  when the character has one and the runtime is installed, else Kokoro; the clip is saved and shown in the chat).
* "transcribe my voice memo" -> ``voice.transcribe`` of the given (``file_id``) or attached recording.
* "which characters do I have" -> ``characters.list``.
* "create a character" / "clone my voice" -> cloning needs a recorded sample and explicit consent, which only the
  Characters page can collect: the handler explains that and links there - it never clones from chat.

Args: ``request`` (or text / instruction...), optional ``action`` (use|stop|speak|transcribe|list|create),
``character`` (id or name), ``say`` (text to speak), ``file_id`` (recording to transcribe).
"""

from __future__ import annotations

import logging
from typing import Any

import regex as re
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.media import Character
from app.services.media import characters as characters_svc
from app.skills import routing
from app.skills import tools as tool_registry
from app.skills.handlers.media_generator import request_text
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

logger = logging.getLogger(__name__)

__all__ = ["detect_action", "run_character_voice"]

_QUOTED = re.compile(r"[\"“'‘](.{2,2000}?)[\"”'’]")


def detect_action(text: str) -> str:
    """What the request wants. The words for it are in skills/builtin/character-voice.md (routing "phrases")."""
    asks, text = routing.rules("character-voice").phrases, text or ""
    for action in ("transcribe", "list", "create", "stop"):
        if asks[action].search(text):
            return action
    if asks["speak"].search(text) and (_QUOTED.search(text) or re.search(r"\b(?:this|that|it)\b", text)):
        return "speak"
    return "use" if asks["use"].search(text) else "list"


#: "Elvin Ace, talk as Nova" / "hey Elvin Ace: say hi": the assistant is spoken to, its character is not meant.
_ADDRESSED = re.compile(r"^\s*(?:(?:hey|hi|hello|ok|okay)[\s,]+)?elvin ace\b(?!['’]s)[\s,:;.!-]*", re.I)


async def _find(name_or_id: Any, text: str) -> Character | None:
    async with get_sessionmaker()() as db:
        if name_or_id not in (None, "") and str(name_or_id).isdigit():
            found = await db.get(Character, int(name_or_id))
            if found is not None:
                return found
        rows = list((await db.execute(select(Character))).scalars())
    needle = str(name_or_id or "").strip().lower()
    if needle:
        exact = next((c for c in rows if c.name.lower() == needle), None)
        if exact is not None:
            return exact
    lowered = _ADDRESSED.sub("", text or "").lower()
    named = [c for c in rows if re.search(rf"\b{re.escape(c.name.lower())}\b", lowered)]
    return max(named, key=lambda c: len(c.name)) if named else None


async def _transcribe(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """The text of a recording: the given file, else the first file attached to the message."""
    file_id = args.get("file_id") or next(iter((ctx.extra or {}).get("attachments") or []), None)
    if not file_id:
        return {"ok": False, "action": "transcribe",
                "error": "Which recording? Attach it to your message (WAV, MP3, OGG, M4A ...) and ask again."}
    return {**(await tool_registry.call("voice.transcribe", ctx, {"file_id": int(file_id)})), "action": "transcribe"}


@skill_handler("character-voice")
async def run_character_voice(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = dict(args or {})
    text = request_text(args, ctx)
    action = str(args.get("action") or detect_action(text)).lower()
    if action == "transcribe":
        return await _transcribe(ctx, args)
    if action == "list":
        return {**(await tool_registry.call("characters.list", ctx, {})), "action": "list"}
    if action == "create":
        return {"ok": False, "action": "create", "needs_user": True,
                "message": "Characters are created on the Characters page: give them a persona and either the default "
                           "voice or a cloned voice. Cloning needs a 5-20 second sample and your explicit consent "
                           "that you are the speaker or have their permission - I can't collect that from the chat.",
                "artifacts": [{"type": "link", "url": "/characters", "title": "Open Characters"}]}
    if action == "stop":
        result = await tool_registry.call("characters.use", ctx, {"character": "none"})
        return {**result, "action": "stop"}
    character = await _find(args.get("character"), text)
    if action == "speak":
        quoted = _QUOTED.search(text or "")
        say = str(args.get("say") or (quoted.group(1) if quoted else "") or "").strip()
        if not say:
            return {"ok": False, "action": "speak", "error": "Tell me exactly what to say (in quotes)."}
        call_args: dict[str, Any] = {"text": say[:4000]}
        if character is not None:
            call_args["character_id"] = character.id
        result = await tool_registry.call("voice.speak", ctx, call_args)
        return {**result, "action": "speak"}
    if character is None:
        listing = await tool_registry.call("characters.list", ctx, {})
        names = ", ".join(i["name"] for i in listing.get("items", [])) or "none yet"
        return {"ok": False, "action": "use", "error": f"Which character? You have: {names}.",
                "artifacts": [{"type": "link", "url": "/characters", "title": "Open Characters"}]}
    result = await tool_registry.call("characters.use", ctx, {"character": character.id})
    if result.get("ok") and character.greeting:
        result["greeting"] = character.greeting
    result["voice"] = characters_svc.character_dict(character)["voice_label"]
    return {**result, "action": "use"}
