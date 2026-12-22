"""The failure playbook on the Memory page in a real browser (headless Chromium, no server): the real section of the
template and the real playbook.js, with canned API answers. Skipped when Chromium is not installed."""
# ruff: noqa: F811 - pytest fixture imported from tests/test_island_panel_browser.py

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tests.test_island_panel_browser import ORIGIN, STATIC, browser  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SECTION = re.search(r'<section [^>]*id="playbook".*?</section>',
                    (ROOT / "app" / "templates" / "memory" / "index.html").read_text(encoding="utf-8"), re.S).group(0)
PAGE = f"""<!doctype html><html lang="en" class="dark" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><meta name="csrf-token" content="t">
<link rel="stylesheet" href="/static/css/tailwind.css"></head><body class="bg-surface-0 text-ink">
<div class="max-w-7xl mx-auto p-4 sm:p-6 space-y-6">{SECTION}</div><div id="toasts" class="toasts"></div>
<div id="dialog-root"></div><script type="module" src="/static/js/pages/playbook.js"></script></body></html>"""


def rule(rid: int, **extra: Any) -> dict[str, Any]:
    return {"id": rid, "origin": "builtin", "tool": "web.fetch", "signature": "http403", "enabled": True,
            "cause": "The site refuses a plain download; it answers a real browser.",
            "instruction": "Open the same address in the built-in browser (browser.open), then read the page.",
            "status": "active", "confidence": 0.8, "uses": 4, "tries": 4, "successes": 3, "success_rate": 75,
            "evidence": {"tries": 0, "successes": 0}, "last_used_at": None, "created_at": None, **extra}


RULES = [rule(1), rule(2, origin="user", status="demoted", uses=0, tries=0, successes=0, success_rate=None,
                       tool="device.run_recipe,device.operate", evidence={"tries": 3, "successes": 3},
                       signature="could not find <value> on the screen because " + "averylongwordwithoutanybreak" * 4)]


def open_page(browser, *, width: int, status: int = 200) -> tuple[Any, list[tuple[str, str, Any]], list[str]]:
    calls: list[tuple[str, str, Any]] = []
    problems: list[str] = []

    def route(r) -> None:
        path = urlparse(r.request.url).path
        if path == "/":
            return r.fulfill(content_type="text/html", body=PAGE)
        if path.startswith("/static/"):
            file = STATIC / path.removeprefix("/static/")
            kind = {"js": "text/javascript", "css": "text/css"}.get(file.suffix.lstrip("."), "application/octet-stream")
            return r.fulfill(content_type=kind, body=file.read_bytes()) if file.is_file() else r.fulfill(status=404)
        calls.append((r.request.method, path, json.loads(r.request.post_data) if r.request.post_data else None))
        if status != 200:
            return r.fulfill(status=status, content_type="application/json", body='{"detail": "Not Found"}')
        body = {**RULES[0], "enabled": False} if r.request.method == "PATCH" else {
            "items": RULES, "next_offset": None, "stats": {"days": 30, "failures": 9, "fixed": 7, "learned_rules": 1}}
        return r.fulfill(content_type="application/json", body=json.dumps(body))

    page = browser.new_page(viewport={"width": width, "height": 800})
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.route("**/*", route)
    page.goto(ORIGIN + "/")
    return page, calls, problems


def test_the_rules_are_readable_at_every_width_and_can_be_switched_off(browser):
    for width in (320, 768, 1280):
        page, calls, problems = open_page(browser, width=width)
        page.wait_for_selector("#playbook-list input[type=checkbox]")
        text = page.inner_text("#playbook")
        for shown in ("http403", "Open the same address in the built-in browser", "used 4 times",
                      "worked 3 of 4 times (75%)", "the fix worked 3 of 3 times before", "paused: it stopped working",
                      "learned here", "9 failed steps in 30 days, 7 fixed"):
            assert shown in text, (width, shown)
        assert page.evaluate("document.documentElement.scrollWidth") <= width, f"scrolls sideways at {width}px"
        if shots := os.environ.get("PLAYBOOK_SHOTS"):
            page.screenshot(path=str(Path(shots) / f"playbook-{width}.png"), full_page=True)
        page.locator("#playbook-list input[type=checkbox]").first.uncheck()
        page.wait_for_function("document.body.innerText.includes('no longer follows')")
        assert ("PATCH", "/api/playbook/rules/1", {"enabled": False}) in calls and problems == []
        page.close()


def test_without_the_api_the_section_stays_hidden(browser):
    page, calls, problems = open_page(browser, width=768, status=404)
    page.wait_for_timeout(400)
    assert calls and not page.is_visible("#playbook") and problems == []
    page.close()
