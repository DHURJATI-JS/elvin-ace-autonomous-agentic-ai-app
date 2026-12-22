"""Which parts of a long page reach the model (app/services/browser/passages.py and who uses it)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import web_sources
from app.services.browser import passages, reader

FILLER = [f"Paragraph {n} tells of the town hall, the harbour and the market, as many pages about a town do."
          for n in range(90)]
INTRO = ("Lisbon is the capital of Portugal, with about 658,000 people in the city and more than three million around "
         "it. It lies in the west of the Iberian Peninsula, on the river Tagus, and is one of the oldest cities.")
QUAKE = "On 1 November 1755 an earthquake destroyed most of the city and killed tens of thousands."
PAGE = "\n\n".join(["# Lisbon", "Tram 28 Belém Tower Rua Augusta Arch " * 6, INTRO, *FILLER, QUAKE, *FILLER[:9],
                    "How long does delivery take?", "Three to five working days.",
                    "- ↑ The earthquake that destroyed the capital. Retrieved 5 May 2016."])


def test_what_is_far_down_the_page_is_found():
    win = reader.part(PAGE, 0, 2000, "When did the earthquake destroy Lisbon?")
    assert QUAKE not in win["text"] and win["next_offset"] == 2000
    assert win["further"].startswith(QUAKE) and "Retrieved" not in win["further"]
    assert len(win["further"]) <= passages.FURTHER_CHARS


def test_a_question_on_the_page_brings_its_answer():
    """The answer under an FAQ question or a heading seldom repeats the words."""
    assert "Three to five working days." in passages.further_down(PAGE, "how long does the delivery take", 2000)


def test_an_entry_of_a_manual_brings_its_description():
    entry = "json.dumps(obj, *, skipkeys=False, indent=None)"
    about = "Serialize obj to a JSON formatted str using this conversion table."
    page = "\n\n".join(["# json", "How to use the json module.", "json.dump(obj, fp)", "Writes to a file.", *FILLER,
                        entry, about, "json.load(fp)", "Reads a file.", *FILLER[:5]])
    question = "Open docs.python.org/3/library/json.html and tell me what json.dumps does."
    found = passages.further_down(page, question, 600)
    assert entry in found and about in found and "town hall" not in found


@pytest.mark.parametrize("question", ["", "   ", "Summarize this page", "quantum chromodynamics"])
def test_nothing_is_added_when_nothing_fits(question):
    assert passages.further_down(PAGE, question, 2000) == "" and "further" not in reader.part(PAGE, 0, 2000, question)


def test_only_the_first_part_of_a_long_page_brings_more():
    assert "further" not in reader.part(PAGE, 2000, 2000, "earthquake")
    assert "further" not in reader.part(QUAKE, 0, 2000, "earthquake")
    assert "further" not in reader.part(PAGE, 0, 2000)


def test_the_answer_prompt_gets_the_introduction_and_what_was_found():
    win = reader.part(PAGE, 0, 6000, "When did the earthquake destroy Lisbon?")
    assert QUAKE not in win["text"]
    run = ("browser.read", {}, {"ok": True, "url": "https://en.wikipedia.org/wiki/Lisbon", "title": "Lisbon", **win})
    prompt = web_sources.prompt_block([run], "When did the earthquake destroy Lisbon?")
    assert QUAKE in prompt and INTRO in prompt and prompt.index(INTRO) < prompt.index(QUAKE)
    assert "town hall" not in prompt  # nothing that only fills the room


def test_prices_dates_and_people_are_recognised_without_the_words():
    parts = ["Entry is 12 € for adults.", "Founded in 1897 by two brothers.", "It has 658,000 inhabitants.",
             "A nice place."]
    for question, best in (("how much is it?", 0), ("when was it founded?", 1), ("how many people live there?", 2)):
        marks = passages.scores(parts, question)
        assert marks.index(max(marks)) == best, question


def test_long_paragraphs_are_split_at_a_sentence():
    parts = passages.blocks("One sentence here. " * 100, 300)
    assert all(len(p) <= 300 for p in parts) and all(p.endswith(".") for p in parts)


async def test_the_read_tools_pass_the_question_on(monkeypatch):
    from app.services.browser import service, websearch
    from app.skills import browser_tools

    seen = {}

    async def fetch(url, **kw):
        seen["fetch"] = kw
        return {"ok": True}

    async def read(tab_id, **kw):
        seen["read"] = kw
        return {"ok": True}

    async def resolve(tab):
        return "t1"

    async def block(tab_id):
        return None

    async def say(text):
        return None

    monkeypatch.setattr(websearch, "web_fetch", fetch)
    monkeypatch.setattr(service, "read", read)
    monkeypatch.setattr(service, "resolve_tab", resolve)
    monkeypatch.setattr(service, "site_block", block)
    monkeypatch.setattr(service, "set_user", lambda user_id: None)
    ctx = SimpleNamespace(user_id=1, extra={"user_text": "what does json.dumps do?"}, say=say)
    await browser_tools.web_fetch(ctx, url="https://docs.python.org/3/library/json.html")
    await browser_tools.browser_read(ctx)
    assert seen["fetch"]["question"] == seen["read"]["question"] == "what does json.dumps do?"


async def test_the_browser_panel_gets_what_is_further_down(monkeypatch):
    """The panel kept the first 12,000 characters of a page, whatever was asked about it."""
    from app.services.browser import page_context, runtime, service

    tab = SimpleNamespace(private=False, url="https://en.wikipedia.org/wiki/Lisbon", title="Lisbon")

    async def call(fn, *args, **kw):
        return ""

    async def read(tab_id, *, offset=0, limit=6000, question=""):
        return {"ok": True, "url": tab.url, "title": tab.title, **reader.part(PAGE * 3, offset, limit, question)}

    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(get_tab=lambda tab_id: tab, call=call,
                                                                        selection_inner=None))
    monkeypatch.setattr(service, "read", read)
    far = "The Zephyrium museum is open until midnight on Fridays."
    monkeypatch.setitem(globals(), "PAGE", PAGE + "\n\n" + far)
    snap = await page_context.capture("t1", "Until when is the Zephyrium museum open?")
    assert snap.text.startswith("# Lisbon") and far in snap.text
    assert far in page_context.excerpt(snap.text, "Until when is the Zephyrium museum open?", 5000)
