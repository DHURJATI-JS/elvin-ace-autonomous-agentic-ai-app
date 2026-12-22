"""Remote control can be scheduled: "at 5 pm open Notepad on my laptop and type hello", "in 10 minutes tell Claude Code
to run the tests". The approval is given when the task is saved and states the device, the app, the exact text and
whether Enter is pressed; at its time the task runs on that (remote, paired) device through the REAL tools, device
service and agent dispatcher without another dialog - and is refused when anything differs. Fake clock, fake desktop: no
real window, mouse or keyboard."""
# ruff: noqa: F811 - pytest fixtures are imported from other test modules

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, update

from tests.conftest import api_headers, drain_jobs, run_db
from tests.test_devices_recipes import attach, pending
from tests.test_devices_support import clean_devices, fake_sio, pair_device  # noqa: F401
from tests.test_devices_windows_support import BRAVE, VSCODE, ClaudeScreen, DeskOcr, FakeDesk
from tests.test_scheduled_tasks import aware, clean_sched, portal, tasks, tick  # noqa: F401

NOTEPAD = {"id": 41, "title": "Untitled - Notepad", "process": "Notepad.exe", "class": "Notepad",
           "rect": {"left": 200, "top": 100, "width": 900, "height": 600}}
TEXT = "Dear Ana,\nthe parcel is here.\nSam"


class Page(DeskOcr):
    """Notepad shows what was typed into it since the last new page."""

    def __init__(self, desk: FakeDesk) -> None:
        super().__init__()
        self.desk = desk

    def typed(self) -> str:
        text = ""
        for event in self.desk.events:
            if event[0] == "hotkey" and event[1] == ("ctrl", "n"):
                text = ""
            elif event[0] == "write" and event[2] == "Notepad.exe":
                text += event[1]
        return text

    def screen_texts(self):
        return [(line, [220, 140 + i * 24, 620, 160 + i * 24]) for i, line in enumerate(self.typed().splitlines())
                if line.strip()]


@pytest.fixture
def laptop(auth_client, app, clean_devices, fake_sio, clean_sched, monkeypatch):
    """A second paired computer ("Travel laptop"): Brave in front, Notepad and VS Code open."""
    from app.models.scheduled_models import ScheduledRepeat
    from app.services import ui_operate

    async def pause(_s: float) -> None:
        return None

    async def no_repeats(db) -> None:  # SQLite reuses ids: a repeat rule left by another test would attach to ours
        await db.execute(delete(ScheduledRepeat))
        await db.commit()

    run_db(auth_client, no_repeats)
    monkeypatch.setattr(ui_operate, "_pause", pause)
    device_id, token = pair_device(auth_client, app, "Travel laptop")
    desk = FakeDesk([BRAVE, NOTEPAD, VSCODE])
    agent = attach(fake_sio, device_id, token, desk, ocr=Page(desk))
    return device_id, agent, desk


def schedule(client: Any, steps: list[dict[str, Any]], title: str, when: str = "in 10 minutes") -> dict[str, Any]:
    from app.services import scheduled_tasks as sched

    async def make():
        return await sched.create_task(steps=steps, when=when, title=title, user_id=1)

    return portal(client, make)


def approve(client: Any, approval_id: int) -> None:
    r = client.post(f"/api/approvals/{approval_id}", json={"approve": True}, headers=api_headers(client))
    assert r.status_code == 200, r.text


def run_due(client: Any) -> Any:
    [task] = tasks(client)
    assert tick(client, aware(task.run_at) - timedelta(seconds=30))["started"] == []  # not before its time
    assert tick(client, aware(task.run_at) + timedelta(seconds=1))["started"] == [task.id]
    drain_jobs()
    [task] = tasks(client)
    return task


OPERATE = {"goal": "write the text into a new Notepad page", "app": "Notepad", "device": "travel laptop", "text": TEXT}


def test_typing_into_an_app_on_a_remote_device_runs_at_its_time_without_a_second_dialog(auth_client, laptop):
    _device_id, agent, desk = laptop
    out = schedule(auth_client, [{"tool": "device.operate", "args": dict(OPERATE)}], "Write to Ana on my travel laptop")
    assert out["task"]["device"] == "Travel laptop" and out["task"]["status"] == "pending_approval"
    appr = next(a for a in pending(auth_client) if a["id"] == out["approval"]["id"])
    said = appr["summary"]
    assert "Travel laptop" in said and "Notepad" in said and TEXT in said  # device, app, the whole exact text
    assert "does **not** press Enter" in said and "without asking again" in said
    assert agent.commands == [] and desk.events == []
    approve(auth_client, appr["id"])
    assert agent.commands == []  # approved is not run
    open_dialogs = len(pending(auth_client))
    task = run_due(auth_client)
    assert task.status == "done", (task.error, task.log)
    assert agent.dispatcher.ocr.typed() == TEXT and desk.current()["process"] == "Notepad.exe"
    assert [e for e in desk.events if e[0] == "hotkey"] == [("hotkey", ("ctrl", "n"), "Notepad.exe")]  # a new page
    assert not [e for e in desk.events if e[0] == "press" and "enter" in str(e[1])]
    assert len(pending(auth_client)) == open_dialogs  # nothing was asked at run time
    typed = next(c for c in agent.commands if c["action"] in ("set_text", "type_text"))
    assert typed["approved"] is True and typed["args"]["expect_window"] == "notepad"


def test_a_message_for_claude_code_on_a_remote_device_is_sent_at_its_time(auth_client, laptop):
    _device_id, agent, desk = laptop
    agent.dispatcher.ocr = ClaudeScreen(desk)
    step = {"tool": "device.run_recipe", "args": {"recipe": "vscode-claude-code-send", "device": "Travel laptop",
                                                  "inputs": {"message": "run the tests"}}}
    out = schedule(auth_client, [step], "Tell Claude Code to run the tests")
    assert out["task"]["device"] == "Travel laptop"  # the approval names the computer
    said = next(a for a in pending(auth_client) if a["id"] == out["approval"]["id"])["summary"]
    assert "Travel laptop" in said and "Visual Studio Code" in said and "\nrun the tests\n" in said
    assert "**presses Enter**" in said
    approve(auth_client, out["approval"]["id"])
    open_dialogs = len(pending(auth_client))
    task = run_due(auth_client)
    assert task.status == "done", (task.error, task.log)
    assert [e for e in desk.events if e[0] == "write"] == [("write", "run the tests", "Code.exe")]
    assert desk.events[-1] == ("hotkey", ("enter",), "Code.exe") and len(pending(auth_client)) == open_dialogs


def test_a_headless_claude_code_step_is_scheduled_as_the_panel_message(auth_client, laptop):
    """The model plans "tell Claude Code to ..." as device.claude_code; that tool hands it to the procedure when it
    runs, which would ask again - too late. It is settled (and shown) when the task is saved."""
    _device_id, agent, desk = laptop
    agent.dispatcher.ocr = ClaudeScreen(desk)
    out = schedule(auth_client, [{"tool": "device.claude_code", "args": {
        "device": "travel laptop", "folder": "projects", "instruction": "run the tests"}}],
        "Tell Claude Code to run the tests")
    [task] = tasks(auth_client)
    assert task.steps[0]["tool"] == "device.run_recipe" and task.steps[0]["args"]["inputs"] == {
        "message": "run the tests"}
    approve(auth_client, out["approval"]["id"])
    task = run_due(auth_client)
    assert task.status == "done", (task.error, task.log)
    assert [e[1] for e in desk.events if e[0] == "write"] == ["run the tests"]


def test_a_described_click_is_scheduled_and_runs_on_the_approval(auth_client, laptop):
    _device_id, agent, desk = laptop
    agent.dispatcher.ocr = DeskOcr([("Save all", [300, 200, 380, 230])])
    out = schedule(auth_client, [{"tool": "device.click_on", "args": {
        "description": "Save all", "app": "Notepad", "device": "travel laptop"}}], "Click Save all in Notepad")
    said = next(a for a in pending(auth_client) if a["id"] == out["approval"]["id"])["summary"]
    assert "clicks “Save all”" in said and "Notepad" in said and "Travel laptop" in said and "types nothing" in said
    approve(auth_client, out["approval"]["id"])
    open_dialogs = len(pending(auth_client))
    task = run_due(auth_client)
    assert task.status == "done", (task.error, task.log)
    assert [e for e in desk.events if e[0] == "click"] == [("click", 340, 215, "Notepad.exe")]
    assert len(pending(auth_client)) == open_dialogs


@pytest.mark.parametrize("change", [{"text": "Dear Ana, send money"}, {"app": "Word"}, {"submit": True},
                                    {"goal": "type the text at the cursor"}, {"device": "Other PC"}])
def test_anything_that_differs_from_the_approval_is_refused(auth_client, laptop, change):
    from app.models.scheduled_models import ScheduledTask

    _device_id, agent, desk = laptop
    out = schedule(auth_client, [{"tool": "device.operate", "args": dict(OPERATE)}], "Write to Ana")
    approve(auth_client, out["approval"]["id"])
    [task] = tasks(auth_client)
    steps = [{**task.steps[0], "args": {**task.steps[0]["args"], **change}}]

    async def tamper(db):
        await db.execute(update(ScheduledTask).where(ScheduledTask.id == task.id).values(steps=steps))
        await db.commit()

    run_db(auth_client, tamper)
    task = run_due(auth_client)
    assert task.status == "failed" and "refused" in task.error and agent.commands == [] and desk.events == []


@pytest.mark.parametrize("change", [{"text": "other"}, {"app": "Word"}, {"submit": True}, {"goal": "do more"},
                                    {"device": 99}])
def test_the_recorded_pre_approval_covers_exactly_one_call(auth_client, laptop, change):
    """The tools' own check (planner_preapproval), below the scheduler's hash: same arguments or no approval."""
    from app.services import scheduled_tasks as sched
    from app.skills.tools import ToolContext, preapproval

    device_id, _agent, _desk = laptop
    args = {**OPERATE, "device": device_id}
    out = schedule(auth_client, [{"tool": "device.operate", "args": dict(args)}], "Write to Ana")
    approve(auth_client, out["approval"]["id"])
    [task] = tasks(auth_client)

    async def check() -> tuple[Any, Any, Any]:
        approval_id = await sched._preapprove(task, task.steps[0])
        ctx = ToolContext(user_id=1, extra={"approved": True, "approval_id": approval_id,
                                            "scheduled_task_id": task.id})
        return (await preapproval(ctx, "device.operate", args), await preapproval(ctx, "device.operate",
                                                                                  {**args, **change}),
                await preapproval(ctx, "device.click_on", args))

    same, changed, other_tool = portal(auth_client, check)
    assert isinstance(same, int) and changed is None and other_tool is None


def test_a_long_message_is_not_mistaken_for_the_request_when_it_runs(auth_client, laptop):
    """The task's title is the request cut at 200 characters: it must not make the approved message look wrong."""
    _device_id, agent, desk = laptop
    agent.dispatcher.ocr = ClaudeScreen(desk)
    message = ("look at the failing tests of the payment module one after the other and explain for each of them in "
               "two sentences what is wrong, then fix the smallest one first and run the whole suite")
    step = {"tool": "device.run_recipe", "args": {"recipe": "vscode-claude-code-send", "device": "Travel laptop",
                                                  "inputs": {"message": message}}}
    out = schedule(auth_client, [step], f"Tell Claude Code to {message}")
    approve(auth_client, out["approval"]["id"])
    run_due(auth_client)
    assert [e[1] for e in desk.events if e[0] == "write"] == [message]


def test_an_offline_laptop_is_tried_again_later(auth_client, laptop, fake_sio):
    from app.services import devices as svc

    device_id, _agent, desk = laptop
    step = {"tool": "device.operate", "args": {**OPERATE, "device": device_id}}
    out = schedule(auth_client, [step], "Write to Ana")
    approve(auth_client, out["approval"]["id"])
    portal(auth_client, svc.kick_device, device_id, "test: gone")
    task = run_due(auth_client)
    assert task.status == "scheduled" and any("offline" in line["text"] for line in task.log) and desk.events == []


@pytest.mark.parametrize(("text", "steps"), [
    ("at 5 pm open Notepad on my laptop and type hello world",
     [{"tool": "device.operate", "args": {"goal": "write the text into a new Notepad page", "app": "Notepad",
                                          "device": "my laptop", "text": "hello world"}}]),
    ("on my laptop, open Notepad and type Hello World! at 5 pm",
     [{"tool": "device.operate", "args": {"goal": "write the text into a new Notepad page", "app": "Notepad",
                                          "device": "my laptop", "text": "Hello World!"}}]),
    ("at 5 pm open Notepad and type meeting notes",
     [{"tool": "device.operate", "args": {"goal": "write the text into a new Notepad page", "app": "Notepad",
                                          "device": "this device", "text": "meeting notes"}}]),
    ("at 6 pm open YouTube on my gaming pc",
     [{"tool": "device.open_url", "args": {"device": "my gaming pc", "url": "https://www.youtube.com/"}}]),
    ("in 5 minutes open Claude Code",
     [{"tool": "device.run_recipe", "args": {"device": "this device", "recipe": "vscode-claude-code-open",
                                             "inputs": {}}}]),
    ("at 5 pm click the gear icon in Spotify on my gaming pc",
     [{"tool": "device.click_on", "args": {"description": "the gear icon", "app": "Spotify",
                                           "device": "my gaming pc"}}]),
    ("at 3 pm open Notepad", [{"tool": "device.launch_app", "args": {"device": "this device", "app": "Notepad"}}])])
def test_remote_control_requests_for_later_are_understood(client, text, steps):
    from app.services.scheduled_tasks import chat_plan

    assert chat_plan(text)["args"]["steps"] == steps


@pytest.mark.parametrize("text", [
    "remind me at 5 pm to open Notepad",               # a reminder
    'open notepad and type "see you at 5 pm"',          # the time is part of the text
    "open Notepad on my laptop and dance at 5 pm"])     # "my laptop and dance" is no device
def test_what_is_not_a_remote_control_task_for_later(client, text):
    from app.services.planner import _later_time
    from app.services.scheduled_tasks import chat_plan

    assert chat_plan(text) is None
    if '"' in text:
        assert _later_time(text) is None


def test_a_text_the_model_writes_is_written_before_the_approval(auth_client, laptop, monkeypatch):
    """"At 5 pm write a poem about rain in Word": written now, so the approval shows exactly what is typed at 5."""
    from app.services import device_intents
    from tests.test_planner_flow import assistants, new_chat, send

    async def written(kind: str, topic: str) -> str:
        assert (kind, topic) == ("poem", "rain")
        return "Rain\n\nIt falls."

    monkeypatch.setattr(device_intents, "_compose", written)
    chat_id = new_chat(auth_client)
    send(auth_client, chat_id, "in 10 minutes write a poem about rain in Notepad on the travel laptop")
    drain_jobs()
    [task] = tasks(auth_client)
    assert task.status == "pending_approval" and task.device == "Travel laptop"
    assert task.steps[0]["args"]["text"] == "Rain\n\nIt falls."
    said = next(a for a in pending(auth_client) if a["id"] == task.approval_id)["summary"]
    assert "Rain\n\nIt falls." in said and "Approve it first" in assistants(auth_client, chat_id)[-1]["content"]


def test_a_locked_screen_is_said_plainly():
    from tests.test_devices_windows_support import desk_dispatcher

    lock = {"id": 90, "title": "Windows Default Lock Screen", "process": "LockApp.exe", "class": "Windows.UI.Core",
            "rect": {"left": 0, "top": 0, "width": 1920, "height": 1080}}
    desk = FakeDesk([lock, NOTEPAD], locked=True)
    res = asyncio.run(desk_dispatcher(desk).handle({"action": "focus_window", "requested_by": "ai",
                                                    "args": {"app": "Notepad"}}))
    assert res["status"] == "error" and "locked" in res["error"] and "unlock" in res["error"]
