"""Real-browser check (headless Chromium) of the API keys page and of an API key's chat: every request of the page is
answered by the test app itself, with its real Content-Security-Policy. Covers creating a key with a policy, the key
shown once, the cards and their meters, the log with filters and "Ask AI", the badge and the policy line in the chat,
the delete explanation, chat details with its slider, and phone width. Skipped when Chromium is not installed."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests import ext_api_support
from tests.conftest import drain_jobs
from tests.ext_api_support import BASE, fresh_limits  # noqa: F401 - fixtures
from tests.test_island_panel_browser import browser  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("fresh_limits")
ORIGIN = "http://testserver"
SHOTS = os.environ.get("EXT_API_SHOTS")  # a folder for screenshots (manual check of the layout)


def outside(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a helper that uses asyncio.run in a thread of its own (Playwright's loop runs in this one)."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(fn, *args, **kwargs).result()


def make_key(*args: Any, **policy: Any) -> Any:
    return outside(ext_api_support.make_key, *args, **policy)


@pytest.fixture
def page(browser, auth_client):  # noqa: F811
    """A page whose requests go to the test app (signed in as the admin)."""
    tab = browser.new_page(viewport={"width": 1280, "height": 900})
    tab.problems = []
    tab.on("pageerror", lambda e: tab.problems.append(str(e)))
    quiet = ("Failed to load resource", "socket.io", "Cross-Origin-Opener-Policy")  # (no socket here, and plain http)
    tab.on("console", lambda m: tab.problems.append(m.text) if m.type == "error"
           and not any(q in m.text for q in quiet) else None)

    def route(r):
        url = urlsplit(r.request.url)
        if url.path.startswith("/socket.io") or url.netloc != "testserver":
            return r.abort()
        headers = {k: v for k, v in r.request.headers.items() if k not in ("host", "cookie", "accept-encoding")}
        got = auth_client.request(r.request.method, url.path + (f"?{url.query}" if url.query else ""),
                                  content=r.request.post_data_buffer, headers=headers, follow_redirects=False)
        skip = ("set-cookie", "content-length", "content-encoding", "transfer-encoding")
        return r.fulfill(status=got.status_code, body=got.content,
                         headers={k: v for k, v in got.headers.items() if k.lower() not in skip})

    tab.route("**/*", route)
    yield tab
    tab.close()


def shot(page, name: str) -> None:
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)


def no_overflow(page) -> bool:
    return page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


def test_keys_page_create_policy_log_and_ask(page, auth_client, fake_llm):
    make_key("placeholder")  # (removes the keys of earlier tests)
    page.goto(f"{ORIGIN}/api-keys")
    page.wait_for_selector("#keys article")
    page.click("#new-key")
    page.fill("input[aria-label='Name of the app']", "Kitchen display")
    page.check("input[name=exec][value=read]")
    page.get_by_label("Likes", exact=True).check()
    page.fill("input[title='Empty = the default'] >> nth=0", "25")
    shot(page, "policy-form")
    page.get_by_role("button", name="Create key", exact=True).click()
    key = page.text_content(".dialog code.select-all")
    assert key.startswith("elv_") and "curl " in page.text_content(".dialog pre")
    page.get_by_role("button", name="I copied it").click()
    card = page.locator("#keys article", has_text="Kitchen display")
    card.wait_for()
    assert "Likes (read only), read-only tools" in card.text_content() and "0 / 25" in card.text_content()
    assert key not in page.content()

    auth = {"Authorization": f"Bearer {key}"}
    auth_client.post(f"{BASE}/messages", json={"text": "How long do eggs boil?"}, headers=auth)
    auth_client.get(f"{BASE}/chats/12345", headers=auth)
    page.click("#log-refresh")
    row = page.locator("#log-rows tr", has_text="eggs")
    row.wait_for()
    assert "202" in row.text_content() and "Kitchen display" in row.text_content()
    page.select_option("#f-status", "errors")
    page.fill("#f-code", "not_found")
    page.get_by_role("button", name="Search", exact=True).click()
    page.wait_for_function(
        "[...document.querySelectorAll('#log-rows tr')].every(r => r.textContent.includes('not_found'))")
    fake_llm.reply = "One call asked for a chat that does not exist (**404**)."
    page.fill("#ask-q", "What went wrong?")
    page.click("#log-ask button[type=submit]")
    page.wait_for_selector("#ask-answer strong")
    shot(page, "keys-page")
    card.get_by_role("button", name="Edit policy").click()
    assert page.locator("input[name=exec]:checked").input_value() == "read"
    page.get_by_role("button", name="Cancel").click()
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    card.wait_for()
    assert no_overflow(page)
    shot(page, "keys-page-phone")
    assert page.problems == []


def test_the_key_chat_in_the_app(page, auth_client, fake_llm):
    auth, _, chat_id = make_key("Garden app", exec_permission="read")
    fake_llm.reply = "Twice a week."
    auth_client.post(f"{BASE}/messages", json={"text": "How often should I water the herbs?"}, headers=auth)
    outside(drain_jobs)
    page.goto(f"{ORIGIN}/chat/{chat_id}")
    item = page.locator(f"#chat-list a[data-id='{chat_id}']")
    item.wait_for()
    assert "API · Garden app" in item.text_content()
    bar = page.wait_for_selector("#api-bar")
    assert "Limited by API key Garden app: no global memory, read-only tools" in bar.text_content()
    assert page.get_attribute("#api-bar a", "href").startswith("/api-keys?key=")
    page.wait_for_selector(".msg-user:has-text('via API')")
    page.wait_for_selector(".msg-assistant:has-text('Twice a week.')")
    shot(page, "key-chat")

    fake_llm.json_reply = {"topic": "Watering herbs", "summary": "Asked **how often** to water.",
                           "open_points": ["Basil"]}
    item.click(button="right")
    page.get_by_role("button", name="Chat details").click()
    page.wait_for_selector(".dialog strong:has-text('Watering herbs')")
    assert "How often should I water the herbs?" in page.text_content(".dialog ol")
    slider = page.locator(".dialog input[type=range]")
    slider.evaluate(
        "(n) => { n.value = 10; n.dispatchEvent(new Event('input')); n.dispatchEvent(new Event('change')); }")
    page.wait_for_function("document.querySelector('.dialog').textContent.includes('whole chat, most detailed')")
    page.wait_for_selector(".dialog strong:has-text('Watering herbs')")
    shot(page, "chat-details")
    page.get_by_role("button", name="Close", exact=True).click()

    item.click(button="right")
    page.get_by_role("button", name="Delete", exact=True).click()
    page.wait_for_selector(".dialog:has-text('cannot be deleted yet')")
    page.get_by_role("button", name="Close", exact=True).click()
    assert auth_client.get(f"/api/chats/{chat_id}").status_code == 200
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    page.wait_for_selector(".msg-assistant:has-text('Twice a week.')")
    assert page.is_visible("#api-bar a") and no_overflow(page)
    shot(page, "key-chat-phone")
    assert page.problems == []
