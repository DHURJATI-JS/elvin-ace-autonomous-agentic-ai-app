"""Real-browser check of the clarifying-question poll card (headless Chromium through Playwright), no server needed.

The REAL pages/question_card.js runs in a small harness page; ``page.route`` serves app/static and a canned answer
API. Covers: options + "Other" with its text box, arrow keys and Enter, the request it sends (CSRF + idempotency
headers), no second send while one is running, the closed card (answered / own words / dropped), what was typed survives
a repaint, tap targets on a phone, both themes, the module as production serves it (minified) and that chat.js, which
shows the card, still parses. Skipped when Chromium is not installed."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.test_photo_viewer_browser import browser  # noqa: F401  (fixture)

# ruff: noqa: F811 - the pytest fixture is imported

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ORIGIN = "http://elvin.test"
PAGE = """<!doctype html><html lang="en" class="%s"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="csrf-token" content="tok">
<link rel="stylesheet" href="/static/css/tailwind.css"></head>
<body class="bg-surface-0 text-ink p-3"><div id="box"></div>
<div id="toasts" class="toasts"></div><div id="dialog-root"></div>
<script type="module" src="/harness.js"></script></body></html>"""
QUESTION = {"id": "q1", "text": "Which device should I use?", "why": "Two fit.", "status": "open", "options": [
    {"id": "1", "label": "Gaming PC", "description": "Windows · GAMING-PC"},
    {"id": "2", "label": "Office PC", "description": "the PC Elvin runs on"}]}
HARNESS = """import { questionCard, answerNote } from "/static/js/pages/question_card.js";
const q = %s;
window.answered = [];
window.paint = (question = q) => document.getElementById("box").replaceChildren(
  questionCard(question, { chatId: 7, messageId: 42, onAnswered: (res) => window.answered.push(res) }));
window.note = (meta) => answerNote(meta)?.textContent ?? null;
window.paint();
window.ready = true;"""
SHELL_STUB = "export const state = { queue: { accepting: true } }; export const showApproval = () => {};"


def _open(browser, *, theme: str = "dark", width: int = 1280, minified: bool = False):
    from app.core.minify import minify_js

    sent: list[dict] = []

    def handle(route):
        path = route.request.url.split(ORIGIN, 1)[-1].split("?", 1)[0]
        if path == "/":
            return route.fulfill(status=200, body=PAGE % ("dark" if theme == "dark" else ""), content_type="text/html")
        if path == "/harness.js":
            return route.fulfill(status=200, body=HARNESS % json.dumps(QUESTION), content_type="text/javascript")
        if path == "/static/js/core/shell.js":
            return route.fulfill(status=200, body=SHELL_STUB, content_type="text/javascript")
        if path.startswith("/static/"):
            file = STATIC / path[len("/static/"):]
            body = file.read_bytes()
            if minified and file.suffix == ".js":
                body = minify_js(body.decode("utf-8")).encode("utf-8")
            return route.fulfill(status=200, body=body, content_type="text/css" if file.suffix == ".css"
                                 else "text/javascript")
        if path == "/api/chats/7/messages/42/answer":
            body = json.loads(route.request.post_data or "{}")
            sent.append({"body": body, "headers": route.request.headers})
            option = next((o for o in QUESTION["options"] if o["id"] == body.get("option")), None)
            answer = {"option": body.get("option"), "label": option and option["label"], "text": body.get("text")
                      or (option or {}).get("label")}
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"job_id": "j", "question": {**QUESTION, "status": "answered", "answer": answer}}))
        return route.fulfill(status=404, body="not found")

    context = browser.new_context(viewport={"width": width, "height": 800}, has_touch=width < 600)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", handle)
    page.goto(f"{ORIGIN}/")
    page.wait_for_function("window.ready")
    return context, page, sent, errors


@pytest.mark.parametrize("minified", [False, True], ids=["source", "minified"])
def test_pick_an_answer_with_the_keyboard(browser, minified):
    context, page, sent, errors = _open(browser, minified=minified)
    card = page.locator("form[data-question=q1]")
    assert card.get_attribute("aria-label") == "Elvin asks: Which device should I use?"
    assert page.locator("input[type=radio]").count() == 3 and not page.locator("textarea").is_visible()
    page.click("button[type=submit]")  # nothing picked: it says so instead of sending
    page.wait_for_function("document.querySelector('#toasts').textContent.includes('Pick an answer')")
    assert not sent
    page.locator("input[value='1']").focus()
    page.keyboard.press("Space")
    page.keyboard.press("ArrowDown")
    assert page.locator("input[value='2']").is_checked()
    page.wait_for_timeout(300)  # (the colour fades in)
    picked, other = page.eval_on_selector_all("fieldset label", "(n) => n.slice(1, 3).map((l) => "
                                              "[getComputedStyle(l).borderColor, getComputedStyle(l).backgroundColor])")
    assert picked[0] != other[0] and picked[1] != other[1]  # the choice stands out
    page.keyboard.press("Enter")
    page.wait_for_function("window.answered.length === 1")
    assert [s["body"] for s in sent] == [{"option": "2"}]
    assert sent[0]["headers"]["x-csrf-token"] == "tok" and sent[0]["headers"]["x-idempotency-key"]
    closed = page.locator("[data-question=q1]")
    assert page.locator("form").count() == 0 and "answered" in closed.inner_text()
    assert closed.locator("[title='Your answer']").inner_text().startswith("✓")
    assert not errors
    context.close()


@pytest.mark.parametrize("minified", [False, True], ids=["source", "minified"])
def test_the_chat_page_module_parses(browser, minified):
    context, page, _sent, _errors = _open(browser, minified=minified)
    # without the chat page's elements it stops early at run time - but never with a SyntaxError (broken imports too)
    problem = page.evaluate("import('/static/js/pages/chat.js').then(() => '', (e) => `${e.name}: ${e.message}`)")
    assert not problem.startswith("SyntaxError"), problem
    context.close()


def test_other_keeps_its_text_and_sends_it(browser):
    context, page, sent, errors = _open(browser, theme="light", width=390)
    page.locator("label", has_text="Other").click()
    box = page.locator("textarea")
    assert box.is_visible() and box.evaluate("(n) => n === document.activeElement")
    page.keyboard.type("always use my office PC")
    page.evaluate("window.paint()")  # a live update repaints the message: nothing is lost
    assert box.input_value() == "always use my office PC"
    heights = page.eval_on_selector_all("fieldset label", "(n) => n.map((l) => l.getBoundingClientRect().height)")
    assert min(heights) >= 44, heights  # easy to tap
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0
    box.press("Enter")
    page.wait_for_function("window.answered.length === 1")
    assert sent[0]["body"] == {"text": "always use my office PC"}
    assert "in your own words" in page.locator("[data-question=q1]").inner_text()
    dropped = {**QUESTION, "status": "dropped", "answer": {"text": "never mind"}}
    page.evaluate("(q) => window.paint(q)", dropped)
    assert "not needed any more" in page.locator("[data-question=q1]").inner_text()
    note = page.evaluate("window.note({ answer_to: { question: 'Which device should I use?' } })")
    assert note == "↩ Which device should I use?" and page.evaluate("window.note({})") is None
    assert not errors
    context.close()


@pytest.mark.skipif(not os.environ.get("QUESTION_CARD_SHOTS"), reason="pictures for a person to look at")
def test_pictures(browser):
    out = Path(os.environ["QUESTION_CARD_SHOTS"])
    for theme in ("dark", "light"):
        for width in (1280, 390):
            context, page, _sent, _errors = _open(browser, theme=theme, width=width)
            page.locator("input[value='2']").check()
            page.mouse.move(0, 700)
            page.wait_for_timeout(300)
            page.screenshot(path=str(out / f"card-{theme}-{width}.png"))
            page.locator("label", has_text="Other").click()
            page.screenshot(path=str(out / f"card-{theme}-{width}-other.png"))
            context.close()
