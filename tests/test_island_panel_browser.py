"""Real-browser check of the activity pill's full view (headless Chromium through Playwright), no server needed.

The page is a small harness with the app's top bar; every request is answered by ``page.route``: the static files
from app/static, the job APIs with canned answers. The REAL core/shell.js runs (initShell), and the realtime events
are injected with realtime.emitLocal - so this covers the wiring end to end: the pill is a button that opens the
panel (click / Enter), history and live lines are merged, Tab stays inside, Stop asks first and then calls the
cancel API, a finished job stays until dismissed, Esc closes and gives the focus back to the pill. Skipped when
Chromium is not installed.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://elvin.test"
NOW = time.time()

PAGE = """<!doctype html><html lang="en" class="dark" data-theme="dark"><head><meta charset="utf-8">
<meta name="csrf-token" content="t"><link rel="stylesheet" href="/static/css/tailwind.css"></head>
<body class="h-dvh overflow-hidden bg-surface-0 text-ink" data-user="1"><div id="app" class="relative flex h-dvh">
<div class="flex-1 flex flex-col min-w-0"><header class="topbar"><div id="topbar-main" class="min-w-0 flex-1 flex
items-center gap-3"><h1 class="truncate">Chat</h1></div><button id="queue-pill" class="pill">Queue</button></header>
<main id="main" class="flex-1"></main></div></div><div id="toasts" class="toasts"></div><div id="dialog-root"></div>
<script type="module" src="/harness.js"></script></body></html>"""
HARNESS = """import { initShell } from "/static/js/core/shell.js";
import { emitLocal } from "/static/js/core/realtime.js";
initShell();
window.__emit = emitLocal;"""


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def _job(job_id: str, status: str, title: str, **extra) -> dict:
    return {"id": job_id, "kind": "media.image", "lane": "interactive", "title": title, "status": status,
            "progress": 0.5, "attempts": 1, "chat_id": 3, "error": None, "created_at": _iso(NOW - 60),
            "started_at": _iso(NOW - 50), "finished_at": None, **extra}


def _answer(path: str, query: str) -> dict:
    if path == "/api/jobs":
        if parse_qs(query).get("status", [""])[0].startswith("running"):
            return {"items": [_job("r0", "running", "Image: a lighthouse")], "next_offset": None}
        return {"items": [], "next_offset": None}
    if path.endswith("/steps"):
        job_id = path.split("/")[3]
        lines = {"r0": ["Waiting for the GPU", "Rendering with FLUX"], "live1": ["Planning the answer"]}.get(job_id, [])
        items = [{"id": n + 1, "t": NOW - 30 + n, "level": "step", "source": "x", "message": m}
                 for n, m in enumerate(lines)]
        return {"items": items, "next_offset": None, "job": _job(job_id, "running", "", model="flux-schnell")}
    if path.endswith("/cancel"):
        return {"ok": True}
    if path == "/api/queue":
        return {"accepting": True, "inflight": 1, "limit": 4, "running": 1, "queued": 0, "workers": 4}
    return {"items": [], "unread": 0, "owner": "Gemma", "next_offset": None}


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


def test_pill_opens_the_full_view_with_live_steps(browser):
    calls: list[str] = []
    problems: list[str] = []

    def route(r):
        url = urlparse(r.request.url)
        calls.append(f"{r.request.method} {url.path}")
        if url.path == "/harness.html":
            return r.fulfill(status=200, body=PAGE, headers={"content-type": "text/html"})
        if url.path == "/harness.js":
            return r.fulfill(status=200, body=HARNESS, headers={"content-type": "text/javascript"})
        if url.path.startswith("/static/"):
            f = STATIC / url.path[len("/static/"):]
            if not f.is_file():
                return r.fulfill(status=404, body="")
            kind = "text/css" if f.suffix == ".css" else "text/javascript"
            return r.fulfill(status=200, body=f.read_bytes(), headers={"content-type": kind})
        return r.fulfill(status=200, body=json.dumps(_answer(url.path, url.query)),
                         headers={"content-type": "application/json"})

    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.route(f"{ORIGIN}/**", route)
    page.goto(f"{ORIGIN}/harness.html")
    # a job already running when the page loaded is in the pill at once; the pill is a real button
    page.wait_for_selector("button.island:not(.hidden)", timeout=8000)
    pill = page.locator("button.island")
    assert "lighthouse" in pill.inner_text()
    assert pill.get_attribute("aria-expanded") == "false" and pill.get_attribute("aria-haspopup") == "dialog"
    assert "full view" in (pill.get_attribute("title") or "")

    page.evaluate("""(now) => {
      __emit("job.start", { job_id: "live1", kind: "chat.turn", title: "Answer about the weather", chat_id: 5 });
      __emit("terminal", { t: now, level: "step", source: "chat.turn", job_id: "live1", message: "Looking it up" });
      __emit("terminal", { t: now, level: "debug", source: "chat.turn", job_id: "live1", message: "noise" });
    }""", time.time())
    assert "Looking it up" in pill.inner_text()

    pill.focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#island-panel:not([hidden])")
    assert pill.get_attribute("aria-expanded") == "true"
    assert page.get_attribute("#island-panel", "role") == "dialog"
    live = page.locator(".ip-job:has(#ip-live1-t)")
    page.wait_for_function("document.querySelectorAll('.ip-job:has(#ip-live1-t) .ip-msg').length === 2")
    assert live.locator(".ip-msg").all_inner_texts() == ["Planning the answer", "Looking it up"]
    page.wait_for_function("document.querySelectorAll('.ip-job:has(#ip-r0-t) .ip-msg').length === 2")
    assert "model flux-schnell" in page.locator(".ip-job:has(#ip-r0-t) .ip-meta").inner_text()

    for _ in range(25):  # Tab stays inside the panel
        page.keyboard.press("Tab")
        assert page.evaluate("() => !!document.activeElement.closest('#island-panel')")

    live.locator(".ip-stop").click()  # Stop asks first
    page.wait_for_selector("#dialog-root .dialog")
    assert not any(c.endswith("/cancel") for c in calls)
    page.locator("#dialog-root .dialog .btn-danger").click()
    page.wait_for_function("document.querySelector('#toasts .toast')")
    assert "POST /api/jobs/live1/cancel" in calls

    page.evaluate("""() => __emit("job.done", { job_id: "live1", kind: "chat.turn", chat_id: 5, status: "cancelled",
                                                  message: "Stopped" })""")
    page.wait_for_function("document.querySelector('.ip-job:has(#ip-live1-t)')?.dataset.status === 'cancelled'")
    titles = page.eval_on_selector_all(".ip-section-title", "ns => ns.map((n) => n.textContent)")
    assert titles == ["Running · 1", "Finished · 1"]
    live.locator("button:has-text('Dismiss')").click()
    page.wait_for_function("!document.querySelector('#ip-live1-t')")

    page.keyboard.press("Escape")
    page.wait_for_selector("#island-panel", state="hidden")
    assert pill.get_attribute("aria-expanded") == "false"
    assert page.evaluate("() => document.activeElement.classList.contains('island')")
    assert not problems, problems
    page.close()
