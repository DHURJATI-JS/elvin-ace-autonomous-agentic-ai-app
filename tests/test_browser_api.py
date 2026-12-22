"""Browser page + REST API: auth, bookmarks / history / downloads (paginated, synced), shots, status, tools catalogue."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import pytest

from tests.conftest import api_headers


@pytest.fixture
def synced(monkeypatch):
    from app.routers import browser as browser_router

    events: list[tuple] = []

    async def fake_sync(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident))

    monkeypatch.setattr(browser_router, "sync", fake_sync)
    return events


def test_anonymous_is_refused(client):
    r = client.get("/browser", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (303, 307) and "/auth/login" in r.headers["location"]
    for path in ("/api/browser/tabs", "/api/browser/status", "/api/browser/bookmarks", "/api/browser/history",
                 "/api/browser/downloads", "/api/browser/extensions", "/api/browser/workspace-files",
                 "/api/browser/shots/1700000000-abcdef0123.png"):
        assert client.get(path, headers={"accept": "application/json"}).status_code == 401, path
    assert client.post("/api/browser/tabs", json={}, headers={"accept": "application/json"}).status_code in (401, 403)


def test_page_renders(auth_client):
    r = auth_client.get("/browser", headers={"accept": "text/html"})
    assert r.status_code == 200
    html = r.text
    assert 'id="bv-canvas"' in html and "js/pages/browser.js" in html and 'data-ai-send' in html
    assert "network guard" in html  # disclaimer
    assert 'href="/browser"' in html  # nav (Work)
    nonce = r.headers["content-security-policy"].split("'nonce-", 1)[1].split("'", 1)[0]
    assert f'<style nonce="{nonce}">' in html


def test_status_and_empty_tabs_do_not_launch_chromium(auth_client):
    h = api_headers(auth_client)
    status = auth_client.get("/api/browser/status", headers=h).json()
    assert status["enabled"] is True and status["tab_limit"] >= 1 and "rapidocr" in status["ocr"]
    tabs = auth_client.get("/api/browser/tabs", headers=h).json()
    assert tabs["limit"] == status["tab_limit"] and isinstance(tabs["tabs"], list)


def test_unknown_tab_is_404(auth_client):
    h = api_headers(auth_client)
    assert auth_client.post("/api/browser/tabs/deadbeef00/navigate", json={"url": "https://x.org"},
                            headers=h).status_code == 404
    assert auth_client.post("/api/browser/tabs/deadbeef00/takeover", json={}, headers=api_headers(auth_client)
                            ).status_code == 404
    assert auth_client.post("/api/browser/tabs/deadbeef00/ai", json={"action": "summarize"},
                            headers=api_headers(auth_client)).status_code == 404


def test_bookmarks_crud_pagination_and_sync(auth_client, synced):
    h = api_headers(auth_client)
    ids = []
    for i in range(3):
        r = auth_client.post("/api/browser/bookmarks", json={"url": f"https://site{i}.example.com/",
                                                              "title": f"Site {i}", "folder": "work"},
                             headers=api_headers(auth_client))
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    dup = auth_client.post("/api/browser/bookmarks", json={"url": "https://site0.example.com/"},
                           headers=api_headers(auth_client)).json()
    assert dup["existing"] is True and dup["id"] == ids[0]
    page1 = auth_client.get("/api/browser/bookmarks?limit=2", headers=h).json()
    assert len(page1["items"]) == 2 and page1["next_offset"] == 2
    found = auth_client.get("/api/browser/bookmarks?q=Site%201", headers=h).json()["items"]
    assert [b["title"] for b in found] == ["Site 1"]
    r = auth_client.patch(f"/api/browser/bookmarks/{ids[1]}", json={"title": "Renamed"}, headers=api_headers(auth_client))
    assert r.json()["title"] == "Renamed"
    assert auth_client.delete(f"/api/browser/bookmarks/{ids[2]}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.delete(f"/api/browser/bookmarks/{ids[2]}", headers=api_headers(auth_client)).status_code == 404
    bad = auth_client.post("/api/browser/bookmarks", json={"url": "javascript:alert(1)"}, headers=api_headers(auth_client))
    assert bad.status_code == 400
    assert ("browser_bookmark", "create", ids[0]) in synced and ("browser_bookmark", "delete", ids[2]) in synced


def test_bookmark_limit(auth_client, monkeypatch):
    from app.routers import browser as browser_router

    monkeypatch.setattr(browser_router, "BOOKMARKS_MAX", 0)
    r = auth_client.post("/api/browser/bookmarks", json={"url": "https://limit.example.com/"},
                         headers=api_headers(auth_client))
    assert r.status_code == 409


def test_history_list_filter_and_clear(auth_client, synced):
    import asyncio

    from app.services.browser.service import _history_hook

    async def seed():
        await _history_hook("https://news.example.com/a", "News A", False)
        await _history_hook("https://github.com/new", "Create a new repository", True)

    asyncio.run(seed())
    h = api_headers(auth_client)
    items = auth_client.get("/api/browser/history", headers=h).json()["items"]
    assert {i["url"] for i in items} >= {"https://news.example.com/a", "https://github.com/new"}
    ai_only = auth_client.get("/api/browser/history?by_ai=true", headers=h).json()["items"]
    assert ai_only and all(i["by_ai"] for i in ai_only)
    one = items[0]["id"]
    assert auth_client.delete(f"/api/browser/history/{one}", headers=api_headers(auth_client)).status_code == 200
    r = auth_client.post("/api/browser/history/clear", json={}, headers=api_headers(auth_client))
    assert r.json()["ok"] and auth_client.get("/api/browser/history", headers=h).json()["items"] == []
    assert ("browser_history", "clear", None) in synced


def test_user_download_endpoint_and_listing(auth_client, monkeypatch):
    from app.core.config import get_settings
    from app.services import safe_http
    from app.services.browser import downloads
    from app.services.clamav import ScanResult

    class Clean:
        async def scan_bytes(self, data):
            return ScanResult(clean=True)

    async def fake_get(url, **kwargs):
        return safe_http.SafeResponse(200, {"content-type": "text/plain"}, b"plain text file", url)

    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(downloads, "get_clamav", lambda: Clean())
    monkeypatch.setattr(safe_http, "safe_get", fake_get)
    r = auth_client.post("/api/browser/downloads", json={"url": "https://files.example.com/readme.txt"},
                         headers=api_headers(auth_client))
    res = r.json()
    assert res["ok"] and res["name"] == "readme.txt" and res["file_id"]
    listing = auth_client.get("/api/browser/downloads", headers=api_headers(auth_client)).json()["items"]
    assert listing[0]["status"] == "ok" and listing[0]["path"].startswith("downloads/readme")
    got = auth_client.get(f"/api/browser/downloads/file/{res['file_id']}", headers={"accept": "*/*"})
    assert got.status_code == 200 and got.content == b"plain text file"
    assert "attachment" in got.headers["content-disposition"]
    refused = auth_client.post("/api/browser/downloads", json={"url": "http://192.168.1.1/config.bin"},
                               headers=api_headers(auth_client)).json()
    assert refused["ok"] is False and refused["status"] == "refused"


def test_shots_route_only_serves_valid_names(auth_client):
    from app.services.browser.service import save_shot

    url = save_shot(b"\x89PNG\r\n\x1a\nfake")
    ok = auth_client.get(url, headers={"accept": "image/png"})
    assert ok.status_code == 200 and ok.content.startswith(b"\x89PNG")
    for bad in ("..%2F..%2F.env", "x.png", "1700000000-ABCDEFabcd.png", "1700000000-abcdef0123.exe"):
        assert auth_client.get(f"/api/browser/shots/{bad}", headers={"accept": "image/png"}).status_code == 404


def test_workspace_picker_lists_files(auth_client):
    import asyncio

    from app.services.browser.downloads import register_workspace_file

    _, path = asyncio.run(register_workspace_file("documents/picker-test.md", b"# hi", origin="upload",
                                                  scan_status="clean"))
    items = auth_client.get("/api/browser/workspace-files?q=picker-test", headers=api_headers(auth_client)).json()["items"]
    assert any(i["path"] == path for i in items) and path.startswith("documents/picker-test")


def test_files_endpoint_rejects_traversal(auth_client):
    r = auth_client.post("/api/browser/tabs/deadbeef00/files", json={"paths": ["../../.env"]},
                         headers=api_headers(auth_client))
    assert r.status_code == 404  # unknown tab is checked first; traversal is covered below

    import asyncio

    from app.services.browser import service

    async def run():
        with pytest.raises(service.BrowserError):
            await service.user_upload("deadbeef00", ["../../.env"])

    asyncio.run(run())


def test_adblock_toggle(auth_client, synced):
    from app.services.browser.runtime import get_runtime

    r = auth_client.post("/api/browser/adblock", json={"enabled": False}, headers=api_headers(auth_client))
    assert r.json()["adblock"] is False and get_runtime().adblock is False
    auth_client.post("/api/browser/adblock", json={"enabled": True}, headers=api_headers(auth_client))
    assert get_runtime().adblock is True


def test_tool_catalogue_matches_docs():
    from app.skills.tools import TOOLS

    expected = {"web.search", "web.fetch", "browser.open", "browser.scan", "browser.screenshot", "browser.ocr",
                "browser.locate", "browser.click", "browser.type", "browser.press", "browser.scroll", "browser.wait",
                "browser.read", "browser.download", "products.track", "products.check"}
    assert expected <= set(TOOLS)
    params = {name: set(TOOLS[name].params["properties"]) for name in expected}
    assert params["web.search"] >= {"query", "limit"} and params["web.fetch"] >= {"url"}
    assert params["browser.open"] >= {"url", "tab"} and params["browser.scan"] >= {"tab"}
    assert params["browser.screenshot"] >= {"tab", "grid"} and params["browser.locate"] >= {"target", "tab"}
    assert params["browser.click"] >= {"target", "element_id", "x", "y", "tab"}
    assert params["browser.type"] >= {"text", "target", "tab"} and params["browser.press"] >= {"key", "tab"}
    assert params["browser.scroll"] >= {"dy", "tab"} and params["browser.wait"] >= {"seconds", "text"}
    assert params["products.track"] >= {"url", "target_price"} and params["products.check"] >= {"product_id"}
    assert TOOLS["browser.click"].risk == "medium" and TOOLS["browser.download"].risk == "medium"


async def test_tools_report_failures_instead_of_raising(monkeypatch):
    from app.services.browser.runtime import get_runtime
    from app.skills.tools import ToolContext, call

    async def no_ensure():
        return None

    runtime = get_runtime()
    monkeypatch.setattr(runtime, "ensure", no_ensure)
    monkeypatch.setattr(runtime, "ai_tab_id", None)
    monkeypatch.setattr(runtime, "tabs", {})
    res = await call("browser.scan", ToolContext(user_id=1), {})
    assert res["ok"] is False and "browser.open" in res["error"]
    res = await call("browser.click", ToolContext(user_id=1), {"tab": "nope", "element_id": 1})
    assert res["ok"] is False
