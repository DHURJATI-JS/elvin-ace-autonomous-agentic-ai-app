"""Media tools (contract: docs/TOOLS.md, owner "media").

    image.generate(prompt, count?, aspect?, purpose?, title?)        FLUX -> images/ + library + image artifacts
    music.generate(prompt, lyrics?, duration?, instrumental?, title?, with_cover?)
                                                                     ACE-Step 1.5 -> music/ (+ FLUX cover art)
    media.play(query?, mood?, kind?, device?)                        mood-aware pick: library first, then YouTube;
                                                                     another device via device.open_url
    media.search_videos(query?, mood?, limit?)                       library videos + YouTube results by mood
    media.show(links)                                                links the user gave, shown right in the chat
    media.library(query?, kind?, mood?, limit?)                      search the media library
    voice.speak(text, character_id?)                                 cloned voice -> Kokoro; saved as a clip
    voice.transcribe(file_id, language?)                             Whisper turbo on a workspace audio file
    mood.today()                                                     "tell me what to do today" (scope memory)
    characters.list()  characters.use(character, chat_id?)           characters for role-play + their voices

Every tool returns ``{"ok": bool, ..., "artifacts": [...]}`` and never claims success it did not achieve; optional
runtimes that are not installed give ``{"ok": False, "unavailable": True, "error": "<reason>"}``.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.chat import Chat, Message
from app.models.media import Character
from app.services import link_previews
from app.services.media import characters as characters_svc
from app.services.media import common, images, library, mood, music, voice
from app.services.media.common import Reporter
from app.skills.tools import ToolContext, tool

logger = logging.getLogger(__name__)


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


_MOOD = {"type": "string", "maxLength": 40,
         "description": "calm, uplifting, energetic, focus, happy, sleep... or how the user feels (tense, sad...)"}


@tool("image.generate", "Generate images with FLUX on the local GPU (the GPU is handed over automatically). Saves "
      "PNGs to images/ and the media library and shows them in the chat. purpose: cover, slide, background, "
      "document, avatar, wallpaper, poster.", feature="image", category="media",
      params=_schema({
          "prompt": {"type": "string", "minLength": 3, "maxLength": images.PROMPT_MAX},
          "count": {"type": "integer", "minimum": 1, "maximum": LIMITS["images_per_request"]},
          "aspect": {"enum": list(images.ASPECTS)},
          "purpose": {"type": "string", "maxLength": 40},
          "title": {"type": "string", "maxLength": 120},
      }, ["prompt"]))
async def image_generate(ctx: ToolContext, prompt: str, count: int = 1, aspect: str | None = None,
                         purpose: str | None = None, title: str | None = None) -> dict[str, Any]:
    try:
        return await images.generate_images(prompt, reporter=Reporter(ctx), count=count, aspect=aspect,
                                            purpose=purpose, title=title)
    except HTTPException as exc:  # e.g. a workspace / library limit
        return {"ok": False, "error": str(exc.detail)}


@tool("music.generate", "Compose music with ACE-Step 1.5 on the local GPU. No lyrics = instrumental; "
      "instrumental=false without lyrics writes short lyrics. with_cover=true also renders FLUX cover art. Saves to "
      "music/ and the media library.", feature="music", category="media",
      params=_schema({
          "prompt": {"type": "string", "minLength": 3, "maxLength": music.PROMPT_MAX},
          "lyrics": {"type": "string", "maxLength": music.LYRICS_MAX},
          "duration": {"type": "integer", "minimum": music.DURATION_MIN, "maximum": LIMITS["music_seconds_max"]},
          "instrumental": {"type": "boolean"},
          "title": {"type": "string", "maxLength": 120},
          "with_cover": {"type": "boolean"},
      }, ["prompt"]))
async def music_generate(ctx: ToolContext, prompt: str, lyrics: str | None = None, duration: int | None = None,
                         instrumental: bool | None = None, title: str | None = None,
                         with_cover: bool = False) -> dict[str, Any]:
    try:
        return await music.generate_music(prompt, reporter=Reporter(ctx), lyrics=lyrics, duration=duration,
                                          instrumental=instrumental, title=title, with_cover=with_cover)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}


@tool("media.play", "Play music or a video that fits the user's mood: calming when they seemed tense recently "
      "(6-hour scope memory), uplifting when low. Library first, then YouTube. device = play it on another device.",
      category="media",
      params=_schema({"query": {"type": "string", "maxLength": 120}, "mood": _MOOD,
                      "kind": {"enum": ["music", "video", "any"]}, "device": {"type": ["string", "integer"]}}))
async def media_play(ctx: ToolContext, query: str | None = None, mood: str | None = None, kind: str | None = None,
                     device: Any = None) -> dict[str, Any]:
    return await _mood_play(ctx, query=query, mood=mood, kind=None if kind == "any" else kind, device=device)


async def _mood_play(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    try:
        device = kwargs.pop("device", None)
        return await mood.play(**kwargs, device=str(device) if device not in (None, "") else None,
                               reporter=Reporter(ctx, source="mood"), tool_ctx=ctx)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}


@tool("media.search_videos", "Find videos by mood or topic: the user's library first, then YouTube results "
      "(titles + embeddable links). Calming content when the user seemed tense recently.", category="media",
      params=_schema({"query": {"type": "string", "maxLength": 120}, "mood": _MOOD,
                      "limit": {"type": "integer", "minimum": 1, "maximum": 10}}))
async def media_search_videos(ctx: ToolContext, query: str | None = None, mood: str | None = None,
                              limit: int = 6) -> dict[str, Any]:
    result = await mood_suggest(query=query, mood_word=mood, limit=limit)
    videos = result["videos"]
    local = [i for i in result["library"] if i["kind"] in ("video", "link")]
    artifacts = [{"type": "link", "url": v["url"], "title": f"▶ {v['title']}" + (f" ({v['duration']})"
                                                                                 if v.get("duration") else ""),
                  "embed_url": v["embed_url"]} for v in videos[:limit]]
    artifacts = [*({"type": "link", "url": i.get("external_url") or i["url"], "title": f"▶ {i['title']}",
                    "media_id": i["id"]} for i in local[:3]), *artifacts]
    ok = bool(videos or local)
    out = {"ok": ok, "target": result["target"], "why": result["why"], "library": local, "videos": videos,
           "artifacts": artifacts}
    if not ok:
        out["error"] = result.get("youtube_error") or "No matching videos found."
    return out


async def mood_suggest(*, query: str | None, mood_word: str | None, limit: int) -> dict[str, Any]:
    return await mood.suggestions(mood=mood_word, query=query, kind="video", youtube_limit=limit)


@tool("media.show", "Show links the user gave right here in the chat: a player for a video, a card for a page. For "
      "\"show / play / preview this link\" when no device or browser is named. Opens nothing on a device.",
      category="media",
      params=_schema({"links": {"type": "string", "minLength": 8, "maxLength": 6000,
                                "description": "the addresses, or the user's text with them"}}, ["links"]))
async def media_show(ctx: ToolContext, links: str) -> dict[str, Any]:
    """The app puts a player or a card under every address in the reply (app/services/link_previews.py), so the reply
    only has to name them."""
    urls = link_previews.links_in(links)
    if not urls:
        return {"ok": False, "error": "There is no web address in this."}
    async with get_sessionmaker()() as db:
        shown = await link_previews.switched_on(db)
    limit = LIMITS["link_previews_per_message"]
    videos = [url for url in urls if link_previews.parse_video(url)]
    if not shown:
        say = "Previews of links are switched off (Settings → Links and videos), so this is the plain link:"
    elif len(urls) > 1:
        say = "Here they are:" if len(urls) <= limit else f"Here they are, the first {limit} with a preview:"
    else:
        say = "Here is the video, press play:" if videos else "Here is the page:"
    return {"ok": True, "message": "\n\n".join([say, *urls]), "links": urls,
            "note": "Shown in the chat; nothing was opened on a device. Keep each address on a line of its own."}


@tool("media.library", "Search the user's media library (generated and uploaded images, music, videos, saved "
      "YouTube links) by text, kind or mood.", category="media",
      params=_schema({"query": {"type": "string", "maxLength": 100},
                      "kind": {"enum": ["image", "music", "video", "link"]}, "mood": _MOOD,
                      "limit": {"type": "integer", "minimum": 1, "maximum": 20}}))
async def media_library(ctx: ToolContext, query: str | None = None, kind: str | None = None, mood: str | None = None,
                        limit: int = 8) -> dict[str, Any]:
    items, more, total = await library.list_items(kind=kind, mood=mood, q=query, limit=limit)
    return {"ok": True, "items": items, "total": total, "has_more": more}


@tool("voice.speak", "Say a text aloud in the voice of the chat's character, else of the default character (Elvin "
      "Ace unless the user chose another); a cloned voice that cannot be used falls back to Elvin Ace's. The audio is "
      "saved and shown in the chat.", category="voice",
      params=_schema({"text": {"type": "string", "minLength": 1, "maxLength": voice.MAX_TTS_CHARS},
                      "character_id": {"type": "integer", "minimum": 1}}, ["text"]))
async def voice_speak(ctx: ToolContext, text: str, character_id: int | None = None) -> dict[str, Any]:
    character = (await characters_svc.get_character(character_id) if character_id
                 else await characters_svc.speaking_character(ctx.chat_id))
    if character is None:
        return {"ok": False, "error": f"character {character_id} not found"}
    cloned = character.voice_mode == "clone"
    await Reporter(ctx, source="voice").step(f"Speaking in the cloned voice of {character.name}…" if cloned
                                             else f"Speaking in the voice of {character.name}…")
    try:
        result = await voice.speak(text, character=character,
                                   fallback_voice=await characters_svc.elvin_voice() if cloned else None)
    except voice.VoiceRejected as exc:
        return {"ok": False, "error": str(exc)}
    except voice.VoiceUnavailable as exc:
        return {"ok": False, "unavailable": True, "fallback": "browser",
                "error": f"{exc} The user can press 'Speak' on the message to hear it in the browser voice."}
    ext = "wav" if result.mime == "audio/wav" else "mp3"
    who = character.name if result.engine == "clone" or not cloned else characters_svc.BUILTIN_NAME
    try:
        row = await common.store_bytes(result.audio, folder="voices", stem=f"speech-{who}", ext=ext, mime=result.mime,
                                       origin="generated", category="voices",
                                       meta={"kind": "speech", "engine": result.engine}, user_id=ctx.user_id)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    except common.MediaInputError as exc:
        return {"ok": False, "error": str(exc)}
    label = f"{who} ({'cloned voice' if result.engine == 'clone' else 'Kokoro voice'})"
    return {"ok": True, "engine": result.engine, "voice": result.voice, "note": result.note, "file_id": row.id,
            "artifacts": [{"type": "audio", "url": f"/api/voice/clips/{row.id}", "title": label, "file_id": row.id}],
            "disclaimer": "Synthetic speech - never use a cloned voice to impersonate someone."}


async def _file_allowed(ctx: ToolContext, file_id: int) -> bool:
    """A chat may only use files the user granted to it (preview dialog) or attached to one of its messages."""
    if not ctx.chat_id:
        return True
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, ctx.chat_id)
        if chat is None:
            return False
        if file_id in (chat.granted_file_ids or []):
            return True
        metas = (await db.execute(select(Message.meta).where(Message.chat_id == ctx.chat_id,
                                                             Message.role == "user"))).scalars()
        return any(file_id in ((m or {}).get("attachments") or []) for m in metas)


@tool("voice.transcribe", "Transcribe an audio file from the workspace (WAV, WebM/Opus, Ogg, MP3, FLAC; up to 25 MB) "
      "with Whisper large-v3-turbo. The file must be attached to or granted to this chat.", feature="stt",
      category="voice",
      params=_schema({"file_id": {"type": "integer", "minimum": 1},
                      "language": {"type": "string", "maxLength": 12}}, ["file_id"]))
async def voice_transcribe(ctx: ToolContext, file_id: int, language: str = "") -> dict[str, Any]:
    if not await _file_allowed(ctx, file_id):
        return {"ok": False, "needs_access": True,
                "error": "This file is not attached to or granted to this chat - ask for access first "
                         "(files.request_access)."}
    try:
        row, data = await common.read_file_bytes(file_id)
    except common.MediaInputError as exc:
        return {"ok": False, "error": str(exc)}
    await Reporter(ctx, source="voice").step(f"Transcribing {row.name} with Whisper turbo…")
    try:
        result = await voice.transcribe(data, filename=row.name, language=language)
    except voice.VoiceRejected as exc:
        if exc.status_code in (413, 415):  # over 25 MB, M4A/AAC or a video: decoded and transcribed in parts
            return await _transcribe_in_parts(ctx, row, str(exc))
        return {"ok": False, "error": str(exc)}
    except voice.VoiceUnavailable as exc:
        return {"ok": False, "unavailable": True, "error": str(exc)}
    return {"ok": True, "file_id": file_id, **result}


async def _transcribe_in_parts(ctx: ToolContext, row: Any, refused: str) -> dict[str, Any]:
    """Long or other-format audio / video: the media pipeline (app/services/media_understanding.py) decodes it, cuts
    it into parts for Whisper and keeps the timestamps (within this device's MEDIA_*_MAX_MINUTES limits)."""
    from app.services import media_understanding as mu

    try:
        result = await mu.understand_row(row, step=Reporter(ctx, source="voice").step)
    except mu.MediaError as exc:
        return {"ok": False, "error": f"{refused} {exc}"}
    said = [e for e in result["timeline"] if e["kind"] == "said"]
    if not said:
        return {"ok": False, "unavailable": result["partial"], "error": " ".join(result["notes"]) or "No speech found."}
    text = "\n".join(f"[{mu.fmt_ts(e['t'])}] {e['text']}" for e in said)
    return {"ok": True, "file_id": row.id, "text": text, "parts": len(said), "notes": result["notes"],
            "duration": (result.get("info") or {}).get("duration_s"), "engine": "whisper-large-v3-turbo (in parts)"}


@tool("mood.today", "'Tell me what to do today': a gentle day plan from the user's current mood (6-hour scope "
      "memory, invalidated when the mood improved), today's to-dos and reminders, recent chats and preferences, "
      "with calming suggestions when they are tense. Not medical advice.", category="wellbeing",
      params=_schema({}))
async def mood_today(ctx: ToolContext) -> dict[str, Any]:
    plan = await mood.today_plan(Reporter(ctx, source="mood"))
    artifacts = [{"type": "link", "url": m.get("external_url") or m.get("url"), "title": f"▶ {m['title']}"}
                 for m in plan.get("media", []) if (m.get("external_url") or m.get("url"))]
    return {**plan, "artifacts": artifacts}


@tool("characters.list", "List the user's characters (personas) and their voices (cloned or default).",
      category="voice", params=_schema({}))
async def characters_list(ctx: ToolContext) -> dict[str, Any]:
    items, _more, total = await characters_svc.list_characters(0, 50)
    return {"ok": True, "total": total,
            "items": [{"id": c["id"], "name": c["name"], "voice": c["voice_label"], "greeting": c["greeting"]}
                      for c in items]}


@tool("characters.use", "Let a character (persona + voice) speak in this chat; character = id or name, "
      "'none' to stop role-play.", category="voice",
      params=_schema({"character": {"type": ["string", "integer"]}, "chat_id": {"type": "integer", "minimum": 1}},
                     ["character"]))
async def characters_use(ctx: ToolContext, character: Any, chat_id: int | None = None) -> dict[str, Any]:
    target_chat = chat_id or ctx.chat_id
    if not target_chat:
        return {"ok": False, "error": "no chat to put the character on"}
    found: Character | None = None
    if str(character).strip().lower() not in ("none", "off", ""):
        async with get_sessionmaker()() as db:
            if str(character).isdigit():
                found = await db.get(Character, int(character))
            if found is None:
                rows = (await db.execute(select(Character))).scalars().all()
                needle = str(character).strip().lower()
                found = next((c for c in rows if c.name.lower() == needle), None) or next(
                    (c for c in rows if needle in c.name.lower()), None)
        if found is None:
            return {"ok": False, "error": f"no character called {character!r} - create one on the Characters page"}
    try:
        chat = await characters_svc.use_in_chat(found.id if found else None, target_chat, user_id=ctx.user_id)
    except characters_svc.CharacterError as exc:
        return {"ok": False, "error": str(exc)}
    if found is None:
        return {"ok": True, "chat": chat, "message": "Role-play switched off for this chat."}
    return {"ok": True, "chat": chat, "character": characters_svc.character_dict(found),
            "message": f"{found.name} now speaks in this chat" + (" with their cloned voice." if found.voice_mode ==
                                                                   "clone" else ".")}
