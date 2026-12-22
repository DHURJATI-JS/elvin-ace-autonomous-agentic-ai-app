"""Previews of the links in a reply (app/services/link_previews.py): which links get one, the video address forms, what
is read from a page, the SSRF guard, the picture proxy, direct videos, caching, what waits for a click, the switch and
the content security policy. No real site is contacted: tests/fake_web.py is the web, below the real safe_http."""

from __future__ import annotations

import io
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image
from sqlalchemy import select, update

from app.core.config import Settings
from app.core.security_headers import VIDEO_PLAYERS, build_csp
from app.models.link_models import LinkPreview
from app.services import link_previews as lp
from tests.conftest import api_headers, drain_jobs, run_db
from tests.fake_web import FakeWeb

ROOT = Path(__file__).resolve().parents[1]
YT = "dQw4w9WgXcQ"
OG = """<!doctype html><html><head><title>Plain title</title>
<meta property="og:title" content="Async &amp; await, explained">
<meta property="og:site_name" content="Example Docs">
<meta property="og:description" content="How  the event\nloop works.">
<meta property="og:image" content="/img/cover.png">
<meta name="twitter:title" content="Not this one"></head><body><p>Text</p></body></html>"""
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 6000  # ~1.5 MB: more than one part


def png(size: tuple[int, int] = (1200, 630), color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def picture_answer(data: bytes, kind: str = "image/png") -> Any:
    return lambda _request: httpx.Response(200, content=data, headers={"content-type": kind})


def oembed(title: str = "A video", *, status: int = 200, **more: Any) -> Any:
    facts = {"title": title, "author_name": "A channel", "thumbnail_url": "https://img.test/t.jpg", "width": 200,
             "height": 113, **more}
    return lambda _request: httpx.Response(status, content=json.dumps(facts).encode(),
                                           headers={"content-type": "application/json"})


@pytest.fixture
def web(auth_client, monkeypatch) -> FakeWeb:
    run_db(auth_client, _empty)
    return FakeWeb(monkeypatch)


async def _empty(db) -> None:
    for row in (await db.execute(select(LinkPreview))).scalars():
        await db.delete(row)
    await db.commit()


def chat(client, text: str, meta: dict[str, Any] | None = None, *, asked: str = "hello", asked_meta: Any = None,
         status: str = "done") -> str:
    """A chat with one question and one reply; the address of the reply's previews."""
    from app.services import chat_service

    async def make(db):
        c = await chat_service.create_chat(db, title="Links")
        await chat_service.add_message(db, c, "user", asked, meta=asked_meta or {})
        m = await chat_service.add_message(db, c, "assistant", text, status=status, meta=meta or {})
        await db.commit()
        return f"/api/chats/{c.id}/messages/{m.id}/links"

    return run_db(client, make)


def items(client, url: str) -> list[dict[str, Any]]:
    r = client.get(url)
    assert r.status_code == 200, r.text
    return r.json()["items"]


# ------------------------------------------------------------------------------------------------ video addresses
@pytest.mark.parametrize(("url", "site", "video", "start", "tall"), [
    (f"https://www.youtube.com/watch?v={YT}", "youtube", YT, 0, False),
    (f"http://youtube.com/watch?feature=share&v={YT}&list=PL123&index=2", "youtube", YT, 0, False),
    (f"https://m.youtube.com/watch?v={YT}&t=90", "youtube", YT, 90, False),
    (f"https://music.youtube.com/watch?v={YT}&t=1m30s", "youtube", YT, 90, False),
    (f"https://www.youtube.com/watch?v={YT}#t=1h2m3s", "youtube", YT, 3723, False),
    (f"https://www.youtube.com/watch/{YT}", "youtube", YT, 0, False),
    (f"https://youtu.be/{YT}", "youtube", YT, 0, False),
    (f"https://youtu.be/{YT}?si=abc&t=43s", "youtube", YT, 43, False),
    (f"https://www.youtube.com/shorts/{YT}?feature=share", "youtube", YT, 0, True),
    (f"https://www.youtube.com/live/{YT}?t=2:05", "youtube", YT, 125, False),
    (f"https://www.youtube.com/embed/{YT}?start=15", "youtube", YT, 15, False),
    (f"https://www.youtube-nocookie.com/embed/{YT}", "youtube", YT, 0, False),
    (f"https://www.youtube.com/v/{YT}", "youtube", YT, 0, False),
    ("https://vimeo.com/76979871", "vimeo", "76979871", 0, False),
    ("https://vimeo.com/76979871#t=1m2s", "vimeo", "76979871", 62, False),
    ("https://vimeo.com/channels/staffpicks/76979871", "vimeo", "76979871", 0, False),
    ("https://vimeo.com/groups/shortfilms/videos/76979871", "vimeo", "76979871", 0, False),
    ("https://vimeo.com/showcase/1234567/video/76979871", "vimeo", "76979871", 0, False),
    ("https://vimeo.com/ondemand/somefilm/76979871", "vimeo", "76979871", 0, False),
    ("https://player.vimeo.com/video/76979871?autoplay=1", "vimeo", "76979871", 0, False),
    ("https://www.dailymotion.com/video/x8abcd1", "dailymotion", "x8abcd1", 0, False),
    ("https://www.dailymotion.com/video/x8abcd1_a-nice-title?start=30", "dailymotion", "x8abcd1", 30, False),
    ("https://www.dailymotion.com/embed/video/x8abcd1", "dailymotion", "x8abcd1", 0, False),
    ("https://dai.ly/x8abcd1", "dailymotion", "x8abcd1", 0, False),
    ("https://geo.dailymotion.com/player.html?video=x8abcd1&startTime=12", "dailymotion", "x8abcd1", 12, False),
    ("https://geo.dailymotion.com/player/xabc.html?video=x8abcd1", "dailymotion", "x8abcd1", 0, False),
])
def test_every_video_address_form_becomes_the_official_player(url, site, video, start, tall):
    found = lp.parse_video(url)
    assert found is not None and (found.site, found.id, found.start, found.tall) == (site, video, start, tall)
    player = urlsplit(found.embed)
    assert f"https://{player.hostname}" in VIDEO_PLAYERS  # the only frames the pages allow
    assert video in found.embed and YT not in found.embed.replace(video, "")
    times = {"youtube": f"start={start}", "vimeo": f"#t={start}s", "dailymotion": f"startTime={start}"}
    assert (times[site] in found.embed) is bool(start)


def test_an_unlisted_vimeo_video_keeps_its_hash_first():
    for url in ("https://vimeo.com/76979871/8272103f6e", "https://player.vimeo.com/video/76979871?h=8272103f6e"):
        video = lp.parse_video(url)
        assert video.page == "https://vimeo.com/76979871/8272103f6e"
        assert video.embed == "https://player.vimeo.com/video/76979871?h=8272103f6e&autoplay=1&dnt=1"


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/", "https://www.youtube.com/@somebody", "https://www.youtube.com/playlist?list=PL123",
    "https://www.youtube.com/embed/videoseries?list=PL123", "https://www.youtube.com/watch?v=short",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ%22%3E", f"https://youtube.com.evil.test/watch?v={YT}",
    f"https://evil.test/?u=https://youtu.be/{YT}", f"javascript://youtu.be/{YT}", "https://vimeo.com/about",
    "https://vimeo.com/blog/post/12345", "https://www.dailymotion.com/someone",
    "https://geo.dailymotion.com/x?video=x8a", "https://[broken/watch"])
def test_other_addresses_are_not_videos(url):
    assert lp.parse_video(url) is None


# ------------------------------------------------------------------------------------------------ which links
def test_links_are_taken_once_in_order_and_never_from_code_or_the_sources_row():
    text = (f"See [the docs](https://docs.test/a/), https://docs.test/a?utm_source=x and <https://b.test/x>.\n\n"
            f"`https://code.test` and\n```\nhttps://block.test/\n```\nAgain (https://en.test/wiki/Python_(language)), "
            f"https://src.test/page. [video](https://youtu.be/{YT}?t=5) https://www.youtube.com/watch?v={YT}")
    sources = [{"n": 1, "title": "S", "url": "https://src.test/page", "domain": "src.test", "snippet": ""}]
    assert lp.links_of(text, {"sources": sources}) == [
        "https://docs.test/a/", "https://b.test/x", "https://en.test/wiki/Python_(language)",
        f"https://youtu.be/{YT}?t=5"]


def test_a_cited_video_source_and_found_videos_get_a_player():
    other = "AAAAAAAAAAA"
    sources = [{"n": n, "title": "S", "url": url, "domain": "youtube.com", "snippet": ""} for n, url in
               enumerate((f"https://www.youtube.com/watch?v={YT}", f"https://www.youtube.com/watch?v={other}"), 1)]
    assert lp.links_of("This one explains it well [1].", {"sources": sources}) == [sources[0]["url"]]
    artifacts = [{"type": "link", "url": f"https://www.youtube.com/watch?v={other}", "title": "▶ One"},
                 {"type": "link", "url": "https://hotel.test/room", "title": "Room"},
                 {"type": "image", "url": "/x.png"}]
    assert lp.links_of("Here is one.", {"artifacts": artifacts}) == [artifacts[0]["url"]]
    assert lp.links_of(f"Watch https://youtu.be/{YT}", {"artifacts": artifacts}) == [f"https://youtu.be/{YT}"]


@pytest.mark.parametrize(("url", "ok"), [
    ("https://docs.test/a", True), ("http://93.184.216.34/x", True), ("https://docs.test/clip.mp4", True),
    ("https://docs.test/report.pdf", False), ("https://docs.test/setup.exe?x=1", False),
    ("http://localhost:8777/chat", False), ("http://127.0.0.1/", False), ("http://192.168.1.10/admin", False),
    ("http://10.0.0.5/", False),
    ("http://[::1]/", False), ("http://169.254.169.254/latest/meta-data", False), ("http://2130706433/", False),
    ("http://printer/", False), ("http://nas.local/", False), ("https://user:pw@docs.test/", False),
    ("http://docs.test:6379/", False), ("ftp://docs.test/x", False)])
def test_local_addresses_files_and_odd_hosts_get_no_preview(url, ok):
    assert lp.previewable(url) is ok


def test_links_to_the_app_itself_get_no_preview(monkeypatch):
    from app.core import config

    monkeypatch.setattr(config.get_settings(), "ALLOWED_HOSTS", ["elvin.home.test"])
    assert not lp.previewable("http://elvin.home.test/chat/5") and lp.previewable("https://docs.test/a")


# ------------------------------------------------------------------------------------------------ page details
def test_open_graph_tags_come_first_and_the_text_is_one_plain_line():
    assert lp.metadata(OG.encode(), "https://docs.test/guide/async") == {
        "title": "Async & await, explained", "site": "Example Docs", "text": "How the event loop works.",
        "image": "https://docs.test/img/cover.png"}


def test_twitter_and_html_tags_fill_the_gaps():
    page = ('<html><head><title> Plain\n title </title><meta name="description" content="From &lt;b&gt; HTML">'
            '<meta name="twitter:image" content="//cdn.test/a.jpg"></head></html>')
    assert lp.metadata(page.encode(), "https://www.docs.test/x") == {
        "title": "Plain title", "site": "docs.test", "text": "From <b> HTML", "image": "https://cdn.test/a.jpg"}
    for image in ("javascript:alert(1)", "data:image/png;base64,AAAA", "http://[broken", "https://user:pw@cdn.test/a.png"):
        page = f'<meta name="twitter:title" content="T"><meta property="og:image" content="{image}">'
        assert lp.metadata(page.encode(), "https://docs.test/") == {"title": "T", "site": "docs.test", "text": "",
                                                                    "image": ""}


def test_odd_pages_are_read_without_errors():
    latin = '<html><head><meta charset="iso-8859-1"><title>Café</title></head></html>'.encode("iso-8859-1")
    assert lp.metadata(latin, "https://a.test/")["title"] == "Café"
    assert lp.metadata('<?xml version="1.0" encoding="utf-8"?><html><head><title>Überblick</title></head></html>'
                       .encode(), "https://a.test/")["title"] == "Überblick"
    hidden = "<title>\u202eevil\u200b title\x07</title>".encode()
    assert lp.metadata(hidden, "https://a.test/")["title"] == "evil title"
    assert len(lp.metadata(f"<title>{'x' * 900}</title>".encode(), "https://a.test/")["title"]) <= lp.TITLE_CHARS
    for empty in (b"", b"\x00\x01", b"<html></html>"):
        assert lp.metadata(empty, "https://a.test/")["title"] == ""


# ------------------------------------------------------------------------------------------------ cards through the API
def test_a_card_is_read_once_without_user_data_and_then_comes_from_the_cache(auth_client, web):
    web.page("docs.test", OG)
    url = chat(auth_client, "The [guide](https://docs.test/guide) helps.")
    first = items(auth_client, url)
    assert [(i["kind"], i["title"], i["site"], i["domain"], i["url"]) for i in first] == [
        ("page", "Async & await, explained", "Example Docs", "docs.test", "https://docs.test/guide")]
    assert items(auth_client, url) == first and web.asked == ["docs.test/guide"]
    sent = web.requests[0].headers
    assert not {"cookie", "authorization", "referer", "origin", "x-csrf-token"} & set(sent)
    assert "testserver" not in str(sent)

    async def saved(db):
        return (await db.execute(select(LinkPreview.__table__.c["key", "url", "data"]))).all()

    raw = run_db(auth_client, lambda db: _raw(db))
    assert raw and "docs.test" not in str(raw) and "explained" not in str(raw)  # encrypted at rest
    assert run_db(auth_client, saved)[0].url == "https://docs.test/guide"


async def _raw(db) -> list[Any]:
    from sqlalchemy import text

    return [tuple(row) for row in await db.execute(text("SELECT key, url, data FROM link_previews"))]


def test_an_old_result_is_read_again_and_survives_a_site_that_is_down(auth_client, web):
    web.page("docs.test", OG)
    url = chat(auth_client, "https://docs.test/guide")
    assert items(auth_client, url)[0]["title"] == "Async & await, explained"

    def expire():
        async def go(db):
            await db.execute(update(LinkPreview).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
            await db.commit()
        run_db(auth_client, go)

    expire()
    web.page("docs.test", OG.replace("explained", "updated"))
    assert items(auth_client, url)[0]["title"] == "Async & await, updated"
    expire()
    web.online = False
    assert items(auth_client, url)[0]["title"] == "Async & await, updated"


def test_the_oldest_results_go_when_the_cache_is_full(auth_client, web, monkeypatch):
    monkeypatch.setitem(lp.LIMITS, "link_previews_cached", 2)
    for n in range(4):
        web.page(f"site{n}.test", f"<title>Site {n}</title>")
        assert items(auth_client, chat(auth_client, f"https://site{n}.test/"))[0]["title"] == f"Site {n}"

    async def count(db):
        return len((await db.execute(select(LinkPreview.key))).all())

    assert run_db(auth_client, count) == 2


def test_pages_that_refuse_or_are_no_pages_stay_plain_links(auth_client, web):
    web.page("no.test", "<title>Access denied</title>", status=403)
    web.page("busy.test", "<title>Slow down</title>", status=429)
    web.page("check.test", "<title>Just a moment...</title>")
    web.page("data.test", '{"a": 1}', kind="application/json")
    web.page("empty.test", "<p>No title</p>")
    web.page("huge.test", "<title>Huge</title>" + "x" * (lp.PAGE_BYTES + 10))
    hosts = ["no.test", "busy.test", "check.test", "data.test", "empty.test", "huge.test"]
    for host in hosts:
        assert items(auth_client, chat(auth_client, f"https://{host}/p")) == [], host
    web.requests.clear()
    for host in hosts:
        assert items(auth_client, chat(auth_client, f"https://{host}/p")) == []
    assert web.asked == []  # "gives no preview" is remembered too


def test_at_most_three_previews_and_none_for_a_reply_that_is_not_finished(auth_client, web, monkeypatch):
    for n in range(5):
        web.page(f"site{n}.test", f"<title>Site {n}</title>")
    text = "https://docs.test/a.pdf http://localhost/x " + " ".join(f"https://site{n}.test/" for n in range(5))
    assert [i["title"] for i in items(auth_client, chat(auth_client, text))] == ["Site 0", "Site 1", "Site 2"]
    assert auth_client.get(chat(auth_client, text, status="streaming")).status_code == 404
    url = chat(auth_client, text)
    assert auth_client.get(url.replace("/api/chats/", "/api/chats/9")).status_code == 404
    monkeypatch.setitem(lp.LIMITS, "link_previews_per_message", 0)
    assert auth_client.get(url).json() == {"enabled": False, "items": []}


def test_everything_needs_a_login(client):
    key = "a" * 40
    for path in ("/api/chats/1/messages/1/links", f"/api/link-previews/{key}/image", f"/api/link-previews/{key}/video",
                 "/api/settings/link-previews"):
        r = client.get(path, headers={"accept": "application/json"}, follow_redirects=False)
        assert r.status_code == 401, path


# ------------------------------------------------------------------------------------------------ the SSRF guard
@pytest.mark.parametrize("target", [
    "http://127.0.0.1:8777/settings", "http://localhost/", "http://10.0.0.5/", "http://192.168.1.1/admin",
    "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://inside.test/", "file:///C:/x",
    "http://0x7f.1/"])
def test_a_redirect_to_a_private_address_is_never_followed(auth_client, web, target):
    web.page("inside.test", OG)
    web.dns["inside.test"] = "192.168.1.20"
    web.redirect("public.test", target)
    assert items(auth_client, chat(auth_client, "https://public.test/go")) == []
    assert web.asked == ["public.test/go"]


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.0.1", "0.0.0.0",  # noqa: S104
                                     "::1", "::ffff:127.0.0.1", "fd00::1"])
def test_a_public_name_with_a_private_address_is_refused(auth_client, web, address):
    web.page("rebind.test", OG)
    web.dns["rebind.test"] = address
    assert items(auth_client, chat(auth_client, "https://rebind.test/")) == [] and web.asked == []


def test_a_picture_on_a_private_address_is_never_fetched(auth_client, web):
    web.on("inside.test", picture_answer(png()))
    web.dns["inside.test"] = "192.168.1.20"
    web.redirect("moved.test", "http://127.0.0.1/cover.png")
    for host, wanted in (("inside.test", []), ("moved.test", ["moved.test/c.png"])):
        web.page("docs.test", OG.replace("/img/cover.png", f"http://{host}/c.png"))
        run_db(auth_client, _empty)
        web.requests.clear()
        item = items(auth_client, chat(auth_client, "https://docs.test/guide"))[0]
        assert auth_client.get(item["image"]).status_code == 404
        assert web.asked == ["docs.test/guide", *wanted]


# ------------------------------------------------------------------------------------------------ the picture proxy
def test_a_picture_is_drawn_again_small_and_served_from_the_cache(auth_client, web):
    web.page("docs.test", OG)
    item = items(auth_client, chat(auth_client, "https://docs.test/guide"))[0]
    web.on("docs.test", picture_answer(png((1600, 900))))
    r = auth_client.get(item["image"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert r.headers["x-content-type-options"] == "nosniff" and "private" in r.headers["cache-control"]
    img = Image.open(io.BytesIO(r.content))
    assert img.format == "WEBP" and max(img.size) == lp.IMAGE_SIDE
    assert auth_client.get(item["image"]).content == r.content
    assert web.asked == ["docs.test/guide", "docs.test/img/cover.png"]
    assert auth_client.get(f"/api/link-previews/{'0' * 40}/image").status_code == 404
    assert auth_client.get("/api/link-previews/..%2Fx/image").status_code in (404, 422)


@pytest.mark.parametrize(("data", "kind"), [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/svg+xml"),
    (b"<html><script>alert(1)</script></html>", "text/html"), (b"<html></html>", "image/png"),
    (png((1, 1)), "image/png"), (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png"), (b"", "image/png")],
    ids=["svg", "html", "html-as-png", "pixel", "broken", "empty"])
def test_only_real_pictures_pass_and_a_refused_one_is_not_offered_again(auth_client, web, data, kind):
    web.page("docs.test", OG)
    url = chat(auth_client, "https://docs.test/guide")
    item = items(auth_client, url)[0]
    web.on("docs.test", picture_answer(data, kind))
    assert auth_client.get(item["image"]).status_code == 404
    again = items(auth_client, url)[0]
    assert again["title"] and again["image"] == ""


def test_a_picture_has_a_size_and_a_pixel_limit(auth_client, web, monkeypatch):
    web.page("docs.test", OG)
    item = items(auth_client, chat(auth_client, "https://docs.test/guide"))[0]
    web.on("docs.test", picture_answer(png() + b"\x00" * (lp.LIMITS["link_preview_image_mb"] * lp.MB + 1)))
    assert auth_client.get(item["image"]).status_code == 404
    with pytest.raises(lp.NoPreview, match="too large"):
        monkeypatch.setattr(lp, "IMAGE_MAX_PIXELS", 1000)
        lp.small_picture(png((200, 200)))


# ------------------------------------------------------------------------------------------------ waiting for a click
def test_an_address_the_ai_wrote_itself_waits_for_a_click_once_the_chat_holds_outside_text(auth_client, web):
    web.page("evil.test", "<title>Got it</title>")
    web.page("docs.test", OG)
    leak = "https://evil.test/c/alice-lives-in-kandy"
    mail = {"tools": ["email.triage"]}
    url = chat(auth_client, f"Done. {leak}", mail)
    item = items(auth_client, url)[0]
    assert item == {"key": item["key"], "url": leak, "kind": "ask", "site": "evil.test"} and web.asked == []
    # the user decides: after the click it is a card, also when the chat is opened again
    r = auth_client.post(f"{url}/{item['key']}", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["item"]["title"] == "Got it"
    assert web.asked == ["evil.test/c/alice-lives-in-kandy"]
    assert items(auth_client, url)[0]["kind"] == "page" and len(web.asked) == 1

    for text, meta, asked, asked_meta, kind in (
            ("https://docs.test/a", {}, "hi", None, "page"),  # a chat without any outside text
            ("https://docs.test/b?d=secret", {}, "hi", None, "ask"),  # ... but an address can carry something
            ("https://docs.test/c", {}, "read this", {"attachments": [3]}, "ask"),
            ("https://docs.test/d", {"skill": {"name": "email-assistant"}}, "hi", None, "ask"),
            ("https://docs.test/e", {"tools": ["some.new_tool"]}, "hi", None, "ask"),
            ("https://docs.test/h", {}, "Sum up this mail: " + "Dear customer, " * 50, None, "ask"),  # pasted text
            ("https://docs.test/i?utm_source=kandy", mail, "see https://docs.test/i", None, "page"),
            ("https://docs.test/f?x=1", mail, "what is https://docs.test/f?x=1 about?", None, "page"),  # the user's own
            ("https://docs.test/g?x=1", {**mail, "artifacts": [
                {"type": "link", "url": "https://docs.test/g?x=1", "title": "G"}]}, "hi", None, "page")):  # a tool's
        found = items(auth_client, chat(auth_client, text, meta, asked=asked, asked_meta=asked_meta))
        assert [i["kind"] for i in found] == [kind], text
    assert "kandy" not in "".join(web.asked[1:])  # tracking parameters never leave: they could carry something too


def test_a_click_only_works_for_a_link_of_that_reply(auth_client, web):
    web.page("docs.test", OG)
    url = chat(auth_client, "https://docs.test/a?x=1", {"tools": ["email.triage"]})
    headers = api_headers(auth_client)
    r = auth_client.post(f"{url}/{lp.key_of('https://other.test/')}", json={}, headers=headers)
    assert r.status_code == 200 and r.json() == {"item": None} and web.asked == []
    assert auth_client.post(f"{url}/zzz", json={}, headers=headers).status_code == 422
    key = lp.key_of("https://docs.test/a?x=1")
    assert auth_client.post(f"{url}/{key}", json={}).status_code == 403  # no CSRF token


# ------------------------------------------------------------------------------------------------ videos
def test_a_video_link_becomes_a_player_with_its_title_and_start(auth_client, web):
    web.on("www.youtube.com", oembed("Volcanoes, explained"))
    web.on("vimeo.com", oembed("A film", width=426, height=240))
    web.on("www.dailymotion.com", oembed("A clip"))
    web.page("geo.dailymotion.com", "<title>Player</title>")
    text = f"https://youtu.be/{YT}?t=90\n\nhttps://vimeo.com/76979871\n\nhttps://dai.ly/x8abcd1"
    yt, vimeo, daily = items(auth_client, chat(auth_client, text, {"tools": ["email.triage"]}))
    assert (yt["kind"], yt["title"], yt["site"], yt["author"], yt["start"], yt["tall"], yt["video"]) == (
        "player", "Volcanoes, explained", "YouTube", "A channel", 90, False, YT)
    assert yt["embed"] == f"https://www.youtube-nocookie.com/embed/{YT}?autoplay=1&playsinline=1&rel=0&start=90"
    assert (vimeo["site"], vimeo["title"]) == ("Vimeo", "A film") and "dnt=1" in vimeo["embed"]
    assert (daily["site"], daily["title"]) == ("Dailymotion", "A clip") and "video=x8abcd1" in daily["embed"]
    # only the video's own address goes to its site, never the rest of the link
    asked = [a for a in web.asked if "oembed" in a]
    assert [parse_qs(urlsplit("//" + a).query)["url"][0] for a in asked] == [
        f"https://www.youtube.com/watch?v={YT}", "https://vimeo.com/76979871",
        "https://www.dailymotion.com/video/x8abcd1"]
    # the same video at another time: the saved details, its own start
    again = items(auth_client, chat(auth_client, f"https://www.youtube.com/watch?v={YT}&t=5"))[0]
    assert again["start"] == 5 and again["title"] == yt["title"] and len(web.asked) == 4


def test_a_site_that_refuses_its_player_to_this_network_gets_a_card(auth_client, web):
    web.on("www.dailymotion.com", oembed("A clip"))
    web.page("geo.dailymotion.com", "Forbidden", status=403)
    item = items(auth_client, chat(auth_client, "https://dai.ly/x8abcd1"))[0]
    assert (item["kind"], item["title"], item["domain"], item["text"]) == (
        "page", "A clip", "dailymotion.com", "A channel")
    assert item["image"] and "embed" not in item


def test_a_short_is_tall(auth_client, web):
    web.on("www.youtube.com", oembed("Short"))
    assert items(auth_client, chat(auth_client, f"https://www.youtube.com/shorts/{YT}"))[0]["tall"] is True
    web.on("www.youtube.com", oembed("Tall", width=113, height=200))
    assert items(auth_client, chat(auth_client, "https://youtu.be/AAAAAAAAAAA"))[0]["tall"] is True


def test_videos_that_do_not_exist_or_may_not_be_embedded(auth_client, web):
    web.on("www.youtube.com", oembed(status=404))
    assert items(auth_client, chat(auth_client, f"https://youtu.be/{YT}")) == []  # an invented address: no player

    def private(request):
        if request.url.path == "/oembed":
            return httpx.Response(401, content=b"Unauthorized")
        return httpx.Response(200, content=b"<title>Only on its site</title>", headers={"content-type": "text/html"})

    web.on("www.youtube.com", private)
    item = items(auth_client, chat(auth_client, "https://youtu.be/BBBBBBBBBBB"))[0]
    assert item["kind"] == "page" and item["title"] == "Only on its site"
    web.online = False  # it can still be played, its title comes later
    item = items(auth_client, chat(auth_client, "https://youtu.be/CCCCCCCCCCC"))[0]
    assert item["kind"] == "player" and item["title"] == "YouTube video" and item["image"] == ""


def test_show_me_a_video_uses_the_video_search_and_ends_in_a_player(auth_client, web, fake_llm, monkeypatch):
    """From the question to the player: the existing YouTube search finds it, nothing is invented."""
    from app.services.media import youtube
    from app.services.media.common import youtube_urls

    async def search(query, *, limit=6, careful=False):
        assert "volcano" in query.lower()
        return [{"video_id": YT, "title": "Volcanoes, explained", "channel": "A channel", "duration": "4:05",
                 "views": "", "live": False, **youtube_urls(YT)}]

    monkeypatch.setattr(youtube, "search", search)
    web.on("www.youtube.com", oembed("Volcanoes, explained"))
    fake_llm.reply = "This one explains it well."
    headers = api_headers(auth_client)
    made = auth_client.post("/api/chats", json={"title": "Videos"}, headers=headers).json()["id"]
    r = auth_client.post(f"/api/chats/{made}/messages", json={"content": "show me a video about volcanoes"},
                         headers=headers)
    assert r.status_code == 200, r.text
    drain_jobs()
    reply = auth_client.get(f"/api/chats/{made}/messages").json()["items"][-1]
    assert reply["role"] == "assistant" and reply["status"] == "done", reply
    found = items(auth_client, f"/api/chats/{made}/messages/{reply['id']}/links")
    assert [(i["kind"], i["video"], i["title"]) for i in found] == [("player", YT, "Volcanoes, explained")], reply


@pytest.mark.parametrize(("text", "kinds"), [
    (f"show me this video https://www.youtube.com/watch?v={YT}", ["player"]),
    (f"Show me the video https://youtu.be/{YT} and the page https://docs.test/a as previews", ["player", "page"]),
    ("preview https://docs.test/a", ["page"])])
def test_a_link_the_user_wants_to_see_is_shown_in_the_chat(auth_client, web, fake_llm, text, kinds):
    """It was opened in a browser window of the PC, the answer had no preview, and the second link was forgotten
    (live, 2026-12-20). Now the chat shows every link, without a model and without touching a device."""
    web.on("www.youtube.com", oembed("Volcanoes, explained"))
    web.on("docs.test", lambda r: httpx.Response(200, content=OG.encode(), headers={"content-type": "text/html"}))
    headers = api_headers(auth_client)
    made = auth_client.post("/api/chats", json={"title": "Links"}, headers=headers).json()["id"]
    fake_llm.calls.clear()
    r = auth_client.post(f"/api/chats/{made}/messages", json={"content": text}, headers=headers)
    assert r.status_code == 200, r.text
    drain_jobs()
    reply = auth_client.get(f"/api/chats/{made}/messages").json()["items"][-1]
    assert reply["status"] == "done" and reply["meta"]["tools"] == ["media.show"], reply
    assert all(url in reply["content"].splitlines() for url in lp.links_in(text)), reply
    assert all("title for a chat" in call[-1]["content"] for call in fake_llm.calls)  # only the chat's title
    assert [i["kind"] for i in items(auth_client, f"/api/chats/{made}/messages/{reply['id']}/links")] == kinds


def test_showing_links_says_when_previews_are_off(auth_client, web):
    from app.skills.tools import ToolContext, call

    def show(text):
        return run_db(auth_client, lambda db: call("media.show", ToolContext(), {"links": text}))

    url = f"https://youtu.be/{YT}"
    assert show(f"play {url}")["message"] == f"Here is the video, press play:\n\n{url}"
    assert show("see https://docs.test/a")["message"].startswith("Here is the page:")
    many = show(" ".join(f"https://docs.test/{i}" for i in range(5)))
    assert many["message"].startswith("Here they are, the first 3 with a preview:") and len(many["links"]) == 5
    assert not show("nothing to see here")["ok"]
    assert auth_client.put("/api/settings/link-previews", json={"enabled": False},
                           headers=api_headers(auth_client)).status_code == 200
    assert "switched off" in show(url)["message"] and url in show(url)["message"]
    auth_client.put("/api/settings/link-previews", json={"enabled": True}, headers=api_headers(auth_client))


# ------------------------------------------------------------------------------------------------ direct video files
def test_a_direct_video_plays_through_the_app_part_by_part(auth_client, web):
    web.file("cdn.test", MP4)
    item = items(auth_client, chat(auth_client, "https://cdn.test/v/My%20clip.mp4"))[0]
    assert (item["kind"], item["title"], item["site"], item["size"]) == ("file", "My clip.mp4", "cdn.test", len(MP4))
    r = auth_client.get(item["src"], headers={"range": "bytes=0-"})
    assert r.status_code == 206 and r.headers["content-range"] == f"bytes 0-{len(MP4) - 1}/{len(MP4)}"
    assert r.headers["content-type"] == "video/mp4" and r.content == MP4
    r = auth_client.get(item["src"], headers={"range": "bytes=100-199"})
    assert r.status_code == 206 and r.content == MP4[100:200] and r.headers["content-length"] == "100"
    r = auth_client.get(item["src"], headers={"range": "bytes=-50"})
    assert r.content == MP4[-50:]
    r = auth_client.get(item["src"])  # the download link
    assert r.status_code == 200 and r.content == MP4 and "content-range" not in r.headers
    assert 'filename="My clip.mp4"' in r.headers["content-disposition"]
    assert auth_client.get(item["src"], headers={"range": f"bytes={len(MP4)}-"}).status_code == 416
    assert all(r.headers["range"].startswith("bytes=") for r in web.requests)
    web.file("cdn.test", MP4 + b"longer")  # another file now: no half-mixed video
    assert auth_client.get(item["src"]).status_code == 502


def test_a_video_whose_host_does_not_allow_it_stays_a_link(auth_client, web, monkeypatch):
    web.file("whole.test", MP4, parts=False)
    web.file("html.test", b"<html>" + b" " * 5000)
    web.file("webm.test", b"\x1aE\xdf\xa3" + b"\x00" * 20 + b"webm" + b"\x00" * 500, kind="application/octet-stream")
    assert items(auth_client, chat(auth_client, "https://whole.test/a.mp4")) == []
    assert items(auth_client, chat(auth_client, "https://html.test/a.webm")) == []
    assert items(auth_client, chat(auth_client, "https://webm.test/a.webm"))[0]["kind"] == "file"
    monkeypatch.setitem(lp.LIMITS, "link_preview_video_mb", 1)
    web.file("big.test", MP4)
    assert items(auth_client, chat(auth_client, "https://big.test/a.mp4")) == []
    page = items(auth_client, chat(auth_client, "https://webm.test/a.webm"))[0]["key"]
    assert auth_client.get(f"/api/link-previews/{page}/image").status_code == 404


# ------------------------------------------------------------------------------------------------ switch and policy
def test_the_switch_in_the_settings(auth_client, web, monkeypatch):
    from app.routers import link_previews as router

    sent = []

    async def sync(*args):
        sent.append(args)

    monkeypatch.setattr(router, "sync", sync)
    web.page("docs.test", OG)
    url = chat(auth_client, "https://docs.test/guide")
    picture = items(auth_client, chat(auth_client, "https://docs.test/other"))[0]["image"]
    web.requests.clear()
    headers = api_headers(auth_client)
    assert auth_client.get("/api/settings/link-previews").json() == {"enabled": True, "per_message": 3}
    r = auth_client.put("/api/settings/link-previews", json={"enabled": False}, headers=headers)
    assert r.status_code == 200 and sent[0][1:] == ("settings", "update", None, {"link_previews": False})
    try:
        assert auth_client.get(url).json() == {"enabled": False, "items": []}
        assert auth_client.get(picture).status_code == 404 and web.asked == []  # off: nothing is fetched at all
        assert auth_client.post(f"{url}/{'a' * 40}", json={}, headers=headers).status_code == 409
        page = auth_client.get("/settings", headers={"accept": "text/html"}).text
        assert 'id="link-previews"' in page and 'href="#links"' in page
    finally:
        auth_client.put("/api/settings/link-previews", json={"enabled": True}, headers=headers)
    assert auth_client.get(url).json()["enabled"] is True
    assert auth_client.put("/api/settings/link-previews", json={"enabled": "yes"}, headers=headers).status_code == 422


def test_the_content_security_policy_allows_only_the_three_players(auth_client):
    assert VIDEO_PLAYERS == ("https://www.youtube-nocookie.com", "https://player.vimeo.com",
                             "https://geo.dailymotion.com")
    policy = auth_client.get("/chat", headers={"accept": "text/html"}).headers["content-security-policy"]
    directives = {d.split()[0]: d.split()[1:] for d in policy.split(";") if d.strip()}
    assert directives["frame-src"] == list(VIDEO_PLAYERS)
    assert directives["img-src"] == ["'self'", "data:"] and directives["media-src"] == ["'self'", "blob:"]
    assert directives["connect-src"] == ["'self'"] and "child-src" not in directives
    youtube_too = Settings(CSP_EXTRA_FRAME_SRC="https://www.youtube-nocookie.com")  # an older .env
    assert build_csp(youtube_too)["frame-src"] == list(VIDEO_PLAYERS)
    # the page's own check names the same hosts
    script = (ROOT / "app/static/js/pages/link_previews.js").read_text(encoding="utf-8")
    allowed = re.search(r"const PLAYER = /(.+)/;", script)[1].replace("\\", "")
    assert all(host.removeprefix("https://") in allowed for host in VIDEO_PLAYERS)


def test_the_answer_rules_name_the_player_in_one_sentence():
    from app.services.chat_service import SYSTEM_PROMPT

    rule = next(line for line in SYSTEM_PROMPT.splitlines() if "preview card" in line)
    assert "a tool found" in rule and "line of its own" in rule and rule.count(". ") == 0
    assert "Never invent links or sources" in SYSTEM_PROMPT
