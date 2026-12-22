"""The browser page's script in a real browser (headless Chromium through Playwright): the AI panel, the status bar,
"Hide element" and focus mode. No server and never the live app: Playwright answers every request itself - the page and
its API come from the test client, static files from app/static - and the built-in browser is a stand-in (fake tabs).
Live events are played back through core/realtime.js. Skipped when Chromium is not installed.
"""

# ruff: noqa: E501 - long selectors and assertion lines
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.services.browser import service
from app.services.browser.runtime import Tab, get_runtime
from tests.conftest import api_headers, drain_jobs

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://testserver"
TAB = "ab12cd34ef"
URL = "https://news.example.com/energy/solar/how-a-solar-roof-pays-for-itself-in-nine-years.html"
KINDS = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".woff2": "font/woff2"}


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


@pytest.fixture
def fake_tab(monkeypatch):
    runtime = get_runtime()
    tab = Tab(id=TAB, owner="user", context=None, page=None, title="Solar roof guide", url=URL, blocked=12)
    runtime.tabs[TAB] = tab
    runtime.order.append(TAB)

    async def read(tab_id, *, offset=0, limit=6000, question=""):
        return {"ok": True, "url": tab.url, "title": tab.title, "text": "A solar roof pays for itself in nine years."}

    async def call(fn, *args, call_timeout=60.0, **kwargs):
        return tab.public() if fn.__name__ == "set_viewport_inner" else ""  # phones fit the page to their screen

    monkeypatch.setattr(service, "read", read)
    monkeypatch.setattr(runtime, "call", call)
    yield tab
    runtime.tabs.pop(TAB, None)
    runtime.order.remove(TAB)


#: A stand-in for the Socket.IO client: connected, answers every event, keeps what was sent in window.__sent.
SOCKET_JS = """window.__sent = []; window.io = () => ({ on(e, fn) { if (e === 'connect') setTimeout(fn, 0); }, onAny() {},
  emit(event, data) { window.__sent.push([event, data]); },
  timeout() { return { emit(event, data, done) { window.__sent.push([event, data]); done(null, event === 'browser.attach' ? null : { ok: true }); } }; } });"""


def open_page(chromium, client, path="/browser", size=(1280, 800), ready="#bv-tabs [role=tab]", minified=False, origin=ORIGIN, socket=False, touch=False):
    """(playwright page, page errors) showing ``path`` of the app, answered by the test client. ``minified``: scripts as
    the app serves them in production (app.core.minify); ``origin``: http://localhost is a secure context, the default
    is not; ``socket``: with the stand-in above instead of no connection."""
    from app.core.minify import minify_js

    html = client.get(path, headers={"accept": "text/html"}).text
    headers = api_headers(client)

    def handle(route):
        request = route.request
        url = request.url
        if not url.startswith(origin):
            return route.abort()
        rest = url[len(origin):]
        name = rest.split("?", 1)[0]
        if rest == path:
            return route.fulfill(status=200, body=html, content_type="text/html")
        if name.startswith("/static/"):
            file = STATIC / name[len("/static/"):]
            if not file.is_file():
                return route.fulfill(status=404, body="")
            if socket and file.name == "socket.io.min.js":
                return route.fulfill(status=200, body=SOCKET_JS, content_type="text/javascript")
            body = file.read_bytes()
            if minified and file.suffix == ".js" and "vendor" not in file.parts:
                body = minify_js(body.decode("utf-8")).encode("utf-8")
            return route.fulfill(status=200, body=body, content_type=KINDS.get(file.suffix, "application/octet-stream"))
        if name.startswith("/api/"):
            extra = {"Content-Type": "application/json"} if request.post_data else {}
            res = client.request(request.method, rest, content=request.post_data or None, headers={**headers, **extra})
            return route.fulfill(status=res.status_code, body=res.content, content_type=res.headers.get("content-type", "application/json"))
        return route.fulfill(status=404, body="not found")

    page = chromium.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=touch, is_mobile=touch).new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", handle)
    page.goto(f"{origin}{path}")
    page.wait_for_selector(ready, state="attached")
    return page, errors


def run_jobs():
    """The queued jobs, run in a thread of their own (Playwright's sync API keeps this thread's event loop busy)."""
    worker = threading.Thread(target=drain_jobs)
    worker.start()
    worker.join(60)


def play(page, event, data):
    """A live event from the server."""
    page.evaluate("([event, data]) => import('/static/js/core/realtime.js').then((m) => m.emitLocal(event, data))", [event, data])


def test_ask_about_the_page_and_follow_the_answer(chromium, auth_client, fake_llm, fake_tab):
    fake_llm.reply = "It pays for itself in **nine years**."
    page, errors = open_page(chromium, auth_client, minified=True)
    page.click("#bv-panel-toggle")
    assert page.inner_text("#bv-chat-name") == "New chat about this page"
    assert "Solar roof guide" in page.inner_text("#bv-page-chip") and page.is_checked("#bv-page-include")
    page.fill("#bv-chat-input", "When does it pay for itself?")
    page.press("#bv-chat-input", "Enter")
    page.wait_for_selector(".bvp-msg.is-ai")
    assert page.inner_text("#bv-chat-name") == "Solar roof guide"  # the new chat is named after the page
    assert "About: Solar roof guide" in page.inner_text(".bvp-msg.is-user")
    assert page.input_value("#bv-chat-input") == "" and page.is_visible("#bv-chat-stop")

    chat = auth_client.get("/api/chats?all=true&limit=1", headers=api_headers(auth_client)).json()["items"][0]
    reply = auth_client.get(f"/api/chats/{chat['id']}/messages", headers=api_headers(auth_client)).json()["items"][-1]
    play(page, "job.delta", {"job_id": reply["job_id"], "chat_id": chat["id"], "delta": "It pays for "})
    page.wait_for_function("document.querySelector('.bvp-msg.is-ai').innerText.includes('It pays for')")  # streams in
    run_jobs()
    play(page, "job.done", {"job_id": reply["job_id"], "status": "succeeded"})
    page.wait_for_function("document.querySelector('.bvp-msg.is-ai strong')?.textContent === 'nine years'")
    page.wait_for_function("document.querySelector('#bv-chat-stop').classList.contains('hidden')")

    page.click("[data-view=refs]")
    page.wait_for_selector(".bvp-ref")
    assert "Solar roof guide" in page.inner_text(".bvp-ref") and "the page you asked about" in page.inner_text(".bvp-ref")
    assert page.inner_text("#bv-ref-count") == "1"

    # the same chat after a reload; another one through the picker
    page.reload()
    page.wait_for_selector("#bv-tabs [role=tab]")
    page.click("#bv-panel-toggle")
    page.wait_for_function("document.querySelectorAll('.bvp-msg').length === 2")
    auth_client.post("/api/chats", json={"title": "Roof quotes"}, headers=api_headers(auth_client))
    page.click("#bv-chat-pick")
    page.fill("#bv-chat-search", "quotes")
    page.click("#bv-chat-list button:has-text('Roof quotes')")
    page.wait_for_function("document.querySelector('#bv-chat-name').textContent === 'Roof quotes'")
    page.wait_for_function("document.querySelectorAll('.bvp-msg').length === 0")
    page.click("[data-quick=explain]")
    page.wait_for_function("document.querySelector('.bvp-msg.is-user')?.innerText.startsWith('Explain this page')")
    assert errors == []


def test_the_chat_page_shows_which_page_a_question_was_about(chromium, auth_client, fake_llm, fake_tab):
    chat = auth_client.post("/api/chats", json={"title": "Roofs"}, headers=api_headers(auth_client)).json()
    auth_client.post(f"/api/chats/{chat['id']}/messages", json={"content": "When does it pay off?", "page": {"tab": TAB}}, headers=api_headers(auth_client))
    page, errors = open_page(chromium, auth_client, f"/chat/{chat['id']}", ready="[data-page='1']")
    chip = page.locator("a[data-page='1']")
    assert "About: Solar roof guide" in chip.inner_text() and chip.get_attribute("href").startswith("/browser?url=https%3A%2F%2Fnews.example.com")
    assert errors == []


@pytest.mark.parametrize("minified", [False, True], ids=["source", "minified"])
def test_the_status_bar(chromium, auth_client, fake_tab, minified):
    page, errors = open_page(chromium, auth_client, minified=minified)
    page.wait_for_function("document.querySelector('#bv-blocked-n').textContent === '12'")
    assert "12 requests blocked" in page.get_attribute("#bv-adblock-box", "title")
    link = "https://shop.example.com/catalogue/outdoor/garden/furniture/teak/benches/a-very-long-product-name-2026.html"
    play(page, "browser.hover", {"tab": TAB, "url": link})
    page.wait_for_function("document.querySelector('#bv-status-icon').classList.contains('is-link')")
    assert page.get_attribute("#bv-status", "title") == f"Link: {link}"
    assert page.inner_text("#bv-status-start") == link and page.inner_text("#bv-status-end") == ""  # it fits here
    page.set_viewport_size({"width": 700, "height": 800})
    page.wait_for_function("document.querySelector('#bv-status-end').textContent.length >= 8")
    shown = page.evaluate("[...document.querySelectorAll('#bv-status-start, #bv-status-end')].map((e) => e.textContent)")
    assert "".join(shown) == link and link.endswith(shown[1])  # cut in the middle (by CSS): the end stays readable
    page.set_viewport_size({"width": 1280, "height": 800})
    play(page, "browser.hover", {"tab": TAB, "url": "https://example.com/caf%C3%A9"})
    page.wait_for_function("document.querySelector('#bv-status-start').textContent === 'https://example.com/café'")
    play(page, "browser.hover", {"tab": TAB, "url": "https://example.com/%E2%80%AEgpj.exe"})  # would read backwards: stays encoded
    page.wait_for_function("document.querySelector('#bv-status-start').textContent === 'https://example.com/%E2%80%AEgpj.exe'")
    play(page, "browser.hover", {"tab": TAB, "url": ""})
    page.wait_for_function("document.querySelector('#bv-status-start').textContent.startsWith('Solar roof')")

    assert page.is_hidden("#bv-guard-note")
    page.click("#bv-guard")
    assert "cloud-metadata" in page.inner_text("#bv-guard-note")
    page.keyboard.press("Escape")
    assert page.is_hidden("#bv-guard-note")

    page.click("#bv-adblock-box")  # the switch itself is visually hidden: its label is what people click
    page.wait_for_function("document.querySelector('#bv-status-start').textContent.includes('is off')")
    assert get_runtime().adblock is False and page.locator(".toast").count() == 0
    page.click("#bv-adblock-box")
    page.wait_for_function("document.querySelector('#bv-adblock').checked")
    page.wait_for_function("document.querySelector('#bv-status-start').textContent.includes('is on')")
    assert get_runtime().adblock is True

    # toasts stay clear of the bar, and of the panel's composer when it is open; nothing runs off a narrow screen
    page.evaluate("import('/static/js/core/ui.js').then((m) => { m.toast('One message', { timeout: 0 }); })")
    page.wait_for_selector(".toast")
    box = """(sel) => { const r = document.querySelector(sel).getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; }"""
    for size, panel in (((1280, 800), False), ((1280, 800), True), ((390, 780), False), ((390, 780), True)):
        page.set_viewport_size({"width": size[0], "height": size[1]})
        if page.is_visible("#bv-panel") != panel:
            page.keyboard.press("Alt+p")
        page.wait_for_timeout(350)
        toast, bar = page.evaluate(box, ".toast"), page.evaluate(box, ".bvs")
        assert toast[3] <= bar[1] + 1 or toast[2] <= bar[0], (size, panel, toast, bar)
        if panel:
            form = page.evaluate(box, "#bv-chat-form")
            assert toast[2] <= form[0] or toast[3] <= form[1], (size, toast, form)
        assert bar[2] <= size[0] + 1 and page.evaluate(box, ".bvs-tools")[2] <= size[0]
    assert errors == []


def test_hide_an_element_and_the_list_of_rules(chromium, auth_client, fake_tab, monkeypatch):
    from app.services.browser import element_blocker

    chain = [{"tag": "div", "id": "", "classes": ["promo-card"], "attrs": {}, "nth": 2, "same": 4},
             {"tag": "div", "id": "feed", "classes": [], "attrs": {}, "nth": 1, "same": 1}]
    asked: list[dict] = []

    async def call(fn, tab_id, script=None, arg=None, call_timeout=60.0, **kwargs):
        if script == element_blocker.PICK_JS:
            asked.append(arg)
            return {"chain": chain, "up": arg["up"], "larger": True, "text": "Sponsored offer", "box": [100, 100, 300, 80], "covers": 0.05}
        if script == element_blocker.COUNT_JS:
            return [{"count": 1 if "nth-of-type" in s else 4, "self": True, "around": True, "boxes": [[100, 100 + 100 * i, 300, 80] for i in range(1 if "nth-of-type" in s else 4)]} for s in arg["list"]]
        return ""

    monkeypatch.setattr(get_runtime(), "call", call)
    sent: list[str] = []
    monkeypatch.setattr(get_runtime(), "post_input", lambda tab, event: sent.append(event["kind"]) or {"ok": True})
    page, errors = open_page(chromium, auth_client)
    page.keyboard.press("Alt+h")
    page.wait_for_selector("#bv-picker:not(.hidden)")
    assert page.get_attribute("#bv-hide", "aria-pressed") == "true"
    page.click("#bv-canvas", position={"x": 120, "y": 90})
    page.wait_for_selector("#bv-pick-similar:not(.hidden)")
    assert "Sponsored offer" in page.inner_text("#bv-picker-title") and page.locator(".bvt-target").count() == 1
    assert page.inner_text("#bv-pick-similar") == "Hide similar (4)"
    page.hover("#bv-pick-similar")  # shows what it would hide
    assert page.locator(".bvt-target.is-similar").count() == 4
    page.click("#bv-pick-larger")
    page.wait_for_function("!document.querySelector('#bv-pick-smaller').disabled")
    assert asked[-1]["up"] == 1 and sent == []  # no click reached the page
    page.click("#bv-pick-similar")
    page.wait_for_selector("#bv-picker.hidden", state="attached")

    rules = auth_client.get("/api/browser/element-rules", headers=api_headers(auth_client)).json()
    assert [(r["site"], r["selector"], r["kind"]) for r in rules["items"]] == [("news.example.com", "#feed div.promo-card", "similar")]
    play(page, "sync", {"entity": "browser_element_rule", "action": "create"})
    page.wait_for_selector("#bv-hidden-chip:not(.hidden)")
    page.click("#bv-hidden-chip")
    assert "Sponsored offer" in page.inner_text("#bv-rules") and "this site" in page.inner_text("#bv-rules")
    page.click(".bvt-rule .bvs-track")
    page.wait_for_function("document.querySelector('.bvt-rule input').checked === false")
    page.click(".bvt-rule button")
    page.wait_for_selector(".dialog")  # deleting asks first
    page.click(".dialog .btn-danger")
    page.wait_for_selector(".dialog", state="detached")
    play(page, "sync", {"entity": "browser_element_rule", "action": "delete"})
    page.wait_for_function("document.querySelector('#bv-rules').textContent.includes('Nothing is hidden yet')")
    page.keyboard.press("Alt+h")
    page.keyboard.press("Escape")
    page.wait_for_selector("#bv-picker.hidden", state="attached")
    assert errors == []


@pytest.mark.parametrize("minified", [False, True], ids=["source", "minified"])
def test_focus_mode_switches(chromium, auth_client, fake_tab, minified):
    fake_tab.url, fake_tab.title = "https://www.youtube.com/watch?v=1", "A video"
    page, errors = open_page(chromium, auth_client, minified=minified)
    page.wait_for_function("document.querySelector('#bv-focus-sites').childElementCount >= 5")
    assert page.is_hidden("#bv-focus-chip")
    page.click("#bv-focus")
    page.wait_for_selector("#bv-focus-chip:not(.hidden)")
    assert page.get_attribute("#bv-focus", "aria-pressed") == "true" and page.inner_text("#bv-focus-n") == "5"  # all but comments
    page.click("#bv-focus-chip")
    first = page.locator("#bv-focus-sites details").first
    assert "YouTube" in first.inner_text() and "this site" in first.inner_text() and first.get_attribute("open") is not None
    first.locator("label:has-text('Comments')").click()
    page.wait_for_function("document.querySelector('#bv-focus-n').textContent === '6'")
    saved = auth_client.get("/api/browser/settings", headers=api_headers(auth_client)).json()["focus"]
    assert saved["enabled"] is True and saved["features"]["youtube.comments"] is True
    first.locator("label:has-text('Comments')").click()
    page.wait_for_function("document.querySelector('#bv-focus-n').textContent === '5'")
    page.keyboard.press("Alt+u")
    page.wait_for_selector("#bv-focus-chip.hidden", state="attached")
    assert "change their layout" in page.inner_text("#bv-focus-note") and errors == []


def test_remembered_ways_are_listed_and_can_be_forgotten(chromium, auth_client, fake_tab):
    """Side panel, Settings: what Elvin remembers about websites, 15 at a time, each with a button to forget it."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.browser_models import SiteHint

    async def fill() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(SiteHint))
            db.add_all([SiteHint(site=f"shop{n}.example.com", goal_kind="find", route="browse", uses=1, misses=0, changes=0,
                                 path=["menu button at the top left", "link in the menu"], landmarks={}) for n in range(17)])
            await db.commit()

    with ThreadPoolExecutor(1) as pool:  # this thread already runs Playwright's loop
        pool.submit(lambda: asyncio.run(fill())).result()
    page, errors = open_page(chromium, auth_client)
    page.click("#bv-panel-toggle")
    page.click("[data-panel=settings]")
    page.wait_for_selector("#bv-hints .bvt-rule")
    assert page.locator("#bv-hints .bvt-rule").count() == 15
    page.click("#bv-hints >> text=Show more (2)")
    page.wait_for_function("document.querySelectorAll('#bv-hints .bvt-rule').length === 17")
    first = page.locator("#bv-hints .bvt-rule").first
    name = first.locator("span span").first.inner_text()
    assert "to find something" in name and "menu button at the top left → link in the menu" in first.inner_text()
    first.locator("button").click()
    page.wait_for_function("document.querySelectorAll('#bv-hints .bvt-rule').length === 16")
    assert name not in page.locator("#bv-hints").inner_text()
    assert len(auth_client.get("/api/browser/site-hints").json()["items"]) == 16
    assert not errors
    page.context.close()
