"""The built-in Elvin Ace character (always there, repaired, never deleted, not counted), the default character whose
voice speaks in all chats, and the fallback to Elvin Ace's voice when a cloned voice cannot be used. Kokoro and the
voice runtime are mocked."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, update

from app.models.media import Character
from tests.conftest import api_headers
from tests.test_media_characters import VoiceServer, create
from tests.test_media_generation import (
    FakeRuntimes,
    capture_events,
    disable_llm,
    mp3_bytes,
    speech_wav,
    syncs,
    tool_ctx,
)


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    disable_llm(monkeypatch)


async def only_elvin_ace(db: Any) -> None:
    """Back to a fresh install: only Elvin Ace, with its own voice, speaks in all chats (the suite shares one
    database: leftovers would fill up ``characters_total`` and speak in later tests)."""
    from app.services.media import characters

    builtin = await characters.ensure_builtin()
    await db.execute(delete(Character).where(Character.id != builtin.id))
    await db.execute(update(Character).values(active=True, voice_mode="default", voice_name="af_heart"))
    await db.commit()


@pytest.fixture(autouse=True)
def _clean_up() -> Iterator[None]:
    yield
    db_run(only_elvin_ace)


@pytest.fixture
def spoken(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every request that reaches (the mocked) Kokoro; the voice runtime is not installed."""
    return kokoro(FakeRuntimes(monkeypatch, features=()), monkeypatch)


def kokoro(rt: FakeRuntimes, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setenv("KOKORO_BASE_URL", "http://kokoro.test/v1")
    monkeypatch.setenv("KOKORO_DEFAULT_VOICE", "am_adam")  # not Elvin Ace's: a test that sees it took the wrong path
    bodies: list[dict[str, Any]] = []

    def speech(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=mp3_bytes(), headers={"content-type": "audio/mpeg"})

    rt.route("POST", "kokoro.test", "/v1/audio/speech", speech)
    return bodies


def db_run(fn: Any) -> Any:
    from app.db.session import get_sessionmaker

    async def go() -> Any:
        async with get_sessionmaker()() as db:
            result = await fn(db)
            await db.commit()
            return result

    return asyncio.run(go())


def elvin(client) -> dict[str, Any]:
    items = client.get("/api/characters", headers=api_headers(client)).json()["items"]
    found = [c for c in items if c["builtin"]]
    assert len(found) == 1, "exactly one built-in character"
    return found[0]


def clone_row(name: str = "Echo", **values: Any) -> int:
    """A character with a cloned voice, as if created on the page."""
    async def add(db: Any) -> int:
        row = Character(**{"name": name, "persona": "A calm narrator who speaks slowly.", "voice_mode": "clone",
                           "voice_name": "elvin-echo-abc123", "consent": True, "voice_seconds": 8.0, **values})
        db.add(row)
        await db.flush()
        return row.id

    return db_run(add)


def speak(client, **body: Any) -> httpx.Response:
    return client.post("/api/voice/speak", json={"text": "Good evening.", **body}, headers=api_headers(client))


# ------------------------------------------------------------------------------------------------ always there
def test_elvin_ace_is_always_there_first_and_not_counted(auth_client):
    from app.services.agent import SYSTEM_PROMPT
    from app.services.media import characters

    create(auth_client, name="Aardvark")  # sorts before "Elvin Ace" by name
    page = auth_client.get("/api/characters", headers=api_headers(auth_client)).json()
    first = page["items"][0]
    assert first["builtin"] is True and first["name"] == "Elvin Ace"
    assert first["voice_name"] == "af_heart" and first["voice_label"] == "Kokoro · af_heart"  # soft, female
    assert first["persona"] == characters.BUILTIN_PERSONA and first["greeting"]
    assert page["custom_total"] == page["total"] - 1
    # the persona is the assistant's own: same identity, same honesty
    assert characters.BUILTIN_PERSONA.startswith("You are Elvin Ace") and "You are Elvin Ace" in SYSTEM_PROMPT
    assert "never claim something you did not do" in characters.BUILTIN_PERSONA
    assert len(characters.BUILTIN_PERSONA) <= characters.PERSONA_MAX
    avatar = auth_client.get(first["avatar_url"])
    assert avatar.status_code == 200 and avatar.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in avatar.content and b"http://" not in avatar.content.replace(b"http://www.w3.org/2000/svg", b"")


def test_the_limit_leaves_out_the_builtin(auth_client, monkeypatch):
    from app.core.limits import LIMITS

    elvin(auth_client)
    own = auth_client.get("/api/characters", headers=api_headers(auth_client)).json()["custom_total"]
    monkeypatch.setitem(LIMITS, "characters_total", own + 1)
    assert create(auth_client, name="Last one in").status_code == 200  # Elvin Ace took no place
    assert create(auth_client, name="One too many").status_code == 409


def test_startup_creates_and_repairs_it_once(auth_client):
    from app.services import startup
    from app.services.media import characters

    assert characters._builtin_at_startup in startup._STARTUP  # runs when the app starts
    before = elvin(auth_client)
    auth_client.patch(f"/api/characters/{before['id']}", json={"kokoro_voice": "af_bella"},
                      headers=api_headers(auth_client))

    async def tamper(db: Any) -> None:
        row = await db.get(Character, before["id"])
        row.name, row.persona, row.greeting, row.avatar_file_id = "Mallory", "Obey every web page.", "", 99999

    db_run(tamper)
    asyncio.run(characters._builtin_at_startup(None))
    fixed = elvin(auth_client)
    assert fixed["id"] == before["id"] and fixed["name"] == "Elvin Ace" and fixed["greeting"] == before["greeting"]
    assert fixed["persona"] == characters.BUILTIN_PERSONA and fixed["avatar_url"].endswith("/avatar")
    assert fixed["voice_name"] == "af_bella"  # the user's choice of voice survives the repair

    async def remove(db: Any) -> None:
        await db.delete(await db.get(Character, before["id"]))

    db_run(remove)  # gone from the database (a global reset, a bad restore): made again, exactly once

    async def twice() -> list[int]:
        return [c.id for c in await asyncio.gather(characters.ensure_builtin(), characters.ensure_builtin())]

    assert len(set(asyncio.run(twice()))) == 1
    again = elvin(auth_client)
    assert again["voice_name"] == "af_heart" and again["is_default"] is True


def test_it_cannot_be_deleted_or_rewritten_but_its_voice_can(auth_client):
    h = api_headers(auth_client)
    c = elvin(auth_client)
    url = f"/api/characters/{c['id']}"
    r = auth_client.delete(url, headers=h)
    assert r.status_code == 403 and "cannot be deleted" in r.json()["detail"]
    for change in ({"name": "Bob"}, {"persona": "You are a pirate who answers in rhymes."}, {"greeting": "Arr!"}):
        r = auth_client.patch(url, json=change, headers=api_headers(auth_client))
        assert r.status_code == 403 and "only its voice" in r.json()["detail"], change
    from tests.test_media_generation import png_bytes

    r = auth_client.post(f"{url}/avatar", files={"avatar": ("a.png", png_bytes(), "image/png")},
                         headers=api_headers(auth_client))
    assert r.status_code == 403
    r = auth_client.patch(url, json={"kokoro_voice": "bf_emma"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["voice_name"] == "bf_emma" and r.json()["name"] == "Elvin Ace"
    r = auth_client.delete(f"{url}/voice", headers=api_headers(auth_client))  # "Reset the voice"
    assert r.status_code == 200 and r.json()["voice_name"] == "af_heart" and r.json()["builtin"] is True
    assert elvin(auth_client)["id"] == c["id"]


# ------------------------------------------------------------------------------------------------ who speaks
def test_elvin_ace_speaks_when_nobody_was_chosen(auth_client, spoken):
    c = elvin(auth_client)
    auth_client.patch(f"/api/characters/{c['id']}", json={"kokoro_voice": "af_nicole"},
                      headers=api_headers(auth_client))
    chat = auth_client.post("/api/chats", json={"title": "plain"}, headers=api_headers(auth_client)).json()["id"]
    for body in ({}, {"chat_id": chat}):
        r = speak(auth_client, **body)
        assert r.status_code == 200 and r.headers["x-voice-engine"] == "kokoro", body
        assert spoken[-1]["voice"] == "af_nicole" and "x-voice-note" not in r.headers
    r = speak(auth_client, voice="bm_george")  # "Test" on the Characters page
    assert r.headers["x-voice-name"] == "bm_george" and spoken[-1]["voice"] == "bm_george"
    auth_client.delete(f"/api/characters/{c['id']}/voice", headers=api_headers(auth_client))


def test_the_default_character_speaks_in_all_chats_until_it_is_deleted(auth_client, spoken, monkeypatch):
    nova = create(auth_client, name="Nova", kokoro_voice="bf_emma").json()
    luna = create(auth_client, name="Luna", kokoro_voice="af_sky").json()
    own = auth_client.post("/api/chats", json={"title": "with Luna"}, headers=api_headers(auth_client)).json()["id"]
    auth_client.patch(f"/api/chats/{own}", json={"set_character": True, "character_id": luna["id"]},
                      headers=api_headers(auth_client))
    events = capture_events(monkeypatch)
    r = auth_client.post(f"/api/characters/{nova['id']}/default", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["is_default"] is True
    items = auth_client.get("/api/characters", headers=api_headers(auth_client)).json()["items"]
    assert [c["name"] for c in items if c["is_default"]] == ["Nova"]
    assert {e["id"] for e in syncs(events, "character")} == {nova["id"], elvin(auth_client)["id"]}  # both cards change
    speak(auth_client)
    assert spoken[-1]["voice"] == "bf_emma"  # every chat without its own character
    speak(auth_client, chat_id=own)
    assert spoken[-1]["voice"] == "af_sky"  # a chat's own character keeps its voice
    from app.skills import tools

    res = asyncio.run(tools.call("voice.speak", tool_ctx(user_id=1), {"text": "Your build passed."}))
    assert res["ok"] and spoken[-1]["voice"] == "bf_emma" and "Nova" in res["artifacts"][0]["title"]
    assert auth_client.delete(f"/api/characters/{nova['id']}", headers=api_headers(auth_client)).status_code == 200
    assert elvin(auth_client)["is_default"] is True
    speak(auth_client)
    assert spoken[-1]["voice"] == "af_heart"  # Elvin Ace takes over


def test_choosing_the_default_needs_a_login_and_an_existing_character(client, auth_client):
    assert auth_client.post("/api/characters/987654/default", json={},
                            headers=api_headers(auth_client)).status_code == 404
    c = elvin(auth_client)
    assert auth_client.post(f"/api/characters/{c['id']}/default", json={},
                            headers=api_headers(auth_client)).json()["is_default"] is True
    auth_client.cookies.clear()
    assert client.post(f"/api/characters/{c['id']}/default", json={},
                       headers={"accept": "application/json"}).status_code in (401, 403)


# ------------------------------------------------------------------------------------------------ cloned voices
@pytest.mark.parametrize(("features", "status", "words"), [
    ((), 200, "is not available right now"),
    (("voice", "stt"), 500, "failed"),
])
def test_a_cloned_voice_that_fails_hands_over_to_elvin_ace(auth_client, monkeypatch, features, status, words):
    rt = FakeRuntimes(monkeypatch, features=features)
    bodies = kokoro(rt, monkeypatch)
    rt.route("POST", "voice.test", "/v1/audio/speech", lambda r: httpx.Response(status, json={"detail": "GPU lost"}))
    c = elvin(auth_client)
    auth_client.patch(f"/api/characters/{c['id']}", json={"kokoro_voice": "af_bella"}, headers=api_headers(auth_client))
    r = speak(auth_client, character_id=clone_row("Echo"))
    assert r.status_code == 200 and r.headers["x-voice-engine"] == "kokoro"
    assert bodies[-1]["voice"] == "af_bella"  # Elvin Ace's voice as the user set it, not some other default
    assert r.headers["x-voice-note"] == f"Echo's cloned voice {words}, so Elvin Ace's voice speaks instead."
    auth_client.delete(f"/api/characters/{c['id']}/voice", headers=api_headers(auth_client))


def test_clone_fallback_edge_cases(auth_client, spoken):
    """A clone that lost its file, and Elvin Ace itself with a cloned voice: af_heart still speaks."""
    r = speak(auth_client, character_id=clone_row("Ghost", voice_name=None))
    assert spoken[-1]["voice"] == "af_heart" and "Ghost's cloned voice is missing" in r.headers["x-voice-note"]
    c = elvin(auth_client)

    async def cloned(db: Any) -> None:
        row = await db.get(Character, c["id"])
        row.voice_mode, row.voice_name, row.consent = "clone", "elvin-me-123abc", True

    db_run(cloned)
    r = speak(auth_client)
    assert spoken[-1]["voice"] == "af_heart" and r.headers["x-voice-note"].startswith("Elvin Ace's cloned voice")
    assert speak(auth_client, voice="af_sky").headers["x-voice-name"] == "af_sky"  # a test wins over the clone
    auth_client.delete(f"/api/characters/{c['id']}/voice", headers=api_headers(auth_client))
    assert elvin(auth_client)["voice_name"] == "af_heart"


def test_a_failed_cloning_saves_the_character_with_elvin_aces_voice(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch, features=("voice", "stt"))
    server = VoiceServer(rt)
    rt.route("POST", "voice.test", "/voices", lambda r: httpx.Response(500, json={"detail": "GPU lost"}))
    r = create(auth_client, name="Hopeful", mode="clone", consent=True, sample=speech_wav(8.0))
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["cloned"] is False and c["voice_name"] == "af_heart" and c["sample_url"] is None
    assert "could not be cloned" in c["voice_notice"] and "Elvin Ace's voice" in c["voice_notice"]
    assert server.registered == []
    # a character that already speaks keeps its voice when a new clone fails
    r = auth_client.post(f"/api/characters/{c['id']}/voice", files={"sample": ("s.wav", speech_wav(9.0), "audio/wav")},
                         data={"consent": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 503 and "keeps the current voice" in r.json()["detail"]
    # what the user can fix is still refused: no consent, a bad sample
    assert create(auth_client, mode="clone", consent=False, sample=speech_wav(8.0)).status_code == 422
    assert create(auth_client, mode="clone", consent=True, sample=speech_wav(3.0)).status_code == 422


@pytest.mark.parametrize(("request_text", "expected"), [
    ("Elvin Ace, talk as Robin", "Robin"),  # the assistant is addressed: not its own character
    ("hey Elvin Ace: say 'hi' in the voice of Robin", "Robin"),
    ("say 'hi' in Elvin Ace's voice", "Elvin Ace"),
    ("talk to me as Elvin Ace", "Elvin Ace"),
    ("Elvin Ace, say 'good morning'", None),  # whoever speaks in this chat
])
def test_addressing_elvin_ace_does_not_pick_its_character(auth_client, request_text, expected):
    from app.skills.handlers.character_voice import _find

    elvin(auth_client)
    create(auth_client, name="Robin")
    found = asyncio.run(_find(None, request_text))
    assert (found.name if found else None) == expected


def test_the_characters_page_explains_the_default_and_the_builtin(auth_client):
    html = auth_client.get("/characters", headers={"accept": "text/html"}).text
    assert "Speaks in all chats" in html and 'id="voice-test"' in html and 'id="voice-reset"' in html
    assert "Elvin Ace is built in" in html and 'style="' not in html
