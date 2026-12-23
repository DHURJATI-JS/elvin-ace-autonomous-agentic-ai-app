"""Android phones through a paired computer (the user, 2026-12-22: "Yes, do that" - Android control through ADB): the
agent's adb wrapper (fixed argv lists, everything for the phone's own shell quoted), its AI rules and policy upgrade,
the phones a heartbeat lists, the server's approvals, the phone.* tools end to end with a fake agent, and the
device-controller skill: the phone tools while a phone is connected, a direct answer with the steps while none is."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import base64
import io

import pytest

from tests.test_devices_support import (  # noqa: F401
    FakeRunner,
    attach_agent,
    clean_devices,
    fake_sio,
    load_agent,
    make_dispatcher,
    pair_device,
)

A = load_agent()
ADB = "C:/tools/platform-tools/adb.exe"
ONE_PHONE = ("List of devices attached\n"
             "R58N123ABC             device usb:1-1 product:o1s model:SM_G991B device:o1s transport_id:3\n")


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (1080, 2400), (30, 30, 60)).save(buf, "PNG")
    return buf.getvalue()


class PhoneRunner(FakeRunner):
    """adb as a connected phone answers it."""

    def __init__(self, devices: str = ONE_PHONE) -> None:
        super().__init__()
        self.devices_out = devices

    def run(self, argv, *, timeout=30.0, input_text=None, cwd=None, env=None):
        self.calls.append(("run", list(argv)))
        args = list(argv[1:])
        if args[:2] == ["devices", "-l"]:
            return 0, self.devices_out, ""
        if args[:1] == ["pair"]:
            return 0, f"Successfully paired to {args[1]} [guid=adb-R58N123ABC]", ""
        if args[:1] == ["connect"]:
            return 0, f"connected to {args[1]}", ""
        if len(args) >= 4 and args[0] == "-s" and args[2] == "shell":
            command = args[3]
            if command.startswith("pm list packages"):
                return 0, "package:com.google.android.youtube\npackage:com.spotify.music\npackage:com.whatsapp\n", ""
            if command == "dumpsys battery":
                return 0, "Current Battery Service state:\n  USB powered: true\n  level: 87\n", ""
            if command == "wm size":
                return 0, "Physical size: 1080x2400\n", ""
            if command.startswith("getprop ro.product.model"):
                return 0, "SM-G991B\n", ""
            if command.startswith("getprop ro.build.version.release"):
                return 0, "14\n", ""
            return 0, "Starting: Intent { act=android.intent.action.VIEW }\n", ""
        return 1, "", "unknown command"

    def run_out(self, argv, *, timeout):
        self.calls.append(("run_out", list(argv)))
        return 0, _png(), ""

    def shell(self) -> list[str]:
        return [c[1][4] for c in self.calls if c[0] == "run" and c[1][1:2] == ["-s"]]


def phone_dispatcher(policy: dict | None = None, runner: PhoneRunner | None = None, adb: str | None = ADB):
    runner = runner or PhoneRunner()
    return make_dispatcher(policy, runner=runner, adb=adb), runner


def handle(dispatcher, action: str, args: dict, **cmd) -> dict:
    return asyncio.run(dispatcher.handle({"action": action, "args": args, **cmd}))


# ------------------------------------------------------------------------------------------------ the agent
def test_the_agent_lists_phones_and_picks_the_only_ready_one():
    d, runner = phone_dispatcher()
    phones = d.adb.devices()
    assert phones == [{"serial": "R58N123ABC", "state": "device", "model": "SM G991B", "transport": "usb"}]
    assert d.adb.choose(None) == "R58N123ABC"
    runner.devices_out = ONE_PHONE + "192.168.1.20:41213     device product:oriole model:Pixel_6 transport_id:4\n"
    with pytest.raises(A.Refused, match="several phones are connected - say which one: SM G991B, Pixel 6"):
        d.adb.choose(None)
    runner.devices_out = "List of devices attached\nR58N123ABC unauthorized usb:1-1 transport_id:5\n"
    with pytest.raises(A.ActionError, match="accept it on the phone"):
        d.adb.choose(None)
    assert handle(d, "android_devices", {})["result"]["message"] == \
        "no phone is ready; 1 waiting for 'Allow USB debugging' on the phone"


def test_everything_for_the_phone_shell_is_quoted():
    d, runner = phone_dispatcher()
    url = "https://example.com/?a=1&b='x';reboot"
    assert handle(d, "android_open_url", {"url": url})["status"] == "ok"
    assert runner.shell()[-1] == ("am start -a android.intent.action.VIEW -d "
                                  "'https://example.com/?a=1&b='\\''x'\\'';reboot'")
    assert handle(d, "android_type", {"text": "hi there; reboot"}, approved=True)["status"] == "ok"
    assert runner.shell()[-1] == "input text 'hi%sthere;%sreboot'"
    assert handle(d, "android_type", {"text": "line\nbreak"}, approved=True)["status"] == "refused"
    assert handle(d, "android_open_url", {"url": "file:///sdcard/x"})["status"] == "refused"
    assert all(call[1][0] == ADB for call in runner.calls if call[0] == "run")  # never a shell on this computer


def test_apps_are_opened_by_name():
    d, runner = phone_dispatcher()
    out = handle(d, "android_launch_app", {"app": "YouTube"})
    assert out["result"]["package"] == "com.google.android.youtube"
    assert runner.shell()[-1] == "monkey -p com.google.android.youtube -c android.intent.category.LAUNCHER 1"
    assert handle(d, "android_launch_app", {"app": "Spotify"})["result"]["package"] == "com.spotify.music"
    assert "no app called Bank Robber" in handle(d, "android_launch_app", {"app": "Bank Robber"})["error"]


def test_the_screen_comes_back_as_a_picture_and_the_facts_as_text():
    d, _runner = phone_dispatcher()
    shot = handle(d, "android_screenshot", {})["result"]
    assert base64.b64decode(shot["image_b64"])[:3] == b"\xff\xd8\xff" and shot["width"] == 720
    assert (shot["screen_width"], shot["screen_height"]) == (1080, 2400)
    info = handle(d, "android_info", {})["result"]
    assert info["message"] == "SM-G991B · Android 14 · battery 87%" and info["charging"] is True


def test_the_ai_needs_an_approval_for_input_and_pairing():
    d, runner = phone_dispatcher()
    ai = {"requested_by": "ai"}
    for action, args in (("android_tap", {"x": 10, "y": 20}), ("android_swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}),
                         ("android_type", {"text": "hello"}), ("android_key", {"key": "enter"}),
                         ("android_pair", {"host": "192.168.1.20:37099", "code": "123456"})):
        out = handle(d, action, args, **ai)
        assert out["status"] == "refused" and A.NEEDS_APPROVAL in out["error"], action
    assert handle(d, "android_key", {"key": "home"}, **ai)["status"] == "ok"
    assert handle(d, "android_tap", {"x": 10, "y": 20}, approved=True, **ai)["status"] == "ok"
    assert runner.shell()[-1] == "input tap 10 20"


def test_pairing_stays_on_the_own_network():
    d, _runner = phone_dispatcher()
    assert handle(d, "android_pair", {"host": "8.8.8.8:5555", "code": "123456"})["status"] == "refused"
    assert handle(d, "android_pair", {"host": "192.168.1.20:37099", "code": "12"})["status"] == "refused"
    assert handle(d, "android_pair", {"host": "192.168.1.20:37099", "code": "123456"})["status"] == "ok"
    assert handle(d, "android_connect", {"host": "192.168.1.20:41213"})["result"]["message"] == \
        "connected to 192.168.1.20:41213"


def test_policy_and_capabilities():
    upgraded = A.Policy({"version": 6, "allow_commands": list(A.V6_ALLOW_COMMANDS)})
    assert set(A.ANDROID_SINCE_V7) <= set(upgraded.data["allow_commands"]) and upgraded.data["version"] == 7
    narrowed = A.Policy({"version": 6, "allow_commands": ["open_url"]})
    assert not set(A.ANDROID_SINCE_V7) & set(narrowed.data["allow_commands"])  # the owner's own list stays
    with_adb, _ = phone_dispatcher()
    assert set(A.ANDROID_SINCE_V7) <= set(with_adb.capabilities()) and "android" in A.agent_features(with_adb)
    without, _ = phone_dispatcher(adb=None)
    assert not [c for c in without.capabilities() if c.startswith("android_")]
    no_input, _ = phone_dispatcher({"android": {"input": False}})
    assert "android_screenshot" in no_input.capabilities() and "android_tap" not in no_input.capabilities()


# ------------------------------------------------------------------------------------------------ the server
def _heartbeat(sid: str, phones: list[dict] | None) -> None:
    from app.services import devices as svc

    asyncio.run(svc.agent_heartbeat(sid, {"cpu": 5, **({"android": phones} if phones is not None else {})}))


def _phones() -> list[dict]:
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    async def read() -> list[dict]:
        async with get_sessionmaker()() as db:
            return await svc.connected_phones(db)

    return asyncio.run(read())


@pytest.fixture
def phone_pc(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    dispatcher, runner = phone_dispatcher()
    agent = attach_agent(fake_sio, device_id, token, dispatcher=dispatcher)
    _heartbeat("sid-1", dispatcher.adb.devices())
    return {"id": device_id, "agent": agent, "runner": runner}


def test_the_heartbeat_lists_the_connected_phones(phone_pc, monkeypatch):
    from app.services import devices as svc

    (phone,) = _phones()
    assert (phone["model"], phone["serial"], phone["computer"], phone["state"]) == \
        ("SM G991B", "R58N123ABC", "Gaming PC", "device")
    monkeypatch.setattr(svc, "PHONE_FRESH_S", -1)  # the heartbeat is too old: the phone no longer counts
    assert _phones() == []
    monkeypatch.undo()
    _heartbeat("sid-1", [{"serial": "bad serial;rm", "state": "device"}, {"serial": "X1", "state": "weird"}])
    assert [(p["serial"], p["state"]) for p in _phones()] == [("X1", "unknown")]


def test_the_server_asks_first_for_what_the_ai_does_on_a_phone():
    from app.services.devices import needs_approval

    assert needs_approval("android_tap", {"x": 1, "y": 2}, "ai")[1] == "medium"
    assert needs_approval("android_type", {"text": "pay 500"}, "ai")[0].startswith("The AI wants to type “pay 500”")
    assert needs_approval("android_key", {"key": "power"}, "ai")[1] == "high"
    assert needs_approval("android_key", {"key": "back"}, "ai") is None
    assert needs_approval("android_open_url", {"url": "https://example.com"}, "ai") is None
    assert needs_approval("android_tap", {"x": 1, "y": 2}, "user") is None  # from the Devices page


def test_phone_tools_reach_the_phone_through_its_computer(phone_pc):
    from app.skills import tools as registry
    from app.skills.tools import ToolContext

    out = asyncio.run(registry.call("phone.launch_app", ToolContext(), {"app": "YouTube"}))
    assert out["ok"] and out["phone"] == "SM G991B" and out["via"] == "Gaming PC", out
    assert phone_pc["runner"].shell()[-1].startswith("monkey -p com.google.android.youtube")
    sent = phone_pc["agent"].commands[-1]
    assert sent["action"] == "android_launch_app" and sent["args"]["serial"] == "R58N123ABC"
    tap = asyncio.run(registry.call("phone.tap", ToolContext(), {"x": 100, "y": 200}))
    assert tap.get("status") == "pending_approval" or tap.get("approval_id"), tap
    assert not [c for c in phone_pc["runner"].shell() if c.startswith("input tap")]  # nothing tapped yet


def test_no_phone_means_a_clear_answer_with_the_steps(auth_client, clean_devices):
    from app.skills import tools as registry
    from app.skills.routing import cannot_here
    from app.skills.tools import ToolContext

    out = asyncio.run(registry.call("phone.open_url", ToolContext(), {"url": "https://example.com"}))
    assert out["ok"] is False and out["no_phone"] and "USB debugging" in out["error"]
    answer = asyncio.run(cannot_here("open YouTube on my phone"))
    assert answer.startswith("I can't control your phone right now: no Android phone is connected")
    assert "Elvin agent" in answer and "/devices" in answer
    assert "Apple lets no other computer" in asyncio.run(cannot_here("open YouTube on my iphone"))


def test_a_connected_phone_gets_the_request(phone_pc):
    from app.services.planner import detect_intents, rule_based_steps
    from app.skills.routing import cannot_here

    assert asyncio.run(cannot_here("open YouTube on my phone")) is None
    intent = detect_intents("open YouTube on my phone")
    assert intent.actionable and intent.intents[0] == "phone"
    steps = rule_based_steps(intent, "open YouTube on my phone", [])
    assert [(s.tool, s.args) for s in steps] == [("phone.launch_app", {"app": "YouTube"})]
