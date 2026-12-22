"""Built-in browser settings and signals without a browser: search engines (per-user setting, address bar), honest
bot-block detection (URL / title / status / page markers) and the AI's "blocked" results, "Open in my browser"
through the extension, and the persistent profile folder that must never be served or browsable."""

# ruff: noqa: E501 - long assertion lines
from __future__ import annotations

from pathlib import Path

import pytest

from app.services.browser import blockpage, engines, netguard, service
from tests.conftest import api_headers


# ---------------------------------------------------------------------------------------------- engines
@pytest.mark.parametrize("key,prefix", [("bing", "https://www.bing.com/search?q="),
                                        ("brave", "https://search.brave.com/search?q="),
                                        ("duckduckgo", "https://duckduckgo.com/?q="),
                                        ("google", "https://www.google.com/search?q="),
                                        ("startpage", "https://www.startpage.com/do/search?q=")])
def test_the_address_bar_searches_with_the_chosen_engine(key, prefix):
    url = netguard.normalize_user_input("how to upload a folder", key)
    assert url == prefix + "how+to+upload+a+folder"
    assert engines.engine_of(url) == key and engines.query_of(url) == "how to upload a folder"
    assert netguard.normalize_user_input("example.com/path", key) == "https://example.com/path"  # addresses stay
    assert netguard.normalize_user_input("example.com", key, search=True) == prefix + "example.com"  # forced search


def test_engine_helpers():
    assert engines.DEFAULT_ENGINE in engines.ENGINES
    assert netguard.normalize_user_input("plain words").startswith(engines.ENGINES[engines.DEFAULT_ENGINE].template.split("{q}")[0])
    assert engines.normalize_engine("BING") == "bing" and engines.normalize_engine("altavista") == engines.DEFAULT_ENGINE
    assert engines.query_of("https://www.startpage.com/sp/search?query=a+b") == "a b"
    assert engines.query_of("https://www.google.com/maps") is None and engines.query_of("https://example.com/?q=x") is None
    assert {e["key"] for e in engines.public_list()} == set(engines.ENGINES)


# ---------------------------------------------------------------------------------------------- block detection
@pytest.mark.parametrize("url,status,title,signal", [
    ("https://duckduckgo.com/static-pages/home-error/418.html?bno=84f2", 200, "DuckDuckGo - Protection. Privacy. Peace of mind.", "url"),
    ("https://www.google.com/sorry/index?continue=https://www.google.com/search%3Fq%3Dx", 429, "https://www.google.com/search?q=x", "url"),
    ("https://cdn.startpage.com/sp/cdn/error-pages/blocked.html", 200, "Access Denied - Startpage", "url"),
    ("https://example.com/cdn-cgi/challenge-platform/h/b/orchestrate", 403, "", "url"),
    ("https://shop.example.com/item", 403, "Just a moment...", "title"),
    ("https://search.brave.com/search?q=x", 200, "Captcha - Brave Search", "title"),
    ("https://news.example.com/", 200, "Verify you are human", "title"),
    ("https://cdn.example.com/a", 403, "Access Denied", "status+title"),
    ("https://api.example.com/a", 429, "Slow down", "status"),
])
def test_block_pages_are_recognised(url, status, title, signal):
    found = blockpage.detect(url, status=status, title=title)
    assert found is not None and found["signal"] == signal


@pytest.mark.parametrize("url,status,title", [
    ("https://en.wikipedia.org/wiki/CAPTCHA", 200, "CAPTCHA - Wikipedia"),  # an article ABOUT captchas
    ("https://example.com/private", 403, "403 Forbidden"),  # a plain permission error is not a bot block
    ("https://duckduckgo.com/?q=x", 200, "x at DuckDuckGo"),
    ("https://www.bing.com/search?q=x", 200, "x - Search"),
    ("about:blank", None, "Just a moment..."),
])
def test_normal_pages_are_not_blocks(url, status, title):
    assert blockpage.detect(url, status=status, title=title) is None


def test_in_page_markers_and_the_intended_page():
    found = blockpage.detect("https://duckduckgo.com/?q=open+source", status=200, title="open source at DuckDuckGo",
                             marker="DuckDuckGo's bot challenge")
    assert found["signal"] == "page"
    assert "anomaly-modal" in blockpage.MARKER_JS and "bots use duckduckgo too" in blockpage.MARKER_JS
    sorry = "https://www.google.com/sorry/index?continue=https://www.google.com/search%3Fq%3Delvin&q=abc"
    assert blockpage.intended_url(sorry) == "https://www.google.com/search?q=elvin"  # Google says where it was going
    block = "https://duckduckgo.com/static-pages/home-error/418.html"
    assert blockpage.intended_url(block, ["https://duckduckgo.com/?q=a", block]) == "https://duckduckgo.com/?q=a"
    assert blockpage.intended_url(block, None, "https://duckduckgo.com/?q=b") == "https://duckduckgo.com/?q=b"
    assert blockpage.intended_url(block, None, "https://other.example.org/") == block  # another site: not it
    described = blockpage.describe({**found, "url": "https://duckduckgo.com/?q=open+source",
                                    "intended_url": "https://duckduckgo.com/?q=open+source"})
    assert described["query"] == "open source" and described["engine"] == "duckduckgo" and described["is_search"]
    assert "blocks automated browsers" in blockpage.message(described)


async def test_the_ai_never_gets_a_block_page_as_content(monkeypatch):
    block = blockpage.describe({"reason": "a captcha", "signal": "title", "host": "example.com",
                                "url": "https://example.com/", "intended_url": "https://example.com/"})

    async def blocked(tab_id):
        return block

    async def clear(tab_id):
        return None

    monkeypatch.setattr(service, "site_block", blocked)
    res = await service.with_block_signal({"ok": True, "text": "Verify you are human", "elements": [1], "url": "u",
                                           "tab": "t1"}, "t1")
    assert res["ok"] is False and res["blocked"] is True and res["action_done"] is True
    assert "text" not in res and "elements" not in res and res["url"] == "u"
    assert "duckduckgo" in res["other_engines"] and "blocks automated browsers" in res["error"]
    monkeypatch.setattr(service, "site_block", clear)
    assert await service.with_block_signal({"ok": True, "text": "fine"}, "t1") == {"ok": True, "text": "fine"}


async def test_web_fetch_reports_blocks_instead_of_returning_them(monkeypatch):
    from app.services import safe_http
    from app.services.browser import websearch

    async def challenge(url, **kwargs):
        return safe_http.SafeResponse(403, {"content-type": "text/html"},
                                      b"<html><head><title>Just a moment...</title></head><body>checking</body></html>", url)

    monkeypatch.setattr(websearch, "safe_get", challenge)
    res = await websearch.web_fetch("https://shop.example.com/item")
    assert res["ok"] is False and res["blocked"] is True and "text" not in res
    assert res["bot_block"]["reason"] == "a Cloudflare challenge"

    async def article(url, **kwargs):
        return safe_http.SafeResponse(200, {"content-type": "text/html"},
                                      b"<html><head><title>CAPTCHA - Wikipedia</title></head><body><p>About captchas.</p></body></html>", url)

    monkeypatch.setattr(websearch, "safe_get", article)
    res = await websearch.web_fetch("https://en.wikipedia.org/wiki/CAPTCHA")
    assert res["ok"] is True and "blocked" not in res


# ---------------------------------------------------------------------------------------------- settings (per user)
def test_search_engine_setting_is_saved_per_user(auth_client):
    h = api_headers(auth_client)
    got = auth_client.get("/api/browser/settings", headers=h).json()
    assert got["search_engine"] == engines.DEFAULT_ENGINE and {e["key"] for e in got["engines"]} == set(engines.ENGINES)
    r = auth_client.patch("/api/browser/settings", json={"search_engine": "brave"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["search_engine"] == "brave"
    assert auth_client.get("/api/browser/settings", headers=h).json()["search_engine"] == "brave"
    bad = auth_client.patch("/api/browser/settings", json={"search_engine": "altavista"}, headers=api_headers(auth_client))
    assert bad.status_code == 422
    html = auth_client.get("/browser", headers={"accept": "text/html"}).text
    assert 'data-engine="brave"' in html and "Search Brave Search or enter an address" in html
    assert 'id="bv-botblock"' in html and "This site blocks automated browsers." in html and 'id="bv-newprivate"' in html
    # the other preferences are untouched, and the theme endpoint keeps the browser setting
    prefs = auth_client.patch("/api/settings/prefs", json={"theme": "light"}, headers=api_headers(auth_client))
    assert prefs.status_code == 200
    assert auth_client.get("/api/browser/settings", headers=h).json()["search_engine"] == "brave"
    auth_client.patch("/api/browser/settings", json={"search_engine": engines.DEFAULT_ENGINE}, headers=api_headers(auth_client))


def test_prefs_of_ignores_unknown_values():
    from types import SimpleNamespace

    assert service.prefs_of(SimpleNamespace(prefs={"browser": {"search_engine": "nope"}}))["search_engine"] == engines.DEFAULT_ENGINE
    assert service.prefs_of(SimpleNamespace(prefs={}))["search_engine"] == engines.DEFAULT_ENGINE
    assert service.prefs_of(SimpleNamespace(prefs=None))["search_engine"] == engines.DEFAULT_ENGINE


def test_navigate_validates_the_engine(auth_client):
    r = auth_client.post("/api/browser/tabs/deadbeef00/navigate", json={"url": "words", "engine": "altavista"},
                         headers=api_headers(auth_client))
    assert r.status_code == 422


async def test_the_users_engine_is_used_for_searches(monkeypatch):
    async def bing(user_id):
        return "bing"

    async def vetted(url):
        return url

    monkeypatch.setattr(service, "search_engine_for", bing)
    monkeypatch.setattr(netguard, "check_navigation", vetted)
    assert (await service.check_url("open source browser")).startswith("https://www.bing.com/search?q=open+source")
    assert await service.check_url("https://example.org/x") == "https://example.org/x"
    assert (await service.check_url("example.org", engine="google", search=True)).startswith("https://www.google.com/search?q=example.org")


# ---------------------------------------------------------------------------------------------- open in my browser
def test_open_external_without_an_extension_falls_back_to_a_link(auth_client):
    r = auth_client.post("/api/browser/open-external", json={"url": "https://duckduckgo.com/?q=x"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["offline"] is True
    assert r.json()["url"] == "https://duckduckgo.com/?q=x"
    bad = auth_client.post("/api/browser/open-external", json={"url": "javascript:alert(1)"}, headers=api_headers(auth_client))
    assert bad.status_code in (400, 422)


def test_open_external_uses_an_online_extension(auth_client, monkeypatch):
    import asyncio

    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.services.browser import extension_bridge

    async def seed():
        async with get_sessionmaker()() as db:
            dev = Device(name="My Edge", kind="extension", token_hash="0" * 64)
            db.add(dev)
            await db.commit()
            return dev.id

    device_id = asyncio.run(seed())
    sent: list[tuple] = []

    async def fake_send(dev_id, action, args=None, *, timeout=30.0):
        sent.append((dev_id, action, extension_bridge.validate(action, args)))
        return {"ok": True, "result": {"tab_id": 7}}

    monkeypatch.setattr(extension_bridge, "device_online", lambda dev_id: dev_id == device_id)
    monkeypatch.setattr(extension_bridge, "send_command", fake_send)
    r = auth_client.post("/api/browser/open-external", json={"url": "https://duckduckgo.com/?q=elvin"},
                         headers=api_headers(auth_client))
    assert r.json()["ok"] is True and r.json()["via"] == "extension" and r.json()["device"] == "My Edge"
    assert sent == [(device_id, "tab.open", {"url": "https://duckduckgo.com/?q=elvin", "active": True})]
    from app.core.config import get_settings

    own = auth_client.post("/api/browser/open-external", json={"url": f"http://127.0.0.1:{get_settings().PORT}/vault"},
                           headers=api_headers(auth_client))
    assert own.status_code == 400 and len(sent) == 1  # the app's own pages are never opened by the extension


# ---------------------------------------------------------------------------------------------- the profile folder
def test_the_profile_folder_is_never_served_or_browsable(auth_client, monkeypatch):
    from app.core.config import get_settings
    from app.services import workspace
    from app.services.browser import runtime

    settings = get_settings()
    root = runtime.profile_root()
    assert root == (settings.DATA_DIR / "browser" / "profile").resolve()
    folder = runtime.profile_dir("chromium")
    assert folder is not None and folder.is_dir() and runtime.profile_exposure(folder) is None
    ws = workspace.root()
    assert ws not in folder.parents and Path(settings.STATIC_DIR).resolve() not in folder.parents
    for rel in ("../browser/profile/chromium/Default/Cookies", "..\\browser\\profile", "/browser/profile"):
        with pytest.raises(workspace.PathRejected):
            workspace.resolve(rel)
    # the file manager / static routes cannot reach it
    h = api_headers(auth_client)
    assert auth_client.get("/static/../data/browser/profile/chromium/Local%20State", headers=h).status_code == 404
    # a profile inside a served folder is refused (cookies would be downloadable): a temporary profile is used
    assert runtime.profile_exposure(ws / "browser" / "profile") is not None
    monkeypatch.setattr(settings, "EXTRA_STATIC_DIRS", [f"leak=/leak|{settings.DATA_DIR}"])
    assert runtime.profile_exposure(folder) is not None and runtime.profile_dir("chromium") is None
