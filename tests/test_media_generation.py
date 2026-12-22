"""Image (FLUX) + music (ACE-Step 1.5) generation with mocked runtimes, unavailable features, the image/music/both
decision (media-generator skill), jobs through the queue, tools and the GPU hand-over progress lines.

The helpers at the top (FakeRuntimes, png_bytes, speech_wav, mp3_bytes, events) are reused by the other media/voice
test modules."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import types
import uuid
import wave
from typing import Any

import httpx
import numpy as np
import pytest

from tests.conftest import api_headers, drain_jobs


# ------------------------------------------------------------------------------------------------ helpers
class FakeRuntimes:
    """Chosen optional features report "available"; ``get_manager().use(name)`` yields a fake runtime at
    http://<name>.test and every runtime HTTP call goes to an httpx.MockTransport routed by (method, host, path)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, features: tuple[str, ...] = ("image", "music", "voice", "stt")):
        from app.services.media import common
        from app.services.model_manager import MANAGER

        self.used: list[str] = []
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str, str], Any] = {}
        status = {k: dict(v) for k, v in MANAGER.feature_status().items()}
        runtime_of = {"image": "flux", "music": "acestep", "voice": "voice", "stt": "voice"}
        for name in features:
            status[name] = {"available": True, "reason": "", "state": "stopped", "runtime": runtime_of.get(name, name)}
        monkeypatch.setattr(MANAGER, "feature_status", lambda: {k: dict(v) for k, v in status.items()})

        @contextlib.asynccontextmanager
        async def fake_use(name: str):
            self.used.append(name)
            yield types.SimpleNamespace(name=name, base=f"http://{name}.test", key=f"key-{name}")

        monkeypatch.setattr(MANAGER, "use", fake_use)
        monkeypatch.setattr(common, "TRANSPORT", httpx.MockTransport(self._handle))

    def route(self, method: str, host: str, path: str, fn: Any) -> None:
        self.routes[(method, host, path)] = fn

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        fn = self.routes.get((request.method, request.url.host, request.url.path))
        if fn is None:
            return httpx.Response(404, json={"detail": f"no mock for {request.method} {request.url}"})
        return fn(request)

    def calls(self, host: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == host and r.url.path == path]

    # ready-made runtimes ------------------------------------------------------------------------
    def flux(self, *, fail: bool = False) -> None:
        def txt2img(request: httpx.Request) -> httpx.Response:
            if fail:
                return httpx.Response(500, text="out of memory")
            assert request.headers["authorization"] == "Bearer key-flux"
            body = json.loads(request.content)
            assert body["cfg_scale"] == 1.0 and body["sampler_name"] == "euler" and body["batch_size"] == 1
            return httpx.Response(200, json={"images": [base64.b64encode(png_bytes()).decode()]})

        self.route("POST", "flux.test", "/sdapi/v1/txt2img", txt2img)

    def acestep(self, *, fail_status: bool = False) -> None:
        polls = {"n": 0}

        def release(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer key-acestep"
            return httpx.Response(200, json={"data": {"task_id": "task-1", "status": "queued"}, "code": 200})

        def query(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content) == {"task_id_list": ["task-1"]}
            polls["n"] += 1
            if polls["n"] < 2:
                return httpx.Response(200, json={"data": [{"task_id": "task-1", "status": 0, "result": ""}]})
            if fail_status:
                return httpx.Response(200, json={"data": [{"task_id": "task-1", "status": 2,
                                                           "result": "CUDA out of memory"}]})
            result = json.dumps([{"file": "/v1/audio?path=%2Ftmp%2Fout%2Fa.mp3", "status": 1,
                                  "metas": {"duration": 30, "bpm": 82, "keyscale": "A minor"}, "seed_value": "42"}])
            return httpx.Response(200, json={"data": [{"task_id": "task-1", "status": 1, "result": result}]})

        def audio(request: httpx.Request) -> httpx.Response:
            assert request.url.params.get("path") == "/tmp/out/a.mp3"  # noqa: S108 - path on the mock server
            return httpx.Response(200, content=mp3_bytes(), headers={"content-type": "audio/mpeg"})

        self.route("POST", "acestep.test", "/release_task", release)
        self.route("POST", "acestep.test", "/query_result", query)
        self.route("GET", "acestep.test", "/v1/audio", audio)
        self.polls = polls


def png_bytes(size: tuple[int, int] = (64, 48), color: tuple[int, int, int] = (120, 90, 200)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def mp3_bytes(n: int = 4096) -> bytes:
    return b"ID3\x03\x00\x00\x00\x00\x00\x00" + bytes((i * 7) % 251 for i in range(n))


def speech_wav(seconds: float = 8.0, rate: int = 24000, *, silent: bool = False) -> bytes:
    """Speech-like test audio: syllable-sized tone bursts (most frames voiced), 16-bit PCM mono."""
    t = np.arange(int(seconds * rate)) / rate
    if silent:
        signal = np.zeros_like(t)
    else:
        envelope = (np.sin(2 * np.pi * 2.5 * t) > -0.3).astype(np.float64)
        signal = (0.4 * np.sin(2 * np.pi * 180 * t) + 0.1 * np.sin(2 * np.pi * 360 * t)) * envelope
    pcm = (np.clip(signal, -1, 1) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def capture_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Every Socket.IO emit (sync events, job events, terminal lines) as (event, data)."""
    from app.services import realtime

    seen: list[tuple[str, Any]] = []

    async def emit(event: str, data: Any = None, room: Any = None, **_kw: Any) -> None:
        seen.append((event, data))

    monkeypatch.setattr(realtime.sio, "emit", emit)
    return seen


def disable_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every LLM call fails at once (like a down gateway + fallback, without the network timeouts)."""
    from app.services import llm_router

    async def stream(self: Any, messages: Any, **_kw: Any) -> Any:
        raise llm_router.LLMUnavailable("no model in tests")
        yield ""  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    return capture_events(monkeypatch)


@pytest.fixture(autouse=True)
def _llm_down_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run without a model unless they ask for ``fake_llm`` (which is set up later and overrides this)."""
    disable_llm(monkeypatch)


def syncs(events: list[tuple[str, Any]], entity: str) -> list[dict[str, Any]]:
    return [d for e, d in events if e == "sync" and d.get("entity") == entity]


def steps(events: list[tuple[str, Any]]) -> list[str]:
    return [d["message"] for e, d in events if e == "terminal" and d.get("level") in ("step", "info", "warn")]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def tool_ctx(**kw: Any) -> Any:
    from app.skills.tools import ToolContext

    return ToolContext(**kw)


# ------------------------------------------------------------------------------------------------ intent
@pytest.mark.parametrize(("text", "mode"), [
    ("make a calm lofi track with cover art", "both"),
    ("lofi track with matching cover art", "both"),
    ("a 2 minute epic orchestral soundtrack and a poster", "both"),
    ("draw a cat astronaut floating in space", "image"),
    ("give me 3 wallpapers of misty mountains", "image"),
    ("lofi anime girl illustration", "image"),
    ("create a poster for my band's new song", "image"),
    ("compose a song about rain", "music"),
    ("make an instrumental track without cover art", "music"),
    ("background music for my holiday photos", "music"),
    ("play some calm music", "none"),
    ("I want to listen to something relaxing", "none"),
])
def test_media_intent_rules(text, mode):
    from app.services.media.intent import plan_from_rules

    assert plan_from_rules(text).mode == mode


def test_media_intent_explicit_values():
    from app.services.media.intent import plan_from_rules

    p = plan_from_rules("generate four images of a neon city at night, portrait")
    assert (p.mode, p.count, p.aspect) == ("image", 4, "portrait")
    assert "neon city" in p.image_prompt and not p.image_prompt.lower().startswith("four images")
    m = plan_from_rules("90s hip hop beat, 45 seconds")
    assert m.mode == "music" and m.duration == 45 and m.instrumental is True  # "90s" is a decade, not seconds
    s = plan_from_rules("write a birthday song for my mum with lyrics: happy birthday dear mum, you are the best")
    assert s.mode == "music" and s.instrumental is False and s.lyrics.startswith("happy birthday")
    b = plan_from_rules("a calm lofi track with cover art")
    assert b.cover_for_music and b.aspect == "square" and "lo-fi" in b.music_prompt and "album cover" in b.image_prompt
    from app.core.limits import LIMITS

    assert plan_from_rules("make 9 pictures of cats").count == LIMITS["images_per_request"]


def test_media_intent_llm_refines_only_unsure_mode(client, fake_llm):
    from app.services.media.intent import build_plan

    fake_llm.json_reply = {"mode": "image", "title": "Rainy Night", "image_prompt": "rain-soaked neon street at night",
                           "music_prompt": "slow rainy jazz with soft piano, brushed drums", "instrumental": True,
                           "duration": 90, "moods": ["calm", "nonsense"]}
    sure = run(build_plan("compose a jazz song about rain"))  # rules are sure: music
    assert sure.mode == "music" and sure.source == "rules+llm" and sure.music_prompt.startswith("slow rainy jazz")
    assert sure.duration == 90 and "nonsense" not in sure.moods
    fake_llm.json_reply = {"mode": "music", "title": "Chill", "music_prompt": "warm chill downtempo groove"}
    unsure = run(build_plan("something jazzy"))  # only a genre word: the AI decides
    assert unsure.mode == "music" and "decided by the AI" in unsure.reason


def test_media_intent_without_llm_uses_rules(client):
    from app.services.media.intent import build_plan

    plan = run(build_plan("make a calm lofi track with cover art"))  # no model reachable in tests
    assert plan.mode == "both" and plan.source == "rules"


# ------------------------------------------------------------------------------------------------ images
def test_image_generation_with_flux(client, monkeypatch, events):
    from app.services.media import images
    from app.services.media.common import Reporter

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    result = run(images.render_images("a lighthouse at dawn, watercolour", reporter=Reporter(user_id=1), count=2,
                                      aspect="slide", purpose="slide"))
    assert result["ok"] and len(result["items"]) == 2 and rt.used == ["flux"]
    body = json.loads(rt.calls("flux.test", "/sdapi/v1/txt2img")[0].content)
    assert (body["width"], body["height"]) == (1024, 576) and "slide background" in body["prompt"]
    art = result["artifacts"][0]
    assert art["type"] == "image" and art["url"].endswith("/file") and art["thumb"].endswith("/thumb") and art["title"]
    assert all(p.startswith("images/") and p.endswith(".png") for p in result["paths"])
    lines = steps(events)
    assert any(line.startswith("Handing the GPU to FLUX") for line in lines)
    assert any("Rendering 2/2" in line for line in lines)
    assert syncs(events, "media") and syncs(events, "file")
    # the files exist in the workspace and the item serves them
    from app.services import workspace

    assert all(workspace.resolve(p).is_file() for p in result["paths"])


def test_image_count_is_capped(client, monkeypatch):
    from app.core.limits import LIMITS
    from app.services.media import images
    from app.services.media.common import Reporter

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    result = run(images.render_images("tiny robots", reporter=Reporter(), count=50))
    assert len(result["items"]) == LIMITS["images_per_request"]


def test_image_unavailable_is_clear_and_starts_nothing(client):
    from app.services.media import images
    from app.services.media.common import Reporter
    from app.services.model_manager import MANAGER

    result = run(images.generate_images("a red fox", reporter=Reporter()))
    assert result["ok"] is False and result["unavailable"] is True and result["feature"] == "image"
    assert "not available" in result["error"] and "FLUX" in result["error"]
    assert MANAGER.runtimes["flux"].state in ("stopped", "error")


def test_image_runtime_failure_is_reported(client, monkeypatch):
    from app.services import flux_client
    from app.services.media import images
    from app.services.media.common import Reporter

    monkeypatch.setattr(flux_client, "PAUSE_S", 0.0)
    rt = FakeRuntimes(monkeypatch)
    rt.flux(fail=True)
    result = run(images.generate_images("a red fox", reporter=Reporter(), count=3))
    assert result["ok"] is False and "FLUX" in result["error"]
    # stops after two pictures that failed in a row, each tried three times
    assert len(rt.calls("flux.test", "/sdapi/v1/txt2img")) == 2 * flux_client.ATTEMPTS


def test_a_picture_is_tried_again_when_memory_is_short(client, monkeypatch):
    """"RAM weight capacity exceeded" while Gemma was still on the card; the next try worked (training, 2026-12-20)."""
    from app.services import flux_client
    from app.services.media import images
    from app.services.media.common import Reporter

    monkeypatch.setattr(flux_client, "PAUSE_S", 0.0)
    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    good, left = rt.routes[("POST", "flux.test", "/sdapi/v1/txt2img")], [2]

    def short_of_memory(request: httpx.Request) -> httpx.Response:
        left[0] -= 1
        return httpx.Response(500, text="weights") if left[0] >= 0 else good(request)

    rt.route("POST", "flux.test", "/sdapi/v1/txt2img", short_of_memory)
    result = run(images.generate_images("a red fox", reporter=Reporter()))
    assert result["ok"] is True and not result["errors"] and len(rt.calls("flux.test", "/sdapi/v1/txt2img")) == 3


# ------------------------------------------------------------------------------------------------ music
def test_music_generation_with_acestep(client, monkeypatch, events):
    from app.services.media import music
    from app.services.media.common import Reporter

    rt = FakeRuntimes(monkeypatch)
    rt.acestep()
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    result = run(music.render_music("mellow lofi, rain on the window", reporter=Reporter(), duration=999))
    assert result["ok"] and result["instrumental"] is True and rt.used == ["acestep"]
    body = json.loads(rt.calls("acestep.test", "/release_task")[0].content)
    from app.core.limits import LIMITS

    assert body["audio_duration"] == LIMITS["music_seconds_max"] and body["lyrics"] == "[Instrumental]"
    assert body["batch_size"] == 1
    item = result["items"][0]
    assert item["kind"] == "music" and item["meta"]["bpm"] == 82 and item["meta"]["duration"] == 30
    assert result["paths"][0].startswith("music/") and result["paths"][0].endswith(".mp3")
    assert result["artifacts"][0]["type"] == "audio"
    assert any(line.startswith("Handing the GPU to ACE-Step") for line in steps(events))


def test_music_lyrics_are_sent(client, monkeypatch):
    from app.services.media import music
    from app.services.media.common import Reporter

    rt = FakeRuntimes(monkeypatch)
    rt.acestep()
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    result = run(music.render_music("upbeat pop", reporter=Reporter(), lyrics="[verse]\nsunny days are here",
                                    duration=20))
    body = json.loads(rt.calls("acestep.test", "/release_task")[0].content)
    assert body["lyrics"].startswith("[verse]") and result["instrumental"] is False
    assert result["items"][0]["meta"]["lyrics"].startswith("[verse]")


def test_music_vocals_without_llm_fall_back_to_instrumental_honestly(client, monkeypatch):
    from app.services.media import music
    from app.services.media.common import Reporter

    rt = FakeRuntimes(monkeypatch)
    rt.acestep()
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    result = run(music.render_music("a love song", reporter=Reporter(), instrumental=False, duration=15))
    assert result["instrumental"] is True and result["notes"] and "instrumental" in result["message"]


def test_music_failure_and_unavailable(client, monkeypatch):
    from app.services.media import music
    from app.services.media.common import Reporter

    unavailable = run(music.generate_music("calm piano", reporter=Reporter()))
    assert unavailable["unavailable"] is True and "ACE-Step" in unavailable["error"]
    rt = FakeRuntimes(monkeypatch)
    rt.acestep(fail_status=True)
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    failed = run(music.generate_music("calm piano", reporter=Reporter()))
    assert failed["ok"] is False and "out of memory" in failed["error"]


# ------------------------------------------------------------------------------------------------ both / skill
def test_media_generator_skill_makes_both_sequentially(client, monkeypatch):
    from app.services.media import music
    from app.skills.registry import get_handler

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    rt.acestep()
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    handler = get_handler("media-generator")
    result = run(handler(tool_ctx(user_id=1), {"request": "make a calm lofi track with cover art"}))
    assert result["ok"] and result["mode"] == "both"
    assert rt.used == ["acestep", "flux"]  # one hand-over: music first, then its cover
    kinds = sorted(a["type"] for a in result["artifacts"])
    assert kinds == ["audio", "image"]
    track = next(i for i in result["items"] if i["kind"] == "music")
    from app.services.media import library

    stored, _ = run(library.get_item(track["id"]))
    assert stored.meta.get("cover_item_id")  # the image is linked as the track's cover


def test_media_generator_skill_partial_when_one_runtime_missing(client, monkeypatch):
    from app.skills.registry import get_handler

    rt = FakeRuntimes(monkeypatch, features=("image",))
    rt.flux()
    result = run(get_handler("media-generator")(tool_ctx(), {"request": "lofi track with cover art"}))
    assert result["ok"] and [a["type"] for a in result["artifacts"]] == ["image"]
    assert result["unavailable"] and result["unavailable"][0]["feature"] == "music"
    assert "Not everything worked" in result["message"]


def test_media_generator_skill_image_only_and_playback(client, monkeypatch):
    from app.skills.registry import get_handler

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    result = run(get_handler("media-generator")(tool_ctx(), {"prompt": "draw two foxes in the snow", "count": 2}))
    assert result["mode"] == "image" and len(result["artifacts"]) == 2 and rt.used == ["flux"]
    play = run(get_handler("media-generator")(tool_ctx(), {"request": "play some calm music"}))
    assert play["mode"] == "none" and play["ok"] is False and play["suggest_tool"] == "media.play"
    assert rt.used == ["flux"]  # nothing was generated for a playback request


# ------------------------------------------------------------------------------------------------ tools
def test_tools_registered_and_unavailable_result(client):
    from app.skills import tools

    for name in ("image.generate", "music.generate", "media.play", "media.search_videos", "voice.speak",
                 "voice.transcribe", "mood.today"):
        assert name in tools.TOOLS
    res = run(tools.call("image.generate", tool_ctx(), {"prompt": "a red fox"}))
    assert res == {"ok": False, "unavailable": True, "error": res["error"]} and "FLUX" in res["error"]
    with pytest.raises(tools.ToolError):  # strict schemas: unknown enum values / arguments are refused
        run(tools.call("media.play", tool_ctx(), {"kind": "podcast"}))
    with pytest.raises(tools.ToolError):
        run(tools.call("mood.today", tool_ctx(), {"extra": 1}))


def test_image_tool_inside_a_chat_reports_steps(client, monkeypatch):
    from app.skills import tools

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    seen: list[str] = []

    async def step(message: str) -> None:
        seen.append(message)

    res = run(tools.call("image.generate", tool_ctx(step=step, chat_id=None), {"prompt": "a blue whale", "count": 1,
                                                                               "aspect": "landscape"}))
    assert res["ok"] and res["artifacts"][0]["type"] == "image"
    assert seen[0].startswith("Handing the GPU to FLUX")


# ------------------------------------------------------------------------------------------------ API + jobs
def test_generate_endpoints_503_when_not_installed(auth_client):
    h = api_headers(auth_client)
    r = auth_client.post("/api/media/generate/image", json={"prompt": "a red fox"}, headers=h)
    assert r.status_code == 503 and "FLUX" in r.json()["detail"]
    r = auth_client.post("/api/media/generate/music", json={"prompt": "calm piano"}, headers=api_headers(auth_client))
    assert r.status_code == 503 and "ACE-Step" in r.json()["detail"]
    r = auth_client.post("/api/media/generate/auto", json={"request": "a song"}, headers=api_headers(auth_client))
    assert r.status_code == 503
    feats = auth_client.get("/api/media/features", headers=h).json()
    assert feats["image"]["available"] is False and feats["image"]["reason"]
    assert feats["aspects"]["slide"] == [1024, 576] and feats["limits"]["images_per_request"] >= 1


def test_generate_image_job_end_to_end(auth_client, monkeypatch, events):
    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    prompt = f"a paper boat on a pond {uuid.uuid4().hex[:6]}"
    r = auth_client.post("/api/media/generate/image", json={"prompt": prompt, "count": 1, "aspect": "portrait"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    assert job_id in drain_jobs()
    job = auth_client.get(f"/api/jobs/{job_id}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded" and job["result"]["items"][0]["meta"]["aspect"] == "portrait"
    item_id = job["result"]["media_ids"][0]
    f = auth_client.get(f"/api/media/items/{item_id}/file")
    assert f.status_code == 200 and f.content.startswith(b"\x89PNG")
    t = auth_client.get(f"/api/media/items/{item_id}/thumb")
    assert t.status_code == 200 and t.headers["content-type"] == "image/jpeg"
    done = [d for e, d in events if e == "job.done" and d["job_id"] == job_id]
    assert done and done[0]["status"] == "succeeded"


def test_generate_music_job_with_cover(auth_client, monkeypatch):
    from app.services.media import music

    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    rt.acestep()
    monkeypatch.setattr(music, "POLL_INTERVAL_S", 0.01)
    prompt = f"dreamy synthwave night drive {uuid.uuid4().hex[:6]}"
    r = auth_client.post("/api/media/generate/music", json={"prompt": prompt, "duration": 30, "with_cover": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded", job
    assert rt.used == ["acestep", "flux"] and job["result"]["cover"]["kind"] == "image"
    track = auth_client.get(f"/api/media/items/{job['result']['media_ids'][0]}").json()
    assert track["thumb"] and track["meta"]["cover_item_id"]


def test_generate_auto_job_decides(auth_client, monkeypatch):
    rt = FakeRuntimes(monkeypatch)
    rt.flux()
    r = auth_client.post("/api/media/generate/auto", json={"request": f"a watercolour heron {uuid.uuid4().hex[:5]}"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded" and job["result"]["mode"] == "image" and rt.used == ["flux"]
    # a subject without any medium word, no model to ask: the Create box still makes a picture
    r = auth_client.post("/api/media/generate/auto", json={"request": f"a heron at dawn {uuid.uuid4().hex[:5]}"},
                         headers=api_headers(auth_client))
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded" and job["result"]["mode"] == "image"
    # playback is not generation: the job explains instead of rendering
    r = auth_client.post("/api/media/generate/auto", json={"request": "play some calm music"},
                         headers=api_headers(auth_client))
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(auth_client)).json()
    assert job["result"]["mode"] == "none" and "mood companion" in job["result"]["message"]


def test_generate_validation(auth_client, monkeypatch):
    FakeRuntimes(monkeypatch)
    h = api_headers(auth_client)
    assert auth_client.post("/api/media/generate/image", json={"prompt": "x"}, headers=h).status_code == 422
    assert auth_client.post("/api/media/generate/image", json={"prompt": "a fox", "count": 9},
                            headers=api_headers(auth_client)).status_code == 422
    assert auth_client.post("/api/media/generate/image", json={"prompt": "a fox", "aspect": "round"},
                            headers=api_headers(auth_client)).status_code == 422
    assert auth_client.post("/api/media/generate/music", json={"prompt": "calm piano", "duration": 9999},
                            headers=api_headers(auth_client)).status_code == 422
