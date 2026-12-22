"""The sources of a web answer in the REAL chat page (headless Chromium through Playwright, no server needed): every
request of the page is answered by the app itself through the test client, with its real headers - so the strict CSP
applies too. Covers the numbered pills (only for real sources, never in code), the Sources row with "+N", text from
the web staying text, the "Search the web" toggle (remembered, sent with the message, usable from the keyboard), the
pills of a reply that is still streaming, and a phone-sized window. Skipped when Chromium is not installed."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import run_db

ORIGIN = "http://testserver"
EVIL = "<img src=x onerror=window.__pwned=1>Evil title"
SOURCES = [
    {"n": 1, "title": "Download Python", "url": "https://www.python.org/downloads/", "domain": "python.org",
     "snippet": "The official home of the Python releases."},
    {"n": 2, "title": EVIL, "url": "https://docs.python.org/3/whatsnew/?a=1&b=%22x", "domain": "docs.python.org",
     "snippet": "<b>not bold</b>"},
    {"n": 3, "title": "Nothing to open", "url": "javascript:window.__pwned=1", "domain": "evil", "snippet": ""},
    {"n": 4, "title": "BBC News", "url": "https://www.bbc.co.uk/news", "domain": "bbc.co.uk", "snippet": "News."},
    {"n": 5, "title": "Wikipedia", "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
     "domain": "en.wikipedia.org", "snippet": ""},
    {"n": 6, "title": "Five", "url": "https://five.example/", "domain": "five.example", "snippet": "Five."}]
ANSWER = ("Python 3.15.3 is out [1], with new syntax [2][5]. Bad [3] and unknown [9].\n\n- listed [4]\n\n`a[1]`\n\n"
          "```py\nprint(a[2])\n```")


@pytest.fixture(scope="module")
def chromium():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # no browser installed on this machine
            pytest.skip(f"Chromium is not available: {exc}")
        yield browser
        browser.close()


def _chat(client, *, status: str = "done", text: str = ANSWER, meta: dict[str, Any] | None = None) -> tuple[int, int]:
    from app.services import chat_service

    async def make(db):
        chat = await chat_service.create_chat(db, title="Sources")
        await chat_service.add_message(db, chat, "user", "what is new in Python?", meta={"web": True})
        reply = await chat_service.add_message(
            db, chat, "assistant", text, status=status,
            meta={"sources": SOURCES, "searches": ["python news", "python 3.15"],
                  "steps": [{"level": "step", "text": "Searching the web"}]} if meta is None else meta)
        await db.commit()
        return chat.id, reply.id

    return run_db(client, make)


class Window:
    """One browser window whose requests the app answers through the test client."""

    def __init__(self, chromium: Any, client: Any, **options: Any) -> None:
        self.client, self.sent, self.problems, self.elsewhere = client, [], [], []
        self.context = chromium.new_context(**options)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda e: self.problems.append(str(e)))
        self.page.on("console", lambda m: self.problems.append(m.text) if "Content Security" in m.text else None)
        self.page.route("**/*", self._route)

    def _route(self, route: Any) -> None:
        req = route.request
        if not req.url.startswith(ORIGIN):
            self.elsewhere.append(req.url)
            return route.abort()
        if "/socket.io" in req.url and "/static/" not in req.url:
            return route.abort()
        path = req.url[len(ORIGIN):]
        if req.method != "GET":
            self.sent.append((path, json.loads(req.post_data or "null")))
        headers = {k: v for k, v in req.headers.items() if k in ("content-type", "x-csrf-token", "x-idempotency-key",
                                                                 "accept")}
        res = self.client.request(req.method, path, content=req.post_data_buffer, follow_redirects=False,
                                  headers={**headers, "Origin": ORIGIN})
        drop = ("content-length", "content-encoding", "transfer-encoding", "set-cookie")
        return route.fulfill(status=res.status_code, body=res.content,
                             headers={k: v for k, v in res.headers.items() if k.lower() not in drop})

    def open(self, chat_id: int) -> Any:
        self.page.goto(f"{ORIGIN}/chat/{chat_id}")
        self.page.wait_for_selector(".msg-assistant")
        return self.page


@pytest.fixture
def window(chromium, auth_client):
    made: list[Window] = []

    def make(**options: Any) -> Window:
        made.append(Window(chromium, auth_client, **options))
        return made[-1]

    yield make
    for w in made:
        w.context.close()


def test_numbers_are_pills_and_the_sources_are_listed_under_the_answer(window, auth_client):
    chat_id, _ = _chat(auth_client)
    w = window(viewport={"width": 1280, "height": 900})
    page = w.open(chat_id)
    page.wait_for_selector(".src")
    pills = page.locator(".msg-assistant .prose-chat a.cite")
    assert pills.all_inner_texts() == ["1", "2", "5", "4"]  # [3] (no web address) and [9] (no source) stay text
    first = pills.nth(0)
    assert first.get_attribute("href") == "https://www.python.org/downloads/"
    assert first.get_attribute("target") == "_blank" and first.get_attribute("rel") == "noopener noreferrer"
    assert "Download Python" in first.get_attribute("title") and "Source 1" in first.get_attribute("aria-label")
    text = page.locator(".msg-assistant .prose-chat").inner_text()
    assert "a[1]" in text and "print(a[2])" in text and "Bad [3] and unknown [9]" in text

    assert page.locator(".src-chip").count() == 3
    more = page.locator(".src-more")
    assert more.inner_text() == "+2" and more.get_attribute("aria-expanded") == "false"
    assert not page.locator(".src-list").is_visible()
    more.focus()
    page.keyboard.press("Enter")
    assert more.get_attribute("aria-expanded") == "true" and more.inner_text() == "Show less"
    items = page.locator(".src-list .src-item")
    assert items.count() == 5 and page.locator(".src-chip").first.is_hidden()
    assert items.nth(1).locator(".src-item-title").inner_text() == EVIL  # text from the web stays text
    assert items.nth(1).locator(".src-item-text").inner_text() == "<b>not bold</b>"
    assert all(a.get_attribute("rel") == "noopener noreferrer" for a in items.all())
    assert page.locator(".src-item .src-avatar").all_inner_texts() == ["P", "P", "B", "W", "F"]
    assert page.evaluate("window.__pwned") is None and not page.locator(".src img").count()

    assert "Searched the web: “python news”, “python 3.15”" in page.locator(".steps-done summary").inner_text()
    assert page.locator(".msg-user [data-web]").inner_text() == "Web"
    assert w.problems == [] and w.elsewhere == []  # nothing loaded from another site: no favicons


def test_the_toggle_is_remembered_and_sent_with_the_message(window, auth_client):
    chat_id, _ = _chat(auth_client)
    w = window(viewport={"width": 1280, "height": 900})
    page = w.open(chat_id)
    toggle = page.locator("#web-btn")
    assert toggle.get_attribute("aria-pressed") == "false" and not page.locator(".web-toggle-label").is_visible()
    toggle.focus()
    page.keyboard.press("Space")
    assert toggle.get_attribute("aria-pressed") == "true" and page.locator(".web-toggle-label").is_visible()
    page.reload()  # sticky on this device
    page.wait_for_selector(".msg-assistant")
    assert toggle.get_attribute("aria-pressed") == "true"
    page.fill("#composer-input", "who designed it?")
    page.keyboard.press("Enter")
    page.wait_for_selector(".msg-user >> nth=1")
    sent = [body for path, body in w.sent if path == f"/api/chats/{chat_id}/messages"]
    assert sent and sent[0]["web"] is True and sent[0]["content"] == "who designed it?"
    assert page.locator(".msg-user").nth(1).locator("[data-web]").count() == 1
    toggle.click()
    assert toggle.get_attribute("aria-pressed") == "false"
    assert page.evaluate("localStorage.getItem('elvin-chat-web')") == "0" and w.problems == []


def test_pills_appear_while_the_answer_is_still_being_written(window, auth_client):
    chat_id, reply_id = _chat(auth_client, status="streaming", text="Python 3.15.3 is out [1]", meta={})
    page = window(viewport={"width": 1280, "height": 900}).open(chat_id)
    assert page.locator("a.cite").count() == 0
    page.evaluate("""async ([id, sources]) => {
      const { emitLocal } = await import("/static/js/core/realtime.js");
      emitLocal("job.sources", { message_id: id, sources });
    }""", [reply_id, SOURCES[:2]])
    assert page.locator("a.cite").inner_text() == "1" and page.locator(".src-chip").count() == 2


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_everything_fits_on_a_phone(window, auth_client, theme):
    chat_id, _ = _chat(auth_client)
    w = window(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True, color_scheme=theme)
    page = w.open(chat_id)
    page.evaluate("(dark) => document.documentElement.classList.toggle('dark', dark)", theme == "dark")
    page.locator("#web-btn").tap()
    page.locator(".src-more").tap()
    assert page.locator(".src-list").is_visible()
    page.evaluate("document.getElementById('stop-btn').classList.remove('hidden')")  # as while a reply is written
    wide = page.evaluate("""() => [...document.querySelectorAll('.src, .src-item, #composer .card, #send-btn')]
      .filter((n) => { const b = n.getBoundingClientRect(); return b.left < -1 || b.right > innerWidth + 1; })
      .map((n) => n.id || n.className)""")
    assert wide == [] and w.problems == []
