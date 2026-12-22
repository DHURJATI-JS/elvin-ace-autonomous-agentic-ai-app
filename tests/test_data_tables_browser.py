"""The "Tables" section of the Memory page in a real browser (headless Chromium) against the test app on a free port:
list, sorting, paging, editing in place, upload, live updates and deleting after the dialog - on a desktop and a phone
screen, without console errors or CSP violations. Skipped when Playwright's Chromium is not installed."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from tests.conftest import ADMIN_PASS, ADMIN_USER
from tests.test_skills_page_browser import CSP_PROBE, AppServer

ROWS = [[f"2026-03-{day:02d}", f"Item {day:02d}", day * 1.5] for day in range(1, 31)]
COLUMNS = [{"name": "Date", "type": "date"}, {"name": "Item", "type": "text"},
           {"name": "Amount", "type": "currency", "currency": "EUR"}]


async def _tool(tool: str, /, **args: Any) -> dict[str, Any]:
    from app.skills import tools

    return await tools.call(tool, tools.ToolContext(user_id=1), args)


async def _reset() -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.models.table_models import DataTable

    async with get_sessionmaker()() as db:
        await db.execute(delete(DataTable))
        await db.execute(delete(Approval).where(Approval.status == "pending"))  # they pop up on every page
        await db.commit()


@pytest.fixture(scope="module")
def server(app) -> Iterator[AppServer]:
    from app.services.realtime import asgi_app

    srv = AppServer(asgi_app(app))  # with Socket.IO, as in production: the page gets live events
    srv.start()
    deadline = time.time() + 90
    while not srv.server.started and time.time() < deadline:
        time.sleep(0.05)
    assert srv.server.started, "the test server did not start"
    yield srv
    srv.call(_reset())
    srv.server.should_exit = srv.server.force_exit = True  # do not wait for the page's open socket
    srv.join(20)


@pytest.fixture(autouse=True)
def stored(server) -> None:
    """Two tables, and nothing else."""
    server.call(_reset())
    assert server.call(_tool("tables.create", name="Expenses", columns=COLUMNS, rows=ROWS))["ok"]
    assert server.call(_tool("tables.create", name="Monthly budget", rows=[{"Category": "rent", "Amount": 500}]))["ok"]


@pytest.fixture(params=[1280, 390], ids=["desktop", "phone"])
def page(server, stored, request) -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"Chromium is not installed: {str(exc)[:80]}")
        page = browser.new_page(viewport={"width": request.param, "height": 860})
        page.add_init_script(CSP_PROBE)
        problems: list[str] = []
        page.on("pageerror", lambda exc: problems.append(str(exc)[:300]))
        # the browser logs the refused value (HTTP 400) itself: that one is expected
        page.on("console", lambda m: m.type == "error" and "400" not in m.text and problems.append(m.text[:300]))
        page.goto(f"{server.base}/auth/login", wait_until="domcontentloaded")
        page.fill("input[name=username]", ADMIN_USER)
        page.fill("input[name=password]", ADMIN_PASS)
        page.press("input[name=password]", "Enter")
        page.wait_for_url(lambda url: "/auth/login" not in url, wait_until="domcontentloaded")
        if "/legal" in page.url:
            page.get_by_text("I understand and accept").click()
            page.wait_for_url(lambda url: "/legal" not in url, wait_until="domcontentloaded")
        page.goto(f"{server.base}/memory#tables", wait_until="domcontentloaded")
        yield page
        assert not problems, problems
        assert page.evaluate("window.__csp") == []
        browser.close()


def shows(page: Any, selector: str, text: str) -> None:
    """Wait until the first match shows ``text`` (the page's CSP forbids Playwright's ``wait_for_function``)."""
    from playwright.sync_api import expect

    expect(page.locator(selector).first).to_have_text(text)


def test_the_tables_section(page, server):
    page.wait_for_selector("#tables-list >> text=Expenses")
    assert page.inner_text("#tables-count") == "2"
    page.click("#tables-list >> text=Expenses")
    page.wait_for_selector("#table-body tr >> nth=24")
    assert page.inner_text("#table-range") == "1–25 of 30" and "#tables-" in page.url
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "the page itself never scrolls"

    # paging, then sorting by the amount (highest first)
    page.click("#table-next")
    shows(page, "#table-range", "26–30 of 30")
    assert page.is_disabled("#table-next") and not page.is_disabled("#table-prev")
    page.click("#table-head >> text=Amount")
    page.wait_for_selector("#table-head th[aria-sort=ascending]")
    page.click("#table-head >> text=Amount")
    page.wait_for_selector("#table-head th[aria-sort=descending]")
    first = page.locator("#table-body tr").first
    assert first.locator("td").nth(2).inner_text() == "EUR 45.00"

    # editing in place: a wrong value is refused and stays in the field, a right one is saved
    first.locator("td").nth(2).locator("button").click()
    field = first.locator("input")
    assert field.input_value() == "45"
    field.fill("a lot")
    field.press("Enter")
    page.wait_for_selector("#toasts >> text=is not an amount of money")
    assert field.input_value() == "a lot"
    field.fill("99.5")
    field.press("Enter")
    shows(page, "#table-body tr td:nth-child(3)", "EUR 99.50")
    first.locator("td").nth(1).locator("button").click()
    first.locator("input").press("Escape")
    assert first.locator("td").nth(1).inner_text() == "Item 30"

    # a row added somewhere else shows up by itself
    server.call(_tool("tables.add_rows", table="Expenses", rows=[["2026-04-01", "Live row", 500]]))
    shows(page, "#table-body tr td:nth-child(2)", "Live row")

    # deleting a row and the table asks first
    page.fill("#table-filter", "live")
    shows(page, "#table-range", "1–1 of 1")
    page.click("#table-body button[title='Delete this row']")
    page.click(".dialog >> text=Cancel")
    assert page.locator("#table-body tr").count() == 1
    page.click("#table-body button[title='Delete this row']")
    page.click(".dialog >> text=Delete row")
    page.wait_for_selector("text=No row contains this text.")
    page.click("#table-delete")
    assert "30 rows" in page.inner_text(".dialog")
    page.click(".dialog >> text=Delete table")
    shows(page, "#tables-count", "1")
    assert page.is_visible("#tables-list") and not page.is_visible("#table-view")


def test_uploading_a_sheet_opens_the_new_table(page, server):
    page.wait_for_selector("#tables-list >> text=Monthly budget")
    name = f"plants_{uuid.uuid4().hex[:6]}"  # a file name that is taken gets a number
    page.set_input_files("#tables-file", {"name": f"{name}.csv", "mimeType": "text/csv",
                                          "buffer": b"Plant,Watered\nFern,2026-05-01\nCactus,2026-04-01\n"})
    shows(page, "#table-name", name.replace("_", " ").capitalize())
    shows(page, "#table-range", "1–2 of 2")
    assert f"uploaded from {name}.csv" in page.inner_text("#table-about")
    page.click("#table-add-row")
    page.fill(".dialog input >> nth=0", "Ivy")
    page.click(".dialog >> text=Add row >> nth=-1")
    shows(page, "#table-range", "1–3 of 3")
