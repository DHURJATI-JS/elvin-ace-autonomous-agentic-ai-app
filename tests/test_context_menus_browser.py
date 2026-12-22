"""Real-browser check of the right-click menus (Playwright, headless Chromium) against a RUNNING Elvin Ace - point it
at a throwaway instance, never the live one (it creates and deletes files, notes, to-dos...):

    set ELVIN_MENUS_E2E_BASE=http://127.0.0.1:54629
    set ELVIN_MENUS_E2E_USER=<admin user of that instance>
    set ELVIN_MENUS_E2E_PASS=<its password>
    .venv\\Scripts\\python.exe -m pytest tests/test_context_menus_browser.py -q

Skipped unless the three variables are set. Checks: folder-aware "New ▸" (Documents: document + text file, never a
spreadsheet; Music: generate music, disabled with the reason when ACE-Step is off), the file menu, the recycle bin
(Restore), keyboard use (Shift+F10, arrows, Esc), a long press on a 390 px phone, the menus of the other pages - and
0 console errors and 0 CSP violations on every page visited.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

BASE = os.environ.get("ELVIN_MENUS_E2E_BASE", "").rstrip("/")
USER = os.environ.get("ELVIN_MENUS_E2E_USER", "")
PASS = os.environ.get("ELVIN_MENUS_E2E_PASS", "")
pytestmark = pytest.mark.skipif(not (BASE and USER and PASS),
                                reason="set ELVIN_MENUS_E2E_BASE/_USER/_PASS (a throwaway instance)")

CSP_PROBE = """
window.__csp = [];
document.addEventListener('securitypolicyviolation',
  (e) => window.__csp.push(`${e.violatedDirective} ${e.blockedURI}`));
"""


class Watch:
    """Console errors, page errors and CSP violations of one page."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.problems: list[str] = []
        page.on("console", self._console)
        page.on("pageerror", lambda exc: self.problems.append(f"pageerror: {str(exc)[:300]}"))

    def _console(self, msg: Any) -> None:
        text = msg.text
        if msg.type == "error" or "Content Security Policy" in text or "Refused to" in text:
            self.problems.append(f"console.{msg.type}: {text[:300]}")

    def check(self) -> None:
        csp = self.page.evaluate("window.__csp || []")
        assert not csp, f"CSP violations: {csp}"
        assert not self.problems, "\n".join(self.problems)


def _login(page: Any) -> None:
    page.goto(f"{BASE}/auth/login", wait_until="domcontentloaded")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PASS)
    page.press("input[name=password]", "Enter")
    page.wait_for_load_state("networkidle")
    if "/legal" in page.url:
        page.get_by_text("I understand and accept").click()
        page.wait_for_load_state("networkidle")
    assert "/auth/login" not in page.url, "login failed - check ELVIN_MENUS_E2E_USER / _PASS"


def api(page: Any, method: str, url: str, body: Any = None) -> Any:
    """A JSON call with the page's session cookie and CSRF token (through Playwright's request API, so a retried
    call - SQLite of a throwaway instance can be busy for a moment - never shows up in the page console)."""
    token, header = page.evaluate("""() => [document.querySelector('meta[name="csrf-token"]')?.content || '',
        document.querySelector('meta[name="csrf-header"]')?.content || 'X-CSRF-Token']""")
    for attempt in range(6):
        headers = {"Accept": "application/json", header: token, "X-Idempotency-Key": uuid.uuid4().hex, "Origin": BASE}
        res = page.request.fetch(f"{BASE}{url}", method=method, headers=headers, data=body)
        if res.status < 500 or attempt == 5:
            break
        time.sleep(0.5 * (attempt + 1))
    assert res.ok, f"{method} {url}: {res.status} {res.text()[:300]}"
    return res.json()


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture(scope="module")
def desktop(browser: Any) -> Iterator[Any]:
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    ctx.add_init_script(CSP_PROBE)
    page = ctx.new_page()
    _login(page)
    yield page
    ctx.close()


@pytest.fixture
def watch(desktop: Any) -> Iterator[Watch]:
    w = Watch(desktop)
    yield w
    w.check()


def menu_items(page: Any, menu: str = "#context-menu") -> list[str]:
    page.wait_for_selector(menu, state="visible", timeout=5000)
    return [t.split("\n")[0].strip() for t in page.locator(f"{menu} [role^=menuitem]").all_inner_texts()]


def open_new_submenu(page: Any) -> list[str]:
    page.locator("#context-menu [role=menuitem][aria-haspopup=menu]", has_text="New").first.click()
    return menu_items(page, "#context-submenu")


def right_click_empty(page: Any) -> None:
    """Right-click a spot of the file area that is not a file (the list may be long after earlier runs)."""
    box = page.locator("#list-scroller").bounding_box()
    for fx, fy in ((0.98, 0.98), (0.02, 0.98), (0.5, 0.98), (0.98, 0.5), (0.02, 0.02)):
        x, y = box["x"] + box["width"] * fx, box["y"] + box["height"] * fy
        free = page.evaluate("""([x, y]) => { const n = document.elementFromPoint(x, y);
            return !!n && !n.closest('[data-id], [data-key], button, a'); }""", [x, y])
        if free:
            page.mouse.click(x, y, button="right")
            return
    page.locator("#view-head").click(button="right", position={"x": 4, "y": 4})


def goto(page: Any, path: str) -> None:
    page.goto(f"{BASE}{path}", wait_until="networkidle")
    time.sleep(0.3)


def close_menu(page: Any) -> None:
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")


# ------------------------------------------------------------------------------------------------ Files page
def test_documents_offer_documents_and_text_but_no_spreadsheet(desktop, watch):
    goto(desktop, "/files?folder=documents")
    right_click_empty(desktop)
    top = menu_items(desktop)
    assert top[0] == "New" and "New folder…" in top and "Upload files…" in top and "Select all" in top
    assert any(t.startswith("Paste") for t in top) and "Refresh" in top and "Sort by" in top
    sub = open_new_submenu(desktop)
    assert "New document" in sub and "New text file" in sub
    assert "New spreadsheet" not in sub and "New presentation" not in sub and "Generate music…" not in sub
    close_menu(desktop)


def test_music_offers_generate_music_with_the_reason_when_off(desktop, watch):
    goto(desktop, "/files?folder=music")
    right_click_empty(desktop)
    sub = open_new_submenu(desktop)
    assert sub == ["Generate music…"]
    item = desktop.locator("#context-submenu [role=menuitem]", has_text="Generate music")
    if item.get_attribute("aria-disabled") == "true":  # ACE-Step switched off / not installed: the reason is shown
        assert "ACE" in (item.get_attribute("title") or "") or "music generation" in (item.get_attribute("title") or "")
        assert item.inner_text().count("\n") >= 1
    close_menu(desktop)


def test_root_offers_everything(desktop, watch):
    goto(desktop, "/files")
    right_click_empty(desktop)
    sub = open_new_submenu(desktop)
    for label in ("New document", "New spreadsheet", "New presentation", "New text file", "New code file",
                  "Generate image…", "Upload pictures…", "Generate music…"):
        assert label in sub, (label, sub)
    close_menu(desktop)


def test_file_menu_and_keyboard(desktop, watch):
    name = f"menu-check-{uuid.uuid4().hex[:6]}.md"
    f = api(desktop, "POST", "/api/files/new", {"name": name, "content": "# Menu check", "folder": "documents"})
    goto(desktop, "/files?folder=documents")
    card = desktop.locator(f"#file-list [data-id='{f['id']}']")
    card.click(button="right")
    items = menu_items(desktop)
    for label in ("Open", "Download", "Cut", "Copy", "Rename…", "Move to…", "Duplicate", "Copy link",
                  "Versions / history", "Ask Elvin about this file…", "Delete"):
        assert label in items, (label, items)
    close_menu(desktop)
    card.focus()
    desktop.keyboard.press("Shift+F10")
    desktop.wait_for_selector("#context-menu", state="visible")
    first = desktop.evaluate("document.activeElement.textContent")
    assert "Open" in first
    desktop.keyboard.press("ArrowDown")
    assert desktop.evaluate("document.activeElement.textContent") != first
    desktop.keyboard.press("Escape")
    assert desktop.locator("#context-menu").count() == 0
    assert desktop.evaluate(f"document.activeElement?.dataset?.id === '{f['id']}'")
    api(desktop, "DELETE", f"/api/files/{f['id']}")


def test_recycle_bin_offers_restore(desktop, watch):
    f = api(desktop, "POST", "/api/files/new", {"name": f"bin-{uuid.uuid4().hex[:6]}.txt", "content": "x"})
    api(desktop, "DELETE", f"/api/files/{f['id']}")
    goto(desktop, "/files?view=recycle")
    desktop.locator(f"#file-list [data-key='{f['id']}']").click(button="right")
    items = menu_items(desktop)
    assert items[0] == "Restore" and "Delete permanently…" in items
    assert "Rename…" not in items and "Duplicate" not in items
    close_menu(desktop)
    right_click_empty(desktop)
    assert "Empty recycle bin…" in menu_items(desktop)
    close_menu(desktop)


def test_folder_chip_menu(desktop, watch):
    name = f"chip-{uuid.uuid4().hex[:6]}"
    api(desktop, "POST", "/api/files/folders", {"parent": "documents", "name": name})
    goto(desktop, "/files?folder=documents")
    desktop.locator(f"#view-head [data-folder='documents/{name}']").click(button="right")
    items = menu_items(desktop)
    for label in ("Open", "New", "New folder…", "Upload files here…", "Rename…", "Delete folder…"):
        assert label in items, (label, items)
    close_menu(desktop)
    desktop.locator("#tree [data-folder='documents']").click(button="right")
    tree = desktop.locator("#context-menu [role=menuitem]", has_text="Delete folder")
    assert tree.get_attribute("aria-disabled") == "true" and "Top-level" in (tree.get_attribute("title") or "")
    close_menu(desktop)
    api(desktop, "POST", "/api/files/folders/delete", {"folder": f"documents/{name}"})


# ------------------------------------------------------------------------------------------------ phone
def test_long_press_opens_the_menu_on_a_phone(browser):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                              device_scale_factor=2)
    ctx.add_init_script(CSP_PROBE)
    page = ctx.new_page()
    w = Watch(page)
    try:
        _login(page)
        f = api(page, "POST", "/api/files/new",
                {"name": f"touch-{uuid.uuid4().hex[:6]}.md", "content": "touch", "folder": "documents"})
        goto(page, "/files?folder=documents")
        box = page.locator(f"#file-list [data-id='{f['id']}']").bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        cdp = ctx.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        time.sleep(0.9)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        items = menu_items(page)
        assert "Download" in items and "Delete" in items
        assert page.locator("#context-menu").get_attribute("data-touch") == "1"
        panel = page.locator("#preview-panel").get_attribute("class") or ""
        assert "hidden" in panel, "the tap that ended the long press opened the file"
        menu = page.locator("#context-menu").bounding_box()
        assert menu["x"] >= 0 and menu["x"] + menu["width"] <= 390
        page.locator("#context-menu [role=menuitem]", has_text="Copy link").tap()
        api(page, "DELETE", f"/api/files/{f['id']}")
        w.check()
    finally:
        ctx.close()


# ------------------------------------------------------------------------------------------------ other pages
def _seed(page: Any) -> None:
    tag = uuid.uuid4().hex[:6]
    api(page, "POST", "/api/memories", {"kind": "preference", "content": f"I like menus {tag}"})
    api(page, "POST", "/api/notes", {"title": f"Menu note {tag}", "body": "body"})
    api(page, "POST", "/api/todos", {"title": f"Menu to-do {tag}"})
    api(page, "POST", "/api/reminders", {"text": f"Menu reminder {tag}", "when": "tomorrow at 9am"})
    api(page, "POST", "/api/contacts", {"name": f"Menu Contact {tag}", "email": f"m{tag}@example.com"})
    api(page, "POST", "/api/projects", {"name": f"Menu project {tag}"})
    api(page, "POST", "/api/office/files", {"kind": "doc", "title": f"Menu doc {tag}"})


PAGES = [
    ("/notes", "#notes-list [data-key]", "Pinned"),
    ("/todos", "#todos-list [data-key]", "Done"),
    ("/reminders", "#reminders-list [data-key]", "Snooze…"),
    ("/contacts", "#contacts-list [data-key]", "Favourite"),
    ("/projects", "#projects [data-key]", "New chat in this project"),
    ("/code", "#projects [data-key]", "Run a command…"),
    ("/office", "#hub-list [data-key]", "Duplicate"),
    ("/memory", "#category-grid .divide-y > div", "Pinned"),
]


def test_other_pages_have_their_menus(desktop, watch):
    _seed(desktop)
    for path, selector, expected in PAGES:
        goto(desktop, path)
        desktop.wait_for_selector(selector, timeout=8000)
        desktop.locator(selector).first.click(button="right")
        items = menu_items(desktop)
        assert expected in items, (path, items)
        assert items[-1].startswith(("Delete", "Move to recycle bin")), (path, items)
        close_menu(desktop)
    goto(desktop, "/office")
    box = desktop.locator(".hub-hero").bounding_box()
    desktop.mouse.click(box["x"] + 8, box["y"] + box["height"] - 8, button="right")
    assert menu_items(desktop)[:3] == ["New document", "New spreadsheet", "New presentation"]
    close_menu(desktop)


def test_media_and_skills_and_knowledge_menus(desktop, watch):
    media = next((h for h in ("/media", "/library") if desktop.request.get(f"{BASE}{h}").ok), "/media")
    goto(desktop, media)
    box = desktop.locator("#media-grid").bounding_box()
    desktop.mouse.click(box["x"] + box["width"] - 8, box["y"] + max(8, box["height"] - 8), button="right")
    items = menu_items(desktop)
    assert items[:2] == ["Generate image…", "Generate music…"] and "Upload media…" in items
    close_menu(desktop)
    goto(desktop, "/skills")
    if desktop.locator("#skills-list [data-key]").count():
        desktop.locator("#skills-list [data-key]").first.click(button="right")
        items = menu_items(desktop)
        assert "Info" in items and "Loaded" in items and "Verify" in items
        close_menu(desktop)
    goto(desktop, "/knowledge")
    if desktop.locator("#k-list [data-key]").count():
        desktop.locator("#k-list [data-key]").first.click(button="right")
        items = menu_items(desktop)
        assert "Edit…" in items and "Delete…" in items
        close_menu(desktop)
    goto(desktop, "/insights")  # feed items need the internet: at least the page and its menus load cleanly
    if desktop.locator("[data-list] [data-key]").count():
        desktop.locator("[data-list] [data-key]").first.click(button="right")
        assert "Ask Elvin about it…" in menu_items(desktop)
        close_menu(desktop)
