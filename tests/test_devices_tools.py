"""device.* tools (docs/TOOLS.md contract), fuzzy device resolution, the device-controller and system-debugger
skill handlers (rules + LLM fallback + critical boundaries), and the devices.diagnose queue job."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import hashlib

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_devices_support import LaunchStub, attach_agent, clean_devices, fake_sio, make_dispatcher, pair_device  # noqa: F401


def ctx(**kw):
    from app.skills.tools import ToolContext

    steps: list[str] = []

    async def step(message):
        steps.append(message)

    c = ToolContext(user_id=1, step=step, **kw)
    c.extra["steps"] = steps
    return c


def call(name, args, context=None):
    from app.skills.tools import call as tool_call

    return asyncio.run(tool_call(name, context or ctx(), args))


def add_devices(*specs):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run():
        async with get_sessionmaker()() as db:
            rows = [Device(name=name, os=os_name, hostname=host, online=online,
                           token_hash=hashlib.sha256(name.encode()).hexdigest())
                    for name, os_name, host, online in specs]
            db.add_all(rows)
            await db.commit()
            return [r.id for r in rows]

    return asyncio.run(run())


def resolve(ref):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    async def run():
        async with get_sessionmaker()() as db:
            return (await svc.resolve_device(db, ref)).name

    return asyncio.run(run())


def test_tools_follow_the_contract():
    from app.skills.tools import TOOLS

    names = {"device.list", "device.open_url", "device.launch_app", "device.screenshot", "device.click_text",
             "device.type", "device.power", "device.claude_code", "device.command", "device.block"}
    assert names <= set(TOOLS)
    try:
        from app.skills.schema import TOOL_CONTRACT
    except ImportError:  # the skills module owns the contract file
        TOOL_CONTRACT = {}
    for name in names:
        tool = TOOLS[name]
        assert tool.category == "devices"
        contract = TOOL_CONTRACT.get(name)
        if contract:
            assert set(contract.required) <= set(tool.params.get("required", [])) | set(tool.params["properties"])
            assert set(contract.args) <= set(tool.params["properties"])
    assert TOOLS["device.power"].needs_approval and TOOLS["device.block"].needs_approval
    assert TOOLS["device.claude_code"].needs_approval


def test_fuzzy_device_resolution(clean_devices):
    ids = add_devices(("Gaming PC", "Windows 11", "GAMER-RIG", True), ("Work Laptop", "Windows 10", "WL-01", False),
                      ("MacBook Air", "macOS 14.5", "mba", True))
    assert resolve("my gaming pc") == "Gaming PC"
    assert resolve("Gaming-PC") == "Gaming PC"
    assert resolve("the laptop") == "Work Laptop"
    assert resolve("the mac") == "MacBook Air"
    assert resolve("gamer-rig") == "Gaming PC"
    assert resolve(f"#{ids[1]}") == "Work Laptop" and resolve(ids[2]) == "MacBook Air"
    from app.services import devices as svc

    with pytest.raises(svc.DeviceError) as exc:
        resolve("the toaster")
    assert exc.value.status_code == 404 and "Gaming PC" in exc.value.detail
    add_devices(("Office PC", "Windows 11", "OFFICE", True))
    with pytest.raises(svc.DeviceError) as exc:
        resolve("pc")
    assert exc.value.status_code == 409


def test_find_device_in_text(clean_devices):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.services import devices as svc

    add_devices(("Gaming PC", "Windows 11", "G1", True), ("MacBook Air", "macOS 14", "M1", True))

    async def rows():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Device))).scalars().all())

    devices = asyncio.run(rows())
    found, phrase = svc.find_device_in_text("play lofi on youtube on my gaming pc please", devices)
    assert found.name == "Gaming PC" and phrase.lower() == "on my gaming pc"
    found, _ = svc.find_device_in_text("open notes on the mac", devices)
    assert found.name == "MacBook Air"
    assert svc.find_device_in_text("open notes", devices)[0] is None


def test_device_list_and_open_url_tool(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token)
    listed = call("device.list", {})
    assert listed["ok"] and listed["devices"][0]["name"] == "Gaming PC" and listed["devices"][0]["online"]
    assert listed["browsers"] and "session_id" in listed["browsers"][0]
    c = ctx()
    res = call("device.open_url", {"device": "my gaming pc", "url": "https://example.com/news"}, c)
    assert res["ok"] and res["done"] and res["status"] == "ok" and res["device"] == "Gaming PC"
    assert ("open_url", "https://example.com/news") in agent.dispatcher.runner.calls
    assert "Connecting to device Gaming PC…" in c.extra["steps"]
    shot = call("device.screenshot", {"device": device_id})
    assert shot["ok"] and shot["artifacts"][0]["type"] == "image" and shot["image"].endswith("/image")
    bad = call("device.open_url", {"device": "Gaming PC", "url": "file:///etc/passwd"})
    assert bad["ok"] is False and "http" in bad["error"]
    unknown = call("device.launch_app", {"device": "the fridge", "app": "Spotify"})
    assert unknown["ok"] is False and "No device matches" in unknown["error"]


def test_sensitive_click_and_power_tools_wait_for_approval(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher({"power": {"enabled": True}}))
    res = call("device.click_text", {"device": "Gaming PC", "text": "Delete account"})
    assert res["status"] == "awaiting_approval" and res["done"] is False and res["approval_id"]
    res = call("device.power", {"device": "Gaming PC", "action": "shutdown"})
    assert res["status"] == "awaiting_approval" and "Nothing has been done" in res["message"]
    assert agent.commands == []
    res = call("device.type", {"device": "Gaming PC", "text": "rm -rf /"})
    assert res["ok"] is False and "destructive shell" in res["error"]


def _planner_approval(status: str, tool: str, shown: dict) -> int:
    """A chat (planner.step) approval as the planner stores it."""
    import json

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.services.approvals import PASSWORD_KINDS

    async def run():
        async with get_sessionmaker()() as db:
            appr = Approval(kind="planner.step", title="Restart Gaming PC", summary="...", status=status,
                            preview={"text": json.dumps(shown, indent=2)},
                            # like planner.gate: device.power steps are approved with the password
                            requires_password=tool in PASSWORD_KINDS,
                            payload={"state": {"steps": [{"id": "s1", "tool": tool, "args": shown}]}})
            db.add(appr)
            await db.commit()
            return appr.id

    return asyncio.run(run())


def test_chat_approved_power_runs_once_without_a_second_dialog(auth_client, app, clean_devices, fake_sio):
    from app.services.planner import _is_pending

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = make_dispatcher({"power": {"enabled": True}})
    attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    shown = {"device": "gaming pc", "action": "restart"}
    via = _planner_approval("executed", "device.power", shown)  # the planner claims it before re-running the step
    before = len(fake_sio.of("approval"))
    res = call("device.power", shown, ctx(job_id="job-chat-1", extra={"approved": True, "approval_id": via}))
    assert res["ok"] and res["done"] and res["status"] == "ok" and res["data"]["scheduled"] is True, res
    assert not _is_pending(res) and res["approval_ref"]
    assert len(fake_sio.of("approval")) == before  # no second dialog was pushed
    expected = ("run", ["shutdown", "/r", "/t", "30", "/c",
                        "Elvin Ace: requested from the app. Run 'shutdown /a' to cancel."])
    assert dispatcher.runner.calls.count(expected) == 1
    executed = auth_client.get("/api/approvals?status=executed", headers=api_headers(auth_client)).json()["items"]
    assert any(a["kind"] == "device.power" and a["id"] == res["approval_ref"] for a in executed)

    other = call("device.power", {"device": "gaming pc", "action": "shutdown"},  # not what the user approved
                 ctx(extra={"approved": True, "approval_id": via}))
    assert other["status"] == "awaiting_approval" and _is_pending(other)
    undecided = _planner_approval("pending", "device.power", shown)
    res = call("device.power", shown, ctx(extra={"approved": True, "approval_id": undecided}))
    assert res["status"] == "awaiting_approval"
    assert dispatcher.runner.calls.count(expected) == 1


def test_tool_approvals_in_a_job_are_stand_alone_and_run_on_approval(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token)
    res = call("device.click_text", {"device": "Gaming PC", "text": "Send message"}, ctx(job_id="job-chat-2"))
    assert res["status"] == "awaiting_approval"  # returned at once: no worker waits for a person
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    appr = next(a for a in pending if a["id"] == res["approval_id"])
    assert appr["job_id"] is None and agent.commands == []
    decided = auth_client.post(f"/api/approvals/{appr['id']}", json={"approve": True},
                               headers=api_headers(auth_client))
    assert decided.json()["status"] == "executed"
    from tests.test_devices_support import wait_command

    done = wait_command(auth_client, decided.json()["result"]["command_id"])
    assert done["status"] == "ok" and ("click", 1600, 995, "left", 1) in agent.dispatcher.gui.actions


def test_chat_approved_block_runs_directly(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    attach_agent(fake_sio, device_id, token)
    shown = {"device_id": device_id}
    via = _planner_approval("executed", "device.block", shown)
    res = call("device.block", shown, ctx(extra={"approved": True, "approval_id": via}))
    assert res["ok"] and res["blocked"] == "device" and res["approval_ref"] == via
    assert auth_client.get(f"/api/devices/{device_id}", headers=api_headers(auth_client)).json()["blocked"]


# ----------------------------------------------------------------------------- device-controller skill
@pytest.mark.parametrize("text,action,args", [
    ("play some lofi beats on youtube", "youtube", {"query": "lofi beats"}),
    ("put on relaxing jazz music", "youtube", {"query": "relaxing jazz music"}),
    ("play https://www.youtube.com/watch?v=abc123def45", "open_url",
     {"url": "https://www.youtube.com/watch?v=abc123def45"}),
    ("shut down", "power", {"action": "shutdown"}),
    ("turn off the computer", "power", {"action": "shutdown"}),
    ("reboot it", "power", {"action": "restart"}),
    ("lock the screen", "power", {"action": "lock"}),
    ("play sleep music", "youtube", {"query": "sleep music"}),
    ("take a screenshot", "screenshot", {}),
    ("click on the \"Sign in\" button", "click_text", {"text": "Sign in"}),
    ("open spotify", "launch_app", {"app": "spotify"}),
    ("launch Visual Studio Code", "launch_app", {"app": "Visual Studio Code"}),
    ("open github.com/anthropics", "open_url", {"url": "https://github.com/anthropics"}),
    ("show me what's running", "list_processes", {"sort": "cpu", "limit": 15}),
    ("notify me that dinner is ready", "notify", {"title": "Elvin Ace", "message": "dinner is ready"}),
])
def test_rule_plans(text, action, args):
    from app.skills.handlers.device_controller import plan_from_text

    steps = plan_from_text(text)
    assert steps and steps[0]["action"] == action and steps[0]["args"] == args, steps


def test_rule_plans_for_typing_and_claude_code():
    from app.skills.handlers.device_controller import plan_from_text

    steps = plan_from_text('open notepad and type "hello world" and press enter')
    assert [s["action"] for s in steps] == ["launch_app", "type_text"]
    assert steps[1]["args"] == {"text": "hello world", "enter": True}
    steps = plan_from_text('type "elvin" into the search box')
    assert steps == [{"action": "type_text", "args": {"text": "elvin", "target": "search"}}]
    steps = plan_from_text("ask claude code in C:/code/site to fix the failing tests")
    assert steps == [{"action": "claude_code", "args": {"folder": "C:/code/site",
                                                        "instruction": "fix the failing tests"}}]
    assert plan_from_text("make it cosy for reading") is None


def test_device_controller_plays_youtube_on_the_named_device(auth_client, app, clean_devices, fake_sio, monkeypatch):
    from app.services import devices as svc
    from app.skills.registry import get_handler

    async def fake_lookup(query, ctx=None):
        return f"https://www.youtube.com/watch?v=jfKfPfyJRdk&q={query.replace(' ', '+')}", True

    monkeypatch.setattr(svc, "youtube_url_for", fake_lookup)
    gid, gtok = pair_device(auth_client, app, "Gaming PC")
    lid, ltok = pair_device(auth_client, app, "Work Laptop", ip="192.168.0.51")
    gaming = attach_agent(fake_sio, gid, gtok)
    laptop = attach_agent(fake_sio, lid, ltok, sid="sid-2", ip="192.168.0.51")
    c = ctx(skill="device-controller")
    res = asyncio.run(get_handler("device-controller")(c, {"request": "play lofi beats on youtube on my gaming pc"}))
    assert res["ok"] and res["done"] and res["device"] == "Gaming PC", res
    assert gaming.dispatcher.runner.calls == [("open_url", "https://www.youtube.com/watch?v=jfKfPfyJRdk&q=lofi+beats")]
    assert laptop.commands == []
    assert any("YouTube" in s for s in c.extra["steps"])
    which = asyncio.run(get_handler("device-controller")(ctx(), {"request": "open spotify"}))
    assert which["ok"] is False and "Which device" in which["error"]


def test_device_controller_power_and_llm_fallback(auth_client, app, clean_devices, fake_sio, fake_llm):
    from app.skills.registry import get_handler

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = make_dispatcher({"power": {"enabled": True}}, resolver=LaunchStub())
    agent = attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    handler = get_handler("device-controller")
    res = asyncio.run(handler(ctx(), {"request": "shut down my gaming pc"}))
    assert res["ok"] and res["done"] is False and res["steps"][0]["status"] == "awaiting_approval"
    assert "Waiting for your approval" in res["message"] and agent.commands == []
    fake_llm.json_reply = {"steps": [{"action": "launch_app", "args": {"app": "Kindle"}}], "reply": "Opening Kindle"}
    res = asyncio.run(handler(ctx(), {"request": "make the gaming pc cosy for reading", "device": "Gaming PC"}))
    assert res["done"], res
    assert ("spawn", ["C:/Apps/Kindle.exe"]) in dispatcher.runner.calls
    assert "DATA" in fake_llm.calls[-1][0]["content"]  # the request is treated as data
    fake_llm.json_reply = {"steps": [{"action": "format_disk", "args": {}}]}
    res = asyncio.run(handler(ctx(), {"request": "do something weird", "device": "Gaming PC"}))
    assert res["ok"] is False and res["steps"][0]["status"] == "invalid"


def test_device_controller_claude_code_needs_folder(auth_client, app, clean_devices, fake_sio):
    from app.skills.registry import get_handler

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    attach_agent(fake_sio, device_id, token)
    # a headless run (the CLI, not the VS Code panel) needs a folder of that device
    res = asyncio.run(get_handler("device-controller")(ctx(), {"request": "run claude code headless on gaming pc to "
                                                                          "fix it"}))
    assert res["ok"] is False and "folder" in res["steps"][0]["error"]
    # "ask claude code ... to fix it" is a message for the Claude Code panel in VS Code (the tested procedure; this
    # agent is too old for its window checks, so it says so and does nothing)
    res = asyncio.run(get_handler("device-controller")(ctx(), {"request": "ask claude code on gaming pc to fix it"}))
    assert res["ok"] is False and res["recipe"] == "vscode-claude-code-send" and "older Elvin agent" in res["error"]


# ----------------------------------------------------------------------------- system-debugger skill
def test_system_debugger_rules():
    from app.skills.handlers.system_debugger import analyse

    findings = analyse({
        "system_info": {"cpu_percent": 97, "memory_percent": 93, "battery": {"percent": 8, "plugged": False},
                        "disks": [{"mount": "C:\\", "percent": 96.5, "free_gb": 4.1}]},
        "list_processes": {"processes": [{"name": "chrome.exe", "pid": 42, "cpu": 71.0, "memory_mb": 5120}]},
        "system_logs": {"lines": ["Information ok", "Error: The Disk service failed to start"]},
        "ocr_screen": {"lines": [{"text": "Application Error"}, {"text": "OK"}]},
    })
    text = " ".join(findings)
    for needle in ("CPU is very busy", "Memory is almost full", "Disk C:\\", "Battery is low", "chrome.exe",
                   "5.0 GB RAM", "error/warning log", "Application Error"):
        assert needle in text, needle
    assert analyse({}) == []


def _quick_processes(dispatcher):
    dispatcher._processes = lambda sort, limit: {"processes": [{"pid": 7, "name": "game.exe", "cpu": 88.0,
                                                                "memory_mb": 900}], "count": 1}
    return dispatcher


def test_system_debugger_collects_evidence_and_respects_boundaries(auth_client, app, clean_devices, fake_sio,
                                                                     fake_llm):
    from app.skills.registry import get_handler

    fake_llm.reply = "1. Close game.exe - it uses most of the CPU."
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = _quick_processes(make_dispatcher(runner=None))
    agent = attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    res = asyncio.run(get_handler("system-debugger")(ctx(), {
        "request": "my gaming pc is slow and shows an error - delete the temp files and post the error on twitter"}))
    assert res["ok"] and res["ai_summary"] and "Close game.exe" in res["summary_markdown"]
    assert any("game.exe" in f for f in res["findings"])
    assert res["artifacts"] and res["artifacts"][0]["type"] == "image"
    assert any("Deleting needs your explicit confirmation" in n for n in res["notes"])
    assert any("Posting on social media" in n for n in res["notes"])
    sent = [c["action"] for c in agent.commands]
    assert {"system_info", "list_processes", "system_logs", "screenshot", "ocr_screen"} <= set(sent)
    assert "kill_process" not in sent
    llm_prompt = fake_llm.calls[-1]
    assert "DATA" in llm_prompt[0]["content"] and isinstance(llm_prompt[1]["content"], list)  # vision with screenshot


def test_system_debugger_kill_needs_approval(auth_client, app, clean_devices, fake_sio, fake_llm):
    from app.skills.registry import get_handler

    fake_llm.reply = "Restart the app."
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = _quick_processes(make_dispatcher({"kill_process": {"enabled": True}}))
    agent = attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    res = asyncio.run(get_handler("system-debugger")(ctx(), {"request": "it is frozen, kill game.exe",
                                                            "device": "Gaming PC"}))
    assert res["kill"]["status"] == "awaiting_approval"
    assert "kill_process" not in [c["action"] for c in agent.commands]


def test_diagnose_job_through_the_queue(auth_client, app, clean_devices, fake_sio, fake_llm):
    fake_llm.reply = "All good: nothing unusual."
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    attach_agent(fake_sio, device_id, token, dispatcher=_quick_processes(make_dispatcher()))
    r = auth_client.post(f"/api/devices/{device_id}/diagnose", json={"focus": "why is it slow"},
                         headers=api_headers(auth_client, "diag-1"))
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert job_id in drain_jobs()
    job = auth_client.get(f"/api/jobs/{job_id}", headers=api_headers(auth_client)).json()
    assert job["status"] == "succeeded", job.get("error")
    assert "nothing unusual" in job["result"]["summary_markdown"] and job["result"]["device"] == "Gaming PC"
    offline_id, _tok = pair_device(auth_client, app, "Sleeping box", ip="192.168.0.52")
    r = auth_client.post(f"/api/devices/{offline_id}/diagnose", json={}, headers=api_headers(auth_client))
    assert r.status_code == 409


# ----------------------------------------------------------------------------- manifest contracts (planner inputs)
def test_device_controller_accepts_the_manifest_task_inputs(auth_client, app, clean_devices, fake_sio, monkeypatch):
    from app.services import devices as svc
    from app.services.planner import _is_pending, _pending_approval_id
    from app.skills.registry import get_handler

    async def fake_lookup(query, ctx=None):
        return f"https://www.youtube.com/watch?v=jfKfPfyJRdk&q={query.replace(' ', '+')}", True

    monkeypatch.setattr(svc, "youtube_url_for", fake_lookup)
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher = make_dispatcher({"power": {"enabled": True}}, resolver=LaunchStub())
    agent = attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    handler = get_handler("device-controller")
    planner_call = {"request": "play some chill music on my gaming pc"}  # the planner adds the full user text

    res = asyncio.run(handler(ctx(), {**planner_call, "task": "play_youtube", "device": "Gaming PC", "text": "chill"}))
    assert res["done"] and res["summary"].startswith("Done on Gaming PC") and not _is_pending(res)
    assert ("open_url", "https://www.youtube.com/watch?v=jfKfPfyJRdk&q=chill") in dispatcher.runner.calls

    res = asyncio.run(handler(ctx(), {"request": "open spotify on the gaming pc", "task": "launch", "app": "Spotify"}))
    assert res["done"] and ("spawn", ["C:/Apps/Spotify.exe"]) in dispatcher.runner.calls

    res = asyncio.run(handler(ctx(), {"request": "shut it down", "task": "power", "device": "Gaming PC",
                                      "power_action": "shutdown"}))
    assert _is_pending(res) and _pending_approval_id(res) == res["approval_id"] and res["done"] is False
    assert [c["action"] for c in agent.commands].count("power") == 0

    res = asyncio.run(handler(ctx(), {"request": "launch something", "task": "launch", "device": "Gaming PC"}))
    assert res["ok"] is False and "which app" in res["error"]

    listed = asyncio.run(handler(ctx(), {"request": "what devices do I have", "task": "list"}))
    assert listed["done"] and "Gaming PC" in listed["summary"]

    blocked = asyncio.run(handler(ctx(), {"request": "block my gaming pc", "task": "block", "device_id": device_id}))
    assert _is_pending(blocked) and blocked["status"] == "awaiting_approval"


def test_system_debugger_app_mode(auth_client, clean_devices, fake_llm):
    from app.skills.registry import get_handler
    from app.skills.tools import TOOLS

    fake_llm.reply = "1. Restart the gateway model."
    res = asyncio.run(get_handler("system-debugger")(ctx(), {"request": "chat answers are very slow today",
                                                             "symptom": "chat answers are very slow today",
                                                             "project": "my-site"}))
    assert res["mode"] == "app" and res["done"] and "Restart the gateway" in res["summary"]
    for name in ("code.scan_vulns", "code.bug_hunt"):
        if name not in TOOLS:
            assert any(name in s for s in res["skipped"])
    if "system.status" in TOOLS:
        assert "system.status" not in " ".join(res["skipped"]) or "system.status:" in " ".join(res["skipped"])
    from app.skills.handlers.system_debugger import analyse_app

    findings = analyse_app({"providers": [{"name": "gateway", "label": "Gateway Gemma", "available": False,
                                          "last_error": "connect timeout"}],
                            "queue": {"accepting": False, "inflight": 4, "limit": 4},
                            "runtimes": [{"name": "flux", "state": "error"}], "skills": {"invalid": 2}},
                           {"items": [{"content": "job:chat.turn timed out after 120s"}]})
    text = " ".join(findings)
    for needle in ("Gateway Gemma is unavailable", "queue is full", "flux", "2 skill(s)", "timed out after 120s"):
        assert needle in text, needle
