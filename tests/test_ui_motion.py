"""Progress and motion: core/saving.js (Saving... / Saved / the error, next to the control, nothing moves), the chat's
send button, and the rules every animation follows - 150 to 250 ms, off when the device asks for less motion.
In a real browser (headless Chromium, every request answered by the test client)."""

# ruff: noqa: F811 - the chromium fixture is imported
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from tests.conftest import api_headers
from tests.test_ui_paging import JSON, chromium, open_page  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app" / "static" / "src" / "tailwind.css").read_text(encoding="utf-8")
CHIP = ".save-chip"


def _slow(page, url: str, seconds: float = 0.5, status: int | None = None) -> None:
    """Answer ``url`` late - and, with ``status``, with an error the server could give."""
    def handle(route):
        if route.request.method == "GET":
            return route.fallback()
        time.sleep(seconds)
        if status is None:
            return route.fallback()
        return route.fulfill(status=status, content_type="application/json",
                             body=json.dumps({"detail": "The database is not reachable right now"}))

    page.route(url, handle)


def _prefs(client) -> dict:
    return client.get("/api/settings", headers=JSON).json()["prefs"].get("notifications") or {}


def test_a_setting_shows_saving_then_saved_in_place(chromium, auth_client):
    page, errors = open_page(chromium, auth_client, "/settings")
    box = page.locator("#notif-sound")
    page.wait_for_load_state("networkidle")  # everything above it is there
    box.evaluate("(b) => b.scrollIntoView({ block: 'center' })")
    before = box.is_checked()
    _slow(page, "**/api/settings/prefs")
    place = box.bounding_box()
    page.evaluate("""() => { window.seen = [];
      new MutationObserver(() => { const c = document.querySelector('.save-chip');
        if (c) window.seen.push([c.dataset.state, c.innerText.trim(), c.getAttribute('role')]); })
        .observe(document.body, { childList: true }); }""")
    box.click()
    page.wait_for_selector(f"{CHIP}[data-state=saved]")
    assert box.bounding_box() == place  # no layout shift
    states = [s[0] for s in page.evaluate("window.seen")]
    assert states[0] == "saving" and states[-1] == "saved"
    assert page.evaluate("window.seen")[0][1:] == ["Saving…", "status"]
    chip = page.locator(CHIP).bounding_box()
    assert chip["x"] >= 0 and chip["x"] + chip["width"] <= 1280
    page.wait_for_selector(CHIP, state="detached")  # only for a moment
    assert box.is_checked() is not before and bool(_prefs(auth_client).get("sound")) is not before
    assert page.locator(".toast").count() == 0 and not errors


def test_a_refused_setting_goes_back_and_says_why(chromium, auth_client):
    page, errors = open_page(chromium, auth_client, "/settings", (375, 700))
    box = page.locator("#notif-speak")
    before = box.is_checked()
    _slow(page, "**/api/settings/prefs", 0.05, status=503)
    box.click()
    page.wait_for_selector(f"{CHIP}[data-state=error]")
    assert page.inner_text(CHIP) == "The database is not reachable right now"
    assert page.get_attribute(CHIP, "role") == "alert" and box.is_checked() is before
    chip = page.locator(CHIP).bounding_box()
    assert chip["x"] >= 0 and chip["x"] + chip["width"] <= 375  # phones: below the control, inside the screen
    assert page.get_attribute("#notif-speak", "aria-busy") is None and not errors


def test_the_newest_save_of_a_control_answers(chromium, auth_client):
    page, errors = open_page(chromium, auth_client, "/settings")
    result = page.evaluate("""async () => {
      const { saving } = await import('/static/js/core/saving.js');
      const b = document.createElement('input'); document.querySelector('#main').append(b);
      const wait = (ms, v) => new Promise((done) => setTimeout(() => done(v), ms));
      const first = saving(b, () => wait(400, 'old'), { saved: (v) => v });
      const second = saving(b, () => wait(150, 'new'), { saved: (v) => v });
      const values = [(await second).value, document.querySelector('.save-chip').innerText, (await first).value,
                      document.querySelector('.save-chip').innerText];
      const bad = await saving(b, () => { throw new Error('no'); });
      return [...values, bad.ok, bad.error.message, document.querySelectorAll('.save-chip').length];
    }""")
    assert result == ["new", "new", "old", "new", False, "no", 1] and not errors


def test_sending_a_chat_message_shows_progress_and_then_the_thinking_dots(chromium, auth_client, fake_llm):
    page, errors = open_page(chromium, auth_client, "/chat", motion="no-preference")
    _slow(page, re.compile(r".*/api/chats/\d+/messages$"), 0.6)
    page.fill("#composer-input", "Hello there")
    page.click("#send-btn")
    page.wait_for_selector("#send-btn.is-busy[aria-busy=true]")
    page.wait_for_selector(".msg-row .typing")
    assert page.get_attribute("#send-btn", "aria-busy") is None
    names = page.locator(".msg-row").evaluate_all("(rows) => rows.map((r) => getComputedStyle(r).animationName)")
    assert len(names) == 2 and set(names) == {"rise"}  # question and answer slide in
    assert not errors
    chat = page.evaluate("location.pathname.replace('/chat/', '/api/chats/')")
    auth_client.delete(chat, headers=api_headers(auth_client))


def test_entrances_are_short_and_use_transform_and_opacity_only():
    for name in ("rise", "fade", "pop"):
        found = re.search(rf"--animate-{name}: {name} (\.?[\d.]+)s", CSS)
        assert found and 0.15 <= float(found.group(1)) <= 0.25, name
        frames = re.search(rf"@keyframes {name} \{{(.*?)\}} \}}", CSS).group(1)
        assert set(re.findall(r"([a-z-]+):", frames)) <= {"opacity", "transform"}, name
    assert "transition-[height" not in CSS  # animating a height moves the page on every frame


def test_less_motion_switches_every_animation_off(chromium, auth_client):
    look = """() => { const row = document.createElement('div'); row.className = 'animate-rise skeleton';
      document.body.append(row);
      const spin = document.createElement('span'); spin.className = 'spin'; document.body.append(spin);
      const ms = (v) => Math.max(...v.split(',').map((x) => parseFloat(x) * (x.trim().endsWith('ms') ? 1 : 1000)));
      const out = [...document.querySelectorAll('*')].filter((e) => { const s = getComputedStyle(e);
        return ms(s.animationDuration) > 1 && s.animationName !== 'none' || ms(s.transitionDuration) > 1; }).length;
      return [out, getComputedStyle(spin).animationIterationCount]; }"""
    page, _errors = open_page(chromium, auth_client, "/notes", motion="reduce")
    assert page.evaluate(look) == [0, "1"]
    page, _errors = open_page(chromium, auth_client, "/notes", motion="no-preference")
    moving, count = page.evaluate(look)
    assert moving > 0 and count == "infinite"
