"""This PC: the device agent the server runs itself (app/services/local_agent.py).

The agent process is simulated (tests/test_devices_local_support.py ``LocalAgentSim``): it pairs through the real
pairing service from 127.0.0.1 and connects a fake agent (real dispatcher, fake screen / mouse / recording runner)
to the real ``/device`` handlers - nothing here starts a real agent or touches the real desktop.

Covered: the argv / environment / window flags of the child, pairing only after the approval (card, dedupe,
decline), the request running once the agent is online (network info posted in the chat), the Devices page API
(pair / stop / start / unpair / status), autostart and shutdown, failures (agent exits, never connects).
"""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from tests.conftest import ADMIN_PASS, api_headers
from tests.test_devices_local_support import (  # noqa: F401
    IPCONFIG,
    call_tool,
    chat_with_origin,
    local_pc,
    reset_local_agent,
    run_background,
    tool_ctx,
)
from tests.test_devices_support import clean_devices, fake_sio  # noqa: F401

APPROVE = {"approve": True, "password": ADMIN_PASS}  # pairing / starting this PC needs the password
PAIR = {"password": ADMIN_PASS}

def _setting() -> dict:
    from app.db.session import get_sessionmaker
    from app.services import local_agent as la
    from app.services.settings_store import get_setting

    async def run():
        async with get_sessionmaker()() as db:
            return await get_setting(db, la.LOCAL_AGENT_SETTING, {})

    return asyncio.run(run())


def _devices() -> list:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Device).order_by(Device.id))).scalars().all())

    return asyncio.run(run())


def _approval(approval_id: int):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def run():
        async with get_sessionmaker()() as db:
            return await db.get(Approval, approval_id)

    return asyncio.run(run())


def _messages(chat_id: int) -> list:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.chat import Message

    async def run():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Message).where(Message.chat_id == chat_id)
                                          .order_by(Message.id))).scalars().all())

    return asyncio.run(run())


# ----------------------------------------------------------------------------- the child process
def test_argv_is_fixed_and_uses_the_apps_own_venv_and_data_folder(client):
    from app.core.config import BASE_DIR, get_settings
    from app.services import local_agent as la

    argv = la.local_agent_argv("ABCD-EFGH")
    data = get_settings().DATA_DIR / "local-agent"
    assert argv[:6] == [la.python_exe(), "-I", "-u", "-X", "utf8", str(BASE_DIR / "agent" / "elvin_agent.py")]
    flags = {argv[i]: argv[i + 1] for i in range(6, len(argv) - 1, 2)}
    assert flags == {"--server": f"http://127.0.0.1:{get_settings().PORT}", "--pair": "ABCD-EFGH",
                     "--name": la.device_name(), "--config": str(data / "config.json"),
                     "--policy": str(data / "policy.json"), "--parent-pid": str(os.getpid())}
    assert la.device_name().endswith(" (this PC)")
    venv = BASE_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert la.python_exe() == (str(venv) if venv.is_file() else __import__("sys").executable)
    later = la.local_agent_argv()  # already paired: no code, no name
    assert "--pair" not in later and "--name" not in later and "--parent-pid" in later


def test_device_name_is_always_a_valid_device_name(monkeypatch):
    from app.services import devices as svc
    from app.services import local_agent as la

    for host in ("DESKTOP-AB12CD3", "my laptop!", "ÜBER/PC:1", "", "x" * 200):
        monkeypatch.setattr(la.socket, "gethostname", lambda h=host: h)
        assert svc.clean_device_name(la.device_name()) == la.device_name()


def test_child_env_drops_the_apps_settings_and_secrets(monkeypatch):
    from app.services import local_agent as la

    monkeypatch.setenv("SOME_SERVICE_TOKEN", "t0ken")
    monkeypatch.setenv("MY_API_KEY", "k3y")
    env = la.child_env()
    for name in ("SECRET_KEY", "DATA_ENCRYPTION_KEY", "DATABASE_URL", "ADMIN_PASSWORD", "ADMIN_USERNAME",
                 "SOME_SERVICE_TOKEN", "MY_API_KEY", "ENV_FILE", "GATEWAY_CONTROL_URL"):
        assert name not in env, name
    assert "PATH" in {k.upper() for k in env}


def test_spawn_has_no_console_window_and_never_a_shell(monkeypatch, tmp_path):
    from app.services import local_agent as la

    seen = {}

    class Recorder:
        def __init__(self, argv, **kwargs):
            seen.update(argv=argv, **kwargs)

    monkeypatch.setattr(la.subprocess, "Popen", Recorder)
    la._spawn(["python", "-I", "agent.py"], env={"PATH": "x"}, cwd=tmp_path, log_file=tmp_path / "agent.log")
    assert seen["argv"] == ["python", "-I", "agent.py"] and "shell" not in seen
    assert seen["stdin"] == subprocess.DEVNULL and seen["stderr"] == subprocess.STDOUT
    if os.name == "nt":
        assert seen["creationflags"] == subprocess.CREATE_NO_WINDOW
    assert (tmp_path / "agent.log").exists()


# ----------------------------------------------------------------------------- pairing only with the approval
def test_this_device_without_agent_offers_pairing_and_runs_the_request_after_approval(auth_client, local_pc):
    from app.services import local_agent as la

    chat = chat_with_origin("127.0.0.1")
    res = call_tool("device.network_info", {"device": "this device"}, tool_ctx(chat))
    assert res["status"] == "awaiting_approval" and res["done"] is False and res["approval_id"]
    assert "Nothing has been done" in res["message"] or "nothing has been done" in res["message"]
    assert local_pc.spawned == [] and _devices() == []  # never paired without the approval
    again = call_tool("device.launch_app", {"device": "my pc", "app": "ipconfig"}, tool_ctx(chat))
    assert again["approval_id"] == res["approval_id"]  # asking twice does not stack cards
    appr = _approval(res["approval_id"])
    assert appr.kind == la.LOCAL_AGENT_APPROVAL and appr.title == "Pair this PC so Elvin can control it"
    assert appr.status == "pending" and appr.chat_id == chat and appr.payload["op"] == "pair"
    assert appr.payload["then"] == {"tool": "device.network_info", "args": {"device": "this device"}}
    assert "network configuration" in appr.summary and "policy" in appr.summary

    decided = auth_client.post(f"/api/approvals/{appr.id}", json=APPROVE, headers=api_headers(auth_client))
    assert decided.status_code == 200 and decided.json()["result"]["status"] == "starting"
    run_background()  # the pairing runs in the background: approve returns at once

    (spawn,) = local_pc.spawned
    argv = spawn["argv"]
    assert argv[argv.index("--server") + 1].startswith("http://127.0.0.1:")
    assert argv[argv.index("--name") + 1] == la.device_name() and "--pair" in argv
    assert not {"SECRET_KEY", "ADMIN_PASSWORD", "DATABASE_URL"} & set(spawn["env"])
    (device,) = _devices()
    assert device.name == la.device_name() and device.info.get("this_pc") is True and device.online
    assert device.last_ip == "127.0.0.1"
    setting = _setting()
    assert setting["enabled"] is True and setting["device_id"] == device.id
    assert _approval(appr.id).status == "executed" and _approval(appr.id).result["ok"] is True
    ran = [c for c in local_pc.runner.calls if c[0] == "run"]
    assert ran and ran[0][1][0].lower().endswith("ipconfig.exe") and ran[0][1][1:] == ["/all"]
    report = _messages(chat)[-1]
    assert report.role == "assistant" and report.meta.get("local_agent") is True
    assert "This PC is ready" in report.content and "192.168.0.226/24" in report.content
    assert "```text" in report.content and "Host Name" in report.content


def test_declined_pairing_starts_nothing(auth_client, local_pc):
    chat = chat_with_origin("127.0.0.1")
    res = call_tool("device.launch_app", {"device": "this computer", "app": "notepad"}, tool_ctx(chat))
    assert res["status"] == "awaiting_approval" and "launch notepad" in res["message"]
    again = call_tool("device.type", {"device": "this device", "text": "hello"}, tool_ctx(chat))
    assert again["approval_id"] == res["approval_id"] and "launch notepad" in again["message"]  # what the card runs
    r = auth_client.post(f"/api/approvals/{res['approval_id']}", json={"approve": False},
                         headers=api_headers(auth_client))
    assert r.json()["status"] == "declined"
    run_background()
    assert local_pc.spawned == [] and _devices() == [] and not _setting().get("enabled")


def test_launch_after_pairing_still_follows_the_ai_rules(auth_client, local_pc):
    """The request that waited for pairing runs with every normal rule: a command runner still asks."""
    chat = chat_with_origin("127.0.0.1")
    res = call_tool("device.launch_app", {"device": "this pc", "app": "cmd", "args": ["/k", "ipconfig"]},
                    tool_ctx(chat))
    auth_client.post(f"/api/approvals/{res['approval_id']}", json=APPROVE, headers=api_headers(auth_client))
    run_background()
    report = _messages(chat)[-1].content
    assert "This PC is ready" in report and "approval" in report.lower()
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    assert any(a["kind"] == "device.command" and "cmd /k ipconfig" in a["summary"] for a in pending)
    assert [c for c in local_pc.runner.calls if c[0] in ("spawn", "open_console")] == []


def test_pairing_failure_leaves_nothing_half_paired(auth_client, local_pc):
    from app.services import local_agent as la

    local_pc.mode = "exit"
    result = asyncio.run(la.pair_this_pc(timeout=5))
    assert result["ok"] is False and "exited" in result["error"] and "invalid token" in result["error"]
    assert _devices() == [] and not _setting().get("enabled")
    status = asyncio.run(la.local_agent_status())
    assert status["state"] == "error" and status["error"]
    pairings = auth_client.get("/api/devices/pairings", headers=api_headers(auth_client)).json()["items"]
    assert pairings == []  # the code was cancelled
    local_pc.mode = "silent"
    result = asyncio.run(la.pair_this_pc(timeout=1))
    assert result["ok"] is False and "did not come online" in result["error"]
    assert local_pc.procs[-1].terminated


def test_a_locked_database_is_retried_and_other_failures_leave_nothing_half_paired(auth_client, local_pc,
                                                                                    monkeypatch):
    """SQLite says "database is locked" while the agent's own connection writes: the write is retried. Any other
    error after the agent started stops it and removes what it paired - never a running, unrecorded agent."""
    from sqlalchemy.exc import OperationalError

    from app.services import local_agent as la

    real, calls = la.set_setting, []

    async def flaky(db, key, value):
        calls.append(key)
        if len(calls) == 1:
            raise OperationalError("UPDATE app_settings", {}, Exception("database is locked"))
        return await real(db, key, value)

    monkeypatch.setattr(la, "set_setting", flaky)
    result = asyncio.run(la.pair_this_pc(timeout=10))
    assert result["ok"] and len(calls) >= 2 and _setting()["enabled"] is True
    asyncio.run(la.unpair_this_pc())

    async def broken(device_id):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(la, "_mark_this_pc", broken)
    result = asyncio.run(la.pair_this_pc(timeout=10))
    assert result["ok"] is False and "the database went away" in result["error"]
    assert local_pc.procs[-1].terminated and _devices() == [] and "token" not in la._config()
    status = asyncio.run(la.local_agent_status())
    assert status["state"] == "error" and not status["running"] and not status["enabled"]


# ----------------------------------------------------------------------------- Devices page
def test_devices_page_pair_stop_start_unpair(auth_client, local_pc):
    h = api_headers(auth_client)
    status = auth_client.get("/api/devices/local", headers=h).json()
    assert status["state"] == "not_paired" and status["paired"] is False and status["supported"] is True
    page = auth_client.get("/devices", headers={"accept": "text/html"}).text
    assert 'id="this-pc"' in page and "This PC" in page

    r = auth_client.post("/api/devices/local/pair", json={"password": ADMIN_PASS}, headers=h).json()
    assert r["ok"] and r["status"]["state"] == "online" and r["status"]["enabled"] is True
    device = r["status"]["device"]
    assert device["this_pc"] is True and device["online"] is True
    listed = auth_client.get("/api/devices", headers=h).json()["items"]
    assert [d["this_pc"] for d in listed] == [True]

    r = auth_client.post("/api/devices/local/stop", json={}, headers=h).json()
    assert r["stopped"] is True and r["status"]["state"] == "stopped" and r["status"]["enabled"] is False
    assert local_pc.procs[0].terminated

    r = auth_client.post("/api/devices/local/start", json={}, headers=h).json()
    assert r["ok"] and r["status"]["state"] == "online" and r["status"]["enabled"] is True
    assert "--pair" not in local_pc.spawned[1]["argv"]  # already paired: started with its saved token

    r = auth_client.delete("/api/devices/local", headers=h).json()
    assert r["unpaired"] is True and r["status"]["state"] == "not_paired"
    from app.services import local_agent as la

    assert _devices() == [] and "token" not in la._config() and not _setting().get("enabled")


def test_removing_the_this_pc_device_stops_its_agent(auth_client, local_pc):
    h = api_headers(auth_client)
    device_id = auth_client.post("/api/devices/local/pair", json=PAIR, headers=h).json()["device_id"]
    assert auth_client.delete(f"/api/devices/{device_id}", headers=h).json()["ok"]
    assert local_pc.procs[0].terminated and not _setting().get("enabled")
    assert auth_client.get("/api/devices/local", headers=h).json()["state"] == "not_paired"


# ----------------------------------------------------------------------------- autostart / shutdown
def test_autostart_runs_the_paired_agent_and_shutdown_stops_only_it(auth_client, local_pc):
    from app.services import local_agent as la

    assert asyncio.run(la.autostart(delay=0)) is None and local_pc.spawned == []  # not enabled: nothing
    h = api_headers(auth_client)
    auth_client.post("/api/devices/local/pair", json={"password": ADMIN_PASS}, headers=h)
    asyncio.run(la.shutdown_local_agent())  # server shutdown: stops its child, keeps autostart on
    assert local_pc.procs[0].terminated and _setting()["enabled"] is True
    la._STATE.__init__()  # a new server process

    result = asyncio.run(la.autostart(delay=0))
    assert result["ok"] and len(local_pc.spawned) == 2 and "--pair" not in local_pc.spawned[1]["argv"]
    assert asyncio.run(la.shutdown_local_agent()) is True and local_pc.procs[1].terminated
    assert asyncio.run(la.shutdown_local_agent()) is False  # nothing of ours is running any more


def test_autostart_turns_itself_off_when_the_device_is_gone(auth_client, local_pc):
    from app.services import local_agent as la

    h = api_headers(auth_client)
    device_id = auth_client.post("/api/devices/local/pair", json=PAIR, headers=h).json()["device_id"]
    asyncio.run(la.shutdown_local_agent())
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    async def remove():
        async with get_sessionmaker()() as db:
            await svc.remove_device(db, device_id)

    asyncio.run(remove())  # removed elsewhere (another worker, the database...)
    result = asyncio.run(la.autostart(delay=0))
    assert result == {"ok": False, "error": "not paired any more"} and len(local_pc.spawned) == 1
    assert _setting()["enabled"] is False


def test_startup_hook_never_starts_an_agent_in_tests(client):
    from app.core.config import get_settings
    from app.services import startup

    hook = next(fn for fn in startup._STARTUP if fn.__name__ == "_local_agent_autostart")
    assert get_settings().is_test
    tasks_before = len(startup._TASKS)
    asyncio.run(hook(get_settings()))
    assert len(startup._TASKS) == tasks_before


def test_crashed_enabled_agent_is_started_again_for_a_request(auth_client, local_pc):
    from app.services import local_agent as la

    h = api_headers(auth_client)
    auth_client.post("/api/devices/local/pair", json={"password": ADMIN_PASS}, headers=h)
    asyncio.run(la.shutdown_local_agent())  # like a crash: the process is gone, autostart still on
    chat = chat_with_origin("127.0.0.1")
    res = call_tool("device.network_info", {"device": "this device"}, tool_ctx(chat))
    assert res["ok"] and res["action"] == "network_info" and len(local_pc.spawned) == 2
    assert res["device"] == la.device_name() and "192.168.0.226/24" in res["summary"]


def test_agent_stopped_by_the_user_is_not_restarted_silently(auth_client, local_pc):
    h = api_headers(auth_client)
    auth_client.post("/api/devices/local/pair", json={"password": ADMIN_PASS}, headers=h)
    auth_client.post("/api/devices/local/stop", json={}, headers=h)  # the user stopped it: no silent restart
    chat = chat_with_origin("127.0.0.1")
    res = call_tool("device.network_info", {}, tool_ctx(chat))
    assert res["status"] == "awaiting_approval" and "is offline" in res["message"]
    assert len(local_pc.spawned) == 1  # asked, not started
    appr = _approval(res["approval_id"])
    assert appr.title == "Start Elvin's agent on this PC so it can control it" and appr.payload["op"] == "start"
    auth_client.post(f"/api/approvals/{appr.id}", json={"approve": True, "password": ADMIN_PASS}, headers=h)
    run_background()
    assert len(local_pc.spawned) == 2 and "--pair" not in local_pc.spawned[1]["argv"]  # started, not re-paired
    assert len(_devices()) == 1 and _setting()["enabled"] is True
    report = _messages(chat)[-1].content
    assert "This PC is ready" in report and "192.168.0.226/24" in report


def test_status_reports_unsupported_https_setups(client, monkeypatch):
    from app.services import local_agent as la

    monkeypatch.setattr(la, "_supported", lambda: (False, "the app runs on https (TLS)"))
    reset_local_agent()
    result = asyncio.run(la.pair_this_pc())
    assert result["ok"] is False and "https" in result["error"]
    offer = asyncio.run(la.request_local_agent(tool_ctx(None)))
    assert offer["ok"] is False and offer["retryable"] is False
    reset_local_agent()


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1"])
def test_device_list_says_browsers_are_not_devices(auth_client, local_pc, ip):
    chat = chat_with_origin(ip, label="Edge on Windows")
    listed = call_tool("device.list", {}, tool_ctx(chat))
    keys = list(listed)
    assert keys.index("note") < keys.index("devices") < keys.index("browsers")
    assert "NOT devices" in listed["note"] and "pair this PC" in listed["note"]
    assert listed["current"]["you_chat_from"] == f"Edge on Windows ({ip})"
    assert listed["current"]["this_device_is"].startswith("this PC - not paired yet")
    assert listed["this_pc"]["paired"] is False
    assert json.dumps(listed["browsers"])  # still there for device.block


def test_pairing_this_pc_needs_the_account_password(auth_client, monkeypatch):
    """Pairing lets Elvin control this PC's desktop: a signed-in session alone (e.g. a borrowed phone) is not enough."""
    from app.services import approvals
    from app.services import local_agent as la

    called = []

    async def fake_pair(by=""):
        called.append(by)
        return {"ok": True}

    monkeypatch.setattr(la, "pair_this_pc", fake_pair)
    h = api_headers(auth_client)
    for body in ({}, {"password": "wrong"}):
        r = auth_client.post("/api/devices/local/pair", json=body, headers=h)
        assert r.status_code == 403 and called == []
    assert la.LOCAL_AGENT_APPROVAL in approvals.PASSWORD_KINDS  # the chat card asks for it too
