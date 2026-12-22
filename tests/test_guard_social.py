"""Social-media guard: graceful "browser tools unavailable", chat-list parsing, scanning WhatsApp Web through (fake)
registry browser tools with wellbeing hiding + ONE batched platform-block approval, login detection (QR code),
sending only after approval with on-page verification and the daily limit, platform blocking as an approved job."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.productivity import AuditLog, SenderBlock
from app.services import guard
from app.services.productivity import addr_hash
from app.skills import tools as registry
from app.skills.handlers import social_guard
from app.skills.tools import Tool, ToolContext
from tests.conftest import api_headers, drain_jobs, login

CHAT_LIST = """Chats
Search or start a new chat
Mom
10:42
Are you coming for dinner on Sunday?
Unknown +44 7700 900123
09:15
Congratulations! You have won a prize. Send the processing fee via gift card to claim it
2
Alex
Yesterday
You're overreacting, that never happened. Don't tell anyone or you'll regret it.
Work group
Monday
You: see you tomorrow
"""
LOGIN_PAGE = "WhatsApp Web\nUse WhatsApp on your computer\nScan the QR code to log in"
BROWSER_TOOLS = ("browser.open", "browser.read", "browser.ocr", "browser.wait", "browser.type", "browser.click",
                 "browser.press", "browser.scan", "browser.locate", "browser.screenshot")
DEVICE_TOOLS = ("device.open_url", "device.command", "device.click_text", "device.type", "device.screenshot")


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


@pytest.fixture
def no_tools(monkeypatch):
    for name in (*BROWSER_TOOLS, *DEVICE_TOOLS):
        monkeypatch.delitem(registry.TOOLS, name, raising=False)


class FakeBrowser:
    """Registry tools that behave like the built-in browser on WhatsApp Web."""

    def __init__(self, page: str) -> None:
        self.page = page
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.typed: list[str] = []

    def install(self, monkeypatch) -> FakeBrowser:
        for name in BROWSER_TOOLS:
            monkeypatch.setitem(registry.TOOLS, name, Tool(name, "fake", self._fn(name),
                                                           {"type": "object", "properties": {}}))
        for name in DEVICE_TOOLS:
            monkeypatch.delitem(registry.TOOLS, name, raising=False)
        return self

    def _fn(self, name: str):
        async def fn(ctx: ToolContext, **args: Any) -> dict[str, Any]:
            self.calls.append((name, args))
            if name == "browser.read":
                return {"ok": True, "text": self.page, "note": "page DATA"}
            if name == "browser.ocr":
                return {"ok": True, "lines": [{"text": ln} for ln in self.page.splitlines()]}
            if name == "browser.locate":  # like the real tool: the text of the element it found
                return {"ok": True, "text": args.get("target", ""), "kind": "button", "alternatives": []}
            if name == "browser.type":
                self.typed.append(args.get("text", ""))
            if name == "browser.press" and self.typed:
                self.page += "\n" + self.typed[-1]  # the sent message now shows in the chat
            if name == "browser.click" and args.get("target") in ("Block",):
                self.page += "\nYou blocked this contact. Tap to unblock."
            return {"ok": True}
        return fn


def _sens(monkeypatch, values: list[str]) -> None:
    async def fake(db):
        return list(values)

    monkeypatch.setattr(guard, "sensitivities", fake)


def test_tools_report_browser_tools_unavailable(c, no_tools):
    ctx = ToolContext(skill="test")
    scan = asyncio.run(registry.call("social.scan", ctx, {"platform": "whatsapp"}))
    assert scan["ok"] is False and scan["unavailable"] is True and "browser tools unavailable" in scan["error"]
    send = asyncio.run(registry.call("social.send", ctx, {"platform": "telegram", "contact": "Mom", "text": "hi"}))
    assert send["ok"] is False and "browser tools unavailable" in send["error"]
    h = api_headers(c)
    status = c.get("/api/guard/social", headers=h).json()
    assert status["tools"]["browser"] is False and "browser tools unavailable" in status["tools"]["reason"]
    assert c.post("/api/guard/social/whatsapp/scan", json={}, headers=h).status_code == 503
    assert c.post("/api/guard/social/myspace/scan", json={}, headers=h).status_code == 404
    skill = asyncio.run(social_guard.run(ctx, {"action": "status"}))
    assert skill["ok"] and skill["tools"]["browser"] is False


def test_parse_chat_list():
    chats = social_guard.parse_chats(CHAT_LIST)
    names = [c["contact"] for c in chats]
    assert names == ["Mom", "Unknown +44 7700 900123", "Alex", "Work group"]
    assert chats[1]["unread"] == 2 and chats[1]["time"] == "09:15"
    assert chats[3]["outgoing"] is True and chats[0]["text"].startswith("Are you coming")
    assert social_guard.login_state("whatsapp", LOGIN_PAGE) == "needs_login"
    assert social_guard.login_state("whatsapp", CHAT_LIST) == "logged_in"


def test_scan_classifies_hides_and_asks_one_batched_approval(c, monkeypatch):
    _sens(monkeypatch, ["ptsd"])
    fake = FakeBrowser(CHAT_LIST).install(monkeypatch)
    res = asyncio.run(social_guard.scan("whatsapp"))
    assert res["ok"] and res["chats"] == 4 and res["counts"]["hidden"] == 2, res
    assert fake.calls[0] == ("browser.open", {"url": "https://web.whatsapp.com/"})
    by_name = {i["contact"]: i for i in res["items"]}
    assert by_name["Mom"]["classification"] == "normal" and not by_name["Mom"]["hidden"]
    unknown = by_name["Unknown +44 7700 900123"]
    assert unknown["classification"] == "scam" and unknown["hidden"]
    assert by_name["Alex"]["classification"] == "manipulation" and by_name["Alex"]["text"] == ""
    assert res["approval_id"]
    h = api_headers(c)
    approvals = c.get("/api/approvals", params={"status": "pending", "limit": 50}, headers=h).json()["items"]
    appr = next(a for a in approvals if a["id"] == res["approval_id"])
    assert appr["kind"] == "guard.block" and len(appr["preview"]["items"]) == 2
    data = c.get("/api/guard/social", headers=h).json()["platforms"]["whatsapp"]
    hidden = [i for i in data["scan"]["items"] if i["hidden"]]
    assert data["session"]["logged_in"] is True and len(hidden) == 2 and all(i["text"] == "" for i in hidden)
    alex = next(i for i in hidden if i["contact"] == "Alex")
    revealed = c.get("/api/guard/social", params={"reveal": alex["id"]}, headers=h).json()["platforms"]["whatsapp"]
    assert "never happened" in next(i for i in revealed["scan"]["items"] if i["id"] == alex["id"])["text"]
    # a second scan of the same chats does not ask again
    again = asyncio.run(social_guard.scan("whatsapp"))
    assert again["approval_id"] is None
    c.post(f"/api/approvals/{res['approval_id']}", json={"approve": False}, headers=h)


def test_scan_without_sensitivities_only_flags(monkeypatch):
    _sens(monkeypatch, [])
    FakeBrowser(CHAT_LIST).install(monkeypatch)
    res = asyncio.run(social_guard.scan("whatsapp"))
    assert res["ok"] and res["counts"]["hidden"] == 0 and res["counts"]["flagged"] == 2 and res["approval_id"] is None
    assert all(i["text"] or i["outgoing"] for i in res["items"])


def test_scan_asks_the_user_to_log_in(monkeypatch):
    FakeBrowser(LOGIN_PAGE).install(monkeypatch)
    res = asyncio.run(registry.call("social.scan", ToolContext(), {"platform": "whatsapp"}))
    assert res["ok"] is False and res["needs_login"] is True and "QR code" in res["error"]


def test_sending_needs_approval_and_is_verified(c, monkeypatch):
    fake = FakeBrowser(CHAT_LIST).install(monkeypatch)
    text = f"On my way! {uuid.uuid4().hex[:6]}"
    res = asyncio.run(registry.call("social.send", ToolContext(), {"platform": "whatsapp", "contact": "Mom",
                                                                   "text": text}))
    assert res["ok"] and res["sent"] is False and res["status"] == "awaiting_approval"
    assert fake.typed == []  # nothing typed before the approval
    h = api_headers(c)
    approvals = c.get("/api/approvals", params={"status": "pending", "limit": 50}, headers=h).json()["items"]
    appr = next(a for a in approvals if a["id"] == res["approval_id"])
    assert appr["kind"] == "social.send" and text in appr["preview"]["text"]
    decided = c.post(f"/api/approvals/{appr['id']}", json={"approve": True}, headers=h).json()
    assert decided["status"] == "executed" and decided["result"]["queued"] is True
    drain_jobs()
    assert fake.typed == ["Mom", text]
    assert ("browser.press", {"key": "Enter"}) in fake.calls

    async def audits() -> list[str]:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(AuditLog).where(AuditLog.action == "social.sent",
                                                            AuditLog.target == "whatsapp:Mom"))).scalars().all()
            await db.commit()
        return [r.target for r in rows]

    assert asyncio.run(audits())


def test_daily_social_limit(c, monkeypatch):
    FakeBrowser(CHAT_LIST).install(monkeypatch)
    monkeypatch.setitem(LIMITS, "social_posts_per_day", 0)
    res = asyncio.run(social_guard.request_send("whatsapp", "Mom", "hello"))
    assert res["ok"] is False and res["limit"] is True
    r = c.post("/api/guard/social/whatsapp/send", json={"contact": "Mom", "text": "hello"}, headers=api_headers(c))
    assert r.status_code == 429


def test_platform_block_runs_only_after_approval(c, monkeypatch):
    fake = FakeBrowser(CHAT_LIST).install(monkeypatch)
    contact = f"Spammer {uuid.uuid4().hex[:5]}"
    res = asyncio.run(registry.call("guard.block_sender", ToolContext(), {"channel": "whatsapp", "address": contact,
                                                                         "reason": "ads"}))
    assert res["ok"] and res["blocked"] is False and res["status"] == "awaiting_approval"
    assert not [c2 for c2 in fake.calls if c2[0] == "browser.click"]
    decided = c.post(f"/api/approvals/{res['approval_id']}", json={"approve": True}, headers=api_headers(c)).json()
    assert decided["status"] == "executed" and decided["result"]["platform_jobs"]
    drain_jobs()

    async def block() -> SenderBlock:
        async with get_sessionmaker()() as db:
            row = (await db.execute(select(SenderBlock).where(SenderBlock.value_hash == addr_hash(contact, "whatsapp")))
                   ).scalar()
            await db.commit()
            return row

    row = asyncio.run(block())
    assert row is not None and row.channel == "whatsapp" and row.platform_blocked is True
    assert ("browser.click", {"target": "Block"}) in fake.calls
