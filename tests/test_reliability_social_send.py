"""Social send never fakes "sent": a step that only asked for an approval (done: False / awaiting_approval) means
nothing was typed or sent - the job says it is waiting, and nothing is audited or announced as sent. When the user
already approved exactly this message (social.send), the device's final "type + Enter" runs as approved instead of
asking a second time."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.jobs import Job
from app.models.productivity import AuditLog, Notification
from app.skills import tools as registry
from app.skills.handlers import social_guard
from app.skills.tools import Tool, ToolContext
from tests.conftest import api_headers, drain_jobs, login
from tests.test_guard_social import CHAT_LIST, FakeBrowser

DEVICE_TOOLS = ("device.open_url", "device.click_text", "device.type", "device.command", "device.screenshot")


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    from app.db.init_db import create_all

    asyncio.run(create_all())


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    class FastAsyncio:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        @staticmethod
        async def sleep(*_args: Any, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(social_guard, "asyncio", FastAsyncio())
    monkeypatch.setitem(LIMITS, "social_posts_per_day", 10_000)


class FakeDevice:
    """Device tools like the real ones: pressing Enter after typing needs the user's approval."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def install(self, monkeypatch) -> FakeDevice:
        for name in DEVICE_TOOLS:
            monkeypatch.setitem(registry.TOOLS, name, Tool(name, "fake", self._fn(name),
                                                           {"type": "object", "properties": {}}))
        return self

    def _fn(self, name: str):
        async def fn(ctx: ToolContext, **args: Any) -> dict[str, Any]:
            self.calls.append((name, args))
            if name == "device.type" and args.get("enter"):
                return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": 4242,
                        "message": "Asked for your approval. Nothing has been done yet."}
            return {"ok": True, "done": True, "status": "ok"}
        return fn


async def _audits(action: str, target: str) -> list[AuditLog]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(AuditLog).where(AuditLog.action == action,
                                                        AuditLog.target == target))).scalars().all()
        await db.commit()
        return list(rows)


async def _notes(fragment: str) -> list[str]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Notification).order_by(Notification.id.desc()).limit(50))).scalars().all()
        await db.commit()
        return [r.title for r in rows if fragment in r.title]


def _job_result(job_id: str) -> dict[str, Any]:
    async def get() -> dict[str, Any]:
        async with get_sessionmaker()() as db:
            row = await db.get(Job, job_id)
            await db.commit()
            return row.result or {}

    return asyncio.run(get())


def test_an_approval_request_on_the_device_is_never_reported_as_sent(monkeypatch):
    fake = FakeDevice().install(monkeypatch)
    res = asyncio.run(social_guard._device_send("whatsapp", "Mom", "On my way", "Gaming PC",
                                                ToolContext(skill="social-guard")))
    assert res["ok"] is True and res["sent"] is False and res["awaiting_approval"] is True
    assert res["approval_id"] == 4242 and res["status"] == "awaiting_approval"
    assert res["message"] == "Waiting for your approval on Gaming PC - nothing has been sent yet."
    assert fake.calls[-1][0] == "device.type" and fake.calls[-1][1]["enter"] is True


def test_the_send_job_does_not_audit_or_announce_a_waiting_message(monkeypatch):
    FakeDevice().install(monkeypatch)
    contact = f"Aunt {uuid.uuid4().hex[:5]}"

    async def run_job() -> str:
        from app.services.queue import enqueue

        return await enqueue("social.send", {"platform": "whatsapp", "contact": contact, "text": "Hi!",
                                             "device": "Gaming PC"}, enforce_limit=False)

    job_id = asyncio.run(run_job())
    assert job_id in drain_jobs()
    result = _job_result(job_id)
    assert result["sent"] is False and result["awaiting_approval"] is True
    assert asyncio.run(_audits("social.sent", f"whatsapp:{contact}")) == []
    assert asyncio.run(_audits("social.send_waiting", f"whatsapp:{contact}"))
    assert asyncio.run(_notes(f"to {contact} is waiting for your approval"))
    assert not asyncio.run(_notes(f"message sent to {contact}"))


def test_an_approved_message_is_typed_without_a_second_dialog(c, monkeypatch):
    from app.services import devices

    fake = FakeDevice().install(monkeypatch)
    recorded: list[dict[str, Any]] = []

    async def resolve(db, ref, *, kinds=("agent",), prefer_online=True):
        return SimpleNamespace(id=77, name="Gaming PC", kind="agent")

    async def record_preapproved(device, action, args, *, via_approval_id, chat_id=None, skill=None, **kw):
        recorded.append({"device": device.name, "action": action, "args": args, "via": via_approval_id})
        return SimpleNamespace(id=999_001, status="approved")

    async def execute_approved(appr, *, user_id=None, wait=False, on_progress=None):
        return {"id": 5, "status": "ok", "summary": "typed + Enter"}

    monkeypatch.setattr(devices, "resolve_device", resolve)
    monkeypatch.setattr(devices, "record_preapproved", record_preapproved)
    monkeypatch.setattr(devices, "execute_approved", execute_approved)
    contact, text = f"Sis {uuid.uuid4().hex[:5]}", f"Dinner at 7? {uuid.uuid4().hex[:4]}"
    req = asyncio.run(social_guard.request_send("whatsapp", contact, text, device="Gaming PC"))
    assert req["ok"] and req["sent"] is False and req["status"] == "awaiting_approval"
    decided = c.post(f"/api/approvals/{req['approval_id']}", json={"approve": True}, headers=api_headers(c)).json()
    assert decided["status"] == "executed" and decided["result"]["queued"] is True
    assert decided["result"]["job_id"] in drain_jobs()
    result = _job_result(decided["result"]["job_id"])
    assert result["ok"] is True and result["sent"] is True
    assert recorded == [{"device": "Gaming PC", "action": "type_text", "via": req["approval_id"],
                         "args": {"text": text, "target": "Type a message", "enter": True}}]
    assert not [call for call in fake.calls if call[0] == "device.type" and call[1].get("enter")]  # no 2nd prompt
    assert asyncio.run(_audits("social.sent", f"whatsapp:{contact}"))


def test_a_password_protected_device_keeps_waiting_honestly(c, monkeypatch):
    from app.services import devices

    FakeDevice().install(monkeypatch)

    async def resolve(db, ref, *, kinds=("agent",), prefer_online=True):
        return SimpleNamespace(id=78, name="Office PC", kind="agent")

    async def record_preapproved(device, action, args, *, via_approval_id, chat_id=None, skill=None, **kw):
        return SimpleNamespace(id=999_002, status="pending")

    async def execute_approved(appr, *, user_id=None, wait=False, on_progress=None):
        return {"id": None, "status": "awaiting_approval", "approval_id": 999_002}

    monkeypatch.setattr(devices, "resolve_device", resolve)
    monkeypatch.setattr(devices, "record_preapproved", record_preapproved)
    monkeypatch.setattr(devices, "execute_approved", execute_approved)
    contact = f"Boss {uuid.uuid4().hex[:5]}"
    req = asyncio.run(social_guard.request_send("whatsapp", contact, "Running late", device="Office PC"))
    decided = c.post(f"/api/approvals/{req['approval_id']}", json={"approve": True}, headers=api_headers(c)).json()
    assert decided["result"]["job_id"] in drain_jobs()
    result = _job_result(decided["result"]["job_id"])
    assert result["sent"] is False and result["awaiting_approval"] is True and result["approval_id"] == 999_002
    assert asyncio.run(_audits("social.sent", f"whatsapp:{contact}")) == []


def test_a_browser_step_waiting_for_approval_is_not_sent(monkeypatch):
    class ApprovalBrowser(FakeBrowser):
        def _fn(self, name: str):
            inner = super()._fn(name)

            async def fn(ctx: ToolContext, **args: Any) -> dict[str, Any]:
                if name == "browser.press":
                    self.calls.append((name, args))
                    return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": 515}
                return await inner(ctx, **args)
            return fn

    ApprovalBrowser(CHAT_LIST).install(monkeypatch)
    res = asyncio.run(social_guard._browser_send("whatsapp", "Mom", "See you soon", ToolContext()))
    assert res["sent"] is False and res["awaiting_approval"] is True and res["approval_id"] == 515
    assert "nothing has been sent yet" in res["message"]


def test_unrelated_approvals_never_count_as_a_pre_approval(c):
    async def scenario() -> list[Any]:
        async with get_sessionmaker()() as db:
            other = Approval(kind="social.send", title="x", payload={"platform": "whatsapp", "contact": "Mom",
                                                                     "text": "a different text", "device": "PC"},
                             status="approved")
            pending = Approval(kind="social.send", title="y", payload={"platform": "whatsapp", "contact": "Mom",
                                                                       "text": "hi", "device": "PC"},
                               status="pending")
            wrong_kind = Approval(kind="device.command", title="z", payload={"platform": "whatsapp",
                                                                            "contact": "Mom", "text": "hi",
                                                                            "device": "PC"}, status="approved")
            db.add_all([other, pending, wrong_kind])
            await db.commit()
            ids = [other.id, pending.id, wrong_kind.id]
        return [await social_guard._covering_approval(i, "whatsapp", "Mom", "hi", "PC") for i in ids]

    assert asyncio.run(scenario()) == [None, None, None]
