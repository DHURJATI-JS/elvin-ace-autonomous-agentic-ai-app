"""Characters: a persona (system prompt), a greeting, an avatar and a voice - the default Kokoro voice or a voice
cloned from a 5-20 s sample.

**Elvin Ace** is the built-in character: created (and repaired) at startup and whenever it is needed, never deleted,
not counted against ``characters_total``; only its voice can be changed (a soft female Kokoro voice, ``BUILTIN_VOICE``).

**The default character** (``Character.active``: exactly one row) speaks in every chat that has no character of its own;
it is chosen on the Characters page ("Use in all chats"). Elvin Ace takes over when the chosen one is deleted, and its
voice also takes over when a cloned voice cannot be used (:func:`elvin_voice`).

Cloning a voice (explicit consent required, checked on the server):

1. the sample must be a 16-bit PCM WAV (the browser converts recordings / uploads) longer than
   LIMITS["voice_sample_min_s"] and at most LIMITS["voice_sample_max_s"] seconds, not silent, mostly voiced;
2. it is virus-scanned like every upload (fail closed when ClamAV is enabled but unreachable);
3. **Whisper turbo** transcribes it: no recognisable speech -> refused; the transcript is stored (encrypted);
4. it is registered in the voice server's library (``POST /voices``) under a random-suffixed name;
5. the sample is kept in the workspace ``voices/`` folder; the character row stores name, seconds, transcript.

Deleting a character removes its voice from the library, deletes the sample and the avatar, and detaches it from
every chat that used it (the UI asks first in a dialog).
"""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.limits import LIMITS, LimitExceeded
from app.db.session import get_sessionmaker
from app.models.chat import Chat
from app.models.media import Character
from app.models.system import AppSetting
from app.services.media import common, voice
from app.services.media.common import MediaInputError
from app.services.media.library import UploadRefused, scan_upload
from app.services.realtime import sync
from app.services.startup import on_startup

logger = logging.getLogger(__name__)

NAME_MAX = 80
PERSONA_MAX = 4000
GREETING_MAX = 400
MIN_TRANSCRIPT_WORDS = 3
CONSENT_TEXT = ("I am the speaker in this sample, or I have the speaker's explicit permission to clone their voice. "
                "I will not use it to impersonate anyone.")

BUILTIN_KEY = "characters.builtin_id"  # AppSetting: the row id of the built-in character
BUILTIN_NAME = "Elvin Ace"
BUILTIN_VOICE = "af_heart"  # Kokoro's best-graded voice: soft, warm, female (American English)
BUILTIN_GREETING = "Hi, I'm Elvin Ace. What can I help you with today?"
BUILTIN_PERSONA = (
    "You are Elvin Ace, the assistant of this app: capable and proactive, warm and calm. Work out what the user "
    "actually wants and help them get it. Lead with the answer or the outcome, keep it concise and practical, and use "
    "plain, friendly language. Be honest: say when you are not sure, never claim something you did not do, and never "
    "invent facts, links or figures. Be gentle with personal, health and emotional topics, and ask before anything "
    "risky. When corrected, accept it in one short sentence and do better.")
BUILTIN_DELETE = "Elvin Ace is built in and cannot be deleted. You can change or reset its voice instead."
BUILTIN_FIXED = "Elvin Ace is built in: only its voice can be changed. Create a character for another persona."


class CharacterError(MediaInputError):
    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def is_builtin(c: Character | None) -> bool:
    """Is this the built-in Elvin Ace? (Its id is known once :func:`ensure_builtin` ran: startup, list, speech.)"""
    return c is not None and c.id is not None and c.id == _BUILTIN["id"]


def character_dict(c: Character) -> dict[str, Any]:
    builtin = is_builtin(c)
    return {
        "id": c.id, "name": c.name, "persona": c.persona, "greeting": c.greeting or "",
        "builtin": builtin, "is_default": bool(c.active),
        "avatar_url": f"/api/characters/{c.id}/avatar" if c.avatar_file_id or builtin else None,
        "voice_mode": c.voice_mode, "voice_name": c.voice_name if c.voice_mode == "default" else None,
        "voice_label": ("Cloned voice" if c.voice_mode == "clone" and c.voice_name
                        else f"Kokoro · {c.voice_name or voice.kokoro_default_voice()}"),
        "cloned": c.voice_mode == "clone" and bool(c.voice_name),
        "voice_seconds": round(c.voice_seconds or 0.0, 1), "voice_transcript": c.voice_transcript or "",
        "sample_url": f"/api/characters/{c.id}/sample" if c.voice_sample_file_id else None,
        "consent": bool(c.consent),
        "created_at": common.iso_utc(c.created_at),
        "updated_at": common.iso_utc(c.updated_at),
    }


def _clean_fields(name: str, persona: str, greeting: str) -> tuple[str, str, str]:
    name = common.clean_text(name, NAME_MAX + 1)
    persona = (persona or "").strip()
    greeting = common.clean_text(greeting, GREETING_MAX + 1)
    if not name:
        raise CharacterError("Give the character a name.")
    if len(name) > NAME_MAX:
        raise CharacterError(f"The name can have at most {NAME_MAX} characters.")
    if len(persona) < 10:
        raise CharacterError("Describe the persona in a sentence or two (who they are, how they talk).")
    if len(persona) > PERSONA_MAX:
        raise CharacterError(f"The persona can have at most {PERSONA_MAX} characters.")
    if len(greeting) > GREETING_MAX:
        raise CharacterError(f"The greeting can have at most {GREETING_MAX} characters.")
    return name, persona, greeting


def _kokoro_voice(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not voice.KOKORO_VOICE_RE.match(value):
        raise CharacterError("Unknown Kokoro voice name.")
    return value


async def _store_avatar(data: bytes, name: str, user_id: int | None) -> int:
    """Validate, scan and RE-ENCODE the avatar (strips metadata and anything hidden in the file)."""
    if len(data) > common.AVATAR_MAX_MB * 1024 * 1024:
        raise CharacterError(f"The avatar is larger than {common.AVATAR_MAX_MB} MB.", 413)
    if common.sniff_image(data[:16]) is None:
        raise CharacterError("The avatar must be a PNG, JPEG, GIF or WebP image.", 415)
    verdict = await scan_upload(data)
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((512, 512))
            img = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
    except Exception as exc:
        raise CharacterError("The avatar image could not be read.") from exc
    row = await common.store_bytes(out.getvalue(), folder="images", stem=f"avatar-{name}", ext="png",
                                   mime="image/png", origin="upload", scan_status=verdict,
                                   meta={"kind": "avatar"}, user_id=user_id)
    return row.id


async def prepare_clone(sample: bytes, *, name: str, consent: bool) -> dict[str, Any]:
    """Validate + transcribe + register a voice sample. Returns what the character row needs (no DB writes)."""
    if not consent:
        raise CharacterError("Voice cloning needs your explicit consent: tick the box to confirm you are the speaker "
                             "or have their permission.")
    status = common.feature("voice")
    if not status.get("available"):
        raise CharacterError(f"Voice cloning is not available: {status.get('reason') or 'not configured'}. "
                             "Use the default Kokoro voice instead.", 503)
    if not sample:
        raise CharacterError("Record or upload a voice sample first.")
    try:
        info = voice.inspect_wav(sample)
        voice.check_sample(info)
    except voice.VoiceRejected as exc:
        raise CharacterError(str(exc), exc.status_code) from exc
    try:
        verdict = await scan_upload(sample)
    except UploadRefused as exc:
        raise CharacterError(str(exc), exc.status_code) from exc
    try:
        heard = await voice.transcribe(sample, filename="sample.wav", wait_s=voice.STARTUP_WAIT_S)
    except voice.VoiceRejected as exc:
        raise CharacterError(f"Whisper could not read the sample: {exc}", exc.status_code) from exc
    except voice.VoiceUnavailable as exc:
        raise CharacterError(f"Whisper turbo is not available to check the sample: {exc}", 503) from exc
    transcript = heard.get("text") or ""
    if voice.words_in(transcript) < MIN_TRANSCRIPT_WORDS:
        raise CharacterError("Whisper turbo heard no clear speech in the sample. Read a few full sentences in a quiet "
                             "room and try again.")
    voice_name = f"elvin-{common.slug(name, 30)}-{secrets.token_hex(3)}"
    try:
        await voice.register_voice(voice_name, sample, language=str(heard.get("language") or "en"))
    except voice.VoiceRejected as exc:
        raise CharacterError(str(exc), exc.status_code) from exc
    except voice.VoiceUnavailable as exc:
        raise CharacterError(f"The voice library is not reachable: {exc}", 503) from exc
    return {"voice_name": voice_name, "transcript": transcript[:2000], "seconds": info.seconds,
            "language": heard.get("language"), "scan_status": verdict}


# ---------------------------------------------------------------- the built-in character and the default one
#: The built-in character's id, refreshed by every ensure_builtin() (the database row is what counts).
_BUILTIN: dict[str, int | None] = {"id": None}


def _stored_id(setting: AppSetting | None) -> int:
    value = setting.value if setting is not None else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _needs_repair(c: Character) -> bool:
    return (c.name != BUILTIN_NAME or c.persona != BUILTIN_PERSONA or c.greeting != BUILTIN_GREETING
            or c.avatar_file_id is not None or c.voice_mode not in ("default", "clone") or not c.voice_name)


def _repair(c: Character) -> None:
    """Put back what makes Elvin Ace Elvin Ace. The voice is the user's choice: only a missing one is restored."""
    c.name, c.persona, c.greeting, c.avatar_file_id = BUILTIN_NAME, BUILTIN_PERSONA, BUILTIN_GREETING, None
    if c.voice_mode not in ("default", "clone") or not c.voice_name:
        c.voice_mode, c.voice_name = "default", BUILTIN_VOICE


async def ensure_builtin() -> Character:
    """The built-in Elvin Ace: created when missing, repaired when changed, the default character when no other one
    is. Cheap when nothing is wrong (three small reads), so everything that needs it simply calls it."""
    async with get_sessionmaker()() as db:
        character = await db.get(Character, _stored_id(await db.get(AppSetting, BUILTIN_KEY)))
        active = list((await db.execute(select(Character.id).where(Character.active.is_(True)))).scalars())
    if character is not None and len(active) == 1 and not _needs_repair(character):
        _BUILTIN["id"] = character.id
        return character
    for attempt in range(4):
        try:
            character = await _fix_builtin()
            break
        except (IntegrityError, OperationalError):  # another request is making it at this very moment: use that one
            if attempt == 3:
                raise
            await asyncio.sleep(0.1 * (attempt + 1))
    _BUILTIN["id"] = character.id
    return character


async def _fix_builtin() -> Character:
    """Create or repair the built-in row, and make it the default character when no row (or more than one) is."""
    async with get_sessionmaker()() as db:
        # PostgreSQL: the row lock makes two processes repair one after the other (the key's uniqueness does it when
        # there is no row yet; SQLite has one writer anyway)
        setting = (await db.execute(select(AppSetting).where(AppSetting.key == BUILTIN_KEY)
                                    .with_for_update())).scalar_one_or_none()
        character = await db.get(Character, _stored_id(setting))
        if character is None:
            character = Character()
            _repair(character)
            db.add(character)
            await db.flush()
            if setting is None:
                db.add(AppSetting(key=BUILTIN_KEY, value=character.id))
            else:
                setting.value = character.id
        elif _needs_repair(character):
            _repair(character)
        chosen = list((await db.execute(select(Character.id).where(Character.active.is_(True))
                                        .order_by(Character.id))).scalars())
        keep = next((i for i in chosen if i != character.id), character.id)  # the user's choice wins over Elvin Ace
        if chosen != [keep]:
            await db.execute(update(Character).where(Character.active.is_(True), Character.id != keep)
                             .values(active=False))
            await db.execute(update(Character).where(Character.id == keep).values(active=True))
            character.active = keep == character.id
        await db.commit()
        return character


@on_startup
async def _builtin_at_startup(settings: Any) -> None:
    await ensure_builtin()


async def default_character() -> Character:
    """Who speaks in every chat without its own character: the one chosen on the Characters page, else Elvin Ace."""
    builtin = await ensure_builtin()
    if builtin.active:
        return builtin
    async with get_sessionmaker()() as db:
        chosen = (await db.execute(select(Character).where(Character.active.is_(True)).limit(1))).scalars().first()
    return chosen or builtin


async def speaking_character(chat_id: int | None) -> Character:
    """Whose voice speaks in this chat: the chat's own character, else the default one."""
    return await character_for_chat(chat_id) or await default_character()


async def elvin_voice() -> str:
    """Elvin Ace's Kokoro voice: what speaks when a cloned voice is not available or fails."""
    builtin = await ensure_builtin()
    return builtin.voice_name if builtin.voice_mode == "default" and builtin.voice_name else BUILTIN_VOICE


async def set_default(character_id: int, *, user_id: int | None) -> dict[str, Any]:
    """"Use in all chats": from now on every chat without its own character speaks in this character's voice."""
    await ensure_builtin()
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            raise CharacterError("Character not found.", 404)
        previous = list((await db.execute(select(Character).where(Character.active.is_(True),
                                                                  Character.id != character_id))).scalars())
        for other in previous:
            other.active = False
        character.active = True
        await db.commit()
        data = character_dict(character)
        before = [character_dict(other) for other in previous]
    for other in before:
        await sync(user_id, "character", "update", other["id"], other)
    await sync(user_id, "character", "update", character_id, data)
    return data


async def _builtin_row(db: Any, character_id: int) -> bool:
    """Is this row the built-in character? Asks the database (not this process's memory), before every change."""
    return character_id == _stored_id(await db.get(AppSetting, BUILTIN_KEY))


async def _custom_count(db: Any) -> int:
    """The user's own characters (the built-in one does not count against ``characters_total``)."""
    builtin_id = _stored_id(await db.get(AppSetting, BUILTIN_KEY))
    return int((await db.execute(select(func.count()).select_from(Character).where(Character.id != builtin_id)))
               .scalar_one())


async def custom_count() -> int:
    """How many of the ``characters_total`` characters the user has."""
    async with get_sessionmaker()() as db:
        return await _custom_count(db)


_count = custom_count


async def create_character(*, name: str, persona: str, greeting: str = "", voice_mode: str = "default",
                           kokoro_voice: str | None = None, consent: bool = False, avatar: bytes | None = None,
                           sample: bytes | None = None, user_id: int | None = None) -> dict[str, Any]:
    name, persona, greeting = _clean_fields(name, persona, greeting)
    if voice_mode not in ("default", "clone"):
        raise CharacterError("voice_mode must be 'default' or 'clone'.")
    if await _count() >= LIMITS["characters_total"]:
        raise LimitExceeded("characters_total", LIMITS["characters_total"], "characters")
    kokoro = _kokoro_voice(kokoro_voice) if voice_mode == "default" else None
    clone: dict[str, Any] | None = None
    sample_file_id = avatar_file_id = None
    notice = ""
    try:
        if voice_mode == "clone":
            try:
                clone = await prepare_clone(sample or b"", name=name, consent=consent)
            except CharacterError as exc:
                if exc.status_code != 503:  # a bad sample or no consent: the user can fix that right away
                    raise
                # the voice server cannot clone right now: saved anyway, with Elvin Ace's voice (the sample is not kept)
                voice_mode, kokoro = "default", await elvin_voice()
                notice = (f"The voice could not be cloned ({str(exc).rstrip('.')}). {name} speaks with Elvin Ace's "
                          "voice for now - edit the character to try again.")
        if avatar:
            avatar_file_id = await _store_avatar(avatar, name, user_id)
        if clone:
            row = await common.store_bytes(sample or b"", folder="voices", stem=clone["voice_name"], ext="wav",
                                           mime="audio/wav", origin="upload", category="voices",
                                           scan_status=clone["scan_status"], meta={"kind": "voice-sample"},
                                           user_id=user_id)
            sample_file_id = row.id
        async with get_sessionmaker()() as db:
            if await _custom_count(db) >= LIMITS["characters_total"]:
                raise LimitExceeded("characters_total", LIMITS["characters_total"], "characters")
            character = Character(name=name, persona=persona, greeting=greeting, avatar_file_id=avatar_file_id,
                                  voice_mode=voice_mode, voice_name=clone["voice_name"] if clone else kokoro,
                                  voice_sample_file_id=sample_file_id,
                                  voice_transcript=clone["transcript"] if clone else None,
                                  voice_seconds=float(clone["seconds"]) if clone else 0.0,
                                  consent=bool(consent) if clone else False)
            db.add(character)
            await db.commit()
            data = character_dict(character)
        if notice:
            data["voice_notice"] = notice
    except BaseException:
        # compensate: nothing half-made stays behind
        if clone:
            await voice.delete_voice(clone["voice_name"])
        await common.delete_workspace_file(sample_file_id, user_id=user_id)
        await common.delete_workspace_file(avatar_file_id, user_id=user_id)
        raise
    await sync(user_id, "character", "create", data["id"], data)
    return data


async def get_character(character_id: int | None) -> Character | None:
    if not character_id:
        return None
    async with get_sessionmaker()() as db:
        return await db.get(Character, int(character_id))


async def list_characters(offset: int = 0, limit: int = 30, q: str = "") -> tuple[list[dict[str, Any]], bool, int]:
    """(page, has more, total) - the built-in Elvin Ace first, then by name."""
    await ensure_builtin()
    async with get_sessionmaker()() as db:
        rows = list((await db.execute(select(Character).order_by(Character.name, Character.id))).scalars())
    rows.sort(key=lambda r: not is_builtin(r))  # stable: the others keep their order
    if q:
        needle = q.lower()
        rows = [r for r in rows if needle in r.name.lower()]
    return [character_dict(r) for r in rows[offset:offset + limit]], len(rows) > offset + limit, len(rows)


async def update_character(character_id: int, changes: dict[str, Any], *, user_id: int | None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            raise CharacterError("Character not found.", 404)
        builtin = await _builtin_row(db, character_id)
        if builtin and any(
                changes.get(f) is not None and str(changes[f]).strip() != getattr(character, f)
                for f in ("name", "persona", "greeting")):
            raise CharacterError(BUILTIN_FIXED, 403)
        name, persona, greeting = _clean_fields(
            changes.get("name") if changes.get("name") is not None else character.name,
            changes.get("persona") if changes.get("persona") is not None else character.persona,
            changes.get("greeting") if changes.get("greeting") is not None else character.greeting)
        character.name, character.persona, character.greeting = name, persona, greeting
        if "kokoro_voice" in changes and character.voice_mode == "default":
            character.voice_name = _kokoro_voice(changes.get("kokoro_voice")) or (
                BUILTIN_VOICE if builtin else None)  # "" = back to the standard voice
        await db.commit()
        data = character_dict(character)
    await sync(user_id, "character", "update", character_id, data)
    return data


async def set_avatar(character_id: int, avatar: bytes, *, user_id: int | None) -> dict[str, Any]:
    character = await get_character(character_id)
    if character is None:
        raise CharacterError("Character not found.", 404)
    async with get_sessionmaker()() as db:
        if await _builtin_row(db, character_id):
            raise CharacterError(BUILTIN_FIXED, 403)
    new_id = await _store_avatar(avatar, character.name, user_id)
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            await common.delete_workspace_file(new_id, user_id=user_id)
            raise CharacterError("Character not found.", 404)
        old_id, character.avatar_file_id = character.avatar_file_id, new_id
        await db.commit()
        data = character_dict(character)
    await common.delete_workspace_file(old_id, user_id=user_id)
    await sync(user_id, "character", "update", character_id, data)
    return data


async def set_clone(character_id: int, sample: bytes, *, consent: bool, user_id: int | None) -> dict[str, Any]:
    """Clone (or re-clone) the voice of an existing character."""
    character = await get_character(character_id)
    if character is None:
        raise CharacterError("Character not found.", 404)
    try:
        clone = await prepare_clone(sample, name=character.name, consent=consent)
    except CharacterError as exc:
        if exc.status_code != 503:
            raise
        raise CharacterError(f"{str(exc).rstrip('.')}. {character.name} keeps the current voice.", 503) from exc
    try:
        row = await common.store_bytes(sample, folder="voices", stem=clone["voice_name"], ext="wav", mime="audio/wav",
                                       origin="upload", category="voices", scan_status=clone["scan_status"],
                                       meta={"kind": "voice-sample"}, user_id=user_id)
    except BaseException:
        await voice.delete_voice(clone["voice_name"])
        raise
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            await voice.delete_voice(clone["voice_name"])
            await common.delete_workspace_file(row.id, user_id=user_id)
            raise CharacterError("Character not found.", 404)
        old_name = character.voice_name if character.voice_mode == "clone" else None
        old_sample = character.voice_sample_file_id
        character.voice_mode = "clone"
        character.voice_name = clone["voice_name"]
        character.voice_sample_file_id = row.id
        character.voice_transcript = clone["transcript"]
        character.voice_seconds = float(clone["seconds"])
        character.consent = True
        await db.commit()
        data = character_dict(character)
    if old_name:
        await voice.delete_voice(old_name)
    await common.delete_workspace_file(old_sample, user_id=user_id)
    await sync(user_id, "character", "update", character_id, data)
    return data


async def remove_clone(character_id: int, *, user_id: int | None) -> dict[str, Any]:
    """Back to the default Kokoro voice (Elvin Ace: its own): the cloned voice and its sample are deleted."""
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            raise CharacterError("Character not found.", 404)
        old_name = character.voice_name if character.voice_mode == "clone" else None
        old_sample = character.voice_sample_file_id
        character.voice_mode = "default"
        character.voice_name = BUILTIN_VOICE if await _builtin_row(db, character_id) else None
        character.voice_sample_file_id = None
        character.voice_transcript = None
        character.voice_seconds = 0.0
        character.consent = False
        await db.commit()
        data = character_dict(character)
    removed = await voice.delete_voice(old_name) if old_name else "skipped"
    await common.delete_workspace_file(old_sample, user_id=user_id)
    await sync(user_id, "character", "update", character_id, data)
    return {**data, "voice_removed": removed}


async def delete_character(character_id: int, *, user_id: int | None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        character = await db.get(Character, character_id)
        if character is None:
            raise CharacterError("Character not found.", 404)
        if await _builtin_row(db, character_id):
            raise CharacterError(BUILTIN_DELETE, 403)
        voice_name = character.voice_name if character.voice_mode == "clone" else None
        files = [character.voice_sample_file_id, character.avatar_file_id]
        chat_ids = list((await db.execute(select(Chat.id).where(Chat.character_id == character_id))).scalars())
        await db.execute(update(Chat).where(Chat.character_id == character_id).values(character_id=None))
        await db.delete(character)
        await db.commit()
    await ensure_builtin()  # when the deleted one spoke in all chats, Elvin Ace takes over
    removed = await voice.delete_voice(voice_name) if voice_name else "skipped"
    for file_id in files:
        await common.delete_workspace_file(file_id, user_id=user_id)
    for chat_id in chat_ids:
        await sync(user_id, "chat", "update", chat_id, {"id": chat_id, "character_id": None})
    await sync(user_id, "character", "delete", character_id)
    return {"ok": True, "voice_removed": removed, "chats_detached": len(chat_ids)}


async def character_for_chat(chat_id: int | None) -> Character | None:
    if not chat_id:
        return None
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, int(chat_id))
        if chat is None or not chat.character_id:
            return None
        return await db.get(Character, chat.character_id)


async def use_in_chat(character_id: int | None, chat_id: int, *, user_id: int | None) -> dict[str, Any]:
    """Attach (or with None detach) a character to a chat - same effect as PATCH /api/chats/{id} set_character."""
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        if chat is None:
            raise CharacterError("Chat not found.", 404)
        if character_id is not None and await db.get(Character, character_id) is None:
            raise CharacterError("Character not found.", 404)
        chat.character_id = character_id
        await db.commit()
        from app.services.chat_service import chat_dict

        data = chat_dict(chat)
    await sync(user_id, "chat", "update", chat_id, data)
    return data
