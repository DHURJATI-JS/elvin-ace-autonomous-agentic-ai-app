"""Real-browser check of the picture viewer + editor (headless Chromium through Playwright), no server needed.

A small harness page holds content pictures and UI pictures; every request is answered by ``page.route`` (static
files from app/static, generated PNGs, canned /api/photo-editor answers). The REAL core/photo-viewer.js runs, so this
covers: which pictures open the viewer (and which are left alone), no new tab, previous / next, zoom keys, Escape and
focus restore, edit mode (adjust, rotate, undo), "Save as new version" posting multipart with CSRF + idempotency
headers, and pictures from another site that can be viewed but not edited. Only the slow-picture test starts a (tiny,
loopback) server: ``page.route`` cannot send half a file. Skipped when Chromium is not installed.
"""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://elvin.test"

PAGE = """<!doctype html><html lang="en" class="dark" data-theme="dark"><head><meta charset="utf-8">
<meta name="csrf-token" content="t"><link rel="stylesheet" href="/static/css/tailwind.css"></head>
<body class="bg-surface-0 text-ink" data-user="1" data-page="chat"><div id="app"><main id="main">
<a id="l1" href="/files/5/preview" target="_blank" rel="noopener">
<img id="p1" src="/api/files/5/thumb?size=320" alt="image" width="200" height="150"></a>
<img id="p2" src="/img/b.png" alt="Second picture" width="160" height="160">
<img id="icon" src="/img/b.png" alt="" width="20" height="20">
<button id="btn" type="button"><img id="btnimg" src="/img/b.png" alt="" width="100" height="100"></button>
<div data-no-viewer><img id="nv" src="/img/b.png" alt="" width="100" height="100"></div>
<a href="/some/page"><img id="pagelink" src="/img/b.png" alt="" width="100" height="100"></a>
<img id="avatar" class="avatar" src="/img/b.png" alt="" width="100" height="100">
<img id="xo" src="http://other.test/c.png" alt="Elsewhere" width="120" height="90">
</main></div><div id="toasts" class="toasts"></div><div id="dialog-root"></div>
<script type="module" src="/harness.js"></script></body></html>"""
HARNESS = """import * as pv from "/static/js/core/photo-viewer.js";
window.__pv = pv;"""


def _png(size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except Exception as exc:  # no browser installed on this machine
            pytest.skip(f"Chromium is not available: {exc}")
        yield chromium
        chromium.close()


def _harness(browser, minified: bool = False, origin: str = ORIGIN):
    """(context, page, saves, page errors) of a fresh harness page, loaded. ``minified``: the JS as the app serves
    it in production (app.core.minify). ``origin``: the address of the page; /slow.png really goes there."""
    from app.core.minify import minify_js

    saves: list[dict] = []
    big = _png((640, 480), (40, 120, 200))
    small = _png((300, 300), (220, 90, 60))
    other = _png((200, 150), (20, 200, 90))

    def handle(route):
        url = route.request.url
        path = url.split(origin, 1)[-1].split("?", 1)[0] if url.startswith(origin) else url
        if url.startswith("http://other.test/"):
            return route.fulfill(status=200, body=other, content_type="image/png")
        if path == "/":
            return route.fulfill(status=200, body=PAGE, content_type="text/html")
        if path == "/harness.js":
            return route.fulfill(status=200, body=HARNESS, content_type="text/javascript")
        if path.startswith("/static/"):
            file = STATIC / path[len("/static/"):]
            kind = "text/css" if file.suffix == ".css" else "text/javascript"
            body = file.read_bytes()
            if minified and file.suffix == ".js":
                body = minify_js(body.decode("utf-8")).encode("utf-8")
            return route.fulfill(status=200, body=body, content_type=kind)
        if path in ("/files/5/preview", "/api/files/5/thumb"):
            return route.fulfill(status=200, body=big if path.startswith("/files") else small, content_type="image/png")
        if path == "/img/b.png":
            return route.fulfill(status=200, body=small, content_type="image/png")
        if path == "/slow.png":
            return route.continue_()
        if path == "/api/photo-editor/source":
            if "%2Ffiles%2F5%2F" in url or "/files/5/" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "file_id": 5, "name": "sunset.png", "size": 123456, "mime": "image/png", "sha256": "a" * 64,
                    "versions": 1, "download": "/files/5/download", "original": "/files/5/preview",
                    "versionable": True, "format": "PNG"}))
            return route.fulfill(status=404, content_type="application/json", body='{"detail":"not a file"}')
        if path == "/api/photo-editor/save":
            req = route.request
            saves.append({"method": req.method, "headers": req.headers, "body": req.post_data_buffer or b""})
            return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "id": 5, "name": "sunset.png", "folder": "images", "sha256": "b" * 64, "size": 2000,
                "version_count": 2, "mode": "copy" if b'name="mode"\r\n\r\ncopy' in saves[-1]["body"] else "version"}))
        return route.fulfill(status=404, body="not found")

    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", handle)
    page.goto(f"{origin}/")
    return context, page, saves, errors


@pytest.mark.parametrize("minified", [False, True], ids=["source", "minified"])
def test_viewer_and_editor_in_a_real_browser(browser, minified):
    context, page, saves, errors = _harness(browser, minified)
    page.wait_for_function("window.__pv && document.querySelector('#p1').complete"
                           " && document.querySelector('#xo').complete")

    # UI pictures and pictures with their own behaviour are left alone
    verdict = page.evaluate("""() => Object.fromEntries(['p1','p2','icon','btnimg','nv','pagelink','avatar','xo']
        .map((id) => [id, window.__pv.isContentImage(document.getElementById(id))]))""")
    assert verdict == {"p1": True, "p2": True, "icon": False, "btnimg": False, "nv": False, "pagelink": False,
                       "avatar": False, "xo": True}
    page.click("#icon")
    assert page.locator(".pv-root").count() == 0 or page.locator(".pv-root").is_hidden()

    # a picture link opens the viewer, not a new tab; the full-size file and its name/size are shown
    page.click("#p1")
    root = page.locator(".pv-root")
    root.wait_for(state="visible")
    assert len(context.pages) == 1
    page.wait_for_function("document.querySelector('.pv-img').naturalWidth === 640")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'sunset.png'")
    assert "640 × 480 px" in page.locator(".pv-sub").inner_text()
    assert root.get_attribute("role") == "dialog" and root.get_attribute("aria-modal") == "true"

    # previous / next and zoom keys
    page.keyboard.press("ArrowRight")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'Second picture'")
    page.keyboard.press("ArrowLeft")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'sunset.png'")
    page.wait_for_function("document.querySelector('.pv-img').naturalWidth === 640")
    fit = page.locator(".pv-zoom").inner_text()
    page.keyboard.press("+")
    assert page.locator(".pv-zoom").inner_text() != fit
    page.keyboard.press("0")
    assert page.locator(".pv-zoom").inner_text() == fit

    # focus stays inside the viewer
    for _ in range(14):
        page.keyboard.press("Tab")
        assert page.evaluate("document.querySelector('.pv-root').contains(document.activeElement)")

    # edit mode: adjust, rotate, undo, save as new version
    page.keyboard.press("e")
    page.wait_for_function("document.querySelector('.pv-root').dataset.mode === 'edit'")
    assert page.locator(".pv-save-version").is_visible()
    before = page.evaluate("""() => { const c = document.querySelector('.pv-canvas');
        return Array.from(c.getContext('2d').getImageData(c.width / 2, c.height / 2, 1, 1).data); }""")
    page.evaluate("""() => { const r = document.querySelector('.pv-range[aria-label="Brightness"]');
        r.value = '60'; r.dispatchEvent(new Event('input', { bubbles: true }));
        r.dispatchEvent(new Event('change', { bubbles: true })); }""")
    page.wait_for_timeout(120)
    after = page.evaluate("""() => { const c = document.querySelector('.pv-canvas');
        return Array.from(c.getContext('2d').getImageData(c.width / 2, c.height / 2, 1, 1).data); }""")
    assert after[0] > before[0] and after[2] > before[2]
    page.click('.pv-tab[data-tab="crop"]')
    page.click('button[aria-label="Rotate right"]')
    portrait = page.evaluate("() => { const c = document.querySelector('.pv-canvas'); return c.height > c.width; }")
    assert portrait
    page.keyboard.press("Control+z")
    assert page.evaluate("() => { const c = document.querySelector('.pv-canvas'); return c.width > c.height; }")
    page.click(".pv-save-version")
    page.wait_for_function("document.querySelector('.pv-root').dataset.mode === 'view'")
    assert len(saves) == 1
    sent = saves[0]
    assert sent["method"] == "POST" and sent["headers"].get("x-csrf-token") == "t"
    assert sent["headers"].get("x-idempotency-key")
    assert "multipart/form-data" in sent["headers"].get("content-type", "")
    body = sent["body"]
    assert b'name="mode"\r\n\r\nversion' in body and b'name="file_id"\r\n\r\n5' in body
    assert b'name="base_sha256"\r\n\r\n' + b"a" * 64 in body and b"\x89PNG" in body

    # Escape closes and gives the focus back to the picture link
    page.keyboard.press("Escape")
    root.wait_for(state="hidden")
    assert page.evaluate("document.activeElement && document.activeElement.id") == "l1"

    # a picture from another site: viewable, not editable
    page.click("#xo")
    root.wait_for(state="visible")
    page.wait_for_function("document.querySelector('.pv-img').naturalWidth === 200")
    edit = page.locator(".pv-edit-btn")
    assert edit.get_attribute("aria-disabled") == "true" and "another website" in (edit.get_attribute("title") or "")
    page.keyboard.press("e")
    assert root.get_attribute("data-mode") == "view"
    assert "another website" in page.locator(".pv-msg").inner_text()
    page.keyboard.press("Escape")
    root.wait_for(state="hidden")

    # a picture inside an open dialog (the Files preview): the viewer opens above it, Esc closes only the viewer
    page.evaluate("""() => { const b = document.createElement('div'); b.className = 'dialog-backdrop'; b.id = 'dlg';
        b.innerHTML = '<div class="dialog" role="dialog"><img id="inner" src="/img/b.png" alt="In a dialog"'
          + ' width="200" height="200"></div>';
        document.getElementById('dialog-root').append(b); }""")
    page.click("#inner")
    root.wait_for(state="visible")
    z = page.evaluate("""() => [getComputedStyle(document.querySelector('.pv-root')).zIndex,
        getComputedStyle(document.getElementById('dlg')).zIndex]""")
    assert int(z[0]) > int(z[1])
    page.keyboard.press("Escape")
    root.wait_for(state="hidden")
    assert page.locator("#dlg").count() == 1
    assert not errors, errors
    context.close()


def test_a_zoom_made_before_the_load_event_is_kept(browser):
    """A picture has its size (and can be zoomed) a moment before its ``load`` event: on a busy machine a key pressed in
    between was undone when the event fitted the picture to the screen again. The keys go in while the event is still
    queued: promises run before it, timers and events do not."""
    context, page, _saves, errors = _harness(browser)
    page.wait_for_function("window.__pv && document.querySelector('#p1').complete")
    page.click("#p1")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'sunset.png'")
    page.wait_for_selector(".pv-root:not(.is-loading)")
    page.keyboard.press("ArrowRight")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'Second picture'")
    page.wait_for_selector(".pv-root:not(.is-loading)")
    early, loading, kept, size, info = page.evaluate("""async () => {
      const root = document.querySelector('.pv-root');
      const img = root.querySelector('.pv-img'), label = root.querySelector('.pv-zoom');
      const key = (k) => document.body.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }));
      const keep = new Image(); // holds the first picture in the browser's memory: it is there at once, every time
      keep.src = '/files/5/preview';
      await keep.decode();
      const loaded = new Promise((done) => img.addEventListener('load', () => setTimeout(done, 50), { once: true }));
      key('ArrowLeft');
      const info = root.querySelector('.pv-sub').textContent;
      for (let i = 0; i < 200 && !(img.complete && img.naturalWidth === 640); i++) await null;
      key('+');
      const now = [label.textContent, root.classList.contains('is-loading')];
      await loaded;
      return [...now, label.textContent, img.style.width, info];
    }""")
    assert loading, "the load event had already run: this test proves nothing"
    assert early == kept == "125%" and size == "640px"
    assert "300 × 300" not in info, "the info line shows the size of the picture before"
    assert "640 × 480 px" in page.locator(".pv-sub").inner_text()
    page.keyboard.press("ArrowRight")  # the next picture starts fitted again, with its own size
    page.wait_for_function("document.querySelector('.pv-img').style.width === '300px'")
    assert page.locator(".pv-zoom").inner_text() == "100%" and not errors
    context.close()


@contextmanager
def _half_sent(picture: bytes):
    """(server address, send the rest) of a picture whose second half waits, as on a slow connection."""
    rest = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(picture)))
            self.end_headers()
            self.wfile.write(picture[: len(picture) // 2])
            self.wfile.flush()
            rest.wait(20)
            self.wfile.write(picture[len(picture) // 2 :])

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", rest.set
    finally:
        rest.set()
        server.shutdown()
        server.server_close()


def test_a_picture_that_is_still_arriving_can_be_zoomed(browser):
    """A big picture on a slow line has its size long before its ``load`` event. The zoom keys work from then on, count
    from its own size (not from the picture before it), and what they did stays when the rest has arrived."""
    noise = io.BytesIO()
    Image.effect_noise((900, 700), 90).save(noise, "PNG")  # noise does not compress: the half is a real half
    loading = "document.querySelector('.pv-root').classList.contains('is-loading')"
    with _half_sent(noise.getvalue()) as (origin, send_the_rest):
        context, page, _saves, errors = _harness(browser, origin=origin)
        label = page.locator(".pv-zoom")
        page.set_viewport_size({"width": 500, "height": 420})  # both pictures are shrunk to fit, each by its own factor
        page.wait_for_function("window.__pv")
        page.evaluate("window.__pv.openPhotoViewer([{ src: '/files/5/preview' }, { src: '/slow.png' }])")
        page.wait_for_selector(".pv-root:not(.is-loading)")
        before = label.inner_text()
        page.keyboard.press("ArrowRight")
        page.wait_for_function("document.querySelector('.pv-img').naturalWidth === 900")
        page.keyboard.press("0")
        fitted = label.inner_text()
        assert int(fitted[:-1]) < int(before[:-1]) < 100
        page.keyboard.press("1")
        assert label.inner_text() == "100%"
        page.keyboard.press("+")
        assert label.inner_text() == "125%" and page.evaluate(loading)
        send_the_rest()
        page.wait_for_selector(".pv-root:not(.is-loading)")
        assert label.inner_text() == "125%"
        page.keyboard.press("0")
        assert label.inner_text() == fitted and not errors
        context.close()


def test_editor_tools_in_a_real_browser(browser):
    """Crop (preset + apply), flip, resize, pen, text, filter, compare, reset, redo, save a copy and download."""
    context, page, saves, errors = _harness(browser)
    page.wait_for_function("window.__pv && document.querySelector('#p1').complete")
    page.click("#p1")
    page.wait_for_function("document.querySelector('.pv-img').naturalWidth === 640")
    page.wait_for_function("document.querySelector('.pv-name').textContent === 'sunset.png'")
    page.click(".pv-edit-btn")
    page.wait_for_function("document.querySelector('.pv-root').dataset.mode === 'edit'")
    ratio = "() => { const c = document.querySelector('.pv-canvas'); return +(c.width / c.height).toFixed(2); }"

    # crop to 1:1 and apply; flip keeps the size
    page.click('.pv-tab[data-tab="crop"]')
    page.click('.pv-chip[data-ratio="1:1"]')
    page.click("text=Apply crop")
    assert page.evaluate(ratio) == 1.0
    page.click('button[aria-label="Flip horizontally"]')
    assert page.evaluate(ratio) == 1.0

    # resize to 200 x 100 (proportions unlocked)
    page.click('.pv-tab[data-tab="resize"]')
    assert page.input_value('input[aria-label="Width in pixels"]') == "432"  # 480 * 0.9 crop
    page.uncheck('input[aria-label="Keep proportions"]')
    page.fill('input[aria-label="Width in pixels"]', "200")
    page.fill('input[aria-label="Height in pixels"]', "100")
    page.click("text=Apply size")
    assert page.evaluate(ratio) == 2.0

    # pen stroke and text change pixels; the filter too
    def center_pixel(fy: float = 0.5):
        return page.evaluate("""(fy) => { const c = document.querySelector('.pv-canvas');
            return Array.from(c.getContext('2d').getImageData(c.width / 2, c.height * fy, 1, 1).data); }""", fy)

    page.click('.pv-tab[data-tab="draw"]')
    box = page.locator(".pv-canvas").bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    plain = center_pixel()
    page.mouse.move(cx - 30, cy)
    page.mouse.down()
    page.mouse.move(cx + 30, cy, steps=6)
    page.mouse.up()
    page.wait_for_timeout(80)
    assert center_pixel() != plain
    page.click('.pv-chip[data-tool="text"]')
    page.fill('input[aria-label="Text to place on the picture"]', "Hello")
    page.mouse.click(box["x"] + 20, box["y"] + 20)
    undo_enabled = page.evaluate("() => !document.querySelector('.pv-undo').disabled")
    assert undo_enabled
    page.click('.pv-tab[data-tab="filters"]')
    before = center_pixel(0.8)  # below the pen line: annotations sit on top of filters and keep their colour
    page.click('.pv-chip[data-filter="grayscale"]')
    page.wait_for_timeout(80)
    gray = center_pixel(0.8)
    assert gray != before and gray[0] == gray[1] == gray[2]

    # compare shows the original (landscape), then back to the edit
    compare = page.locator('button[aria-label="Compare with the original"]')
    compare.focus()
    page.keyboard.press("Enter")
    assert page.evaluate(ratio) == 1.33
    page.keyboard.press("Enter")
    assert page.evaluate(ratio) == 2.0

    # reset -> original size; undo brings the edit back, redo resets again
    page.click('button[aria-label="Reset all edits"]')
    assert page.evaluate(ratio) == 1.33
    page.keyboard.press("Control+z")
    assert page.evaluate(ratio) == 2.0
    page.keyboard.press("Control+y")
    assert page.evaluate(ratio) == 1.33
    page.keyboard.press("Control+z")

    # save a copy (no file_id needed to be the same picture: it is sent when known) and download
    page.click("text=Save as a copy")
    page.wait_for_function("document.querySelector('.pv-msg').textContent.startsWith('Saved a copy')")
    sent = saves[-1]["body"]
    assert b'name="mode"\r\n\r\ncopy' in sent and b'name="file_id"\r\n\r\n5' in sent
    assert b"sunset (edited).png" in sent
    with page.expect_download() as info:
        page.click(".pv-save >> text=Download")
    assert info.value.suggested_filename == "sunset (edited).png"
    with Image.open(info.value.path()) as img:
        assert img.size == (200, 100)

    # leaving with unsaved changes asks first (a dialog above the viewer)
    page.click('.pv-tab[data-tab="adjust"]')
    page.evaluate("""() => { const r = document.querySelector('.pv-range[aria-label="Contrast"]');
        r.value = '30'; r.dispatchEvent(new Event('input', { bubbles: true }));
        r.dispatchEvent(new Event('change', { bubbles: true })); }""")
    page.keyboard.press("Escape")
    page.wait_for_selector("#dialog-root .dialog-backdrop")
    z = page.evaluate("""() => [getComputedStyle(document.querySelector('#dialog-root .dialog-backdrop')).zIndex,
        getComputedStyle(document.querySelector('.pv-root')).zIndex]""")
    assert int(z[0]) > int(z[1])
    page.click('#dialog-root button:text-is("Discard")')
    page.wait_for_function("document.querySelector('.pv-root').dataset.mode === 'view'")
    assert not errors, errors
    context.close()


def test_pictures_get_a_download_link_on_hover(browser):
    """The user's request: embedded download links on pictures and videos. A real <a download> at the picture's corner
    - never on icons, and it does not open the viewer."""
    _context, page, _saves, errors = _harness(browser)
    link = page.locator('a[aria-label="Download this picture"]')
    page.mouse.move(0, 0)
    page.hover("#p2")
    link.wait_for(state="visible", timeout=5000)
    assert link.get_attribute("href").endswith("/img/b.png") and link.get_attribute("download")
    box, pic = link.bounding_box(), page.locator("#p2").bounding_box()
    assert box["x"] >= pic["x"] - 2 and box["x"] + box["width"] <= pic["x"] + pic["width"] + 2
    link.dispatch_event("click")  # dispatch: no real download in the harness
    assert page.locator(".pv-root").count() == 0 or not page.locator(".pv-root").is_visible()
    page.mouse.move(1, 1)
    page.hover("#icon")
    page.wait_for_timeout(400)
    assert not link.is_visible()  # icons have no download link
    assert not errors
