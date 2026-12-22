"""Speech in/out: POST /api/voice/speak fallback chain (cloned voice -> Kokoro -> 503 for the browser voice),
POST /api/voice/transcribe (Whisper turbo; 503 when unavailable so the browser falls back to SpeechRecognition),
status / warm / Kokoro voices, and the voice tools."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.conftest import api_headers
from tests.test_media_generation import FakeRuntimes, disable_llm, mp3_bytes, speech_wav, tool_ctx


@pytest.fixture(autouse=True)
def _llm_down_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model needed here."""
    disable_llm(monkeypatch)


WAV_24K = speech_wav(1.0)


def make_clone_character(name: str = "Echo") -> int:
    """A character row with a cloned voice (as if created through the page)."""
    from app.db.session import get_sessionmaker
    from app.models.media import Character

    async def go() -> int:
        async with get_sessionmaker()() as db:
            c = Character(name=name, persona="A calm narrator who speaks slowly.", greeting="Hello there.",
                          voice_mode="clone", voice_name="elvin-echo-abc123", consent=True, voice_seconds=8.0)
            db.add(c)
            await db.commit()
            return c.id

    return asyncio.run(go())


def kokoro_mock(rt: FakeRuntimes, monkeypatch, *, status: int = 200) -> list[dict]:
    monkeypatch.setenv("KOKORO_BASE_URL", "http://kokoro.test/v1")
    monkeypatch.setenv("KOKORO_DEFAULT_VOICE", "af_heart")
    bodies: list[dict] = []

    def speech(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, text="down")
        return httpx.Response(200, content=mp3_bytes(), headers={"content-type": "audio/mpeg"})

    rt.route("POST", "kokoro.test", "/v1/audio/speech", speech)
    rt.route("GET", "kokoro.test", "/v1/audio/voices",
             lambda r: httpx.Response(200, json={"voices": ["af_heart", "bm_george", "bad voice!"]}))
    return bodies


def clone_speech_mock(rt: FakeRuntimes, *, status: int = 200) -> list[dict]:
    bodies: list[dict] = []

    def speech(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer key-voice"
        bodies.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"detail": "unknown voice 'x'"})
        return httpx.Response(200, content=WAV_24K, headers={"content-type": "audio/wav"})

    rt.route("POST", "voice.test", "/v1/audio/speech", speech)
    return bodies


# ------------------------------------------------------------------------------------------------ speak
def test_speak_503_when_no_server_voice(auth_client):
    r = auth_client.post("/api/voice/speak", json={"text": "Hello"}, headers=api_headers(auth_client))
    assert r.status_code == 503 and "browser voice" in r.json()["detail"]


def test_speak_with_kokoro(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=())
    bodies = kokoro_mock(rt, monkeypatch)
    r = auth_client.post("/api/voice/speak", json={"text": "## Hello **world**\n```py\nprint(1)\n```"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert r.headers["x-voice-engine"] == "kokoro" and r.headers["x-voice-name"] == "af_heart"
    assert r.content.startswith(b"ID3")
    assert bodies[0]["voice"] == "af_heart" and bodies[0]["model"] == "kokoro"
    assert "print(1)" not in bodies[0]["input"] and "code block" in bodies[0]["input"]  # markdown made speakable


def test_speak_with_cloned_voice_of_the_chat_character(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    clone_bodies = clone_speech_mock(rt)
    kokoro_mock(rt, monkeypatch)
    character_id = make_clone_character("Echo")
    h = api_headers(auth_client)
    chat_id = auth_client.post("/api/chats", json={"title": "with Echo"}, headers=h).json()["id"]
    auth_client.patch(f"/api/chats/{chat_id}", json={"set_character": True, "character_id": character_id},
                      headers=api_headers(auth_client))
    r = auth_client.post("/api/voice/speak", json={"text": "Good evening.", "chat_id": chat_id},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.headers["x-voice-engine"] == "clone"
    assert r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF"
    assert clone_bodies[0] == {"input": "Good evening.", "voice": "elvin-echo-abc123"}
    # explicit character id works too
    r = auth_client.post("/api/voice/speak", json={"text": "Hi", "character_id": character_id},
                         headers=api_headers(auth_client))
    assert r.headers["x-voice-engine"] == "clone"
    assert auth_client.post("/api/voice/speak", json={"text": "Hi", "character_id": 987654},
                            headers=api_headers(auth_client)).status_code == 404


def test_speak_falls_back_to_kokoro_when_the_clone_fails(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    clone_speech_mock(rt, status=404)
    kokoro_mock(rt, monkeypatch)
    character_id = make_clone_character("Broken")
    r = auth_client.post("/api/voice/speak", json={"text": "Hello", "character_id": character_id},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.headers["x-voice-engine"] == "kokoro"
    assert "cloned voice failed" in r.headers["x-voice-note"]


def test_speak_clone_unavailable_and_kokoro_down_is_503(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=())  # voice runtime not installed
    kokoro_mock(rt, monkeypatch, status=500)
    character_id = make_clone_character("Silent")
    r = auth_client.post("/api/voice/speak", json={"text": "Hello", "character_id": character_id},
                         headers=api_headers(auth_client))
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "voice cloning is not available" in detail and "Kokoro answered HTTP 500" in detail


def test_speak_validation(auth_client):
    h = api_headers(auth_client)
    assert auth_client.post("/api/voice/speak", json={"text": ""}, headers=h).status_code == 422
    assert auth_client.post("/api/voice/speak", json={"text": "hi", "voice": "../evil"},
                            headers=api_headers(auth_client)).status_code == 422
    assert auth_client.post("/api/voice/speak", json={"text": "```\n```"},
                            headers=api_headers(auth_client)).status_code in (422, 503)


# ------------------------------------------------------------------------------------------------ transcribe
def test_transcribe_503_when_whisper_unavailable(auth_client):
    r = auth_client.post("/api/voice/transcribe", files={"file": ("speech.wav", speech_wav(2.0), "audio/wav")},
                         headers=api_headers(auth_client))
    assert r.status_code == 503 and "Whisper turbo is not available" in r.json()["detail"]


def test_transcribe_with_whisper(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    sent: list[httpx.Request] = []

    def transcribe(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"text": " Remind me to call Priya at five. ", "language": "en",
                                         "duration": 2.0})

    rt.route("POST", "voice.test", "/transcribe", transcribe)
    r = auth_client.post("/api/voice/transcribe", files={"file": ("speech.wav", speech_wav(2.0), "audio/wav")},
                         data={"language": "en"}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "Remind me to call Priya at five.", "language": "en", "duration": 2.0,
                        "engine": "whisper-large-v3-turbo"}
    assert sent[0].headers["authorization"] == "Bearer key-voice"
    assert b'name="file"' in sent[0].content and b"RIFF" in sent[0].content
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 200  # browsers record WebM/Opus: passed through as is
    assert auth_client.post("/api/voice/transcribe", files={"file": ("rec.webm", webm, "audio/webm")},
                            headers=api_headers(auth_client)).status_code == 200


def test_transcribe_rejects_bad_audio(auth_client, monkeypatch):
    from app.services.media import voice

    FakeRuntimes(monkeypatch, features=("voice", "stt"))
    r = auth_client.post("/api/voice/transcribe", files={"file": ("x.bin", b"not audio at all" * 10, "audio/wav")},
                         headers=api_headers(auth_client))
    assert r.status_code == 415
    mp4 = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 100  # Safari's AAC: the voice server cannot decode it
    assert auth_client.post("/api/voice/transcribe", files={"file": ("a.m4a", mp4, "audio/mp4")},
                            headers=api_headers(auth_client)).status_code == 415
    monkeypatch.setattr(voice, "MAX_STT_BYTES", 1000)
    assert auth_client.post("/api/voice/transcribe", files={"file": ("big.wav", speech_wav(1.0), "audio/wav")},
                            headers=api_headers(auth_client)).status_code == 413


def test_transcribe_voice_server_error_maps_to_503(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    rt.route("POST", "voice.test", "/transcribe", lambda r: httpx.Response(500, json={"detail": "GPU lost"}))
    r = auth_client.post("/api/voice/transcribe", files={"file": ("s.wav", speech_wav(1.0), "audio/wav")},
                         headers=api_headers(auth_client))
    assert r.status_code == 503 and "GPU lost" in r.json()["detail"]


def test_transcribe_busy_runtime_is_503(auth_client, monkeypatch):
    """The voice runtime still loading after the wait: 503 (the browser recognises speech itself)."""
    import contextlib

    from app.services.media import voice
    from app.services.model_manager import MANAGER

    FakeRuntimes(monkeypatch, features=("voice", "stt"))

    @contextlib.asynccontextmanager
    async def slow_use(name):
        await asyncio.sleep(5)
        yield None

    monkeypatch.setattr(MANAGER, "use", slow_use)
    monkeypatch.setattr(voice, "STARTUP_WAIT_S", 0.05)
    r = auth_client.post("/api/voice/transcribe", files={"file": ("s.wav", speech_wav(1.0), "audio/wav")},
                         headers=api_headers(auth_client))
    assert r.status_code == 503 and "still loading" in r.json()["detail"]


# ------------------------------------------------------------------------------------------------ status / misc
def test_status_warm_and_kokoro_voices(auth_client, monkeypatch):
    h = api_headers(auth_client)
    status = auth_client.get("/api/voice/status", headers=h).json()
    assert status["stt"]["available"] is False and status["limits"]["sample_min_s"] == 5
    assert auth_client.post("/api/voice/warm", json={}, headers=api_headers(auth_client)).json()["state"] == \
        "unavailable"
    voices = auth_client.get("/api/voice/kokoro-voices", headers=h).json()
    assert voices["reachable"] is False and "af_heart" in voices["voices"]
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    kokoro_mock(rt, monkeypatch)
    voices = auth_client.get("/api/voice/kokoro-voices", headers=h).json()
    assert voices["reachable"] is True and voices["voices"] == ["af_heart", "bm_george"]
    assert auth_client.post("/api/voice/warm", json={}, headers=api_headers(auth_client)).json()["state"] in (
        "starting", "running")
    assert auth_client.get("/api/voice/status", headers={"accept": "application/json"}).status_code == 200


def test_voice_api_requires_login(client):
    assert client.get("/api/voice/status", headers={"accept": "application/json"}).status_code == 401


# ------------------------------------------------------------------------------------------------ tools
def test_voice_speak_tool_saves_a_clip(auth_client, monkeypatch):
    from app.skills import tools

    rt = FakeRuntimes(monkeypatch, features=())
    kokoro_mock(rt, monkeypatch)
    res = asyncio.run(tools.call("voice.speak", tool_ctx(user_id=1), {"text": "Your build passed."}))
    assert res["ok"] and res["engine"] == "kokoro" and res["artifacts"][0]["type"] == "audio"
    clip = auth_client.get(res["artifacts"][0]["url"])
    assert clip.status_code == 200 and clip.content.startswith(b"ID3")
    unavailable = FakeRuntimes(monkeypatch, features=())
    monkeypatch.delenv("KOKORO_BASE_URL")
    _ = unavailable
    res = asyncio.run(tools.call("voice.speak", tool_ctx(), {"text": "Hello"}))
    assert res["ok"] is False and res["fallback"] == "browser"
    # media items cannot be fetched through the clip endpoint
    assert auth_client.get("/api/voice/clips/999999").status_code == 404


def test_voice_transcribe_tool_needs_access(auth_client, monkeypatch):
    from app.services.media import common
    from app.skills import tools

    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    rt.route("POST", "voice.test", "/transcribe", lambda r: httpx.Response(200, json={"text": "hello", "language": "en",
                                                                                      "duration": 1.0}))
    row = asyncio.run(common.store_bytes(speech_wav(1.0), folder="music", stem="memo", ext="wav", mime="audio/wav",
                                         origin="upload"))
    h = api_headers(auth_client)
    chat_id = auth_client.post("/api/chats", json={"title": "memo"}, headers=h).json()["id"]
    res = asyncio.run(tools.call("voice.transcribe", tool_ctx(chat_id=chat_id), {"file_id": row.id}))
    assert res["ok"] is False and res["needs_access"] is True
    res = asyncio.run(tools.call("voice.transcribe", tool_ctx(), {"file_id": row.id}))  # outside a chat
    assert res["ok"] is True and res["text"] == "hello"
