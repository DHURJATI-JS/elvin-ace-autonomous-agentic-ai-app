"""Memory page: profile grouped by category, sensitive (health) memories behind the reveal toggle, the emotional
scope timeline (active / expired / invalidated with reason + source chat), CRUD, pinning, search and "forget X"."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from tests.conftest import api_headers


def _remember(kind: str, content: str, **kw):
    from app.services import memory

    return asyncio.run(memory.remember(kind, content, dedupe=False, **kw))


def _chat(client, title: str) -> int:
    return client.post("/api/chats", json={"title": title}, headers=api_headers(client)).json()["id"]


def test_memory_page_renders_with_disclaimer(auth_client, client):
    r = auth_client.get("/memory", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "Emotional state timeline" in r.text and "js/pages/memory.js" in r.text
    assert "Disclaimer" in r.text and "not a diagnosis" in r.text


def test_memory_api_requires_login(client):
    assert client.get("/api/memory/overview").status_code == 401
    assert client.get("/api/memories").status_code == 401


def test_profile_grouped_by_category_and_health_hidden(auth_client):
    like = _remember("like", "Likes: quokka photography walks")
    goal = _remember("goal", "Goal: run a half marathon in spring")
    health = _remember("health", "Health: migraine - \"I have a migraine today\"", meta={"condition": "migraine"})
    data = auth_client.get("/api/memory/overview?top=4").json()
    cats = {c["kind"]: c for c in data["categories"]}
    assert set(cats) >= {"like", "dislike", "emotion", "health", "goal", "relationship", "routine", "preference",
                         "fact", "event", "summary", "error", "skill_usage"}
    assert cats["like"]["label"] == "Likes" and cats["like"]["count"] >= 1
    assert any(i["id"] == like.id for i in cats["like"]["items"])
    assert any(i["id"] == goal.id for i in cats["goal"]["items"])
    assert cats["health"]["sensitive"] is True
    hidden = next(i for i in cats["health"]["items"] if i["id"] == health.id)
    assert hidden["hidden"] is True and hidden["content"] is None and hidden["meta"] == {}
    assert data["sensitivities"] is None  # conditions only with reveal=true
    revealed = auth_client.get("/api/memories?kind=health&reveal=true&limit=100").json()["items"]
    assert any(i["id"] == health.id and "migraine" in i["content"] for i in revealed)
    masked = auth_client.get("/api/memories?kind=health&limit=100").json()["items"]
    assert all(i["content"] is None for i in masked)
    # every list item belongs to the requested category
    likes = auth_client.get("/api/memories?kind=like&limit=100").json()
    assert likes["items"] and all(i["kind"] == "like" for i in likes["items"])


def test_emotion_timeline_active_expired_invalidated(auth_client):
    from app.services import memory

    tense_chat = _chat(auth_client, "Deadline worries")
    better_chat = _chat(auth_client, "Evening walk")
    asyncio.run(memory.process_user_message("I'm so stressed about the quarterly report", chat_id=tense_chat,
                                            message_id=None))
    old = _remember("emotion", "Felt tired: \"I am exhausted\"", valid_hours=6,
                    meta={"label": "exhausted", "polarity": "negative", "valence": -0.6})

    async def age() -> None:  # an older state whose 6 h scope has ended
        from app.db.session import get_sessionmaker
        from app.models.memory import Memory

        async with get_sessionmaker()() as db:
            row = await db.get(Memory, old.id)
            row.valid_from = datetime.now(UTC) - timedelta(hours=9)
            row.valid_until = datetime.now(UTC) - timedelta(hours=3)
            await db.commit()

    asyncio.run(age())
    asyncio.run(memory.process_user_message("Update: I'm feeling much better now", chat_id=better_chat,
                                            message_id=None))
    page = auth_client.get("/api/memory/emotions?limit=100").json()
    items = page["items"]
    stressed = next(m for m in items if m["meta"].get("label") == "stressed" and m["source_chat_id"] == tense_chat)
    assert stressed["status"] == "invalidated"
    assert "mood improved" in stressed["invalidation_reason"]
    assert stressed["invalidated_by_chat_id"] == better_chat
    assert stressed["invalidated_by_chat_title"] == "Evening walk"
    assert stressed["source_chat_title"] == "Deadline worries"
    assert stressed["valid_until"] and stressed["invalidated_at"]
    expired = next(m for m in items if m["id"] == old.id)
    assert expired["status"] == "expired" and expired["invalidated_at"] is None
    better = next(m for m in items if m["source_chat_id"] == better_chat and m["meta"].get("polarity") == "positive")
    assert better["status"] == "active"
    assert page["counts"]["active"] >= 1 and page["counts"]["expired"] >= 1 and page["counts"]["invalidated"] >= 1
    assert page["current_mood"]["polarity"] == "positive" and page["scope_hours"] == 6
    # the status filters of the category list agree
    inval = auth_client.get("/api/memories?kind=emotion&status=invalidated&limit=100").json()["items"]
    assert any(m["id"] == stressed["id"] for m in inval) and all(m["status"] == "invalidated" for m in inval)
    assert auth_client.get("/api/memories?status=bogus").status_code == 400


def test_create_edit_pin_delete(auth_client):
    h = api_headers(auth_client)
    r = auth_client.post("/api/memories",
                         json={"kind": "preference", "content": "Prefers answers as short bullet lists"},
                         headers=h)
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    assert r.json()["source"] == "user" and r.json()["kind"] == "preference"
    assert auth_client.post("/api/memories", json={"kind": "summary", "content": "x"},
                            headers=api_headers(auth_client)).status_code == 400
    assert auth_client.post("/api/memories", json={"kind": "like", "content": ""},
                            headers=api_headers(auth_client)).status_code == 422
    r = auth_client.patch(f"/api/memories/{mid}",
                          json={"pinned": True, "content": "Prefers short bullet lists, no fluff"},
                          headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["pinned"] is True and "no fluff" in r.json()["content"]
    first = auth_client.get("/api/memories?kind=preference&limit=5").json()["items"][0]
    assert first["id"] == mid  # pinned first
    assert auth_client.delete(f"/api/memories/{mid}", headers=api_headers(auth_client)).status_code == 200
    ids = [m["id"] for m in auth_client.get("/api/memories?kind=preference&limit=100").json()["items"]]
    assert mid not in ids
    assert auth_client.delete(f"/api/memories/{mid}", headers=api_headers(auth_client)).status_code == 404


def test_manual_positive_emotion_invalidates_negative_states(auth_client):
    h = api_headers(auth_client)
    neg = auth_client.post("/api/memories", json={"kind": "emotion", "content": "anxious about the exam",
                                                  "polarity": "negative"}, headers=h).json()
    assert neg["status"] == "active" and neg["valid_until"]
    pos = auth_client.post("/api/memories", json={"kind": "emotion", "content": "relieved, the exam went fine",
                                                  "polarity": "positive"}, headers=api_headers(auth_client)).json()
    assert pos["status"] == "active"
    items = auth_client.get("/api/memory/emotions?limit=100").json()["items"]
    again = next(m for m in items if m["id"] == neg["id"])
    assert again["status"] == "invalidated" and "Memory page" in again["invalidation_reason"]


def test_semantic_search_and_pagination(auth_client):
    for i in range(3):
        _remember("fact", f"Fact: the axolotl tank number {i} needs cool water")
    r = auth_client.get("/api/memory/search?q=axolotl tank water&limit=5").json()
    assert r["items"] and "axolotl" in r["items"][0]["content"] and "score" in r["items"][0]
    assert auth_client.get("/api/memory/search?q=").status_code == 400
    page1 = auth_client.get("/api/memories?kind=fact&limit=2").json()
    assert len(page1["items"]) == 2 and page1["next_offset"] == 2
    page2 = auth_client.get("/api/memories?kind=fact&limit=2&offset=2").json()
    assert not ({m["id"] for m in page1["items"]} & {m["id"] for m in page2["items"]})


def test_forget_everything_about_topic(auth_client):
    a = _remember("relationship", "Relationship: friend: Zebulon")
    b = _remember("like", "Likes: hiking with Zebulon on Sundays")
    keep = _remember("like", "Likes: hiking alone at dawn")
    preview = auth_client.post("/api/memory/forget/preview", json={"topic": "zebulon"},
                               headers=api_headers(auth_client)).json()
    ids = {m["id"] for m in preview["items"]}
    assert {a.id, b.id} <= ids and keep.id not in ids
    assert all("reason" in m for m in preview["items"])
    still = auth_client.get("/api/memories?kind=like&limit=100").json()["items"]
    assert any(m["id"] == b.id for m in still)  # the preview deletes nothing
    r = auth_client.post("/api/memory/forget", json={"ids": [a.id, b.id]}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["deleted"] == 2
    again = auth_client.post("/api/memory/forget/preview", json={"topic": "Zebulon"},
                             headers=api_headers(auth_client)).json()
    assert not ({a.id, b.id} & {m["id"] for m in again["items"]})
    assert any(m["id"] == keep.id for m in auth_client.get("/api/memories?kind=like&limit=100").json()["items"])
    assert auth_client.post("/api/memory/forget", json={"ids": []}, headers=api_headers(auth_client)).status_code == 422
