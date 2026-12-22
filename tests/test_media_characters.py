"""Characters with cloned voices: CRUD, avatar (re-encoded), consent required, sample validation (WAV only, length
limits, silence, Whisper turbo must hear speech), voice registration in the voice server library (mocked), re-clone /
back to default, delete removes the voice + sample and detaches chats, limits, the page and the character tools."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import httpx
import pytest

from tests.conftest import api_headers
from tests.test_media_generation import (
    FakeRuntimes,
    capture_events,
    disable_llm,
    mp3_bytes,
    png_bytes,
    speech_wav,
    syncs,
    tool_ctx,
)


@pytest.fixture(autouse=True)
def _llm_down_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model in these tests (fast failures instead of network timeouts)."""
    disable_llm(monkeypatch)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    return capture_events(monkeypatch)


@pytest.fixture
def voice_library(tmp_path, monkeypatch):
    """The voice server's library folder (VOICE_HOME) in a temp dir."""
    from app.core.config import get_settings

    folder = tmp_path / "voices"
    folder.mkdir()
    monkeypatch.setattr(get_settings(), "VOICE_HOME", str(folder))
    return folder


class VoiceServer:
    """Mocked voice server: Whisper /transcribe and the voice library (/voices)."""

    def __init__(self, rt: FakeRuntimes, transcript: str = "The quick brown fox jumps over the lazy dog.") -> None:
        self.transcript = transcript
        self.registered: list[str] = []
        self.deleted: list[str] = []
        rt.route("POST", "voice.test", "/transcribe", self._transcribe)
        rt.route("POST", "voice.test", "/voices", self._add)
        self.rt = rt

    def _transcribe(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": self.transcript, "language": "en", "duration": 8.0})

    def _add(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        name = body.split(b'name="voice_name"\r\n\r\n', 1)[1].split(b"\r\n", 1)[0].decode()
        assert b"RIFF" in body and request.headers["authorization"] == "Bearer key-voice"
        self.registered.append(name)
        return httpx.Response(201, json={"message": "voice added", "voice": {"name": name, "seconds": 8.0}})

    def allow_delete(self, name: str) -> None:
        def delete(request: httpx.Request) -> httpx.Response:
            self.deleted.append(name)
            return httpx.Response(200, json={"message": "deleted"})

        self.rt.route("DELETE", "voice.test", f"/voices/{name}", delete)


def create(client, *, name="Nova", persona="A cheerful space captain who explains things simply.",
           greeting="Ahoy!", mode="default", consent=False, sample: bytes | None = None,
           avatar: bytes | None = None, kokoro_voice=""):
    files = {}
    if sample is not None:
        files["sample"] = ("sample.wav", sample, "audio/wav")
    if avatar is not None:
        files["avatar"] = ("me.png", avatar, "image/png")
    data = {"name": name, "persona": persona, "greeting": greeting, "voice_mode": mode,
            "consent": "true" if consent else "false", "kokoro_voice": kokoro_voice}
    return client.post("/api/characters", data=data, files=files or None, headers=api_headers(client))


# ------------------------------------------------------------------------------------------------ CRUD
def test_characters_page_and_auth(client):
    assert client.get("/api/characters", headers={"accept": "application/json"}).status_code == 401
    from tests.conftest import login

    login(client)
    html = client.get("/characters", headers={"accept": "text/html"}).text
    assert "Consent required" in html and "Disclaimer" in html and "js/pages/characters.js" in html
    assert "Voice cloning is not available" in html  # the reason is shown when the runtime is missing
    assert 'style="' not in html


def test_create_default_voice_character_with_avatar(auth_client, events):
    r = create(auth_client, name="Captain Nova", avatar=png_bytes((900, 600)), kokoro_voice="bm_george")
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["voice_mode"] == "default" and c["voice_name"] == "bm_george" and c["cloned"] is False
    assert c["voice_label"] == "Kokoro · bm_george" and c["avatar_url"]
    avatar = auth_client.get(c["avatar_url"])
    assert avatar.status_code == 200 and avatar.content.startswith(b"\x89PNG")
    from PIL import Image

    with Image.open(io.BytesIO(avatar.content)) as img:
        assert max(img.size) <= 512  # re-encoded and resized (metadata stripped)
    assert any(e["action"] == "create" for e in syncs(events, "character"))
    listed = auth_client.get("/api/characters?q=nova", headers=api_headers(auth_client)).json()
    assert any(i["id"] == c["id"] for i in listed["items"]) and "next_offset" in listed
    # edit
    r = auth_client.patch(f"/api/characters/{c['id']}", json={"greeting": "Hello, crew!", "kokoro_voice": "af_sky"},
                          headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["greeting"] == "Hello, crew!" and r.json()["voice_name"] == "af_sky"
    assert auth_client.patch(f"/api/characters/{c['id']}", json={"persona": "short"},
                             headers=api_headers(auth_client)).status_code == 422
    assert auth_client.patch(f"/api/characters/{c['id']}", json={"kokoro_voice": "../../x"},
                             headers=api_headers(auth_client)).status_code == 422


def test_create_validation(auth_client):
    assert create(auth_client, name="").status_code == 422
    assert create(auth_client, persona="too short").status_code == 422
    assert create(auth_client, mode="robot").status_code == 422
    r = create(auth_client, avatar=b"GIF89a-not-really")
    assert r.status_code == 422
    r = create(auth_client, avatar=b"%PDF-1.4 nope")
    assert r.status_code == 415


def test_character_limit(auth_client, monkeypatch):
    from app.core.limits import LIMITS
    from app.services.media import characters

    current = asyncio.run(characters._count())
    monkeypatch.setitem(LIMITS, "characters_total", current)
    r = create(auth_client, name="One too many")
    assert r.status_code == 409 and "characters" in r.json()["detail"]


# ------------------------------------------------------------------------------------------------ cloning
def test_clone_requires_consent(auth_client, monkeypatch):
    FakeRuntimes(monkeypatch, features=("voice", "stt"))
    r = create(auth_client, mode="clone", consent=False, sample=speech_wav(8.0))
    assert r.status_code == 422 and "consent" in r.json()["detail"].lower()


def test_clone_unavailable_runtime_saves_with_elvin_aces_voice(auth_client):
    """The voice runtime is not installed: the character is kept, speaks as Elvin Ace, and the user is told why."""
    r = create(auth_client, mode="clone", consent=True, sample=speech_wav(8.0))
    assert r.status_code == 200 and r.json()["cloned"] is False and r.json()["voice_name"] == "af_heart"
    assert "not available" in r.json()["voice_notice"] and "Elvin Ace's voice" in r.json()["voice_notice"]


@pytest.mark.parametrize(("sample", "status", "words"), [
    (speech_wav(3.0), 422, "longer than 5"),
    (speech_wav(5.0), 422, "longer than 5"),  # Chatterbox turbo needs MORE than 5 s
    (speech_wav(26.0), 422, "at most 20"),
    (speech_wav(8.0, silent=True), 422, "silent"),
    (mp3_bytes(), 415, "WAV"),
])
def test_clone_sample_validation(auth_client, monkeypatch, sample, status, words):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt)
    r = create(auth_client, mode="clone", consent=True, sample=sample)
    assert r.status_code == status and words in r.json()["detail"]
    assert server.registered == []  # nothing reached the voice library


def test_clone_needs_speech_that_whisper_understands(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt, transcript="uh")
    r = create(auth_client, mode="clone", consent=True, sample=speech_wav(8.0))
    assert r.status_code == 422 and "Whisper" in r.json()["detail"] and server.registered == []


def test_clone_registers_voice_and_delete_removes_it(auth_client, monkeypatch, voice_library, events):
    from app.services import workspace
    from app.services.media import common
    from app.services.model_manager import MANAGER

    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt)
    r = create(auth_client, name="Echo Clone", mode="clone", consent=True, sample=speech_wav(8.0),
               avatar=png_bytes())
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["cloned"] and c["voice_mode"] == "clone" and c["consent"] is True and c["voice_seconds"] == 8.0
    assert c["voice_transcript"].startswith("The quick brown fox") and c["voice_label"] == "Cloned voice"
    assert len(server.registered) == 1 and server.registered[0].startswith("elvin-echo-clone-")
    assert len(rt.calls("voice.test", "/transcribe")) == 1  # Whisper checked the sample first
    sample = auth_client.get(c["sample_url"])
    assert sample.status_code == 200 and sample.content[:4] == b"RIFF"
    from app.services.media import characters

    row = asyncio.run(characters.get_character(c["id"]))
    sample_row = asyncio.run(common.get_file(row.voice_sample_file_id))
    assert sample_row.path.startswith("voices/") and sample_row.name.endswith(".wav")
    sample_path = workspace.resolve(sample_row.path)
    assert sample_path.is_file()
    # a chat uses the character; deleting it detaches the chat
    chat_id = auth_client.post("/api/chats", json={"title": "with echo"}, headers=api_headers(auth_client)).json()["id"]
    auth_client.patch(f"/api/chats/{chat_id}", json={"set_character": True, "character_id": c["id"]},
                      headers=api_headers(auth_client))
    # the voice server is running: the voice is deleted through its API
    monkeypatch.setattr(MANAGER.runtimes["voice"], "state", "running")
    server.allow_delete(server.registered[0])
    r = auth_client.delete(f"/api/characters/{c['id']}", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["voice_removed"] == "server" and r.json()["chats_detached"] == 1
    assert server.deleted == server.registered
    assert not sample_path.exists()
    assert auth_client.get(f"/api/chats/{chat_id}", headers=api_headers(auth_client)).json()["character_id"] is None
    assert auth_client.get(f"/api/characters/{c['id']}", headers=api_headers(auth_client)).status_code == 404
    assert any(e["action"] == "delete" for e in syncs(events, "character"))


def test_delete_without_running_server_removes_library_file(auth_client, monkeypatch, voice_library):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt)
    c = create(auth_client, name="Quiet", mode="clone", consent=True, sample=speech_wav(7.0)).json()
    stored = voice_library / f"{server.registered[0]}.wav"
    stored.write_bytes(speech_wav(7.0))  # what the real server keeps in its library folder
    r = auth_client.delete(f"/api/characters/{c['id']}", headers=api_headers(auth_client))
    assert r.json()["voice_removed"] == "file" and not stored.exists()
    assert rt.calls("voice.test", f"/voices/{server.registered[0]}") == []  # the server was not started for it


def test_reclone_and_back_to_default(auth_client, monkeypatch, voice_library):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt)
    c = create(auth_client, name="Shifter").json()
    h = api_headers(auth_client)
    no_consent = auth_client.post(f"/api/characters/{c['id']}/voice",
                                  files={"sample": ("s.wav", speech_wav(9.0), "audio/wav")},
                                  data={"consent": "false"}, headers=h)
    assert no_consent.status_code == 422
    r = auth_client.post(f"/api/characters/{c['id']}/voice", files={"sample": ("s.wav", speech_wav(9.0), "audio/wav")},
                         data={"consent": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["cloned"] is True
    first = server.registered[-1]
    (voice_library / f"{first}.wav").write_bytes(b"x")
    r = auth_client.post(f"/api/characters/{c['id']}/voice", files={"sample": ("s.wav", speech_wav(10.0), "audio/wav")},
                         data={"consent": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and server.registered[-1] != first
    assert not (voice_library / f"{first}.wav").exists()  # the replaced voice left the library
    r = auth_client.delete(f"/api/characters/{c['id']}/voice", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["cloned"] is False and r.json()["voice_mode"] == "default"
    assert r.json()["voice_transcript"] == "" and r.json()["sample_url"] is None
    auth_client.delete(f"/api/characters/{c['id']}", headers=api_headers(auth_client))


def test_avatar_replace(auth_client):
    c = create(auth_client, name="Painter").json()
    r = auth_client.post(f"/api/characters/{c['id']}/avatar", files={"avatar": ("a.png", png_bytes(), "image/png")},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["avatar_url"]
    r = auth_client.post(f"/api/characters/{c['id']}/avatar", files={"avatar": ("a.txt", b"hello", "text/plain")},
                         headers=api_headers(auth_client))
    assert r.status_code == 415
    assert auth_client.post("/api/characters/999999/avatar", files={"avatar": ("a.png", png_bytes(), "image/png")},
                            headers=api_headers(auth_client)).status_code == 404
    auth_client.delete(f"/api/characters/{c['id']}", headers=api_headers(auth_client))


# ------------------------------------------------------------------------------------------------ tools / skill
def test_character_tools_and_skill(auth_client, monkeypatch):
    from app.skills import tools
    from app.skills.registry import get_handler

    c = create(auth_client, name="Sage Willow", greeting="Breathe in.").json()
    chat_id = auth_client.post("/api/chats", json={"title": "role-play"}, headers=api_headers(auth_client)).json()["id"]
    listing = asyncio.run(tools.call("characters.list", tool_ctx(), {}))
    assert any(i["name"] == "Sage Willow" for i in listing["items"])
    handler = get_handler("character-voice")
    used = asyncio.run(handler(tool_ctx(chat_id=chat_id), {"request": "talk to me as Sage Willow please"}))
    assert used["ok"] and used["action"] == "use" and used["greeting"] == "Breathe in."
    assert auth_client.get(f"/api/chats/{chat_id}", headers=api_headers(auth_client)).json()["character_id"] == c["id"]
    stopped = asyncio.run(handler(tool_ctx(chat_id=chat_id), {"request": "stop the role-play"}))
    assert stopped["ok"] and stopped["action"] == "stop"
    assert auth_client.get(f"/api/chats/{chat_id}", headers=api_headers(auth_client)).json()["character_id"] is None
    create_msg = asyncio.run(handler(tool_ctx(chat_id=chat_id), {"request": "clone my voice for a new character"}))
    assert create_msg["action"] == "create" and create_msg["ok"] is False and "/characters" in json.dumps(create_msg)
    rt = FakeRuntimes(monkeypatch, features=())
    monkeypatch.setenv("KOKORO_BASE_URL", "http://kokoro.test/v1")
    rt.route("POST", "kokoro.test", "/v1/audio/speech",
             lambda r: httpx.Response(200, content=mp3_bytes(), headers={"content-type": "audio/mpeg"}))
    spoken = asyncio.run(handler(tool_ctx(chat_id=chat_id), {"request": "say 'good morning' in Sage Willow's voice"}))
    assert spoken["ok"] and spoken["action"] == "speak" and spoken["artifacts"][0]["type"] == "audio"
    body = json.loads(rt.calls("kokoro.test", "/v1/audio/speech")[0].content)
    assert body["input"] == "good morning"
    auth_client.delete(f"/api/characters/{c['id']}", headers=api_headers(auth_client))
