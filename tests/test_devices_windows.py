"""The right window (agent 1.2, agent/elvin_agent.py): expect_window refuses and names the window that really has the
focus - nothing is typed, pressed or clicked into it -, focus_window (incl. the Win32 foreground-lock workaround),
list_windows, regions inside a window, read-only locate (ocr_screen find), window matching and the policy v3
migration. Everything runs on fakes: no real window, mouse or keyboard is touched."""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.test_devices_support import load_agent
from tests.test_devices_windows_support import (
    BRAVE,
    NOTEPAD,
    VSCODE,
    ClaudeScreen,
    DeskOcr,
    FakeDesk,
    desk_dispatcher,
)

A = load_agent()


def handle(dispatcher, action, args=None, *, ai=False, approved=False):
    cmd = {"id": 7, "action": action, "args": args or {}, "approved": approved}
    if ai:
        cmd["requested_by"] = "ai"
    return asyncio.run(dispatcher.handle(cmd))


# ----------------------------------------------------------------------------- expect_window
def test_typing_into_the_wrong_window_is_refused_and_names_it():
    desk = FakeDesk([BRAVE, VSCODE])  # Brave has the focus (the live bug: VS Code launched, Brave kept the focus)
    d = desk_dispatcher(desk)
    out = handle(d, "type_text", {"text": "say hi to claude code", "expect_window": "VS Code"}, ai=True)
    assert out["status"] == "refused"
    assert "Brave" in out["error"] and "not VS Code" in out["error"] and "nothing was typed" in out["error"]
    assert out["result"]["window_mismatch"] and out["result"]["focused"]["app"] == "Brave"
    assert out["result"]["expected"] == "VS Code"
    assert d.gui.actions == []  # not a single key


def test_typing_into_the_expected_window_works_and_says_so():
    desk = FakeDesk([VSCODE, BRAVE])
    d = desk_dispatcher(desk)
    out = handle(d, "type_text", {"text": "hi", "expect_window": "vscode"}, ai=True)
    assert out["status"] == "ok", out
    assert out["result"]["window_checked"] and out["result"]["window"] == "Visual Studio Code"
    assert d.gui.actions == [("write", "hi", "Code.exe")]


def test_focus_moving_while_typing_never_presses_enter_elsewhere():
    desk = FakeDesk([VSCODE, BRAVE])
    d = desk_dispatcher(desk)

    def steal() -> None:
        desk.focused = BRAVE["id"]

    d.gui.on_write = steal
    out = handle(d, "type_text", {"text": "hello", "expect_window": "VS Code", "enter": True}, approved=True)
    assert out["status"] == "error" and "focus moved to Brave" in out["error"]
    assert "Enter was not pressed" in out["error"]
    assert [a[0] for a in d.gui.actions] == ["write"]


def test_unknown_focus_is_refused_when_a_window_is_expected():
    desk = FakeDesk([], focused=None)
    out = handle(desk_dispatcher(desk), "type_text", {"text": "hi", "expect_window": "Notepad"})
    assert out["status"] == "refused" and "cannot tell which window" in out["error"]


def test_hotkey_and_raw_click_check_the_window_too():
    desk = FakeDesk([BRAVE, VSCODE])
    d = desk_dispatcher(desk)
    out = handle(d, "hotkey", {"keys": ["alt", "y"], "expect_window": "vscode"})
    assert out["status"] == "refused" and "no key was pressed" in out["error"]
    desk.focused = NOTEPAD["id"]
    desk.open(NOTEPAD)
    out = handle(d, "click_xy", {"x": 1500, "y": 900, "expect_window": "notepad"})  # outside Notepad's 800x600 box
    assert out["status"] == "refused" and "outside the Notepad window" in out["error"]
    out = handle(d, "click_xy", {"x": 300, "y": 200, "expect_window": "notepad"})
    assert out["status"] == "ok" and d.gui.actions == [("click", 300, 200, "Notepad.exe")]
    out = handle(d, "hotkey", {"keys": ["ctrl", "s"], "expect_window": "Notepad"})
    assert out["status"] == "ok" and out["result"]["window_checked"]


def test_without_expect_window_behaviour_is_unchanged():
    desk = FakeDesk([BRAVE, VSCODE])
    d = desk_dispatcher(desk)
    out = handle(d, "type_text", {"text": "hello"})
    assert out["status"] == "ok" and out["result"]["window"] == "Brave" and "window_checked" not in out["result"]


# ----------------------------------------------------------------------------- regions inside a window
def test_click_text_in_a_region_of_the_expected_window():
    desk = FakeDesk([VSCODE, BRAVE])
    d = desk_dispatcher(desk, ClaudeScreen(desk))
    out = handle(d, "click_text", {"text": "Claude Code", "region": "bottom-right", "expect_window": "VS Code"})
    assert out["status"] == "ok", out
    r = out["result"]
    assert 1700 <= r["x"] <= 1860 and 1050 <= r["y"] <= 1075  # screen coordinates of the status-bar item
    assert r["area"] == {"left": 960, "top": 540, "width": 960, "height": 540}  # only that quarter was read
    assert d.screen.rects == [{"left": 960, "top": 540, "width": 960, "height": 540}]
    assert d.gui.actions == [("click", r["x"], r["y"], "Code.exe")]
    missing = handle(d, "click_text", {"text": "def main", "region": "bottom-right", "expect_window": "VS Code"})
    assert missing["status"] == "error" and "bottom-right of Visual Studio Code" in missing["error"]


def test_click_text_with_a_fraction_box_and_bad_regions():
    desk = FakeDesk([VSCODE])
    d = desk_dispatcher(desk, ClaudeScreen(desk))
    out = handle(d, "click_text", {"text": "Ask Claude", "region": [0.1, 0.8, 0.6, 1.0], "expect_window": "vscode",
                                   "dry_run": True})
    assert out["status"] == "ok" and out["result"]["dry_run"] and d.gui.actions == []
    assert out["result"]["area"] == {"left": 192, "top": 864, "width": 960, "height": 216}
    for bad in ("upper-middle", [0.5, 0.5, 0.4, 0.9], [0, 0, 1]):
        res = handle(d, "click_text", {"text": "x", "region": bad, "expect_window": "vscode"})
        assert res["status"] == "refused", bad


def test_real_clicks_by_window_name_require_the_focus_but_dry_runs_do_not():
    desk = FakeDesk([BRAVE, VSCODE])
    d = desk_dispatcher(desk, ClaudeScreen(desk))
    out = handle(d, "click_text", {"text": "Ask Claude", "window": "VS Code"})
    assert out["status"] == "refused" and "Brave" in out["error"] and d.gui.actions == []
    desk.focused = VSCODE["id"]
    located = handle(d, "click_text", {"text": "Ask Claude", "window": "VS Code", "region": "bottom",
                                       "dry_run": True})
    assert located["status"] == "ok" and located["result"]["window"]["app"] == "Visual Studio Code"


def test_ocr_locate_reads_a_background_window_without_input():
    desk = FakeDesk([NOTEPAD, VSCODE])
    ocr = DeskOcr([("Ask Claude", [400, 980, 900, 1010]), ("File Edit", [210, 110, 400, 130])])
    d = desk_dispatcher(desk, ocr)
    out = handle(d, "ocr_screen", {"window": "VS Code", "region": "bottom", "find": ["Ask Claude", "Send"]})
    assert out["status"] == "ok", out
    r = out["result"]
    assert r["coords"] == "screen" and r["window"]["app"] == "Visual Studio Code"
    assert [m["find"] for m in r["matches"]] == ["Ask Claude"] and r["matches"][0]["x"] == 650
    assert d.gui.actions == [] and desk.focus_calls == []
    expect = handle(d, "ocr_screen", {"expect_window": "VS Code"})
    assert expect["status"] == "refused" and "Notepad" in expect["error"]
    desk.windows[1]["minimized"] = True
    assert "minimized" in handle(d, "ocr_screen", {"window": "VS Code"})["error"]


# ----------------------------------------------------------------------------- focus_window / list_windows
def test_focus_window_raises_the_app_and_reports_it():
    desk = FakeDesk([BRAVE, VSCODE])
    d = desk_dispatcher(desk)
    out = handle(d, "focus_window", {"app": "Visual Studio Code"}, ai=True)
    assert out["status"] == "ok" and out["result"]["focused"]
    assert out["result"]["window"]["app"] == "Visual Studio Code" and desk.focused == VSCODE["id"]
    assert desk.focus_calls == [VSCODE["id"]]


def test_focus_window_reports_missing_and_blocked_windows():
    desk = FakeDesk([BRAVE])
    out = handle(desk_dispatcher(desk), "focus_window", {"app": "vscode"})
    assert out["status"] == "error" and "no open window of vscode" in out["error"] and "Brave" in out["error"]
    locked = FakeDesk([BRAVE, VSCODE], locked=True)
    out = handle(desk_dispatcher(locked), "focus_window", {"app": "vscode"})
    assert out["status"] == "error" and "did not come to the front" in out["error"]
    assert "Brave still has the focus" in out["error"]


def test_focus_window_waits_for_a_starting_app():
    desk = FakeDesk([BRAVE])
    d = desk_dispatcher(desk)

    async def scenario():
        async def appear():
            await asyncio.sleep(0.3)
            desk.open(NOTEPAD)

        task = asyncio.ensure_future(appear())
        out = await d.handle({"id": 1, "action": "focus_window", "args": {"title": "notes.txt - Notepad",
                                                                            "wait_s": 5}})
        await task
        return out

    out = asyncio.run(scenario())
    assert out["status"] == "ok" and desk.focused == NOTEPAD["id"]


def test_list_windows_is_read_only():
    desk = FakeDesk([BRAVE, VSCODE])
    d = desk_dispatcher(desk)
    out = handle(d, "list_windows", {"limit": 5})
    assert out["status"] == "ok" and out["result"]["count"] == 2
    assert out["result"]["foreground"]["app"] == "Brave" and out["result"]["windows"][1]["app"] == "Visual Studio Code"
    assert d.gui.actions == [] and desk.focus_calls == []


def test_window_actions_are_capabilities_and_hello_features():
    desk = FakeDesk()
    d = desk_dispatcher(desk)
    assert {"focus_window", "list_windows"} <= set(d.capabilities())
    assert {"expect_window", "region"} <= set(A.FEATURES)
    denied = desk_dispatcher(desk, policy={"deny_commands": ["focus_window"]})
    assert "focus_window" not in denied.capabilities()
    assert handle(denied, "focus_window", {"app": "vscode"})["status"] == "refused"


# ----------------------------------------------------------------------------- window matching
@pytest.mark.parametrize("win,spec,expected", [
    ({"process": "Code.exe", "title": "a.py - proj - Visual Studio Code"}, "VS Code", True),
    ({"process": "Code.exe", "title": "a.py - proj - Visual Studio Code"}, "visual studio code", True),
    ({"process": "brave.exe", "title": "Visual Studio Code - Brave"}, "vscode", False),  # a tab about VS Code
    ({"process": "brave.exe", "title": "Download Visual Studio Code - Brave"}, "VS Code", False),
    ({"process": "ApplicationFrameHost.exe", "title": "Calculator"}, "calculator", True),  # Store app host
    ({"process": "ApplicationFrameHost.exe", "title": "Settings"}, "calculator", False),
    ({"process": "Notepad.exe", "title": "notes.txt - Notepad"}, "Notepad", True),
    ({"process": "Notepad.exe", "title": "notes.txt - Notepad"}, "notes.txt - Notepad", True),
    ({"process": "msedge.exe", "title": "Bing - Microsoft​ Edge"}, "edge", True),
    ({"process": "foo.exe", "title": "Doc - Foo App"}, "Foo App", True),
    ({"process": "brave.exe", "title": "My notes - Brave"}, "notes", False),
    ({"process": "", "title": "main.py - Visual Studio Code"}, "vscode", True),  # unknown process: the app part
    ({"process": "Code", "title": "Code"}, "vscode", True),  # macOS: the app name is the process
    ({}, "vscode", False),
])
def test_window_matching(win, spec, expected):
    assert A.window_matches(win, spec) is expected


def test_window_matching_needs_the_title_when_the_process_is_unknown():
    assert A.window_matches({"process": "", "title": "main.py - Visual Studio Code"}, "a.py") is False
    assert A.window_matches({"process": "ApplicationFrameHost.exe", "title": "Visual Studio Code"}, "vscode")


@pytest.mark.parametrize("value,expected", [
    ("bottom-right", (0.5, 0.5, 1.0, 1.0)), ("Bottom Right", (0.5, 0.5, 1.0, 1.0)), (None, None), ("full", None),
    ([0.1, 0.2, 0.3, 0.4], (0.1, 0.2, 0.3, 0.4)),
])
def test_parse_region(value, expected):
    assert A.parse_region(value) == expected


# ----------------------------------------------------------------------------- policy version 3
def test_v2_default_policies_get_the_window_actions_but_narrowed_ones_do_not(tmp_path):
    untouched = {"version": 2, "allow_commands": list(A.V2_ALLOW_COMMANDS)}
    policy = A.Policy(untouched)
    assert policy.data["version"] == 7  # chained on to v7 (agent 1.6: Android phones)
    assert policy.command_allowed("focus_window")[0] and policy.command_allowed("list_windows")[0]
    narrowed = A.Policy({"version": 2, "allow_commands": ["open_url", "screenshot"]})
    assert not narrowed.command_allowed("focus_window")[0] and narrowed.data["version"] == 2
    denied = A.Policy({"version": 2, "allow_commands": list(A.V2_ALLOW_COMMANDS), "deny_commands": ["focus_window"]})
    assert not denied.command_allowed("focus_window")[0] and denied.command_allowed("list_windows")[0]
    old = A.Policy({"version": 1, "allow_commands": list(A.V1_ALLOW_COMMANDS)})  # agent 1.0 file: chained to v4
    assert old.command_allowed("network_info")[0] and old.command_allowed("focus_window")[0]
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(untouched), encoding="utf-8")
    assert A.Policy.load(path).command_allowed("focus_window")[0]
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 2  # the file is never rewritten
    fresh = A.Policy.load(tmp_path / "new.json")
    assert fresh.data["version"] == 7 and "focus_window" in fresh.data["allow_commands"]
    for action in ("power", "claude_code", "kill_process"):  # the guards are unchanged
        assert not fresh.command_allowed(action)[0]


# ----------------------------------------------------------------------------- Win32 focus (fake user32)
class _FakeUser32:
    """Just enough of user32 for _Win32.focus: SetForegroundWindow only works once the thread input is attached
    (``needs``="attach") or after the two Alt taps (``needs``="alt")."""

    def __init__(self, needs: str, fg: int = 202) -> None:
        self.needs, self.fg, self.calls, self.attached, self.alts = needs, fg, [], set(), 0

    def __getattr__(self, name):
        def fn(*args):
            self.calls.append((name, *args))
            return 0
        return fn

    def GetForegroundWindow(self):
        return self.fg

    def IsIconic(self, hwnd):
        return False

    def GetWindowThreadProcessId(self, hwnd, pid):
        return {101: 11, 202: 22}.get(hwnd, 33)

    def AttachThreadInput(self, me, tid, attach):
        self.calls.append(("AttachThreadInput", tid, bool(attach)))
        (self.attached.add if attach else self.attached.discard)(tid)
        return 1

    def keybd_event(self, vk, scan, flags, extra):
        self.calls.append(("keybd_event", vk, flags))
        if vk == 0x12 and flags == 2:
            self.alts += 1

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        if self.needs == "none" or (self.needs == "attach" and self.attached) or \
                (self.needs == "alt" and self.alts >= 2):
            self.fg = hwnd
        return 1


class _FakeKernel32:
    def GetCurrentThreadId(self):
        return 99


@pytest.mark.parametrize("needs,attaches,alts", [("none", 0, 0), ("attach", 2, 0), ("alt", 2, 2)])
def test_win32_focus_escalates_through_the_foreground_lock_workarounds(monkeypatch, needs, attaches, alts):
    user32 = _FakeUser32(needs)
    monkeypatch.setattr(A._Win32, "_api", (None, None, user32, _FakeKernel32(), None))
    assert A._Win32.focus(101) is True
    assert user32.fg == 101
    attach_calls = [c for c in user32.calls if c[0] == "AttachThreadInput"]
    assert len([c for c in attach_calls if c[2]]) == attaches
    assert user32.attached == set()  # every attached input queue is detached again
    assert user32.alts == alts


def test_win32_focus_gives_up_honestly(monkeypatch):
    user32 = _FakeUser32("never")
    monkeypatch.setattr(A._Win32, "_api", (None, None, user32, _FakeKernel32(), None))
    assert A._Win32.focus(101) is False
    assert ("SwitchToThisWindow", 101, True) in user32.calls and user32.attached == set()
