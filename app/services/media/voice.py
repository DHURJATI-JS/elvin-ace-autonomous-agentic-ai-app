"""Speech in and out.

* **Speech to text**: the voice server's Whisper large-v3-turbo (``POST {rt.base}/transcribe``). The runtime is
  started on demand (``get_manager().use("voice")``; ready in ~30 s, Whisper loads on the first transcription);
  requests wait a bounded time for it, otherwise they report "busy/unavailable" and the browser falls back to its
  own SpeechRecognition.
* **Text to speech** - the fallback chain used by ``POST /api/voice/speak``:
  1. the character's **cloned voice** (Chatterbox turbo, ``POST /v1/audio/speech``) when the chat/character has one,
     consent was given and the voice runtime is available;
  2. **Kokoro** (``env("KOKORO_BASE_URL")`` ``/audio/speech``; the container of docker-compose.yml, on the CPU) in the
     character's chosen Kokoro voice, or - with a short notice - in Elvin Ace's voice when a cloned voice failed;
  3. nothing -> ``VoiceUnavailable`` (HTTP 503) and the browser speaks with speechSynthesis.
* **Voice library** helpers for characters: register a sample (``POST /voices``), delete it (``DELETE /voices/{name}``
  when the server runs, else the WAV in the library folder directly - the server is never started just to delete).
* **WAV inspection** for voice samples: PCM WAV only (the browser converts recordings/uploads), length, level and
  how much of it is voiced.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import regex as re

from app.core.config import BASE_DIR, env, get_settings
from app.core.limits import LIMITS
from app.services.media import common
from app.services.model_manager import FeatureUnavailable, get_manager

logger = logging.getLogger(__name__)

MAX_TTS_CHARS = 4000
MAX_STT_BYTES = 25 * 1024 * 1024
VOICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KOKORO_VOICE_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
#: Common Kokoro voices (shown when the Kokoro server cannot be asked for its list).
KOKORO_FALLBACK_VOICES = ["af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_adam", "am_michael",
                          "am_fenrir", "bf_emma", "bf_isabella", "bm_george", "bm_lewis"]
STARTUP_WAIT_S = float(env("VOICE_STARTUP_WAIT_S", 75, float))
SPEAK_WAIT_S = float(env("VOICE_SPEAK_WAIT_S", 40, float))
REQUEST_TIMEOUT_S = 240.0
_WARM: asyncio.Task | None = None


class VoiceUnavailable(RuntimeError):
    """No engine can do this right now (the HTTP layer answers 503 so the browser falls back)."""


class VoiceBusy(VoiceUnavailable):
    """The voice runtime is still loading."""


class VoiceRejected(ValueError):
    """The voice server refused the input (bad audio, unknown voice...)."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class SpeechResult:
    audio: bytes
    mime: str
    engine: str  # clone | kokoro
    voice: str
    note: str = ""  # a short notice for the user, e.g. that Elvin Ace speaks instead of a cloned voice


# ---------------------------------------------------------------- runtime
def _done_callback(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()  # retrieved: no "exception was never retrieved" warning


async def _warm_once() -> bool:
    async with get_manager().use("voice"):
        return True


def warm_voice() -> asyncio.Task:
    """Start the voice runtime in the background (one shared task per event loop)."""
    global _WARM
    loop = asyncio.get_running_loop()
    if _WARM is None or _WARM.done() or _WARM.get_loop() is not loop:
        _WARM = loop.create_task(_warm_once(), name="voice-warm")
        _WARM.add_done_callback(_done_callback)
    return _WARM


def runtime_state() -> str:
    try:
        rt = get_manager().runtimes.get("voice")
        return rt.state if rt is not None else "stopped"
    except Exception:  # noqa: BLE001 - status only
        return "stopped"


@contextlib.asynccontextmanager
async def use_voice(wait_s: float | None = None) -> AsyncIterator[Any]:
    """The voice runtime, waiting at most ``wait_s`` seconds for it to start (VoiceBusy after that)."""
    if wait_s is not None and runtime_state() != "running":
        task = warm_voice()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        except TimeoutError as exc:
            raise VoiceBusy("The voice model is still loading - try again in a moment.") from exc
        except FeatureUnavailable as exc:
            raise VoiceUnavailable(str(exc)) from exc
    try:
        async with get_manager().use("voice") as rt:
            yield rt
    except FeatureUnavailable as exc:
        raise VoiceUnavailable(str(exc)) from exc


def _auth(rt: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {rt.key}"}


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("detail"):
            return str(body["detail"])[:300]
    except ValueError:
        pass
    return resp.text[:300] or f"HTTP {resp.status_code}"


# ---------------------------------------------------------------- speech to text
async def transcribe(data: bytes, *, filename: str = "speech.wav", language: str = "",
                     wait_s: float | None = None) -> dict[str, Any]:
    """Whisper turbo on the voice server -> {"text", "language", "duration", "engine"}."""
    status = common.feature("stt")
    if not status.get("available"):
        raise VoiceUnavailable(f"Whisper turbo is not available: {status.get('reason') or 'not configured'}")
    if not data:
        raise VoiceRejected("The recording is empty.")
    if len(data) > MAX_STT_BYTES:
        raise VoiceRejected("The audio is larger than 25 MB.", 413)
    kind = common.sniff_audio(data[:16]) or (("webm", "audio/webm") if data[:4] == b"\x1a\x45\xdf\xa3" else None)
    if kind is None or kind[0] == "m4a":
        raise VoiceRejected("Unsupported audio: send WAV, WebM/Opus, Ogg, MP3 or FLAC.", 415)
    lang = re.sub(r"[^A-Za-z-]", "", language or "")[:12]
    async with use_voice(STARTUP_WAIT_S if wait_s is None else wait_s) as rt, \
            common.runtime_client(REQUEST_TIMEOUT_S) as client:
        try:
            resp = await client.post(f"{rt.base}/transcribe", headers=_auth(rt),
                                     files={"file": (f"audio.{kind[0]}", data, kind[1])}, data={"language": lang})
        except httpx.HTTPError as exc:
            raise VoiceUnavailable(f"The voice server did not answer ({exc.__class__.__name__}).") from exc
    if resp.status_code in (413, 415, 422):
        raise VoiceRejected(_detail(resp), resp.status_code)
    if resp.status_code >= 400:
        raise VoiceUnavailable(f"Whisper failed: {_detail(resp)}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise VoiceUnavailable("The voice server answered with something that is not JSON.") from exc
    return {"text": str(body.get("text") or "").strip(), "language": body.get("language"),
            "duration": body.get("duration"), "engine": "whisper-large-v3-turbo"}


# ---------------------------------------------------------------- voice library
async def register_voice(name: str, wav: bytes, *, language: str = "en") -> dict[str, Any]:
    if not VOICE_NAME_RE.match(name):
        raise VoiceRejected("invalid voice name")
    async with use_voice(STARTUP_WAIT_S) as rt, common.runtime_client(REQUEST_TIMEOUT_S) as client:
        try:
            resp = await client.post(f"{rt.base}/voices", headers=_auth(rt),
                                     data={"voice_name": name, "language": (language or "en")[:8]},
                                     files={"voice_file": (f"{name}.wav", wav, "audio/wav")})
        except httpx.HTTPError as exc:
            raise VoiceUnavailable(f"The voice server did not answer ({exc.__class__.__name__}).") from exc
    if resp.status_code in (409, 413, 422):
        raise VoiceRejected(f"The voice library refused the sample: {_detail(resp)}", resp.status_code)
    if resp.status_code >= 400:
        raise VoiceUnavailable(f"Could not register the voice: {_detail(resp)}")
    try:
        return resp.json()
    except ValueError:
        return {"message": "voice added"}


def library_dir() -> Path:
    home = get_settings().VOICE_HOME
    return Path(home) if home else BASE_DIR / "data" / "voices"


async def delete_voice(name: str | None) -> str:
    """Remove a voice from the library. Returns how: "server", "file", "absent" or "skipped"."""
    if not name or not VOICE_NAME_RE.match(name):
        return "skipped"
    if runtime_state() == "running":
        try:
            async with use_voice(None) as rt, common.runtime_client(30.0) as client:
                resp = await client.delete(f"{rt.base}/voices/{name}", headers=_auth(rt))
            if resp.status_code < 400:
                return "server"
            if resp.status_code == 404:
                return "absent"
        except (VoiceUnavailable, httpx.HTTPError) as exc:
            logger.warning("voice server delete failed (%s); deleting the file directly", exc)
    target = library_dir() / f"{name}.wav"
    try:
        if target.is_file():
            await asyncio.to_thread(target.unlink)
            return "file"
    except OSError as exc:
        logger.warning("could not delete voice file %s: %s", target, exc)
        return "skipped"
    return "absent"


# ---------------------------------------------------------------- text to speech
def kokoro_base() -> str:
    return str(env("KOKORO_BASE_URL", "") or "").strip().rstrip("/")


def kokoro_default_voice() -> str:
    return str(env("KOKORO_DEFAULT_VOICE", "af_heart") or "af_heart")


async def kokoro_speak(text: str, voice: str | None = None) -> bytes:
    base = kokoro_base()
    if not base:
        raise VoiceUnavailable("Kokoro is not configured (KOKORO_BASE_URL)")
    chosen = voice if voice and KOKORO_VOICE_RE.match(voice) else kokoro_default_voice()
    async with common.runtime_client(90.0) as client:
        try:
            resp = await client.post(f"{base}/audio/speech", json={"model": "kokoro", "input": text, "voice": chosen,
                                                                   "response_format": "mp3", "speed": 1.0})
        except httpx.HTTPError as exc:
            raise VoiceUnavailable(f"Kokoro is not reachable ({exc.__class__.__name__})") from exc
    if resp.status_code >= 400:
        raise VoiceUnavailable(f"Kokoro answered HTTP {resp.status_code}")
    if len(resp.content) < 64 or common.sniff_audio(resp.content[:16]) is None:
        raise VoiceUnavailable("Kokoro returned no audio")
    return resp.content


async def kokoro_voices() -> tuple[list[str], bool]:
    """(voices, reachable)."""
    base = kokoro_base()
    if not base:
        return KOKORO_FALLBACK_VOICES, False
    try:
        async with common.runtime_client(8.0) as client:
            resp = await client.get(f"{base}/audio/voices")
        voices = resp.json().get("voices") if resp.status_code < 400 else None
        if isinstance(voices, list) and voices:
            names = [str(v.get("id") or v.get("name") if isinstance(v, dict) else v) for v in voices]
            return sorted({n for n in names if n and KOKORO_VOICE_RE.match(n)}), True
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    return KOKORO_FALLBACK_VOICES, False


_MD = re.compile(r"```.*?```", re.S)


def speakable(text: str) -> str:
    """Markdown -> plain words for a voice (code blocks are named, not read out)."""
    value = _MD.sub(" code block ", text or "")
    value = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = re.sub(r" ?\[\d{1,2}\]", "", value)  # "[1]" = the number of a web source: never read aloud
    value = re.sub(r"[#*_`>|~]+", " ", value)
    return " ".join(value.split())[:MAX_TTS_CHARS]


async def speak(text: str, *, character: Any = None, voice: str | None = None, wait_s: float | None = None,
                fallback_voice: str | None = None) -> SpeechResult:
    """Cloned voice -> Kokoro -> VoiceUnavailable (browser fallback). ``voice``: an explicit Kokoro voice (a test on
    the Characters page) wins over the character's own. ``fallback_voice``: the Kokoro voice that takes over when the
    cloned voice fails (Elvin Ace's); the result's ``note`` then says so."""
    words = speakable(text)
    if not words:
        raise VoiceRejected("Nothing to say.")
    notes: list[str] = []
    why = ""  # what went wrong with the cloned voice, in words for the user
    cloned = voice is None and character is not None and getattr(character, "voice_mode", "") == "clone"
    if cloned and not (getattr(character, "voice_name", None) and getattr(character, "consent", False)):
        why = "is missing"
        notes.append("the cloned voice is missing")
    elif cloned:
        status = common.feature("voice")
        if status.get("available"):
            try:
                async with use_voice(SPEAK_WAIT_S if wait_s is None else wait_s) as rt, \
                        common.runtime_client(REQUEST_TIMEOUT_S) as client:
                    resp = await client.post(f"{rt.base}/v1/audio/speech", headers=_auth(rt),
                                             json={"input": words, "voice": character.voice_name})
                if resp.status_code < 400 and common.sniff_audio(resp.content[:16]):
                    return SpeechResult(resp.content, "audio/wav", "clone", character.voice_name)
                why = "failed"
                notes.append(f"cloned voice failed: {_detail(resp)}")
            except VoiceBusy as exc:
                why = "is still loading"
                notes.append(f"cloned voice: {exc}")
            except VoiceUnavailable as exc:
                why = "is not available right now"
                notes.append(f"cloned voice: {exc}")
            except httpx.HTTPError as exc:
                why = "did not answer"
                notes.append(f"cloned voice: no answer ({exc.__class__.__name__})")
        else:
            why = "is not available right now"
            notes.append(f"voice cloning is not available ({status.get('reason')})")
    kokoro_voice = voice
    if kokoro_voice is None and character is not None and getattr(character, "voice_mode", "") == "default":
        kokoro_voice = getattr(character, "voice_name", None)
    elif cloned:
        kokoro_voice = fallback_voice
        logger.warning("cloned voice not used (%s): falling back to Kokoro", "; ".join(notes))
    note = f"{character.name}'s cloned voice {why}, so Elvin Ace's voice speaks instead." if cloned else ""
    try:
        audio = await kokoro_speak(words, kokoro_voice)
        return SpeechResult(audio, "audio/mpeg", "kokoro", kokoro_voice or kokoro_default_voice(), note)
    except VoiceUnavailable as exc:
        notes.append(str(exc))
    raise VoiceUnavailable("No server voice is available (" + "; ".join(notes) + ") - the browser voice is used.")


# ---------------------------------------------------------------- WAV samples
@dataclass
class SampleInfo:
    seconds: float
    rate: int
    channels: int
    peak: float
    rms: float
    voiced: float  # share of 30 ms frames clearly above the noise floor


def inspect_wav(data: bytes) -> SampleInfo:
    """PCM WAV -> SampleInfo. Raises VoiceRejected for anything else."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise VoiceRejected("The voice sample must be a WAV file (the page converts recordings automatically).", 415)
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            frames = w.readframes(min(w.getnframes() or len(data), len(data)))
    except (wave.Error, EOFError) as exc:
        raise VoiceRejected(f"The WAV file could not be read ({exc}).", 422) from exc
    if width != 2:
        raise VoiceRejected("The WAV must be 16-bit PCM.", 422)
    if not 8000 <= rate <= 192000 or channels not in (1, 2):
        raise VoiceRejected("Unsupported WAV format (sample rate / channels).", 422)
    samples = np.frombuffer(frames[: len(frames) - len(frames) % (2 * channels)], dtype="<i2").astype(np.float32)
    if channels == 2:
        samples = samples.reshape(-1, 2).mean(axis=1)
    samples /= 32768.0
    seconds = len(samples) / float(rate)
    if not len(samples):
        return SampleInfo(0.0, rate, channels, 0.0, 0.0, 0.0)
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples ** 2)))
    hop = max(1, int(rate * 0.03))
    usable = len(samples) - len(samples) % hop
    voiced = 0.0
    if usable >= hop:
        frame_rms = np.sqrt(np.mean(samples[:usable].reshape(-1, hop) ** 2, axis=1))
        floor = max(float(np.percentile(frame_rms, 10)), 1e-4)
        voiced = float(np.mean(frame_rms > max(floor * 3.0, 0.01)))
    return SampleInfo(round(seconds, 2), rate, channels, round(peak, 4), round(rms, 4), round(voiced, 3))


def check_sample(info: SampleInfo) -> None:
    """Length and level rules for a cloning sample (LIMITS voice_sample_min_s / _max_s)."""
    low, high = LIMITS["voice_sample_min_s"], LIMITS["voice_sample_max_s"]
    if info.seconds <= low:
        raise VoiceRejected(f"The sample is {info.seconds:.1f} s - it must be longer than {low} s "
                            f"(8-15 s of clear speech works best).", 422)
    if info.seconds > high + 0.3:
        raise VoiceRejected(f"The sample is {info.seconds:.1f} s - use at most {high} s.", 422)
    if info.peak < 0.02 or info.rms < 0.003:
        raise VoiceRejected("The sample is (almost) silent - check the microphone and record again.", 422)
    if info.voiced < 0.25:
        raise VoiceRejected("Too little speech in the sample - speak continuously for most of the recording.", 422)


def words_in(text: str) -> int:
    return len(re.findall(r"\p{L}[\p{L}'-]*", text or ""))
