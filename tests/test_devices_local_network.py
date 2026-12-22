"""network_info (read-only ipconfig / ip addr / ifconfig on a device), the policy version-2 migration, launching an
app with arguments (a visible console: cmd /k ipconfig) and "ipconfig" as an app being read instead of launched.

Agent-side tests use the real dispatcher with a recording runner: no command runs on this computer."""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import api_headers
from tests.test_devices_local_support import (  # noqa: F401
    IFCONFIG,
    IP_ADDR,
    IP_ROUTE,
    IPCONFIG,
    NETSTAT,
    MapRunner,
    call_tool,
    chat_with_origin,
    local_pc,
    tool_ctx,
)
from tests.test_devices_support import (  # noqa: F401
    FakeRunner,
    LaunchStub,
    attach_agent,
    clean_devices,
    fake_sio,
    load_agent,
    make_dispatcher,
    pair_device,
    wait_command,
)

A = load_agent()


def handle(dispatcher, action, args=None, *, approved=False, who="ai", cmd_id=1):
    return asyncio.run(dispatcher.handle({"id": cmd_id, "action": action, "args": args or {}, "approved": approved,
                                          "requested_by": who}))


# ----------------------------------------------------------------------------- the fixed, read-only commands
def test_network_plans_are_fixed_per_os():
    assert A.network_plan("windows", system_root=r"C:\Windows") == [[r"C:\Windows\System32\ipconfig.exe", "/all"]]
    assert A.network_plan("linux") == [["ip", "addr"], ["ip", "route"]]
    assert A.network_plan("macos") == [["/sbin/ifconfig"], ["/usr/sbin/netstat", "-rn"]]


def test_windows_network_info_runs_ipconfig_all_and_parses_it():
    runner = FakeRunner(out=IPCONFIG)
    d = make_dispatcher(runner=runner)
    out = handle(d, "network_info", {"anything": "ignored"})  # no argument ever reaches the command
    assert out["status"] == "ok", out
    ((kind, argv),) = runner.calls
    assert kind == "run" and argv[0].lower().endswith("\\system32\\ipconfig.exe") and argv[1:] == ["/all"]
    r = out["result"]
    assert r["hostname"] == "HOSTPC" and r["command"] == "ipconfig /all"
    wifi = next(a for a in r["adapters"] if a["name"] == "Wi-Fi")
    assert wifi["ipv4"] == ["192.168.0.226/24"] and wifi["gateway"] == ["fe80::1%12", "192.168.0.1"]
    assert wifi["dns"] == ["192.168.0.1", "1.1.1.1"] and wifi["mac"] == "A8-6D-AA-11-22-33" and wifi["dhcp"] is True
    eth = next(a for a in r["adapters"] if a["name"] == "Ethernet")
    assert eth["status"] == "disconnected" and not eth["ipv4"]
    assert r["message"] == ("HOSTPC - Wi-Fi: IPv4 192.168.0.226/24, gateway 192.168.0.1, DNS 192.168.0.1, 1.1.1.1, "
                            "MAC A8-6D-AA-11-22-33 (+1 other adapter(s): disconnected or without an address)")
    assert r["text"].startswith("$ ipconfig /all\nWindows IP Configuration") and "Lease Expires" in r["text"]


def test_linux_and_macos_network_info():
    runner = MapRunner({"ip addr": IP_ADDR, "ip route": IP_ROUTE})
    out = handle(make_dispatcher(os_name="linux", runner=runner), "network_info")
    assert [c[1] for c in runner.calls] == [["ip", "addr"], ["ip", "route"]]
    eth0 = next(a for a in out["result"]["adapters"] if a["name"] == "eth0")
    assert eth0["ipv4"] == ["192.168.0.10/24"] and eth0["gateway"] == ["192.168.0.1"] and eth0["status"] == "up"
    assert eth0["mac"] == "52:54:00:12:34:56"
    assert next(a for a in out["result"]["adapters"] if a["name"] == "wlan0")["status"] == "down"
    assert "eth0: IPv4 192.168.0.10/24, gateway 192.168.0.1" in out["result"]["message"]
    assert "$ ip addr" in out["result"]["text"] and "$ ip route" in out["result"]["text"]

    runner = MapRunner({"ifconfig": IFCONFIG, "netstat -rn": NETSTAT})
    out = handle(make_dispatcher(os_name="macos", runner=runner), "network_info")
    assert [c[1] for c in runner.calls] == [["/sbin/ifconfig"], ["/usr/sbin/netstat", "-rn"]]
    en0 = next(a for a in out["result"]["adapters"] if a["name"] == "en0")
    assert en0["ipv4"] == ["192.168.0.20/24"] and en0["gateway"] == ["192.168.0.1"] and en0["status"] == "active"
    msg = out["result"]["message"]
    assert "en0: IPv4 192.168.0.20/24, gateway 192.168.0.1" in msg and "utun0" not in msg  # link-local only


def test_network_info_redacts_secrets_and_caps_the_text():
    leaky = IPCONFIG + "   Wi-Fi Password . . . . . . . . . : hunter2\n   api_key = sk-123456\n"
    out = handle(make_dispatcher(runner=FakeRunner(out=leaky)), "network_info")
    text = out["result"]["text"]
    assert "hunter2" not in text and "sk-123456" not in text and text.count("[redacted]") == 2
    assert "Physical Address. . . . . . . . . : A8-6D-AA-11-22-33" in text  # MAC addresses are not secrets
    huge = "\n".join(f"   Line {i} . . . . : {'x' * 500}" for i in range(2000))
    out = handle(make_dispatcher(runner=FakeRunner(out=huge)), "network_info")
    text = out["result"]["text"]
    assert len(text) <= A.NETWORK_TEXT_MAX + 40 and "more lines)" in text
    assert max(len(line) for line in text.splitlines()) <= A.NETWORK_LINE_MAX


def test_network_info_failure_is_reported():
    out = handle(make_dispatcher(runner=FakeRunner(rc=1, out="", err="ipconfig is blocked")), "network_info")
    assert out["status"] == "error" and "ipconfig is blocked" in out["error"]


def test_network_info_needs_no_gui_and_is_a_default_capability():
    d = make_dispatcher()
    assert "network_info" in d.capabilities()
    assert "network_info" in A.DEFAULT_POLICY["allow_commands"] and A.DEFAULT_POLICY["version"] >= 2
    denied = make_dispatcher({"deny_commands": ["network_info"]})
    assert "network_info" not in denied.capabilities()
    assert handle(denied, "network_info")["status"] == "refused" and denied.runner.calls == []


# ----------------------------------------------------------------------------- policy version 2
def test_v1_default_policies_get_network_info_but_narrowed_ones_do_not():
    untouched = {"version": 1, "allow_commands": list(A.V1_ALLOW_COMMANDS)}
    assert A.Policy(untouched).command_allowed("network_info")[0]
    assert A.Policy(untouched).data["version"] >= 2  # 1.2: chained on to version 3 (window actions)
    narrowed = {"version": 1, "allow_commands": ["open_url", "screenshot"]}
    assert not A.Policy(narrowed).command_allowed("network_info")[0]
    denied = {"version": 1, "allow_commands": list(A.V1_ALLOW_COMMANDS), "deny_commands": ["network_info"]}
    assert not A.Policy(denied).command_allowed("network_info")[0]
    assert A.Policy({"power": {"enabled": True}, "allow_commands": ["open_url"]}).command_allowed("open_url")[0]


def test_policy_file_is_not_rewritten_by_the_migration(tmp_path):
    import json

    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "allow_commands": list(A.V1_ALLOW_COMMANDS)}), encoding="utf-8")
    policy = A.Policy.load(path)
    assert policy.command_allowed("network_info")[0]
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1


# ----------------------------------------------------------------------------- launch_app with arguments
def test_server_rules_for_app_arguments():
    from app.services import devices as svc

    _spec, args = svc.validate_command("launch_app", {"app": "cmd", "args": ["/k", "ipconfig"]})
    reason, risk = svc.needs_approval("launch_app", args, "ai")
    assert risk == "high" and "cmd /k ipconfig" in reason
    _spec, args = svc.validate_command("launch_app", {"app": "notepad", "args": ["notes.txt"]})
    assert svc.needs_approval("launch_app", args, "ai")[1] == "medium"  # even an everyday app asks with args
    assert svc.needs_approval("launch_app", {"app": "notepad"}, "ai") is None
    for bad in (["/c", "rd /s /q C:\\"], ["-c", "rm -rf /"], ["a\nb"]):
        with pytest.raises(svc.DeviceError):
            svc.validate_command("launch_app", {"app": "cmd", "args": bad})
    with pytest.raises(svc.DeviceError):
        svc.validate_command("launch_app", {"app": "cmd", "args": []})
    assert svc.describe("launch_app", {"app": "cmd", "args": ["/k", "ipconfig"]}) == "launching cmd /k ipconfig"
    for name in ("ipconfig", "IPCONFIG.exe", "ipconfig /all", "ifconfig", "ip addr", "network info"):
        assert svc.is_network_command(name), name
    for name in ("notepad", "cmd", "ipconfig-tool", "chrome"):
        assert not svc.is_network_command(name), name


class ConsoleRunner(FakeRunner):
    def open_console(self, argv, *, cwd=None):
        self.calls.append(("open_console", list(argv)))


def test_agent_opens_a_visible_console_only_when_approved_and_allowed():
    allow_cmd = {"apps": {"deny": []}}
    runner = ConsoleRunner()
    d = make_dispatcher(allow_cmd, runner=runner, resolver=LaunchStub())
    out = handle(d, "launch_app", {"app": "cmd", "args": ["/k", "ipconfig"]})  # the AI, not approved
    assert out["status"] == "refused" and "arguments" in out["error"] and runner.calls == []
    out = handle(d, "launch_app", {"app": "cmd", "args": ["/k", "ipconfig"]}, approved=True)
    assert out["status"] == "ok" and out["result"]["via"] == "console"
    assert runner.calls == [("open_console", ["C:/Apps/cmd.exe", "/k", "ipconfig"])]
    out = handle(d, "launch_app", {"app": "cmd", "args": ["/c", "del /s /q C:\\x"]}, approved=True)
    assert out["status"] == "refused" and len(runner.calls) == 1
    default = make_dispatcher(runner=ConsoleRunner(), resolver=LaunchStub())  # the default policy denies cmd
    out = handle(default, "launch_app", {"app": "cmd", "args": ["/k", "ipconfig"]}, approved=True)
    assert out["status"] == "refused" and "policy" in out["error"] and default.runner.calls == []


def test_gui_apps_with_arguments_are_spawned_normally():
    runner = ConsoleRunner()
    d = make_dispatcher(runner=runner, resolver=LaunchStub())
    out = handle(d, "launch_app", {"app": "notepad", "args": ["notes.txt"]}, approved=True)
    assert out["status"] == "ok" and runner.calls == [("spawn", ["C:/Apps/notepad.exe", "notes.txt"])]


# ----------------------------------------------------------------------------- through the server and the tools
def test_network_info_tool_on_a_paired_agent_with_output_link(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    res = call_tool("device.network_info", {"device": "Gaming PC"})
    assert res["ok"] and res["done"] and res["action"] == "network_info" and res["device"] == "Gaming PC"
    keys = list(res)
    assert keys[:4] == ["ok", "done", "device", "summary"]  # the digest survives the planner's short observation
    assert "IPv4 192.168.0.226/24" in res["summary"] and res["adapters"][0]["name"] == "Ethernet"
    assert agent.commands[0]["action"] == "network_info" and agent.commands[0]["args"] == {}
    (link,) = res["artifacts"]
    assert link["type"] == "link" and link["url"] == f"/api/devices/commands/{res['command_id']}/output"
    text = auth_client.get(link["url"], headers=api_headers(auth_client))
    assert text.status_code == 200 and text.headers["content-type"].startswith("text/plain")
    assert text.text.startswith("$ ipconfig /all") and text.headers["x-content-type-options"] == "nosniff"
    done = wait_command(auth_client, res["command_id"])
    assert done["status"] == "ok" and done["summary"].startswith("HOSTPC - Wi-Fi")
    shot = call_tool("device.screenshot", {"device": "Gaming PC"})
    assert auth_client.get(f"/api/devices/commands/{shot['command_id']}/output",
                           headers=api_headers(auth_client)).status_code == 404  # no text output


def test_launching_ipconfig_reads_it_instead(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    res = call_tool("device.launch_app", {"device": "Gaming PC", "app": "ipconfig"})
    assert res["ok"] and res["action"] == "network_info" and "console command" in res["note"]
    assert [c["action"] for c in agent.commands] == ["network_info"]
    assert not [c for c in agent.dispatcher.runner.calls if c[0] in ("spawn", "startfile")]


def test_old_agents_without_network_info_get_a_clear_answer(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Old PC")
    attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher({"allow_commands": ["open_url"]}))
    res = call_tool("device.network_info", {"device": "Old PC"})
    assert res["ok"] is False and "version 1.1" in res["error"] and res["retryable"] is False


def test_network_info_is_a_private_read_for_the_planner():
    from app.skills.tools import PRIVATE, READ, TOOLS, flow

    assert flow("device.network_info") == (PRIVATE, READ)
    assert flow("device.command", {"action": "network_info"}) == (PRIVATE, READ)
    assert not TOOLS["device.network_info"].needs_approval
    assert TOOLS["device.network_info"].params["required"] == []
