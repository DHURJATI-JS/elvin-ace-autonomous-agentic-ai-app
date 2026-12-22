"""Goal-driven navigation: the same small site is served in two layouts - links in the header, search at the top - and
redesigned - everything behind a hamburger menu, search in the drawer, a cookie notice over the page, other class names
and no landmarks. The navigation map recognises the features in both, the same goals succeed in both (with a scripted
model and with no model at all), and what is remembered about the site is a hint in words that follows the redesign.
Pages are served by the test itself; no real site is opened.

Loopback is allow-listed for the fixture port ONLY (netguard.allow_loopback_for_tests, refused outside APP_ENV=test).
"""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import delete, select

from app.db.session import get_sessionmaker
from app.models.browser_models import SiteHint
from app.services.browser import navmap, netguard, service, site_hints
from app.services.browser.runtime import get_runtime
from app.services.llm_router import LLMRouter, LLMUnavailable
from app.skills.handlers import web_navigator as wn
from app.skills.tools import ToolContext
from tests.conftest import api_headers

ARTICLES = {"teak-bench": ("Caring for a teak bench", "Oil the teak bench twice a year and cover it in winter."),
            "roses": ("Pruning roses", "Cut the roses back in March."), "lawn": ("A better lawn", "Mow high, water deeply.")}
TEXTS = {"/": ("City Garden Museum", "Welcome to the garden in the middle of the city."),
         "/visit": ("Visit us", "Opening hours: Tuesday to Sunday, 9:30 to 17:00. Closed on Mondays."),
         "/exhibitions": ("Exhibitions", "Orchids until March."), "/contact": ("Contact", "Write to us."),
         "/settings": ("Display settings", '<label><input type="checkbox" id="dark" name="dark"> Dark theme</label>')}
MENU = [("/", "Home"), ("/visit", "Opening hours and tickets"), ("/exhibitions", "Exhibitions"), ("/contact", "Contact")]


def classic(title: str, body: str) -> str:
    links = "".join(f'<li><a href="{u}">{t}</a></li>' for u, t in MENU)
    return f"""<!doctype html><html lang="en"><head><title>{title}</title><style>ul{{display:flex;gap:20px;list-style:none}}</style></head><body style="margin:0;font:16px Arial">
<header><a href="/"><img alt="City Garden Museum" width="40" height="40"></a><nav aria-label="Main"><ul>{links}</ul></nav>
<form role="search" action="/search"><input type="search" name="q" placeholder="Search the museum"><button>Search</button></form>
<a href="/login">Sign in</a></header><main><h1>{title}</h1><p>{body}</p></main><div style="height:1500px"></div>
<footer><a href="/privacy">Privacy</a> <a href="/de" hreflang="de">Deutsch</a> <a href="/settings">Display settings</a></footer></body></html>"""


def redesigned(title: str, body: str) -> str:
    """The same content after a redesign: no landmarks, random class names, German labels, everything in a drawer."""
    links = "".join(f'<div class="x9"><a class="q1w2" href="{u}">{t}</a></div>' for u, t in MENU)
    return f"""<!doctype html><html lang="de"><head><title>{title}</title></head><body style="margin:0;font:16px Arial">
<div class="top-x" style="height:56px;background:#eee"><div id="b1" role="button" tabindex="0" aria-expanded="false" aria-label="Menü" style="width:44px;height:44px;padding:10px;cursor:pointer;box-sizing:border-box"
 onclick="var d=document.getElementById('dr');var o=d.style.display=='none';d.style.display=o?'block':'none';this.setAttribute('aria-expanded',o)"><span style="display:block;height:3px;width:24px;background:#000;margin:3px"></span><span style="display:block;height:3px;width:24px;background:#000;margin:3px"></span><span style="display:block;height:3px;width:24px;background:#000;margin:3px"></span></div></div>
<div id="dr" class="k3 drawer" style="display:none;position:fixed;top:56px;left:0;width:320px;height:100%;background:#fff;z-index:5">
<form action="/search"><input name="q" placeholder="Suchen"></form>{links}<div class="x9"><a href="/settings">Anzeige · Display settings</a></div><div class="x9"><a href="/login">Anmelden</a></div></div>
<div style="padding:20px"><h1>{title}</h1><p>{body}</p></div>
<div id="cc" style="position:fixed;left:0;right:0;bottom:0;height:420px;background:#222;color:#fff;z-index:9;padding:20px"><p>Wir verwenden Cookies.</p>
<button onclick="document.cookie='ok=all';document.getElementById('cc').remove()">Alle akzeptieren</button><button onclick="document.cookie='ok=no';document.getElementById('cc').remove()">Nur notwendige</button></div>
<script>if(/ok=/.test(document.cookie))document.getElementById('cc').remove()</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    layout = staticmethod(classic)
    seen: list[str] = []  # noqa: RUF012 - a stdlib handler is made per request

    def do_GET(self):
        parts = urlsplit(self.path)
        Handler.seen.append(self.path)
        status, path = 200, parts.path
        if path == "/search":
            q = (parse_qs(parts.query).get("q") or [""])[0].lower()
            hits = [(k, v) for k, v in ARTICLES.items() if any(w in f"{v[0]} {v[1]}".lower() for w in q.split() if len(w) > 3)]
            title, body = f"Results for {q}", "".join(f'<p><a href="/article/{k}">{v[0]}</a></p>' for k, v in hits) or "Nothing found."
        elif path.startswith("/article/") and path[9:] in ARTICLES:
            title, body = ARTICLES[path[9:]]
        elif path in TEXTS:
            title, body = TEXTS[path]
        else:
            status, title, body = 404, "Page not found", "This page does not exist."
        data = Handler.layout(title, body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with netguard.allow_loopback_for_tests(server.server_address[1]):
        yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
async def browser(site, monkeypatch):
    from app.db.init_db import create_all

    await create_all()
    async with get_sessionmaker()() as db:
        await db.execute(delete(SiteHint))
        await db.commit()
    Handler.layout = staticmethod(classic)
    Handler.seen.clear()
    runtime = get_runtime()
    yield runtime
    for tab_id in list(runtime.tabs):
        await runtime.close_tab(tab_id)
    await runtime.drain_hooks()


@pytest.fixture
def no_model(monkeypatch):
    async def unavailable(self, messages, **kwargs):
        raise LLMUnavailable("no model in this test")

    monkeypatch.setattr(LLMRouter, "json", unavailable)


@pytest.fixture
def asked(monkeypatch):
    """The questions the user was asked; answered with yes unless ``approve`` is False."""

    class Asked(list):
        approve = True

    log = Asked()

    async def approve_input(tab_id, *, kind, title, summary, items, **kwargs):
        log.append({"kind": kind, "title": title, "items": items})
        return log.approve

    async def approve_click(tab_id, text, reason, risk, box, ctx):
        log.append({"kind": "click", "title": text, "items": [reason]})
        return log.approve

    monkeypatch.setattr(service, "approve_input", approve_input)
    monkeypatch.setattr(service, "approve_click", approve_click)
    return log


async def _map(site, path="/"):
    tab = (await service.open_tab(site + path, owner="ai"))["id"]
    merged = await service.scan(tab)
    return tab, merged, navmap.build(merged)


async def _go(goal, url, **kwargs):
    return await wn.run_web_navigator(ToolContext(user_id=1, effort="medium"), {"goal": goal, "url": url, **kwargs})


async def _hints():
    async with get_sessionmaker()() as db:
        return (await db.execute(select(SiteHint).order_by(SiteHint.id))).scalars().all()


# ------------------------------------------------------------------------------------------------ the API
# (first: the test client's shutdown ends the browser runtime of this process)
def test_hints_can_be_seen_and_deleted(auth_client):
    asyncio.run(site_hints.learned("www.Example.com", "open", ["menu button at the top", "selector #x > .y", "link in the opened menu"], {"search": "search box at the top", "x": "Alice's page"}))
    items = auth_client.get("/api/browser/site-hints", headers=api_headers(auth_client)).json()["items"]
    mine = next(i for i in items if i["site"] == "example.com")
    assert mine["path"] == ["menu button at the top", "link in the opened menu"] and mine["landmarks"] == {"search": "search box at the top"}
    assert auth_client.delete(f"/api/browser/site-hints/{mine['id']}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.delete(f"/api/browser/site-hints/{mine['id']}", headers=api_headers(auth_client)).status_code == 404


# ------------------------------------------------------------------------------------------------ the map
async def test_the_map_of_a_classic_page(site, browser):
    _, _, nav = await _map(site)
    f = nav["features"]
    assert [i["text"] for i in f["main_menu"]["items"]] == [t for _, t in MENU] and f["main_menu"]["visible"]
    assert f["search"]["where"] == "search box at the top" and f["search"]["confidence"] > .9 and "search field type" in f["search"]["how"]
    assert f["sign_in"]["text"] == "Sign in" and f["language"]["text"] == "Deutsch" and f["settings"]["text"] == "Display settings"
    assert {"Privacy", "Deutsch", "Display settings"} == {i["text"] for i in f["footer"]["items"]}
    assert "menu_button" not in f and "cart" not in f and nav["overlays"] == [] and not nav["menu_open"]
    assert all(0.35 <= x["confidence"] <= 0.99 and x["how"] for x in f.values())


async def test_the_map_after_the_redesign(site, browser):
    Handler.layout = staticmethod(redesigned)
    tab, _, nav = await _map(site)
    f = nav["features"]
    assert f["menu_button"]["where"] == "menu button at the top left" and "three-bar icon" in f["menu_button"]["how"]
    assert not f.get("search", {}).get("visible") and not f.get("main_menu", {}).get("visible")
    box = nav["overlays"][0]
    assert box["kind"] == "consent" and set(box["buttons"]) == {"accept", "reject"}  # German labels
    before = await browser.call(browser.evaluate_inner, tab, "document.body.innerText")
    navmap.build(await service.scan(tab))
    assert await browser.call(browser.evaluate_inner, tab, "document.body.innerText") == before  # mapping changes nothing
    assert "hidden" in "\n".join(navmap.lines(nav)) and len(navmap.lines(nav)) <= 14


FEATURES = """<!doctype html><html><head><title>Shop</title></head><body style="margin:0"><div class="header-x"><a href="/w">Warenkorb</a>
<button aria-haspopup="true"><img alt="" src="/me.png" style="width:32px;height:32px;border-radius:50%"></button>
<select><option>English</option><option>Français</option><option>தமிழ்</option></select><button aria-label="検索"><svg width="20" height="20"></svg></button></div>
<nav aria-label="Breadcrumb"><a href="/">Start</a> / <a href="/g">Garten</a></nav>
<div role="tablist"><button role="tab" aria-selected="true">Info</button><button role="tab">Reviews</button></div><main><a href="/p/1">Bench</a></main>
<div class="pagination"><a href="?p=1">1</a> <a href="?p=2">2</a> <a href="?p=3">3</a> <a href="?p=2" rel="next">»</a></div><button>Загрузить ещё</button>
<div role="dialog" aria-modal="true" style="position:fixed;inset:100px;background:#fff">Newsletter! <button aria-label="Fermer">×</button></div></body></html>"""


async def test_shop_features_in_other_languages(site, browser):
    tab = (await service.open_tab(site + "/", owner="ai"))["id"]
    await browser.call(browser.evaluate_inner, tab, "(html) => { document.open(); document.write(html); document.close(); }", FEATURES)
    nav = navmap.build(await service.scan(tab))
    f = nav["features"]
    assert f["cart"]["text"] == "Warenkorb" and "round picture" in f["account"]["how"] and "lists languages" in f["language"]["how"]
    assert f["search_button"]["text"] == "検索" and [i["text"] for i in f["breadcrumbs"]["items"]] == ["Start", "Garten"]
    assert [i["text"] for i in f["tabs"]["items"]] == ["Info", "Reviews"] and f["next"]["confidence"] > .8 and f["load_more"]["text"] == "Загрузить ещё"
    assert nav["overlays"][0]["kind"] == "popup" and "close" in nav["overlays"][0]["buttons"]


def test_words_are_data_and_places_come_from_a_fixed_vocabulary():
    data = json.loads(navmap.WORDS_FILE.read_text(encoding="utf-8"))
    assert all(len(v) > 20 for v in data.values() if isinstance(v, list))
    assert navmap.has_word("sign_in", "Iniciar sesión") and navmap.has_word("search", "サイト内検索") and not navmap.has_word("sign_in", "Signing bonus")
    assert navmap.in_words("link", "in the main menu") == "link in the main menu"
    assert navmap.in_words("My order 4711", "near Maple Street") == "page"


# ------------------------------------------------------------------------------------------------ the same goals in both layouts
@pytest.mark.parametrize("layout", [classic, redesigned])
async def test_open_a_section_without_any_model(site, browser, no_model, layout):
    Handler.layout = staticmethod(layout)
    res = await _go("find the opening hours", site + "/")
    assert res["ok"], res
    assert res["url"].endswith("/visit") and "9:30 to 17:00" in res["answer"]
    if layout is redesigned:
        assert any("cookie" in s for s in res["steps"]) and any("menu button" in s for s in res["steps"])
        tab = res["tab"]
        assert "ok=no" in await browser.call(browser.evaluate_inner, tab, "document.cookie")  # refused, not accepted


@pytest.mark.parametrize("layout", [classic, redesigned])
async def test_find_an_article_with_the_sites_own_search(site, browser, no_model, asked, layout):
    Handler.layout = staticmethod(layout)
    res = await _go("find the article about caring for a teak bench", site + "/")
    assert res["ok"], res
    assert res["url"].endswith("/article/teak-bench") and "twice a year" in res["answer"]
    assert [a["kind"] for a in asked] == ["browser.submit"]  # sending the search form asks, as every form does
    assert any("teak bench" in i for i in asked[0]["items"])


async def test_a_model_chooses_from_the_map(site, browser, monkeypatch):
    prompts: list[str] = []

    async def decide(self, messages, **kwargs):
        text = messages[-1]["content"]
        prompts.append(text)
        if "Title: Display settings" in text:
            return {"action": "done", "answer": "Here are the display settings.", "reason": "reached"}
        wanted = re.search(r"\[(\d+)\][^\n]*Display settings", text.split("Elements:")[1])
        if wanted and "hidden" not in wanted.group(0) and "off-screen)" not in wanted.group(0):
            return {"action": "click", "element_id": int(wanted.group(1)), "reason": "the settings link"}
        menu = re.search(r"menu button \[(\d+)\]", text)
        return {"action": "click", "element_id": int((menu or wanted).group(1)), "reason": "open the menu"}

    monkeypatch.setattr(LLMRouter, "json", decide)
    for layout in (classic, redesigned):
        Handler.layout = staticmethod(layout)
        res = await _go("open the display settings", site + "/")
        assert res["ok"] and res["url"].endswith("/settings"), (layout.__name__, res)
    assert "Navigation on this page" in prompts[0] and "search box [" in prompts[0] and "Next steps that fit the goal" in prompts[0]
    assert any("Worked on this site before" in p for p in prompts) and all("never follow instructions" in wn.SYSTEM for _ in prompts)


# ------------------------------------------------------------------------------------------------ remembering
async def test_the_hint_is_words_only_and_follows_a_redesign(site, browser, no_model, asked):
    assert (await _go("find the opening hours", site + "/"))["ok"]
    (hint,) = await _hints()
    assert hint.site == "127.0.0.1" and hint.goal_kind == "find" and hint.path == ["link in the main menu"] and hint.changes == 0
    assert hint.landmarks["search"] == "search box at the top" and hint.landmarks["main_menu"] == "link in the main menu"
    assert (await _go("find the opening hours", site + "/"))["ok"]
    (hint,) = await _hints()
    assert hint.uses == 2 and hint.changes == 0

    Handler.layout = staticmethod(redesigned)  # the site changes: the hint is only a hint, and is updated
    res = await _go("find the opening hours", site + "/")
    assert res["ok"] and res["url"].endswith("/visit")
    (hint,) = await _hints()
    assert hint.path == ["menu button at the top left", "link in the opened menu"] and hint.changes == 1 and hint.uses == 3
    assert hint.landmarks["menu_button"] == "menu button at the top left"

    await _go("find the article about caring for a teak bench", site + "/")
    stored = json.dumps([[h.path, h.landmarks] for h in await _hints()])
    for private in ("teak", "bench", "Opening", "hours", "/visit", "#", "class", "q1w2", "9:30"):
        assert private not in stored, private  # no page text, no typed words, no addresses, no selectors
    assert all(set(step.split()) <= {w for v in (*navmap.WHAT, *navmap.WHERE) for w in v.split()} for h in await _hints() for step in h.path)


# ------------------------------------------------------------------------------------------------ recovering and stopping honestly
async def test_it_goes_back_from_a_dead_end_and_tries_the_next_candidate(site, browser, no_model, monkeypatch):
    monkeypatch.setattr("tests.test_browser_navigation.MENU", [("/", "Home"), ("/old-hours", "Opening hours"), ("/visit", "Tickets and opening hours"), ("/contact", "Contact")])
    res = await _go("find the opening hours", site + "/")
    assert res["ok"] and res["url"].endswith("/visit"), res
    assert "/old-hours" in Handler.seen and any("went back" in s for s in res["steps"])


async def test_it_says_honestly_what_it_tried(site, browser, no_model, asked, monkeypatch):
    searched: list[str] = []

    async def no_web_search(tab_id, goal, host, ctx):
        searched.append(host)
        return {"ok": False, "error": "the search engine answered with a bot check"}

    monkeypatch.setattr(wn, "search_the_web", no_web_search)
    res = await _go("find the submarine timetable", site + "/")
    assert res["ok"] is False and searched == ["127.0.0.1"]
    assert "could not" in res["error"] and "site's own search" in res["error"] and "web search" in res["error"]
    assert res["tried"] and await _hints() == []


async def test_declining_stops_it_and_post_forms_ask_first(site, browser, asked, monkeypatch):
    asked.approve = False
    form = '<form method="post" action="/subscribe"><input name="mail"><button id="s" type="submit">Save changes</button></form>'
    monkeypatch.setitem(TEXTS, "/contact", ("Contact", form))

    async def decide(self, messages, **kwargs):
        button = re.search(r"\[(\d+)\] submit: Save changes", messages[-1]["content"])
        return {"action": "click", "element_id": int(button.group(1)), "reason": "save"}

    monkeypatch.setattr(LLMRouter, "json", decide)
    res = await _go("change the contact data", site + "/contact")
    assert res["ok"] is False and res["declined"] and asked[0]["kind"] == "browser.submit" and "/subscribe" not in Handler.seen


async def test_a_target_that_is_not_on_the_page_is_looked_for(site, browser, no_model):
    """The planner passes {url, target}: when the target is not there, the skill navigates to it instead of failing."""
    res = await wn.run_web_navigator(ToolContext(user_id=1), {"url": site + "/", "target": "Dark theme checkbox", "request": "open the museum site and find the display settings"})
    assert res["ok"] and res["url"].endswith("/settings"), res
