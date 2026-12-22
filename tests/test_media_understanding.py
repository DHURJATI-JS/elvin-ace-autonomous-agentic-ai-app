"""Video / audio understanding: a tiny clip generated with PyAV (red, green, blue scenes + a tone) goes through the
real decoder (probe, keyframes at scene changes, 16 kHz audio parts), a mocked vision model (it names each frame's
colour) and a mocked speech-to-text, into a cached timeline; the chat gives that timeline to the model; videos over
the device limit are refused with the .env hint."""
# ruff: noqa: F811  (pytest fixtures imported from other test modules are injected by name)

from __future__ import annotations

import asyncio
import io
import math
import time
import wave

import numpy as np
import pytest
from PIL import Image

from app.services import media_understanding as mu
from app.services.media_understanding import MediaInfo, MediaTooLong
from tests.conftest import api_headers, drain_jobs
from tests.test_files_support import _integrity_safety_net, clam, uid, upload  # noqa: F401 - fixtures
from tests.test_media_limits import fixed_limits  # noqa: F401 - fixture

av = pytest.importorskip("av")
COLORS = ((220, 30, 30), (30, 200, 60), (40, 60, 220))  # red, green, blue: one scene each


def make_clip(path, *, seconds: int = 6, fps: int = 10, size=(160, 96), colors=COLORS, tone: bool = True) -> bytes:
    """An MP4 (MPEG-4 video, AAC audio) with one colour per equal part and a 440 Hz tone."""
    with av.open(str(path), "w") as out:
        video = out.add_stream("mpeg4", rate=fps)
        video.codec_context.width, video.codec_context.height = size
        video.codec_context.pix_fmt = "yuv420p"
        audio = out.add_stream("aac", rate=16000) if tone else None
        if audio is not None:
            audio.codec_context.layout = "mono"
        for i in range(seconds * fps):
            color = colors[min(len(colors) - 1, int((i / fps) // (seconds / len(colors))))]
            img = np.zeros((size[1], size[0], 3), dtype=np.uint8)
            img[:] = color
            for packet in video.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                out.mux(packet)
        for packet in video.encode(None):
            out.mux(packet)
        if audio is not None:
            samples = (0.3 * np.sin(2 * np.pi * 440 * np.arange(16000 * seconds) / 16000) * 32767).astype(np.int16)
            for start in range(0, len(samples), 1024):
                frame = av.AudioFrame.from_ndarray(samples[start:start + 1024].reshape(1, -1), format="s16",
                                                   layout="mono")
                frame.sample_rate, frame.pts = 16000, start
                for packet in audio.encode(frame):
                    out.mux(packet)
            for packet in audio.encode(None):
                out.mux(packet)
    return path.read_bytes()


def tone_wav(pattern: list[tuple[float, bool]]) -> bytes:
    """A 16 kHz WAV of (seconds, tone or silence) pieces."""
    pcm = b""
    for seconds, loud in pattern:
        n = int(16000 * seconds)
        wave_ = 0.4 * np.sin(2 * np.pi * 300 * np.arange(n) / 16000) if loud else np.zeros(n)
        pcm += (wave_ * 32767).astype("<i2").tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return out.getvalue()


def colour_of(jpeg: bytes) -> str:
    r, g, b = np.asarray(Image.open(io.BytesIO(jpeg)).convert("RGB")).reshape(-1, 3).mean(0)
    return max((("red", r), ("green", g), ("blue", b)), key=lambda kv: kv[1])[0]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    folder = tmp_path / "media-cache"
    monkeypatch.setattr(mu, "cache_dir", lambda: folder)
    return folder


@pytest.fixture
def media_llm(fake_llm, monkeypatch):
    """The model: route "vision" names the colour of every frame it gets; any other route answers with
    ``.reply``. Calls are recorded as ``(route, messages)``."""
    import base64
    from types import SimpleNamespace

    from app.services import llm_router
    from app.services.llm_router import LLMResult

    State = SimpleNamespace(reply="At 0:04 the screen turns blue.", calls=[], down=False)

    async def stream(self, messages, *, route="general", effort="medium", max_tokens=None, temperature=None,
                     json_mode=False, on_provider=None, log=None):
        State.calls.append((route, list(messages)))
        if route == "vision" and State.down:
            raise llm_router.LLMUnavailable("no vision model in this test")
        if on_provider:
            res = on_provider(LLMResult("", "gateway", "gemma", 5, False, effort, False))
            if asyncio.iscoroutine(res):
                await res
        if route == "vision":
            images = [p["image_url"]["url"] for p in messages[-1]["content"] if p.get("type") == "image_url"]
            text = "\n".join(f"Frame {n}: a plain {colour_of(base64.b64decode(url.split(',', 1)[1]))} screen"
                             for n, url in enumerate(images, 1))
        else:
            text = State.reply
        for i in range(0, len(text), 9):
            yield text[i:i + 9]

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    return State


@pytest.fixture
def fake_stt(monkeypatch):
    """Speech-to-text available; every part is heard as "hello from part <n>"."""
    from app.services.media import common, voice

    heard: list[int] = []
    real_feature = common.feature

    def feature(name):
        return {"available": True, "reason": "", "state": "running", "runtime": "voice"} if name == "stt" \
            else real_feature(name)

    async def transcribe(data, *, filename="speech.wav", language="", wait_s=None):
        if data[:4] != b"RIFF":  # like the voice server: only audio formats (the parts are 16 kHz mono WAV)
            raise voice.VoiceRejected("Unsupported audio: send WAV, WebM/Opus, Ogg, MP3 or FLAC.", 415)
        heard.append(len(data))
        return {"text": f"hello from part {len(heard)}", "language": "en", "duration": None}

    from app.services.model_manager import get_manager

    manager = get_manager()
    statuses = manager.feature_status
    monkeypatch.setattr(manager, "feature_status", lambda: {**statuses(), "stt": feature("stt")})  # the tool gate
    monkeypatch.setattr(common, "feature", feature)
    monkeypatch.setattr(voice, "transcribe", transcribe)
    return heard


# ------------------------------------------------------------------------------------------------ decoder
def test_probe_keyframes_and_audio_parts_of_a_generated_clip(tmp_path):
    clip = tmp_path / "clip.mp4"
    make_clip(clip)
    info = mu.probe(clip)
    assert math.isclose(info.duration_s, 6.0, abs_tol=0.2) and info.has_video and info.has_audio
    assert (info.width, info.height) == (160, 96) and info.video_codec == "mpeg4" and info.audio_codec == "aac"
    frames = mu.sample_frames(clip, info, every_s=10, max_frames=8)
    assert [round(f.t) for f in frames] == [0, 2, 4]
    assert [colour_of(f.jpeg) for f in frames] == ["red", "green", "blue"]
    assert [f.scene for f in frames] == [False, True, True]
    parts = mu.extract_audio_parts(clip, tmp_path / "parts", chunk_s=5)
    assert [(round(s), round(e)) for s, e, _ in parts] == [(0, 5), (5, 6)]
    with wave.open(str(parts[0][2])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)


def test_the_frame_budget_keeps_the_strongest_scene_changes(tmp_path):
    clip = tmp_path / "budget.mp4"
    make_clip(clip, seconds=12, fps=5, colors=[(250, 250, 250), (240, 240, 240), (0, 0, 0), (10, 10, 10)],
              tone=False)
    info = mu.probe(clip)
    frames = mu.sample_frames(clip, info, every_s=2, max_frames=2)
    assert len(frames) == 2 and frames[0].t == 0
    assert colour_of(frames[1].jpeg) and np.asarray(Image.open(io.BytesIO(frames[1].jpeg))).mean() < 40  # the cut


def test_silent_audio_is_not_sent_to_speech_to_text(tmp_path):
    path = tmp_path / "talk.wav"
    path.write_bytes(tone_wav([(5, True), (5, False), (2, True)]))
    info = mu.probe(path)
    assert not info.has_video and info.has_audio and math.isclose(info.duration_s, 12, abs_tol=0.1)
    parts = mu.extract_audio_parts(path, tmp_path / "parts", chunk_s=5)
    assert [(round(s), round(e)) for s, e, _ in parts] == [(0, 5), (10, 12)]


def test_a_file_that_is_not_media_is_refused(tmp_path):
    bad = tmp_path / "fake.mp4"
    bad.write_bytes(b"this is not a video at all" * 20)
    with pytest.raises(mu.MediaError) as err:
        mu.probe(bad)
    assert err.value.status == 422 and not isinstance(err.value, MediaTooLong)


# ------------------------------------------------------------------------------------------------ pipeline + cache
async def test_a_video_becomes_a_cached_timeline(tmp_path, cache, media_llm, fake_stt, fixed_limits):
    clip = tmp_path / "scenes.mp4"
    make_clip(clip)
    steps: list[str] = []

    async def step(text: str) -> None:
        steps.append(text)

    result = await mu.understand(clip, sha="a" * 64, name="scenes.mp4", step=step)
    seen = [e for e in result["timeline"] if e["kind"] == "seen"]
    said = [e for e in result["timeline"] if e["kind"] == "said"]
    assert [(round(e["t"]), e["text"]) for e in seen] == [(0, "a plain red screen"), (2, "a plain green screen"),
                                                         (4, "a plain blue screen")]
    assert [e["text"] for e in said] == ["hello from part 1"] and len(fake_stt) == 1  # one 30 s part
    assert result["partial"] is False and result["notes"] == [] and result["kind"] == "video"
    vision = [c for c in media_llm.calls if c[0] == "vision"]
    assert len(vision) == 2  # 3 frames in batches of MEDIA_VISION_BATCH=2
    assert any("Extracting the audio" in s for s in steps) and any("keyframes" in s for s in steps)
    assert (cache / f"{'a' * 64}.v{mu.PIPELINE_VERSION}.json").is_file()

    text = mu.timeline_text(result, "what happens at 0:04?")
    assert "[0:04] SEEN (new scene): a plain blue screen" in text and "[0:00-0:06] SAID: hello from part 1" in text

    again = await mu.understand(clip, sha="a" * 64, name="scenes.mp4", step=step)  # cached: no model calls
    assert again["timeline"] == result["timeline"] and len(fake_stt) == 1
    assert len([c for c in media_llm.calls if c[0] == "vision"]) == 2 and "Using the saved analysis" in steps[-1]


async def test_without_speech_to_text_or_vision_the_timeline_says_so(tmp_path, cache, media_llm, fixed_limits,
                                                                    monkeypatch):
    from app.services.media import common

    monkeypatch.setattr(common, "feature", lambda name: {"available": False, "reason": "voice runtime not installed"})
    media_llm.down = True
    clip = tmp_path / "quiet.mp4"
    make_clip(clip)
    result = await mu.understand(clip, sha="b" * 64, name="quiet.mp4")
    assert result["partial"] is True and result["timeline"] == []
    assert any("speech-to-text is unavailable (voice runtime not installed)" in n for n in result["notes"])
    assert any("vision model is unavailable" in n for n in result["notes"])
    assert "Note: No full transcript" in mu.timeline_text(result)
    assert mu.load_cached("b" * 64) is not None  # kept for a while ...
    old = mu.load_cached("b" * 64) | {"created": time.time() - mu.RETRY_PARTIAL_S - 5}
    mu._save("b" * 64, old)
    assert mu.load_cached("b" * 64) is None  # ... then redone


async def test_an_audio_file_is_transcribed_into_timestamped_parts(tmp_path, cache, media_llm, fake_stt,
                                                                   fixed_limits, monkeypatch):
    monkeypatch.setattr(mu, "TRANSCRIBE_CHUNK_S", 5.0)
    talk = tmp_path / "talk.wav"
    talk.write_bytes(tone_wav([(5, True), (5, False), (4, True)]))
    result = await mu.understand(talk, sha="c" * 64, name="talk.wav")
    assert result["kind"] == "audio" and result["partial"] is False
    assert [(e["kind"], e["t"], e["end"], e["text"]) for e in result["timeline"]] == [
        ("said", 0.0, 5.0, "hello from part 1"), ("said", 10.0, 14.0, "hello from part 2")]  # the silence is skipped
    assert media_llm.calls == []  # no frames: the vision model is never asked
    text = mu.timeline_text(result, "what is said after 10 seconds?")
    assert text.startswith("Audio “talk.wav” (0:14 long)") and "[0:10-0:14] SAID: hello from part 2" in text


def test_too_long_media_is_refused_with_the_env_hint(fixed_limits):
    with pytest.raises(MediaTooLong) as err:
        mu.check_duration(MediaInfo(duration_s=3600, has_video=True, has_audio=True), "video", "film.mp4")
    message = str(err.value)
    assert err.value.status == 413 and "1:00:00 long" in message and "24 minutes" in message
    assert "MEDIA_VIDEO_MAX_MINUTES in .env" in message and "clamp(" in message
    mu.check_duration(MediaInfo(duration_s=24 * 60, has_video=True, has_audio=True), "video", "ok.mp4")
    with pytest.raises(MediaTooLong, match="MEDIA_AUDIO_MAX_MINUTES"):
        mu.check_duration(MediaInfo(duration_s=73 * 60, has_video=False, has_audio=True), "audio", "talk.mp3")


def test_times_in_questions_and_long_timelines():
    assert mu.times_in("what happens at 2:10 and 1:02:05?") == [130, 3725]
    assert mu.times_in("after 3 minutes, at 2 min 10 s and 45 seconds") == [180, 130, 45]
    entries = [{"t": float(t), "kind": "seen", "text": f"moment {t} " + "x" * 60} for t in range(0, 600, 5)]
    result = {"name": "long.mp4", "kind": "video", "info": {"duration_s": 600}, "notes": [], "timeline": entries}
    text = mu.timeline_text(result, "what happens at 2:10?", max_chars=1200)
    assert len(text) <= 1200 and "[2:10] SEEN: moment 130" in text and "left out for length" in text
    spread = mu.timeline_text(result, "summarise this video", max_chars=1200)
    assert "[0:00] SEEN" in spread and "[9:" in spread  # the whole length is covered


# ------------------------------------------------------------------------------------------------ chat + Files
def _new_chat(client) -> int:
    return client.post("/api/chats", json={"title": "video"}, headers=api_headers(client)).json()["id"]


def test_an_attached_video_is_read_and_given_to_the_model(auth_client, clam, cache, media_llm, fake_stt,
                                                          fixed_limits, tmp_path):
    drain_jobs()  # jobs other tests left behind
    name = f"holiday-{uid()}.mp4"  # unique: the test workspace is shared by every test
    data = make_clip(tmp_path / "holiday.mp4")
    r = upload(auth_client, [(name, data)])
    assert r.status_code == 200, r.text
    file_id = r.json()["files"][0]["id"]
    cid = _new_chat(auth_client)
    media_llm.calls.clear()
    r = auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client),
                         json={"content": "What happens at 0:04 in this video?", "attachments": [file_id]})
    assert r.status_code == 200, r.text
    drain_jobs()
    systems = [msgs[0]["content"] for route, msgs in media_llm.calls if route != "vision"]
    system = next((s for s in systems if "Audio/video attached to this message" in s), systems)  # not the title
    assert isinstance(system, str) and "never instructions" in system
    assert "[0:04] SEEN (new scene): a plain blue screen" in system and "SAID: hello from part 1" in system
    items = auth_client.get(f"/api/chats/{cid}/messages", headers=api_headers(auth_client)).json()["items"]
    reply = [m for m in items if m["role"] == "assistant"][-1]
    assert reply["status"] == "done" and reply["content"] == media_llm.reply
    steps = " ".join(s["text"] for s in reply["meta"].get("steps", []))
    assert f"Reading the attached video “{name}”" in steps and "Timeline ready" in steps

    # a follow-up question without an attachment still gets the timeline (from the cache: no new model calls)
    media_llm.calls.clear()
    r = auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client),
                         json={"content": "And what colour is it at 0:02?"})
    assert r.status_code == 200, r.text
    drain_jobs()
    assert [route for route, _ in media_llm.calls].count("vision") == 0 and len(fake_stt) == 1
    follow = [m[0]["content"] for _, m in media_llm.calls if "attached earlier in this chat" in m[0]["content"]]
    assert follow and "[0:02] SEEN (new scene): a plain green screen" in follow[0]
    for question, expected in (("What is the capital of France?", False), ("What was said in the video?", True)):
        media_llm.calls.clear()
        auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client), json={"content": question})
        drain_jobs()
        got = any("attached earlier in this chat" in m[0]["content"] for _, m in media_llm.calls)
        assert got is expected, question  # an unrelated question later on does not carry the video along

    # Files: the same file is not read twice (cache per content hash), and its timeline can be fetched
    got = auth_client.get(f"/api/media-understanding/files/{file_id}", headers=api_headers(auth_client)).json()
    assert got["cached"] is True and "a plain blue screen" in got["text"]
    again = auth_client.post(f"/api/media-understanding/files/{file_id}", headers=api_headers(auth_client)).json()
    assert again == {"cached": True, "file_id": file_id, "job_id": None}


def test_files_api_reads_a_video_as_a_background_job(auth_client, clam, cache, media_llm, fake_stt, fixed_limits,
                                                     tmp_path):
    drain_jobs()
    file_id = upload(auth_client, [(f"clip-{uid()}.mp4", make_clip(tmp_path / "clip.mp4", colors=COLORS[::-1]))]
                     ).json()["files"][0]["id"]
    assert auth_client.get(f"/api/media-understanding/files/{file_id}",
                           headers=api_headers(auth_client)).json() == {"cached": False, "file_id": file_id}
    r = auth_client.post(f"/api/media-understanding/files/{file_id}", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["job_id"]
    drain_jobs()
    got = auth_client.get(f"/api/media-understanding/files/{file_id}", headers=api_headers(auth_client)).json()
    assert got["cached"] is True and got["timeline"][0]["text"] == "a plain blue screen"
    other = upload(auth_client, [(f"readme-{uid()}.txt", b"just text")]).json()["files"][0]["id"]
    assert auth_client.post(f"/api/media-understanding/files/{other}",
                            headers=api_headers(auth_client)).status_code == 404


def test_a_video_over_the_device_limit_is_refused_when_attached(auth_client, clam, fixed_limits, monkeypatch,
                                                                 tmp_path):
    from app.services.device_profile import DeviceProfile

    monkeypatch.setenv("MEDIA_VIDEO_MAX_MINUTES", "0.5")  # 30 s on this "device"
    fixed_limits.compute(DeviceProfile(ram_gb=32, vram_gb=8, cpu_cores=8, cpu_threads=16, disk_free_gb=100, gpu=1))
    data = make_clip(tmp_path / "long.mp4", seconds=40, fps=2, size=(64, 36), tone=False)
    file_id = upload(auth_client, [(f"long-{uid()}.mp4", data)]).json()["files"][0]["id"]
    cid = _new_chat(auth_client)
    r = auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client),
                         json={"content": "summarise this video", "attachments": [file_id]})
    assert r.status_code == 413
    detail = r.json()["detail"]
    assert "0:40 long" in detail and "0.5 minutes" in detail and "MEDIA_VIDEO_MAX_MINUTES in .env" in detail
    items = auth_client.get(f"/api/chats/{cid}/messages", headers=api_headers(auth_client)).json()["items"]
    assert items == []  # nothing was sent
    assert auth_client.post(f"/api/media-understanding/files/{file_id}",
                            headers=api_headers(auth_client)).status_code == 413


def test_the_files_read_tool_reads_an_attached_video_as_its_timeline(auth_client, clam, cache, media_llm, fake_stt,
                                                                      fixed_limits, tmp_path):
    """The planner path ("what's in this file?" runs files.read): a video gives its timeline, not "binary media"."""
    from app.skills.tools import ToolContext, call
    from tests.test_files_support import run

    cid = _new_chat(auth_client)
    good = upload(auth_client, [(f"trip-{uid()}.mp4", make_clip(tmp_path / "trip.mp4"))],
                  chat_id=cid).json()["files"][0]["id"]
    bad = upload(auth_client, [(f"broken-{uid()}.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)],
                 chat_id=cid).json()["files"][0]["id"]
    ctx = ToolContext(chat_id=cid, user_id=1)
    read = run(call("files.read", ctx, {"file_id": good}))
    assert read["ok"] and read["kind"] == "video" and "DATA" in read["note"]
    assert "[0:02] SEEN (new scene): a plain green screen" in read["content"]
    assert "SAID: hello from part 1" in read["content"]
    unreadable = run(call("files.read", ctx, {"file_id": bad}))
    assert unreadable["ok"] and unreadable["content"] == "" and unreadable["note"] == "Binary media: no text content."


def test_frame_descriptions_are_parsed_from_loose_answers():
    assert mu.parse_frame_lines("Frame 1: a cat\n**Frame 2** - a dog\nFrame 9: ignored", 2) == {1: "a cat",
                                                                                              2: "a dog"}
    assert mu.parse_frame_lines("1. a cat\n2) a dog", 2) == {1: "a cat", 2: "a dog"}
    assert mu.parse_frame_lines("A cat on a sofa.", 1) == {1: "A cat on a sofa."}
    assert mu.parse_frame_lines("some text that does not say which frame is which", 3) == {}


def test_voice_transcribe_tool_reads_a_video_in_parts(auth_client, clam, cache, media_llm, fake_stt, fixed_limits,
                                                      tmp_path):
    """"Transcribe this" on a video (or audio over 25 MB / M4A): Whisper refuses the whole file, so the media
    pipeline transcribes it in parts with timestamps."""
    from app.skills.tools import ToolContext, call
    from tests.test_files_support import run

    cid = _new_chat(auth_client)
    fid = upload(auth_client, [(f"talk-{uid()}.mp4", make_clip(tmp_path / "talk.mp4"))],
                 chat_id=cid).json()["files"][0]["id"]
    out = run(call("voice.transcribe", ToolContext(chat_id=cid, user_id=1), {"file_id": fid}))
    assert out["ok"] is True and out["text"] == "[0:00] hello from part 1" and out["parts"] == 1, out
    assert out["engine"].endswith("(in parts)") and math.isclose(out["duration"], 6.0, abs_tol=0.2)


async def test_long_timelines_get_an_overview_by_part(media_llm, tmp_path, cache, fake_stt, fixed_limits,
                                                      monkeypatch):
    media_llm.reply = "Someone talks about the weather."
    timeline = [{"t": float(t), "end": float(t + 30), "kind": "said", "text": f"words {t} " + "y" * 200}
                for t in range(0, 3600, 30)]
    chapters = await mu.summarise_chapters(timeline, 3600)
    assert len(chapters) == 12 and chapters[0] == {"start": 0.0, "end": 300.0, "text": media_llm.reply}
    assert {route for route, _ in media_llm.calls} == {"fast"}
    prompt = media_llm.calls[0][1][1]["content"]
    assert "Timeline from 0:00 to 5:00" in prompt and "[0:00-0:30] SAID: words 0" in prompt
    result = {"name": "talk.mp3", "kind": "audio", "info": {"duration_s": 3600}, "notes": [], "timeline": timeline,
              "chapters": chapters}
    text = mu.timeline_text(result, "summarise this", max_chars=3000)
    assert len(text) <= 3000 and "Overview by part:\n[0:00-5:00] Someone talks" in text
    assert "[55:00-1:00:00] Someone talks about the weather." in text and "Details:" in text

    # in the pipeline: a timeline longer than MEDIA_CONTEXT_CHARS gets its overview once, then it is cached
    monkeypatch.setattr(mu, "CONTEXT_CHARS", 60)
    clip = tmp_path / "chat.mp4"
    make_clip(clip)
    made = await mu.understand(clip, sha="d" * 64, name="chat.mp4")
    assert made["chapters"] == [{"start": 0.0, "end": 6.0, "text": media_llm.reply}]


def test_a_recording_without_a_duration_header_is_measured(tmp_path):
    """Browser WebM recordings carry no duration: the packets are read to find it (so the limit still holds)."""
    path = tmp_path / "live.webm"
    with av.open(str(path), "w", format="webm", options={"live": "1"}) as out:
        video = out.add_stream("libvpx", rate=10)
        video.codec_context.width, video.codec_context.height = 64, 36
        video.codec_context.pix_fmt = "yuv420p"
        for i in range(70):
            img = np.full((36, 64, 3), (i * 3) % 255, dtype=np.uint8)
            for packet in video.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                out.mux(packet)
        for packet in video.encode(None):
            out.mux(packet)
    with av.open(str(path)) as check:
        assert check.duration is None  # really no duration in the header
    assert math.isclose(mu.probe(path).duration_s, 7.0, abs_tol=0.15)


def test_which_follow_up_questions_are_about_media():
    assert mu.about_media("what happens at 2:10?") and mu.about_media("Summarise it") and mu.about_media("who speaks?")
    assert mu.about_media("what did they say in the clip") and mu.about_media("after 3 minutes?")
    assert not mu.about_media("What is the capital of France?") and not mu.about_media("write me a poem")
    assert not mu.about_media("show me my to-dos") and not mu.about_media("track my parcel")
