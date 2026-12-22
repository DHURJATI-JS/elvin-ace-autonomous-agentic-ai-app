"""Link previews in the REAL chat page (headless Chromium through Playwright, no server needed): the app answers every
request of the page through the test client, with its real headers, so the strict CSP applies; the linked sites are
tests/fake_web.py. Covers the cards, "nothing from a video site before play", the official players (start time, 9:16
shorts, stop), a reply that is drawn again while its video plays, a direct video with the app's download link, "Show
preview", the settings switch and a phone-sized window. Skipped when Chromium is not installed."""

from __future__ import annotations

import io
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from tests.conftest import run_db
from tests.fake_web import FakeWeb
from tests.test_link_previews import OG, YT, _empty, oembed, picture_answer, png
from tests.test_web_sources_ui import Window, chromium  # noqa: F401 - the fixture is used by name

SHORT = "AAAAAAAAAAA"
EVIL = "<img src=x onerror=window.__pwned=1>Evil title"
DESKTOP = {"width": 1280, "height": 900}


@pytest.fixture
def web(auth_client, monkeypatch) -> FakeWeb:
    run_db(auth_client, _empty)
    web = FakeWeb(monkeypatch)

    def docs(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/img/"):
            return picture_answer(png((800, 420)))(request)
        page = OG.replace("Async &amp; await, explained", EVIL.replace("<", "&lt;"))
        return httpx.Response(200, content=page.encode(), headers={"content-type": "text/html"})

    web.on("docs.test", docs)
    web.on("www.youtube.com", lambda r: oembed("Volcanoes, explained", thumbnail_url="https://i.ytimg.test/vi/x.jpg")(r))
    web.on("i.ytimg.test", picture_answer(png((480, 360))))
    return web


@pytest.fixture
def window(chromium, auth_client, web):  # noqa: F811
    made: list[Window] = []

    def make(**options: Any) -> Window:
        made.append(Window(chromium, auth_client, **options))
        return made[-1]

    yield make
    for w in made:
        w.context.close()


def reply(client, text: str, meta: dict[str, Any] | None = None, *, status: str = "done") -> tuple[int, int]:
    from app.services import chat_service

    async def make(db):
        chat = await chat_service.create_chat(db, title="Links")
        await chat_service.add_message(db, chat, "user", "show me")
        m = await chat_service.add_message(db, chat, "assistant", text, status=status, meta=meta or {})
        await db.commit()
        return chat.id, m.id

    return run_db(client, make)


def emit(page: Any, event: str, data: dict[str, Any]) -> None:
    page.evaluate("([event, data]) => import('/static/js/core/realtime.js').then((m) => m.emitLocal(event, data))",
                  [event, data])


def test_cards_and_players_appear_and_video_sites_wait_for_play(window, auth_client, web):
    text = (f"Read [the guide](https://docs.test/guide), again https://docs.test/guide/ and https://src.test/listed.\n\n"
            f"https://youtu.be/{YT}?t=90\n\nhttps://www.youtube.com/shorts/{SHORT}\n\n`https://code.test/x`")
    sources = [{"n": 1, "title": "Listed", "url": "https://src.test/listed", "domain": "src.test", "snippet": ""}]
    artifacts = [{"type": "link", "url": f"https://www.youtube.com/watch?v={YT}", "title": "▶ Volcanoes"},
                 {"type": "link", "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB", "title": "▶ Another"},
                 {"type": "link", "url": "https://docs.test/guide", "title": "The guide"}]
    chat_id, message_id = reply(auth_client, text, {"sources": sources, "artifacts": artifacts})
    w = window(viewport=DESKTOP)
    page = w.open(chat_id)
    page.wait_for_selector(".lp [data-preview]")
    assert page.locator(".lp [data-preview]").evaluate_all("(n) => n.map((x) => x.dataset.preview)") == [
        "page", "player", "player"]

    card = page.locator("a.lp-card")
    assert card.locator(".lp-title").inner_text() == EVIL  # text from the web stays text
    assert card.locator(".lp-site").inner_text() == "docs.test · Example Docs"  # its real address comes first
    assert "event loop" in card.locator(".lp-desc").inner_text()
    assert card.get_attribute("href") == "https://docs.test/guide" and card.get_attribute("target") == "_blank"
    assert card.get_attribute("rel") == "noopener noreferrer nofollow"
    page.wait_for_function("() => document.querySelector('.lp-pic img')?.naturalWidth > 0")
    assert page.locator(".src-chip").count() == 1  # the source is only in its own row
    chips = page.locator("a.chip[href*='youtube']")
    assert [c.is_visible() for c in chips.all()] == [False, True]  # the video that is shown is not listed twice
    assert not page.locator("a.chip", has_text="The guide").is_visible()

    video = page.locator(f"[data-video='{YT}']")
    poster = video.locator(".lp-poster")
    assert "Play “Volcanoes, explained” (YouTube)" in poster.get_attribute("aria-label")
    assert video.locator(".lp-time").inner_text() == "from 1:30"
    assert "A channel" in video.locator(".lp-site").inner_text()
    page.wait_for_function(f"() => document.querySelector(\"[data-video='{YT}'] .lp-poster img\").naturalWidth > 0")
    assert page.locator("iframe").count() == 0 and w.elsewhere == []  # the browser asked no other site for anything

    poster.focus()
    page.keyboard.press("Enter")
    frame = video.locator("iframe")
    src = urlsplit(frame.get_attribute("src"))
    assert (src.hostname, src.path) == ("www.youtube-nocookie.com", f"/embed/{YT}")
    assert "start=90" in src.query and "autoplay=1" in src.query
    assert "autoplay" in frame.get_attribute("allow") and frame.get_attribute("allowfullscreen") is not None
    page.wait_for_timeout(300)
    assert {urlsplit(u).hostname for u in w.elsewhere} == {"www.youtube-nocookie.com"}
    box = video.locator(".lp-stage").bounding_box()
    assert abs(box["width"] / box["height"] - 16 / 9) < 0.05
    tall = page.locator(f"[data-video='{SHORT}'] .lp-stage").bounding_box()
    assert abs(tall["width"] / tall["height"] - 9 / 16) < 0.05

    # the reply is drawn again (another device, a card that changed): the video plays on
    frame.evaluate("(f) => { f.__same = true; }")
    emit(page, "sync", {"entity": "message", "action": "update", "id": message_id, "data": {
        "id": message_id, "chat_id": chat_id, "role": "assistant", "content": text, "status": "done",
        "meta": {"sources": sources, "artifacts": artifacts}}})
    assert frame.evaluate("(f) => f.__same === true") and page.locator(".lp").count() == 1
    assert [c.is_visible() for c in chips.all()] == [False, True]
    video.locator(".lp-stop").click()
    assert page.locator("iframe").count() == 0 and poster.is_visible() and not video.locator(".lp-stop").is_visible()
    assert page.evaluate("window.__pwned") is None and w.problems == []


def test_vimeo_and_dailymotion_open_their_own_player_and_follow_the_mute_switch(window, auth_client, web):
    web.on("vimeo.com", oembed("A film"))
    web.on("www.dailymotion.com", oembed("A clip"))
    web.page("geo.dailymotion.com", "<title>Player</title>")
    chat_id, _ = reply(auth_client, "https://vimeo.com/76979871/8272103f6e#t=5s\n\nhttps://dai.ly/x8abcd1")
    w = window(viewport=DESKTOP)
    page = w.open(chat_id)
    page.wait_for_selector(".lp-poster >> nth=1")
    assert page.locator(".lp").bounding_box()["width"] > 600  # readable under a short text, too
    page.evaluate("import('/static/js/core/mute.js').then((m) => m.setMuted(true))")
    page.locator(".lp-poster").first.click()
    page.locator(".lp-poster").click()  # the second one: a poster gives way to its player
    page.wait_for_function("() => document.querySelectorAll('.lp iframe').length === 2")
    assert page.locator(".lp iframe").evaluate_all("(n) => n.map((x) => x.src)") == [
        "https://player.vimeo.com/video/76979871?h=8272103f6e&autoplay=1&dnt=1&muted=1#t=5s",
        "https://geo.dailymotion.com/player.html?video=x8abcd1&autoplay=true&mute=true"]
    page.evaluate("import('/static/js/core/mute.js').then((m) => { m.setMuted(false); m.setMuted(true); })")
    page.wait_for_function("() => !document.querySelector('.lp iframe')")  # muting stops what plays
    assert not [p for p in w.problems if "Content Security" in p]


def test_a_direct_video_has_the_apps_player_and_download_link(window, auth_client, web):
    av = pytest.importorskip("av")
    out = io.BytesIO()
    with av.open(out, "w", format="webm") as box:
        stream = box.add_stream("libvpx", rate=10)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = 320, 180, "yuv420p"
        for _ in range(15):
            box.mux(stream.encode(av.VideoFrame(320, 180, "rgb24").reformat(format="yuv420p")))
        box.mux(stream.encode(None))
    web.file("cdn.test", out.getvalue(), kind="video/webm")
    chat_id, _ = reply(auth_client, "https://cdn.test/v/clip.webm")
    w = window(viewport=DESKTOP)
    page = w.open(chat_id)
    page.wait_for_function("() => document.querySelector('.lp-file')?.videoWidth === 320")
    assert 440 < page.locator(".lp").bounding_box()["width"] < 500
    video = page.locator(".lp-file")
    assert video.get_attribute("controls") is not None and video.get_attribute("src").startswith("/api/link-previews/")
    video.hover()
    link = page.locator("a[download='clip.webm']")
    link.wait_for(state="visible")
    assert link.get_attribute("href").endswith(video.get_attribute("src")) and w.elsewhere == [] and w.problems == []


def test_show_preview_the_switch_and_a_reply_in_progress(window, auth_client, web):
    mail = {"tools": ["email.triage"]}
    text = "Writing… https://docs.test/guide?id=7"
    chat_id, message_id = reply(auth_client, text, mail, status="streaming")
    w = window(viewport=DESKTOP)
    page = w.open(chat_id)
    page.wait_for_timeout(300)
    assert page.locator(".lp").count() == 0 and web.asked == []

    async def finish(db):
        from app.models.chat import Message

        (await db.get(Message, message_id)).status = "done"
        await db.commit()

    # it ends while the chat is open; the page hears of it a moment before it is saved: it asks once more
    emit(page, "sync", {"entity": "message", "action": "update", "id": message_id, "data": {
        "id": message_id, "chat_id": chat_id, "role": "assistant", "content": text, "status": "done", "meta": mail}})
    page.wait_for_timeout(300)
    run_db(auth_client, finish)
    ask = page.locator(".lp-ask")
    ask.wait_for()
    assert ask.locator(".lp-url").inner_text() == "https://docs.test/guide?id=7" and web.asked == []
    ask.get_by_role("button", name="Show preview").click()
    page.wait_for_selector("a.lp-card")
    assert web.asked[0] == "docs.test/guide?id=7" and page.locator(".lp-ask").count() == 0

    emit(page, "sync", {"entity": "settings", "action": "update", "id": None, "data": {"link_previews": False}})
    assert page.locator(".lp").count() == 0
    emit(page, "sync", {"entity": "settings", "action": "update", "id": None, "data": {"link_previews": True}})
    page.wait_for_selector("a.lp-card")
    assert w.problems == [] and w.elsewhere == []


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_previews_fit_on_a_phone(window, auth_client, web, theme):
    web.page("long.test", f"<title>{'Donaudampfschifffahrt' * 6}</title>")
    chat_id, _ = reply(auth_client, f"https://long.test/{'a' * 90}\n\nhttps://youtu.be/{YT}\n\nhttps://docs.test/guide")
    w = window(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True, color_scheme=theme)
    page = w.open(chat_id)
    page.evaluate("(dark) => document.documentElement.classList.toggle('dark', dark)", theme == "dark")
    page.wait_for_selector(".lp [data-preview] >> nth=2")
    page.locator(".lp-poster").tap()
    wide = page.evaluate("""() => [...document.querySelectorAll('.lp, .lp *')]
      .filter((n) => { const b = n.getBoundingClientRect(); return b.left < -1 || b.right > innerWidth + 1; })
      .map((n) => n.className.toString())""")
    assert wide == [] and w.problems == []


def test_the_settings_page_switches_previews(window, auth_client, web):
    w = window(viewport=DESKTOP)
    w.page.goto("http://testserver/settings")
    box = w.page.locator("#link-previews")
    w.page.wait_for_function("() => !document.querySelector('#link-previews').disabled")
    assert box.is_checked() and "At most 3" in w.page.locator("#link-previews-max").inner_text()

    def saved(response: Any) -> bool:
        return response.url.endswith("/api/settings/link-previews") and response.request.method == "PUT"

    try:
        with w.page.expect_response(saved):
            box.uncheck()
        assert auth_client.get("/api/settings/link-previews").json()["enabled"] is False
    finally:
        with w.page.expect_response(saved):
            box.check()
    assert auth_client.get("/api/settings/link-previews").json()["enabled"] is True and w.problems == []


def test_the_end_of_a_reply_stays_in_view_when_its_cards_arrive(window, auth_client, web):
    """The plan, previews and buttons come after the text: the end of every answer was hidden behind the composer until
    the user scrolled (seen in the demo videos, 2026-12-20). Who has scrolled up is left where they are."""
    lines = [f"Line {n} of the answer." for n in range(44)]
    chat_id, message_id = reply(auth_client, "\n\n".join(lines[:40]), status="streaming")
    w = window(viewport=DESKTOP)
    page = w.open(chat_id)
    below = "const s = document.querySelector('#messages'), below = s.scrollHeight - s.clientHeight - s.scrollTop; "
    left = f"() => {{ {below} return below; }}"
    page.wait_for_function(f"() => {{ {below} return s.scrollHeight > s.clientHeight && below < 4; }}")
    plan = {"steps": [{"id": f"s{n}", "tool": "t.x", "label": f"Step {n}", "status": "ok"} for n in range(6)]}
    done = {"chat_id": chat_id, "role": "assistant", "status": "done", "content": "\n\n".join(lines),
            "meta": {"plan": plan}}
    emit(page, "sync", {"entity": "message", "action": "update", "id": message_id, "data": done})
    page.wait_for_selector("text=Step 5")
    page.wait_for_function(f"() => {{ {below} return below < 4; }}", timeout=15_000)  # a busy PC draws slowly
    page.evaluate("() => { document.querySelector('#messages').scrollTop = 0; }")
    page.wait_for_timeout(200)
    emit(page, "sync", {"entity": "message", "action": "update", "id": message_id, "data": {
        **done, "content": done["content"] + "\n\nOne more line."}})
    page.wait_for_selector("text=One more line.", state="attached")
    page.wait_for_timeout(250)
    assert page.evaluate(left) > 200

