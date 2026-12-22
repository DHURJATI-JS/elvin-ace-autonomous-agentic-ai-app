"""Whose tab it is, and copy / paste, in a real Chromium on pages served by the test itself (never a real site):
a tab the AI opened becomes the user's as soon as they act in it - and only then -, the AI leaves it alone from then on
and the history keeps both apart; what can be copied at a point, pictures as PNG, and pasting only into a focused field.
Frames go to the viewer's own socket, the newest one only.

Loopback is allow-listed for the fixture port ONLY (netguard.allow_loopback_for_tests, refused outside APP_ENV=test).
"""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.system import BrowserHistory
from app.routers import browser as router
from app.services.browser import netguard, service
from app.services.browser.runtime import get_runtime
from app.services.browser.service import UserTookOver
from app.skills.tools import ToolContext, call

PAGE = """<!doctype html><html><head><title>{title}</title></head><body style="margin:0;font:16px Arial">
<a id="next" href="/two" style="position:absolute;left:20px;top:20px">Next page</a>
<a id="blank" href="/three" target="_blank" style="position:absolute;left:200px;top:20px">In a new tab</a>
<p style="position:absolute;left:20px;top:60px;margin:0">Wonderful words to copy</p>
<button style="position:absolute;left:20px;top:100px" onclick="setTimeout(() => {{ location.href = '/two?by=button'; }}, 60)">Go</button>
<form action="/two" style="position:absolute;left:20px;top:140px"><input id="q" name="q" style="width:200px"></form>
<textarea id="area" style="position:absolute;left:20px;top:180px;width:300px;height:60px"></textarea>
<input id="ro" readonly value="fixed" style="position:absolute;left:400px;top:140px"><input id="pw" type="password" value="hunter2" style="position:absolute;left:400px;top:180px">
<img id="pic" src="/pic.png" style="position:absolute;left:20px;top:280px;width:60px;height:40px">
<div id="plain" style="position:absolute;left:500px;top:300px;width:200px;height:100px">plain</div>{extra}</body></html>"""


def picture() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (120, 80), (200, 30, 60)).save(out, "JPEG")
    return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        kind, body = "text/html", b""
        if path == "/pic.png":
            kind, body = "image/jpeg", picture()
        else:
            extra = "<script>setTimeout(() => { location.href = '/two?by=site'; }, 900)</script>" if path == "/redirects" else ""
            body = PAGE.format(title=f"Page {path}", extra=extra).encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with netguard.allow_loopback_for_tests(server.server_address[1]):
        yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
async def browser(site, monkeypatch):
    from app.db.init_db import create_all

    await create_all()
    runtime = get_runtime()
    runtime.events = []
    real = runtime.emit

    def emit(event, data, *, room=None, direct=False):
        runtime.events.append((event, data, room, direct))
        return real(event, data, room=room, direct=direct)

    monkeypatch.setattr(runtime, "emit", emit)
    yield runtime
    for tab_id in list(runtime.tabs):
        await runtime.close_tab(tab_id)
    await runtime.drain_hooks()


async def until(check, timeout=6.0):
    for _ in range(int(timeout / 0.05)):
        if check():
            return True
        await asyncio.sleep(0.05)
    return bool(check())


async def ai_tab(site, path="/one"):
    tab = await service.open_tab(site + path, owner="ai", user_id=1)
    runtime = get_runtime()
    runtime.end_ai(tab["id"])
    return runtime.get_tab(tab["id"])


def press(runtime, tab, x, y, button="left"):
    for kind in ("down", "up"):
        assert runtime.post_input(tab.id, {"kind": kind, "x": x, "y": y, "button": button, "clicks": 1})["ok"]


# ------------------------------------------------------------------------------------------------ whose tab
async def test_following_a_link_makes_it_the_users_tab_and_history_keeps_both_apart(site, browser):
    tab = await ai_tab(site)
    assert tab.owner == "ai" and browser.ai_tab_id == tab.id
    press(browser, tab, 40, 28)
    assert await until(lambda: tab.url.endswith("/two"))
    assert tab.owner == "user" and browser.ai_tab_id is None
    strips = [d for e, d, *_ in browser.events if e == "browser.tabs"]
    assert next(t for t in strips[-1]["tabs"] if t["id"] == tab.id)["owner"] == "user"  # told to every device
    await asyncio.sleep(0.5)
    await browser.drain_hooks()
    async with get_sessionmaker()() as db:
        rows = [(h.url, h.by_ai) for h in (await db.execute(select(BrowserHistory).order_by(BrowserHistory.id.desc()).limit(2))).scalars()]
    assert rows == [(f"{site}/two", False), (f"{site}/one", True)]


async def test_the_ai_leaves_a_tab_the_user_took_alone(site, browser):
    tab = await ai_tab(site)
    browser.user_acts(tab.id)
    with pytest.raises(UserTookOver):
        browser.mark_ai(tab.id, "clicking")
    with pytest.raises(UserTookOver):
        await service.resolve_tab(tab.id)
    assert await service.close_tab(tab.id, by_ai=True) is False and tab.id in browser.tabs
    ctx = ToolContext(user_id=1)
    read = await call("browser.read", ctx, {"tab": tab.id})
    assert read["ok"] is False and read["user_took_over"] is True
    opened = await call("browser.open", ctx, {"url": f"{site}/two", "tab": tab.id})  # it goes on in a tab of its own
    assert opened["ok"] and opened["tab"] != tab.id and browser.get_tab(opened["tab"]).owner == "ai" and tab.url.endswith("/one")


async def test_the_sites_own_redirect_changes_nothing(site, browser):
    tab = await ai_tab(site, "/redirects")
    press(browser, tab, 600, 350)  # on plain text: not a way to anywhere
    assert await until(lambda: tab.url.endswith("by=site"))
    assert tab.owner == "ai" and browser.ai_tab_id == tab.id


async def test_buttons_and_forms_count_when_they_lead_somewhere(site, browser):
    tab = await ai_tab(site)
    press(browser, tab, 35, 112)
    assert await until(lambda: "by=button" in tab.url) and tab.owner == "user"
    form = await ai_tab(site)
    press(browser, form, 60, 150)
    browser.post_input(form.id, {"kind": "type", "text": "x"})
    await asyncio.sleep(0.3)
    assert form.owner == "ai"  # clicking into a field leads nowhere
    browser.post_input(form.id, {"kind": "key", "key": "Enter"})
    assert await until(lambda: "/two?q=x" in form.url) and form.owner == "user"


async def test_a_new_tab_from_a_clicked_link_is_the_users_too(site, browser):
    tab = await ai_tab(site)
    press(browser, tab, 230, 28)
    assert await until(lambda: len(browser.tabs) == 2)
    assert tab.owner == "user" and browser.tabs[browser.order[-1]].owner == "user"


async def test_taking_over_and_handing_back(site, browser):
    tab = await ai_tab(site)
    browser.mark_ai(tab.id, "reading")
    browser.user_acts(tab.id)  # while the AI works in it: the same as "Take over"
    assert tab.user_override and tab.owner == "user" and browser.ai_tab_id is None
    browser.release(tab.id)
    assert tab.owner == "ai" and browser.ai_tab_id == tab.id and not tab.handed_over
    browser.mark_ai(tab.id, "reading on")
    own = await service.open_tab(f"{site}/one", owner="user", user_id=1)
    browser.takeover(own["id"])
    browser.release(own["id"])
    assert browser.get_tab(own["id"]).owner == "user"  # it never was the AI's


async def test_typed_addresses_and_back_through_the_api(site, browser):
    class User:
        id, prefs = 1, {}

    tab = await ai_tab(site)
    await router.api_navigate(tab.id, router.Navigate(url=f"{site}/two"), User())
    assert tab.owner == "user" and tab.url.endswith("/two")
    other = await ai_tab(site)
    await service.navigate(other.id, f"{site}/two", by_ai=True)
    browser.end_ai(other.id)
    await router.api_tab_action(other.id, router.TabAction(action="reload"), User())
    assert other.owner == "ai"
    await router.api_tab_action(other.id, router.TabAction(action="back"), User())
    assert other.owner == "user" and other.url.endswith("/one")


# ------------------------------------------------------------------------------------------------ copy
async def clip(browser, tab, x, y, word=False):
    return await browser.call(browser.clip_info_inner, tab.id, x, y, word)


async def test_what_can_be_copied_at_a_point(site, browser):
    tab = browser.get_tab((await service.open_tab(f"{site}/one", owner="user"))["id"])
    link = await clip(browser, tab, 40, 28)
    assert link == {"link": f"{site}/two", "image": "", "has_image": False, "editable": False, "text": ""}
    word = await clip(browser, tab, 60, 70, word=True)  # a long press selects the word under the finger
    assert word["text"].strip() == "Wonderful"
    again = await clip(browser, tab, 60, 70, word=True)
    assert again["text"].strip() == "Wonderful"  # pressing the selection keeps it
    pic = await clip(browser, tab, 40, 300)
    assert pic["has_image"] and pic["image"] == f"{site}/pic.png"
    field = await clip(browser, tab, 60, 200, word=True)
    assert field["editable"] is True
    await browser.call(browser.evaluate_inner, tab.id, "() => { const p = document.getElementById('pw'); p.focus(); p.select(); }")
    assert (await clip(browser, tab, 420, 190))["text"] == ""  # never a password


async def test_a_picture_is_copied_as_png_from_what_the_page_loaded(site, browser):
    tab = browser.get_tab((await service.open_tab(f"{site}/one", owner="user"))["id"])
    data = await browser.call(browser.image_at_inner, tab.id, 40, 300)
    assert data == picture()  # the original bytes, not a photo of the page
    with Image.open(io.BytesIO(service.as_png(data))) as img:
        assert img.format == "PNG" and img.size == (120, 80)
    assert await browser.call(browser.image_at_inner, tab.id, 600, 350) is None
    assert service.as_png(b"<svg/>") is None


# ------------------------------------------------------------------------------------------------ paste
async def test_paste_goes_only_into_the_field_the_user_focused(site, browser, caplog):
    tab = browser.get_tab((await service.open_tab(f"{site}/one", owner="user"))["id"])

    def results():
        return [d for e, d, *_ in browser.events if e == "browser.paste"]

    caplog.set_level("DEBUG")
    browser.post_input(tab.id, router._clean_input({"kind": "paste", "text": "nowhere-to-go"}))
    assert await until(lambda: len(results()) == 1) and results()[0] == {"tab": tab.id, "ok": False, "chars": 0, "cut": False}
    press(browser, tab, 60, 200)
    text = "line one\nline two – ünïcode"
    browser.post_input(tab.id, router._clean_input({"kind": "paste", "text": text}))
    assert await until(lambda: len(results()) == 2) and results()[1]["ok"] is True
    assert await browser.call(browser.evaluate_inner, tab.id, "document.getElementById('area').value") == text
    await browser.call(browser.evaluate_inner, tab.id, "document.getElementById('ro').focus()")
    browser.post_input(tab.id, router._clean_input({"kind": "paste", "text": "x"}))
    assert await until(lambda: len(results()) == 3) and results()[2]["ok"] is False
    assert "nowhere-to-go" not in caplog.text and "line one" not in caplog.text  # never logged


def test_long_pastes_are_capped(monkeypatch):
    monkeypatch.setitem(LIMITS, "browser_paste_chars", 10)
    assert router._clean_input({"kind": "paste", "text": "x" * 50}) == {"kind": "paste", "text": "x" * 10, "cut": True}
    assert router._clean_input({"kind": "paste", "text": "short"}) == {"kind": "paste", "text": "short", "cut": False}


# ------------------------------------------------------------------------------------------------ frames
async def test_frames_go_to_each_viewers_socket_and_stop_without_viewers(site, browser):
    tab = browser.get_tab((await service.open_tab(f"{site}/one", owner="user"))["id"])

    def frames(sid):
        return [d for e, d, room, direct in browser.events if e == "browser.frame" and room == sid and direct]

    for sid in ("fast", "stuck"):
        await browser.call(browser.attach_viewer_inner, tab.id, sid)
    assert await until(lambda: frames("fast") and frames("stuck"))
    assert all(isinstance(f["data"], bytes) and f["data"].startswith(b"\xff\xd8") for f in frames("fast"))  # JPEG, not base64
    await browser.call(browser.evaluate_inner, tab.id, "() => { let n = 0; window.t = setInterval(() => { document.getElementById('plain').textContent = 'n' + n++; }, 20); }")
    for _ in range(40):
        for f in frames("fast")[-2:]:
            browser.ack(tab.id, f["seq"], "fast")
        await asyncio.sleep(0.03)
    quick, stuck = len(frames("fast")), len(frames("stuck"))
    assert quick >= 12 and stuck <= 5, (quick, stuck)  # the stuck viewer holds nobody up and builds no backlog
    await browser.call(browser.evaluate_inner, tab.id, "clearInterval(window.t)")
    await browser.call(browser.detach_viewer_inner, tab.id, "stuck")
    for _ in range(30):  # it stands still now: a last, sharp picture follows
        for f in frames("fast")[-2:]:
            browser.ack(tab.id, f["seq"], "fast")
        await asyncio.sleep(0.03)
    assert tab.frame_sharp and frames("fast")[-1]["data"] == tab.frame
    count = len(frames("fast"))
    await asyncio.sleep(0.5)
    assert len(frames("fast")) == count  # nothing changes: nothing is sent
    await browser.call(browser.detach_viewer_inner, tab.id, "fast")
    assert tab.streaming is False and tab.cdp is None
