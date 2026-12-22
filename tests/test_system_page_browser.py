"""Real-browser check of "Ask about this PC" and the self-healing list on the System page (headless Chromium).

The page is the real one, rendered by the app; every request of the browser is answered by ``page.route``: the static
files from app/static, the system assistant with canned answers. Skipped when Chromium is not installed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://elvin.test"
KINDS = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".woff2": "font/woff2",
         ".png": "image/png", ".json": "application/json"}
ANSWER = ["The PC is not busy right now: the processor is at 12% and 40% of memory is in use.", "",
          "  Load            CPU 12% of 16 threads · memory 40% (12.8 GB of 32.0 GB)",
          "  Most CPU        Google Chrome (9 processes) 4%"]
HEALING = {"enabled": True, "every_s": 30, "last_look": None, "watching": ["AI gateway", "Redis"], "incidents": [
    {"key": "redis", "name": "Redis (job queue)", "state": "retrying", "reason": "nothing is running at its address",
     "hint": "its Docker container looks stopped", "since": time.time() - 40, "attempts": 2, "max_attempts": 5,
     "done": []},
    {"key": "device:7", "name": "Old laptop", "state": "offline", "reason": "it is switched off or asleep", "hint": "",
     "since": time.time() - 600, "attempts": 5, "max_attempts": 5, "done": []}],
    "history": [{"t": time.time() - 20, "key": "redis", "level": "warn", "message": "Redis (job queue) does not work"}]}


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


def open_system_page(browser: Any, html: str, questions: list[str], problems: list[str], **page_options: Any) -> Any:
    def route(r: Any) -> Any:
        path = urlparse(r.request.url).path
        if path == "/system":
            return r.fulfill(status=200, body=html, headers={"content-type": "text/html; charset=utf-8"})
        if path.startswith("/static/"):
            f = STATIC / path[len("/static/"):]
            if not f.is_file():
                return r.fulfill(status=404, body="")
            return r.fulfill(status=200, body=f.read_bytes(),
                             headers={"content-type": KINDS.get(f.suffix, "application/octet-stream")})
        if path == "/api/system/ask":
            questions.append(json.loads(r.request.post_data or "{}")["question"])
            body: dict[str, Any] = {"ok": True, "known": True, "topics": ["busy"], "summary": "", "lines": ANSWER}
        elif path == "/api/system/self-heal":
            body = HEALING
        else:
            body = {"items": [], "next_offset": None, "unread": 0, "ok": True}
        return r.fulfill(status=200, body=json.dumps(body), headers={"content-type": "application/json"})

    page = browser.new_page(**page_options)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.route(f"{ORIGIN}/**", route)
    page.goto(f"{ORIGIN}/system")
    page.wait_for_selector("#heal-list li", timeout=10_000)
    return page


def test_ask_about_this_pc(browser, auth_client):
    html = auth_client.get("/system", headers={"accept": "text/html"}).text
    questions: list[str] = []
    problems: list[str] = []
    page = open_system_page(browser, html, questions, problems, viewport={"width": 1280, "height": 900})
    assert "repairing 1" in page.locator("#heal-badge").inner_text()
    healing = page.locator("#heal-list").inner_text()
    assert "attempt 2 of 5" in healing and "nothing is running at its address" in healing
    assert "needs you" not in healing and "offline" in healing  # the sleeping laptop is no repair ("repairing 1")
    page.locator('#ask-chips [data-ask="why is it busy?"]').click()
    page.wait_for_function("document.querySelector('#ask-output').textContent.includes('Google Chrome')", timeout=5000)
    page.locator("#ask-input").fill("who is using the gpu?")
    page.locator("#ask-input").press("Enter")
    page.wait_for_function("!document.querySelector('#ask-form button').disabled", timeout=5000)
    assert questions == ["why is it busy?", "who is using the gpu?"]
    assert not [p for p in problems if "system.js" in p or "askSystem" in p or "heal" in p], problems
    page.close()


def test_the_card_fits_a_phone(browser, auth_client):
    html = auth_client.get("/system", headers={"accept": "text/html"}).text
    page = open_system_page(browser, html, [], [], viewport={"width": 390, "height": 800})
    page.locator('#ask-chips [data-ask="why is it busy?"]').click()
    page.wait_for_function("document.querySelector('#ask-output').textContent.includes('Google Chrome')", timeout=5000)
    card = page.locator("section[aria-labelledby='ask-title']").bounding_box()
    assert card is not None and card["x"] >= 0 and card["x"] + card["width"] <= 390  # long rows scroll inside the card
    sentence = page.locator("#ask-output p")
    assert sentence.inner_text() == ANSWER[0] and sentence.evaluate("e => e.scrollWidth <= e.clientWidth")  # it wraps
    page.close()
