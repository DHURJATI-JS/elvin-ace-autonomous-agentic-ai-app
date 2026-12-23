"""run_console (agent 1.4, policy v5): the strict console allow-list (agent + server parse alike), the non-elevated
argv, the elevated (UAC) command line built from validated parts only, UTF-16 output, the server's risk/approval
rules and the device tool end to end with a fake agent. Nothing elevated ever runs: the UAC path is mocked."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import json
import os
import sys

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
SFC_TEXT = ("Beginning system scan.  This process will take some time.\r\r\n\r\r\nVerification 100% complete.\r\r\n"
            "Windows Resource Protection did not find any integrity violations.\r\r\n")
IPCONFIG = b"Windows IP Configuration\r\n\r\n   Host Name . . . . . . . . . . . . : GAMER\r\n"


class ConsoleRunner(FakeRunner):
    """Records console runs; the elevated path is a mock that writes what an elevated sfc would (UTF-16)."""

    def __init__(self, *, out: bytes = IPCONFIG, rc: int = 0, elevated_rc: int = 0, uac_declined: bool = False):
        super().__init__()
        self.console_out, self.console_rc = out, rc
        self.elevated_rc, self.uac_declined = elevated_rc, uac_declined

    def run_bytes(self, argv, *, timeout):
        self.calls.append(("run_bytes", list(argv), timeout))
        return self.console_rc, self.console_out

    def run_elevated(self, argv, *, env, timeout):
        self.calls.append(("run_elevated", list(argv), dict(env), timeout))
        if self.uac_declined:
            return 1, ("Start-Process : This command cannot be run due to the error: The operation was canceled by "
                       "the user.")
        out_file = env["ELVIN_RUN_ARGS"].rsplit('> "', 1)[1].split('"', 1)[0]
        with open(out_file, "wb") as fh:
            fh.write(SFC_TEXT.encode("utf-16-le"))
        return self.elevated_rc, ""


def handle(dispatcher, action, args, *, approved=False, requested_by="ai"):
    return asyncio.run(dispatcher.handle({"id": 1, "action": action, "args": args, "approved": approved,
                                          "requested_by": requested_by}))


# ============================================================================== allow-list parsing
@pytest.mark.parametrize("command,label,admin", [
    ("ipconfig", "ipconfig", False), ("IPCONFIG.EXE /ALL", "ipconfig /all", False),
    ("ping -n 4 8.8.8.8", "ping -n 4 8.8.8.8", False), ("ping /n 2 -4 Example.com", "ping -n 2 -4 example.com", False),
    ("tracert -d -h 10 1.1.1.1", "tracert -d -h 10 1.1.1.1", False), ("nslookup example.com 1.1.1.1",
                                                                       "nslookup example.com 1.1.1.1", False),
    ("systeminfo", "systeminfo", False), ("getmac /v", "getmac /v", False), ("whoami", "whoami", False),
    ("netstat -ano", "netstat -ano", False), ("sfc /scannow", "sfc /scannow", True),
    ("sfc /VERIFYONLY", "sfc /verifyonly", True), ("chkdsk /scan", "chkdsk /scan", True),
    ("chkdsk c: /scan", "chkdsk C: /scan", True),
    ("DISM /Online /Cleanup-Image /RestoreHealth", "dism /online /cleanup-image /restorehealth", True),
    ("dism /online /cleanup-image /checkhealth", "dism /online /cleanup-image /checkhealth", True),
])
def test_allow_list_accepts_exact_forms(command, label, admin):
    parsed = A.parse_console(command)
    assert parsed["label"] == label and parsed["admin"] is admin and parsed["maintenance"] is admin
    assert A.parse_console(label.split()) == parsed  # the list form (what the server sends) parses alike


@pytest.mark.parametrize("command", [
    "sfc /scannow & del x", "sfc /scannow && calc", "sfc /scannow | more", "ipconfig > out.txt", "ping $(whoami)",
    "ping `id`", "ping x.com;calc", "ping %COMPUTERNAME%", "ping ^calc", "ipconfig /all\ncalc", "ping 'x.com'",
    'ping "x.com"', "format c:", "del x", "cmd /c ipconfig", "powershell ipconfig", "calc",
    r"C:\Windows\System32\sfc.exe /scannow", "./ipconfig", "sfc", "sfc /scannow /offbootdir", "sfc /scannow x",
    "chkdsk C: /f", "chkdsk /r", "chkdsk /scan /forceofflinefix", "ipconfig /release", "ipconfig /flushdns",
    "netstat 5", "netstat -ano 5", "ping -t x.com", "ping -n 99 x.com", "ping -n x.com", "ping -n 4 -n 5 x.com",
    "ping", "ping a.com b.com", "nslookup -type=any x.com", "tracert -h 99 x.com",
    "dism /online /cleanup-image /startcomponentcleanup", "dism /online /disable-feature", "whoami /all /fo csv",
    "", "   ", "x" * 300,
])
def test_allow_list_rejects_everything_else(command):
    with pytest.raises(ValueError):
        A.parse_console(command)


def test_server_parses_with_the_same_allow_list():
    from app.services import devices as svc

    assert svc.parse_console("sfc /scannow") == A.parse_console("sfc /scannow")
    assert svc.console_args("sfc /scannow") == {"program": "sfc", "args": ["/scannow"], "elevated": True}
    assert svc.console_args("ipconfig /all") == {"program": "ipconfig", "args": ["/all"]}
    assert svc.console_args("whoami", True) == {"program": "whoami", "args": [], "elevated": True}
    with pytest.raises(ValueError):
        svc.console_args("sfc /scannow & del x")


# ============================================================================== argv, elevation, decoding
def test_non_elevated_argv_is_the_full_system32_path(monkeypatch):
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    assert A.console_argv(A.parse_console("ipconfig /all"), r"C:\Windows") == [
        r"C:\Windows\System32\ipconfig.exe", "/all"]
    assert A.console_argv(A.parse_console("ping -n 2 example.com"), r"D:\Win") == [
        r"D:\Win\System32\ping.exe", "-n", "2", "example.com"]


def test_elevated_command_line_holds_only_validated_parts(monkeypatch):
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    out_file = r"D:\Temp Files\elvin-console-1.txt"  # a space in the path stays inside the quotes
    argv, env = A.elevated_plan(A.parse_console("SFC.exe /ScanNow"), out_file, r"C:\Windows")
    assert argv == [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-NonInteractive",
                    "-Command", A.ELEVATE_SCRIPT]
    assert "-Verb RunAs" in A.ELEVATE_SCRIPT and "$env:ELVIN_RUN_ARGS" in A.ELEVATE_SCRIPT  # fixed script, normal UAC
    assert env == {"ELVIN_RUN_FILE": r"C:\Windows\System32\cmd.exe",
                   "ELVIN_RUN_ARGS": rf'/d /s /c ""C:\Windows\System32\sfc.exe" /scannow > "{out_file}" 2>&1"'}
    # a tampered dict is parsed again: nothing but the allow-listed parts reaches the command line
    for bad in ({"program": "sfc", "args": ["/scannow", "&", "calc"]}, {"program": "cmd", "args": ["/c", "calc"]},
                {"program": "sfc", "args": ['/scannow"', "&calc"]}):
        with pytest.raises(ValueError):
            A.elevated_plan(bad, out_file, r"C:\Windows")
    for bad_file in (r'C:\Temp\a" & calc & ".txt', r"C:\Temp\%PATH%.txt", "relative.txt", "C:\\Temp\\a\r\nb.txt"):
        with pytest.raises(A.ActionError):
            A.elevated_plan(A.parse_console("sfc /scannow"), bad_file, r"C:\Windows")


def test_utf16_and_code_page_output_is_decoded():
    assert A.decode_console(SFC_TEXT.encode("utf-16-le")).startswith("Beginning system scan.")
    assert "\r\r\n" not in A.decode_console(SFC_TEXT.encode("utf-16-le"))
    assert A.decode_console(b"\xff\xfe" + "Überprüfung 100 %".encode("utf-16-le")) == "Überprüfung 100 %"
    assert A.decode_console("Prüfung".encode("utf-16-be").join([b"\xfe\xff", b""])) == "Prüfung"
    assert A.decode_console("Hôte".encode("cp850"), "cp850") == "Hôte"
    assert A.decode_console(IPCONFIG).startswith("Windows IP Configuration")


# ============================================================================== the agent's dispatcher
def test_ipconfig_runs_without_approval_and_returns_output_and_exit_code():
    runner = ConsoleRunner()
    d = make_dispatcher(runner=runner)
    assert "run_console" in d.capabilities()
    out = handle(d, "run_console", {"program": "ipconfig", "args": ["/all"]})
    assert out["status"] == "ok", out
    res = out["result"]
    assert res["exit_code"] == 0 and res["command"] == "ipconfig /all" and res["elevated"] is False
    assert "Host Name" in res["text"]
    [(kind, argv, timeout)] = runner.calls
    assert kind == "run_bytes" and argv[0].lower().endswith("\\ipconfig.exe") and argv[1:] == ["/all"]
    assert timeout == 60


def test_sfc_needs_the_apps_approval_then_runs_through_the_mocked_uac_path():
    runner = ConsoleRunner(elevated_rc=0)
    d = make_dispatcher(runner=runner)
    refused = handle(d, "run_console", {"program": "sfc", "args": ["/scannow"], "elevated": True})
    assert refused["status"] == "refused" and "approval" in refused["error"] and runner.calls == []
    refused = handle(d, "run_console", {"program": "sfc", "args": ["/scannow"]}, requested_by="user")
    assert refused["status"] == "refused"  # even from the Devices page: sfc always needs the approval
    out = handle(d, "run_console", {"program": "sfc", "args": ["/scannow"], "elevated": True, "timeout_s": 1800},
                 approved=True)
    assert out["status"] == "ok", out
    assert out["result"]["elevated"] is True and out["result"]["exit_code"] == 0
    assert "did not find any integrity violations" in out["result"]["text"]
    [(kind, argv, env, timeout)] = runner.calls
    assert kind == "run_elevated" and argv[-1] == A.ELEVATE_SCRIPT and timeout == 1800
    out_file = env["ELVIN_RUN_ARGS"].rsplit('> "', 1)[1].split('"', 1)[0]
    assert '\\sfc.exe" /scannow > "' in env["ELVIN_RUN_ARGS"] and not os.path.exists(out_file)  # temp file removed


def test_declined_uac_prompt_reports_that_nothing_ran():
    d = make_dispatcher(runner=ConsoleRunner(uac_declined=True))
    out = handle(d, "run_console", {"program": "dism", "args": ["/online", "/cleanup-image", "/checkhealth"],
                                    "elevated": True}, approved=True)
    assert out["status"] == "error" and "UAC prompt" in out["error"] and "declined" in out["error"]


def test_policy_limits_and_refusals():
    runner = ConsoleRunner(out=b"x" * 5000)
    d = make_dispatcher({"console": {"max_output_kb": 1, "max_timeout_s": 30}}, runner=runner)
    out = handle(d, "run_console", {"program": "ping", "args": ["-n", "2", "example.com"], "timeout_s": 500})
    assert out["status"] == "ok" and len(out["result"]["text"]) <= 1024 and out["result"]["truncated"] is True
    assert runner.calls[0][2] == 30  # capped by console.max_timeout_s
    narrowed = make_dispatcher({"console": {"allowed": ["ipconfig"]}}, runner=ConsoleRunner())
    assert handle(narrowed, "run_console", {"program": "whoami"})["status"] == "refused"
    off = make_dispatcher({"console": {"enabled": False}}, runner=ConsoleRunner())
    assert "run_console" not in off.capabilities()
    assert "disabled" in handle(off, "run_console", {"program": "whoami"})["error"]
    no_admin = make_dispatcher({"console": {"allow_elevated": False}}, runner=ConsoleRunner())
    out = handle(no_admin, "run_console", {"program": "sfc", "args": ["/scannow"], "elevated": True}, approved=True)
    assert out["status"] == "refused" and "allow_elevated" in out["error"]
    linux = make_dispatcher(os_name="linux", runner=ConsoleRunner())
    assert "run_console" not in linux.capabilities()
    for bad in ({"program": "sfc", "args": ["/scannow", "&", "del", "x"]}, {"program": "cmd", "args": ["/c", "dir"]},
                {"program": "ipconfig", "args": ["/release"]}):
        out = handle(d, "run_console", bad, approved=True)
        assert out["status"] == "refused", bad


def test_policy_v4_defaults_get_run_console_but_narrowed_ones_do_not(tmp_path):
    v4 = {"version": 4, "allow_commands": list(A.V4_ALLOW_COMMANDS)}
    assert A.Policy(v4).data["version"] == 7 and A.Policy(v4).command_allowed("run_console")[0]
    narrowed = A.Policy({"version": 4, "allow_commands": ["open_url", "screenshot"]})
    assert not narrowed.command_allowed("run_console")[0] and narrowed.data["version"] == 4
    denied = A.Policy({**v4, "deny_commands": ["run_console"]})
    assert not denied.command_allowed("run_console")[0]
    fresh = A.Policy.load(tmp_path / "policy.json")
    assert fresh.data["version"] == 7 and fresh.section("console")["enabled"] is True
    assert {"ipconfig", "sfc", "dism", "chkdsk"} <= set(fresh.section("console")["allowed"])
    example = json.loads((A.Path(A.__file__).parent / "policy.example.json").read_text(encoding="utf-8"))
    assert example["version"] == 6 and "run_console" in example["allow_commands"] and "console" in example
    assert A.VERSION == "1.6.0" and "run_console" in A.ACTIONS


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console programs")
def test_real_whoami_runs_non_elevated():
    """A real, read-only, non-elevated run (whoami): argv from the allow-list, no shell, output decoded."""
    rc, data = A.Runner().run_bytes(A.console_argv(A.parse_console("whoami")), timeout=30)
    assert rc == 0 and "\\" in A.decode_console(data, A.console_encoding("windows")).strip()


# ============================================================================== the server's rules
def test_server_risk_and_approval_rules():
    from app.services import devices as svc
    from app.skills.tools import call_risk, call_rule_reason, flow

    _spec, args = svc.validate_command("run_console", {"program": "SFC", "args": ["/SCANNOW"]})
    assert args == {"program": "sfc", "args": ["/scannow"], "timeout_s": svc.CONSOLE_MAX_TIMEOUT_S, "elevated": True}
    assert svc.validate_command("run_console", args)[1] == args  # idempotent (the approval compares them)
    for who in ("ai", "user"):  # sfc / DISM / chkdsk / elevated: always an approval, high risk
        reason, risk = svc.needs_approval("run_console", args, who)
        assert risk == "high" and "UAC" in reason
    _spec, ip = svc.validate_command("run_console", {"program": "ipconfig", "args": ["/all"]})
    assert svc.needs_approval("run_console", ip, "ai") is None and "elevated" not in ip
    _spec, elevated = svc.validate_command("run_console", {"program": "whoami", "elevated": True})
    assert svc.needs_approval("run_console", elevated, "ai")[1] == "high"
    assert not svc.password_required("run_console", args, "ai")
    for bad in ({"program": "sfc", "args": ["/scannow", "&", "del", "x"]}, {"program": "cmd", "args": ["/c", "x"]},
                {"program": "chkdsk", "args": ["C:", "/f"]}):
        with pytest.raises(svc.DeviceError) as exc:
            svc.validate_command("run_console", bad)
        assert exc.value.status_code == 403
    assert "as administrator" in svc.describe("run_console", args)

    assert call_risk("device.run_console", {"device": "x", "command": "sfc /scannow"}) == ("high", False)
    assert call_rule_reason("device.run_console", {"device": "x", "command": "sfc /scannow"})
    assert call_risk("device.run_console", {"device": "x", "command": "ipconfig /all"}) == ("low", False)
    assert call_rule_reason("device.run_console", {"device": "x", "command": "ipconfig /all"}) is None
    assert call_rule_reason("device.command", {"device": "x", "action": "run_console",
                                               "args": {"program": "dism", "args": ["/online", "/cleanup-image",
                                                                                    "/restorehealth"]}})
    assert call_risk("device.command", {"device": "x", "action": "run_console",
                                        "args": {"program": "sfc", "args": ["/scannow"]}})[0] == "high"
    assert flow("device.run_console", {"command": "ipconfig /all"}).effect == "read"
    assert flow("device.run_console", {"command": "ping example.com"}).effect != "read"  # reaches a named host
    assert flow("device.run_console", {"command": "sfc /scannow"}).effect != "read"


# ============================================================================== end to end (fake agent)
def test_ipconfig_through_run_console_needs_no_approval(auth_client, app, clean_devices, fake_sio):
    from tests.test_devices_tools import call, ctx

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher(runner=ConsoleRunner()))
    c = ctx()
    res = call("device.run_console", {"device": "Gaming PC", "command": "ipconfig /all"}, c)
    assert res["ok"] and res["done"] and res["exit_code"] == 0 and res["command"] == "ipconfig /all"
    assert "Host Name" in res["text"] and res["artifacts"][0]["url"].endswith("/output")
    [sent] = agent.commands
    assert sent["action"] == "run_console" and sent["args"]["program"] == "ipconfig" and sent["approved"] is False
    r = auth_client.get(res["artifacts"][0]["url"])
    assert r.status_code == 200 and "Host Name" in r.text
    bad = call("device.run_console", {"device": "Gaming PC", "command": "sfc /scannow & del x"})
    assert bad["ok"] is False and "Not run" in bad["error"] and len(agent.commands) == 1


def test_sfc_through_run_console_waits_for_approval_then_runs(auth_client, app, clean_devices, fake_sio):
    from tests.test_devices_tools import _planner_approval, call, ctx

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    runner = ConsoleRunner()
    agent = attach_agent(fake_sio, device_id, token, dispatcher=make_dispatcher(runner=runner))
    res = call("device.run_console", {"device": "Gaming PC", "command": "sfc /scannow"})
    assert res["status"] == "awaiting_approval" and res["done"] is False and agent.commands == []
    shown = {"device": "Gaming PC", "command": "sfc /scannow"}
    approval_id = _planner_approval("approved", "device.run_console", shown)  # the chat approved this exact call
    c = ctx()
    c.extra.update({"approved": True, "approval_id": approval_id})
    res = call("device.run_console", shown, c)
    assert res["ok"] and res["elevated"] is True and "integrity violations" in res["text"], res
    [sent] = agent.commands
    assert sent["approved"] is True and sent["args"]["elevated"] is True
    assert [k[0] for k in runner.calls] == ["run_elevated"]
