"""Insights feeds: RSS/Atom parsing (fixture XML), URL normalisation + dedupe, "Update now" job with live sync,
scam-feed knowledge learning, pagination + search, auth / CSRF."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from tests.conftest import api_headers, drain_jobs

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Fixture World News</title>
<item><title>Story one {tag}</title><link>https://news.example.com/a-{tag}?utm_source=rss&amp;id=1</link>
<description>&lt;p&gt;First &amp;amp; &lt;b&gt;best&lt;/b&gt; story&lt;/p&gt;</description>
<pubDate>Tue, 15 Dec 2026 10:00:00 GMT</pubDate><category>World</category></item>
<item><title>Story two {tag}</title><link>https://news.example.com/b-{tag}#comments</link>
<description>Second story</description><pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>Duplicate of one {tag}</title><link>https://NEWS.example.com/a-{tag}?id=1&amp;utm_medium=social</link>
<description>dup</description></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Fixture Atom</title>
<entry><title>Atom entry</title><link href="https://example.org/x"/><updated>2026-12-14T12:00:00Z</updated>
<summary>Atom summary text</summary></entry></feed>"""

SCAM_RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Trusted Scam Alerts</title>
<item><title>Scammers send fake toll payment texts {tag}</title><link>https://alerts.example.gov/toll-{tag}</link>
<description>Texts claim "your toll payment is overdue" and link to a phishing site asking for card data.</description>
<pubDate>Wed, 16 Dec 2026 07:00:00 GMT</pubDate></item>
<item><title>Agency publishes annual report {tag}</title><link>https://alerts.example.gov/report-{tag}</link>
<description>Nothing about tricks here.</description></item>
</channel></rss>"""


def rss(tag: str, template: bytes = RSS) -> bytes:
    return template.replace(b"{tag}", tag.encode())


class FakeResponse:
    def __init__(self, content: bytes, status: int = 200, ctype: str = "application/rss+xml") -> None:
        self.status_code = status
        self.content = content
        self.headers = {"content-type": ctype}
        self.url = "https://feed.example/"

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self):
        import json

        return json.loads(self.content)


def test_parse_rss_normalises_and_sorts():
    from app.services.insights.feeds import parse_feed

    items = parse_feed(rss("p1"), category="news", feed_url="https://feed.example/rss")
    assert [i["title"] for i in items][:2] == ["Story two p1", "Story one p1"]  # newest first
    one = next(i for i in items if i["title"] == "Story one p1")
    assert one["url"] == "https://news.example.com/a-p1?id=1"  # tracking params dropped
    assert one["summary"] == "First & best story"  # HTML stripped, entities decoded
    assert one["published_at"] == datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    assert one["tags"] == ["World"] and one["feed"] == "Fixture World News"
    two = next(i for i in items if i["title"] == "Story two p1")
    assert two["url"] == "https://news.example.com/b-p1"  # fragment dropped
    dup = next(i for i in items if i["title"].startswith("Duplicate"))
    assert dup["url"] == one["url"]  # same article once normalised


def test_parse_atom_and_reject_html():
    from app.services.insights.feeds import FeedError, parse_feed

    items = parse_feed(ATOM, category="news", feed_url="https://example.org/feed")
    assert len(items) == 1 and items[0]["url"] == "https://example.org/x" and items[0]["summary"] == "Atom summary text"
    with pytest.raises(FeedError):
        parse_feed(b"<html><body><p>not a feed", category="news", feed_url="https://x.example/")
    # content that looks like a local path is parsed as data, never opened as a file
    with pytest.raises(FeedError):
        parse_feed(b"C:/Windows/win.ini", category="news", feed_url="https://x.example/")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://Example.com/path?utm_source=x&b=2#frag", "https://example.com/path?b=2"),
        ("http://example.com", "http://example.com/"),
        ("https://example.com:443/a?fbclid=1", "https://example.com/a"),
        ("javascript:alert(1)", None),
        ("ftp://example.com/x", None),
    ],
)
def test_normalize_url(raw, expected):
    from app.services.insights.feeds import normalize_url

    assert normalize_url(raw) == expected


def test_store_items_dedupes_by_url(client):
    from app.db.session import get_sessionmaker
    from app.services.insights.feeds import parse_feed, store_items

    items = parse_feed(rss("dd"), category="news", feed_url="https://feed.example/rss")

    async def run():
        async with get_sessionmaker()() as db:
            first = await store_items(db, items)
            await db.commit()
            second = await store_items(db, items)
            await db.commit()
        return first, second

    first, second = asyncio.run(run())
    assert len(first) == 2  # the duplicate URL inside the feed is stored once
    assert second == []


def test_feeds_env_override(monkeypatch):
    from app.services.insights.feeds import DEFAULT_FEEDS, feeds_for

    monkeypatch.setenv("NEWS_FEEDS", "Mine|https://mine.example/rss, not a url ,https://other.example/feed")
    feeds = feeds_for("news")
    assert feeds == [
        {"name": "Mine", "url": "https://mine.example/rss"},
        {"name": "other.example", "url": "https://other.example/feed"},
    ]
    monkeypatch.delenv("NEWS_FEEDS")
    assert [f["url"] for f in feeds_for("news")] == [u for _, u in DEFAULT_FEEDS["news"]]
    with pytest.raises(ValueError):
        feeds_for("weather")


def _fake_feeds(monkeypatch, tag: str) -> list[dict]:
    from app.services.insights import feeds, net

    monkeypatch.setattr(feeds, "feeds_for", lambda c: [{"name": f"{c} fixture", "url": f"https://{c}.example/rss"}])
    bodies = {"news": rss(tag), "scam": rss(tag, SCAM_RSS), "market": rss(tag + "m")}

    async def fake_fetch(url, **kw):
        for cat, body in bodies.items():
            if url.startswith(f"https://{cat}.example"):
                return FakeResponse(body)
        return FakeResponse(b"", 404)

    monkeypatch.setattr(net, "fetch", fake_fetch)
    events: list[dict] = []

    async def record(user_id, entity, action, ident=None, data=None):
        events.append({"entity": entity, "action": action, "data": data})

    monkeypatch.setattr(feeds, "sync", record)
    return events


def test_update_now_job_stores_syncs_and_learns(auth_client, fake_llm, monkeypatch):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.memory import KnowledgeItem

    tag = uuid.uuid4().hex[:8]
    events = _fake_feeds(monkeypatch, tag)
    fake_llm.json_reply = {
        "is_technique": True,
        "title": f"Fake toll payment texts {tag}",
        "description": "Texts claim an unpaid toll and link to a card-stealing site.",
        "phrases": ["your toll payment is overdue"],
        "signals": ["unknown sender", "short link"],
        "channels": ["sms"],
        "severity": "high",
        "done": True,
    }
    h = api_headers(auth_client)
    r = auth_client.post(
        "/api/insights/update", json={"categories": ["news", "scam", "market"], "market": False}, headers=h
    )
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    # a second click while the job is queued returns the same job instead of starting another
    again = auth_client.post("/api/insights/update", json={"market": False}, headers=api_headers(auth_client))
    assert again.json() == {"job_id": job_id, "created": False}
    assert job_id in drain_jobs()
    job = auth_client.get(f"/api/jobs/{job_id}", headers=h).json()
    assert job["status"] == "succeeded", job
    cats = job["result"]["feeds"]["categories"]
    assert cats["news"]["new"] == 2 and cats["scam"]["new"] == 2
    bulk = [e for e in events if e["entity"] == "news" and e["action"] == "bulk"]
    assert {e["data"]["category"] for e in bulk} == {"news", "scam", "market"}
    items = auth_client.get("/api/insights/items?category=news&limit=50", headers=h).json()["items"]
    assert any(i["title"] == f"Story two {tag}" for i in items)
    status = auth_client.get("/api/insights/status", headers=h).json()
    assert status["last_ok"] and status["counts"]["news"] >= 2 and status["hour"] == 7

    async def learned():
        async with get_sessionmaker()() as db:
            return (
                (await db.execute(select(KnowledgeItem).where(KnowledgeItem.title == f"Fake toll payment texts {tag}")))
                .scalars()
                .all()
            )

    rows = asyncio.run(learned())
    assert len(rows) == 1
    k = rows[0]
    assert k.domain == "scam" and k.source_kind == "trusted_feed" and k.trust >= 0.7 and k.status == "active"
    assert "your toll payment is overdue" in k.indicators["phrases"]
    # the "annual report" item has no scam hint -> not even sent to the model
    assert all("annual report" not in str(c).lower() for c in fake_llm.calls)

    # running again: every URL is known -> nothing new, the technique is not duplicated
    r2 = auth_client.post("/api/insights/update", json={"market": False}, headers=api_headers(auth_client))
    drain_jobs()
    job2 = auth_client.get(f"/api/jobs/{r2.json()['job_id']}", headers=h).json()
    assert all(c["new"] == 0 for c in job2["result"]["feeds"]["categories"].values())
    assert len(asyncio.run(learned())) == 1


def test_technique_dedupe_by_title_similarity(client):
    from app.services.insights.knowledge_bridge import store_technique, title_similarity

    assert title_similarity("Fake toll payment text messages", "Fake toll-payment text message") > 0.82
    assert title_similarity("Fake toll payment text", "Romance investment scam") < 0.5
    tag = uuid.uuid4().hex[:6]
    first = asyncio.run(
        store_technique(
            {"title": f"Grandparent voice clone call {tag}", "description": "x", "phrases": ["grandma it's me"]},
            source_ref="https://a.example/1",
        )
    )
    second = asyncio.run(
        store_technique(
            {"title": f"Grandparent voice-clone calls {tag}", "description": "y", "phrases": ["I need bail money"]},
            source_ref="https://a.example/2",
        )
    )
    assert first[0] == "created" and second == ("duplicate", first[1])


def test_items_pagination_search_and_auth(auth_client, client):
    from app.db.session import get_sessionmaker
    from app.services.insights.feeds import store_items

    tag = uuid.uuid4().hex[:8]
    items = [
        {
            "category": "market",
            "feed": "Fixture",
            "title": f"Market item {i} {tag}" + (" copper rally" if i == 3 else ""),
            "url": f"https://m.example/{tag}/{i}",
            "summary": "prices",
            "published_at": None,
            "tags": [],
        }
        for i in range(25)
    ]

    async def seed():
        async with get_sessionmaker()() as db:
            await store_items(db, items)
            await db.commit()

    asyncio.run(seed())
    h = api_headers(auth_client)
    page1 = auth_client.get("/api/insights/items?category=market&limit=10", headers=h).json()
    assert len(page1["items"]) == 10 and page1["next_offset"] == 10
    found = auth_client.get(f"/api/insights/items?category=market&q=copper+rally+{tag}&limit=5", headers=h).json()
    assert found["items"] and found["items"][0]["title"].endswith("copper rally")
    assert auth_client.get("/api/insights/items?category=weather", headers=h).status_code == 400
    # CSRF is required for the update button
    bad = auth_client.post("/api/insights/update", json={}, headers={"Accept": "application/json"})
    assert bad.status_code == 403
    # pages render with the disclaimer, anonymous users are refused
    page = auth_client.get("/insights/scams", headers={"accept": "text/html"})
    assert (
        page.status_code == 200 and "Scam alerts summarise public reports" in page.text and "data-ai-send" in page.text
    )
    assert auth_client.get("/insights", follow_redirects=False).status_code == 303
    auth_client.cookies.clear()
    assert client.get("/api/insights/items", headers={"Accept": "application/json"}).status_code == 401


def test_learned_techniques_api(auth_client):
    h = api_headers(auth_client)
    body = auth_client.get("/api/insights/techniques?limit=5", headers=h).json()
    assert "items" in body and "next_offset" in body
