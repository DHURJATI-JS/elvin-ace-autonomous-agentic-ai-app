"""Web answers with sources (app/services/web_sources.py): which pages count as sources, how the text cites them, what
a reply's payload keeps, and the composer's "Search the web" toggle. Browser and search are mocked."""
# ruff: noqa: F811 - pytest fixtures are imported from other test modules

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.services import web_sources as ws
from tests.conftest import api_headers, drain_jobs
from tests.test_planner_behaviour import PAGES, _answer_prompt, _history, browser  # noqa: F401
from tests.test_planner_flow import assistants, new_chat, plan, step
from tests.test_security_gates import llm, rec  # noqa: F401

DOWNLOADS, WHATSNEW = list(PAGES)
RESULTS = [{"title": "Download Python", "url": DOWNLOADS, "snippet": "The official home of the Python releases."},
           {"title": "What's New", "url": WHATSNEW, "snippet": "Changes in each version."},
           {"title": "Python (programming language)", "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
            "snippet": "Python is a high-level language."}]


def found(*results: dict[str, Any]) -> ws.Run:
    return "web.search", {"query": "latest python"}, {"ok": True, "query": "latest python", "results": list(results)}


def page(url: str, title: str = "A page", text: str = "Some text of the page.", tool: str = "browser.read") -> ws.Run:
    return tool, {}, {"ok": True, "url": url, "title": title, "text": text}


RUNS = [found(*RESULTS), page(DOWNLOADS, "Download Python"), page(WHATSNEW, "What's New")]


def ask(client, chat_id: int, text: str, **extra: Any):
    return client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "effort": "medium", **extra},
                       headers=api_headers(client, uuid.uuid4().hex))


# ------------------------------------------------------------------------------------------------- what is a source
def test_pages_that_were_read_come_first_and_other_results_only_when_cited():
    _, sources = ws.cite("Nothing is cited here.", RUNS)
    assert [(s["n"], s["url"], s["domain"]) for s in sources] == [(1, DOWNLOADS, "python.org"),
                                                                  (2, WHATSNEW, "docs.python.org")]
    assert sources[0]["title"] == "Download Python" and sources[0]["snippet"] == RESULTS[0]["snippet"]
    text, sources = ws.cite("Python is a high-level language [3].", RUNS)
    assert text == "Python is a high-level language [3]." and sources[2]["domain"] == "en.wikipedia.org"


def test_one_page_is_listed_once_whatever_its_address_looks_like():
    runs = [page("https://www.python.org/downloads/?utm_source=x#files"), page("http://python.org/downloads"),
            page("https://python.org/downloads/?page=2", tool="web.fetch")]
    assert [s["url"] for s in ws.cite("", runs)[1]] == ["https://www.python.org/downloads/?utm_source=x#files",
                                                        "https://python.org/downloads/?page=2"]


def test_the_number_of_sources_is_capped_and_the_cited_ones_stay(monkeypatch):
    monkeypatch.setitem(ws.LIMITS, "web_sources_per_answer", 2)
    runs = [page(f"https://site{n}.org/", f"Site {n}") for n in range(1, 5)]
    text, sources = ws.cite("From the [third site](https://site3.org/) only.", runs)
    assert [(s["n"], s["domain"]) for s in sources] == [(1, "site1.org"), (2, "site3.org")]
    assert text == "From the third site [2] only."


def test_failed_reads_search_pages_and_odd_addresses_are_no_sources():
    runs = [found(), ("browser.read", {}, {"ok": False, "url": DOWNLOADS, "error": "blocked"}),
            page("javascript:alert(1)"), page("https://user:secret@python.org/x"), page("file:///C:/x"), page(""),
            page("https://python.org:99999/x"), page("https://duckduckgo.com/?q=python")]
    _, sources = ws.cite("x", runs)
    assert [s["title"] for s in sources] == ["DuckDuckGo results for “python”"]  # all that was read: said honestly
    _, sources = ws.cite("x", [*runs, page(WHATSNEW)])
    assert [s["url"] for s in sources] == [WHATSNEW]
    assert ws.cite("x", runs[:2])[1] == []


def test_titles_and_excerpts_are_plain_single_line_text():
    _, [src] = ws.cite("x", [page("https://аpple.com/a b", "Evil\u202etitle\n<img src=x onerror=alert(1)>",
                                  "# Menu\n\n- Home\n\nThis is the first real sentence of the page, long enough to say "
                                  "something about it.")])
    assert "\n" not in src["title"] and "\u202e" not in src["title"]
    assert src["domain"].startswith("xn--") and src["snippet"].startswith("This is the first real sentence")
    assert " " not in src["url"]


# ------------------------------------------------------------------------------------------------- citing
@pytest.mark.parametrize("answer,expected", [
    ("It is 3.15.3 ([Download Python](https://www.python.org/downloads/)).", "It is 3.15.3 [1]."),
    ("It is 3.15.3 [Download Python](https://www.python.org/downloads/).", "It is 3.15.3 [1]."),
    ("The [download page](https://www.python.org/downloads) says 3.15.3.", "The download page [1] says 3.15.3."),
    ("Two ([A](https://www.python.org/downloads/), [B](https://docs.python.org/3/whatsnew/)).", "Two [1][2]."),
    ("It is out [1, 2], really [Source 2] [2].", "It is out [1][2], really [2]."),
    ("It is out【1†source】 and (Source: [2]).", "It is out [1] and [2]."),
    ("See https://www.python.org/downloads/ for files.", "See python.org [1] for files."),
    ("Invented [9] numbers [12].", "Invented numbers."),
    ("A made-up [page](https://nowhere.test/x) is plain text.", "A made-up page is plain text."),
    ("It is out [1](see the notes).", "It is out [1] (see the notes)."),
    ("In [2026] the list x[0] and `x[7]` stay.", "In [2026] the list x[0] and `x[7]` stay."),
    ("Source code is on [python.org](https://www.python.org/downloads/).", "Source code is on python.org [1]."),
])
def test_links_become_numbers_and_invented_numbers_go(answer, expected):
    assert ws.cite(answer, RUNS)[0] == expected


def test_code_is_never_touched_and_the_models_own_source_list_goes():
    code = "```py\nprint(a[7])  # https://www.python.org/downloads/\n```"
    text, _ = ws.cite(f"Run this [1]:\n\n{code}\n\n**Sources:**\n1. [Download Python]({DOWNLOADS})\n"
                      f"2. [What's New]({WHATSNEW})", RUNS)
    assert text == f"Run this [1]:\n\n{code}"
    alone = "Sources: [1], [2]"  # nothing would be left
    assert ws.cite(alone, RUNS)[0] == "Sources: [1][2]"


def test_search_results_alone_can_be_cited_and_are_renumbered():
    prompt = ws.prompt_block(RUNS[:1])
    assert "the pages were not opened" in prompt and "[3] [Python (programming language)]" in prompt
    text, sources = ws.cite("A language [3], see [1].", RUNS[:1])
    assert text == "A language [2], see [1]."
    assert [(s["n"], s["domain"]) for s in sources] == [(1, "python.org"), (2, "en.wikipedia.org")]


def test_stored_headlines_are_sources_when_the_answer_cites_them():
    runs = [("news.latest", {}, {"ok": True, "items": [
        {"title": "Rocket lands", "url": "https://news.example.org/rocket", "summary": "It landed.",
         "published_at": "2026-12-19T08:00:00+00:00"},
        {"title": "Other", "url": "https://news.example.org/other", "summary": "", "published_at": None}]})]
    assert "[1] [Rocket lands](https://news.example.org/rocket): 2026-12-19 - It landed." in ws.prompt_block(runs)
    text, sources = ws.cite("The rocket landed ([Rocket lands](https://news.example.org/rocket)).", runs)
    assert text == "The rocket landed [1]." and [s["title"] for s in sources] == ["Rocket lands"]


def test_the_page_the_web_navigator_ended_on_is_a_source():
    runs = [("skill:web-navigator", {}, {"ok": True, "answer": "The museum opens at 9.", "steps": ["1. click"],
                                         "url": "https://www.museum.example.org/visit"})]
    assert "The museum opens at 9." in ws.prompt_block(runs, "when does the museum open?")
    assert [(s["title"], s["snippet"]) for s in ws.cite("At 9 [1].", runs)[1]] == [
        ("museum.example.org", "The museum opens at 9.")]


def test_replies_without_web_steps_are_left_alone():
    answer = "As [1] says, see [this](https://nowhere.test/x)."
    assert ws.cite(answer, [("notes.add", {}, {"ok": True})]) == (answer, [])
    assert ws.prompt_block([("notes.add", {}, {"ok": True})]) == ""


def test_the_prompt_asks_for_numbers_dates_and_disagreement():
    prompt = ws.prompt_block(RUNS)
    assert "[1] [Download Python](https://www.python.org/downloads/)" in prompt and "Only [1] to [3] exist" in prompt
    assert "say which date they are from" in prompt and "If the sources disagree" in prompt
    # "The latest stable version of Node.js is v26 [2]" while the page gave the whole number (training, 2026-12-22)
    assert "a version with all its parts" in prompt


def test_a_read_page_keeps_what_its_search_result_said():
    """"Get Node.js v26.15.1 LTS" stood in the search result, while the passages of the page only had "v26" - and so
    had the answer (training, 2026-12-23)."""
    hit = {"title": "Download Node.js", "url": DOWNLOADS, "snippet": "Get Node.js v26.15.1 LTS for Windows."}
    prompt = ws.prompt_block([found(hit), page(DOWNLOADS, "Download Node.js", "Node.js v26 is the current LTS.")])
    assert "Its search result said: Get Node.js v26.15.1 LTS for Windows." in prompt
    assert prompt.index("v26.15.1") < prompt.index("Node.js v26 is the current LTS.")


def test_the_model_gets_the_passages_that_matter_not_the_top_of_the_page():
    menu = "\n\n".join(f"- Menu entry number {n} of the site, with some more words to fill the line" for n in range(60))
    text = f"# Downloads\n\n{menu}\n\nPython 3.15.3 is the latest stable version (8 December 2026).\n\n{menu}"
    runs = [found(RESULTS[1]), page(DOWNLOADS, "Download Python", text)]
    prompt = ws.prompt_block(runs, "what's the latest stable Python version?")
    assert "Python 3.15.3 is the latest stable version (8 December 2026)." in prompt
    assert len(prompt) < ws.PAGES_CHARS + 1800 and prompt.index("# Downloads") < prompt.index("3.15.3")
    assert ws.passages("short\n\npage", "x", 100) == "short\npage"
    assert ws.step_note("browser.read", runs[1][2], runs) == "its text is source [1] below"
    assert not ws.step_note("notes.add", {"ok": True}, runs) and not ws.step_note("browser.read", {"url": "x"}, runs)


def test_the_model_sees_how_old_a_page_is():
    from app.services.browser.reader import extract_readable

    html = ('<html><head><title>News</title><meta property="article:published_time" content="2026-12-08T10:00:00Z">'
            '<script type="application/ld+json">{"datePublished": "2001-01-15", "dateModified": "2999-01-01"}</script>'
            "</head><body><article><p>Python 3.15.3 is out now, with many small fixes.</p></article></body></html>")
    data = extract_readable(html, DOWNLOADS)
    assert data["date"] == "2026-12-08"  # the newest one that is not in the future
    assert extract_readable("<p>No date here</p>")["date"] == ""
    read = ("web.fetch", {}, {"ok": True, "url": DOWNLOADS, **data})
    assert "[1] [News](https://www.python.org/downloads/) - page dated 2026-12-08" in ws.prompt_block([read])


def test_an_earlier_reply_shows_the_model_links_not_numbers():
    _, sources = ws.cite("x", RUNS)
    assert ws.for_model("It is out [1]. `a[1]` [9]", sources) == (
        "It is out ([python.org](https://www.python.org/downloads/)). `a[1]` [9]")
    assert ws.for_model("Plain [1].", None) == "Plain [1]." and ws.strip_numbers("Plain [1].") == "Plain."


# ------------------------------------------------------------------------------------------------- whole replies
def test_a_researched_answer_keeps_its_sources_across_a_reload(auth_client, llm, rec, browser, fake_llm):
    rec.install("web.search", {"ok": True, "query": "latest stable Python", "results": RESULTS[:2]})
    llm.plan = plan(mode="answer")
    fake_llm.reply = ("The latest stable release is Python 3.15.3 ([Download Python](https://www.python.org/downloads/))"
                      ", with new syntax [2]. It is great [7].")
    cid = new_chat(auth_client)
    assert ask(auth_client, cid, "what's the latest stable Python version?").status_code == 200
    drain_jobs()
    a = assistants(auth_client, cid)[-1]  # read back from the database, as after a page reload
    assert a["content"] == "The latest stable release is Python 3.15.3 [1], with new syntax [2]. It is great."
    assert [(s["n"], s["title"], s["url"], s["domain"]) for s in a["meta"]["sources"]] == [
        (1, "Download Python", DOWNLOADS, "python.org"), (2, "What's New", WHATSNEW, "docs.python.org")]
    assert a["meta"]["searches"] == ["latest stable Python"]
    assert {url for url, by_ai in _history() if by_ai} >= set(PAGES)  # read in the app's own browser
    system = _answer_prompt(fake_llm)
    assert system.rstrip().endswith("say that plainly.") and "[2] [What's New]" in system  # never cut off


def test_the_next_result_is_read_when_a_page_is_blocked_or_only_one_was_planned(auth_client, monkeypatch, llm, rec,
                                                                                fake_llm):
    from app.skills.tools import TOOLS, Tool

    blocked, opened = "https://blocked.example.org/", []

    async def open_page(ctx, url: str, **_: Any) -> dict[str, Any]:
        opened.append(url)
        return {"ok": False, "error": "a bot check"} if url == blocked else {"ok": True, "tab": url, "url": url}

    async def read_page(ctx, tab: str, **_: Any) -> dict[str, Any]:
        return {"ok": True, "url": tab, "title": PAGES[tab][0], "text": PAGES[tab][1]}

    for name, fn in (("browser.open", open_page), ("browser.read", read_page)):  # the tab id is the page's address
        real = TOOLS[name]
        params = {**real.params, "properties": {**real.params["properties"], "tab": {"type": "string"}}}
        monkeypatch.setitem(TOOLS, name, Tool(name, real.description, fn, params, real.risk, real.confirm, None,
                                              real.category))
    rec.install("web.search", {"ok": True, "results": [{"title": "Blocked", "url": blocked}, *RESULTS]})
    rec.install("web.fetch", {"ok": False, "error": "a bot check"})
    llm.plan = plan(step("s1", "web.search", {"query": "latest python"}),
                    step("s2", "browser.open", {"url": "{{steps.s1.results.0.url}}"}),
                    step("s3", "browser.read", {"tab": "s2"}))
    fake_llm.reply = "It is 3.15.3 [1]."
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what's the latest stable Python version?")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert opened == [blocked, DOWNLOADS, WHATSNEW]  # then it has two
    assert [s["url"] for s in a["meta"]["sources"]] == [DOWNLOADS, WHATSNEW]
    assert "bot check" not in _answer_prompt(fake_llm)  # a page that did not open is not worth a word


def test_nothing_read_means_no_sources_and_no_numbers(auth_client, llm, rec, fake_llm):
    rec.install("web.search", {"ok": False, "query": "x", "results": [], "error": "search failed: rate limited"})
    rec.install("browser.open", {"ok": False, "error": "the browser is not available"})
    llm.plan = plan(step("s1", "web.search", {"query": "latest python"}))
    fake_llm.reply = "I could not check the web, but it is probably 3.15 [1]."
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what's the latest stable Python version?")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert "sources" not in a["meta"] and "[1]" not in a["content"] and "probably 3.15" in a["content"]


def test_a_plain_answer_that_is_looked_up_gets_the_sources(auth_client, monkeypatch, fake_llm, rec, browser):
    from app.services import llm_router

    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})

    async def stream(self, messages, *, route="general", effort="medium", max_tokens=None, temperature=None,
                     json_mode=False, on_provider=None, log=None):
        yield ("It is the newest release [1]." if "Work done for this request" in str(messages[0]["content"])
               else "I'm not familiar with snakebite turbo [3].")

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what is snakebite turbo?")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["content"] == ("I'm not familiar with snakebite turbo.\n\n---\n\n"
                            "**I looked it up:** It is the newest release [1].")
    assert [s["url"] for s in a["meta"]["sources"]] == [DOWNLOADS] and a["meta"]["searches"]


def test_an_exported_chat_says_what_the_numbers_stand_for(auth_client, llm, rec, browser, fake_llm):
    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    fake_llm.reply = "Paris [1]."
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what is the capital of france?", web=True)
    drain_jobs()
    out = {f: auth_client.get(f"/api/chats/{cid}/export?format={f}").text for f in ("md", "txt", "json")}
    assert f"source [1]: [Download Python](<{DOWNLOADS}>)" in out["md"]
    assert f"source [1]: Download Python ({DOWNLOADS})" in out["txt"] and '"sources"' in out["json"]


def test_numbers_are_never_read_aloud():
    from app.services.media.voice import speakable

    assert speakable("Python 3.15.3 is out [1][2], says [python.org](https://python.org).") == (
        "Python 3.15.3 is out, says python.org.")


# ------------------------------------------------------------------------------------------------- the toggle
def test_the_toggle_researches_what_the_model_would_answer_from_memory(auth_client, llm, rec, browser, fake_llm):
    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    fake_llm.reply = "Paris [1]."
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what is the capital of france?")
    drain_jobs()
    plain = assistants(auth_client, cid)[-1]
    assert not rec.of("web.search") and "sources" not in plain["meta"]

    r = ask(auth_client, cid, "what is the capital city of france?", web=True, effort="low")
    assert r.status_code == 200 and r.json()["user_message"]["meta"]["web"] is True
    llm.seen.clear()
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert [(s["tool"], s["status"]) for s in a["meta"]["plan"]["steps"]] == [
        ("web.search", "ok"), ("browser.open", "ok"), ("browser.read", "ok")]  # low effort still reads one page
    assert rec.of("web.search") == [{"query": "what is the capital city of france"}]
    assert a["content"] == "Paris [1]." and a["meta"]["sources"][0]["url"] == DOWNLOADS
    assert not {"plan", "intents"} & set(llm.seen)  # the plan is fixed: no model call before the search


def test_a_follow_up_sent_with_the_toggle_gets_a_search_of_its_own(auth_client, monkeypatch, rec, browser, fake_llm):
    from app.services import llm_router

    asked: list[str] = []

    async def json_call(self, messages, **kwargs):
        if "You word web searches" in str(messages[0]["content"]):
            asked.append(str(messages[1]["content"]))
            return {"query": "Fairphone 6 price"}
        raise ValueError("unexpected")

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    cid = new_chat(auth_client)
    ask(auth_client, cid, "tell me something nice about the Fairphone 6")
    drain_jobs()
    ask(auth_client, cid, "and how much does it cost?", web=True)
    drain_jobs()
    assert "Fairphone 6" in asked[0] and "LAST message: and how much does it cost?" in asked[0]
    assert rec.of("web.search") == [{"query": "Fairphone 6 price"}]


@pytest.mark.parametrize("text,web", [
    ("what is the capital of france?", True), ("the best charger for my laptop", True),
    ("hi there!", False), ("what's on my calendar tomorrow?", False), ("what's my cat's name?", False),
    ("summarise my notes about the trip", False), ("make a calm lofi song", False),
    ("remember that I like tea", False),
])
def test_the_toggle_leaves_greetings_private_data_and_other_requests_alone(text, web):
    from app.services.planner import detect_intents, force_web

    intent = detect_intents(text)
    forced = force_web(text, intent)
    assert forced.research is web, (text, forced)
    assert web or forced is intent


def test_the_toggle_adds_the_web_to_a_plan_without_it(auth_client, llm, rec, browser):
    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    rec.install("news.latest", {"ok": True, "items": []})
    llm.plan = plan(step("s1", "news.latest", {"category": "news"}))
    cid = new_chat(auth_client)
    ask(auth_client, cid, "show me the latest news headlines", web=True)
    drain_jobs()
    tools = [s["tool"] for s in assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"]]
    assert tools[:4] == ["news.latest", "web.search", "browser.open", "browser.read"]


@pytest.mark.parametrize("value", ["yes", "true", 1, None, [True]])
def test_the_flag_is_validated(auth_client, value):
    cid = new_chat(auth_client)
    r = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "hello", "web": value},
                         headers=api_headers(auth_client, uuid.uuid4().hex))
    assert r.status_code == 422


def test_a_new_reply_uses_what_the_toggle_says_now(auth_client, llm, rec, browser):
    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    cid = new_chat(auth_client)
    first = ask(auth_client, cid, "what is the capital of france?").json()
    drain_jobs()

    def again(reply_id: int, **body: Any) -> dict[str, Any]:
        r = auth_client.post(f"/api/chats/{cid}/messages/{reply_id}/regenerate", json=body,
                             headers=api_headers(auth_client, uuid.uuid4().hex))
        assert r.status_code == 200, r.text
        drain_jobs()
        return r.json()

    second = again(first["assistant_message"]["id"], web=True)
    assert second["user_message"]["meta"]["web"] is True and len(rec.of("web.search")) == 1
    third = again(second["assistant_message"]["id"])  # not said: as the question was sent
    assert third["user_message"]["meta"]["web"] is True and len(rec.of("web.search")) == 2
    fourth = again(third["assistant_message"]["id"], web=False)
    assert "web" not in fourth["user_message"]["meta"] and len(rec.of("web.search")) == 2


def test_the_model_sees_the_links_of_an_earlier_reply(auth_client, llm, rec, browser, fake_llm):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.services.agent import build_messages

    rec.install("web.search", {"ok": True, "results": RESULTS[:1]})
    fake_llm.reply = "Paris [1]."
    cid = new_chat(auth_client)
    ask(auth_client, cid, "what is the capital of france?", web=True)
    drain_jobs()

    async def prompt() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as db:
            return await build_messages(db, await db.get(Chat, cid), "open that page")

    assert asyncio.run(prompt())[-1]["content"] == f"Paris ([python.org]({DOWNLOADS}))."
