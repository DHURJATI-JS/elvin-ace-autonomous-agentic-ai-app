"""Agent 1.3: adaptive detection - find_element / click_element / set_text (Windows UI Automation first, then OCR,
then the whole window), the tiled / padded / multi-scale OCR and the policy version 4. Everything runs on fakes
(a fake UIA backend, a fake desktop, a fake OCR engine) except one test against a small window this test starts
itself in a child process (UIA Invoke on its own button - no mouse or keyboard input, then it is closed)."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import subprocess
import sys
import textwrap
from collections import deque
from types import SimpleNamespace

import pytest

from tests.test_devices_support import FakeRunner, load_agent
from tests.test_devices_windows_support import (
    BRAVE,
    VSCODE,
    DeskForeground,
    DeskGui,
    DeskOcr,
    FakeDesk,
    FakeWindows,
    LaunchStub,
    RegionScreen,
)

A = load_agent()
#: VS Code is an Electron (Chromium) window: its inputs are web inputs (typed with keys, never SetValue).
CODE = {**VSCODE, "class": "Chrome_WidgetWin_1"}


def run(coro):
    return asyncio.run(coro)


def handle(dispatcher, action, args=None, *, approved=False, requested_by="ai"):
    return run(dispatcher.handle({"id": 1, "action": action, "args": args or {}, "approved": approved,
                                  "requested_by": requested_by}))


# ----------------------------------------------------------------------------- fakes
#: Claude Code's input in VS Code as UIA shows it (seen read-only on a real VS Code: an Edit named "Message input").
INPUT = {"role": "edit", "name": "Message input", "id": "", "placeholder": "", "class": "messageInput_x",
         "box": [906, 942, 1844, 1016], "enabled": True, "focusable": True, "value": True, "readonly": False}
SEND = {"role": "button", "name": "Send", "id": "send-btn", "placeholder": "", "box": [1850, 950, 1890, 990],
        "enabled": True, "invoke": True}
NEW_SESSION = {"role": "button", "name": "New session", "id": "new", "placeholder": "", "box": [1700, 60, 1800, 100],
               "enabled": True, "invoke": True}
SEARCH = {"role": "edit", "name": "", "id": "search-box", "placeholder": "Search files", "box": [100, 60, 500, 100],
          "enabled": True, "focusable": True, "value": True, "readonly": False}
STATUS = {"role": "button", "name": "Claude Code, Open Claude Code", "id": "", "placeholder": "",
          "box": [1700, 1050, 1860, 1075], "enabled": True, "invoke": True}
OFFSCREEN = {"role": "button", "name": "Bookmark response", "id": "", "placeholder": "",
             "box": [900, -6000, 940, -5960], "enabled": True, "invoke": True}


class FakeUia:
    """The Uia backend's interface on a list of element dicts; records every call that would act."""

    def __init__(self, nodes, *, focus=None, can_focus=True, gui=None, available=True):
        self.nodes = [dict(n) for n in nodes]
        self.focus_ref = focus
        self.can_focus = can_focus
        self.gui = gui
        self.values: dict[int, str] = {}
        self.acts: list[tuple] = []
        self.snapshots = 0
        self._available = available

    def available(self):
        return self._available

    def _node(self, i):
        return {**self.nodes[i], "ref": i, "focused": i == self.focus_ref}

    async def snapshot(self, hwnd, rect=None, limits=None):
        self.snapshots += 1
        return [self._node(i) for i in range(len(self.nodes))]

    async def focused(self, hwnd):
        return None if self.focus_ref is None else self._node(self.focus_ref)

    async def invoke(self, ref):
        self.acts.append(("invoke", self.nodes[ref]["name"]))
        return True

    async def focus(self, ref):
        self.acts.append(("focus", self.nodes[ref]["name"] or self.nodes[ref]["id"]))
        if self.can_focus:
            self.focus_ref = ref
        return self.can_focus

    async def has_focus(self, ref):
        return ref == self.focus_ref

    async def set_value(self, ref, text):
        self.acts.append(("set_value", text))
        self.values[ref] = text
        return True

    async def read_value(self, ref):
        if ref in self.values:
            return self.values[ref]
        if self.gui is None:
            return None
        text = ""
        for action in self.gui.actions:  # what was typed since the last select-all
            if action[0] == "hotkey" and "a" in action[1]:
                text = ""
            elif action[0] == "write":
                text += action[1]
        return text


def dispatcher(uia=None, *, desk=None, ocr=None, policy=None, os_name="windows"):
    desk = desk or FakeDesk([CODE, BRAVE], focused=CODE["id"])
    gui = DeskGui(desk)
    if isinstance(uia, FakeUia) and uia.gui is None:
        uia.gui = gui
    return A.Dispatcher(A.Policy(policy or {}), os_name=os_name, runner=FakeRunner(), screen=RegionScreen(), gui=gui,
                        ocr=ocr or DeskOcr(), foreground=DeskForeground(desk), resolver=LaunchStub(),
                        log_lines=deque(maxlen=50), windows=FakeWindows(desk),
                        uia=uia if uia is not None else FakeUia([], available=False))


# ----------------------------------------------------------------------------- policy, features, AI rules
def test_policy_v3_defaults_get_the_element_actions(tmp_path):
    v3 = {"version": 3, "allow_commands": list(A.V3_ALLOW_COMMANDS)}
    policy = A.Policy(v3)
    assert policy.data["version"] == 7  # chained on to v7 (agent 1.6: Android phones)
    assert all(policy.command_allowed(a)[0] for a in A.ELEMENT_ACTIONS_SINCE_V4)
    narrowed = A.Policy({"version": 3, "allow_commands": ["open_url", "ocr_screen"]})
    assert not narrowed.command_allowed("find_element")[0] and narrowed.data["version"] == 3
    denied = A.Policy({"version": 3, "allow_commands": list(A.V3_ALLOW_COMMANDS), "deny_commands": ["set_text"]})
    assert not denied.command_allowed("set_text")[0] and denied.command_allowed("click_element")[0]
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(v3), encoding="utf-8")
    assert A.Policy.load(path).command_allowed("find_element")[0]
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3  # the file is never rewritten
    fresh = A.Policy.load(tmp_path / "new.json")
    assert fresh.data["version"] == 7 and "set_text" in fresh.data["allow_commands"]
    for action in ("power", "claude_code", "kill_process"):  # the guards are unchanged
        assert not fresh.command_allowed(action)[0]
    assert A.VERSION == "1.6.0" and {"find_element", "click_element", "set_text"} <= set(A.ACTIONS)


def test_features_and_capabilities_follow_uia_and_ocr():
    with_uia = dispatcher(FakeUia([INPUT]))
    assert {"find_element", "click_element", "set_text"} <= set(with_uia.capabilities())
    assert "find_element" in A.FEATURES and "uia" not in A.FEATURES
    assert A.agent_features(with_uia)[-1] == "uia"
    assert "uia" not in A.agent_features(dispatcher())

    class NoOcr(DeskOcr):
        @staticmethod
        def available():
            return False

    bare = dispatcher(ocr=NoOcr())  # no UIA, no OCR: nothing to find with - set_text still types
    caps = set(bare.capabilities())
    assert "find_element" not in caps and "click_element" not in caps and "set_text" in caps
    assert "find_element" in dispatcher().capabilities()  # OCR alone is enough
    denied = dispatcher(FakeUia([INPUT]), policy={"deny_commands": ["click_element"]})
    assert "click_element" not in denied.capabilities()
    assert handle(denied, "click_element", {"name": "Send", "expect_window": "VS Code"})["status"] == "refused"


@pytest.mark.parametrize("action,args,refused", [
    ("click_element", {"name": "Send"}, True),
    ("click_element", {"name": "OK"}, True),
    ("click_element", {"name": "Message input"}, False),
    ("set_text", {"text": "hi", "enter": True}, True),
    ("set_text", {"text": "line one\nline two"}, True),
    ("set_text", {"text": "hi"}, False),
    ("find_element", {"name": "Send"}, False),  # only reads
])
def test_ai_refusals_mirror_the_server_rules(action, args, refused):
    assert bool(A.ai_refusal(action, args)) is refused


# ----------------------------------------------------------------------------- find_element (read-only)
def test_find_element_by_name_placeholder_id_and_type_is_read_only():
    uia = FakeUia([NEW_SESSION, SEARCH, INPUT, SEND, OFFSCREEN], focus=2)
    d = dispatcher(uia)
    out = handle(d, "find_element", {"name": "message input", "window": "VS Code"})
    assert out["status"] == "ok", out
    r = out["result"]
    assert r["found"] and r["uia"] and r["best"]["name"] == "Message input" and r["best"]["source"] == "uia"
    assert r["best"]["confidence"] == 1.0 and r["best"]["role"] == "edit" and (r["best"]["x"], r["best"]["y"]) == (
        1375, 979)
    assert r["focused_element"]["name"] == "Message input" and r["window"]["app"] == "Visual Studio Code"
    assert set(r["best"]) <= {"source", "name", "role", "automation_id", "placeholder", "box", "x", "y",
                              "confidence", "enabled", "focused", "fallback"}  # no internal refs leave the agent
    by_placeholder = handle(d, "find_element", {"name": "Search files", "window": "VS Code"})["result"]
    assert by_placeholder["best"]["automation_id"] == "search-box"
    by_id = handle(d, "find_element", {"automation_id": "send-btn", "window": "VS Code"})["result"]
    assert by_id["best"]["name"] == "Send"
    typed = handle(d, "find_element", {"name": "s", "control_type": "button", "window": "VS Code",
                                       "min_score": 0.0})["result"]
    assert typed["candidates"] and all(c["role"] == "button" for c in typed["candidates"])
    hidden = handle(d, "find_element", {"name": "Bookmark response", "window": "VS Code"})["result"]
    assert hidden["found"] is False  # scrolled out of the window: never a candidate
    words = handle(d, "find_element", {"name": "open claude code", "window": "VS Code"})["result"]
    assert words["found"] is False  # STATUS is not in this window's elements
    assert d.gui.actions == [] and uia.acts == []  # nothing was focused, clicked or typed
    assert handle(d, "find_element", {"control_type": "spaceship"})["status"] == "refused"


def test_find_element_region_falls_back_to_the_window_and_outline():
    uia = FakeUia([NEW_SESSION, INPUT, SEND, STATUS])
    d = dispatcher(uia)
    inside = handle(d, "find_element", {"name": "Send", "window": "VS Code", "region": "bottom-right"})["result"]
    assert inside["best"]["name"] == "Send" and "fallback" not in inside["best"]
    outside = handle(d, "find_element", {"name": "New session", "window": "VS Code", "region": "bottom-left"})
    best = outside["result"]["best"]
    assert best["name"] == "New session" and best["fallback"] == "window"
    outline = handle(d, "find_element", {"outline": True, "window": "VS Code"})["result"]
    roles = [e["role"] for e in outline["outline"]]
    assert roles[0] == "edit" and set(roles) == {"edit", "button"} and outline["lines"] == []
    assert all(set(e) == {"role", "name", "id", "placeholder", "box", "enabled", "focused"}
               for e in outline["outline"])


def test_find_element_uses_ocr_when_uia_has_no_match():
    ocr = DeskOcr([("Ask Claude to edit...", [420, 980, 700, 1005]), ("def main():", [100, 100, 400, 130])])
    d = dispatcher(FakeUia([NEW_SESSION]), ocr=ocr)
    r = handle(d, "find_element", {"name": "Ask Claude", "window": "VS Code"})["result"]
    assert r["found"] and r["best"]["source"] == "ocr" and r["best"]["role"] == "text"
    assert 420 <= r["best"]["x"] <= 700 and 980 <= r["best"]["y"] <= 1005
    assert r["best"]["confidence"] < 1.0  # OCR ranks below an equal UIA match
    missed = handle(d, "find_element", {"name": "def main", "window": "VS Code", "region": "bottom-right"})
    assert missed["result"]["best"]["fallback"] == "window"  # not in the region: found in the whole window
    no_ocr = handle(d, "find_element", {"name": "Ask Claude", "window": "VS Code", "ocr": False})["result"]
    assert no_ocr["found"] is False
    assert d.gui.actions == []


# ----------------------------------------------------------------------------- click_element
def test_click_element_prefers_invoke_then_focus_then_click():
    uia = FakeUia([NEW_SESSION, INPUT])
    d = dispatcher(uia)
    pressed = handle(d, "click_element", {"name": "New session", "expect_window": "VS Code"})
    assert pressed["status"] == "ok" and pressed["result"]["method"] == "invoke" and d.gui.actions == []
    focused = handle(d, "click_element", {"name": "Message input", "expect_window": "VS Code"})
    assert focused["result"]["method"] == "focus" and uia.focus_ref == 1 and d.gui.actions == []
    stubborn = FakeUia([INPUT], can_focus=False)
    d2 = dispatcher(stubborn)
    clicked = handle(d2, "click_element", {"name": "Message input", "expect_window": "VS Code"})
    assert clicked["result"]["method"] == "click" and d2.gui.actions == [("click", 1375, 979, "Code.exe")]
    right = handle(dispatcher(FakeUia([NEW_SESSION])), "click_element",
                   {"name": "New session", "expect_window": "VS Code", "button": "right"})
    assert right["result"]["method"] == "click"
    ocr_only = dispatcher(ocr=DeskOcr([("Ask Claude", [420, 980, 700, 1005])]))
    by_text = handle(ocr_only, "click_element", {"name": "Ask Claude", "expect_window": "VS Code"})
    assert by_text["result"]["source"] == "ocr" and by_text["result"]["method"] == "click"
    assert ocr_only.gui.actions and ocr_only.gui.actions[0][0] == "click"


def test_click_element_guards():
    uia = FakeUia([SEND, NEW_SESSION])
    d = dispatcher(uia)
    assert "needs expect_window" in handle(d, "click_element", {"name": "New session"})["error"]
    send = handle(d, "click_element", {"name": "Send", "expect_window": "VS Code"})
    assert send["status"] == "refused" and "approval" in send["error"]
    assert handle(d, "click_element", {"name": "Send", "expect_window": "VS Code"}, approved=True)["status"] == "ok"
    sneaky = handle(d, "click_element", {"automation_id": "send-btn", "expect_window": "VS Code"})
    assert sneaky["status"] == "refused" and "Send" in sneaky["error"]  # judged on the element really found
    wrong = dispatcher(FakeUia([NEW_SESSION]), desk=FakeDesk([CODE, BRAVE], focused=BRAVE["id"]))
    mismatch = handle(wrong, "click_element", {"name": "New session", "expect_window": "VS Code"})
    assert mismatch["status"] == "refused" and mismatch["result"]["window_mismatch"] is True
    assert wrong.uia.acts == [] and wrong.gui.actions == []
    dry = handle(wrong, "click_element", {"name": "New session", "window": "VS Code", "dry_run": True})
    assert dry["status"] == "ok" and dry["result"]["method"] == "dry_run" and wrong.uia.acts == []
    missing = handle(d, "click_element", {"name": "Deploy everything", "expect_window": "VS Code"})
    assert missing["status"] == "error" and "is not in Visual Studio Code" in missing["error"]
    assert uia.acts == [("invoke", "Send")]  # only the approved click happened


# ----------------------------------------------------------------------------- set_text
def test_set_text_confirms_the_cursor_before_ctrl_a():
    uia = FakeUia([NEW_SESSION, INPUT])
    d = dispatcher(uia)
    out = handle(d, "set_text", {"text": "hi", "name": "Message input", "expect_window": "VS Code"})
    assert out["status"] == "ok", out
    r = out["result"]
    assert r["method"] == "keys" and r["verified"] is True and r["enter"] is False and r["window_checked"]
    assert r["target"] == {"name": "Message input", "role": "edit", "source": "uia", "placeholder": ""}
    assert uia.acts == [("focus", "Message input")]
    assert d.gui.actions == [("hotkey", ("ctrl", "a"), "Code.exe"), ("write", "hi", "Code.exe")]
    enter = handle(d, "set_text", {"text": "go", "name": "Message input", "expect_window": "VS Code",
                                   "enter": True}, approved=True)
    assert enter["result"]["enter"] is True and d.gui.actions[-1] == ("press", "enter", "Code.exe")
    unapproved = handle(d, "set_text", {"text": "go", "name": "Message input", "expect_window": "VS Code",
                                        "enter": True})
    assert unapproved["status"] == "refused" and "approval" in unapproved["error"]
    appended = handle(d, "set_text", {"text": " more", "name": "Message input", "expect_window": "VS Code",
                                      "mode": "append"})
    assert appended["result"]["mode"] == "append" and d.gui.actions[-1] == ("write", " more", "Code.exe")
    assert d.gui.actions[-2][0] != "hotkey"  # append never selects all


def test_set_text_never_types_without_the_cursor_in_the_field():
    stubborn = FakeUia([INPUT], can_focus=False)
    d = dispatcher(stubborn)
    out = handle(d, "set_text", {"text": "hi", "name": "Message input", "expect_window": "VS Code"})
    assert out["status"] == "refused" and "could not put the cursor into the field" in out["error"]
    assert [a for a in d.gui.actions if a[0] != "click"] == []  # one click tried; no Ctrl+A, nothing typed
    nothing_focused = dispatcher(FakeUia([INPUT]))
    out = handle(nothing_focused, "set_text", {"text": "hi", "expect_window": "VS Code"})
    assert out["status"] == "refused" and nothing_focused.gui.actions == []
    ocr_only = dispatcher(ocr=DeskOcr([("Ask Claude", [420, 980, 700, 1005])]))
    replace = handle(ocr_only, "set_text", {"text": "hi", "name": "Ask Claude", "expect_window": "VS Code"})
    assert replace["status"] == "refused" and not [a for a in ocr_only.gui.actions if a[0] in ("hotkey", "write")]
    append = handle(ocr_only, "set_text", {"text": "hi", "name": "Ask Claude", "expect_window": "VS Code",
                                           "mode": "append"})  # no UIA here: like type_text with a target
    assert append["status"] == "ok" and append["result"]["verified"] is None
    assert ocr_only.gui.actions[-1] == ("write", "hi", "Code.exe")
    assert handle(d, "set_text", {"text": "hi", "name": "Message input"})["status"] == "refused"  # no window
    assert handle(d, "set_text", {"text": "rm -rf /", "expect_window": "VS Code"})["status"] == "refused"
    terminal = FakeDesk([{"id": 9, "title": "Windows PowerShell", "process": "powershell.exe",
                          "rect": {"left": 0, "top": 0, "width": 800, "height": 600}}], focused=9)
    shell = dispatcher(FakeUia([INPUT]), desk=terminal)
    refused = handle(shell, "set_text", {"text": "dir", "expect_window": "powershell", "mode": "append"})
    assert refused["status"] == "refused" and "terminal" in refused["error"] and shell.gui.actions == []
    xterm = {"role": "edit", "name": "Terminal 1, powershell", "id": "", "placeholder": "",
             "class": "xterm-helper-textarea", "box": [300, 700, 1800, 900], "enabled": True, "value": True,
             "readonly": False}
    inside = dispatcher(FakeUia([xterm]))  # VS Code's own terminal panel
    out = handle(inside, "set_text", {"text": "dir", "name": "Terminal 1", "expect_window": "VS Code"})
    assert out["status"] == "refused" and "terminal" in out["error"] and inside.gui.actions == []
    assert inside.uia.acts == []
    monaco = {"role": "edit", "name": "Editor content;Press Alt+F1 for Accessibility Options.", "id": "",
              "placeholder": "", "class": "inputarea monaco-mouse-cursor-text", "box": [300, 100, 1800, 900],
              "enabled": True, "value": True, "readonly": False}
    editor = dispatcher(FakeUia([monaco], focus=0))  # the cursor is in the user's code: never typed into unnamed
    out = handle(editor, "set_text", {"text": "hi", "expect_window": "VS Code", "mode": "append"})
    assert out["status"] == "refused" and "code editor" in out["error"] and editor.gui.actions == []


def test_set_text_uses_the_value_pattern_of_native_fields_and_the_focused_field():
    notepad = {"id": 303, "title": "notes.txt - Notepad", "process": "Notepad.exe", "class": "Notepad",
               "rect": {"left": 200, "top": 100, "width": 800, "height": 600}}
    desk = FakeDesk([notepad], focused=303)
    field = {"role": "edit", "name": "Text editor", "id": "15", "placeholder": "", "box": [210, 150, 990, 690],
             "enabled": True, "value": True, "readonly": False}
    uia = FakeUia([field], focus=0)
    d = dispatcher(uia, desk=desk)
    out = handle(d, "set_text", {"text": "hello", "name": "Text editor", "expect_window": "Notepad"})
    assert out["status"] == "ok" and out["result"]["method"] == "value" and out["result"]["verified"] is True
    assert uia.acts == [("set_value", "hello")] and d.gui.actions == []
    uia2 = FakeUia([INPUT], focus=0)
    d2 = dispatcher(uia2, desk=FakeDesk([CODE], focused=CODE["id"]))
    web = handle(d2, "set_text", {"text": "hi", "name": "Message input", "expect_window": "VS Code"})
    assert web["result"]["method"] == "keys" and ("set_value", "hi") not in uia2.acts  # web inputs get keys
    # no field named: only "append" at the cursor of the focused element (it may be a code editor: no Ctrl+A)
    replace = handle(d2, "set_text", {"text": "hi", "expect_window": "VS Code"})
    assert replace["status"] == "refused" and "mode append" in replace["error"]
    before = list(d2.gui.actions)
    added = handle(d2, "set_text", {"text": " there", "expect_window": "VS Code", "mode": "append"})
    assert added["status"] == "ok" and added["result"]["target"]["name"] == "Message input"
    assert d2.gui.actions[len(before):] == [("write", " there", "Code.exe")]


def test_fake_window_ids_never_reach_the_real_ui_automation():
    real = A.Uia("windows")
    assert real.has_window(101) is False  # a test desktop's id is no window handle: OCR only, UIA never asked
    d = dispatcher(real, ocr=DeskOcr([("Ask Claude", [420, 980, 700, 1005])]))
    found = handle(d, "find_element", {"name": "Ask Claude", "window": "VS Code"})["result"]
    assert found["best"]["source"] == "ocr" and found["uia"] is False
    typed = handle(d, "set_text", {"text": "hi", "name": "Ask Claude", "expect_window": "VS Code", "mode": "append"})
    assert typed["status"] == "ok" and d.gui.actions[-1] == ("write", "hi", "Code.exe")


# ----------------------------------------------------------------------------- OCR: pieces, padding, scales
class MarkEngine:
    """A RapidOCR stand-in: "reads" the dark pixels of the picture as one line (so every coordinate mapping -
    pieces, padding, scaling - is checked for real)."""

    def __init__(self, text="MARK"):
        self.text = text
        self.sizes: list[tuple[int, int]] = []

    def __call__(self, arr):
        import numpy as np

        self.sizes.append((arr.shape[1], arr.shape[0]))
        ys, xs = np.nonzero(arr.min(axis=2) < 100)
        if not len(xs):
            return SimpleNamespace(boxes=None, txts=None, scores=None)
        x0, x1, y0, y1 = int(xs.min()), int(xs.max()) + 1, int(ys.min()), int(ys.max()) + 1
        return SimpleNamespace(boxes=[[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]], txts=[self.text], scores=[0.9])


def picture(width, height, mark):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), (255, 255, 255))
    ImageDraw.Draw(image).rectangle(mark, fill=(0, 0, 0))
    return image


def engine_ocr(text="MARK"):
    ocr = A.Ocr()
    ocr._engine, ocr._v3 = MarkEngine(text), True
    return ocr


def test_ocr_pieces_cover_the_picture_and_overlap():
    assert A.ocr_spans(500) == [(0, 500)]
    spans = A.ocr_spans(2552)
    assert spans[0][0] == 0 and spans[-1][1] == 2552 and all(b - a <= A.OCR_TILE for a, b in spans)
    assert all(spans[i][1] > spans[i + 1][0] for i in range(len(spans) - 1))  # overlapping
    assert all(end - start >= A.OCR_OVERLAP - 1 for (_s, end), (start, _e) in itertools.pairwise(spans))  # shared
    tiles = A.ocr_tiles(1920, 1080)
    assert len(tiles) == 6 and all(x1 - x0 <= 960 and y1 - y0 <= 960 for x0, y0, x1, y1 in tiles)
    assert {(x0, y0) for x0, y0, _x1, _y1 in tiles} >= {(0, 0), (1920 - (tiles[-1][2] - tiles[-1][0]), 0)}


def test_ocr_maps_pieces_padding_and_scales_back():
    ocr = engine_ocr()
    strip = picture(2552, 92, (1500, 30, 1700, 60))  # a wide thin strip like VS Code's input row
    lines = ocr.read_pass(strip)
    assert len(lines) == 1 and lines[0]["text"] == "MARK"
    x0, y0, x1, y1 = lines[0]["box"]
    assert abs(x0 - 1500) <= 1 and abs(y0 - 30) <= 1 and abs(x1 - 1701) <= 1 and abs(y1 - 61) <= 1
    assert all(w <= A.OCR_TILE and w / h <= A.OCR_MAX_ASPECT + 0.01 for w, h in ocr._engine.sizes)  # padded
    up = ocr.read_pass(picture(400, 120, (100, 40, 160, 70)), 2.0)
    bx = up[0]["box"]
    assert abs(bx[0] - 100) <= 1 and abs(bx[1] - 40) <= 1 and abs(bx[2] - 161) <= 1 and abs(bx[3] - 71) <= 1
    padded, dx, dy = A.pad_thin(picture(960, 92, (0, 0, 1, 1)))
    assert padded.size == (960, 240) and (dx, dy) == (0, 74)


def test_ocr_reads_small_crops_again_and_merges():
    ocr = engine_ocr()
    small = picture(500, 100, (50, 40, 120, 60))
    lines = ocr.read_targets(small, ["something else"])  # missing target: 1x, 2x and 1.5x
    passes = [A.ocr_tiles(500, 100), A.ocr_tiles(1000, 200), A.ocr_tiles(750, 150)]  # 1x, 2x (2 pieces), 1.5x
    assert len(lines) == 1 and len(ocr._engine.sizes) == sum(len(p) for p in passes) == 4
    assert all(w / h <= A.OCR_MAX_ASPECT + 0.01 and w <= A.OCR_TILE for w, h in ocr._engine.sizes)  # padded
    assert lines[0]["box"] == [50, 40, 121, 61]
    found = engine_ocr()
    found.read_targets(small, ["MARK"])
    assert len(found._engine.sizes) == 1  # found at once: no more passes
    big = engine_ocr()
    big.read_targets(picture(1600, 900, (10, 10, 20, 20)), ["nope"])
    assert len(big._engine.sizes) == 1 + len(A.ocr_tiles(1600, 900))  # whole, then pieces; not small: no 2x
    quick = engine_ocr()
    quick.read_targets(picture(1600, 900, (10, 10, 20, 20)))
    assert len(quick._engine.sizes) == 1  # nothing looked for: one look
    merged = A.merge_lines([{"text": "Queue anoth", "score": 0.95, "box": [10, 10, 100, 30]}],
                           [{"text": "Queue another message...", "score": 0.93, "box": [10, 10, 200, 30]},
                            {"text": "Edit", "score": 0.9, "box": [500, 10, 540, 30]}])
    assert [m["text"] for m in merged] == ["Queue another message...", "Edit"]


def test_ocr_lines_read_wide_pictures_again_at_full_resolution():
    calls = []

    class Recorder:
        @staticmethod
        def available():
            return True

        def read(self, image):  # pragma: no cover - read_targets is used
            raise AssertionError

        def read_targets(self, image, targets):
            calls.append((image.width, tuple(targets)))
            return [] if image.width == 1920 else [{"text": "Ask Claude", "score": 0.9, "box": [3000, 1200, 3200,
                                                                                               1230]}]

    d = dispatcher(ocr=Recorder())
    lines, scale = run(d._ocr_lines(picture(3440, 1356, (0, 0, 1, 1)), ["Ask Claude"]))
    assert calls == [(1920, ("Ask Claude",)), (3440, ("Ask Claude",))] and round(scale, 3) == round(3440 / 1920, 3)
    assert lines == [{"text": "Ask Claude", "score": 0.9, "box": [3000, 1200, 3200, 1230]}]
    calls.clear()
    run(d._ocr_lines(picture(3440, 1356, (0, 0, 1, 1))))
    assert calls == [(1920, ())]  # nothing looked for: no second pass
    real = engine_ocr("Ask Claude")  # the real Ocr: a quick look downscaled, then whole + pieces at full resolution
    d2 = dispatcher(ocr=real)
    found, _ = run(d2._ocr_lines(picture(3440, 1356, (3000, 1200, 3010, 1203)), ["Ask Claude"]))
    assert found and abs(found[0]["box"][0] - 3000) <= 3 and real._engine.sizes[0][0] == 1920
    missing = engine_ocr("something else")
    run(dispatcher(ocr=missing)._ocr_lines(picture(3440, 1356, (3000, 1200, 3010, 1203)), ["Ask Claude"]))
    assert len(missing._engine.sizes) == 1 + 1 + len(A.ocr_tiles(3440, 1356))


def test_region_math_maps_scaled_pictures_back_to_the_screen():
    window = {"left": 100, "top": 50, "width": 1000, "height": 500}
    area = A.sub_rect(window, A.parse_region("bottom-right"))
    assert area == {"left": 600, "top": 300, "width": 500, "height": 250}
    # a picture of that area taken at twice the pixels (HiDPI / a 2x pass): boxes come back in screen pixels
    assert A.screen_box([10, 20, 110, 40], area, 1000, 500) == [605, 310, 655, 320]
    assert A.to_screen(500, 250, area, 1000, 500) == (850, 425)
    strip = A.sub_rect({"left": 0, "top": 0, "width": 3441, "height": 1357}, (0.2584, 0.8355, 1.0, 0.9034))
    assert strip == {"left": 889, "top": 1134, "width": 2552, "height": 92}  # the live failure's strip


# ----------------------------------------------------------------------------- a real window (Windows only)
TK_APP = textwrap.dedent('''
    import ctypes, sys, tkinter as tk
    root = tk.Tk()
    root.title("Elvin UIA test window")
    root.geometry("360x140+40+40")
    button = tk.Button(root, text="Probe button", command=lambda: print("clicked", flush=True))
    button.pack(pady=30)
    root.update()
    ctypes.windll.user32.SetWindowTextW(button.winfo_id(), "Probe button")  # the name UIA reads
    print(int(root.wm_frame(), 16), flush=True)
    root.after(int(sys.argv[1]) * 1000, root.destroy)
    root.mainloop()
''')


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation")
def test_real_uia_finds_and_invokes_the_button_of_its_own_window(tmp_path):
    import importlib.util

    if not importlib.util.find_spec("uiautomation"):
        pytest.skip("uiautomation is not installed")
    script = tmp_path / "tk_app.py"
    script.write_text(TK_APP, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-u", str(script), "30"], stdout=subprocess.PIPE,  # noqa: S603
                            text=True)
    try:
        line = proc.stdout.readline().strip()
        if not line.isdigit():
            pytest.skip("no window (no desktop session)")
        hwnd = int(line)

        class NoInput:  # this test never moves the mouse or presses keys on the real desktop
            def available(self):
                return True

            def __getattr__(self, name):
                raise AssertionError(f"real input attempted: {name}")

        d = A.Dispatcher(A.Policy({}), os_name="windows", runner=FakeRunner(), gui=NoInput(), ocr=DeskOcr(),
                         log_lines=deque(maxlen=50), uia=A.Uia("windows"))
        found = handle(d, "find_element", {"name": "Probe button", "window": "Elvin UIA test window", "ocr": False})
        assert found["status"] == "ok", found
        best = found["result"]["best"]
        assert found["result"]["uia"] and best["source"] == "uia" and best["role"] == "button"
        assert best["confidence"] == 1.0 and found["result"]["window"]["title"] == "Elvin UIA test window"
        dry = handle(d, "click_element", {"name": "Probe button", "window": "Elvin UIA test window",
                                          "dry_run": True})
        assert dry["status"] == "ok" and dry["result"]["method"] == "dry_run"
        nodes = run(d.uia.snapshot(hwnd, A._Win32.rect(hwnd)))  # Invoke: no mouse, only this test's own window
        ref = next(n["ref"] for n in nodes if n["name"] == "Probe button")
        assert run(d.uia.invoke(ref)) is True  # (Tk draws its own buttons: the pattern call works, Tk ignores it)
        assert proc.poll() is None  # the window is still there - closed below
    finally:
        proc.terminate()
        proc.wait(10)
