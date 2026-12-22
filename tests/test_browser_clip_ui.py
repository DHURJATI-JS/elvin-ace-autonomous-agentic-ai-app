"""The browser page in a real browser (see test_browser_panel_ui.py: no server, the built-in browser is a stand-in):
the bookmark star, copy and paste with and without https, and what the live view sends and drops."""

# ruff: noqa: E501, F811 - long selectors and assertion lines; pytest fixtures are imported by name
from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from app.core.limits import LIMITS
from app.services.browser.runtime import get_runtime
from tests.conftest import api_headers
from tests.test_browser_panel_ui import TAB, URL, chromium, fake_tab, open_page, play  # noqa: F401 - fixtures

SECURE = "http://localhost"
PNG = io.BytesIO()
Image.new("RGB", (8, 8), (10, 200, 90)).save(PNG, "PNG")


@pytest.fixture
def at_point(fake_tab, monkeypatch):
    """What the stand-in browser reports under the pointer; ``asked`` lists the questions."""
    info = {"link": "", "image": "", "has_image": False, "editable": False, "text": "", "asked": []}

    async def call(fn, *args, call_timeout=60.0, **kwargs):
        if fn.__name__ == "clip_info_inner":
            info["asked"].append(args[1:])
            return {k: v for k, v in info.items() if k != "asked"}
        if fn.__name__ == "image_at_inner":
            return PNG.getvalue()
        return fake_tab.public() if fn.__name__ == "set_viewport_inner" else ""

    monkeypatch.setattr(get_runtime(), "call", call)
    return info


def sent(page, kind=None):
    events = page.evaluate("window.__sent")
    return [d for e, d in events if e == "browser.input" and (kind is None or d["kind"] == kind)]


def right_click(page, item):
    page.click("#bv-canvas", button="right", position={"x": 200, "y": 150})
    page.locator("[role=menu] [role=menuitem]", has=page.get_by_text(item, exact=True)).first.click()  # not the menu's title


def test_the_star_fills_everywhere_and_can_be_undone(chromium, auth_client, fake_tab):
    page, errors = open_page(chromium, auth_client)
    star = page.locator("#bv-bookmark")
    page.wait_for_selector("#bv-bookmark[aria-pressed=false]")
    star.click()
    assert star.get_attribute("aria-pressed") == "true"  # at once, not when the server has answered
    glow = page.evaluate("(() => { const s = getComputedStyle(document.querySelector('#bv-bookmark svg')); return [s.fill, s.filter]; })()")
    assert glow[0] != "none" and "drop-shadow" in glow[1]
    page.wait_for_function("document.querySelector('#bv-status-start').textContent === 'Bookmarked'")
    saved = auth_client.get("/api/browser/bookmarks", params={"url": URL}, headers=api_headers(auth_client)).json()["items"]
    assert len(saved) == 1 and saved[0]["title"] == "Solar roof guide"

    page.reload()
    page.wait_for_selector("#bv-bookmark[aria-pressed=true]")  # it knows on load
    assert "click to remove" in star.get_attribute("title")
    play(page, "sync", {"entity": "browser_bookmark", "action": "delete", "id": saved[0]["id"], "data": {"url": URL}})
    page.wait_for_selector("#bv-bookmark[aria-pressed=false]")  # removed on another device
    play(page, "sync", {"entity": "browser_bookmark", "action": "create", "id": saved[0]["id"], "data": saved[0]})
    page.wait_for_selector("#bv-bookmark[aria-pressed=true]")

    star.click()
    page.wait_for_selector(".toast:has-text('Bookmark removed')")
    assert star.get_attribute("aria-pressed") == "false"
    assert auth_client.get("/api/browser/bookmarks", params={"url": URL}, headers=api_headers(auth_client)).json()["items"] == []
    page.click(".toast button:has-text('Undo')")
    page.wait_for_selector("#bv-bookmark[aria-pressed=true]")
    page.wait_for_function("document.querySelector('#bv-bookmark').title.includes('remove')")
    again = auth_client.get("/api/browser/bookmarks", params={"url": URL}, headers=api_headers(auth_client)).json()["items"]
    assert again[0]["title"] == "Solar roof guide" and errors == []
    auth_client.delete(f"/api/browser/bookmarks/{again[0]['id']}", headers=api_headers(auth_client))


def test_copy_and_paste_without_https(chromium, auth_client, at_point, monkeypatch):
    monkeypatch.setitem(LIMITS, "browser_paste_chars", 12)
    page, errors = open_page(chromium, auth_client, socket=True)
    assert page.evaluate("window.isSecureContext") is False
    at_point.update(text="Wonderful words", link="https://example.com/a?b=1")
    right_click(page, "Copy link address")
    page.wait_for_selector(".toast:has-text('Link address copied')")
    right_click(page, "Copy")
    page.wait_for_selector(".toast:has-text('Text copied')")
    page.click("#bv-address")
    page.keyboard.press("Control+v")
    assert page.input_value("#bv-address") == "Wonderful words"  # really in the clipboard

    # Ctrl+V while the page has the keyboard: straight to the page, capped, with the rest of the keys unchanged
    page.click("#bv-canvas", position={"x": 200, "y": 150})
    page.keyboard.press("Control+v")
    page.wait_for_function("window.__sent.some(([e, d]) => d && d.kind === 'paste')")
    assert sent(page, "paste") == [{"tab": TAB, "kind": "paste", "text": "Wonderful wo", "cut": True}]
    play(page, "browser.paste", {"tab": TAB, "ok": True, "chars": 12, "cut": True})
    page.wait_for_selector(".toast:has-text('Only the first 12 characters')")
    play(page, "browser.paste", {"tab": TAB, "ok": False, "chars": 0, "cut": False})
    page.wait_for_selector(".toast:has-text('Click into a text field')")

    # the menu's Paste: greyed out without a focused field; with one it asks the user to paste, over http
    page.click("#bv-canvas", button="right", position={"x": 200, "y": 150})
    assert page.locator("[role=menu] [role=menuitem]:has-text('Paste')").get_attribute("aria-disabled") == "true"
    page.keyboard.press("Escape")
    at_point["editable"] = True
    right_click(page, "Paste")
    page.wait_for_selector(".dialog textarea")
    assert "http://" in page.inner_text(".dialog")
    page.wait_for_function("document.activeElement.tagName === 'TEXTAREA' && document.activeElement.closest('.dialog')")
    page.keyboard.press("Control+v")
    page.wait_for_selector(".dialog", state="detached")
    assert len(sent(page, "paste")) == 2 and errors == []

    at_point["text"] = "cut me"
    right_click(page, "Cut")
    page.wait_for_function("window.__sent.some(([e, d]) => d && d.key === 'Delete')")
    right_click(page, "Select all")
    page.wait_for_function("window.__sent.some(([e, d]) => d && d.key === 'Control+a')")
    at_point.update(has_image=True, image="https://example.com/pic.jpg")
    right_click(page, "Copy picture address")
    right_click(page, "Copy picture")  # a picture itself needs https: its address, and the reason
    page.wait_for_selector(".toast:has-text('needs https')")


def test_pictures_and_paste_with_a_secure_connection(chromium, auth_client, at_point):
    page, errors = open_page(chromium, auth_client, socket=True, origin=SECURE)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=SECURE)
    at_point.update(has_image=True, image="https://example.com/pic.jpg", editable=True)
    right_click(page, "Copy picture")
    page.wait_for_selector(".toast:has-text('Picture copied')")
    assert page.evaluate("navigator.clipboard.read().then((items) => items[0].types)") == ["image/png"]
    page.evaluate("navigator.clipboard.writeText('from my clipboard')")
    right_click(page, "Paste")
    page.wait_for_function("window.__sent.some(([e, d]) => d && d.kind === 'paste')")
    assert sent(page, "paste")[0]["text"] == "from my clipboard"
    page.context.clear_permissions()
    page.evaluate("() => { navigator.clipboard.readText = () => Promise.reject(new DOMException('no', 'NotAllowedError')); }")
    right_click(page, "Paste")
    page.wait_for_selector(".dialog:has-text('did not allow')")
    assert errors == []


def test_a_long_press_on_a_phone_opens_the_menu_and_sends_no_click(chromium, auth_client, at_point):
    page, errors = open_page(chromium, auth_client, socket=True, size=(390, 780), touch=True)
    assert page.is_visible("#bv-paste")
    at_point.update(text="Wonderful", editable=False)
    page.evaluate("""() => new Promise((done) => { const c = document.querySelector('#bv-canvas'), r = c.getBoundingClientRect();
        const o = { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 5, isPrimary: true, clientX: r.left + 80, clientY: r.top + 60, button: 0, buttons: 1 };
        c.dispatchEvent(new PointerEvent('pointerdown', o)); setTimeout(() => { c.dispatchEvent(new PointerEvent('pointerup', { ...o, buttons: 0 })); done(); }, 900); })""")
    page.wait_for_selector("[role=menu]:has-text('Copy')")
    assert at_point["asked"][0][2] is True  # the word under the finger gets selected
    assert sent(page, "click") == [] and errors == []
    menu = page.evaluate("(() => { const r = document.querySelector('[role=menu]').getBoundingClientRect(); return [r.left, r.right, r.bottom]; })()")
    assert menu[0] >= 0 and menu[1] <= 390 and menu[2] <= 780


def test_input_is_sent_at_once_and_only_runs_of_moves_are_put_together(chromium, auth_client, at_point):
    page, _ = open_page(chromium, auth_client, socket=True)
    page.evaluate("""async () => { const c = document.querySelector('#bv-canvas');  // the page's entrance animation is over
        for (let same = 0, last = 0; same < 8;) { const w = c.getBoundingClientRect().width; same = w === last ? same + 1 : 0; last = w; await new Promise((f) => requestAnimationFrame(f)); } }""")
    page.evaluate("""() => new Promise((done) => { const c = document.querySelector('#bv-canvas'), r = c.getBoundingClientRect(); window.__sent.length = 0;
        const at = (x) => ({ bubbles: true, cancelable: true, pointerType: 'mouse', pointerId: 1, isPrimary: true, clientX: r.left + x, clientY: r.top + 50 });
        for (let i = 0; i < 60; i += 1) c.dispatchEvent(new PointerEvent('pointermove', at(i)));
        window.__first = window.__sent.length;
        for (let i = 0; i < 12; i += 1) c.dispatchEvent(new WheelEvent('wheel', { ...at(59), deltaY: 10 }));
        window.__wheels = window.__sent.filter(([e, d]) => d.kind === 'wheel').length;
        setTimeout(() => { c.dispatchEvent(new PointerEvent('pointerdown', { ...at(59), button: 0, buttons: 1 })); done(); }, 120); })""")
    moves, wheels = sent(page, "move"), sent(page, "wheel")
    assert page.evaluate("[window.__first, window.__wheels]") == [1, 1]  # the first of each right away
    assert len(moves) == 2 and len(wheels) <= 3
    scale = page.evaluate("document.querySelector('#bv-canvas').width / document.querySelector('#bv-canvas').getBoundingClientRect().width")
    assert abs(moves[-1]["x"] - 59 * scale) <= 2  # the last position arrives
    assert abs(sum(w["dy"] for w in wheels) - 120 * scale) <= 3  # and the whole distance
    assert sent(page, "down")


def test_only_the_newest_frame_is_drawn_and_everything_is_acknowledged(chromium, auth_client, at_point):
    page, _ = open_page(chromium, auth_client, socket=True)
    out = io.BytesIO()
    Image.new("RGB", (64, 40), (250, 0, 0)).save(out, "JPEG")
    acks = page.evaluate("""async ([tab, b64]) => { const m = await import('/static/js/core/realtime.js');
        const data = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)).buffer; window.__sent.length = 0;
        for (let seq = 1; seq <= 6; seq += 1) m.emitLocal('browser.frame', { tab, seq, w: 1280, h: 800, data });
        m.emitLocal('browser.frame', { tab: 'other', seq: 99, w: 1280, h: 800, data });
        await new Promise((r) => setTimeout(r, 500));
        const px = document.querySelector('#bv-canvas').getContext('2d').getImageData(600, 400, 1, 1).data;
        return [window.__sent.filter(([e]) => e === 'browser.ack').map(([, d]) => d.seq), px[0] > 200 && px[1] < 60]; }""", [TAB, base64.b64encode(out.getvalue()).decode()])
    assert acks == [[1, 6], True]  # 2-5 were stale before they could be drawn
