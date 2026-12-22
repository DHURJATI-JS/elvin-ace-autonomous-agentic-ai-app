"""Scheduled actions ("run ipconfig on my PC in 5 minutes"): created from chat (rule-based), risky steps approved
BEFORE saving (approve -> scheduled, decline -> nothing saved), the limit, due-task claiming with a fake clock (never
twice), the result + log posted to the originating chat, the approved-hash refusal, missed tasks after downtime,
cancel, run now, offline retries and the page. The device layer is mocked: no real command ever runs."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from tests.conftest import api_headers, drain_jobs, run_db
from tests.test_devices_support import attach_agent, clean_devices, fake_sio, make_dispatcher, pair_device  # noqa: F401
from tests.test_planner_flow import assistants, new_chat, send

IPCONFIG = "Windows IP Configuration\n\nEthernet adapter Ethernet:\n   IPv4 Address. . . . . . : 192.0.2.10"
SFC_OUT = ("Beginning system scan.  This process will take some time.\n\nVerification 100% complete.\n\n"
           "Windows Resource Protection did not find any integrity violations.")


class DeviceCalls:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any], dict[str, Any], int | None]] = []
        self.offline = False

    def of(self, name: str) -> list[dict[str, Any]]:
        return [args for n, args, _, _ in self.items if n == name]


@pytest.fixture
def clean_sched(client) -> None:
    """An empty scheduled-actions table and no pending approvals (the test database is shared by the whole run)."""
    from sqlalchemy import delete, update

    from app.models.approvals import Approval
    from app.models.scheduled_models import ScheduledTask

    async def clean(db):
        await db.execute(delete(ScheduledTask))
        await db.execute(update(Approval).where(Approval.status == "pending").values(status="expired"))
        await db.commit()

    run_db(client, clean)


@pytest.fixture
def devices(monkeypatch, clean_sched) -> DeviceCalls:
    """The device tools with fake bodies (their real schemas): nothing reaches a device."""
    from app.skills import schedule_tools  # noqa: F401 - registers schedule.*
    from app.skills.tools import TOOLS, Tool, planner_preapproval

    calls = DeviceCalls()

    async def network_info(ctx, device: Any = None) -> dict:
        calls.items.append(("device.network_info", {"device": device}, dict(ctx.extra), ctx.chat_id))
        if calls.offline:
            return {"ok": False, "done": False, "error": "Test PC is offline - start the Elvin agent on it.",
                    "retryable": False}
        return {"ok": True, "done": True, "device": "Test PC", "summary": "IPv4 192.0.2.10", "text": IPCONFIG}

    async def launch_app(ctx, device: Any, app: str, args: list[str] | None = None) -> dict:
        shown = {"device": device, "app": app, **({"args": list(args)} if args else {})}
        via = await planner_preapproval(ctx, "device.launch_app", shown)  # the real "never ask twice" check
        calls.items.append(("device.launch_app", shown, dict(ctx.extra), via))
        if via is None and args:
            return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": 999999,
                    "message": "would ask for approval"}
        return {"ok": True, "done": True, "device": "Test PC", "summary": f"launched {app} in a console window"}

    async def run_console(ctx, device: Any, command: str, elevated: bool | None = None) -> dict:
        shown = {"device": device, "command": command, **({"elevated": elevated} if elevated is not None else {})}
        via = await planner_preapproval(ctx, "device.run_console", shown)  # the real "never ask twice" check
        calls.items.append(("device.run_console", shown, dict(ctx.extra), via))
        if via is None and command.split()[0] in ("sfc", "dism", "chkdsk"):
            return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": 999999,
                    "message": "would ask for approval"}
        return {"ok": True, "done": True, "device": "Test PC", "command": command, "exit_code": 0,
                "summary": f"{command} finished on Test PC with exit code 0 (as administrator)", "text": SFC_OUT}

    for name, fn in (("device.network_info", network_info), ("device.launch_app", launch_app),
                     ("device.run_console", run_console)):
        real = TOOLS[name]
        monkeypatch.setitem(TOOLS, name, Tool(name, real.description, fn, real.params, real.risk, real.confirm, None,
                                              real.category))
    return calls


def portal(client, fn, *args):
    return client.portal.call(fn, *args)


def tasks(client) -> list[Any]:
    from app.models.scheduled_models import ScheduledTask

    async def q(db):
        rows = (await db.execute(select(ScheduledTask).order_by(ScheduledTask.id))).scalars().all()
        await db.commit()
        return list(rows)

    return run_db(client, q)


def tick(client, at: datetime) -> dict[str, list[int]]:
    from app.services import scheduled_tasks as sched

    return portal(client, sched.tick, at)


def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def cards(msg: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [c for c in (msg.get("meta") or {}).get("cards") or [] if c.get("type") == kind]


def pending_approvals(client) -> list[Any]:
    from app.models.approvals import Approval

    async def q(db):
        rows = (await db.execute(select(Approval).where(Approval.status == "pending"))).scalars().all()
        await db.commit()
        return list(rows)

    return run_db(client, q)


# ============================================================================== parsing
def test_chat_plan_understands_device_actions_later_only():
    from app.services.scheduled_tasks import chat_plan

    plan = chat_plan("run ipconfig on my PC in 5 minutes")
    assert plan["tool"] == "schedule.create" and plan["args"]["when"] == "in 5 minutes"
    assert plan["args"]["steps"] == [{"tool": "device.network_info", "args": {"device": "this device"}}]
    sfc = chat_plan("after 5 mins run sfc /scannow on this PC")["args"]["steps"][0]
    assert sfc == {"tool": "device.run_console", "args": {"device": "this device", "command": "sfc /scannow"}}
    dism = chat_plan("run DISM /Online /Cleanup-Image /RestoreHealth on my pc in 10 minutes")["args"]["steps"][0]
    assert dism["tool"] == "device.run_console"
    assert dism["args"]["command"] == "dism /online /cleanup-image /restorehealth"
    assert chat_plan("in 5 minutes run chkdsk C: /scan")["args"]["steps"][0]["args"]["command"] == "chkdsk C: /scan"
    assert chat_plan("at 3 pm open Notepad")["args"]["steps"][0]["args"]["app"] == "Notepad"
    assert chat_plan("shut down my pc at 11 pm")["args"]["steps"][0] == {
        "tool": "device.power", "args": {"device": "this device", "action": "shutdown"}}
    assert chat_plan("cancel scheduled task 12") == {"tool": "schedule.cancel", "args": {"task_id": 12},
                                                     "why": "the user asked to cancel a scheduled action"}
    # reminders, plain requests and prose keep their own handling
    for text in ("remind me in 5 minutes to run ipconfig", "open notepad", "run ipconfig on my pc",
                 "run a load test with 100 users in 5 minutes",
                 "what is the weather at 3 pm"):
        assert chat_plan(text) is None, text


# ============================================================================== safe action from chat
def test_chat_schedules_ipconfig_then_runs_and_posts_result(auth_client, fake_llm, devices):
    from app.models.productivity import Notification

    chat_id = new_chat(auth_client)
    before = datetime.now(UTC)
    send(auth_client, chat_id, "run ipconfig on my PC in 5 minutes")
    drain_jobs()
    reply = assistants(auth_client, chat_id)[-1]
    assert "Scheduled:" in reply["content"] and "cancel scheduled task" in reply["content"]
    card = cards(reply, "scheduled_task")[0]
    assert card["status"] == "scheduled" and card["when_text"]
    assert not cards(reply, "approval") and not pending_approvals(auth_client)  # read-only: no approval
    [task] = tasks(auth_client)
    assert task.status == "scheduled" and task.chat_id == chat_id and task.title == "Run ipconfig on my PC"
    assert timedelta(minutes=4) < aware(task.run_at) - before < timedelta(minutes=6)
    assert devices.items == []  # nothing ran yet

    assert tick(auth_client, aware(task.run_at) - timedelta(seconds=30))["started"] == []
    assert tick(auth_client, aware(task.run_at) + timedelta(seconds=1))["started"] == [task.id]
    drain_jobs()
    assert len(devices.of("device.network_info")) == 1
    _, _, extra, _ = devices.items[0]
    assert extra["scheduled_task_id"] == task.id and devices.items[0][3] == chat_id  # the chat's ToolContext
    [task] = tasks(auth_client)
    assert task.status == "done" and task.result["ok"] is True and "192.0.2.10" in task.result["steps"][0]["output"]
    assert any("Step 1/1" in line["text"] for line in task.log)
    posted = assistants(auth_client, chat_id)[-1]
    assert posted["id"] != reply["id"] and "Scheduled action finished" in posted["content"]
    assert "```text\nWindows IP Configuration" in posted["content"]
    assert posted["meta"]["scheduled_task_id"] == task.id and posted["meta"]["steps"]
    assert any("Step 1/1" in s["text"] for s in posted["meta"]["steps"])

    async def notes(db):
        n = (await db.execute(select(func.count()).select_from(Notification)
                              .where(Notification.kind == "scheduled"))).scalar_one()
        await db.commit()
        return n

    assert run_db(auth_client, notes) >= 1


# ============================================================================== risky: approval first
def _schedule_sfc(client) -> tuple[int, dict[str, Any]]:
    chat_id = new_chat(client)
    send(client, chat_id, "after 5 mins run sfc /scannow on this PC")
    drain_jobs()
    return chat_id, assistants(client, chat_id)[-1]


def test_risky_action_is_approved_before_saving_then_runs_without_asking(auth_client, fake_llm, devices):
    chat_id, reply = _schedule_sfc(auth_client)
    [appr_card] = cards(reply, "approval")
    assert appr_card["kind"] == "schedule.create" and appr_card["risk"] in ("high", "critical")
    assert "Approve it first" in reply["content"] and cards(reply, "scheduled_task")[0]["status"] == "pending_approval"
    assert "Command Prompt" not in reply["content"]  # run_console: the output comes back to this chat
    [task] = tasks(auth_client)
    assert task.status == "pending_approval" and task.approval_id == appr_card["approval_id"]
    assert task.approved_hash is None and devices.items == []

    r = auth_client.post(f"/api/approvals/{appr_card['approval_id']}", json={"approve": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    from app.services.scheduled_tasks import steps_hash

    [task] = tasks(auth_client)
    assert task.status == "scheduled" and task.approved_hash == steps_hash(task.steps)
    assert "Approved and scheduled" in assistants(auth_client, chat_id)[-1]["content"]

    assert tick(auth_client, aware(task.run_at) + timedelta(seconds=1))["started"] == [task.id]
    drain_jobs()
    [(name, args, extra, via)] = devices.items
    assert name == "device.run_console" and args["command"] == "sfc /scannow"
    assert extra["approved"] is True and via == extra["approval_id"]  # covered by the scheduling approval
    assert not pending_approvals(auth_client)  # nothing was asked at run time
    [task] = tasks(auth_client)
    assert task.status == "done" and "integrity violations" in task.result["steps"][0]["output"]
    posted = assistants(auth_client, chat_id)[-1]["content"]
    assert "Scheduled action finished" in posted and "```text\nBeginning system scan" in posted
    assert "did not find any integrity violations" in posted


def test_declined_schedule_saves_nothing(auth_client, fake_llm, devices):
    chat_id, reply = _schedule_sfc(auth_client)
    [appr_card] = cards(reply, "approval")
    r = auth_client.post(f"/api/approvals/{appr_card['approval_id']}", json={"approve": False},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    swept = tick(auth_client, datetime.now(UTC))
    assert len(swept["dropped"]) == 1 and tasks(auth_client) == []
    assert "Not scheduled" in assistants(auth_client, chat_id)[-1]["content"]
    tick(auth_client, datetime.now(UTC) + timedelta(minutes=10))
    drain_jobs()
    assert devices.items == []


# ============================================================================== integrity
def test_steps_changed_after_approval_are_refused(auth_client, fake_llm, devices):
    from app.models.scheduled_models import ScheduledTask

    chat_id, reply = _schedule_sfc(auth_client)
    appr_id = cards(reply, "approval")[0]["approval_id"]
    auth_client.post(f"/api/approvals/{appr_id}", json={"approve": True}, headers=api_headers(auth_client))
    [task] = tasks(auth_client)

    async def tamper(db):
        row = await db.get(ScheduledTask, task.id)
        steps = [dict(s) for s in row.steps]
        steps[0] = {**steps[0], "args": {**steps[0]["args"], "command": "sfc /verifyonly"}}
        row.steps = steps
        await db.commit()

    run_db(auth_client, tamper)
    tick(auth_client, aware(task.run_at) + timedelta(seconds=1))
    drain_jobs()
    assert devices.items == []
    [task] = tasks(auth_client)
    assert task.status == "failed" and "differ" in task.error
    assert "failed" in assistants(auth_client, chat_id)[-1]["content"].lower()


# ============================================================================== limit
def test_active_scheduled_actions_are_capped(auth_client, devices, monkeypatch):
    from app.core.limits import LIMITS
    from app.skills.tools import ToolContext, call

    monkeypatch.setitem(LIMITS, "scheduled_tasks_total", 2)
    step = [{"tool": "device.network_info", "args": {"device": "this device"}}]

    async def make():
        return await call("schedule.create", ToolContext(user_id=1), {"steps": step, "when": "in 5 minutes"})

    assert portal(auth_client, make)["status"] == "scheduled"
    assert portal(auth_client, make)["status"] == "scheduled"
    third = portal(auth_client, make)
    assert third["ok"] is False and "Limit reached" in third["error"]
    assert "LIMIT_SCHEDULED_TASKS_TOTAL" in third["error"]
    first = tasks(auth_client)[0]
    r = auth_client.post(f"/api/scheduled/{first.id}/cancel", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert portal(auth_client, make)["status"] == "scheduled"  # cancelled ones do not count


def test_bad_steps_are_refused(auth_client, devices):
    from app.skills.tools import ToolContext, call

    async def make(steps, when="in 5 minutes"):
        return await call("schedule.create", ToolContext(user_id=1), {"steps": steps, "when": when})

    ok_step = [{"tool": "device.network_info", "args": {}}]
    assert "Unknown tool" in portal(auth_client, make, [{"tool": "nope.tool", "args": {}}])["error"]
    assert "templates" in portal(auth_client, make, [{"tool": "device.network_info",
                                                      "args": {"device": "{{steps.s1.x}}"}}])["error"]
    assert "cannot schedule" in portal(auth_client, make, [{"tool": "schedule.list", "args": {}}])["error"]
    assert "at most every 15 minutes" in portal(auth_client, make, ok_step, "every 5 minutes")["error"]
    assert "past" in portal(auth_client, make, ok_step, "yesterday at 9")["error"]
    assert tasks(auth_client) == []


# ============================================================================== the clock
def _create_safe(client, when: str = "in 5 minutes") -> Any:
    from app.services import scheduled_tasks as sched

    async def make():
        return await sched.create_task(steps=[{"tool": "device.network_info", "args": {"device": "this device"}}],
                                       when=when, user_id=1)

    out = portal(client, make)
    return next(t for t in tasks(client) if t.id == out["task"]["id"])


def test_due_tasks_are_claimed_once(auth_client, devices):
    from app.services import scheduled_tasks as sched

    task = _create_safe(auth_client)
    due = aware(task.run_at) + timedelta(seconds=2)

    async def race():
        return await asyncio.gather(sched.claim_due(due), sched.claim_due(due))

    first, second = portal(auth_client, race)
    assert sorted(first + second) == [task.id]  # exactly one claim wins
    assert tick(auth_client, due)["started"] == []  # already running: never twice
    drain_jobs()
    drain_jobs()
    assert len(devices.of("device.network_info")) == 1
    assert tasks(auth_client)[0].status == "done"


def test_missed_after_downtime_and_grace_window(auth_client, devices):
    from app.services import scheduled_tasks as sched

    old = _create_safe(auth_client)
    recent = _create_safe(auth_client)
    late = aware(old.run_at) + timedelta(seconds=sched.GRACE_S + 60)

    async def shift():  # the second one came due only a minute before "now"
        from app.db.session import get_sessionmaker
        from app.models.scheduled_models import ScheduledTask

        async with get_sessionmaker()() as db:
            row = await db.get(ScheduledTask, recent.id)
            row.run_at = late - timedelta(seconds=60)
            await db.commit()

    portal(auth_client, shift)
    out = tick(auth_client, late)
    assert out["missed"] == [old.id] and out["started"] == [recent.id]
    drain_jobs()
    by_id = {t.id: t for t in tasks(auth_client)}
    assert by_id[old.id].status == "missed" and "not running" in by_id[old.id].error
    assert by_id[recent.id].status == "done"
    assert len(devices.of("device.network_info")) == 1


def test_offline_device_retries_then_fails_clearly(auth_client, fake_llm, devices, monkeypatch):
    from app.services import scheduled_tasks as sched

    monkeypatch.setattr(sched, "OFFLINE_RETRIES", 1)
    devices.offline = True
    chat_id = new_chat(auth_client)
    send(auth_client, chat_id, "run ipconfig on my PC in 5 minutes")
    drain_jobs()
    [task] = tasks(auth_client)
    tick(auth_client, aware(task.run_at) + timedelta(seconds=1))
    drain_jobs()
    [task] = tasks(auth_client)
    assert task.status == "scheduled" and task.attempts == 1  # retried later, not failed yet
    tick(auth_client, aware(task.run_at) + timedelta(seconds=1))
    drain_jobs()
    [task] = tasks(auth_client)
    assert task.status == "failed" and "offline" in task.error and "retries" in task.error
    assert len(devices.of("device.network_info")) == 2
    assert "offline" in assistants(auth_client, chat_id)[-1]["content"]


# ============================================================================== cancel / run now / page
def test_cancel_and_run_now_api(auth_client, devices):
    task = _create_safe(auth_client)
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/scheduled/{task.id}/run-now", json={}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "running"
    drain_jobs()
    assert auth_client.get(f"/api/scheduled/{task.id}").json()["status"] == "done"
    assert auth_client.post(f"/api/scheduled/{task.id}/cancel", json={}, headers=h).status_code == 409

    other = _create_safe(auth_client)
    r = auth_client.post(f"/api/scheduled/{other.id}/cancel", json={}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["can_cancel"] is False
    assert tick(auth_client, aware(other.run_at) + timedelta(seconds=5))["started"] == []
    assert auth_client.post(f"/api/scheduled/{other.id}/run-now", json={}, headers=h).status_code == 409
    assert auth_client.get("/api/scheduled/999999").status_code == 404


def test_cancel_from_chat_asks_first(auth_client, fake_llm, devices):
    task = _create_safe(auth_client)
    chat_id = new_chat(auth_client)
    send(auth_client, chat_id, f"cancel scheduled task {task.id}")
    drain_jobs()
    reply = assistants(auth_client, chat_id)[-1]
    [card] = cards(reply, "approval")
    assert tasks(auth_client)[0].status == "scheduled"  # not before the user confirms
    r = auth_client.post(f"/api/approvals/{card['approval_id']}", json={"approve": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    drain_jobs()
    assert tasks(auth_client)[0].status == "cancelled"


def test_page_and_list(auth_client, client, devices):
    _create_safe(auth_client)
    page = auth_client.get("/scheduled")
    assert page.status_code == 200 and "scheduled.js" in page.text
    body = auth_client.get("/api/scheduled?status=scheduled").json()
    assert body["items"][0]["status"] == "scheduled" and body["counts"]["scheduled"] == 1
    item = body["items"][0]
    assert item["can_cancel"] and item["can_run_now"] and item["steps"][0]["tool"] == "device.network_info"
    assert auth_client.get("/api/scheduled?status=bogus").status_code == 400


def test_anonymous_is_refused(client):
    assert client.get("/api/scheduled").status_code == 401
    assert client.get("/scheduled", follow_redirects=False).status_code in (302, 303, 307, 401)


def test_power_action_needs_the_password_before_it_is_scheduled(auth_client, devices):
    from app.services import scheduled_tasks as sched
    from tests.conftest import ADMIN_PASS

    async def make():
        return await sched.create_task(steps=[{"tool": "device.power",
                                               "args": {"device": "this device", "action": "shutdown"}}],
                                       when="in 2 hours", user_id=1, title="Shut down my PC")

    out = portal(auth_client, make)
    assert out["task"]["status"] == "pending_approval" and out["approval"]["requires_password"] is True
    assert out["task"]["risk"] == "critical"
    h = api_headers(auth_client)
    url = f"/api/approvals/{out['approval']['id']}"
    assert auth_client.post(url, json={"approve": True}, headers=h).status_code == 403  # no password: refused
    assert tasks(auth_client)[0].status == "pending_approval"
    r = auth_client.post(url, json={"approve": True, "password": ADMIN_PASS}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    assert tasks(auth_client)[0].status == "scheduled"


def test_chat_lists_scheduled_actions(auth_client, fake_llm, devices):
    task = _create_safe(auth_client)
    chat_id = new_chat(auth_client)
    send(auth_client, chat_id, "what is scheduled?")
    drain_jobs()
    reply = assistants(auth_client, chat_id)[-1]
    assert f"#{task.id}" in reply["content"] and "scheduled" in reply["content"]


def test_scheduled_restart_runs_on_the_real_device_path_without_a_second_dialog(auth_client, app, clean_devices,
                                                                               fake_sio, clean_sched):
    """End to end through the real device tool, device service and agent dispatcher (fake socket + fake runner):
    approved with the password when scheduled, run at its time exactly once, no dialog at run time."""
    from app.services import scheduled_tasks as sched
    from tests.conftest import ADMIN_PASS

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = make_dispatcher({"power": {"enabled": True}})
    attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)

    async def make():
        return await sched.create_task(steps=[{"tool": "device.power",
                                               "args": {"device": "gaming pc", "action": "restart"}}],
                                       when="in 10 minutes", user_id=1)

    out = portal(auth_client, make)
    assert out["task"]["device"] == "Gaming PC" and out["approval"]["requires_password"] is True
    r = auth_client.post(f"/api/approvals/{out['approval']['id']}", json={"approve": True, "password": ADMIN_PASS},
                         headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    dialogs = len(fake_sio.of("approval"))
    [task] = tasks(auth_client)
    assert tick(auth_client, aware(task.run_at) + timedelta(seconds=1))["started"] == [task.id]
    drain_jobs()
    [task] = tasks(auth_client)
    assert task.status == "done", (task.error, task.log)
    expected = ("run", ["shutdown", "/r", "/t", "30", "/c",
                        "Elvin Ace: requested from the app. Run 'shutdown /a' to cancel."])
    assert dispatcher.runner.calls.count(expected) == 1
    assert len(fake_sio.of("approval")) == dialogs  # nothing was asked at run time


def test_the_users_screenshot_everydat_sfc_scannow_is_a_daily_task(auth_client, devices):
    """"run sfc scannow on my pc everydat" ran once, on a device called "my pc everydat", through cmd /k."""
    from app.services.scheduled_tasks import chat_plan

    for text in ("run sfc scannow on my pc everydat at 4am", "run sfc scan now on my pc every day at 4 am"):
        plan = chat_plan(text)["args"]
        assert plan["steps"] == [{"tool": "device.run_console", "args": {"device": "this device",
                                                                         "command": "sfc /scannow"}}]
        assert plan["when"].startswith("every day") and "4" in plan["when"]


def test_a_repeating_task_runs_again_at_the_same_time_the_next_day(auth_client, devices, monkeypatch):
    from app.services import scheduled_tasks as sched
    from app.services.reminders import user_zone

    async def make():
        return await sched.create_task(steps=[{"tool": "device.network_info", "args": {"device": "this device"}}],
                                       when="every day at 04:00", title="Daily ipconfig")

    def row():
        return next(t for t in tasks(auth_client) if t.id == out["task"]["id"])

    out = portal(auth_client, make)
    assert out["task"]["repeat"] == "daily" and "every day at 04:00" in out["task"]["when_text"]
    zone = portal(auth_client, user_zone)
    first = aware(row().run_at).astimezone(zone)
    assert (first.hour, first.minute) == (4, 0)
    due = aware(row().run_at) + timedelta(seconds=2)
    monkeypatch.setattr(sched, "_now", lambda: due)  # it runs (and finishes) at its time
    assert tick(auth_client, due)["started"] == [row().id]
    drain_jobs()
    drain_jobs()
    later = aware(row().run_at).astimezone(zone)
    assert row().status == "scheduled" and later - first == timedelta(days=1) and (later.hour, later.minute) == (4, 0)
    item = portal(auth_client, sched.get_item, row().id)
    assert item["repeat_runs"] == 1 and item["can_cancel"] and item["result_text"]
    task_id = row().id
    portal(auth_client, lambda: sched.cancel_task(task_id))
    assert row().status == "cancelled"


def test_leftover_words_are_not_part_of_the_device_name(auth_client, devices, monkeypatch):
    """"my pc xyzzy": the device is "my pc" (the user's screenshot failed on "my pc everydat")."""
    from types import SimpleNamespace

    from app.services import devices as svc
    from app.services import scheduled_tasks as sched

    async def resolve(db, ref, origin=None):
        if svc.is_self_ref(ref):
            return SimpleNamespace(id=7, name="Test PC")
        raise LookupError("No device matches")

    monkeypatch.setattr(svc, "resolve_device", resolve)

    async def make():
        return await sched.create_task(steps=[{"tool": "device.network_info", "args": {"device": "my pc xyzzy"}}],
                                       when="in 5 minutes")

    item = portal(auth_client, make)["task"]
    assert item["device"] == "Test PC"


def test_a_failed_run_asks_which_device_was_meant_and_the_answer_reschedules_it(auth_client, devices, monkeypatch):
    """"the ai can ask question as a doubt and then fix such errors if it's not able to fix 'em automatically"."""
    from types import SimpleNamespace

    from app.models.chat import Chat
    from app.services import clarify
    from app.services import devices as svc
    from app.services import scheduled_tasks as sched

    async def make():
        async with sched.get_sessionmaker()() as db:
            chat = Chat(title="Scheduled")
            db.add(chat)
            await db.commit()
        out = await sched.create_task(steps=[{"tool": "device.network_info", "args": {"device": "zebra box"}}],
                                      when="in 5 minutes", title="Run ipconfig", chat_id=chat.id, user_id=1)
        async with sched.get_sessionmaker()() as db:
            return chat.id, await db.get(sched.ScheduledTask, out["task"]["id"])

    chat_id, task = portal(auth_client, make)
    error = "No device matches “zebra box”. Paired devices: none."
    devices_list = [SimpleNamespace(id=5, name="Office PC"), SimpleNamespace(id=6, name="Laptop")]

    async def listed(db, offset=0, limit=4):
        return devices_list, False

    async def resolve(db, ref, **_):
        return next(d for d in devices_list if d.id == ref or d.name == ref)

    monkeypatch.setattr(svc, "list_devices", listed)
    monkeypatch.setattr(svc, "resolve_device", resolve)
    assert portal(auth_client, lambda: sched._ask_which_device(task, error)) is True
    msgs = auth_client.get(f"/api/chats/{chat_id}/messages", params={"limit": 10}).json()["items"]
    question = next(m for m in msgs if (m.get("meta") or {}).get("question"))
    labels = [o["label"] for o in question["meta"]["question"]["options"]]
    assert "Office PC" in labels and "Don't run it" in labels
    handler = clarify.handler_for("scheduled.device")
    ctx = SimpleNamespace(chat_id=chat_id)
    out = portal(auth_client, lambda: handler(ctx, {"task_id": task.id, "rule": "none"}, {"value": "5"}))
    assert out["ok"] and "Office PC" in str(out)
    new = max(tasks(auth_client), key=lambda t: t.id)
    assert new.id != task.id and new.steps[0]["args"]["device"] == 5
    stop = portal(auth_client, lambda: handler(ctx, {"task_id": task.id, "rule": "none"}, {"value": "cancel"}))
    assert "won't run" in stop["text"]
