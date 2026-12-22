"""Shared fakes for the window / focus / recipe tests (no tests here).

* ``FakeDesk`` - one fake desktop: its windows (topmost first), which one has the focus, and whether Windows' foreground
  lock lets ``focus_window`` change it. ``FakeWindows`` / ``DeskForeground`` read and change it like the agent's real
  ``Windows`` / ``Foreground`` helpers; ``DeskGui`` records every click / key / text with the window that had the focus.
* ``ClaudeScreen`` - OCR of a VS Code window with Claude Code's input box: the placeholder "Ask Claude" until text is
  typed into VS Code, the typed text after that, the placeholder again once Enter was pressed there.
* ``desk_dispatcher`` - the REAL agent Dispatcher (agent/elvin_agent.py) on that fake desktop.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from tests.test_devices_support import FakeRunner, FakeScreen, LaunchStub, load_agent

VSCODE = {"id": 101, "title": "main.py - project - Visual Studio Code", "process": "Code.exe",
          "rect": {"left": 0, "top": 0, "width": 1920, "height": 1080}}
BRAVE = {"id": 202, "title": "News - Brave", "process": "brave.exe",
         "rect": {"left": 0, "top": 0, "width": 1920, "height": 1080}}
NOTEPAD = {"id": 303, "title": "notes.txt - Notepad", "process": "Notepad.exe",
           "rect": {"left": 200, "top": 100, "width": 800, "height": 600}}


class FakeDesk:
    def __init__(self, windows: list[dict[str, Any]] | None = None, focused: int | None = None, *,
                 locked: bool = False) -> None:
        self.windows = [dict(w) for w in (windows if windows is not None else [BRAVE, VSCODE])]
        self.focused = focused if focused is not None else (self.windows[0]["id"] if self.windows else None)
        self.locked = locked  # Windows' foreground lock: focus_window cannot change the focus
        self.focus_calls: list[int] = []
        self.events: list[tuple] = []

    def window(self, wid: Any) -> dict[str, Any] | None:
        return next((w for w in self.windows if w["id"] == wid), None)

    def current(self) -> dict[str, Any]:
        win = self.window(self.focused)
        return dict(win) if win else {}

    def open(self, win: dict[str, Any]) -> None:
        self.windows.insert(0, dict(win))


class FakeWindows:
    def __init__(self, desk: FakeDesk) -> None:
        self.desk = desk

    def available(self) -> bool:
        return True

    def list(self) -> list[dict[str, Any]]:
        return [{**w, "foreground": w["id"] == self.desk.focused, "minimized": bool(w.get("minimized"))}
                for w in self.desk.windows]

    def foreground(self) -> dict[str, Any]:
        return self.desk.current()

    def focus(self, win: dict[str, Any]) -> bool:
        self.desk.focus_calls.append(win["id"])
        if self.desk.locked:
            return False
        self.desk.focused = win["id"]
        return True


class DeskForeground:
    def __init__(self, desk: FakeDesk) -> None:
        self.desk = desk

    def get(self) -> dict[str, Any]:
        return self.desk.current()


class DeskGui:
    """Records actions with the window that had the focus; ``on_write`` may move the focus mid-typing."""

    def __init__(self, desk: FakeDesk) -> None:
        self.desk = desk
        self.actions: list[tuple] = []
        self.on_write: Any = None

    def available(self) -> bool:
        return True

    def size(self) -> tuple[int, int]:
        return 1920, 1080

    def _where(self) -> str:
        return str(self.desk.current().get("process") or "")

    def click(self, x, y, button="left", clicks=1):
        self.actions.append(("click", x, y, self._where()))
        self.desk.events.append(("click", x, y, self._where()))

    def write(self, text, interval=0.01):
        self.actions.append(("write", text, self._where()))
        self.desk.events.append(("write", text, self._where()))
        if self.on_write:
            self.on_write()

    def paste(self, text):
        self.write(text)

    def press(self, key):
        self.actions.append(("press", key, self._where()))
        self.desk.events.append(("press", key, self._where()))

    def hotkey(self, keys):
        self.actions.append(("hotkey", tuple(keys), self._where()))
        self.desk.events.append(("hotkey", tuple(keys), self._where()))


class RegionScreen(FakeScreen):
    """A 1920x1080 primary monitor; ``grab_rect`` returns exactly the requested area (like mss)."""

    def __init__(self) -> None:
        super().__init__((1920, 1080))
        self.rects: list[dict[str, int]] = []

    def grab_rect(self, rect):
        from PIL import Image

        self.rects.append(dict(rect))
        image = Image.new("RGB", (rect["width"], rect["height"]), (30, 30, 40))
        image.info["area"] = dict(rect)
        return image


class DeskOcr:
    """OCR that knows where texts are on the screen (screen coordinates) and returns those inside the captured
    area, in the picture's own pixels - so region / window cropping is exercised for real."""

    def __init__(self, texts: list[tuple[str, list[int]]] | None = None) -> None:
        self.texts = list(texts or [])
        self.reads = 0

    @staticmethod
    def available() -> bool:
        return True

    def screen_texts(self) -> list[tuple[str, list[int]]]:
        return list(self.texts)

    def read(self, image):
        self.reads += 1
        area = image.info.get("area") or {"left": 0, "top": 0, "width": image.width, "height": image.height}
        sx, sy = image.width / area["width"], image.height / area["height"]
        out = []
        for text, (x0, y0, x1, y1) in self.screen_texts():
            if x0 >= area["left"] and y0 >= area["top"] and x1 <= area["left"] + area["width"] \
                    and y1 <= area["top"] + area["height"]:
                out.append({"text": text, "score": 0.97,
                            "box": [int((x0 - area["left"]) * sx), int((y0 - area["top"]) * sy),
                                    int((x1 - area["left"]) * sx), int((y1 - area["top"]) * sy)]})
        return out


class ClaudeScreen(DeskOcr):
    """VS Code with Claude Code open: the input box at the bottom with its placeholder (or what was typed into VS
    Code since), the "Claude Code" status-bar item at the bottom right, some code at the top."""

    INPUT = (400, 980, 900, 1010)
    STATUS = (1700, 1050, 1860, 1075)

    def __init__(self, desk: FakeDesk, *, show_input: bool = True) -> None:
        super().__init__()
        self.desk = desk
        self.show_input = show_input

    def typed(self) -> str:
        text = ""
        for event in self.desk.events:
            if event[0] == "write" and event[2] == "Code.exe":
                text += event[1]
            elif event[0] in ("press", "hotkey") and event[2] == "Code.exe" and "enter" in event[1]:
                text = ""  # sent
        return text

    def screen_texts(self):
        if self.desk.current().get("process") != "Code.exe":
            return [("News of the day", [100, 100, 600, 140])]
        out = [("def main():", [100, 100, 400, 130]), ("Claude Code", list(self.STATUS))]
        if self.show_input:
            typed = self.typed()
            out.append((typed if typed else "Ask Claude", list(self.INPUT)))
        return out


def desk_dispatcher(desk: FakeDesk, ocr: DeskOcr | None = None, *, policy: dict | None = None,
                    os_name: str = "windows") -> Any:
    agent = load_agent()
    return agent.Dispatcher(agent.Policy(policy or {}), os_name=os_name, runner=FakeRunner(), screen=RegionScreen(),
                            gui=DeskGui(desk), ocr=ocr or DeskOcr(), foreground=DeskForeground(desk),
                            resolver=LaunchStub(), log_lines=deque(maxlen=50), windows=FakeWindows(desk))
