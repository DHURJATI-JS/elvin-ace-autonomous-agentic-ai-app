"""Paging everywhere: every list endpoint honours offset / limit with a cap and returns ``next_offset``, nothing returns
an unbounded list, and - in a real browser (headless Chromium, every request answered by the test client) - the
notifications panel and long lists reach every item, a click on a notification opens its page and marks it read."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import api_headers, run_db

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://testserver"
JSON = {"accept": "application/json"}
KINDS = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".woff2": "font/woff2"}
#: The largest page a client can ask for (the vault loads its ciphertext in big pages: it is searched in the browser).
MAX_PAGE = {"/api/vault/items": 500, "/api/terminal": 300, "/api/browser/bookmarks": 200, "/api/browser/history": 200,
            "/api/browser/element-rules": 200, "/api/browser/downloads": 200}
#: GET endpoints that answer ``items`` without paging, and what keeps the list short.
BOUNDED = {
    "/api/ai-models/presets": "a fixed list in code",
    "/api/browser/extensions": "paired devices, at most MAX_DEVICES",
    "/api/browser/site-hints": "the built-in hints plus learned sites, capped in the service",
    "/api/code/recent-projects": "the ten most recent ones (?limit)",
    "/api/devices/pairings": "open pairing codes: they expire after ten minutes",
    "/api/files/search": "the best matches of a search (?limit)",
    "/api/market/local": "one index and one currency",
    "/api/market/watchlist": "capped when a symbol is added",
    "/api/skills/tools": "a fixed list in code",
    "/api/skills/untrusted": "files in one folder that wait for a decision",
    "/api/terminal/commands": "a fixed list in code",
}


# ------------------------------------------------------------------------------------------------ the API
def get_routes(app) -> dict[str, set[str]]:
    """Every GET /api route without path parameters -> its query parameters."""
    spec = app.openapi()["paths"]
    return {path: {p["name"] for p in ops["get"].get("parameters", []) if p["in"] == "query"}
            for path, ops in spec.items() if "get" in ops and path.startswith("/api/") and "{" not in path}


def test_every_list_endpoint_pages_with_a_cap(app, auth_client):
    paged = {path for path, query in get_routes(app).items() if {"offset", "limit"} <= query}
    assert len(paged) > 35 and {"/api/notifications", "/api/chats", "/api/files", "/api/jobs"} <= paged
    problems = []
    for path in sorted(paged):
        r = auth_client.get(f"{path}?offset=0&limit=100000", headers=JSON)
        if r.status_code in (400, 401, 409, 422):  # needs a search text, an API key or a connected account first
            continue
        body = r.json() if r.status_code == 200 else {}
        if "next_offset" not in body or "items" not in body:
            problems.append(f"{path}: {r.status_code}, no items / next_offset")
        elif not body["limit"] <= MAX_PAGE.get(path, 100) or len(body["items"]) > body["limit"]:
            problems.append(f"{path}: a page of {body['limit']} ({len(body['items'])} items)")
        elif len(auth_client.get(f"{path}?offset=0&limit=1", headers=JSON).json()["items"]) > 1:
            problems.append(f"{path}: ignores limit")
    assert not problems, "\n".join(problems)


def test_no_endpoint_returns_an_unbounded_list(app, auth_client):
    found = {}
    for path, query in get_routes(app).items():
        if {"offset", "limit"} <= query or any(word in path for word in ("probe", "stream", "download", "/ext/")):
            continue
        r = auth_client.get(path, headers=JSON)
        if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
            body = r.json()
            if isinstance(body, dict) and isinstance(body.get("items"), list) and "before" not in query:
                found[path] = len(body["items"])
    unknown = set(found) - set(BOUNDED)
    assert not unknown, f"page these lists (app.core.guards.page) or say in BOUNDED what keeps them short: {unknown}"


def _rows(client, make, count: int) -> None:
    async def save(db):
        for i in range(count):
            db.add(make(i))
        await db.commit()

    run_db(client, save)


def test_paging_reaches_every_item_once(auth_client):
    from app.models.productivity import Note

    _rows(auth_client, lambda i: Note(title=f"paging note {i}", body="x"), 47)
    seen, offset = [], 0
    while offset is not None:
        page = auth_client.get(f"/api/notes?offset={offset}&limit=20", headers=JSON).json()
        assert len(page["items"]) <= 20
        seen += [n["id"] for n in page["items"]]
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) >= 47


# ------------------------------------------------------------------------------------------------ notifications: API
_batches = iter(range(1, 10_000))


def _notifications(client, read: int, unread: int, **extra) -> None:
    """Every batch is newer than the ones before."""
    from app.models.productivity import Notification

    now = datetime.now(UTC) - timedelta(hours=100) + timedelta(hours=next(_batches))

    def make(i):
        is_read = i < read
        return Notification(title=f"{'old' if is_read else 'new'} {i}", body="Open it. " * 3, read=is_read,
                            kind=extra.get("kind", "files"), link=extra.get("link", "/files"),
                            created_at=now - timedelta(minutes=200 - i))

    _rows(client, make, read + unread)


def test_notifications_unread_first_and_always_with_a_page(auth_client):
    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))
    _notifications(auth_client, 3, 4)
    _notifications(auth_client, 0, 1, kind="price", link=None)  # stored before notifications had links
    _notifications(auth_client, 0, 1, kind="mail", link="javascript:alert(1)")
    page = auth_client.get("/api/notifications?limit=100", headers=JSON).json()
    states = [n["read"] for n in page["items"]]
    assert states == sorted(states) and states.count(False) == page["unread"] == 6  # the unread ones come first
    assert [n["link"] for n in page["items"][:2]] == ["/mail", "/products"]  # the page of their kind
    only = auth_client.get("/api/notifications?unread=true&limit=4", headers=JSON).json()
    assert len(only["items"]) == 4 and only["next_offset"] == 4 and not any(n["read"] for n in only["items"])


def test_the_same_unread_message_counts_up_in_one_row(auth_client):
    """Twenty sign-ins of one browser are one line in the bell. Read ones, other texts and old ones stay apart."""
    from app.models.productivity import Notification
    from app.services.notifications import notify

    async def say(db, title="Same thing", body="It happened.", **kw):
        kw.setdefault("link", "/system")
        out = await notify(title, body, kind="system", db=db, **kw)
        await db.commit()
        return out

    def rows():
        items = auth_client.get("/api/notifications?unread=true&limit=100", headers=JSON).json()["items"]
        return [(n["title"], n["body"]) for n in items]

    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))
    first = run_db(auth_client, say)
    run_db(auth_client, lambda db: say(db, body="Something else."))
    assert run_db(auth_client, say) == run_db(auth_client, say) == first
    assert rows() == [("Same thing", "It happened.\n(3 times)"), ("Same thing", "Something else.")]  # moved to the top
    run_db(auth_client, lambda db: say(db, level="warn"))
    run_db(auth_client, lambda db: say(db, link="/system?x=1"))
    assert len(rows()) == 4
    auth_client.post("/api/notifications/read", json={"ids": [first]}, headers=api_headers(auth_client))
    assert run_db(auth_client, say) != first and ("Same thing", "It happened.") in rows()

    async def age(db):
        from sqlalchemy import update

        await db.execute(update(Notification).values(created_at=datetime.now(UTC) - timedelta(days=2)))
        await db.commit()

    run_db(auth_client, age)
    before = len(rows())
    run_db(auth_client, say)
    assert len(rows()) == before + 1 and rows()[0] == ("Same thing", "It happened.")  # too old to count up: a new row
    for _ in range(2):  # no text: only the number
        run_db(auth_client, lambda db: say(db, title="No text", body=""))
    assert ("No text", "(2 times)") in rows()
    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))


def test_links_are_pages_of_the_app_or_web_addresses():
    from app.services.notifications import DEFAULT_LINK, KIND_LINKS, link_for

    for link in ("/mail?id=7", "/mail#social", "/scheduled?task=3", "https://github.com/octocat/demo", "/"):
        assert link_for("general", link) == link
    for bad in ("//evil.example", "/\\evil.example", "javascript:alert(1)", "data:text/html,x", "", None, "/a b"):
        assert link_for("skills", bad) == "/skills" and link_for("no such kind", bad) == DEFAULT_LINK
    assert all(link.startswith("/") for link in KIND_LINKS.values())


def test_every_notification_in_the_code_says_where_it_leads():
    """notify(...) is always called with a link, or with a kind that has a page of its own."""
    import ast

    from app.services.notifications import KIND_LINKS

    missing = []
    for file in (ROOT / "app").rglob("*.py"):
        text = file.read_text(encoding="utf-8")
        if "notify(" not in text or file.name == "notifications.py":
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "notify":
                args = {k.arg: k.value for k in node.keywords}
                kind = getattr(args.get("kind"), "value", None)
                if "link" not in args and "kind" in args and kind not in KIND_LINKS:
                    missing.append(f"{file.name}:{node.lineno} (kind {kind})")
    assert not missing, missing


# ------------------------------------------------------------------------------------------------ in the browser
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


async def _no_pending_approvals(db) -> None:
    """Approvals other test files left behind would open their dialogs on top of the page."""
    from sqlalchemy import update

    from app.models.approvals import Approval

    await db.execute(update(Approval).where(Approval.status == "pending").values(status="expired"))
    await db.commit()


def open_page(chromium, client, path, size=(1280, 800), motion="reduce", approvals=False):
    """(page, script errors) showing ``path``; pages and API come from the test client, static files from app/static.
    ``approvals``: keep the requests that wait for a decision."""
    if not approvals:
        run_db(client, _no_pending_approvals)
    headers = api_headers(client)

    def handle(route):
        request = route.request
        if not request.url.startswith(ORIGIN):
            return route.abort()
        rest = request.url[len(ORIGIN):]
        name = rest.split("?", 1)[0]
        if name.startswith("/static/"):
            file = STATIC / name[len("/static/"):]
            if not file.is_file():
                return route.fulfill(status=404, body="")
            return route.fulfill(status=200, body=file.read_bytes(),
                                 content_type=KINDS.get(file.suffix, "application/octet-stream"))
        if request.resource_type == "document":
            html = client.get(rest, headers={"accept": "text/html"})
            return route.fulfill(status=html.status_code, body=html.text, content_type="text/html")
        if name.startswith("/api/"):
            extra = {"Content-Type": "application/json"} if request.post_data else {}
            res = client.request(request.method, rest, content=request.post_data or None, headers={**headers, **extra})
            return route.fulfill(status=res.status_code, body=res.content, content_type="application/json")
        return route.fulfill(status=404, body="")

    page = chromium.new_context(viewport={"width": size[0], "height": size[1]}, reduced_motion=motion).new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", handle)
    page.goto(f"{ORIGIN}{path}")
    return page, errors


def scroll_to_the_end(page, box: str, row: str, total: int) -> list[str]:
    """Scroll ``box`` like a user until ``total`` rows are there; returns the rows' keys."""
    end = time.monotonic() + 45  # a busy machine answers slowly
    while time.monotonic() < end and page.locator(row).count() < total:
        page.evaluate("(s) => { const b = document.querySelector(s); b.scrollTop = b.scrollHeight; }", box)
        page.wait_for_timeout(150)
    return page.locator(row).evaluate_all("(rows) => rows.map((r) => r.dataset.key)")


NOTE = "#notif-list [data-notification]"


@pytest.mark.parametrize("size", [(1280, 800), (375, 667), (740, 360)])
def test_the_notification_panel_pages_and_stays_on_the_screen(chromium, auth_client, size):
    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))
    _notifications(auth_client, 30, 25)
    total = len(auth_client.get("/api/notifications?limit=100", headers=JSON).json()["items"])
    page, errors = open_page(chromium, auth_client, "/reminders", size)
    page.wait_for_function("document.querySelector('#notif-count').textContent === '25'")
    page.click("#notif-button")
    page.wait_for_selector(NOTE)
    assert page.locator(NOTE).count() == 20
    page.wait_for_timeout(300)  # the opening animation
    box = page.locator("#notif-panel").bounding_box()
    assert box["x"] >= 0 and box["y"] >= 0
    assert box["x"] + box["width"] <= size[0] and box["y"] + box["height"] <= size[1]
    keys = scroll_to_the_end(page, "#notif-list", NOTE, total)
    assert len(keys) == len(set(keys)) == total
    unread = page.locator(NOTE).evaluate_all("(rows) => rows.map((r) => r.ariaLabel.startsWith('Unread'))")
    assert unread == sorted(unread, reverse=True) and sum(unread) == 25  # unread first
    page.click("[data-action=notif-filter][data-filter=unread]")
    page.wait_for_function(f"document.querySelectorAll('{NOTE}').length === 20")
    assert page.get_attribute("[data-filter=unread]", "aria-pressed") == "true"
    assert len(scroll_to_the_end(page, "#notif-list", NOTE, 25)) == 25
    page.click("[data-action=notif-read-all]")
    page.wait_for_selector("#notif-list :text('Nothing unread')")
    assert page.locator("#notif-count").is_hidden() and not errors


def test_a_click_opens_the_page_and_marks_it_read(chromium, auth_client):
    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))
    _notifications(auth_client, 0, 1, link="/todos?from=bell")
    _notifications(auth_client, 0, 1, kind="price", link=None)
    page, errors = open_page(chromium, auth_client, "/reminders")
    page.click("#notif-button")
    page.locator(NOTE).nth(1).click()
    page.wait_for_url(f"{ORIGIN}/todos?from=bell")
    assert auth_client.get("/api/notifications?unread=true", headers=JSON).json()["unread"] == 1
    page.wait_for_function("document.querySelector('#notif-count').textContent === '1'")
    page.click("#notif-button")
    page.locator(NOTE).first.click()  # no link of its own: the page of its kind
    page.wait_for_url(f"{ORIGIN}/products")
    assert auth_client.get("/api/notifications?limit=1", headers=JSON).json()["unread"] == 0 and not errors


def test_long_lists_reach_the_last_item(chromium, auth_client):
    from app.models.productivity import Contact, Note

    _rows(auth_client, lambda i: Note(title=f"long list {i}", body="x"), 65)
    _rows(auth_client, lambda i: Contact(name=f"Person {i:02d} Example"), 65)
    for path, box, row in (("/notes", "#notes-list", "#notes-list [data-key]"),
                           ("/contacts", "#main", "#contacts-list [data-key]")):
        page, errors = open_page(chromium, auth_client, path, (375, 667))
        page.wait_for_selector(row)
        keys = scroll_to_the_end(page, box, row, 65)
        assert len(keys) == len(set(keys)) >= 65 and not errors, path


def test_a_live_update_keeps_every_loaded_row(chromium, auth_client):
    from app.models.productivity import Todo

    _rows(auth_client, lambda i: Todo(title=f"live row {i}"), 90)
    page, errors = open_page(chromium, auth_client, "/todos")
    row = "#todos-list [data-key]"
    page.wait_for_selector(row)
    before = len(scroll_to_the_end(page, "#main", row, 80))
    seen = page.evaluate("""async () => {
      const list = document.querySelector('#todos-list'); let placeholders = 0;
      const look = new MutationObserver(() => { placeholders += list.querySelectorAll('.skeleton').length; });
      look.observe(list, { childList: true, subtree: true });
      const { emitLocal } = await import('/static/js/core/realtime.js');
      emitLocal('sync', { entity: 'todo', action: 'update', id: 1, data: null });
      await new Promise((done) => setTimeout(done, 1500));
      return placeholders;
    }""")
    assert seen == 0 and page.locator(row).count() >= before and not errors  # no flash, no jump back to page one
