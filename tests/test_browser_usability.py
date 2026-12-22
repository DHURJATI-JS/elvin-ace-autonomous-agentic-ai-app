"""The built-in browser as a browser people really use (real Chromium, fixture site served by the test).

What the live view sends (mouse, wheel, keys, text, paste) reaches the page in order; the page's selection is mirrored
for copying (never a password field); popups become tabs; private tabs keep nothing; cookies survive a restart of
the browser; anti-bot pages are detected and the AI tools say "blocked" instead of returning them; back/forward state;
and the SSRF guard still refuses private targets after redirects.

Loopback is allow-listed for the fixture port ONLY (netguard.allow_loopback_for_tests, refused outside APP_ENV=test).
"""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.services.browser import netguard, service
from app.services.browser.runtime import get_runtime

EVENTS = """<!doctype html><html><head><title>Events</title></head><body style="margin:0;font:16px Arial">
<div id="target" style="position:absolute;left:20px;top:20px;width:300px;height:150px;background:#cef">target</div>
<p id="para" style="position:absolute;left:20px;top:200px;width:700px;margin:0">The quick brown fox jumps over the lazy dog</p>
<input id="field" style="position:absolute;left:20px;top:260px;width:300px">
<input id="second" style="position:absolute;left:20px;top:300px;width:300px">
<input id="pw" type="password" value="hunter2" style="position:absolute;left:20px;top:340px;width:300px">
<a id="blank" href="/page/two" target="_blank" style="position:absolute;left:20px;top:380px">new tab link</a>
<a id="noopener" href="/page/three" target="_blank" rel="noopener" style="position:absolute;left:200px;top:380px">noopener link</a>
<div style="height:3000px"></div>
<script>
window.log = [];
const t = document.getElementById('target');
for (const k of ['mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu', 'auxclick']) t.addEventListener(k, (e) => { log.push(k + ':' + e.button); if (k === 'contextmenu') e.preventDefault(); });
document.addEventListener('wheel', (e) => log.push('wheel'), {passive: true});
document.addEventListener('keydown', (e) => log.push('key:' + e.key));
</script></body></html>"""


def page(title: str, body: str = "") -> bytes:
    return f"<!doctype html><html><head><title>{title}</title></head><body>{body or title}</body></html>".encode()


class Handler(BaseHTTPRequestHandler):
    other_port = 1

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        status, ctype, body, extra = 200, "text/html", b"", {}
        if path == "/events":
            body = EVENTS.encode()
        elif path.startswith("/page/"):
            name = path.rsplit("/", 1)[1]
            body = page(f"Page {name}", f"<p>page {name}</p><a id='next' href='/page/{name}x'>next</a>")
        elif path == "/set-cookie":
            body = page("Cookie set")
            extra = {"Set-Cookie": "elvin_persist=kept; Max-Age=3600; Path=/"}
        elif path == "/set-session-cookie":
            body = page("Session cookie set")
            extra = {"Set-Cookie": "elvin_session=1; Path=/"}
        elif path == "/cookies":
            body = page("Cookies", self.headers.get("Cookie", "(none)"))
        elif path == "/challenge":
            status, body = 403, page("Just a moment...", "Checking the browser")
        elif path == "/in-page-challenge":
            body = page("Search results", "<div class='anomaly-modal__modal'>Unfortunately, bots use DuckDuckGo too.</div>")
        elif path == "/rate-limited":
            status, body = 429, page("Please slow down")
        elif path == "/article-about-captchas":
            body = page("CAPTCHA - Wikipedia", "<p>A CAPTCHA is a type of challenge-response test.</p>")
        elif path == "/redirect-private":
            status, body, extra = 302, b"", {"Location": f"http://127.0.0.1:{Handler.other_port}/secret"}
        elif path == "/redirect-metadata":
            status, body, extra = 302, b"", {"Location": "http://169.254.169.254/latest/meta-data/"}
        elif path == "/secret":
            body = page("Secret", "internal service")
        else:
            status, body = 404, page("Missing")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture(scope="module")
def site():
    other = ThreadingHTTPServer(("127.0.0.1", 0), Handler)  # a loopback service that must stay unreachable
    Handler.other_port = other.server_address[1]
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (server, other)]
    for t in threads:
        t.start()
    port = server.server_address[1]
    with netguard.allow_loopback_for_tests(port):
        yield {"base": f"http://127.0.0.1:{port}", "port": port, "other": Handler.other_port}
    server.shutdown()
    other.shutdown()


@pytest.fixture
async def browser(site):
    from app.db.init_db import create_all

    await create_all()
    runtime = get_runtime()
    yield runtime
    for tab_id in list(runtime.tabs):
        await runtime.close_tab(tab_id)
    await asyncio.sleep(0.3)
    await runtime.drain_hooks()


async def _until(runtime: Any, tab_id: str, script: str, check: Any, timeout: float = 8.0) -> Any:
    """Evaluate ``script`` in the tab until ``check(value)`` holds (input is applied asynchronously)."""
    value = None
    for _ in range(int(timeout / 0.1)):
        value = await runtime.call(runtime.evaluate_inner, tab_id, script)
        if check(value):
            return value
        await asyncio.sleep(0.1)
    return value


async def _wait_for(check: Any, timeout: float = 4.0) -> bool:
    for _ in range(int(timeout / 0.1)):
        if check():
            return True
        await asyncio.sleep(0.1)
    return check()


async def _send(runtime: Any, tab_id: str, *events: dict[str, Any]) -> None:
    for event in events:
        res = await runtime.call(runtime.user_input_inner, tab_id, event)
        assert res["ok"], res


# ---------------------------------------------------------------------------------------------- mouse + wheel
async def test_click_double_click_right_and_middle_click_and_wheel(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    at = {"x": 120, "y": 80}
    await _send(browser, tid,
                {"kind": "down", **at, "button": "left", "clicks": 1}, {"kind": "up", **at, "button": "left", "clicks": 1},
                {"kind": "down", **at, "button": "left", "clicks": 2}, {"kind": "up", **at, "button": "left", "clicks": 2},
                {"kind": "down", **at, "button": "right", "clicks": 1}, {"kind": "up", **at, "button": "right", "clicks": 1},
                {"kind": "down", **at, "button": "middle", "clicks": 1}, {"kind": "up", **at, "button": "middle", "clicks": 1})
    log = await _until(browser, tid, "() => window.log", lambda v: "contextmenu:2" in (v or []))
    assert log.count("click:0") == 2 and "dblclick:0" in log  # two clicks that form a double-click
    assert "contextmenu:2" in log  # right click: the page's context menu event
    # a middle click outside a link is not sent: Chromium would start autoscroll and the page would run away
    await _send(browser, tid, {"kind": "move", "x": 120, "y": 500}, {"kind": "move", "x": 120, "y": 700})
    await asyncio.sleep(0.8)
    assert await browser.call(browser.evaluate_inner, tid, "() => window.scrollY") == 0
    assert not any(e.endswith(":1") for e in await browser.call(browser.evaluate_inner, tid, "() => window.log"))
    await _send(browser, tid, {"kind": "wheel", "x": 400, "y": 400, "dx": 0, "dy": 600})
    scroll = await _until(browser, tid, "() => window.scrollY", lambda v: (v or 0) > 300)
    assert scroll > 300
    # a middle click on a link opens it in a new tab, as in any browser
    await browser.call(browser.evaluate_inner, tid, "() => window.scrollTo(0, 0)")
    before = len(browser.tabs)
    await _send(browser, tid, {"kind": "down", "x": 40, "y": 388, "button": "middle", "clicks": 1},
                {"kind": "up", "x": 40, "y": 388, "button": "middle", "clicks": 1})
    assert await _wait_for(lambda: len(browser.tabs) == before + 1)


async def test_runs_of_moves_and_wheel_steps_are_coalesced_but_the_result_is_the_same(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    events = [{"kind": "move", "x": 10 + i, "y": 10} for i in range(60)]
    events += [{"kind": "wheel", "x": 400, "y": 400, "dx": 0, "dy": 50} for _ in range(12)]
    await _send(browser, tid, *events)
    scroll = await _until(browser, tid, "() => window.scrollY", lambda v: (v or 0) >= 600)
    assert scroll >= 600  # every wheel step counts, even when several were merged into one


# ---------------------------------------------------------------------------------------------- selection + copy
async def test_selection_by_drag_and_double_click_is_mirrored_but_never_a_password(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    box = await browser.call(browser.evaluate_inner, tid,
                             "() => { const r = document.getElementById('para').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; }")
    y = box[1] + box[3] / 2
    moves = [{"kind": "move", "x": box[0] + 2 + i * 40, "y": y} for i in range(1, 9)]
    await _send(browser, tid, {"kind": "down", "x": box[0] + 1, "y": y, "button": "left", "clicks": 1}, *moves,
                {"kind": "up", "x": box[0] + 330, "y": y, "button": "left", "clicks": 1})
    await _until(browser, tid, "() => String(getSelection())", lambda v: len(v or "") > 10)
    await asyncio.sleep(0.6)  # the rest of the drag
    text = await browser.call(browser.evaluate_inner, tid, "() => String(getSelection())")
    assert text.startswith("The quick brown")
    assert (await browser.call(browser.selection_inner, tid)) == text  # what Ctrl+C in the live view copies
    word = {"x": box[0] + 60, "y": y}  # "quick"
    await _send(browser, tid, {"kind": "down", **word, "button": "left", "clicks": 1}, {"kind": "up", **word, "button": "left", "clicks": 1},
                {"kind": "down", **word, "button": "left", "clicks": 2}, {"kind": "up", **word, "button": "left", "clicks": 2})
    assert await _until(browser, tid, "() => String(getSelection()).trim()", lambda v: v == "quick") == "quick"
    # a password field: selecting its content never mirrors it
    await browser.call(browser.evaluate_inner, tid, "() => { const p = document.getElementById('pw'); p.focus(); p.select(); }")
    assert await browser.call(browser.selection_inner, tid) == ""


# ---------------------------------------------------------------------------------------------- keys + paste
async def test_typing_shortcuts_and_paste_reach_the_field_in_order(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    await _send(browser, tid, {"kind": "click", "x": 100, "y": 270, "button": "left", "clicks": 1})
    await _send(browser, tid, *({"kind": "type", "text": ch} for ch in "abcdefghij"))
    assert await _until(browser, tid, "() => document.getElementById('field').value", lambda v: v == "abcdefghij") == "abcdefghij"
    await _send(browser, tid, {"kind": "key", "key": "Control+a"}, {"kind": "type", "text": "Z"},
                {"kind": "key", "key": "Backspace"}, {"kind": "type", "text": "pasted text, ünïcode ✓"},
                {"kind": "key", "key": "Tab"}, {"kind": "type", "text": "next"})
    assert await _until(browser, tid, "() => document.getElementById('second').value", lambda v: v == "next") == "next"
    assert await browser.call(browser.evaluate_inner, tid, "() => document.getElementById('field').value") == "pasted text, ünïcode ✓"


async def test_input_posted_from_the_web_loop_keeps_its_order(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    await _send(browser, tid, {"kind": "click", "x": 100, "y": 270, "button": "left", "clicks": 1})
    text = "the order of 40 keys"
    for ch in text:  # what the Socket.IO handler does: queue without waiting
        assert browser.post_input(tid, {"kind": "type", "text": ch})["ok"]
    assert await _until(browser, tid, "() => document.getElementById('field').value", lambda v: v == text) == text
    browser.takeover(tid)
    browser.release(tid)
    browser.mark_ai(tid, "AI step")
    refused = browser.post_input(tid, {"kind": "type", "text": "x"})
    assert refused["ok"] is False and "Take over" in refused["error"]  # the AI is driving: user input is held back
    browser.end_ai(tid)
    assert browser.post_input("deadbeef00", {"kind": "type", "text": "x"})["ok"] is False


# ---------------------------------------------------------------------------------------------- tabs
async def test_popups_become_tabs_and_back_forward_state(site, browser):
    tab = await service.open_tab(site["base"] + "/events", owner="user")
    tid = tab["id"]
    await service.navigate(tid, site["base"] + "/page/one")
    info = await service.navigate(tid, site["base"] + "/page/two")
    assert info["can_back"] is True and info["can_forward"] is False
    info = await service.history_action(tid, "back")
    assert info["url"].endswith("/page/one") and info["can_forward"] is True
    await service.navigate(tid, site["base"] + "/events")
    before = len(browser.tabs)
    await _send(browser, tid, {"kind": "click", "x": 40, "y": 388, "button": "left", "clicks": 1})  # target=_blank
    assert await _wait_for(lambda: len(browser.tabs) == before + 1)
    popup = browser.tabs[browser.order[-1]]
    assert popup.owner == "user" and not popup.private
    assert await _wait_for(lambda: popup.url.endswith("/page/two"))
    await _send(browser, tid, {"kind": "click", "x": 230, "y": 388, "button": "left", "clicks": 1})  # rel=noopener
    assert await _wait_for(lambda: len(browser.tabs) == before + 2)  # no opener: still a tab of the tab used last
    assert not browser.tabs[browser.order[-1]].private


async def test_private_tabs_keep_nothing_and_are_not_for_the_ai(site, browser):
    from app.models.system import BrowserHistory

    normal = await service.open_tab(site["base"] + "/set-cookie", owner="user")
    private = await service.open_tab(site["base"] + "/page/private-visit", owner="user", private=True)
    assert private["private"] is True and normal["private"] is False
    seen = await service.navigate(private["id"], site["base"] + "/cookies")
    text = await browser.call(browser.evaluate_inner, private["id"], "() => document.body.innerText")
    assert "elvin_persist" not in text and seen["private"] is True  # the private tab has its own, empty cookie jar
    await service.navigate(private["id"], site["base"] + "/set-session-cookie")
    await service.navigate(normal["id"], site["base"] + "/cookies")
    text = await browser.call(browser.evaluate_inner, normal["id"], "() => document.body.innerText")
    assert "elvin_persist=kept" in text and "elvin_session" not in text
    # the AI neither lists nor uses the user's private tabs, and cannot open one
    assert all(t["id"] != private["id"] for t in await service.list_tabs())
    with pytest.raises(service.BrowserError, match="private"):
        await service.resolve_tab(private["id"])
    with pytest.raises(service.BrowserError):
        await service.open_tab(None, owner="ai", private=True)
    # no history for the private tab; closing the last private tab throws its session away
    await asyncio.sleep(0.3)
    await browser.drain_hooks()
    async with get_sessionmaker()() as db:
        urls = [h.url for h in (await db.execute(select(BrowserHistory))).scalars().all()]
    assert not any("private-visit" in u for u in urls)
    assert any(u.endswith("/set-cookie") for u in urls)
    await browser.close_tab(private["id"])
    assert browser._private_ctx is None


async def test_cookies_and_sign_ins_survive_a_restart(site, browser):
    tab = await service.open_tab(site["base"] + "/set-cookie", owner="user")
    await service.navigate(tab["id"], site["base"] + "/set-session-cookie")
    assert browser.status()["profile"]["persistent"] is True
    await asyncio.to_thread(browser.shutdown_sync)  # the app stops: Chromium closes and writes its profile
    assert browser.loop is None
    tab = await service.open_tab(site["base"] + "/cookies", owner="user")  # the app starts again
    text = await browser.call(browser.evaluate_inner, tab["id"], "() => document.body.innerText")
    assert "elvin_persist=kept" in text  # a persistent cookie (a sign-in) is still there
    assert "elvin_session" not in text  # a session cookie ends with the browser, as in any browser


# ---------------------------------------------------------------------------------------------- bot blocks
async def test_bot_blocks_are_shown_and_the_ai_tools_say_blocked(site, browser):
    from app.skills.tools import ToolContext, call

    for path, signal in (("/challenge", "title"), ("/in-page-challenge", "page"), ("/rate-limited", "status")):
        tab = await service.open_tab(site["base"] + path, owner="user")
        block = (await browser.call(browser.check_block_inner, tab["id"]))
        assert block and block["signal"] == signal, (path, block)
        assert browser.get_tab(tab["id"]).public()["bot_block"]["intended_url"].endswith(path)
        await browser.close_tab(tab["id"])
    calm = await service.open_tab(site["base"] + "/article-about-captchas", owner="user")
    assert await browser.call(browser.check_block_inner, calm["id"]) is None  # an article ABOUT captchas is fine
    ctx = ToolContext(user_id=1)
    opened = await call("browser.open", ctx, {"url": site["base"] + "/in-page-challenge", "new_tab": True})
    assert opened["ok"] is False and opened["blocked"] is True and "blocks automated browsers" in opened["error"]
    read = await call("browser.read", ctx, {})
    assert read["ok"] is False and read["blocked"] is True and "text" not in read  # never the block page as data
    scanned = await call("browser.scan", ctx, {})
    assert scanned["ok"] is False and "elements" not in scanned
    clicked = await call("browser.click", ctx, {"x": 50, "y": 50})  # never a click on a bot check / captcha
    assert clicked["ok"] is False and "does not interact with bot checks" in clicked["error"]
    typed = await call("browser.type", ctx, {"text": "hello"})
    assert typed["ok"] is False and "does not interact with bot checks" in typed["error"]
    notice = await service.read(opened["tab"])  # what AI skills that read pages directly get
    assert notice["blocked"] is True and notice["text"].startswith("[") and "blocks automated browsers" in notice["text"]
    fine = await call("browser.open", ctx, {"url": site["base"] + "/page/fine"})
    assert fine["ok"] is True and "blocked" not in fine
    read = await call("browser.read", ctx, {})
    assert read["ok"] is True and "page fine" in read["text"]


# ---------------------------------------------------------------------------------------------- SSRF
async def test_private_targets_stay_unreachable_after_redirects(site, browser):
    tab = await service.open_tab(site["base"] + "/page/start", owner="user")
    for path in ("/redirect-private", "/redirect-metadata"):
        info = await service.navigate(tab["id"], site["base"] + path)
        text = await browser.call(browser.evaluate_inner, tab["id"], "() => document.body ? document.body.innerText : ''")
        assert "internal service" not in text
        assert info["url"] != site["base"] + "/secret"
    refused = {(r["host"], r["port"]) for r in browser.proxy.stats.recent if r["verdict"] == "refused"}
    assert ("127.0.0.1", site["other"]) in refused  # the redirect hop was vetted by the SSRF proxy ...
    assert ("169.254.169.254", 80) in refused  # ... and refused before any connection was made
