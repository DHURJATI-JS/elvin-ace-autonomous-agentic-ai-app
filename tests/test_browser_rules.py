"""Hidden elements and focus mode of the built-in browser: the selector sanitiser and builder, the rules API, the focus
settings and - in a real Chromium on pages served by the test itself, never the live app's browser - that the rules
apply in every tab as soon as a page loads, under a strict content security policy, and follow every change at once.

Loopback is allow-listed for the fixture port ONLY (netguard.allow_loopback_for_tests, refused outside APP_ENV=test).
"""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.browser_models import ElementRule
from app.services.browser import element_blocker, engines, netguard, page_rules, selectors, service
from app.services.browser.runtime import get_runtime
from app.services.browser.selectors import SelectorRefused, sanitize
from tests.conftest import api_headers, run_db


# ------------------------------------------------------------------------------------------------ the sanitiser
@pytest.mark.parametrize("text,safe", [
    ("#promo", "#promo"), ("  .ad-box  ", ".ad-box"), ("DIV.card>p.note", "div.card > p.note"),
    ("ul li.item:nth-of-type(2)", "ul li.item:nth-of-type(2)"), ("a[href^='https://x.org/p']", 'a[href^="https://x.org/p"]'),
    (".card:has(> .ad)", ".card:has(> .ad)"), (".card:not(.keep)", ".card:not(.keep)"), ("li.x:nth-child( 2N + 1 )", "li.x:nth-child(2n+1)"),
    (r".a\:b", r".a\3a b"), (r"#\31 23", r"#\31 23"), ("x-foo[data-id=abc i]", 'x-foo[data-id="abc" i]')])
def test_plain_selectors_pass_in_canonical_form(text, safe):
    assert sanitize(text) == safe and sanitize(safe) == safe


@pytest.mark.parametrize("text", [
    "", "a{}", "#x } body { display: none", "#x} @import url(//evil.test)", "#x;color:red", "@media print", "#x/**/", "#x/*", "#x, .y",
    "#x<style>", "</style><script>alert(1)</script>", "#x::before", "#x:hover", "a[href=x", "a[href='x]", "#x\\", "#x\n{", "#x:not(", ".x)",
    "#x:has(body{})", "#x>>>.y", "a|b.c", ".x:nth-child(2n+1", "[style=expression(alert(1))]", "#x:is(.y)", "#x:url(javascript:1)",
    "#a .b .c .d .e .f .g .h .i .j .k .l .m", ".x" * 400, "[class]", "[class*='a']", "div:not(.x)", ":not(.x)", "div:has(.ad)",
    "div", "div > p:nth-child(3)", "*", "html", "body", "body.home", ":root", "#x ~ html", "head"])
def test_anything_else_is_refused(text):
    with pytest.raises(SelectorRefused):
        sanitize(text)


def test_odd_characters_stay_inside_their_string():
    nasty = "\"} body{display:none} </style>"
    safe = sanitize("div[aria-label='" + nasty + "']")
    css = page_rules.element_css(safe)
    assert not set('{}<>;') & set(safe) and safe.count('"') == 2
    assert css == safe + ":not(html):not(body){display:none!important}" and css.count("{") == css.count("}") == 1
    script = page_rules.script_for(page_rules.compile_rules([("example.com", safe), ("example.com", "#x{}")]))
    assert "</style" not in script and "#x{}" not in script  # a bad row (edited by hand) is skipped, not injected


# ------------------------------------------------------------------------------------------------ the builder
def node(tag, ident="", classes=(), nth=1, same=1, **attrs):
    return {"tag": tag, "id": ident, "classes": list(classes), "attrs": {k.replace("_", "-"): v for k, v in attrs.items()}, "nth": nth, "same": same}


def test_ids_and_stable_classes_come_first_and_positions_never_stand_alone():
    chain = [node("article", classes=["css-1q2w3e", "is-open", "mt-4", "feed-card"], nth=3, same=9), node("div", "feed"), node("main", classes=["layout"])]
    built = selectors.build(chain)
    assert built["this"][0] == "article.feed-card" and "#feed > article.feed-card:nth-of-type(3)" in built["this"]
    assert built["similar"][0] == "#feed article.feed-card" and "main.layout" not in built["similar"]
    assert selectors.build([node("div", "sidebar-promo", ["x1lliihq"])])["this"][0] == "#sidebar-promo"
    assert selectors.build([node("div", "radix-:r3:", data_testid="promo box")])["this"] == ['div[data-testid="promo box"]']
    assert selectors.build([node("div", "google_ads_iframe_98765")])["this"] == ['div[id^="google_ads_iframe_"]']
    every = [s for sels in built.values() for s in sels]
    assert all("css-1q2w3e" not in s and "is-open" not in s and "mt-4" not in s for s in every)
    assert all(any(mark in s for mark in "#.[") for s in every)
    assert selectors.build([node("p", nth=2, same=5), node("div", nth=4, same=8)]) == {"this": [], "similar": []}


@pytest.mark.parametrize("name,ok", [("ad-banner", True), ("AdSlot", True), ("card2", True), ("ytd-rich-item-renderer", True), ("css-1q2w3e", False),
                                     ("sc-bdVaJa", False), ("_3xK9z", False), ("x1lliihq", False), ("mt-4", False), ("md:flex", False), ("is-open", False), ("active", False)])
def test_which_classes_count_as_stable(name, ok):
    assert selectors.stable_class(name) is ok


def test_sites():
    assert selectors.normal_site("www.Example.com") == "example.com" and selectors.normal_site("bücher.example") == "xn--bcher-kva.example"
    assert [selectors.normal_site(bad) for bad in ("", "a b", "x/y", "-", "a..b", "{}")] == [""] * 6
    assert element_blocker.site_of("https://www.example.com/a") == "example.com" and element_blocker.site_of("about:blank") == ""


# ------------------------------------------------------------------------------------------------ focus rules (data)
def test_the_focus_rules_file_is_complete_and_plain_data():
    data = page_rules.catalog()
    assert data["version"] and "change their layout" in data["note"]
    assert {s["id"]: {f["id"] for f in s["features"]} for s in data["sites"]}.items() >= {
        "youtube": {"home_feed", "recommendations", "shorts", "comments", "end_screen", "autoplay"}}.items()
    assert {"instagram", "x", "facebook", "reddit"} <= {s["id"] for s in data["sites"]}
    for site in data["sites"]:
        assert site["hosts"] and all(selectors.normal_site(h) == h for h in site["hosts"])
        for f in site["features"]:
            assert f["name"] and f["help"] and (f.get("hide") or f.get("script") in page_rules.SCRIPTS)
            assert not any(c in s for s in f.get("hide", []) for c in "{};<"), f["id"]
            assert set(f) <= {"id", "name", "help", "path", "hide", "script", "default"}


def test_focus_state_and_compiling():
    off = page_rules.focus_state({})
    assert off["enabled"] is False and off["features"]["youtube.home_feed"] is True and off["features"]["youtube.comments"] is False
    assert page_rules.compile_rules([], off) == {"rules": [], "scripts": []}
    on = page_rules.focus_state({"browser": {"focus": {"enabled": True, "features": {"youtube.shorts": False, "nope": True, "x.trends": "yes"}}}})
    assert on["features"]["youtube.shorts"] is False and on["features"]["x.trends"] is True and "nope" not in on["features"]
    compiled = page_rules.compile_rules([("example.com", "#promo")], on)
    text = json.dumps(compiled)
    assert "ytd-reel-shelf-renderer" not in text and "shreddit-feed" in text and compiled["rules"][0]["h"] == ["example.com"]
    assert compiled["scripts"] == [{"h": ["youtube.com"], "n": "youtube_autoplay_off"}]
    assert page_rules.focus_state(None)["enabled"] is False and page_rules.focus_state({"browser": {"focus": "x"}})["enabled"] is False


# ------------------------------------------------------------------------------------------------ the API (no browser)
@pytest.fixture
def applied(monkeypatch):
    """The scripts given to the (stand-in) runtime, and an empty rules table."""
    scripts: list[str] = []

    async def set_page_script(script):
        scripts.append(script)

    monkeypatch.setattr(get_runtime(), "set_page_script", set_page_script)
    return scripts


@pytest.fixture
def clean_rules(auth_client):
    async def wipe(db):
        await db.execute(delete(ElementRule))
        await db.commit()

    run_db(auth_client, wipe)
    yield auth_client
    run_db(auth_client, wipe)


def test_rules_crud_undo_and_sync(clean_rules, applied, monkeypatch):
    from app.routers import browser as router

    events: list[tuple] = []

    async def fake_sync(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident))

    monkeypatch.setattr(router, "sync", fake_sync)
    c = clean_rules

    def call(method, path, **body):
        return c.request(method, f"/api/browser/element-rules{path}", json=body or None, headers=api_headers(c))

    first = call("POST", "", site="www.Example.com", selector="div.promo-box", label="Buy   now").json()
    assert first == {"id": first["id"], "site": "example.com", "selector": "div.promo-box", "label": "Buy now", "kind": "this", "enabled": True}
    assert '"example.com"' in applied[-1] and "div.promo-box:not(html)" in applied[-1]
    second = call("POST", "", site="example.com", selector=".card", kind="similar").json()
    other = call("POST", "", site="shop.example.org", selector="#ad").json()
    assert call("POST", "", site="example.com", selector="DIV.promo-box").json()["id"] == first["id"]  # the same rule, not a second one
    listed = call("GET", "?limit=2").json()
    assert [r["id"] for r in listed["items"]] == [second["id"], first["id"]] and listed["next_offset"] == 2
    assert listed["sites"] == [{"site": "example.com", "total": 2, "enabled": 2}, {"site": "shop.example.org", "total": 1, "enabled": 1}]
    assert [r["id"] for r in call("GET", "?site=shop.example.org").json()["items"]] == [other["id"]]

    assert call("PATCH", f"/{first['id']}", enabled=False).json()["enabled"] is False
    assert "div.promo-box" not in applied[-1] and ".card:not(html)" in applied[-1]
    assert call("PATCH", f"/{first['id']}", enabled="yes").status_code == 422
    undone = call("POST", "/undo?site=example.com").json()
    assert undone["removed"]["id"] == second["id"] and ".card:not(html)" not in applied[-1]
    assert call("DELETE", f"/{first['id']}").status_code == 200 and call("DELETE", f"/{first['id']}").status_code == 404
    assert call("POST", "/undo?site=example.com").status_code == 404
    assert {("browser_element_rule", "create", first["id"]), ("browser_element_rule", "update", first["id"]), ("browser_element_rule", "delete", second["id"])} <= set(events)
    for bad in ("#x{}", "body", "div", "#x, body"):
        assert call("POST", "", site="example.com", selector=bad).status_code == 422, bad
    assert call("POST", "", site="not a site", selector="#x").status_code == 422
    assert call("POST", "", tab="0123456789", selector="#x").status_code == 404


def test_rule_limits(clean_rules, applied, monkeypatch):
    monkeypatch.setitem(LIMITS, "element_rules_per_site", 1)

    def add(site, selector):
        return clean_rules.post("/api/browser/element-rules", json={"site": site, "selector": selector}, headers=api_headers(clean_rules)).status_code

    assert add("example.com", "#a") == 200 and add("example.com", "#b") == 409 and add("example.org", "#b") == 200
    monkeypatch.setitem(LIMITS, "element_rules_total", 2)
    assert add("example.net", "#c") == 409


def test_focus_settings_persist_and_apply(auth_client, applied):
    h = api_headers(auth_client)
    got = auth_client.get("/api/browser/settings", headers=h).json()
    assert got["focus"]["enabled"] is False and {s["id"] for s in got["focus_catalog"]["sites"]} >= {"youtube", "reddit"}
    r = auth_client.patch("/api/browser/settings", json={"focus": {"enabled": True, "features": {"youtube.comments": True}}}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["focus"]["features"]["youtube.comments"] is True
    assert "ytd-comments" in applied[-1] and "youtube_autoplay_off" in applied[-1]
    auth_client.patch("/api/browser/settings", json={"search_engine": "brave"}, headers=api_headers(auth_client))  # other settings stay
    again = auth_client.get("/api/browser/settings", headers=h).json()
    assert again["focus"]["enabled"] is True and again["focus"]["features"]["youtube.comments"] is True
    assert next(f for s in again["focus_catalog"]["sites"] for f in s["features"] if f["key"] == "youtube.comments")["on"] is True
    bad = auth_client.patch("/api/browser/settings", json={"focus": {"features": {"youtube.everything": True}}}, headers=api_headers(auth_client))
    assert bad.status_code == 422
    auth_client.patch("/api/browser/settings", json={"search_engine": engines.DEFAULT_ENGINE, "focus": {"enabled": False, "features": {"youtube.comments": False}}}, headers=api_headers(auth_client))
    assert "ytd-comments" not in applied[-1]


def test_anonymous_is_refused(client):
    for path in ("/api/browser/element-rules", "/api/browser/chats/1/references"):
        assert client.get(path, headers={"accept": "application/json"}).status_code == 401, path
    assert client.post("/api/browser/tabs/ab12cd34ef/pick", json={"x": 1, "y": 1}, headers={"accept": "application/json"}).status_code in (401, 403)


# ------------------------------------------------------------------------------------------------ in a real browser
PAGE = """<!doctype html><html><head><title>Shop</title></head><body style="margin:0;font:16px Arial">
<div id="top" style="height:60px">Header</div>
<div class="css-1a2b3c promo-box" style="height:100px;background:#fee"><span>Buy now</span></div>
<div id="feed"><div class="css-9z8y7x card" style="height:80px">One</div><div class="css-9z8y7x card" style="height:80px">Two</div>
<div class="css-9z8y7x card" style="height:80px">Three</div></div><div style="height:40px"><p style="margin:0">Nameless</p></div>
<script>
window.seen = [];
new PerformanceObserver(() => {}).observe({ entryTypes: ['paint'] });
document.addEventListener('DOMContentLoaded', () => seen.push(getComputedStyle(document.querySelector('.promo-box')).display));
seen.push(getComputedStyle(document.querySelector('.promo-box')).display);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'self'; style-src-attr 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    with netguard.allow_loopback_for_tests(port):
        yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture
async def browser(site):
    from app.db.init_db import create_all

    await create_all()
    async with get_sessionmaker()() as db:
        await db.execute(delete(ElementRule))
        await db.commit()
    runtime = get_runtime()
    await page_rules.refresh()
    yield runtime
    for tab_id in list(runtime.tabs):
        await runtime.close_tab(tab_id)
    async with get_sessionmaker()() as db:
        await db.execute(delete(ElementRule))
        await db.commit()
    await page_rules.refresh()
    await runtime.drain_hooks()


async def _shown(browser, tab_id, selector):
    return await browser.call(browser.evaluate_inner, tab_id, "(s) => [...document.querySelectorAll(s)].map((e) => getComputedStyle(e).display !== 'none')", selector)


async def _save(site_name, selector, kind="this"):
    async with get_sessionmaker()() as db:
        rule = await element_blocker.add_rule(db, site_name, selector, kind=kind)
        await db.commit()
        rule_id = rule.id
    await page_rules.refresh()
    return rule_id


async def test_pick_hide_undo_and_every_tab(site, browser):
    tab = (await service.open_tab(f"{site}/a"))["id"]
    found = await element_blocker.pick(tab, 30, 69)  # the text inside the promo box
    assert found["element"]["tag"] == "span" and found["element"]["text"] == "Buy now" and found["site"] == "127.0.0.1"
    box = await element_blocker.pick(tab, 30, 69, up=1)  # "Larger"
    assert box["this"]["selector"] == "div.promo-box" and box["this"]["count"] == 1 and box["this"]["boxes"] == [[0, 60, 1280, 100]]
    card = await element_blocker.pick(tab, 30, 200)
    assert card["this"]["count"] == 1 and "nth-of-type(1)" in card["this"]["selector"] and "#feed" in card["this"]["selector"]
    assert card["similar"]["count"] == 3 and len(card["similar"]["boxes"]) == 3 and "css-9z8y7x" not in str(card)
    nameless = await element_blocker.pick(tab, 30, 410)
    assert nameless["element"]["text"] == "Nameless" and nameless["this"] is None and "Larger" in nameless["note"]

    other = (await service.open_tab(f"{site}/b"))["id"]
    await _save(box["site"], box["this"]["selector"])  # open pages change at once, without a reload
    assert await _shown(browser, tab, ".promo-box") == [False] and await _shown(browser, other, ".promo-box") == [False]
    await service.navigate(tab, f"{site}/c")  # ... and a new page is already without it when its own script first looks
    assert await browser.call(browser.evaluate_inner, tab, "window.seen") == ["none", "none"]
    fresh = (await service.open_tab(f"{site}/d"))["id"]
    assert await _shown(browser, fresh, ".promo-box") == [False]
    rule_id = await _save(card["site"], card["similar"]["selector"], "similar")
    assert await _shown(browser, fresh, ".card") == [False, False, False]
    assert await browser.call(browser.evaluate_inner, fresh, "typeof globalThis.__elvinPageRules") == "undefined"  # the page cannot see the rules
    async with get_sessionmaker()() as db:
        await db.delete(await db.get(ElementRule, rule_id))
        await db.commit()
    await page_rules.refresh()
    assert await _shown(browser, fresh, ".card") == [True, True, True] and await _shown(browser, fresh, ".promo-box") == [False]


async def test_rules_belong_to_their_site_and_survive_replaced_style_sheets(site, browser):
    await _save("example.com", "#top")
    await _save("127.0.0.1", ".promo-box")
    tab = (await service.open_tab(f"{site}/a"))["id"]
    assert await _shown(browser, tab, "#top") == [True] and await _shown(browser, tab, ".promo-box") == [False]
    await browser.call(browser.evaluate_inner, tab, "() => { document.adoptedStyleSheets = []; }")
    for _ in range(30):
        await asyncio.sleep(0.1)
        if await _shown(browser, tab, ".promo-box") == [False]:
            break
    assert await _shown(browser, tab, ".promo-box") == [False]


async def test_focus_rules_follow_the_path_and_their_switch(site, browser, monkeypatch):
    catalog = {"version": "t", "note": "n", "sites": [{"id": "t", "name": "T", "hosts": ["127.0.0.1"], "features": [
        {"id": "feed", "name": "Feed", "help": "h", "path": "^/$", "hide": ["#feed"]}, {"id": "top", "name": "Top", "help": "h", "hide": ["#top"]}]}]}
    monkeypatch.setattr(page_rules, "catalog", lambda: catalog)
    state = page_rules.focus_state({"browser": {"focus": {"enabled": True, "features": {"t.top": False}}}})
    await browser.set_page_script(page_rules.script_for(page_rules.compile_rules([], state)))
    tab = (await service.open_tab(f"{site}/"))["id"]
    assert await _shown(browser, tab, "#feed") == [False] and await _shown(browser, tab, "#top") == [True]
    await browser.call(browser.evaluate_inner, tab, "() => history.pushState(null, '', '/watch')")  # no page load: the address changed
    for _ in range(30):
        await asyncio.sleep(0.1)
        if await _shown(browser, tab, "#feed") == [True]:
            break
    assert await _shown(browser, tab, "#feed") == [True]
    state["features"]["t.top"] = True
    await browser.set_page_script(page_rules.script_for(page_rules.compile_rules([], state)))
    assert await _shown(browser, tab, "#top") == [False]
    await browser.set_page_script(page_rules.script_for(page_rules.compile_rules([], {**state, "enabled": False})))
    assert await _shown(browser, tab, "#top") == [True]


async def test_every_focus_selector_is_valid_css_and_autoplay_is_switched_off(site, browser):
    tab = (await service.open_tab(f"{site}/a"))["id"]
    every = [s for site_ in page_rules.catalog()["sites"] for f in site_["features"] for s in f.get("hide", [])]
    bad = await browser.call(browser.evaluate_inner, tab, "(list) => list.filter((s) => { try { document.querySelector(s); return false; } catch (e) { return true; } })", every)
    assert bad == [] and len(every) > 30
    await browser.call(browser.evaluate_inner, tab, """() => { const b = document.createElement('button'); b.className = 'ytp-autonav-toggle-button';
        b.setAttribute('aria-checked', 'true'); b.onclick = () => b.setAttribute('aria-checked', 'false'); document.body.append(b); }""")
    await browser.set_page_script(page_rules.script_for({"rules": [], "scripts": [{"h": ["127.0.0.1"], "n": "youtube_autoplay_off"}]}))
    assert await browser.call(browser.evaluate_inner, tab, "document.querySelector('.ytp-autonav-toggle-button').getAttribute('aria-checked')") == "false"


async def test_the_link_under_the_pointer_reaches_the_status_bar(site, browser, monkeypatch):
    events: list = []
    monkeypatch.setattr(browser, "emit", lambda event, data, room=None: events.append((event, data)))
    tab_id = (await service.open_tab(f"{site}/a"))["id"]
    browser.get_tab(tab_id).viewers.add("sid")
    await browser.call(browser.evaluate_inner, tab_id, "() => { document.querySelector('#top').innerHTML = '<a href=\"/next?x=1\" style=\"display:block;height:60px\"><b>Next</b></a>'; }")
    browser.post_input(tab_id, {"kind": "move", "x": 20, "y": 20})
    for _ in range(40):
        await asyncio.sleep(0.05)
        if any(e == "browser.hover" for e, _ in events):
            break
    assert ("browser.hover", {"tab": tab_id, "url": f"{site}/next?x=1"}) in events


async def test_the_ai_panel_reads_the_live_page_and_its_selection(site, browser):
    from app.services.browser import page_context

    tab = (await service.open_tab(f"{site}/a"))["id"]
    await browser.call(browser.evaluate_inner, tab, "() => getSelection().selectAllChildren(document.querySelector('.promo-box'))")
    snap = await page_context.capture(tab)
    assert (snap.url, snap.title, snap.selection) == (f"{site}/a", "Shop", "Buy now") and "Nameless" in snap.text
    private = (await service.open_tab(f"{site}/a", private=True))["id"]
    with pytest.raises(page_context.PageRefused, match="private tab"):
        await page_context.capture(private)


def test_prefs_of_includes_focus():
    assert service.prefs_of(SimpleNamespace(prefs=None))["focus"]["enabled"] is False
