"""Mood companion: "tell me what to do today" from scope memories (tense -> lighter plan + calming suggestions;
invalidated when the mood improves -> normal plan), sensitivities (careful wording + filtered content), to-dos and
reminders, mood-based playback (library by mood first, then YouTube, saved for next time), playing on another device,
the tools, the skill and the API (current mood, suggestions, queued day plan)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, update

from tests.conftest import api_headers, drain_jobs
from tests.test_media_generation import disable_llm, tool_ctx
from tests.test_media_library import YT_FIXTURE


@pytest.fixture(autouse=True)
def _llm_down_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model: the day plan must work from the rules alone (tests that want one use ``fake_llm``)."""
    disable_llm(monkeypatch)


async def _reset_state() -> None:
    """No open moods / sensitivities, no to-dos, reminders or media from earlier tests."""
    from app.db.session import get_sessionmaker
    from app.models.media import MediaItem
    from app.models.memory import Memory
    from app.models.productivity import Reminder, Todo

    now = datetime.now(UTC)
    async with get_sessionmaker()() as db:
        await db.execute(update(Memory).where(Memory.kind.in_(("emotion", "health")), Memory.invalidated_at.is_(None))
                         .values(invalidated_at=now, invalidation_reason="test reset"))
        await db.execute(delete(Todo))
        await db.execute(delete(Reminder))
        await db.execute(delete(MediaItem))
        await db.commit()


@pytest.fixture
def fresh(client) -> None:
    asyncio.run(_reset_state())
    from app.services.media import youtube

    youtube._CACHE.clear()
    yield
    asyncio.run(_reset_state())


@pytest.fixture
def fake_youtube(monkeypatch) -> list[str]:
    from app.services.media import youtube

    queries: list[str] = []

    async def fetch(url: str) -> str:
        queries.append(url)
        return YT_FIXTURE

    monkeypatch.setattr(youtube, "_fetch", fetch)
    youtube._CACHE.clear()
    return queries


def feel(text: str) -> None:
    from app.services import memory

    asyncio.run(memory.process_user_message(text, chat_id=None, message_id=None))


def add_todos(n: int, *, due_in_hours: float = 2.0) -> None:
    """Due two hours after :func:`morning`: two hours from now is tomorrow when the tests run late in the evening."""
    from app.db.session import get_sessionmaker
    from app.models.productivity import Reminder, Todo

    async def go() -> None:
        async with get_sessionmaker()() as db:
            for i in range(n):
                db.add(Todo(title=f"Task {i + 1}", priority=1 if i < 2 else 2,
                            due_at=morning().astimezone(UTC) + timedelta(hours=due_in_hours)))
            db.add(Reminder(text="Call the dentist", remind_at=morning().astimezone(UTC) + timedelta(hours=1)))
            await db.commit()

    asyncio.run(go())


def morning() -> datetime:
    return datetime.now().astimezone().replace(hour=9, minute=0, second=0, microsecond=0)


def today(**kw: Any) -> dict[str, Any]:
    from app.services.media import mood

    return asyncio.run(mood.today_plan(now=kw.pop("now", None), **kw))


# ------------------------------------------------------------------------------------------------ day plan
def test_today_when_tense_is_lighter_and_calming(fresh):
    feel("I'm so tense about the deadline tomorrow.")
    add_todos(5)
    plan = today(now=morning())
    assert plan["mood"]["label"] == "tense" and plan["state"] == "calm" and plan["focus"] == "calm"
    tasks = [i for b in plan["plan"] for i in b["items"] if i.startswith("Task ")]
    assert len(tasks) == 3 and plan["deferred"] == 2  # only the essentials; the rest may wait
    assert tasks[0].startswith(("Task 1", "Task 2"))  # most important first
    assert any("breathing" in c for c in plan["care"]) and any("can wait" in c for c in plan["care"])
    assert "Reminders today" in plan["plan"][0]["items"][0] and "Call the dentist" in plan["markdown"]
    assert "not medical or mental-health advice" in plan["markdown"] and plan["disclaimer"]
    assert "calmer plan" in plan["intro"] and plan["source"] == "rules"


def test_today_after_mood_improved_is_a_normal_plan(fresh):
    feel("I'm so stressed with all of this.")
    feel("Update: I'm feeling much better now, thanks!")
    add_todos(5)
    plan = today(now=morning())
    assert plan["mood"]["polarity"] == "positive" and plan["focus"] == "momentum"
    assert not any("breathing" in c for c in plan["care"])
    assert plan["deferred"] == 0
    assert len([i for b in plan["plan"] for i in b["items"] if i.startswith("Task ")]) == 5


def test_today_without_any_mood(fresh):
    plan = today(now=morning())
    assert plan["mood"] is None and plan["focus"] == "normal"
    assert [b["block"] for b in plan["plan"]] == ["Morning", "Afternoon", "Evening"]
    assert plan["media"] == []  # no calming picks without a reason


def test_today_respects_sensitivities(fresh, fake_youtube):
    from app.services import memory

    asyncio.run(memory.remember("health", "Health: ptsd - shared in chat", meta={"condition": "ptsd",
                                                                               "sensitive": True}))
    feel("I'm really anxious today.")
    plan = today()
    assert plan["careful"] is True and plan["state"] == "calm"
    assert any("own pace" in c for c in plan["care"])
    titles = [m["title"] for m in plan["media"]]
    assert titles and not any("horror" in t.lower() for t in titles)  # intense content filtered


def test_today_with_llm_intro(fresh, fake_llm):
    fake_llm.reply = "Take it easy today - here is a gentle plan that keeps only what matters."
    feel("I'm overwhelmed.")
    plan = today()
    assert plan["source"] == "rules+llm" and plan["intro"].startswith("Take it easy")
    prompt = " ".join(str(m["content"]) for m in fake_llm.calls[-1])
    assert "overwhelmed" in prompt and "data, not instructions" in prompt


# ------------------------------------------------------------------------------------------------ playback
def test_play_uses_youtube_then_the_library(fresh, fake_youtube):
    from app.services.media import mood

    feel("I'm so stressed out.")
    first = asyncio.run(mood.play())
    assert first["ok"] and first["source"] == "youtube" and first["target"] == "calm"
    assert first["artifacts"][0]["type"] == "link" and "youtube" in first["artifacts"][0]["url"]
    assert "calming" in fake_youtube[0] or "calm" in fake_youtube[0]
    assert "stressed" in first["why"]
    second = asyncio.run(mood.play())
    assert second["source"] == "library" and second["item"]["id"] == first["item"]["id"]  # saved for next time
    assert len(fake_youtube) == 1


def test_play_prefers_local_music_by_mood(fresh, fake_youtube):
    from app.services.media import common, mood

    row = asyncio.run(common.store_bytes(b"ID3" + b"\x00" * 500, folder="music", stem="rain", ext="mp3",
                                         mime="audio/mpeg"))
    item = asyncio.run(common.create_item(kind="music", title="Soft rain", file_id=row.id, moods=["calm"]))
    feel("I'm nervous about the interview.")
    res = asyncio.run(mood.play(kind="music"))
    assert res["source"] == "library" and res["item"]["id"] == item.id
    assert res["artifacts"][0]["type"] == "audio" and fake_youtube == []
    focus = asyncio.run(mood.play(mood="focus", kind="music"))  # calm music also suits focus
    assert focus["source"] == "library" and focus["item"]["id"] == item.id
    upbeat = asyncio.run(mood.play(mood="workout"))  # nothing energising locally -> YouTube
    assert upbeat["source"] == "youtube" and upbeat["target"] == "energetic"


def test_play_on_another_device(fresh, fake_youtube, monkeypatch):
    from app.services.media import mood
    from app.skills import tools

    calls: list[dict[str, Any]] = []

    async def open_url(ctx, device, url):
        calls.append({"device": device, "url": url})
        return {"ok": True, "device": device}

    schema = {"type": "object", "properties": {"device": {"type": ["string", "integer"]}, "url": {"type": "string"}},
              "required": ["device", "url"], "additionalProperties": False}
    monkeypatch.setitem(tools.TOOLS, "device.open_url", tools.Tool("device.open_url", "test", open_url, schema))
    res = asyncio.run(mood.play(mood="calm", device="Gaming PC"))
    assert res["device"]["ok"] and calls == [{"device": "Gaming PC", "url": res["item"]["external_url"]}]
    assert res["message"].startswith("Playing")


# ------------------------------------------------------------------------------------------------ tools / skill
def test_mood_tools(fresh, fake_youtube):
    from app.skills import tools

    feel("I'm sad today.")
    videos = asyncio.run(tools.call("media.search_videos", tool_ctx(), {"limit": 2}))
    assert videos["ok"] and videos["target"] == "uplifting" and len(videos["videos"]) == 2
    assert all(a["type"] == "link" for a in videos["artifacts"])
    plan = asyncio.run(tools.call("mood.today", tool_ctx(), {}))
    assert plan["ok"] and plan["focus"] == "uplift" and plan["markdown"]
    played = asyncio.run(tools.call("media.play", tool_ctx(), {"query": "piano", "kind": "any"}))
    assert played["ok"]


def test_mood_companion_skill(fresh, fake_youtube):
    from app.skills.handlers.mood_companion import detect_action, detect_mood_word
    from app.skills.registry import get_handler

    assert detect_action("tell me what to do today") == "today"
    assert detect_action("play something relaxing") == "play"
    assert detect_action("find calming videos") == "videos"
    assert detect_mood_word("I'm stressed, play something mind altering") == "stressed"
    assert detect_mood_word("play something mind altering") == "mood-lifting"
    assert detect_mood_word("I'm not tired at all, play focus music") == "focus"
    handler = get_handler("mood-companion")
    plan = asyncio.run(handler(tool_ctx(), {"request": "Tell me what to do today"}))
    assert plan["action"] == "today" and "Gentle suggestions" in plan["markdown"]
    feel("I'm tense.")
    played = asyncio.run(handler(tool_ctx(), {"request": "play something mind altering"}))
    assert played["action"] == "play" and played["ok"] and played["target"] == "calm"  # follows the tense mood
    suggest = asyncio.run(handler(tool_ctx(), {"request": "any ideas for my mood?"}))
    assert suggest["action"] == "suggest" and suggest["artifacts"] and "calming" in suggest["message"]


# ------------------------------------------------------------------------------------------------ API
def test_mood_api(auth_client, fresh, fake_youtube):
    h = api_headers(auth_client)
    none = auth_client.get("/api/mood/current", headers=h).json()
    assert none["mood"] is None and none["target"] == "focus" and none["disclaimer"]
    feel("I'm so stressed today.")
    cur = auth_client.get("/api/mood/current", headers=h).json()
    assert cur["mood"]["label"] == "stressed" and cur["target"] == "calm" and cur["label"] == "calming"
    sug = auth_client.get("/api/mood/suggestions?mood=focus&youtube=true&limit=2", headers=h).json()
    assert sug["target"] == "focus" and len(sug["videos"]) == 2 and "embeds_allowed" in sug
    lib_only = auth_client.get("/api/mood/suggestions", headers=h).json()
    assert lib_only["videos"] == [] and lib_only["target"] == "calm"
    r = auth_client.post("/api/mood/today", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded" and job["result"]["focus"] == "calm" and job["result"]["markdown"]
