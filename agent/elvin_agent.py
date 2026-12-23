#!/usr/bin/env python3
"""Elvin Ace device agent - lets the Elvin Ace app (on your home network) control this computer.

    python elvin_agent.py --server http://<server-LAN-IP>:8777 --pair ABCD-EFGH --name "Gaming PC"
    python elvin_agent.py                 # later runs: reconnects with the saved device token

What it does
* Pairs once with a one-time code and stores the long device token in a private config file
  (Windows %APPDATA%\\ElvinAgent, macOS ~/Library/Application Support/ElvinAgent, Linux ~/.config/elvin-agent).
* Connects to the app's Socket.IO namespace ``/device`` and runs ALLOW-LISTED commands only: open_url, launch_app,
  screenshot, click_text (OCR), click_xy, type_text, hotkey, focus_window, list_windows, list_processes,
  system_info, network_info, system_logs, ocr_screen, notify, power*, claude_code*, kill_process* (*need the user's
  approval in the app AND this device's local policy). network_info only reads: a fixed command per OS
  (ipconfig /all · ip addr + ip route · ifconfig + netstat -rn), never with arguments from the app.
* The right window (1.2): focus_window raises and focuses an app's window (Windows: AttachThreadInput and the
  foreground-lock workarounds; macOS: System Events; Linux: wmctrl / xdotool). type_text, hotkey, click_text,
  click_xy and ocr_screen take ``expect_window`` (an app or window title): when another window has the focus the
  command is refused and names that window - nothing is typed, pressed or clicked into the wrong app. click_text and
  ocr_screen take a ``region`` ("bottom-right", or a [x0, y0, x1, y1] fraction box) inside that window.
* Adaptive detection (1.3): find_element (read-only), click_element and set_text find a button or an input by its
  name, placeholder, automation id or visible text instead of a fixed position - Windows UI Automation first (the
  optional ``uiautomation`` package; Electron apps such as VS Code expose their web content through it), then OCR
  (tiled, padded and multi-scale, so small grey placeholder text in a wide strip is still read), then the whole
  window when a region missed. They keep the ``expect_window`` guard and the AI rules of click_text / type_text.
* Console commands (1.4): run_console runs ONE allow-listed diagnostic (ipconfig, ping, tracert, nslookup,
  systeminfo, getmac, whoami, netstat) or maintenance command (sfc /scannow | /verifyonly, chkdsk /scan, DISM
  /Online /Cleanup-Image /CheckHealth | /ScanHealth | /RestoreHealth) with exact arguments (:data:`CONSOLE_COMMANDS`)
  and returns its output and exit code - never through a shell. sfc / DISM / chkdsk run elevated through Windows'
  normal UAC prompt (approved on this PC) and need the user's approval in the app; policy.json ``console``.
* Looking at a window (1.5): screenshot takes ``expect_window`` / ``window`` and ``region`` and returns the exact
  screen rectangle the picture shows (``area``), so the app can draw a grid over it, ask its vision model where
  something is and turn the answer into an exact screen point (any DPI scaling, any monitor). click_xy with
  ``expect_window`` refuses a point that another window covers.
* Documents (1.5): open_document opens ONE existing document found by its name in the Documents, Desktop and
  Downloads folders (plus policy.json ``documents.folders``) in its default app - passive document types only
  (:data:`DOCUMENT_TYPES`: never programs, scripts, shortcuts or macro files).
* Critical boundaries: no file deletion (there is no such command), no arbitrary shell (apps are launched through
  the OS launcher, never a shell; typing into terminals, Run / "Create new task" boxes, the Start menu search and
  other command boxes, and destructive shell text are refused), power / Claude Code / stopping processes are
  refused unless approved in the app AND enabled in policy.json. Commands the AI asked for that the user did not
  approve are checked against the server's AI rules again: no Enter or other control keys, no OK / Run / Install /
  Send ... clicks (judged on the text really clicked), no raw clicks, no launcher / lock keys, everyday apps only,
  no command-line arguments.
* Physical kill switch: slam the mouse into a screen corner to abort any mouse/keyboard action (pyautogui fail-safe).
* "This PC": the Elvin Ace server can run this agent itself on its own computer (app/services/local_agent.py) with
  ``--config`` / ``--policy`` in its data folder and ``--parent-pid``: the agent exits when that server stops.

Python 3.9+. Packages: see requirements.txt (python-socketio[asyncio_client], aiohttp, mss, pyautogui, pillow,
psutil, rapidocr, numpy; uiautomation on Windows). Everything optional is imported lazily; missing pieces simply
remove capabilities.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import difflib
import functools
import io
import ipaddress
import json
import logging
import ntpath
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VERSION = "1.6.0"
NAMESPACE = "/device"
ACTIONS = ("open_url", "launch_app", "screenshot", "click_text", "click_xy", "type_text", "hotkey", "focus_window",
           "list_windows", "list_processes", "system_info", "network_info", "system_logs", "ocr_screen",
           "find_element", "click_element", "set_text", "notify", "power", "claude_code", "kill_process",
           "run_console", "open_document", "android_devices", "android_open_url", "android_launch_app",
           "android_screenshot", "android_info", "android_tap", "android_swipe", "android_type", "android_key",
           "android_pair", "android_connect")
#: What this agent can check (sent in the hello as ``info.features``): the app only sends ``expect_window`` /
#: ``region`` to agents that report them, because an older agent would ignore them and type anyway. 1.3 adds
#: ``find_element`` (it understands find_element / click_element / set_text); ``uia`` is added at run time when
#: Windows UI Automation is installed (:func:`agent_features`). 1.5 adds ``window_shot``: screenshot takes a window
#: (``expect_window`` / ``window``) and ``region`` and reports the exact screen rectangle it shows (``area``).
FEATURES = ("expect_window", "region", "focus_window", "list_windows", "find_element", "window_shot")
#: 1.6: Android phones connected to this computer by USB or wireless debugging, through Google's adb (agent_features
#: adds "android" when adb is found; the heartbeat lists the phones).
APPROVAL_ACTIONS = ("power", "claude_code", "kill_process")
HEARTBEAT_S = 25
log = logging.getLogger("elvin-agent")
Progress = Callable[..., Awaitable[None]]

# =============================================================================== safety rules (mirror the server)
SHELL_DANGER_RE = re.compile(
    r"\brm\s+-\w*[rf]|\brm\s+(?:-\w+\s+)*[/~*]|\b(?:rmdir|rd)\s+/s\b|\bdel\s+(?:/[a-z]\b|[a-z]:\\|\*|\.\.?\\)|"
    r"\berase\s+(?:/[a-z]\b|[a-z]:\\|\*)|\bformat\s+[a-z]:|\bmkfs(?:\.\w+)?\b|\bdd\s+if=|\bdiskpart\b|"
    r"\bremove-item\b|\bri\s+-r|\bshred\s+-|\bshutdown\s+[/-]\w|\b(?:stop|restart)-computer\b|"
    r"\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|fi|da)?sh\b|"
    r"\|\s*iex\b|\binvoke-expression\b|\biex\s*\(|-enc(?:odedcommand)?\s+[a-z0-9+/=]{16,}|\breg\s+delete\b|"
    r"\bvssadmin\s+delete\b|\bwmic\s+shadowcopy\b|\bbcdedit\b|\bcipher\s+/w\b|\bsudo\s+rm\b|"
    r"\bchmod\s+-R\s+0?777\s+/|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I)
APP_NAME_RE = re.compile(r"^[\w .+()\-]{1,80}$")
KEY_RE = re.compile(r"^(?:[a-z0-9]|f(?:[1-9]|1[0-9]|2[0-4])|ctrl|control|alt|option|shift|win|super|cmd|command|"
                    r"meta|enter|return|tab|esc|escape|space|backspace|delete|del|home|end|pageup|pagedown|up|"
                    r"down|left|right|insert|printscreen|prtsc|capslock|volumeup|volumedown|volumemute|"
                    r"playpause|nexttrack|prevtrack|[-=\[\];',./`\\])$")
MODIFIER = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "shift": "shift", "win": "win",
            "super": "win", "meta": "win", "cmd": "cmd", "command": "cmd"}
DENIED_HOTKEYS = [{"win", "r"}, {"win", "x"}, {"alt", "f2"}, {"ctrl", "alt", "t"}, {"ctrl", "alt", "delete"},
                  {"ctrl", "alt", "del"}]
TERMINAL_PROCESSES = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "wt.exe", "conhost.exe", "openconsole.exe",
    "wsl.exe", "bash.exe", "mintty.exe", "alacritty", "alacritty.exe", "wezterm-gui", "wezterm-gui.exe", "kitty",
    "terminal", "iterm2", "warp", "hyper", "tabby", "ghostty", "gnome-terminal-server", "gnome-terminal",
    "konsole", "xterm", "urxvt", "rxvt", "terminator", "tilix", "xfce4-terminal", "lxterminal", "mate-terminal",
    "qterminal", "foot", "st", "sakura", "guake", "yakuake", "terminology", "ptyxis", "kgx", "cool-retro-term"}
TERMINAL_CLASSES = {"consolewindowclass", "cascadia_hosting_window_class", "mintty", "virtualconsoleclass"}
#: Boxes that run whatever is typed into them: the Run dialog (Win+R) and Task Manager's "Create new task" dialog
#: ("Run new task"), in the common Windows display languages.
RUN_DIALOG_TITLES = {"run", "ausführen", "exécuter", "ejecutar", "esegui", "executar", "uitvoeren", "uruchamianie",
                     "выполнить", "実行", "运行", "執行", "실행",
                     "create new task", "neuen task erstellen", "créer une nouvelle tâche", "crear nueva tarea",
                     "crea nuova attività", "criar nova tarefa", "nieuwe taak maken", "utwórz nowe zadanie",
                     "создать новую задачу", "создать задачу", "新しいタスクの作成", "新建任务", "建立新工作",
                     "새 작업 만들기"}
#: Other windows whose text box runs commands or any program: the Start menu / Windows search, PowerToys Run,
#: KRunner and other Linux launchers, PowerShell ISE, macOS Script Editor. Typing into them is refused like typing
#: into a terminal (policy.json typing.allow_terminals allows it).
COMMAND_BOX_PROCESSES = {
    "searchhost.exe", "searchapp.exe", "searchui.exe", "startmenuexperiencehost.exe", "powertoys.powerlauncher.exe",
    "powershell_ise.exe", "krunner", "albert", "ulauncher", "rofi", "dmenu", "wofi", "fuzzel", "script editor"}

# ----------------------------------------------------------------------------- the AI's extra rules (mirror the server)
# Commands the AI asked for (``requested_by`` is not "user...") that the user did not approve (``approved`` is not
# true) are checked against the same rules as app/services/devices.py ``needs_approval``: the server should never
# send them, so a refusal here means the server's policy missed something (defence in depth).
SENSITIVE_HOTKEYS = [{"shift", "delete"}, {"shift", "del"}, {"cmd", "backspace"}, {"cmd", "delete"},
                     {"cmd", "alt", "backspace"}, {"ctrl", "shift", "delete"}, {"alt", "f4"}, {"cmd", "q"},
                     {"ctrl", "w"}, {"cmd", "w"}]
SENSITIVE_CLICK_RE = re.compile(
    r"\b(delete|remove|erase|wipe|format|uninstall|discard|trash|empty|destroy|reset|factory|"
    r"post|tweet|retweet|publish|share|send|submit|reply|comment|upload|"
    r"pay|buy|purchase|order|checkout|donate|transfer|subscribe|"
    r"block|report|unfriend|unfollow|deactivate|sign\s*out|log\s*out|shut\s*down|restart)\b", re.I)
AI_SENSITIVE_CLICK_RE = re.compile(
    r"\b(ok|okay|run|yes|allow|install|continue|accept|agree|proceed|confirm|grant|trust|enable|keep|replace|"
    r"overwrite)\b", re.I)
AI_LOCK_HOTKEYS = [{"win", "l"}, {"ctrl", "cmd", "q"}, {"ctrl", "alt", "l"}]
AI_LAUNCHER_HOTKEYS = [{"win", "e"}, {"win", "s"}, {"win", "q"}, {"ctrl", "esc"}, {"ctrl", "escape"},
                       {"ctrl", "shift", "esc"}, {"ctrl", "shift", "escape"}, {"cmd", "space"}, {"alt", "space"}]
AI_SAFE_APPS = frozenset({
    "notepad", "notepad++", "wordpad", "gedit", "kate", "mousepad", "calculator", "paint", "mspaint", "paint 3d",
    "photos", "preview", "snipping tool", "chrome", "chromium", "edge", "firefox", "brave", "opera", "vivaldi",
    "safari", "spotify", "vlc", "music", "media player", "windows media player", "groove music", "movies & tv",
    "films & tv", "quicktime player", "itunes", "word", "excel", "powerpoint", "outlook", "onenote", "libreoffice",
    "libreoffice writer", "libreoffice calc", "libreoffice impress", "pages", "numbers", "keynote", "vscode",
    "teams", "slack", "discord", "zoom", "telegram", "whatsapp", "signal", "skype", "mail", "messages", "notes",
    "kindle", "steam", "clock", "calendar", "weather", "maps",
})
COMMAND_RUNNER_APPS = frozenset({
    "cmd", "command prompt", "powershell", "windows powershell", "powershell ise", "powershell_ise", "pwsh", "wt",
    "windows terminal", "terminal", "iterm", "iterm2", "bash", "sh", "zsh", "fish", "wsl", "conhost", "openconsole",
    "gnome-terminal", "konsole", "xterm", "taskmgr", "explorer", "regedit", "registry editor", "mmc", "control",
    "msiexec", "rundll32", "regsvr32", "wscript", "cscript", "mshta", "schtasks", "at", "sc", "reg", "netsh", "wmic",
    "certutil", "bitsadmin", "msbuild", "installutil", "diskpart", "format", "script editor", "automator",
    "osascript", "python", "python3", "py", "pythonw", "node", "perl", "ruby", "java", "javaw", "krunner",
})
KEY_NAMES = {"return": "enter", "escape": "esc", "del": "delete", "prtsc": "printscreen"}
NEEDS_APPROVAL = "needs the user's approval in the app"
# ------------------------------------------------------------------------------- Android (adb)
#: A phone as adb names it: a USB serial, or address:port / mDNS name of wireless debugging
ANDROID_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
#: Wireless debugging (Android 11+): the phone's LAN address and port, as its "Wireless debugging" screen shows them
ANDROID_HOST_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}$")
ANDROID_PAIR_CODE_RE = re.compile(r"^\d{6}$")
#: The keys a phone may be sent, by name; the AI presses the harmless ones without an approval
ANDROID_KEYS = {"home": "KEYCODE_HOME", "back": "KEYCODE_BACK", "recents": "KEYCODE_APP_SWITCH",
                "volume_up": "KEYCODE_VOLUME_UP", "volume_down": "KEYCODE_VOLUME_DOWN", "mute": "KEYCODE_VOLUME_MUTE",
                "wake": "KEYCODE_WAKEUP", "sleep": "KEYCODE_SLEEP", "play_pause": "KEYCODE_MEDIA_PLAY_PAUSE",
                "next": "KEYCODE_MEDIA_NEXT", "previous": "KEYCODE_MEDIA_PREVIOUS", "enter": "KEYCODE_ENTER",
                "delete": "KEYCODE_DEL", "tab": "KEYCODE_TAB", "escape": "KEYCODE_ESCAPE", "search": "KEYCODE_SEARCH",
                "menu": "KEYCODE_MENU", "power": "KEYCODE_POWER", "camera": "KEYCODE_CAMERA"}
ANDROID_SAFE_KEYS = frozenset({"home", "back", "recents", "volume_up", "volume_down", "mute", "wake", "play_pause",
                               "next", "previous"})
#: What acts on the phone's screen (android.input in policy.json switches these off)
ANDROID_INPUT = ("android_tap", "android_swipe", "android_type", "android_key")
#: Everyday apps by the name people say; any other name is looked up among the installed packages
ANDROID_APPS = {"youtube": "com.google.android.youtube", "youtube music": "com.google.android.apps.youtube.music",
                "chrome": "com.android.chrome", "gmail": "com.google.android.gm",
                "maps": "com.google.android.apps.maps", "google maps": "com.google.android.apps.maps",
                "photos": "com.google.android.apps.photos", "google photos": "com.google.android.apps.photos",
                "calendar": "com.google.android.calendar", "clock": "com.google.android.deskclock",
                "calculator": "com.google.android.calculator", "messages": "com.google.android.apps.messaging",
                "contacts": "com.google.android.contacts", "phone": "com.google.android.dialer",
                "play store": "com.android.vending", "settings": "com.android.settings", "whatsapp": "com.whatsapp",
                "spotify": "com.spotify.music", "netflix": "com.netflix.mediaclient",
                "instagram": "com.instagram.android",
                "telegram": "org.telegram.messenger", "files": "com.google.android.apps.nbu.files",
                "google": "com.google.android.googlequicksearchbox", "drive": "com.google.android.apps.docs",
                "keep": "com.google.android.keep", "camera": "com.android.camera2"}
ANDROID_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")


def android_quote(text: str) -> str:
    """One argument for the phone's own shell (adb shell joins its arguments into a command line there)."""
    return "'" + text.replace("'", "'\\''") + "'"


def android_input_text(text: str) -> str:
    """Text for ``input text``: a space is %s there; quoted for the phone's shell."""
    return android_quote(text.replace(" ", "%s"))


PROTECTED_PROCESSES = {
    "system", "system idle process", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe", "registry", "memory compression",
    "launchd", "kernel_task", "windowserver", "loginwindow", "systemd", "init", "xorg", "xwayland",
    "gnome-shell", "kwin_x11", "kwin_wayland", "plasmashell", "sshd", "dbus-daemon"}


class Refused(Exception):
    """The command is not allowed (policy / approval / boundary)."""


class ActionError(Exception):
    """The command was allowed but failed."""


# =============================================================================== platform + config
def current_os(plat: str | None = None) -> str:
    p = (plat or sys.platform).lower()
    if p.startswith("win"):
        return "windows"
    if p == "darwin":
        return "macos"
    return "linux"


def os_label() -> str:
    name = current_os()
    if name == "windows":
        build = sys.getwindowsversion().build if hasattr(sys, "getwindowsversion") else 0
        return f"Windows {'11' if build >= 22000 else platform.release()}"
    if name == "macos":
        return f"macOS {platform.mac_ver()[0]}".strip()
    try:
        info = platform.freedesktop_os_release()  # type: ignore[attr-defined]
        return info.get("PRETTY_NAME") or "Linux"
    except (OSError, AttributeError):
        return "Linux"


def config_dir(os_name: str | None = None) -> Path:
    os_name = os_name or current_os()
    if os_name == "windows":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "ElvinAgent"
    if os_name == "macos":
        return Path.home() / "Library" / "Application Support" / "ElvinAgent"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "elvin-agent"


def restrict_windows_acl(path: Path) -> bool:
    """Only the current user may read the token file (inheritance removed). Best effort."""
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    if not user:
        return False
    principal = f"{domain}\\{user}" if domain else user
    try:
        out = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],  # noqa: S603,S607
                             capture_output=True, timeout=20, check=False, **_no_window())
        return out.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def save_private_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON readable by the current user only (0600 / user-only ACL)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    elif not restrict_windows_acl(path):
        log.warning("could not restrict the permissions of %s (the folder is still private to your profile)", path)


def load_json(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# =============================================================================== local policy
#: allow_commands of the version-1 default policy (agent 1.0): a policy.json that still allows all of them gets the
#: read-only actions added since (see :func:`migrate_policy`); a list the owner narrowed down stays exactly as is.
V1_ALLOW_COMMANDS = ("open_url", "launch_app", "screenshot", "click_text", "click_xy", "type_text", "hotkey",
                     "list_processes", "system_info", "system_logs", "ocr_screen", "notify")
READ_ONLY_SINCE_V2 = ("network_info",)
#: allow_commands of the version-2 default policy (agent 1.1): one that still allows all of them gets the window
#: actions of version 3 (focus_window raises an app's window, list_windows only reads) - same rule as v1 -> v2.
V2_ALLOW_COMMANDS = (*V1_ALLOW_COMMANDS, *READ_ONLY_SINCE_V2)
WINDOW_ACTIONS_SINCE_V3 = ("focus_window", "list_windows")
#: allow_commands of the version-3 default policy (agent 1.2): one that still allows all of them gets the element
#: actions of version 4 (find_element only reads; click_element / set_text act like click_text / type_text).
V3_ALLOW_COMMANDS = (*V2_ALLOW_COMMANDS, *WINDOW_ACTIONS_SINCE_V3)
ELEMENT_ACTIONS_SINCE_V4 = ("find_element", "click_element", "set_text")
#: allow_commands of the version-4 default policy (agent 1.3): one that still allows all of them gets run_console of
#: version 5 (allow-listed console commands; sfc / DISM / chkdsk only with the user's approval and the UAC prompt).
V4_ALLOW_COMMANDS = (*V3_ALLOW_COMMANDS, *ELEMENT_ACTIONS_SINCE_V4)
CONSOLE_SINCE_V5 = ("run_console",)
#: allow_commands of the version-5 default policy (agent 1.4): one that still allows all of them gets open_document of
#: version 6 (opens an existing document by name; passive file types in the user's document folders only).
V5_ALLOW_COMMANDS = (*V4_ALLOW_COMMANDS, *CONSOLE_SINCE_V5)
DOCUMENTS_SINCE_V6 = ("open_document",)
#: allow_commands of the version-6 default policy (agent 1.5): one that still allows all of them gets the Android
#: actions of version 7 (agent 1.6: a phone connected by USB or wireless debugging, through adb).
V6_ALLOW_COMMANDS = (*V5_ALLOW_COMMANDS, *DOCUMENTS_SINCE_V6)
ANDROID_SINCE_V7 = ("android_devices", "android_open_url", "android_launch_app", "android_screenshot", "android_info",
                    "android_tap", "android_swipe", "android_type", "android_key", "android_pair", "android_connect")
DEFAULT_POLICY: dict[str, Any] = {
    "version": 7,
    "allow_commands": ["open_url", "launch_app", "screenshot", "click_text", "click_xy", "type_text", "hotkey",
                       "focus_window", "list_windows", "list_processes", "system_info", "network_info", "system_logs",
                       "ocr_screen", "find_element", "click_element", "set_text", "notify", "run_console",
                       "open_document", *ANDROID_SINCE_V7],
    "deny_commands": [],
    "power": {"enabled": False, "actions": ["lock", "sleep", "restart", "shutdown"], "cancel_window_s": 30},
    "claude_code": {"enabled": False, "allowed_folders": [], "binary": "", "permission_mode": "dontAsk",
                    "allowed_tools": ["Read", "Edit", "Write", "Glob", "Grep"], "max_turns": 30,
                    "max_timeout_s": 1800, "bare": False},
    "kill_process": {"enabled": False},
    # run_console: which allow-listed programs may run (CONSOLE_COMMANDS), whether elevated runs (UAC) are allowed,
    # the longest run and the most output sent back
    "console": {"enabled": True, "allowed": ["ipconfig", "ping", "tracert", "nslookup", "systeminfo", "getmac",
                                             "whoami", "netstat", "sfc", "dism", "chkdsk"],
                "allow_elevated": True, "max_timeout_s": 2700, "max_output_kb": 256},
    "apps": {"allow": [], "deny": ["cmd", "command prompt", "powershell", "pwsh", "windows terminal", "wt",
                                   "terminal", "iterm", "iterm2", "bash", "sh", "zsh", "wsl", "regedit", "diskpart",
                                   "gnome-terminal", "konsole", "xterm", "registry editor", "format"]},
    "typing": {"allow_terminals": False, "max_chars": 2000},
    "screenshot": {"max_width": 1600, "jpeg_quality": 70},
    # open_document: looks in Documents, Desktop and Downloads, plus these folders
    "documents": {"enabled": True, "folders": []},
    # Android phones through adb (USB debugging, or wireless debugging on Android 11+): adb = its full path when it is
    # not on PATH; input = taps, swipes, typing and keys (the AI needs your approval for them anyway)
    "android": {"enabled": True, "adb": "", "input": True},
}
PERMISSION_MODES = ("default", "acceptEdits", "plan", "dontAsk", "auto")
TOOL_RULE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}(?:\([^()\n&|<>^%!\"]{0,120}\))?$")


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(base))
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def migrate_policy(data: dict[str, Any] | None) -> dict[str, Any]:
    """A version-1 policy.json (written by agent 1.0) whose allow_commands still holds every v1 default also allows
    the read-only actions added in version 2 (network_info); a version-2 one (agent 1.1) that still holds every v2
    default also allows the window actions of version 3 (focus_window, list_windows); a version-3 one (agent 1.2)
    that still holds every v3 default also allows the element actions of version 4 (find_element, click_element,
    set_text); a version-4 one (agent 1.3) that still holds every v4 default also allows run_console of version 5; a
    version-5 one (agent 1.4) that still holds every v5 default also allows open_document of version 6; a version-6
    one (agent 1.5) that still holds every v6 default also allows the Android actions of version 7.
    Applied in memory only - the file is not rewritten - and never to a list the owner narrowed down (or
    an action the owner denied)."""
    data = dict(data or {})
    try:
        version = int(data.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    allow = data.get("allow_commands")
    denied = data.get("deny_commands") if isinstance(data.get("deny_commands"), list) else []
    if version < 2 and isinstance(allow, list) and set(V1_ALLOW_COMMANDS) <= set(allow):
        allow = [*allow, *(a for a in READ_ONLY_SINCE_V2 if a not in allow and a not in denied)]
        data["allow_commands"] = allow
        version = data["version"] = 2
    if version == 2 and isinstance(allow, list) and set(V2_ALLOW_COMMANDS) <= set(allow):
        allow = [*allow, *(a for a in WINDOW_ACTIONS_SINCE_V3 if a not in allow and a not in denied)]
        data["allow_commands"] = allow
        version = data["version"] = 3
    if version == 3 and isinstance(allow, list) and set(V3_ALLOW_COMMANDS) <= set(allow):
        allow = [*allow, *(a for a in ELEMENT_ACTIONS_SINCE_V4 if a not in allow and a not in denied)]
        data["allow_commands"] = allow
        version = data["version"] = 4
    if version == 4 and isinstance(allow, list) and set(V4_ALLOW_COMMANDS) <= set(allow):
        allow = [*allow, *(a for a in CONSOLE_SINCE_V5 if a not in allow and a not in denied)]
        data["allow_commands"] = allow
        version = data["version"] = 5
    if version == 5 and isinstance(allow, list) and set(V5_ALLOW_COMMANDS) <= set(allow):
        allow = [*allow, *(a for a in DOCUMENTS_SINCE_V6 if a not in allow and a not in denied)]
        data["allow_commands"] = allow
        version = data["version"] = 6
    if version == 6 and isinstance(allow, list) and set(V6_ALLOW_COMMANDS) <= set(allow):
        data["allow_commands"] = [*allow, *(a for a in ANDROID_SINCE_V7 if a not in allow and a not in denied)]
        data["version"] = 7
    return data


class Policy:
    """The device owner's own rules (policy.json next to the config). The app cannot change them."""

    def __init__(self, data: dict[str, Any] | None = None, path: Path | None = None) -> None:
        self.data = _merge(DEFAULT_POLICY, migrate_policy(data))
        self.path = path

    @classmethod
    def load(cls, path: Path, *, create: bool = True) -> Policy:
        if path.is_file():
            return cls(load_json(path), path)
        policy = cls({}, path)
        if create:
            policy.save()
        return policy

    def save(self) -> None:
        if self.path is not None:
            save_private_json(self.path, self.data)

    def section(self, name: str) -> dict[str, Any]:
        value = self.data.get(name)
        return value if isinstance(value, dict) else {}

    def command_allowed(self, action: str) -> tuple[bool, str]:
        if action not in ACTIONS:
            return False, f"unknown action {action!r}"
        if action in (self.data.get("deny_commands") or []):
            return False, f"{action} is denied by this device's policy"
        if action in APPROVAL_ACTIONS:
            if not self.section(action).get("enabled"):
                return False, f"{action} is disabled in this device's policy (policy.json: {action}.enabled)"
            return True, ""
        if action not in (self.data.get("allow_commands") or []):
            return False, f"{action} is not in allow_commands of this device's policy"
        return True, ""

    def app_allowed(self, name: str) -> tuple[bool, str]:
        apps = self.section("apps")
        key = name.strip().lower()
        stem = re.sub(r"\.(exe|app|lnk)$", "", key)
        deny = [str(d).lower() for d in apps.get("deny") or []]
        if key in deny or stem in deny or "uninstall" in key:
            return False, f"launching {name!r} is denied by this device's policy"
        allow = [str(a).lower() for a in apps.get("allow") or []]
        if allow and key not in allow and stem not in allow:
            return False, f"{name!r} is not in apps.allow of this device's policy"
        return True, ""

    def folder_allowed(self, folder: str) -> tuple[bool, str]:
        roots = [str(f) for f in self.section("claude_code").get("allowed_folders") or [] if str(f).strip()]
        if not roots:
            return False, "no folders are allowed for Claude Code (policy.json: claude_code.allowed_folders)"
        try:
            real = os.path.realpath(os.path.expanduser(folder))
        except (OSError, ValueError):
            return False, "invalid folder"
        for root in roots:
            base = os.path.realpath(os.path.expanduser(root))
            try:
                if os.path.commonpath([os.path.normcase(real), os.path.normcase(base)]) == os.path.normcase(base):
                    return True, real
            except ValueError:  # different drives on Windows
                continue
        return False, f"{folder} is not inside an allowed folder of this device's policy"

    def summary(self) -> dict[str, Any]:
        return {"power": bool(self.section("power").get("enabled")),
                "claude_code": bool(self.section("claude_code").get("enabled")),
                "kill_process": bool(self.section("kill_process").get("enabled")),
                "typing_terminals": bool(self.section("typing").get("allow_terminals")),
                "console": bool(self.section("console").get("enabled")),
                "folders": len(self.section("claude_code").get("allowed_folders") or [])}


# =============================================================================== small validators
def check_url(url: str) -> str:
    url = (url or "").strip()
    if not url or any(ord(c) < 32 or c.isspace() for c in url):
        raise Refused("invalid URL")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise Refused("only http:// and https:// pages can be opened")
    if parts.username or parts.password:
        raise Refused("URLs with credentials are refused")
    return url


def normalize_keys(keys: list[str]) -> list[str]:
    if not isinstance(keys, list) or not 1 <= len(keys) <= 4:
        raise Refused("hotkey needs 1-4 keys")
    out = []
    for key in keys:
        k = str(key).strip().lower()
        if not KEY_RE.match(k):
            raise Refused(f"unknown key {key!r}")
        out.append(k)
    combo = {MODIFIER.get(k, k) for k in out}
    if any(denied <= combo for denied in DENIED_HOTKEYS):
        raise Refused("that key combination opens a command runner and is never pressed")
    return out


def pyautogui_keys(keys: list[str], os_name: str) -> list[str]:
    table = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "option" if os_name == "macos" else "alt",
             "shift": "shift", "win": "win", "super": "win", "meta": "win",
             "cmd": "command" if os_name == "macos" else "ctrl", "command": "command" if os_name == "macos" else "ctrl",
             "return": "enter", "escape": "esc", "del": "delete", "prtsc": "printscreen"}
    return [table.get(k, k) for k in keys]


def key_combos(keys: list[str], os_name: str = "") -> list[set[str]]:
    """The combination as canonical key names, plus what is really pressed off macOS (cmd becomes ctrl there)."""
    combo = {KEY_NAMES.get(MODIFIER.get(k, k), MODIFIER.get(k, k)) for k in (str(x).strip().lower() for x in keys)}
    pressed = combo if os_name == "macos" else {"ctrl" if k == "cmd" else k for k in combo}
    return [combo] if pressed == combo else [combo, pressed]


def combo_in(keys: list[str], rules: list[set[str]], os_name: str = "") -> bool:
    return any({KEY_NAMES.get(k, k) for k in rule} <= combo for combo in key_combos(keys, os_name) for rule in rules)


def app_key(name: Any) -> str:
    """Normalised app name for the AI rules (same as the server's ``app_key``)."""
    key = re.sub(r"\.(?:exe|app|lnk|desktop)$", "", " ".join(str(name or "").lower().split()))
    return ALIASES.get(key, key)


def control_chars(text: str) -> bool:
    """Enter (\\r / \\n), Tab, Esc, Backspace, form feed, line separators ...: typed text presses them as keys."""
    return any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in text)


def sensitive_text(text: str) -> bool:
    """A click target the AI needs an approval for (delete / send / post ... and OK / Run / Install ...)."""
    return bool(SENSITIVE_CLICK_RE.search(text) or AI_SENSITIVE_CLICK_RE.search(text))


def ai_unapproved(cmd: dict[str, Any]) -> bool:
    """A command the AI asked for that the user did not approve (the server marks both on every command)."""
    who = cmd.get("requested_by")
    return cmd.get("approved") is not True and isinstance(who, str) and not who.startswith("user")


def ai_refusal(action: str, args: dict[str, Any], os_name: str = "") -> str | None:
    """Why the AI may not run this command without the user's approval, else None (server rules, checked again)."""
    if action in ("android_tap", "android_swipe"):
        return f"a tap or swipe on the phone by the AI {NEEDS_APPROVAL}"
    if action == "android_type":
        return f"typing on the phone by the AI {NEEDS_APPROVAL}"
    if action == "android_key" and str(args.get("key") or "") not in ANDROID_SAFE_KEYS:
        return f"pressing {str(args.get('key'))[:20]} on the phone {NEEDS_APPROVAL}"
    if action in ("android_pair", "android_connect"):
        return f"pairing or connecting a phone {NEEDS_APPROVAL}"
    if action == "click_xy":
        return f"a raw click by the AI {NEEDS_APPROVAL}"
    if action == "click_text" and sensitive_text(str(args.get("text") or "")):
        return f"clicking “{str(args.get('text'))[:60]}” {NEEDS_APPROVAL}"
    if action == "click_element" and sensitive_text(str(args.get("name") or "")):
        return f"clicking “{str(args.get('name'))[:60]}” {NEEDS_APPROVAL}"
    if action == "set_text" and (args.get("enter") or control_chars(str(args.get("text") or ""))):
        return f"pressing Enter or another control key (line breaks, Tab, Esc ...) {NEEDS_APPROVAL}"
    if action == "type_text":
        if args.get("enter") or control_chars(str(args.get("text") or "")):
            return f"pressing Enter or another control key (line breaks, Tab, Esc ...) {NEEDS_APPROVAL}"
        if args.get("target") and sensitive_text(str(args["target"])):
            return f"clicking “{str(args['target'])[:60]}” before typing {NEEDS_APPROVAL}"
    if action == "hotkey":
        keys = [str(k) for k in args.get("keys") or []]
        rules = [*SENSITIVE_HOTKEYS, {"enter"}, *AI_LOCK_HOTKEYS, *AI_LAUNCHER_HOTKEYS]
        if {"win"} in key_combos(keys, os_name) or combo_in(keys, rules, os_name):
            return f"pressing {'+'.join(keys)} {NEEDS_APPROVAL}"
    if action == "launch_app" and args.get("args"):
        return f"starting “{str(args.get('app'))[:60]}” with command-line arguments {NEEDS_APPROVAL}"
    if action == "launch_app" and app_key(args.get("app")) not in AI_SAFE_APPS:
        return f"launching “{str(args.get('app'))[:60]}” {NEEDS_APPROVAL} (the AI may only open everyday apps itself)"
    return None


def validate_server_url(url: str, *, allow_public: bool = False) -> str:
    """The app must be on the home network (http over the internet would expose the device token)."""
    url = (url or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SystemExit(f"--server must look like http://<server-LAN-IP>:8777 (got {url!r})")
    if parts.scheme == "http" and not allow_public:
        try:
            infos = socket.getaddrinfo(parts.hostname, parts.port or 80)
        except OSError as exc:
            raise SystemExit(f"cannot resolve {parts.hostname}: {exc}") from exc
        for info in infos:
            addr = ipaddress.ip_address(info[4][0].split("%")[0])
            if not (addr.is_private or addr.is_loopback or addr.is_link_local):
                raise SystemExit(f"{parts.hostname} is not on your home network; refusing to send the device token "
                                 "over plain http (use https or --allow-public-server)")
    return url


# =============================================================================== process runner
def _no_window() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class Runner:
    """Runs fixed argv lists (never through a shell). Tests replace it with a recorder."""

    def run(self, argv: list[str], *, timeout: float = 30.0, input_text: str | None = None,
            cwd: str | None = None, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=timeout,  # noqa: S603
                              cwd=cwd,
                              env=env, check=False, encoding="utf-8", errors="replace", **_no_window())
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def run_text(self, argv: list[str], *, timeout: float = 30.0, encoding: str = "utf-8") -> tuple[int, str, str]:
        """Like :meth:`run`, decoding the output with ``encoding`` (Windows console tools such as ipconfig write
        the OEM code page, not UTF-8)."""
        proc = subprocess.run(argv, capture_output=True, timeout=timeout, check=False, **_no_window())  # noqa: S603
        return (proc.returncode, (proc.stdout or b"").decode(encoding, errors="replace"),
                (proc.stderr or b"").decode(encoding, errors="replace"))

    def run_bytes(self, argv: list[str], *, timeout: float) -> tuple[int, bytes]:
        """A console program's raw output (stdout and stderr together), no shell - decoded by the caller (sfc writes
        UTF-16). Raises ``subprocess.TimeoutExpired`` after ``timeout`` (the program is killed)."""
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,  # noqa: S603 - fixed argv
                              stderr=subprocess.STDOUT, timeout=timeout, check=False, **_no_window())
        return proc.returncode, proc.stdout or b""

    def run_elevated(self, argv: list[str], *, env: dict[str, str], timeout: float) -> tuple[int, str]:
        """Runs :func:`elevated_plan`'s PowerShell: Windows shows its normal UAC prompt and the user decides there.
        Returns PowerShell's exit code (the program's) and its error text (e.g. the prompt was declined)."""
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,  # noqa: S603 - fixed argv
                              timeout=timeout, check=False, env={**os.environ, **env}, **_no_window())
        return proc.returncode, (proc.stderr or b"").decode(console_encoding("windows"), errors="replace")

    def spawn(self, argv: list[str], *, cwd: str | None = None) -> None:
        kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                  "stderr": subprocess.DEVNULL, "cwd": cwd, "close_fds": True}
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)  # noqa: S603 - fixed argv from the resolver, no shell

    def open_console(self, argv: list[str], *, cwd: str | None = None) -> None:
        """A console program in a visible window of its own (Windows: CREATE_NEW_CONSOLE - with DETACHED_PROCESS a
        console program has no window at all). Elsewhere terminals are ordinary apps: :meth:`spawn`."""
        if os.name != "nt":
            self.spawn(argv, cwd=cwd)
            return
        subprocess.Popen(argv, cwd=cwd, close_fds=True,  # noqa: S603 - fixed argv from the resolver, no shell
                         creationflags=0x00000010 | 0x00000200)  # CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP

    def run_out(self, argv: list[str], *, timeout: float) -> tuple[int, bytes, str]:
        """A program's raw standard output (a PNG from ``adb exec-out screencap``) and its error text apart."""
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,  # noqa: S603 - fixed argv
                              timeout=timeout, check=False, **_no_window())
        return proc.returncode, proc.stdout or b"", (proc.stderr or b"").decode("utf-8", errors="replace")

    def startfile(self, target: str) -> None:
        os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606 - Windows ShellExecute, no shell parsing

    def open_url(self, url: str) -> bool:
        import webbrowser

        return bool(webbrowser.open(url, new=2))


# =============================================================================== app launcher (per OS)
@dataclass
class LaunchPlan:
    kind: str  # "argv" | "startfile"
    target: Any
    label: str


ALIASES = {"google chrome": "chrome", "chromium": "chrome", "microsoft edge": "edge", "msedge": "edge",
           "mozilla firefox": "firefox", "brave browser": "brave", "vs code": "vscode", "visual studio code": "vscode",
           "code": "vscode", "file explorer": "explorer", "files": "explorer", "finder": "explorer",
           "text editor": "notepad", "textedit": "notepad", "calc": "calculator", "task manager": "taskmgr",
           "activity monitor": "taskmgr", "microsoft word": "word", "microsoft excel": "excel",
           "microsoft powerpoint": "powerpoint", "microsoft outlook": "outlook", "microsoft teams": "teams",
           "ms teams": "teams", "system settings": "settings", "control panel": "settings", "zoom.us": "zoom",
           "apple music": "music", "itunes": "music"}
WINDOWS_APPS: dict[str, dict[str, Any]] = {
    "chrome": {"paths": [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                         r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                         r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"], "exe": "chrome.exe"},
    "edge": {"paths": [r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
                       r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"], "exe": "msedge.exe"},
    "firefox": {"paths": [r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
                          r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe"], "exe": "firefox.exe"},
    "brave": {"paths": [r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
                        r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"], "exe": "brave.exe"},
    "vscode": {"paths": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
                         r"%ProgramFiles%\Microsoft VS Code\Code.exe"], "shortcut": "visual studio code"},
    "notepad": {"exe": "notepad.exe"}, "paint": {"exe": "mspaint.exe"}, "explorer": {"exe": "explorer.exe"},
    "taskmgr": {"exe": "taskmgr.exe"}, "calculator": {"exe": "calc.exe", "uri": "calculator:"},
    "settings": {"uri": "ms-settings:"}, "store": {"uri": "ms-windows-store:"},
    "spotify": {"paths": [r"%APPDATA%\Spotify\Spotify.exe"], "shortcut": "spotify", "uri": "spotify:"},
    "steam": {"paths": [r"%ProgramFiles(x86)%\Steam\steam.exe", r"%ProgramFiles%\Steam\steam.exe"],
              "uri": "steam://open/main"},
    "vlc": {"paths": [r"%ProgramFiles%\VideoLAN\VLC\vlc.exe", r"%ProgramFiles(x86)%\VideoLAN\VLC\vlc.exe"]},
    "word": {"exe": "winword.exe"}, "excel": {"exe": "excel.exe"}, "powerpoint": {"exe": "powerpnt.exe"},
    "outlook": {"exe": "outlook.exe"}, "whatsapp": {"shortcut": "whatsapp", "uri": "whatsapp:"},
    "teams": {"shortcut": "microsoft teams", "uri": "msteams:"}, "discord": {"shortcut": "discord"},
    "telegram": {"shortcut": "telegram"}, "slack": {"shortcut": "slack"}, "zoom": {"shortcut": "zoom"},
    "obs": {"shortcut": "obs studio"}, "music": {"shortcut": "media player"},
}
MAC_APPS = {"chrome": "Google Chrome", "edge": "Microsoft Edge", "firefox": "Firefox", "brave": "Brave Browser",
            "vscode": "Visual Studio Code", "notepad": "TextEdit", "calculator": "Calculator", "explorer": "Finder",
            "settings": "System Settings", "taskmgr": "Activity Monitor", "spotify": "Spotify", "steam": "Steam",
            "vlc": "VLC", "word": "Microsoft Word", "excel": "Microsoft Excel", "powerpoint": "Microsoft PowerPoint",
            "outlook": "Microsoft Outlook", "whatsapp": "WhatsApp", "telegram": "Telegram", "discord": "Discord",
            "slack": "Slack", "teams": "Microsoft Teams", "zoom": "zoom.us", "safari": "Safari", "music": "Music",
            "notes": "Notes", "mail": "Mail", "messages": "Messages", "photos": "Photos", "obs": "OBS"}
LINUX_APPS = {"chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
              "firefox": ["firefox", "firefox-esr"], "brave": ["brave-browser", "brave"], "vscode": ["code"],
              "notepad": ["gnome-text-editor", "gedit", "kate", "mousepad", "xed", "pluma", "featherpad"],
              "calculator": ["gnome-calculator", "kcalc", "galculator", "qalculate-gtk"],
              "explorer": ["nautilus", "dolphin", "thunar", "nemo", "pcmanfm"],
              "settings": ["gnome-control-center", "systemsettings", "xfce4-settings-manager"],
              "taskmgr": ["gnome-system-monitor", "plasma-systemmonitor", "ksysguard"], "spotify": ["spotify"],
              "steam": ["steam"], "vlc": ["vlc"], "discord": ["discord"], "telegram": ["telegram-desktop", "telegram"],
              "slack": ["slack"], "obs": ["obs"], "music": ["rhythmbox", "elisa", "lollypop"]}


def _norm_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def name_score(query: str, candidate: str) -> float:
    q, c = _norm_name(query), _norm_name(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    if c.startswith(q + " ") or c.startswith(q):
        return 0.92 if len(q) >= 3 else 0.0
    if set(q.split()) <= set(c.split()):
        return 0.88
    return difflib.SequenceMatcher(None, q, c).ratio() * 0.9


def parse_desktop_exec(exec_line: str) -> list[str]:
    cleaned = re.sub(r"%[fFuUdDnNickvm]", "", exec_line).replace("%%", "%")
    return [part for part in shlex.split(cleaned) if part]


class AppResolver:
    """App name -> how to start it on this OS. Never a shell: argv lists, ShellExecute or ``open -a``."""

    def __init__(self, os_name: str, *, which: Callable[[str], str | None] = shutil.which,
                 exists: Callable[[str], bool] = os.path.isfile, env: dict[str, str] | None = None,
                 shortcuts: Callable[[], list[tuple[str, str]]] | None = None,
                 desktop_entries: Callable[[], list[dict[str, str]]] | None = None,
                 mac_apps: Callable[[], list[tuple[str, str]]] | None = None,
                 app_paths: Callable[[str], str | None] | None = None) -> None:
        self.os = os_name
        self.which = which
        self.exists = exists
        self.env = dict(os.environ if env is None else env)
        self._shortcuts = shortcuts or self._scan_shortcuts
        self._desktop = desktop_entries or self._scan_desktop
        self._mac_apps = mac_apps or self._scan_mac_apps
        self._app_paths = app_paths or self._registry_app_path

    def _expand(self, path: str) -> str:
        return re.sub(r"%([^%]+)%", lambda m: self.env.get(m.group(1), m.group(0)), path)

    def resolve(self, name: str) -> LaunchPlan | None:
        key = " ".join(name.lower().split())
        key = ALIASES.get(key, key)
        return {"windows": self._windows, "macos": self._mac, "linux": self._linux}[self.os](name, key)

    # ---------------------------------------------------------------- windows
    def _windows(self, name: str, key: str) -> LaunchPlan | None:
        spec = WINDOWS_APPS.get(key, {})
        for path in spec.get("paths", []):
            full = self._expand(path)
            if "%" not in full and self.exists(full):
                return LaunchPlan("argv", [full], os.path.basename(full))
        exe = spec.get("exe")
        if exe:
            found = self.which(exe) or self._app_paths(exe)
            if found:
                return LaunchPlan("argv", [found], exe)
        best = self._best_shortcut(spec.get("shortcut") or key) or self._best_shortcut(name)
        if best:
            return LaunchPlan("startfile", best[1], best[0])
        if spec.get("uri"):
            return LaunchPlan("startfile", spec["uri"], spec["uri"])
        simple = re.sub(r"[^\w.+-]", "", key)
        if simple:
            exe_name = simple if simple.endswith(".exe") else simple + ".exe"
            found = self.which(exe_name) or self._app_paths(exe_name)
            if found:
                return LaunchPlan("argv", [found], exe_name)
        return None

    def _best_shortcut(self, query: str) -> tuple[str, str] | None:
        best: tuple[float, str, str] = (0.0, "", "")
        for label, path in self._shortcuts():
            if "uninstall" in label.lower():
                continue
            score = name_score(query, label)
            if score > best[0]:
                best = (score, label, path)
        return (best[1], best[2]) if best[0] >= 0.8 else None

    def _scan_shortcuts(self) -> list[tuple[str, str]]:
        roots = [self._expand(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
                 self._expand(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs")]
        found: list[tuple[str, str]] = []
        for root in roots:
            if "%" in root or not os.path.isdir(root):
                continue
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    if fn.lower().endswith((".lnk", ".url", ".appref-ms")):
                        found.append((os.path.splitext(fn)[0], os.path.join(dirpath, fn)))
                if len(found) > 4000:
                    return found
        return found

    @staticmethod
    def _registry_app_path(exe: str) -> str | None:
        if os.name != "nt":
            return None
        try:
            import winreg
        except ImportError:
            return None
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe) as k:
                    value, _ = winreg.QueryValueEx(k, None)
                    path = os.path.expandvars(str(value).strip().strip('"'))
                    if os.path.isfile(path):
                        return path
            except OSError:
                continue
        return None

    # ---------------------------------------------------------------- macOS
    def _mac(self, name: str, key: str) -> LaunchPlan | None:
        wanted = MAC_APPS.get(key, name.strip())
        best: tuple[float, str, str] = (0.0, "", "")
        for label, path in self._mac_apps():
            score = max(name_score(wanted, label), name_score(name, label))
            if score > best[0]:
                best = (score, label, path)
        if best[0] >= 0.8:
            return LaunchPlan("argv", ["open", best[2]], best[1])
        if APP_NAME_RE.match(wanted):
            return LaunchPlan("argv", ["open", "-a", wanted], wanted)
        return None

    @staticmethod
    def _scan_mac_apps() -> list[tuple[str, str]]:
        roots = ["/Applications", "/Applications/Utilities", "/System/Applications",
                 "/System/Applications/Utilities", str(Path.home() / "Applications")]
        found = []
        for root in roots:
            with contextlib.suppress(OSError):
                for fn in os.listdir(root):
                    if fn.endswith(".app"):
                        found.append((fn[:-4], os.path.join(root, fn)))
        return found

    # ---------------------------------------------------------------- linux
    def _linux(self, name: str, key: str) -> LaunchPlan | None:
        candidates = LINUX_APPS.get(key, [])
        entries = self._desktop()
        best: tuple[float, dict[str, str] | None] = (0.0, None)
        for entry in entries:
            if entry.get("hidden") == "true" or "uninstall" in entry.get("name", "").lower():
                continue
            score = max(name_score(name, entry.get("name", "")), name_score(key, entry.get("name", "")),
                        1.0 if entry.get("id") in candidates else 0.0)
            if score > best[0]:
                best = (score, entry)
        if best[1] is not None and best[0] >= 0.8:
            entry = best[1]
            if self.which("gtk-launch"):
                return LaunchPlan("argv", ["gtk-launch", entry["id"]], entry.get("name", entry["id"]))
            argv = parse_desktop_exec(entry.get("exec", ""))
            if argv:
                return LaunchPlan("argv", argv, entry.get("name", argv[0]))
        for binary in [*candidates, re.sub(r"[^\w.+-]", "", key)]:
            found = self.which(binary) if binary else None
            if found:
                return LaunchPlan("argv", [found], binary)
        return None

    @staticmethod
    def _scan_desktop() -> list[dict[str, str]]:
        roots = ["/usr/share/applications", "/usr/local/share/applications", str(Path.home() /
                 ".local/share/applications"), "/var/lib/flatpak/exports/share/applications",
                 "/var/lib/snapd/desktop/applications"]
        entries = []
        for root in roots:
            with contextlib.suppress(OSError):
                for fn in os.listdir(root):
                    if not fn.endswith(".desktop"):
                        continue
                    entry = {"id": fn[:-8]}
                    with contextlib.suppress(OSError, UnicodeDecodeError):
                        section = ""
                        with open(os.path.join(root, fn), encoding="utf-8") as fh:
                            for line in fh.read(65536).splitlines():
                                if line.startswith("["):
                                    section = line.strip()
                                elif section == "[Desktop Entry]" and "=" in line:
                                    k, v = line.split("=", 1)
                                    if k in ("Name", "Exec", "NoDisplay", "Hidden", "Type"):
                                        entry[k.lower()] = v.strip()
                    if entry.get("type", "Application") == "Application" and entry.get("exec"):
                        entries.append(entry)
        return entries


# =============================================================================== power / notify / logs (per OS)
#: Files open_document may open: passive documents, never programs, scripts, shortcuts, web pages or macro files.
DOCUMENT_TYPES = frozenset({".docx", ".doc", ".odt", ".rtf", ".txt", ".md", ".pdf", ".xlsx", ".xls", ".ods", ".csv",
                            ".pptx", ".ppt", ".odp", ".epub", ".png", ".jpg", ".jpeg", ".gif", ".webp"})
#: Named in a request these are refused with the reason (everything outside DOCUMENT_TYPES is never opened anyway).
UNSAFE_DOCUMENT_TYPES = frozenset({".exe", ".com", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".wsf", ".msi",
                                   ".scr", ".lnk", ".url", ".hta", ".reg", ".jar", ".py", ".sh", ".docm", ".xlsm",
                                   ".pptm", ".dotm", ".iso", ".dll"})
DOCUMENT_SCAN = {"depth": 5, "files": 40_000, "seconds": 6.0}
_SKIP_FOLDERS = frozenset({"node_modules", "__pycache__", "appdata", "library", "venv", ".venv", "$recycle.bin"})


def document_roots(os_name: str, extra: list[str] | None = None) -> list[tuple[str, str]]:
    """(label, folder) of the folders open_document looks in: the real Documents / Desktop / Downloads folders
    (Windows: where the user moved them, e.g. into OneDrive) and the folders the device's owner added."""
    home = Path.home()
    found: list[tuple[str, str]] = []
    if os_name == "windows" and os.name == "nt":
        with contextlib.suppress(Exception):
            import winreg

            key_name = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_name) as key:
                for label, value in (("Documents", "Personal"), ("Desktop", "Desktop"),
                                     ("Downloads", "{374DE290-123F-4565-9164-39C4925E467B}")):
                    with contextlib.suppress(OSError):
                        found.append((label, os.path.expandvars(str(winreg.QueryValueEx(key, value)[0]))))
    for label in ("Documents", "Desktop", "Downloads"):
        found.append((label, str(home / label)))
    for folder in extra or []:
        found.append((os.path.basename(folder.rstrip("\\/")) or folder, os.path.expanduser(folder)))
    out: list[tuple[str, str]] = []
    for label, folder in found:
        real = os.path.realpath(folder)
        if os.path.isdir(real) and all(os.path.normcase(real) != os.path.normcase(r) for _, r in out):
            out.append((label, real))
    return out


def find_documents(name: str, roots: list[tuple[str, str]], limits: dict[str, Any] | None = None) -> list[dict]:
    """Documents whose name fits ``name`` (with or without its extension), best match first, then the newest.
    Read-only, never outside ``roots`` (links that lead out are skipped)."""
    limits = {**DOCUMENT_SCAN, **(limits or {})}
    stem, kind = os.path.splitext(name)
    if kind.lower() not in DOCUMENT_TYPES:
        stem, kind = name, ""
    end, seen = time.monotonic() + float(limits["seconds"]), 0
    hits: list[tuple[float, float, dict]] = []
    for label, root in roots:
        base = root.rstrip("\\/").count(os.sep)
        for folder, dirs, files in os.walk(root, followlinks=False):
            if folder.rstrip("\\/").count(os.sep) - base >= int(limits["depth"]):
                dirs[:] = []
            dirs[:] = [d for d in dirs if d.lower() not in _SKIP_FOLDERS and not d.startswith(".")]
            for file in files:
                seen += 1
                file_stem, file_kind = os.path.splitext(file)
                if file_kind.lower() not in DOCUMENT_TYPES or file.startswith(("~$", ".")) or \
                        (kind and file_kind.lower() != kind.lower()):
                    continue
                score = name_score(stem, file_stem)
                if score < 0.8:
                    continue
                path = os.path.join(folder, file)
                real = os.path.realpath(path)
                if not os.path.normcase(real).startswith(os.path.normcase(os.path.join(root, ""))):
                    continue
                with contextlib.suppress(OSError):
                    inside_root = os.path.relpath(folder, root).replace("\\", "/")
                    hits.append((round(score, 2), os.path.getmtime(real), {
                        "name": file, "path": real, "folder": label if inside_root == "." else
                        f"{label}/{inside_root}"}))
            if seen >= int(limits["files"]) or time.monotonic() >= end:
                break
    hits.sort(key=lambda h: (-h[0], -h[1]))
    return [h[2] for h in hits]


def power_plan(os_name: str, action: str, delay_s: int = 30) -> list[list[str]]:
    """The fixed commands for a power action (tests check these without running them)."""
    delay = str(max(0, int(delay_s)))
    note = "Elvin Ace: requested from the app. Run 'shutdown /a' to cancel."
    plans = {
        "windows": {"shutdown": [["shutdown", "/s", "/t", delay, "/c", note]],
                    "restart": [["shutdown", "/r", "/t", delay, "/c", note]],
                    "sleep": [["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]],
                    "lock": [["rundll32.exe", "user32.dll,LockWorkStation"]]},
        "macos": {"shutdown": [["osascript", "-e", 'tell application "System Events" to shut down']],
                  "restart": [["osascript", "-e", 'tell application "System Events" to restart']],
                  "sleep": [["pmset", "sleepnow"]],
                  "lock": [["pmset", "displaysleepnow"]]},
        "linux": {"shutdown": [["systemctl", "poweroff"]], "restart": [["systemctl", "reboot"]],
                  "sleep": [["systemctl", "suspend"]], "lock": [["loginctl", "lock-session"]]},
    }
    try:
        return plans[os_name][action]
    except KeyError as exc:
        raise Refused(f"unknown power action {action!r}") from exc


WINDOWS_TOAST = r"""
$ErrorActionPreference = 'Stop'
$t = [Security.SecurityElement]::Escape($env:ELVIN_TITLE); $m = [Security.SecurityElement]::Escape($env:ELVIN_MSG)
try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
  $x = New-Object Windows.Data.Xml.Dom.XmlDocument
  $xml = "<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$m</text>"
  $xml += "</binding></visual></toast>"
  $x.LoadXml($xml)
  $app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($x))
} catch {
  Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing
  $n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information
  $n.Visible = $true; $n.ShowBalloonTip(8000, $env:ELVIN_TITLE, $env:ELVIN_MSG, 'Info'); Start-Sleep -Seconds 8
  $n.Dispose()
}
"""


def notify_plan(os_name: str, title: str, message: str) -> tuple[list[str], dict[str, str]]:
    """Title/message travel as argv items or environment variables - never inside a script."""
    if os_name == "windows":
        return (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_TOAST],
                {"ELVIN_TITLE": title, "ELVIN_MSG": message})
    if os_name == "macos":
        return (["osascript", "-e", "on run argv", "-e",
                 "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title,
                 message], {})
    return (["notify-send", "--app-name=Elvin Ace", title, message], {})


def system_log_plan(os_name: str, lines: int) -> list[str]:
    n = str(max(1, min(200, int(lines))))
    if os_name == "windows":
        return ["wevtutil", "qe", "System", f"/c:{n}", "/rd:true", "/f:text",
                "/q:*[System[(Level=1 or Level=2 or Level=3)]]"]
    if os_name == "macos":
        return ["log", "show", "--last", "10m", "--style", "compact", "--predicate", "messageType == error"]
    return ["journalctl", "-p", "warning", "-n", n, "--no-pager", "-o", "short-iso"]


# =============================================================================== network info (read-only)
NETWORK_TEXT_MAX = 16_000
NETWORK_LINE_MAX = 300
#: Lines that name a password / key / token: their value is replaced (defence in depth - ipconfig, ip and ifconfig
#: print none, but localized or future tools might).
SECRET_LINE_RE = re.compile(
    r"^(?P<key>[^:=\n]*?\b(?:password|passphrase|passwd|psk|pre-?shared|key\s+content|key\s+material|secret|token|"
    r"api[\s_-]?key|private\s+key|credentials?)\b[^:=\n]*?)(?P<sep>[\s.]*[:=]\s*)(?P<value>\S[^\n]*)$", re.I | re.M)
CONSOLE_PROGRAMS = {"cmd.exe", "powershell.exe", "pwsh.exe", "wsl.exe", "bash.exe", "python.exe", "py.exe",
                    "node.exe"}


def network_plan(os_name: str, system_root: str | None = None) -> list[list[str]]:
    """The fixed, read-only commands of ``network_info`` - nothing from the app ever reaches their argv."""
    if os_name == "windows":  # the full path: never an ipconfig.exe planted in the working folder
        root = system_root or os.environ.get("SYSTEMROOT") or r"C:\Windows"
        return [[ntpath.join(root, "System32", "ipconfig.exe"), "/all"]]
    if os_name == "macos":
        return [["/sbin/ifconfig"], ["/usr/sbin/netstat", "-rn"]]
    return [["ip", "addr"], ["ip", "route"]]


def console_encoding(os_name: str) -> str:
    """The code page Windows console tools write into a pipe (the OEM code page, e.g. cp850), else UTF-8."""
    if os_name == "windows" and os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes

            cp = int(ctypes.windll.kernel32.GetOEMCP())  # type: ignore[attr-defined]
            if cp > 0:
                return f"cp{cp}"
    return "utf-8"


def redact_secrets(text: str) -> str:
    return SECRET_LINE_RE.sub(lambda m: f"{m.group('key')}{m.group('sep')}[redacted]", text)


def cap_text(text: str, limit: int = NETWORK_TEXT_MAX, line_limit: int = NETWORK_LINE_MAX) -> str:
    lines = [ln.rstrip()[:line_limit] for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(out) <= limit:
        return out
    cut = out[:limit].rsplit("\n", 1)[0]
    return f"{cut}\n… ({out[len(cut):].count(chr(10))} more lines)"


# =============================================================================== console commands (run_console, 1.4)
#: The ONLY console programs run_console starts (Windows, from System32) and the exact arguments each takes. "forms":
#: the allowed argument lists ("<drive>" = a drive letter such as C:); "options" + "hosts": flags (with a number
#: range or None) followed by 1-2 host names / IP addresses. "admin": runs elevated - Windows shows its normal UAC
#: prompt on the device (never bypassed). "maintenance": scans or repairs the system - the app always asks first.
#: The server parses commands with this same table (app/services/devices.py loads this module).
CONSOLE_COMMANDS: dict[str, dict[str, Any]] = {
    "ipconfig": {"forms": [[], ["/all"]]},
    "systeminfo": {"forms": [[]], "timeout_s": 120},
    "getmac": {"forms": [[], ["/v"]]},
    "whoami": {"forms": [[], ["/user"], ["/groups"]]},
    "netstat": {"forms": [[], ["-ano"], ["-an"], ["-r"], ["-e"]], "timeout_s": 120},
    "ping": {"options": {"-n": (1, 20), "-4": None, "-6": None}, "hosts": (1, 1), "timeout_s": 120},
    "tracert": {"options": {"-d": None, "-h": (1, 30), "-4": None, "-6": None}, "hosts": (1, 1), "timeout_s": 300},
    "nslookup": {"options": {}, "hosts": (1, 2)},
    "sfc": {"forms": [["/scannow"], ["/verifyonly"]], "admin": True, "maintenance": True, "timeout_s": 2700},
    "chkdsk": {"forms": [["/scan"], ["<drive>", "/scan"]], "admin": True, "maintenance": True, "timeout_s": 2700},
    "dism": {"forms": [["/online", "/cleanup-image", "/checkhealth"], ["/online", "/cleanup-image", "/scanhealth"],
                       ["/online", "/cleanup-image", "/restorehealth"]],
             "admin": True, "maintenance": True, "timeout_s": 2700},
}
CONSOLE_DEFAULT_TIMEOUT_S = 60
CONSOLE_MAX_CHARS = 200
CONSOLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,252}$|^[/-][A-Za-z0-9][A-Za-z0-9\-]{0,30}$|^[A-Za-z]:$|"
                              r"^[0-9A-Fa-f:.]{2,45}$")
CONSOLE_HOST_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)"
                             r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*\.?$|"
                             r"^(?=[0-9A-Fa-f.]*:)[0-9A-Fa-f:.]{2,45}$")
#: Characters a shell would act on: a command holding any of them is refused outright (nothing is ever run by a shell
#: from free text; the elevated command line is built from the validated parts only).
CONSOLE_SHELL_CHARS = frozenset("&|<>^%!\"'`;$(){}[]*?~=,@#\\")


def parse_console(command: str | list[str]) -> dict[str, Any]:
    """``"sfc /scannow"`` (or ``["sfc", "/scannow"]``) -> ``{"program", "args", "label", "admin", "maintenance",
    "timeout_s"}`` when the command is on :data:`CONSOLE_COMMANDS` exactly; raises ``ValueError(reason)`` otherwise
    (unknown program, a path, extra or unknown arguments, shell characters, control characters)."""
    if isinstance(command, str):
        if len(command) > CONSOLE_MAX_CHARS:
            raise ValueError("the command is too long")
        tokens = command.split()
    elif isinstance(command, list) and all(isinstance(t, str) for t in command):
        tokens = [t for t in command if t != ""]
        if any(len(t) > 64 or t != t.strip() or not t for t in tokens) or len(" ".join(tokens)) > CONSOLE_MAX_CHARS:
            raise ValueError("invalid command parts")
    else:
        raise ValueError("invalid command")
    if not tokens:
        raise ValueError("empty command")
    text = " ".join(tokens)
    if control_chars(text) or any(ch in CONSOLE_SHELL_CHARS for ch in text):
        raise ValueError("shell characters (& | < > ^ % ! quotes ...) are not allowed - one allow-listed command only")
    program = tokens[0].lower()
    program = program[:-4] if program.endswith(".exe") else program
    spec = CONSOLE_COMMANDS.get(program)
    if spec is None or "/" in program or ":" in program:
        raise ValueError(f"“{tokens[0][:40]}” is not an allow-listed console command (allowed: "
                         f"{', '.join(sorted(CONSOLE_COMMANDS))})")
    args = tokens[1:]
    if len(args) > 6 or not all(CONSOLE_TOKEN_RE.match(a) for a in args):
        raise ValueError(f"invalid arguments for {program}")
    if "forms" in spec:
        lowered = [a.lower() for a in args]
        for form in spec["forms"]:
            if len(form) != len(lowered):
                continue
            pairs = list(zip(form, lowered))  # noqa: B905 - py3.9 (equal lengths checked above)
            if all(want == got or (want == "<drive>" and re.fullmatch(r"[a-z]:", got)) for want, got in pairs):
                args = [got.upper() if want == "<drive>" else got for want, got in pairs]
                break
        else:
            shown = " | ".join(" ".join([program, *f]).replace("<drive>", "C:") for f in spec["forms"])
            raise ValueError(f"{program} only runs as: {shown}")
    else:
        options, (low, high) = spec["options"], spec["hosts"]
        out: list[str] = []
        i = 0
        while i < len(args) and args[i][:1] in "-/" and not CONSOLE_HOST_RE.match(args[i]):
            flag = "-" + args[i][1:].lower()
            if flag not in options:
                raise ValueError(f"{program} does not allow the option {args[i][:20]}")
            limits = options[flag]
            out.append(flag)
            if limits is not None:
                if i + 1 >= len(args) or not args[i + 1].isdigit() or not limits[0] <= int(args[i + 1]) <= limits[1]:
                    raise ValueError(f"{program} {flag} takes a number from {limits[0]} to {limits[1]}")
                out.append(str(int(args[i + 1])))
                i += 1
            i += 1
        hosts = args[i:]
        if not low <= len(hosts) <= high or not all(CONSOLE_HOST_RE.match(h) for h in hosts):
            raise ValueError(f"{program} needs {'a host name or IP address' if high == 1 else '1-2 host names'}")
        flags = [f for f in out if f.startswith("-")]
        if len(set(flags)) != len(flags):
            raise ValueError(f"repeated options for {program}")
        args = [*out, *(h.lower() for h in hosts)]
    return {"program": program, "args": args, "label": " ".join([program, *args]),
            "admin": bool(spec.get("admin")), "maintenance": bool(spec.get("maintenance")),
            "timeout_s": int(spec.get("timeout_s") or CONSOLE_DEFAULT_TIMEOUT_S)}


def system32(system_root: str | None = None) -> str:
    """System32 of the running Windows (Sysnative from a 32-bit Python: sfc / DISM do not work from SysWOW64)."""
    root = system_root or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    native = os.environ.get("PROCESSOR_ARCHITEW6432") and platform.architecture()[0] == "32bit"
    return ntpath.join(root, "Sysnative" if native else "System32")


def console_argv(parsed: dict[str, Any], system_root: str | None = None) -> list[str]:
    """The argv of a non-elevated run: the full System32 path (never a planted exe in the working folder), no shell."""
    return [ntpath.join(system32(system_root), f"{parsed['program']}.exe"), *parsed["args"]]


#: The fixed PowerShell script of an elevated run: Windows' normal UAC prompt (Start-Process -Verb RunAs), waits for
#: the program and returns its exit code. The program and its command line come from environment variables that
#: are built only from the validated parts (:func:`elevated_plan`) - nothing from the app is ever parsed as code.
ELEVATE_SCRIPT = ("$ErrorActionPreference = 'Stop'; $p = Start-Process -FilePath $env:ELVIN_RUN_FILE "
                  "-ArgumentList $env:ELVIN_RUN_ARGS -Verb RunAs -Wait -PassThru -WindowStyle Hidden; "
                  "exit $p.ExitCode")
UNSAFE_PATH_CHARS = frozenset("\"%^&|<>!\r\n\x00")


def elevated_plan(parsed: dict[str, Any], out_file: str, system_root: str | None = None,
                  ) -> tuple[list[str], dict[str, str]]:
    """``(argv, env)`` of an elevated run: PowerShell starts ``cmd /d /s /c ""<exe>" <args> > "<out_file>" 2>&1"``
    with ``-Verb RunAs`` (the user approves the UAC prompt on the device). Only the allow-listed program, its
    validated arguments and the agent's own temp file reach the command line."""
    again = parse_console([parsed["program"], *parsed["args"]])  # never trust the caller's dict
    if any(ch in UNSAFE_PATH_CHARS for ch in out_file) or not ntpath.isabs(out_file):
        raise ActionError("the temp folder's path cannot be passed safely to an elevated command")
    folder = system32(system_root)
    exe = ntpath.join(folder, f"{again['program']}.exe")
    line = " ".join([f'"{exe}"', *again["args"], ">", f'"{out_file}"', "2>&1"])
    env = {"ELVIN_RUN_FILE": ntpath.join(folder, "cmd.exe"), "ELVIN_RUN_ARGS": f'/d /s /c "{line}"'}
    shell = ntpath.join(folder, "WindowsPowerShell", "v1.0", "powershell.exe")
    return [shell, "-NoProfile", "-NonInteractive", "-Command", ELEVATE_SCRIPT], env


def decode_console(data: bytes, encoding: str = "utf-8") -> str:
    """Console output -> text: UTF-16 (sfc writes UTF-16LE, with or without a BOM), else the console code page."""
    if data.startswith(b"\xff\xfe"):
        text = data[2:].decode("utf-16-le", errors="replace")
    elif data.startswith(b"\xfe\xff"):
        text = data[2:].decode("utf-16-be", errors="replace")
    elif len(data) >= 4 and data[1::2].count(0) >= 0.6 * len(data[1::2]) and data[0::2].count(0) < 0.2 * len(
            data[0::2]):
        text = data[: len(data) - len(data) % 2].decode("utf-16-le", errors="replace")
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode(encoding or "utf-8", errors="replace")
    return text.replace("\x00", "").replace("\r\r\n", "\n")


def _adapter(name: str, kind: str = "") -> dict[str, Any]:
    return {"name": name[:80], "type": kind[:40], "status": "", "mac": "", "ipv4": [], "ipv6": [], "gateway": [],
            "dns": [], "dhcp": None, "description": ""}


def _prefix(mask: str) -> int | None:
    try:
        if mask.lower().startswith("0x"):
            return bin(int(mask, 16)).count("1")
        return ipaddress.ip_network(f"0.0.0.0/{mask}").prefixlen
    except ValueError:
        return None


_IPCONFIG_KV = re.compile(r"^\s+(?P<key>[^:]+?)(?:\s*\.)*\s*:\s?(?P<value>.*)$")
_IP_STATE = re.compile(r"\((?:preferred|deprecated|tentative|duplicate|bevorzugt|préféré|preferido)\)\s*$", re.I)


def parse_ipconfig(text: str) -> tuple[str, list[dict[str, Any]]]:
    """``ipconfig /all`` (English labels; other languages keep the raw text only) -> (host name, adapters)."""
    hostname, adapters = "", []
    current: dict[str, Any] | None = None
    last = ""
    for raw in text.splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0:
            m = re.match(r"^(.*?)\s+adapter\s+(.+?):?\s*$", raw.strip(), re.I)
            current = _adapter(m.group(2), m.group(1)) if m else None
            if current is not None:
                adapters.append(current)
            last = ""
            continue
        kv = _IPCONFIG_KV.match(raw) if indent < 10 else None
        if kv:
            last = kv.group("key").strip(" .").lower()
            value = kv.group("value").strip()
        elif last:  # a continuation line: the second DNS server, the IPv4 gateway after the IPv6 one ...
            value = raw.strip()
        else:
            continue
        value = _IP_STATE.sub("", value).strip()
        if current is None:
            if last == "host name" and value:
                hostname = value[:120]
            continue
        if not value:
            continue
        if last == "description":
            current["description"] = value[:120]
        elif last == "physical address":
            current["mac"] = value[:40]
        elif last == "media state":
            current["status"] = "disconnected" if "disconnected" in value.lower() else value[:40]
        elif last == "dhcp enabled":
            current["dhcp"] = value.lower().startswith("y")
        elif last in ("ipv4 address", "autoconfiguration ipv4 address"):
            current["ipv4"].append(value)
        elif last == "subnet mask" and current["ipv4"]:
            bits = _prefix(value)
            if bits is not None and "/" not in current["ipv4"][-1]:
                current["ipv4"][-1] = f"{current['ipv4'][-1]}/{bits}"
        elif last in ("ipv6 address", "temporary ipv6 address", "link-local ipv6 address"):
            current["ipv6"].append(value)
        elif last == "default gateway":
            current["gateway"].append(value)
        elif last == "dns servers":
            current["dns"].append(value)
    for a in adapters:
        if not a["status"]:
            a["status"] = "connected" if (a["ipv4"] or a["ipv6"]) else "no address"
    return hostname, adapters


def parse_ip_addr(addr: str, route: str = "") -> list[dict[str, Any]]:
    """Linux ``ip addr`` + ``ip route`` -> adapters."""
    adapters: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in addr.splitlines():
        m = re.match(r"^\d+:\s+([^:@\s]+)(?:@\S+)?:\s+<([^>]*)>", line)
        if m:
            current = adapters.setdefault(m.group(1), _adapter(m.group(1)))
            state = re.search(r"\bstate\s+(\S+)", line)
            up = "UP" in m.group(2).split(",")
            current["status"] = (state.group(1) if state and state.group(1) != "UNKNOWN" else
                                 "UP" if up else "DOWN").lower()
            continue
        parts = line.split()
        if current is None or len(parts) < 2:
            continue
        if parts[0].startswith("link/") and parts[0] != "link/loopback":
            current["mac"] = parts[1][:40]
        elif parts[0] == "inet":
            current["ipv4"].append(parts[1])
        elif parts[0] == "inet6":
            current["ipv6"].append(parts[1])
    for line in route.splitlines():
        m = re.match(r"^default\s+via\s+(\S+)\s+dev\s+(\S+)", line.strip())
        if m and m.group(2) in adapters:
            adapters[m.group(2)]["gateway"].append(m.group(1))
    return list(adapters.values())


def parse_ifconfig(text: str, routes: str = "") -> list[dict[str, Any]]:
    """macOS ``ifconfig`` + ``netstat -rn`` -> adapters."""
    adapters: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        m = re.match(r"^([\w.-]+):\s+flags=\d+<([^>]*)>", line)
        if m:
            current = adapters.setdefault(m.group(1), _adapter(m.group(1)))
            current["status"] = "up" if "UP" in m.group(2).split(",") else "down"
            continue
        parts = line.split()
        if current is None or not parts:
            continue
        if parts[0] == "ether" and len(parts) > 1:
            current["mac"] = parts[1][:40]
        elif parts[0] == "inet" and len(parts) > 1:
            bits = _prefix(parts[parts.index("netmask") + 1]) if "netmask" in parts[:-1] else None
            current["ipv4"].append(parts[1] + (f"/{bits}" if bits is not None else ""))
        elif parts[0] == "inet6" and len(parts) > 1:
            current["ipv6"].append(parts[1].split("%", 1)[0] + (f"/{parts[parts.index('prefixlen') + 1]}"
                                                                if "prefixlen" in parts[:-1] else ""))
        elif parts[0] == "status:" and len(parts) > 1:
            current["status"] = parts[1]
    for line in routes.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "default" and parts[-1] in adapters and "." in parts[1]:
            adapters[parts[-1]]["gateway"].append(parts[1])
    return list(adapters.values())


def read_resolv_conf(path: str = "/etc/resolv.conf") -> list[str]:
    """DNS servers on Linux / macOS (a plain file read, no command)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [ln.split()[1] for ln in fh.read(65536).splitlines() if ln.startswith("nameserver") and
                    len(ln.split()) > 1][:6]
    except OSError:
        return []


def _loopback_adapter(a: dict[str, Any]) -> bool:
    return a["name"].lower() in ("lo", "lo0") or "loopback" in (a["name"] + a["description"]).lower()


_VIRTUAL_ADAPTER = re.compile(r"vethernet|virtual|vmware|vbox|hyper-v|wsl|docker|tailscale|zerotier|bluetooth|"
                              r"^(?:veth|virbr|br-|tun|tap|utun|awdl|llw|bridge|anpi)", re.I)


def _global_v6(a: dict[str, Any]) -> list[str]:
    return [v for v in a["ipv6"] if not v.lower().startswith("fe80")]


def network_digest(hostname: str, adapters: list[dict[str, Any]], dns: list[str] | None = None) -> str:
    """One line for the chat: the connected adapters - the ones with a gateway first, virtual switches last - with
    IPv4, gateway, DNS and MAC (an adapter with only a link-local IPv6 address counts as not connected)."""
    live = [a for a in adapters if (a["ipv4"] or _global_v6(a)) and not _loopback_adapter(a)
            and a["status"] not in ("down", "disconnected", "inactive")]
    live.sort(key=lambda a: (not a["gateway"], bool(_VIRTUAL_ADAPTER.search(f"{a['name']} {a['description']}")),
                             not a["ipv4"]))
    parts = []
    for a in live[:3]:
        bits = []
        if a["ipv4"]:
            bits.append("IPv4 " + ", ".join(a["ipv4"][:2]))
        else:
            bits.append("IPv6 " + _global_v6(a)[0])
        gateways = [g for g in a["gateway"] if "." in g] or a["gateway"]
        if gateways:
            bits.append("gateway " + ", ".join(gateways[:2]))
        servers = a["dns"] or list(dns or [])
        if servers:
            bits.append("DNS " + ", ".join(servers[:3]))
        if a["mac"]:
            bits.append("MAC " + a["mac"])
        parts.append(f"{a['name']}: " + ", ".join(bits))
    others = len([a for a in adapters if not _loopback_adapter(a)]) - len(parts)
    text = "; ".join(parts) if parts else "no connected network adapter"
    if others > 0:
        text += f" (+{others} other adapter(s): disconnected or without an address)"
    return (f"{hostname} - " if hostname else "") + text


# =============================================================================== screen, input, OCR, foreground
class Screen:
    """Screenshots with mss (physical pixels) -> PIL image + the monitor rectangle."""

    @staticmethod
    def available() -> bool:
        import importlib.util

        return bool(importlib.util.find_spec("mss") and importlib.util.find_spec("PIL"))

    def grab(self, monitor: int = 1) -> tuple[Any, dict[str, int]]:
        import mss
        from PIL import Image

        with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
            monitors = sct.monitors
            index = monitor if 0 <= monitor < len(monitors) else 1 if len(monitors) > 1 else 0
            mon = dict(monitors[index])
            shot = sct.grab(mon)
            image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return image, {k: int(mon[k]) for k in ("left", "top", "width", "height")}

    def grab_rect(self, rect: dict[str, int]) -> Any:
        """Exactly ``rect`` (screen coordinates, any monitor) - e.g. one window or a region of it."""
        import mss
        from PIL import Image

        with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
            shot = sct.grab({k: int(rect[k]) for k in ("left", "top", "width", "height")})
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


class Gui:
    """Mouse/keyboard through pyautogui (fail-safe on: move the mouse into a corner to abort)."""

    def __init__(self, os_name: str) -> None:
        self.os = os_name
        self._mod: Any = None

    @property
    def pg(self) -> Any:
        if self._mod is None:
            import pyautogui

            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.05
            self._mod = pyautogui
        return self._mod

    def available(self) -> bool:
        import importlib.util

        if self.os == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        return bool(importlib.util.find_spec("pyautogui"))

    def size(self) -> tuple[int, int]:
        w, h = self.pg.size()
        return int(w), int(h)

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        self.pg.click(x=x, y=y, clicks=clicks, interval=0.08, button=button)

    def move(self, x: int, y: int, duration: float = 0.25) -> None:
        """Glide the real mouse cursor to a point (the user sees where it is going before a click)."""
        self.pg.moveTo(x=x, y=y, duration=duration)

    def write(self, text: str, interval: float = 0.01) -> None:
        self.pg.write(text, interval=interval)

    def press(self, key: str) -> None:
        self.pg.press(key)

    def hotkey(self, keys: list[str]) -> None:
        self.pg.hotkey(*keys)

    def paste(self, text: str) -> None:
        set_clipboard(text, self.os)
        time.sleep(0.05)
        self.pg.hotkey("command" if self.os == "macos" else "ctrl", "v")


def set_clipboard(text: str, os_name: str) -> None:
    if os_name == "windows":
        _win_clipboard(text)
        return
    if os_name == "macos":
        subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=10)  # noqa: S607
        return
    for argv in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(argv[0]):
            subprocess.run(argv, input=text, text=True, check=True, timeout=10)  # noqa: S603
            return
    raise ActionError("no clipboard tool for non-ASCII typing (install xclip, xsel or wl-clipboard)")


def _win_clipboard(text: str) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise ActionError("the clipboard is busy")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))
        pointer = kernel32.GlobalLock(handle)
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            raise ActionError("could not set the clipboard")
    finally:
        user32.CloseClipboard()


#: OCR in pieces: RapidOCR's small detection model misses small, low-contrast UI text (a grey "Ask Claude..."
#: placeholder) when its input is wide - a 2552x92 strip of VS Code or a 1720x678 corner gave no text at all, the same
#: picture cut into pieces of at most OCR_TILE pixels (overlapping) gave every line.
OCR_TILE = 960
OCR_OVERLAP = 96  # pixels shared by neighbouring pieces (a line cut at a border is whole in one of them)
OCR_MAX_ASPECT = 4.0  # thinner pieces are padded with their edge colour first (a 960x92 strip -> 960x240)
OCR_SMALL = (1400, 500)  # crops narrower or lower than this also get a 2x pass (small UI text), then 1.5x if needed
OCR_MAX_PIXELS = 12_000_000  # no upscaled pass above this size
#: Detection that keeps faint text: lower thresholds, wider boxes, no forced resize of the (small) pieces.
OCR_PARAMS_V3 = {"Det.limit_type": "max", "Det.limit_side_len": 2048, "Det.box_thresh": 0.4, "Det.thresh": 0.25,
                 "Det.unclip_ratio": 1.8, "Global.text_score": 0.4}
OCR_PARAMS_V1 = {"det_limit_type": "max", "det_limit_side_len": 2048, "det_box_thresh": 0.4, "det_thresh": 0.25,
                 "det_unclip_ratio": 1.8, "text_score": 0.4}


def ocr_spans(total: int, tile: int = OCR_TILE, overlap: int = OCR_OVERLAP) -> list[tuple[int, int]]:
    """[start, end) pieces of at most ``tile`` pixels covering ``total``, evenly spread, neighbours sharing about
    ``overlap`` pixels (few lines are read twice)."""
    if total <= tile:
        return [(0, max(0, total))]
    count = -(-(total - overlap) // (tile - overlap))
    size = min(tile, -(-(total + (count - 1) * overlap) // count))
    starts = [round(i * (total - size) / (count - 1)) for i in range(count)]
    return [(start, start + size) for start in starts]


def ocr_tiles(width: int, height: int, tile: int = OCR_TILE) -> list[tuple[int, int, int, int]]:
    """Boxes (x0, y0, x1, y1) of the pieces a width x height picture is read in."""
    return [(x0, y0, x1, y1) for y0, y1 in ocr_spans(height, tile) for x0, x1 in ocr_spans(width, tile)]


def pad_thin(image: Any, max_aspect: float = OCR_MAX_ASPECT) -> tuple[Any, int, int]:
    """A very wide (or tall) piece padded with its edge colour to at most ``max_aspect``:1 -> (picture, dx, dy), the
    offset of the original inside it."""
    from PIL import Image

    w, h = image.size
    if w > h * max_aspect:
        size, dx, dy = (w, int(-(-w // max_aspect))), 0, 0
        dy = (size[1] - h) // 2
    elif h > w * max_aspect:
        size, dx, dy = (int(-(-h // max_aspect)), h), 0, 0
        dx = (size[0] - w) // 2
    else:
        return image, 0, 0
    canvas = Image.new("RGB", size, image.convert("RGB").getpixel((0, 0)))
    canvas.paste(image.convert("RGB"), (dx, dy))
    return canvas, dx, dy


def _box_overlap(a: list[int], b: list[int]) -> float:
    """Intersection over the smaller box (1.0 = one lies inside the other)."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    smaller = min(max(1, (a[2] - a[0]) * (a[3] - a[1])), max(1, (b[2] - b[0]) * (b[3] - b[1])))
    return w * h / smaller


def merge_lines(base: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OCR lines of several pieces / passes: a line at the place of one already found keeps the better reading (the
    longer text unless it is clearly less certain - a piece border cuts "Queue another message" to "Queue anoth")."""
    out = [dict(line) for line in base]
    for line in extra:
        same = next((i for i, have in enumerate(out) if _box_overlap(have["box"], line["box"]) >= 0.5), None)
        if same is None:
            out.append(dict(line))
            continue
        have = out[same]
        longer = len(_norm_text(line["text"])) > len(_norm_text(have["text"]))
        if (longer and line["score"] >= have["score"] - 0.15) or (not longer and line["score"] > have["score"] + 0.1
                                                                  and len(line["text"]) >= len(have["text"])):
            out[same] = dict(line)
    out.sort(key=lambda r: (r["box"][1] // 12, r["box"][0]))
    return out


def all_found(lines: list[dict[str, Any]], targets: list[str], minimum: float = 0.7) -> bool:
    return all((find_text(lines, t)[0] or {}).get("score", 0) >= minimum for t in targets)


class Ocr:
    """RapidOCR (rapidocr 3.x or rapidocr_onnxruntime 1.x) -> [{text, score, box: [x0, y0, x1, y1]}]. One look at
    the whole picture (thin ones padded); a looked-for text that is missing is searched again in overlapping pieces
    (:data:`OCR_TILE`), and small crops are read again at 2x (and 1.5x): boxes always in the given picture's
    pixels."""

    def __init__(self) -> None:
        self._engine: Any = None
        self._v3 = False

    @staticmethod
    def available() -> bool:
        import importlib.util

        return bool(importlib.util.find_spec("rapidocr") or importlib.util.find_spec("rapidocr_onnxruntime"))

    def _load(self) -> Any:
        if self._engine is None:
            try:
                from rapidocr import RapidOCR  # type: ignore[import-not-found]

                self._v3 = True
                try:
                    self._engine = RapidOCR(params=dict(OCR_PARAMS_V3))
                except Exception as exc:  # noqa: BLE001 - another rapidocr version: its defaults
                    log.debug("rapidocr refused the tuned parameters: %s", exc)
                    self._engine = RapidOCR()
            except ImportError:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found,no-redef]

                self._v3 = False
                try:
                    self._engine = RapidOCR(**OCR_PARAMS_V1)
                except Exception as exc:  # noqa: BLE001
                    log.debug("rapidocr_onnxruntime refused the tuned parameters: %s", exc)
                    self._engine = RapidOCR()
        return self._engine

    def _run(self, image: Any) -> list[dict[str, Any]]:
        """One engine call on one picture."""
        import numpy as np

        engine = self._load()
        arr = np.array(image.convert("RGB"))[:, :, ::-1].copy()  # RGB -> BGR (what OpenCV-based engines expect)
        out: list[dict[str, Any]] = []
        if self._v3:
            res = engine(arr)
            boxes, txts, scores = getattr(res, "boxes", None), getattr(res, "txts", None), getattr(res, "scores", None)
            rows = list(zip(boxes if boxes is not None else [], txts or [], scores or []))  # noqa: B905 - py3.9
        else:
            res, _elapsed = engine(arr)
            rows = [(r[0], r[1], r[2]) for r in (res or [])]
        for box, text, score in rows:
            pts = [(float(p[0]), float(p[1])) for p in box]
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            if str(text).strip():
                out.append({"text": str(text).strip(), "score": round(float(score), 3),
                            "box": [int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))]})
        return out

    def read_pass(self, image: Any, scale: float = 1.0) -> list[dict[str, Any]]:
        """Read ``image`` resized by ``scale``, piece by piece; boxes in ``image`` pixels."""
        from PIL import Image

        work = image if scale == 1.0 else image.resize((max(1, round(image.width * scale)),
                                                        max(1, round(image.height * scale))), Image.LANCZOS)
        lines: list[dict[str, Any]] = []
        for x0, y0, x1, y1 in ocr_tiles(work.width, work.height):
            piece = work if (x0, y0, x1, y1) == (0, 0, work.width, work.height) else work.crop((x0, y0, x1, y1))
            padded, dx, dy = pad_thin(piece)
            found = []
            for line in self._run(padded):
                bx0, by0, bx1, by1 = line["box"]
                box = [int(max(0, min(image.width, (min(max(bx0 - dx, 0), x1 - x0) + x0) / scale))),
                       int(max(0, min(image.height, (min(max(by0 - dy, 0), y1 - y0) + y0) / scale))),
                       int(max(0, min(image.width, (min(max(bx1 - dx, 0), x1 - x0) + x0) / scale))),
                       int(max(0, min(image.height, (min(max(by1 - dy, 0), y1 - y0) + y0) / scale)))]
                if box[2] - box[0] >= 1 and box[3] - box[1] >= 1:  # not only in the padding
                    found.append({**line, "box": box})
            lines = merge_lines(lines, found)
        return lines

    def read_whole(self, image: Any) -> list[dict[str, Any]]:
        """One engine call on the whole picture (padded when thin) - the fast first look."""
        padded, dx, dy = pad_thin(image)
        out = []
        for line in self._run(padded):
            bx0, by0, bx1, by1 = line["box"]
            box = [max(0, min(image.width, bx0 - dx)), max(0, min(image.height, by0 - dy)),
                   max(0, min(image.width, bx1 - dx)), max(0, min(image.height, by1 - dy))]
            if box[2] - box[0] >= 1 and box[3] - box[1] >= 1:
                out.append({**line, "box": box})
        return merge_lines([], out)

    def read_targets(self, image: Any, targets: list[str] | None = None) -> list[dict[str, Any]]:
        """Read ``image``: one look at the whole picture; when a ``targets`` text is missing, again piece by piece
        (small grey text in a wide picture); small crops also at 2x (always) and 1.5x (a target still missing)."""
        targets = [t for t in targets or [] if str(t).strip()]
        lines = self.read_whole(image)
        if targets and all_found(lines, targets):
            return lines
        if targets and len(ocr_tiles(image.width, image.height)) > 1:
            lines = merge_lines(lines, self.read_pass(image, 1.0))
            if all_found(lines, targets):
                return lines
        if image.width >= OCR_SMALL[0] and image.height >= OCR_SMALL[1]:
            return lines
        for scale in (2.0, 1.5):
            if image.width * image.height * scale * scale > OCR_MAX_PIXELS:
                continue
            if scale == 1.5 and (not targets or all_found(lines, targets)):
                break
            lines = merge_lines(lines, self.read_pass(image, scale))
        return lines

    def read(self, image: Any) -> list[dict[str, Any]]:
        return self.read_targets(image, [])


def _norm_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def find_text(lines: list[dict[str, Any]], target: str, *, nth: int = 1,
              exact: bool = False) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Best OCR line for ``target`` (exact > whole words > substring > fuzzy) and the click point inside it."""
    want = _norm_text(target)
    if not want:
        return None, []
    found = []
    for line in lines:
        have = _norm_text(line.get("text", ""))
        if not have:
            continue
        score, span = 0.0, None
        target = have  # what the click really lands on (checked against the AI's click rules)
        if have == want:
            score = 1.0
        elif not exact:
            idx = have.find(want)
            if idx >= 0:
                whole = (idx == 0 or have[idx - 1] == " ") and (idx + len(want) == len(have)
                                                                 or have[idx + len(want)] == " ")
                score, span = (0.9 if whole else 0.72), (idx, idx + len(want), len(have))
                start = have.rfind(" ", 0, idx) + 1  # the whole words under the click ("sen" -> "send")
                end = have.find(" ", idx + len(want))
                target = have[start:end if end >= 0 else len(have)]
            elif have in want and len(have) >= max(3, int(len(want) * 0.6)):
                score = 0.7 * len(have) / len(want)
            else:
                ratio = difflib.SequenceMatcher(None, have, want).ratio()
                if ratio >= 0.8:
                    score = ratio * 0.85
        if score:
            x0, y0, x1, y1 = line["box"]
            cx = (x0 + x1) / 2
            if span:
                cx = x0 + (x1 - x0) * ((span[0] + span[1]) / 2) / max(1, span[2])
            found.append({"text": line["text"], "score": round(score, 3), "x": int(cx), "y": int((y0 + y1) / 2),
                          "box": line["box"], "target": target})
    found.sort(key=lambda c: (-c["score"], c["box"][1], c["box"][0]))
    if not found:
        return None, []
    pick = found[nth - 1] if 1 <= nth <= len(found) else None
    return pick, found[:5]


def to_screen(x: float, y: float, mon: dict[str, int], img_w: int, img_h: int) -> tuple[int, int]:
    """Screenshot pixel -> input coordinates (handles HiDPI: macOS points vs pixels)."""
    return (round(mon["left"] + x * mon["width"] / max(1, img_w)),
            round(mon["top"] + y * mon["height"] / max(1, img_h)))


def screen_box(box: list[int], area: dict[str, int], img_w: int, img_h: int) -> list[int]:
    """An OCR box of a picture of ``area`` -> screen coordinates."""
    x0, y0 = to_screen(box[0], box[1], area, img_w, img_h)
    x1, y1 = to_screen(box[2], box[3], area, img_w, img_h)
    return [x0, y0, x1, y1]


def crop_to(image: Any, mon: dict[str, int], area: dict[str, int]) -> tuple[Any, dict[str, int]]:
    """Cut ``area`` (screen coordinates) out of a picture of monitor ``mon`` -> (picture, the area it shows)."""
    sx, sy = image.width / max(1, mon["width"]), image.height / max(1, mon["height"])
    x0 = max(0, int((area["left"] - mon["left"]) * sx))
    y0 = max(0, int((area["top"] - mon["top"]) * sy))
    x1 = min(image.width, int((area["left"] + area["width"] - mon["left"]) * sx))
    y1 = min(image.height, int((area["top"] + area["height"] - mon["top"]) * sy))
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise ActionError("that part of the screen is not on the monitor that was captured")
    shown = {"left": mon["left"] + int(x0 / sx), "top": mon["top"] + int(y0 / sy),
             "width": max(1, int((x1 - x0) / sx)), "height": max(1, int((y1 - y0) / sy))}
    return image.crop((x0, y0, x1, y1)), shown


class Foreground:
    """Title/process of the focused window (to refuse typing into terminals / Run boxes)."""

    def __init__(self, os_name: str, runner: Runner | None = None) -> None:
        self.os = os_name
        self.runner = runner or Runner()

    def get(self) -> dict[str, str]:
        try:
            if self.os == "windows":
                return self._windows()
            if self.os == "macos":
                rc, out, _ = self.runner.run(["osascript", "-e", 'tell application "System Events" to get name of '
                                                                  "first application process whose frontmost is true"],
                                             timeout=5)
                return {"process": out.strip(), "title": out.strip()} if rc == 0 else {}
            if shutil.which("xdotool"):
                rc, pid, _ = self.runner.run(["xdotool", "getactivewindow", "getwindowpid"], timeout=5)
                rc2, title, _ = self.runner.run(["xdotool", "getactivewindow", "getwindowname"], timeout=5)
                info = {"title": title.strip() if rc2 == 0 else ""}
                if rc == 0 and pid.strip().isdigit():
                    info["process"] = _process_name(int(pid.strip()))
                return info
        except Exception as exc:  # noqa: BLE001 - unknown foreground: typing still passes the text checks
            log.debug("foreground detection failed: %s", exc)
        return {}

    @staticmethod
    def _windows() -> dict[str, Any]:
        """Title, class, process, handle and visible rectangle of the foreground window."""
        return _Win32.foreground()


def _process_name(pid: int) -> str:
    try:
        import psutil

        return psutil.Process(pid).name()
    except Exception:  # noqa: BLE001 - psutil missing or process gone
        return ""


def is_terminal(fg: dict[str, str]) -> bool:
    """A terminal, a Run / "Create new task" box or another window whose text box runs commands."""
    proc = (fg.get("process") or "").lower()
    cls = (fg.get("class") or "").lower()
    title = (fg.get("title") or "").strip().lower()
    if proc in TERMINAL_PROCESSES or proc.replace(".exe", "") in TERMINAL_PROCESSES or cls in TERMINAL_CLASSES:
        return True
    if proc in COMMAND_BOX_PROCESSES:
        return True
    return title in RUN_DIALOG_TITLES and (cls == "#32770" or proc in ("taskmgr.exe", "explorer.exe"))


def window_label(fg: dict[str, str]) -> str:
    title = (fg.get("title") or "").strip()
    if " - " in title:
        title = title.rsplit(" - ", 1)[-1]
    return (title or (fg.get("process") or "").replace(".exe", "") or "the focused window")[:60]


# =============================================================================== windows: which app, focus, regions
#: How an app's top-level windows look: process names (lower case, without .exe) and the app's own part of the
#: window title (the last " - " segment on Windows / Linux). Keys are :func:`app_key` names (aliases applied).
APP_WINDOWS: dict[str, dict[str, tuple[str, ...]]] = {
    "vscode": {"process": ("code", "code - insiders", "code-insiders", "codium", "vscodium"),
               "title": ("visual studio code", "visual studio code - insiders", "vscodium")},
    "notepad": {"process": ("notepad", "textedit", "gnome-text-editor", "gedit", "kate", "mousepad", "xed", "pluma",
                            "featherpad"), "title": ("notepad", "textedit", "text editor")},
    "chrome": {"process": ("chrome", "google chrome", "google-chrome", "chromium", "chromium-browser"),
               "title": ("google chrome", "chromium")},
    "edge": {"process": ("msedge", "microsoft edge"), "title": ("microsoft edge",)},
    "firefox": {"process": ("firefox", "firefox-esr"), "title": ("mozilla firefox", "firefox")},
    "brave": {"process": ("brave", "brave browser", "brave-browser"), "title": ("brave",)},
    "calculator": {"process": ("calculatorapp", "calc", "calculator", "gnome-calculator", "kcalc"),
                   "title": ("calculator",)},
    "paint": {"process": ("mspaint",), "title": ("paint",)},
    "explorer": {"process": ("explorer", "finder", "nautilus", "dolphin", "thunar", "nemo"),
                 "title": ("file explorer",)},
    "word": {"process": ("winword", "microsoft word"), "title": ("word",)},
    "excel": {"process": ("excel", "microsoft excel"), "title": ("excel",)},
    "powerpoint": {"process": ("powerpnt", "microsoft powerpoint"), "title": ("powerpoint",)},
    "outlook": {"process": ("outlook", "olk", "microsoft outlook"), "title": ("outlook",)},
    "spotify": {"process": ("spotify",), "title": ("spotify", "spotify premium", "spotify free")},
    "discord": {"process": ("discord",), "title": ("discord",)},
    "slack": {"process": ("slack",), "title": ("slack",)},
    "teams": {"process": ("ms-teams", "teams", "microsoft teams"), "title": ("microsoft teams",)},
    "telegram": {"process": ("telegram", "telegram-desktop"), "title": ("telegram",)},
    "whatsapp": {"process": ("whatsapp", "whatsapp.root"), "title": ("whatsapp",)},
    "zoom": {"process": ("zoom", "zoom.us"), "title": ("zoom", "zoom meeting", "zoom workplace")},
    "vlc": {"process": ("vlc",), "title": ("vlc media player",)},
    "steam": {"process": ("steam", "steamwebhelper"), "title": ("steam",)},
    "settings": {"process": ("systemsettings", "system settings", "gnome-control-center"), "title": ("settings",)},
    "taskmgr": {"process": ("taskmgr", "activity monitor", "gnome-system-monitor"), "title": ("task manager",)},
    "obs": {"process": ("obs64", "obs32", "obs"), "title": ("obs",)},
}
#: The lock screen / sign-in screen: nothing behind it can be reached (a scheduled action at night).
LOCK_PROCESSES = frozenset({"lockapp", "logonui", "loginwindow"})
#: Processes that host other apps' windows (Windows Store apps live in ApplicationFrameHost): matched by title.
WINDOW_HOSTS = frozenset({"", "applicationframehost"})
#: Named regions of a window (or of the screen): fractions [x0, y0, x1, y1] of its width / height.
REGIONS: dict[str, tuple[float, float, float, float]] = {
    "full": (0.0, 0.0, 1.0, 1.0), "top": (0.0, 0.0, 1.0, 0.5), "bottom": (0.0, 0.5, 1.0, 1.0),
    "left": (0.0, 0.0, 0.5, 1.0), "right": (0.5, 0.0, 1.0, 1.0), "top-left": (0.0, 0.0, 0.5, 0.5),
    "top-right": (0.5, 0.0, 1.0, 0.5), "bottom-left": (0.0, 0.5, 0.5, 1.0), "bottom-right": (0.5, 0.5, 1.0, 1.0),
    "center": (0.25, 0.25, 0.75, 0.75)}
_DASH_SPLIT = re.compile(r"\s+[-–—]\s+")
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"), None)


class WindowMismatch(Refused):
    """``expect_window`` named another app than the one that has the focus: nothing was done."""

    def __init__(self, message: str, expected: str, focused: dict[str, Any]) -> None:
        super().__init__(message)
        self.expected = expected
        self.focused = focused


def process_key(name: Any) -> str:
    return re.sub(r"\.(?:exe|app)$", "", " ".join(str(name or "").translate(_ZERO_WIDTH).lower().split()))


def title_app_part(title: Any) -> str:
    """The app's own part of a window title: "notes.txt - Notepad" -> "notepad" (the last " - " segment)."""
    text = " ".join(str(title or "").translate(_ZERO_WIDTH).split()).lower()
    return _DASH_SPLIT.split(text)[-1].strip() if text else ""


def window_spec(value: Any) -> str:
    """An ``expect_window`` / ``app`` / ``title`` argument: one line, at most 120 characters, no control keys."""
    text = " ".join(str(value or "").split())[:120]
    if text and control_chars(text):
        raise Refused("invalid window name")
    return text


def window_matches(win: dict[str, Any] | None, spec: str) -> bool:
    """Does the window belong to ``spec`` (an app name such as "VS Code", or a window title)? Known apps are judged by
    their process (a Brave tab titled "Visual Studio Code" is still Brave), others by process name or the app part of
    the title; a spec that looks like a full title ("notes.txt - Notepad") may also match inside the title."""
    spec = " ".join(str(spec or "").split())
    if not win or not spec:
        return False
    key = app_key(spec)
    proc = process_key(win.get("process"))
    title = " ".join(str(win.get("title") or "").translate(_ZERO_WIDTH).split()).lower()
    app_part = title_app_part(title)
    hints = APP_WINDOWS.get(key)
    if hints:
        if proc not in WINDOW_HOSTS:
            return proc in hints["process"]
        return any(app_part == t for t in hints["title"])
    want = _norm_name(spec)
    if not want:
        return False
    if proc not in WINDOW_HOSTS and (_norm_name(proc) == want or app_key(proc) == key):
        return True
    if _norm_name(app_part) == want or _norm_name(title) == want:
        return True
    return bool(_DASH_SPLIT.search(spec)) and want in _norm_name(title)


def describe_window(win: dict[str, Any] | None) -> str:
    if not win:
        return "an unknown window"
    proc = str(win.get("process") or "").strip()
    label = window_label(win)
    return f"{label} ({proc})" if proc and process_key(proc) != label.lower() else label


def public_window(win: dict[str, Any] | None) -> dict[str, Any]:
    """What the app sees of a window (title capped, rectangle in screen pixels)."""
    win = win or {}
    out: dict[str, Any] = {"app": window_label(win), "title": str(win.get("title") or "")[:160],
                           "process": str(win.get("process") or "")[:80]}
    rect = win.get("rect")
    if isinstance(rect, dict) and all(isinstance(rect.get(k), int) for k in ("left", "top", "width", "height")):
        out["rect"] = {k: rect[k] for k in ("left", "top", "width", "height")}
    for key in ("foreground", "minimized"):
        if key in win:
            out[key] = bool(win[key])
    return out


def parse_region(value: Any) -> tuple[float, float, float, float] | None:
    """A region name ("bottom-right" ...) or a box [x0, y0, x1, y1] of fractions 0..1 -> fractions; None = all."""
    if value in (None, "", "full"):
        return None
    if isinstance(value, str):
        key = "-".join(value.strip().lower().replace("_", " ").replace("-", " ").split())
        if key not in REGIONS:
            raise Refused(f"unknown region {value!r} (use {', '.join(REGIONS)} or [x0, y0, x1, y1])")
        return REGIONS[key]
    if isinstance(value, (list, tuple)) and len(value) == 4 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
        x0, y0, x1, y1 = (float(v) for v in value)
        if 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0 and x1 - x0 >= 0.02 and y1 - y0 >= 0.02:
            return x0, y0, x1, y1
    raise Refused("region must be a name such as bottom-right, or [x0, y0, x1, y1] fractions between 0 and 1")


def sub_rect(rect: dict[str, int], frac: tuple[float, float, float, float] | None) -> dict[str, int]:
    if frac is None:
        return dict(rect)
    x0, y0, x1, y1 = frac
    left, top = round(rect["left"] + rect["width"] * x0), round(rect["top"] + rect["height"] * y0)
    right, bottom = round(rect["left"] + rect["width"] * x1), round(rect["top"] + rect["height"] * y1)
    return {"left": left, "top": top, "width": max(1, right - left), "height": max(1, bottom - top)}


def inside(rect: dict[str, int] | None, x: int, y: int) -> bool:
    if not rect:
        return True
    return rect["left"] <= x < rect["left"] + rect["width"] and rect["top"] <= y < rect["top"] + rect["height"]


def _rect_of(left: Any, top: Any, right: Any, bottom: Any) -> dict[str, int] | None:
    try:
        left, top, right, bottom = int(left), int(top), int(right), int(bottom)
    except (TypeError, ValueError):
        return None
    if right - left < 1 or bottom - top < 1:
        return None
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


class _Win32:
    """ctypes bindings for the window functions (argument types set once, so 64-bit handles stay intact)."""

    _api: Any = None

    @classmethod
    def api(cls) -> Any:
        if cls._api is None:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            hwnd = wintypes.HWND
            for name, args, res in (
                    ("GetForegroundWindow", [], hwnd), ("IsWindowVisible", [hwnd], wintypes.BOOL),
                    ("IsIconic", [hwnd], wintypes.BOOL), ("GetWindow", [hwnd, wintypes.UINT], hwnd),
                    ("GetWindowLongW", [hwnd, ctypes.c_int], ctypes.c_long),
                    ("GetWindowTextLengthW", [hwnd], ctypes.c_int),
                    ("GetWindowTextW", [hwnd, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
                    ("GetClassNameW", [hwnd, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
                    ("GetWindowThreadProcessId", [hwnd, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
                    ("GetWindowRect", [hwnd, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
                    ("ShowWindow", [hwnd, ctypes.c_int], wintypes.BOOL),
                    ("SetForegroundWindow", [hwnd], wintypes.BOOL), ("BringWindowToTop", [hwnd], wintypes.BOOL),
                    ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
                    ("SwitchToThisWindow", [hwnd, wintypes.BOOL], None),
                    ("WindowFromPoint", [wintypes.POINT], hwnd), ("GetAncestor", [hwnd, wintypes.UINT], hwnd),
                    ("keybd_event", [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t], None)):
                fn = getattr(user32, name)
                fn.argtypes, fn.restype = args, res
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD
            try:
                dwmapi = ctypes.WinDLL("dwmapi")  # type: ignore[attr-defined]
                dwmapi.DwmGetWindowAttribute.argtypes = [hwnd, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
                dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
            except OSError:
                dwmapi = None
            cls._api = (ctypes, wintypes, user32, kernel32, dwmapi)
        return cls._api

    @classmethod
    def text(cls, hwnd: int) -> str:
        ctypes, _w, user32, _k, _d = cls.api()
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    @classmethod
    def class_name(cls, hwnd: int) -> str:
        ctypes, _w, user32, _k, _d = cls.api()
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    @classmethod
    def pid(cls, hwnd: int) -> int:
        ctypes, wintypes, user32, _k, _d = cls.api()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    @classmethod
    def cloaked(cls, hwnd: int) -> bool:
        ctypes, _w, _u, _k, dwmapi = cls.api()
        if dwmapi is None:
            return False
        value = ctypes.c_int(0)
        ok = dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(value), ctypes.sizeof(value)) == 0  # DWMWA_CLOAKED
        return ok and value.value != 0

    @classmethod
    def rect(cls, hwnd: int) -> dict[str, int] | None:
        """The visible frame (DWM extended frame bounds, without the invisible resize borders), physical pixels."""
        ctypes, wintypes, user32, _k, dwmapi = cls.api()
        rc = wintypes.RECT()
        if dwmapi is not None and dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rc), ctypes.sizeof(rc)) == 0:
            found = _rect_of(rc.left, rc.top, rc.right, rc.bottom)
            if found:
                return found
        if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return _rect_of(rc.left, rc.top, rc.right, rc.bottom)
        return None

    @classmethod
    def at_point(cls, x: int, y: int) -> dict[str, Any]:
        """The top-level window a click at (x, y) would land in (physical pixels); {} when there is none."""
        _c, wintypes, user32, _k, _d = cls.api()
        hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        root = (user32.GetAncestor(hwnd, 2) or hwnd) if hwnd else None  # GA_ROOT
        return cls.info(int(root)) if root else {}

    @classmethod
    def info(cls, hwnd: int, foreground: int | None = None) -> dict[str, Any]:
        _c, _w, user32, _k, _d = cls.api()
        pid = cls.pid(hwnd)
        return {"id": int(hwnd), "title": cls.text(hwnd), "class": cls.class_name(hwnd), "pid": pid,
                "process": _process_name(pid), "minimized": bool(user32.IsIconic(hwnd)),
                "foreground": foreground is not None and int(hwnd) == int(foreground), "rect": cls.rect(hwnd)}

    @classmethod
    def list(cls, limit: int = 200) -> list[dict[str, Any]]:
        """Visible, un-owned, un-cloaked top-level windows with a title, topmost first (EnumWindows z-order)."""
        ctypes, wintypes, user32, _k, _d = cls.api()
        foreground = user32.GetForegroundWindow()
        handles: list[int] = []
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def collect(hwnd: Any, _lparam: Any) -> bool:
            if hwnd and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4) \
                    and not user32.GetWindowLongW(hwnd, -20) & 0x80 and not cls.cloaked(hwnd):  # owner, toolwindow
                handles.append(int(hwnd))
            return len(handles) < limit * 2

        user32.EnumWindows.argtypes = [proc_type, wintypes.LPARAM]
        user32.EnumWindows(proc_type(collect), 0)
        out = []
        for hwnd in handles:
            if not cls.text(hwnd).strip() or cls.class_name(hwnd) in ("Progman", "WorkerW", "Shell_TrayWnd"):
                continue
            out.append(cls.info(hwnd, foreground))
            if len(out) >= limit:
                break
        return out

    @classmethod
    def foreground(cls) -> dict[str, Any]:
        _c, _w, user32, _k, _d = cls.api()
        hwnd = user32.GetForegroundWindow()
        return cls.info(hwnd, hwnd) if hwnd else {}

    @classmethod
    def focus(cls, hwnd: int) -> bool:
        """Raise and focus ``hwnd``. Windows only lets the foreground process (or the one that sent the last input)
        change the foreground window: try SetForegroundWindow, then with this thread's input attached to the
        foreground and target threads (AttachThreadInput), then after two Alt taps (they count as input and leave
        no menu open), then SwitchToThisWindow. Verified with GetForegroundWindow each time."""
        _c, _w, user32, kernel32, _d = cls.api()

        def settle(seconds: float) -> bool:
            end = time.monotonic() + seconds
            while True:
                if (user32.GetForegroundWindow() or 0) == hwnd:
                    return True
                if time.monotonic() >= end:
                    return False
                time.sleep(0.05)

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if settle(0.0):
            return True
        user32.SetForegroundWindow(hwnd)
        if settle(0.3):
            return True
        me = kernel32.GetCurrentThreadId()
        current = user32.GetForegroundWindow()
        threads = {user32.GetWindowThreadProcessId(hwnd, None)}
        if current:
            threads.add(user32.GetWindowThreadProcessId(current, None))
        attached = [tid for tid in threads if tid and tid != me and user32.AttachThreadInput(me, tid, True)]
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            for tid in attached:
                user32.AttachThreadInput(me, tid, False)
        if settle(0.4):
            return True
        for _ in range(2):  # VK_MENU down + up, twice
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)
        if settle(0.4):
            return True
        user32.SwitchToThisWindow(hwnd, True)
        return settle(0.8)


MAC_WINDOWS_JS = r"""
var se = Application('System Events'); var out = [];
var procs = se.applicationProcesses.whose({visible: true})();
for (var i = 0; i < procs.length && out.length < 150; i++) {
  var p = procs[i], name = '', front = false, pid = 0, wins = [];
  try { name = p.name(); front = p.frontmost(); pid = p.unixId(); wins = p.windows(); } catch (e) { continue; }
  for (var j = 0; j < wins.length && j < 20; j++) {
    var title = '', pos = null, size = null;
    try { title = wins[j].name() || ''; } catch (e) {}
    try { pos = wins[j].position(); size = wins[j].size(); } catch (e) {}
    out.push({id: pid + ':' + (j + 1), pid: pid, process: name, title: title, foreground: front && j === 0,
              rect: pos && size ? {left: pos[0], top: pos[1], width: size[0], height: size[1]} : null});
  }
}
JSON.stringify(out);
"""
MAC_FOCUS_SCRIPT = ["-e", "on run argv", "-e", 'tell application "System Events"', "-e",
                    "set p to first application process whose unix id is ((item 1 of argv) as integer)", "-e",
                    "set frontmost of p to true", "-e", "try", "-e",
                    'perform action "AXRaise" of window ((item 2 of argv) as integer) of p', "-e", "end try", "-e",
                    "end tell", "-e", "end run"]


class Windows:
    """Top-level app windows of this desktop: list them, bring one to the front, the focused one with its rectangle.
    Windows uses user32 through ctypes, macOS System Events (osascript), Linux wmctrl or xdotool (X11)."""

    def __init__(self, os_name: str, runner: Runner | None = None) -> None:
        self.os = os_name
        self.runner = runner or Runner()

    def available(self) -> bool:
        if self.os == "windows":
            return os.name == "nt"
        if self.os == "macos":
            return bool(shutil.which("osascript"))
        return bool(os.environ.get("DISPLAY")) and bool(shutil.which("wmctrl") or shutil.which("xdotool"))

    def list(self) -> list[dict[str, Any]]:
        if self.os == "windows":
            return _Win32.list()
        if self.os == "macos":
            return self._mac_list()
        return self._linux_list()

    def at_point(self, x: int, y: int) -> dict[str, Any]:
        """The window under a screen point (Windows only; {} = unknown)."""
        return _Win32.at_point(x, y) if self.os == "windows" and os.name == "nt" else {}

    def foreground(self) -> dict[str, Any]:
        if self.os == "windows":
            return _Win32.foreground()
        return next((w for w in self.list() if w.get("foreground")), {})

    def focus(self, win: dict[str, Any]) -> bool:
        if self.os == "windows":
            return _Win32.focus(int(win["id"]))
        if self.os == "macos":
            pid, _sep, index = str(win.get("id") or "").partition(":")
            if not pid.isdigit():
                return False
            rc, _out, _err = self.runner.run(["osascript", *MAC_FOCUS_SCRIPT, pid, index if index.isdigit() else "1"],
                                             timeout=10)
            return rc == 0
        wid = str(win.get("id") or "")
        if shutil.which("wmctrl") and wid.startswith("0x"):
            rc, _out, _err = self.runner.run(["wmctrl", "-i", "-a", wid], timeout=10)
            return rc == 0
        if shutil.which("xdotool"):
            rc, _out, _err = self.runner.run(["xdotool", "windowactivate", "--sync", str(int(wid, 0))], timeout=10)
            return rc == 0
        return False

    def _mac_list(self) -> list[dict[str, Any]]:
        rc, out, _err = self.runner.run(["osascript", "-l", "JavaScript", "-e", MAC_WINDOWS_JS], timeout=15)
        if rc != 0:
            return []
        try:
            rows = json.loads(out or "[]")
        except ValueError:
            return []
        found = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("title") or row.get("process") or "").strip():
                rect = row.get("rect") if isinstance(row.get("rect"), dict) else {}
                row["rect"] = _rect_of(rect.get("left"), rect.get("top"),
                                       (rect.get("left") or 0) + (rect.get("width") or 0),
                                       (rect.get("top") or 0) + (rect.get("height") or 0)) if rect else None
                found.append(row)
        return found

    def _linux_list(self) -> list[dict[str, Any]]:
        active = ""
        if shutil.which("xdotool"):
            rc, out, _err = self.runner.run(["xdotool", "getactivewindow"], timeout=5)
            if rc == 0 and out.strip().isdigit():
                active = hex(int(out.strip()))
        found: list[dict[str, Any]] = []
        if shutil.which("wmctrl"):
            rc, out, _err = self.runner.run(["wmctrl", "-l", "-p", "-G"], timeout=10)
            for line in out.splitlines() if rc == 0 else []:
                parts = line.split(None, 8)
                if len(parts) < 8 or parts[1] == "-1":  # -1: sticky panels / docks
                    continue
                wid, pid = parts[0], int(parts[2]) if parts[2].isdigit() else 0
                x, y, w, h = (int(v) if v.lstrip("-").isdigit() else 0 for v in parts[3:7])
                found.append({"id": wid, "pid": pid, "process": _process_name(pid) if pid else "",
                              "title": parts[8] if len(parts) > 8 else "", "rect": _rect_of(x, y, x + w, y + h),
                              "foreground": bool(active) and int(wid, 16) == int(active, 16)})
        elif shutil.which("xdotool"):
            rc, out, _err = self.runner.run(["xdotool", "search", "--onlyvisible", "--name", "."], timeout=10)
            for raw in (out.split() if rc == 0 else [])[:80]:
                if not raw.isdigit():
                    continue
                _rc, title, _e = self.runner.run(["xdotool", "getwindowname", raw], timeout=5)
                _rc, pid, _e = self.runner.run(["xdotool", "getwindowpid", raw], timeout=5)
                found.append({"id": hex(int(raw)), "pid": int(pid.strip()) if pid.strip().isdigit() else 0,
                              "process": _process_name(int(pid.strip())) if pid.strip().isdigit() else "",
                              "title": title.strip(), "rect": None,
                              "foreground": bool(active) and int(raw) == int(active, 16)})
        return [w for w in found if str(w.get("title") or "").strip()]


# =============================================================================== UI Automation (Windows)
#: UIA control type ids -> the short role names find_element's ``control_type`` uses.
UIA_ROLES = dict(enumerate((
    "button", "calendar", "checkbox", "combobox", "edit", "hyperlink", "image", "listitem", "list", "menu", "menubar",
    "menuitem", "progressbar", "radiobutton", "scrollbar", "slider", "spinner", "statusbar", "tab", "tabitem", "text",
    "toolbar", "tooltip", "tree", "treeitem", "custom", "group", "thumb", "datagrid", "dataitem", "document",
    "splitbutton", "window", "pane", "header", "headeritem", "table", "titlebar", "separator"), start=50000))
CONTROL_TYPES = ("any", "edit", "button", "text", "document", "menuitem", "menu", "tab", "tabitem", "list", "listitem",
                 "checkbox", "combobox", "hyperlink", "group", "pane", "image", "tree", "treeitem")
#: A control_type also finds these roles ("button" finds split buttons).
ROLE_MATCH = {"button": {"button", "splitbutton"}, "menu": {"menu", "menubar"}, "checkbox": {"checkbox", "radiobutton"}}
TEXT_INPUT_ROLES = frozenset({"edit", "document", "combobox"})
#: An input inside an app that is really a terminal (VS Code's integrated terminal is an xterm.js text area):
#: set_text refuses it like a terminal window (policy.json typing.allow_terminals).
TERMINAL_FIELD_RE = re.compile(r"xterm|\bterminal\b|\bconsole\b|powershell|command prompt", re.I)
#: A code editor (VS Code's Monaco, CodeMirror, Ace): set_text never types into it unless the field was named.
CODE_EDITOR_RE = re.compile(r"monaco|inputarea|editor content|codemirror|ace_text-input", re.I)
#: The outline lists what can be used first (inputs, buttons, tabs ...), then other named elements.
OUTLINE_FIRST = ("edit", "combobox", "button", "splitbutton", "tabitem", "menuitem", "listitem", "treeitem",
                 "hyperlink", "checkbox", "radiobutton", "tab", "menu", "document")
#: Bounds of one UIA walk: depth, elements, seconds (VS Code's whole window has ~7,400 elements; its Claude Code input
#: sits at depth 21, subtrees outside the window - scrolled-away chat history - are skipped).
UIA_LIMITS = {"depth": 30, "nodes": 5000, "seconds": 4.0}
#: Chromium / Electron windows (VS Code, Spotify, Brave ...) build their accessibility tree only when somebody asks for
#: it: the first look returns almost nothing (seen live: no "Message input" in VS Code, 581 elements a second later).
#: So a nearly empty first look is repeated after these pauses, once per window.
UIA_WAKE_PAUSES = (0.5, 0.8, 1.2)
UIA_WAKE_NODES = 25
#: Cached per element in one call: Name, ControlType, AutomationId, HelpText (Chromium: the placeholder),
#: BoundingRectangle, IsEnabled, HasKeyboardFocus, IsKeyboardFocusable, IsOffscreen, ClassName,
#: IsInvokePatternAvailable, IsValuePatternAvailable, ValueIsReadOnly.
UIA_PROPS = (30005, 30003, 30011, 30013, 30001, 30010, 30008, 30009, 30022, 30012, 30031, 30043, 30046)


@dataclass
class ElementQuery:
    name: str = ""
    role: str = "any"
    automation_id: str = ""
    min_score: float = 0.6
    editable: bool = False

    def label(self) -> str:
        return self.name or self.automation_id or self.role


def element_query(args: dict[str, Any], *, editable: bool = False) -> ElementQuery:
    """find_element / click_element / set_text arguments -> what to look for (validated)."""
    name = " ".join(str(args.get("name") or "").split())[:120]
    aid = " ".join(str(args.get("automation_id") or "").split())[:120]
    if control_chars(name) or control_chars(aid):
        raise Refused("invalid name")
    role = str(args.get("control_type") or "any").strip().lower()
    if role not in CONTROL_TYPES:
        raise Refused(f"unknown control_type {role!r} (use {', '.join(CONTROL_TYPES)})")
    raw = args.get("min_score")
    try:
        minimum = 0.6 if raw is None else max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError) as exc:
        raise Refused("min_score must be a number between 0 and 1") from exc
    return ElementQuery(name, role, aid, minimum, editable)


def match_score(want: str, have: Any) -> float:
    """exact 1.0 > whole words 0.9 > part of a word 0.75 > most of it 0.7*share > fuzzy ratio*0.85 (>= 0.8)."""
    w, h = _norm_text(str(want or "")), _norm_text(str(have or ""))
    if not w or not h:
        return 0.0
    if h == w:
        return 1.0
    idx = h.find(w)
    if idx >= 0:
        whole = (idx == 0 or h[idx - 1] == " ") and (idx + len(w) == len(h) or h[idx + len(w)] == " ")
        return 0.9 if whole else 0.75
    if h in w and len(h) >= max(3, int(len(w) * 0.6)):
        return 0.7 * len(h) / len(w)
    ratio = difflib.SequenceMatcher(None, h, w).ratio()
    return ratio * 0.85 if ratio >= 0.8 else 0.0


def _box_ok(box: Any) -> bool:
    return isinstance(box, (list, tuple)) and len(box) == 4 and box[2] - box[0] >= 2 and box[3] - box[1] >= 2


def _center(box: list[int]) -> tuple[int, int]:
    return int((box[0] + box[2]) / 2), int((box[1] + box[3]) / 2)


def rank_uia(nodes: list[dict[str, Any]], q: ElementQuery, area: dict[str, int] | None = None,
             window: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """UIA elements that fit the query, best first (visible inside the window / area only)."""
    out = []
    for node in nodes:
        box = node.get("box")
        if not _box_ok(box) or node.get("offscreen"):
            continue
        x, y = _center(box)
        if (window and not inside(window, x, y)) or (area and not inside(area, x, y)):
            continue
        role = str(node.get("role") or "")
        if q.role != "any" and role not in ROLE_MATCH.get(q.role, {q.role}):
            continue
        writable = bool(node.get("value")) and not node.get("readonly")
        if q.editable and not (role in TEXT_INPUT_ROLES or writable):
            continue
        if q.automation_id and str(node.get("id") or "").lower() != q.automation_id.lower():
            continue
        if q.name:
            score = max(match_score(q.name, node.get("name")), match_score(q.name, node.get("placeholder")),
                        0.95 * match_score(q.name, node.get("id")))
        else:
            score = 1.0 if q.automation_id else 0.6
        if node.get("enabled") is False:
            score *= 0.8
        if score < q.min_score or score <= 0:
            continue
        out.append({"source": "uia", "name": str(node.get("name") or "")[:200], "role": role,
                    "automation_id": str(node.get("id") or "")[:120],
                    "placeholder": str(node.get("placeholder") or "")[:200], "box": [int(v) for v in box], "x": x,
                    "y": y, "confidence": round(min(1.0, score), 3), "enabled": node.get("enabled") is not False,
                    "focused": bool(node.get("focused")), "ref": node.get("ref"), "invoke": bool(node.get("invoke")),
                    "value_writable": writable, "class": str(node.get("class") or "")[:80]})
    out.sort(key=lambda c: (-c["confidence"], not c["focused"], not c["enabled"], c["box"][1], c["box"][0]))
    return out


def rank_ocr(lines: list[dict[str, Any]], q: ElementQuery, area: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """OCR lines (screen coordinates) that fit the query's name; confidence = match x the OCR's own score."""
    if not q.name:
        return []
    out = []
    for line in lines:
        pick, _found = find_text([line], q.name)
        if pick is None:
            continue
        if area and not inside(area, pick["x"], pick["y"]):
            continue
        conf = pick["score"] * min(1.0, float(line.get("score") or 1.0)) * 0.97
        if conf < q.min_score:
            continue
        out.append({"source": "ocr", "name": str(line["text"])[:200], "role": "text", "automation_id": "",
                    "placeholder": "", "box": [int(v) for v in line["box"]], "x": int(pick["x"]), "y": int(pick["y"]),
                    "confidence": round(conf, 3), "enabled": True, "focused": False, "ref": None,
                    "target": pick.get("target") or line["text"]})
    out.sort(key=lambda c: (-c["confidence"], c["box"][1], c["box"][0]))
    return out


def public_candidate(c: dict[str, Any]) -> dict[str, Any]:
    keys = ("source", "name", "role", "automation_id", "placeholder", "box", "x", "y", "confidence", "enabled",
            "focused", "fallback")
    return {k: c[k] for k in keys if k in c}


def outline_of(nodes: list[dict[str, Any]], window: dict[str, int] | None, limit: int = 80) -> list[dict[str, Any]]:
    """The window's usable elements for the app's planner: inputs, buttons, tabs, menu items ... first."""
    order = {role: i for i, role in enumerate(OUTLINE_FIRST)}
    seen = [n for n in nodes if _box_ok(n.get("box")) and not n.get("offscreen")
            and (window is None or inside(window, *_center(n["box"])))
            and (n.get("name") or n.get("placeholder") or n.get("id"))]
    seen.sort(key=lambda n: (order.get(str(n.get("role")), len(order)), n["box"][1], n["box"][0]))
    return [{"role": n.get("role"), "name": str(n.get("name") or "")[:80], "id": str(n.get("id") or "")[:60],
             "placeholder": str(n.get("placeholder") or "")[:80], "box": [int(v) for v in n["box"]],
             "enabled": n.get("enabled") is not False, "focused": bool(n.get("focused"))} for n in seen[:limit]]


def _focused_node(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    found = next((n for n in nodes if n.get("focused") and _box_ok(n.get("box"))), None)
    if found is None:
        return None
    return {"role": found.get("role"), "name": str(found.get("name") or "")[:80],
            "placeholder": str(found.get("placeholder") or "")[:80], "box": [int(v) for v in found["box"]]}


class Uia:
    """Windows UI Automation through the optional ``uiautomation`` package (comtypes). Every call runs on ONE worker
    thread (COM objects may only be used on the thread that made them). ``snapshot`` only reads (cached properties,
    a bounded walk); Invoke / SetFocus / SetValue are only used by click_element and set_text. Elements are handed
    out as ``ref`` numbers into the last snapshot."""

    def __init__(self, os_name: str | None = None) -> None:
        self.os = os_name or current_os()
        self._pool: Any = None
        self._refs: list[Any] = []
        self._api: Any = None

    def available(self) -> bool:
        if self.os != "windows" or os.name != "nt":
            return False
        import importlib.util

        try:
            return bool(importlib.util.find_spec("uiautomation"))
        except (ImportError, ValueError):
            return False

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor

            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="elvin-uia", initializer=self._init)
        return await asyncio.get_running_loop().run_in_executor(self._pool, functools.partial(fn, *args))

    @staticmethod
    def _init() -> None:
        with contextlib.suppress(Exception):
            import comtypes  # type: ignore[import-not-found]

            comtypes.CoInitializeEx()

    def _client(self) -> Any:
        if self._api is None:
            from uiautomation import uiautomation as auto  # type: ignore[import-not-found]

            iuia = auto._AutomationClient.instance().IUIAutomation  # noqa: SLF001 - the raw IUIAutomation
            cache = iuia.CreateCacheRequest()
            for prop in UIA_PROPS:
                cache.AddProperty(prop)
            self._api = (auto, iuia, cache, iuia.CreateTrueCondition())
        return self._api

    def has_window(self, hwnd: int) -> bool:
        """A real top-level window handle (plain user32, any thread) - else UIA is not asked at all."""
        try:
            return self._window_pid(int(hwnd)) is not None
        except Exception:  # noqa: BLE001 - not on Windows / no user32
            return False

    @staticmethod
    def _window_pid(hwnd: int) -> int | None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        if not user32.IsWindow(hwnd):
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None

    def _node(self, el: Any, depth: int) -> dict[str, Any] | None:
        try:
            rect = el.CachedBoundingRectangle
            node: dict[str, Any] = {
                "role": UIA_ROLES.get(int(el.CachedControlType), "other"), "name": str(el.CachedName or "")[:200],
                "id": str(el.CachedAutomationId or "")[:120], "placeholder": str(el.CachedHelpText or "")[:200],
                "class": str(el.CachedClassName or "")[:80],
                "box": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                "enabled": bool(el.CachedIsEnabled), "focused": bool(el.CachedHasKeyboardFocus),
                "focusable": bool(el.CachedIsKeyboardFocusable), "offscreen": bool(el.CachedIsOffscreen),
                "depth": depth}
            node["invoke"] = bool(el.GetCachedPropertyValue(30031))
            node["value"] = bool(el.GetCachedPropertyValue(30043))
            node["readonly"] = bool(el.GetCachedPropertyValue(30046)) if node["value"] else True
        except Exception:  # noqa: BLE001 - an element that vanished meanwhile
            return None
        node["ref"] = len(self._refs)
        self._refs.append(el)
        return node

    def _snapshot(self, hwnd: int, rect: dict[str, int] | None, limits: dict[str, Any]) -> list[dict[str, Any]]:
        self._refs = []
        if self._window_pid(hwnd) is None:
            return []
        _auto, iuia, cache, true = self._client()
        root = iuia.ElementFromHandleBuildCache(hwnd, cache)
        out: list[dict[str, Any]] = []
        queue: deque = deque([(root, 0)])
        deadline = time.monotonic() + float(limits.get("seconds") or 4.0)
        while queue and len(out) < int(limits.get("nodes") or 5000) and time.monotonic() < deadline:
            el, depth = queue.popleft()
            try:
                kids = el.FindAllBuildCache(2, true, cache)  # TreeScope_Children, properties cached in one call
            except Exception:  # noqa: BLE001,S112 - gone meanwhile
                continue
            for i in range(kids.Length if kids else 0):
                node = self._node(kids.GetElement(i), depth + 1)
                if node is None:
                    continue
                out.append(node)
                box = node["box"]
                outside = rect is not None and _box_ok(box) and (
                    box[2] <= rect["left"] or box[0] >= rect["left"] + rect["width"] or box[3] <= rect["top"]
                    or box[1] >= rect["top"] + rect["height"])
                if depth + 1 < int(limits.get("depth") or 30) and not outside:
                    queue.append((self._refs[node["ref"]], depth + 1))
        return out

    def _element(self, ref: Any) -> Any:
        if isinstance(ref, int) and 0 <= ref < len(self._refs):
            return self._refs[ref]
        raise ActionError("that element is gone - look for it again")

    def _control(self, ref: Any) -> Any:
        auto = self._client()[0]
        control = auto.Control.CreateControlFromElement(self._element(ref))
        if control is None:
            raise ActionError("that element is gone - look for it again")
        return control

    def _focused(self, hwnd: int) -> dict[str, Any] | None:
        pid = self._window_pid(hwnd)
        if pid is None:
            return None
        _auto, iuia, cache, _true = self._client()
        el = iuia.GetFocusedElementBuildCache(cache)
        if not el or int(el.CurrentProcessId) != pid:
            return None
        return self._node(el, 0)

    def _invoke(self, ref: Any) -> bool:
        self._control(ref).GetInvokePattern().Invoke()
        return True

    def _has_focus(self, ref: Any) -> bool:
        return bool(self._element(ref).CurrentHasKeyboardFocus)

    def _focus(self, ref: Any) -> bool:
        self._control(ref).SetFocus()
        end = time.monotonic() + 0.8
        while time.monotonic() < end:
            if self._has_focus(ref):
                return True
            time.sleep(0.05)
        return False

    def _set_value(self, ref: Any, text: str) -> bool:
        self._control(ref).GetValuePattern().SetValue(text)
        return True

    def _read_value(self, ref: Any) -> str | None:
        control = self._control(ref)
        for read in (lambda: control.GetValuePattern().Value,
                     lambda: control.GetTextPattern().DocumentRange.GetText(4000),
                     lambda: control.GetLegacyIAccessiblePattern().Value):
            with contextlib.suppress(Exception):
                value = read()
                if isinstance(value, str):
                    return value[:4000]
        return None

    async def _safe(self, fn: Callable[..., Any], *args: Any, default: Any = None) -> Any:
        try:
            return await self._call(fn, *args)
        except ActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - UIA errors (COM) become "not possible", never a crash
            log.debug("UI Automation call %s failed: %s", getattr(fn, "__name__", fn), exc)
            return default

    async def snapshot(self, hwnd: int, rect: dict[str, int] | None = None,
                       limits: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return await self._safe(self._snapshot, int(hwnd), rect, dict(limits or UIA_LIMITS), default=[]) or []

    async def focused(self, hwnd: int) -> dict[str, Any] | None:
        return await self._safe(self._focused, int(hwnd))

    async def invoke(self, ref: Any) -> bool:
        return bool(await self._safe(self._invoke, ref, default=False))

    async def focus(self, ref: Any) -> bool:
        return bool(await self._safe(self._focus, ref, default=False))

    async def has_focus(self, ref: Any) -> bool:
        return bool(await self._safe(self._has_focus, ref, default=False))

    async def set_value(self, ref: Any, text: str) -> bool:
        return bool(await self._safe(self._set_value, ref, text, default=False))

    async def read_value(self, ref: Any) -> str | None:
        return await self._safe(self._read_value, ref)


def encode_jpeg(image: Any, max_width: int, quality: int) -> tuple[str, int, int]:
    from PIL import Image

    img = image
    if img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, max(1, int(img.height * ratio))), Image.LANCZOS)
    for q in (quality, 55, 40):
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=q, optimize=True)
        if buf.tell() <= 4_500_000:
            break
    return base64.b64encode(buf.getvalue()).decode("ascii"), img.width, img.height


# =============================================================================== Android phones (adb)
class Adb:
    """Android phones connected to this computer, through Google's adb (platform-tools): USB debugging, or wireless
    debugging on Android 11+. Every call is a fixed argv list; what reaches the phone's own shell is quoted."""

    def __init__(self, os_name: str, runner: Runner, policy: Policy) -> None:
        self.os, self.runner, self.policy = os_name, runner, policy
        self._binary: str | bool | None = False  # False: not looked for yet

    def binary(self) -> str | None:
        if self._binary is False:
            self._binary = self._find()
        return self._binary or None

    def _find(self) -> str | None:
        cfg = self.policy.section("android")
        if not cfg.get("enabled", True):
            return None
        exe = "adb.exe" if self.os == "windows" else "adb"
        configured = str(cfg.get("adb") or "").strip()
        if configured:
            return configured if os.path.isfile(configured) else None
        found = shutil.which("adb")
        if found:
            return found
        home = Path.home()
        places = [Path(__file__).resolve().parent / "platform-tools" / exe,
                  Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or home / "_none")
                  / "platform-tools" / exe,
                  Path(os.environ.get("LOCALAPPDATA") or home / "_none") / "Android" / "Sdk" / "platform-tools" / exe,
                  home / "Library" / "Android" / "sdk" / "platform-tools" / exe,
                  home / "Android" / "Sdk" / "platform-tools" / exe]
        return next((str(p) for p in places if p.is_file()), None)

    def available(self) -> bool:
        return self.binary() is not None

    def run(self, args: list[str], *, timeout: float = 20.0) -> tuple[int, str, str]:
        adb = self.binary()
        if adb is None:
            raise ActionError("adb (Android platform-tools) is not installed on this computer")
        return self.runner.run([adb, *args], timeout=timeout)

    def devices(self) -> list[dict[str, Any]]:
        """The phones adb sees: serial, state (device / unauthorized / offline), model and how it is connected."""
        rc, out, _err = self.run(["devices", "-l"], timeout=10)
        phones = []
        for line in out.splitlines()[1:] if rc == 0 else []:
            parts = line.split()
            if len(parts) < 2 or not ANDROID_SERIAL_RE.match(parts[0]):
                continue
            extra = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
            wifi = ":" in parts[0] or "_adb-tls-connect" in parts[0]
            phones.append({"serial": parts[0], "state": parts[1][:20],
                           "model": (extra.get("model") or extra.get("device") or "Android phone")
                           .replace("_", " ")[:60],
                           "transport": "wifi" if wifi else "usb"})
        return phones[:8]

    def choose(self, serial: Any) -> str:
        """The phone to use: the one named, or the only one that is ready."""
        if serial:
            serial = str(serial)
            if not ANDROID_SERIAL_RE.match(serial):
                raise Refused("invalid phone serial")
            return serial
        ready = [p for p in self.devices() if p["state"] == "device"]
        if len(ready) == 1:
            return ready[0]["serial"]
        if not ready:
            waiting = [p for p in self.devices() if p["state"] == "unauthorized"]
            if waiting:
                raise ActionError("the phone asks whether to allow USB debugging from this computer: accept it on "
                                  "the phone (tick 'Always allow'), then try again")
            raise ActionError("no Android phone is connected: plug it in with USB debugging on, or pair it for "
                              "wireless debugging (Devices page)")
        raise Refused("several phones are connected - say which one: " + ", ".join(p["model"] for p in ready))

    def shell(self, serial: str, command: str, *, timeout: float = 20.0) -> str:
        rc, out, err = self.run(["-s", serial, "shell", command], timeout=timeout)
        if rc != 0:
            raise ActionError(f"the phone said: {(err or out).strip()[:200] or f'exit code {rc}'}")
        return out

    def packages(self, serial: str) -> list[str]:
        out = self.shell(serial, "pm list packages -3", timeout=30) + self.shell(serial, "pm list packages -s",
                                                                                     timeout=30)
        return sorted({line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:")})

    def package_for(self, serial: str, app: str) -> str:
        key = " ".join(app.lower().split())
        if ANDROID_PACKAGE_RE.match(app) and "." in app:
            return app
        installed = self.packages(serial)
        known = ANDROID_APPS.get(key)
        if known and known in installed:
            return known
        word = re.sub(r"[^a-z0-9]", "", key)
        hits = [p for p in installed if word and word in p.lower().replace("_", "")]
        if known and not hits:
            raise ActionError(f"{app} is not installed on the phone")
        if not hits:
            raise ActionError(f"no app called {app} is installed on the phone")
        return min(hits, key=len)

    def screenshot(self, serial: str) -> bytes:
        adb = self.binary()
        if adb is None:
            raise ActionError("adb (Android platform-tools) is not installed on this computer")
        rc, png, err = self.runner.run_out([adb, "-s", serial, "exec-out", "screencap", "-p"], timeout=30)
        if rc != 0 or not png.startswith(b"\x89PNG"):
            raise ActionError(f"the phone sent no screenshot ({(err or '').strip()[:120] or 'locked or asleep?'})")
        return png


# =============================================================================== dispatcher
class Dispatcher:
    """Runs one command: policy -> approval flag -> boundary checks -> action. Returns the result payload."""

    def __init__(self, policy: Policy, *, os_name: str | None = None, runner: Runner | None = None,
                 screen: Screen | None = None, gui: Gui | None = None, ocr: Ocr | None = None,
                 foreground: Foreground | None = None, resolver: AppResolver | None = None,
                 log_lines: deque | None = None, windows: Windows | None = None, uia: Any = None,
                 adb: Adb | None = None) -> None:
        self.policy = policy
        self.os = os_name or current_os()
        self.runner = runner or Runner()
        self.screen = screen or Screen()
        self.gui = gui or Gui(self.os)
        self.ocr = ocr or Ocr()
        self.foreground = foreground or Foreground(self.os, self.runner)
        self.resolver = resolver or AppResolver(self.os)
        self.windows = windows or Windows(self.os, self.runner)
        self.uia = uia if uia is not None else Uia(self.os)
        self.adb = adb or Adb(self.os, self.runner, policy)
        self.log_lines = log_lines if log_lines is not None else deque(maxlen=300)
        self.gui_lock = asyncio.Lock()
        self.scheduled_shutdown: dict[int, bool] = {}
        self._uia_awake: set[int] = set()  # Chromium windows whose accessibility tree was waited for once

    # ------------------------------------------------------------------ capabilities
    def capabilities(self) -> list[str]:
        import importlib.util

        caps = []
        has_gui, has_screen, has_ocr = self.gui.available(), self.screen.available(), self.ocr.available()
        has_psutil = bool(importlib.util.find_spec("psutil"))
        has_uia = self.uia.available()
        for action in ACTIONS:
            if not self.policy.command_allowed(action)[0]:
                continue
            if action in ("click_xy", "type_text", "hotkey") and not has_gui:
                continue
            if action == "screenshot" and not has_screen:
                continue
            if action in ("click_text", "ocr_screen") and not (has_screen and has_ocr):
                continue
            if action == "click_text" and not has_gui:
                continue
            if action in ("focus_window", "list_windows") and not self.windows.available():
                continue
            if action == "find_element" and not (has_uia or (has_screen and has_ocr)):
                continue
            if action == "click_element" and not (has_gui and (has_uia or (has_screen and has_ocr))):
                continue
            if action == "set_text" and not has_gui:
                continue
            if action in ("list_processes", "kill_process") and not has_psutil:
                continue
            if action == "claude_code" and not self.claude_binary():
                continue
            if action == "run_console" and (self.os != "windows" or not self.policy.section("console").get("enabled")):
                continue
            if action == "open_document" and not self.policy.section("documents").get("enabled"):
                continue
            if action.startswith("android_") and not self.adb.available():
                continue
            if action in ANDROID_INPUT and not self.policy.section("android").get("input", True):
                continue
            caps.append(action)
        return caps

    def claude_binary(self) -> str | None:
        configured = str(self.policy.section("claude_code").get("binary") or "").strip()
        if configured:
            return configured if os.path.isfile(configured) else None
        found = shutil.which("claude")
        if found:
            return found
        native = Path.home() / ".local" / "bin" / ("claude.exe" if self.os == "windows" else "claude")
        return str(native) if native.is_file() else None

    # ------------------------------------------------------------------ entry point
    async def handle(self, cmd: dict[str, Any], progress: Progress | None = None,
                     cancel: asyncio.Event | None = None) -> dict[str, Any]:
        action = str(cmd.get("action") or "")
        args = cmd.get("args") if isinstance(cmd.get("args"), dict) else {}
        progress = progress or _no_progress
        cancel = cancel or asyncio.Event()
        allowed, why = self.policy.command_allowed(action)
        if not allowed:
            return {"status": "refused", "error": why}
        if action in APPROVAL_ACTIONS and cmd.get("approved") is not True:
            return {"status": "refused", "error": f"{action} needs the user's approval in the app"}
        if ai_unapproved(cmd):  # the server's AI rules, checked again on the device (defence in depth)
            why = ai_refusal(action, args, self.os)
            if why:
                log.warning("refused an unapproved AI command: %s", why)
                return {"status": "refused", "error": why}
        try:
            result = await getattr(self, f"do_{action}")(args, progress, cancel, cmd)
        except WindowMismatch as exc:  # nothing was done: say which window really has the focus
            return {"status": "refused", "error": str(exc),
                    "result": {"window_mismatch": True, "expected": exc.expected,
                               "focused": public_window(exc.focused) if exc.focused else None}}
        except Refused as exc:
            return {"status": "refused", "error": str(exc)}
        except ActionError as exc:
            return {"status": "error", "error": str(exc)}
        except asyncio.CancelledError:
            return {"status": "cancelled", "error": "cancelled"}
        except Exception as exc:  # report, never crash the agent
            log.exception("%s failed", action)
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:500]}
        if isinstance(result, dict) and result.get("_cancelled"):
            return {"status": "cancelled", "error": result.get("message") or "cancelled"}
        return {"status": "ok", "result": result}

    # ------------------------------------------------------------------ actions
    async def do_open_url(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                          cmd: dict[str, Any]) -> dict[str, Any]:
        url = check_url(str(args.get("url") or ""))
        await progress(f"Opening {url[:80]}…")
        if not await asyncio.to_thread(self.runner.open_url, url):
            raise ActionError("no web browser could open the page")
        return {"message": f"opened {url}", "url": url}

    async def do_launch_app(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                            cmd: dict[str, Any]) -> dict[str, Any]:
        name = " ".join(str(args.get("app") or "").split())
        if not APP_NAME_RE.match(name):
            raise Refused("invalid app name")
        extra = args.get("args")
        if extra is not None:  # e.g. a visible console: cmd /k ipconfig (the app approved it; policy decides too)
            if not isinstance(extra, list) or not 1 <= len(extra) <= 8 or not all(
                    isinstance(a, str) and 1 <= len(a) <= 200 and not control_chars(a) for a in extra):
                raise Refused("invalid command-line arguments")
            if SHELL_DANGER_RE.search(" ".join(extra)):
                raise Refused("the arguments look like a destructive shell command (no arbitrary shell on this "
                              "device)")
        ok, why = self.policy.app_allowed(name)
        if not ok:
            raise Refused(why)
        plan = await asyncio.to_thread(self.resolver.resolve, name)
        if plan is None:
            raise ActionError(f"app not found: {name} (try the name shown in the Start menu / Applications)")
        ok, why = self.policy.app_allowed(plan.label)
        if not ok:
            raise Refused(why)
        if ai_unapproved(cmd):  # an everyday app name must not resolve to a command runner (e.g. a planted shortcut)
            program = plan.target[0] if plan.kind == "argv" and plan.target else plan.target
            found = {app_key(plan.label), app_key(str(program).replace("\\", "/").rsplit("/", 1)[-1])}
            if found & COMMAND_RUNNER_APPS:
                raise Refused(f"“{name}” starts {plan.label}, which can run commands - that {NEEDS_APPROVAL}")
        if extra and plan.kind != "argv":
            raise ActionError(f"{plan.label} is started through a shortcut and cannot take command-line arguments")
        await progress(f"Launching {plan.label}{' ' + ' '.join(extra) if extra else ''}…")
        if plan.kind == "startfile":
            await asyncio.to_thread(self.runner.startfile, plan.target)
            return {"message": f"launched {plan.label}", "app": plan.label, "via": plan.kind}
        argv = [*plan.target, *(extra or [])]
        console = self.os == "windows" and ntpath.basename(str(argv[0])).lower() in CONSOLE_PROGRAMS
        opener = getattr(self.runner, "open_console", None) if console else None
        await asyncio.to_thread(opener or self.runner.spawn, argv)
        return {"message": f"launched {plan.label}" + (" in a console window" if console else ""), "app": plan.label,
                "via": "console" if console else plan.kind, "args": list(extra or [])}

    # ------------------------------------------------------------------ Android phones (adb)
    async def _phone(self, args: dict[str, Any]) -> str:
        return await asyncio.to_thread(self.adb.choose, args.get("serial"))

    def _input_allowed(self) -> None:
        if not self.policy.section("android").get("input", True):
            raise Refused("taps, swipes, typing and keys on the phone are switched off in this computer's policy.json "
                          "(android.input)")

    async def do_android_devices(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                 cmd: dict[str, Any]) -> dict[str, Any]:
        phones = await asyncio.to_thread(self.adb.devices)
        ready = [p for p in phones if p["state"] == "device"]
        waiting = [p for p in phones if p["state"] == "unauthorized"]
        message = (", ".join(f"{p['model']} ({p['transport']})" for p in ready) or "no phone is ready") + (
            f"; {len(waiting)} waiting for 'Allow USB debugging' on the phone" if waiting else "")
        return {"phones": phones, "message": message}

    async def do_android_open_url(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                  cmd: dict[str, Any]) -> dict[str, Any]:
        url = check_url(str(args.get("url") or ""))
        serial = await self._phone(args)
        await progress(f"Opening {url[:80]} on the phone…")
        out = await asyncio.to_thread(self.adb.shell, serial,
                                      "am start -a android.intent.action.VIEW -d " + android_quote(url))
        if re.search(r"^Error", out, re.M):
            raise ActionError(f"the phone could not open it: {out.strip()[:200]}")
        return {"message": f"opened {url} on the phone", "url": url, "serial": serial}

    async def do_android_launch_app(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                    cmd: dict[str, Any]) -> dict[str, Any]:
        name = " ".join(str(args.get("app") or "").split())
        if not APP_NAME_RE.match(name):
            raise Refused("invalid app name")
        serial = await self._phone(args)
        package = await asyncio.to_thread(self.adb.package_for, serial, name)
        await progress(f"Opening {name} on the phone…")
        out = await asyncio.to_thread(self.adb.shell, serial,
                                      f"monkey -p {package} -c android.intent.category.LAUNCHER 1")
        if "No activities found" in out or "monkey aborted" in out.lower():
            raise ActionError(f"{name} has nothing to open on the phone")
        return {"message": f"opened {name} on the phone", "app": name, "package": package, "serial": serial}

    async def do_android_screenshot(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                    cmd: dict[str, Any]) -> dict[str, Any]:
        from PIL import Image

        serial = await self._phone(args)
        await progress("Taking a screenshot of the phone…")
        png = await asyncio.to_thread(self.adb.screenshot, serial)
        image = Image.open(io.BytesIO(png))
        image.load()
        max_w = min(max(int(args.get("max_width") or 720), 320), 1600)
        b64, w, h = await asyncio.to_thread(encode_jpeg, image, max_w, 80)
        return {"image_b64": b64, "width": w, "height": h, "screen_width": image.width,
                "screen_height": image.height, "serial": serial,
                "message": f"{image.width}×{image.height} screenshot of the phone"}

    async def do_android_info(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        serial = await self._phone(args)

        def read() -> dict[str, Any]:
            model = self.adb.shell(serial, "getprop ro.product.model").strip()[:60]
            release = self.adb.shell(serial, "getprop ro.build.version.release").strip()[:20]
            battery = self.adb.shell(serial, "dumpsys battery")
            size = re.search(r"(\d{3,5})x(\d{3,5})", self.adb.shell(serial, "wm size"))
            level = re.search(r"level:\s*(\d{1,3})", battery)
            plugged = re.search(r"(?:AC|USB|Wireless) powered:\s*true", battery)
            info = {"model": model or "Android phone", "android": release, "serial": serial,
                    "battery": int(level.group(1)) if level else None, "charging": bool(plugged),
                    "screen": {"w": int(size.group(1)), "h": int(size.group(2))} if size else None}
            info["message"] = " · ".join(x for x in (info["model"], f"Android {release}" if release else "",
                                                     f"battery {info['battery']}%" if level else "") if x)
            return info

        return await asyncio.to_thread(read)

    async def do_android_tap(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        self._input_allowed()
        x, y = (int(args.get(k)) for k in ("x", "y"))
        if not (0 <= x <= 10000 and 0 <= y <= 10000):
            raise Refused("the point lies outside the phone's screen")
        serial = await self._phone(args)
        await asyncio.to_thread(self.adb.shell, serial, f"input tap {x} {y}", timeout=10)
        return {"message": f"tapped the phone at ({x}, {y})", "x": x, "y": y}

    async def do_android_swipe(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                               cmd: dict[str, Any]) -> dict[str, Any]:
        self._input_allowed()
        points = [int(args.get(k)) for k in ("x1", "y1", "x2", "y2")]
        ms = min(max(int(args.get("ms") or 300), 50), 3000)
        if not all(0 <= p <= 10000 for p in points):
            raise Refused("the swipe leaves the phone's screen")
        serial = await self._phone(args)
        await asyncio.to_thread(self.adb.shell, serial, "input swipe " + " ".join(map(str, points)) + f" {ms}",
                                timeout=10)
        return {"message": "swiped on the phone", "points": points, "ms": ms}

    async def do_android_type(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        self._input_allowed()
        text = str(args.get("text") or "")
        if not 1 <= len(text) <= 500 or control_chars(text):
            raise Refused("type 1-500 characters without Enter or other control keys (press enter as a key)")
        serial = await self._phone(args)
        await progress("Typing on the phone…")
        await asyncio.to_thread(self.adb.shell, serial, "input text " + android_input_text(text), timeout=30)
        return {"message": f"typed {len(text)} characters on the phone", "chars": len(text)}

    async def do_android_key(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        self._input_allowed()
        key = str(args.get("key") or "")
        if key not in ANDROID_KEYS:
            raise Refused(f"unknown phone key {key[:20]!r}")
        serial = await self._phone(args)
        await asyncio.to_thread(self.adb.shell, serial, f"input keyevent {ANDROID_KEYS[key]}", timeout=10)
        return {"message": f"pressed {key.replace('_', ' ')} on the phone", "key": key}

    def _lan_host(self, args: dict[str, Any]) -> str:
        host = str(args.get("host") or "").strip()
        if not ANDROID_HOST_RE.match(host):
            raise Refused("give the address and port that the phone's Wireless debugging screen shows "
                          "(address:port)")
        if not ipaddress.ip_address(host.rsplit(":", 1)[0]).is_private:
            raise Refused("a phone for wireless debugging must be on your own network")
        return host

    async def do_android_pair(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        host, code = self._lan_host(args), str(args.get("code") or "").strip()
        if not ANDROID_PAIR_CODE_RE.match(code):
            raise Refused("the pairing code is the six digits the phone shows")
        rc, out, err = await asyncio.to_thread(self.adb.run, ["pair", host, code], timeout=30)
        if rc != 0 or "successfully paired" not in out.lower():
            raise ActionError(f"pairing failed: {(err or out).strip()[:200]}")
        return {"message": "paired - now connect it with the address on the Wireless debugging screen", "host": host}

    async def do_android_connect(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                 cmd: dict[str, Any]) -> dict[str, Any]:
        host = self._lan_host(args)
        rc, out, err = await asyncio.to_thread(self.adb.run, ["connect", host], timeout=30)
        if rc != 0 or not re.search(r"\bconnected to\b", out):
            raise ActionError(f"could not connect: {(err or out).strip()[:200]}")
        return {"message": f"connected to {host}", "phones": await asyncio.to_thread(self.adb.devices)}

    async def do_open_document(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                               cmd: dict[str, Any]) -> dict[str, Any]:
        """Open an existing document, found by its name in the user's document folders, in its default app."""
        cfg = self.policy.section("documents")
        if not cfg.get("enabled"):
            raise Refused("opening documents is disabled in this device's policy (policy.json: documents.enabled)")
        name = " ".join(str(args.get("name") or "").split())
        if not name or len(name) > 160 or control_chars(name) or re.search(r'[\\/:*?"<>|]', name):
            raise Refused("say the name of the document (a name, not a path)")
        kind = os.path.splitext(name)[1].lower()
        if kind and kind in UNSAFE_DOCUMENT_TYPES:
            raise Refused(f"{kind} files can run programs - only documents are opened")
        roots = document_roots(self.os, [str(f) for f in cfg.get("folders") or [] if str(f).strip()])
        await progress(f"Looking for the document “{name[:60]}”…")
        found = await asyncio.to_thread(find_documents, name, roots)
        if not found:
            raise ActionError(f"no document called “{name[:80]}” in " + (", ".join(label for label, _ in roots)
                                                                             or "the document folders"))
        best = found[0]
        await progress(f"Opening {best['name']}…")
        try:
            if self.os == "windows":
                await asyncio.to_thread(self.runner.startfile, best["path"])
            else:
                await asyncio.to_thread(self.runner.spawn, ["open" if self.os == "macos" else "xdg-open",
                                                            best["path"]])
        except OSError as exc:
            raise ActionError(f"no app on this device could open {best['name']} ({exc.strerror or exc})") from exc
        others = [{"name": d["name"], "folder": d["folder"]} for d in found[1:5]]
        return {"opened": best["name"], "folder": best["folder"], "others": others,
                "message": f"opened {best['name']} (in {best['folder']})"}

    async def _grab(self, monitor: int = 1) -> tuple[Any, dict[str, int]]:
        return await asyncio.to_thread(self.screen.grab, monitor)

    # ------------------------------------------------------------------ windows: focus checks, rectangles, regions
    async def _focused(self) -> dict[str, Any]:
        return (await asyncio.to_thread(self.foreground.get)) or {}

    async def _expect(self, args: dict[str, Any], verb: str) -> dict[str, Any] | None:
        """``expect_window``: the focused window must belong to that app / title, else nothing is done
        (:class:`WindowMismatch` names the window that really has the focus). None without ``expect_window``."""
        spec = window_spec(args.get("expect_window"))
        if not spec:
            return None
        fg = await self._focused()
        if not (fg.get("title") or fg.get("process")):
            raise WindowMismatch(f"cannot tell which window has the focus, so {verb} (expected {spec})", spec, fg)
        if not window_matches(fg, spec):
            raise WindowMismatch(f"{describe_window(fg)} has the focus, not {spec} - {verb}", spec, fg)
        return fg

    async def _window_rect(self, win: dict[str, Any]) -> dict[str, int] | None:
        rect = win.get("rect")
        if isinstance(rect, dict) and rect.get("width") and rect.get("height"):
            return rect
        try:  # foreground detection without a rectangle (macOS / Linux): the window list has it
            wins = await asyncio.to_thread(self.windows.list)
        except Exception as exc:  # noqa: BLE001 - no window backend: the caller reports it
            log.debug("window list failed: %s", exc)
            return None
        same = [w for w in wins if w.get("foreground") and isinstance(w.get("rect"), dict)]
        return same[0]["rect"] if same else None

    async def _find_window(self, spec: str) -> dict[str, Any] | None:
        wins = await asyncio.to_thread(self.windows.list)
        found = [w for w in wins if window_matches(w, spec)]  # topmost first
        return next((w for w in found if w.get("foreground")), found[0] if found else None)

    async def _target(self, args: dict[str, Any], *, verb: str,
                      background_ok: bool = False) -> tuple[dict[str, Any] | None, dict[str, int] | None]:
        """The window a command works in -> (window, its screen rectangle). ``expect_window`` must have the focus;
        ``window`` (reads and dry runs only) may be any open window. (None, None) = the whole screen."""
        win = await self._expect(args, verb)
        if win is None and background_ok:
            spec = window_spec(args.get("window"))
            if spec:
                win = await self._find_window(spec)
                if win is None:
                    raise ActionError(f"no open window of {spec}")
                if win.get("minimized"):
                    raise ActionError(f"the {window_label(win)} window is minimized - nothing to read")
        if win is None:
            return None, None
        rect = await self._window_rect(win)
        if rect is None:
            raise ActionError(f"cannot tell where the {window_label(win)} window is on the screen")
        return win, rect

    async def _capture(self, area: dict[str, int] | None, frac: tuple[float, float, float, float] | None = None,
                       monitor: int = 1) -> tuple[Any, dict[str, int]]:
        """A screenshot of ``area`` (screen coordinates: a window or a region of it), else of the monitor cut to
        ``frac``. Returns (image, the screen rectangle the image shows)."""
        if area is not None:
            grab_rect = getattr(self.screen, "grab_rect", None)
            if grab_rect is not None:
                return await asyncio.to_thread(grab_rect, area), dict(area)
            image, mon = await self._grab(monitor)
            return crop_to(image, mon, area)
        image, mon = await self._grab(monitor)
        return (image, mon) if frac is None else crop_to(image, mon, sub_rect(mon, frac))

    async def do_screenshot(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                            cmd: dict[str, Any]) -> dict[str, Any]:
        """The screen, or (1.5) one window / a region of it: ``area`` is the exact screen rectangle the picture shows,
        so picture pixel (px, py) is screen point area.left + px * area.width / width (same for y)."""
        cfg = self.policy.section("screenshot")
        max_w = min(int(args.get("max_width") or cfg.get("max_width") or 1600), 2560)
        frac = parse_region(args.get("region"))
        async with self.gui_lock:
            win, rect = await self._target(args, verb="no screenshot was taken", background_ok=True)
            image, area = await self._capture(sub_rect(rect, frac) if rect else None, frac,
                                              int(args.get("monitor", 1)))
        quality = max(int(cfg.get("jpeg_quality") or 70), 85 if win is not None else 0)  # small UI text stays sharp
        b64, w, h = await asyncio.to_thread(encode_jpeg, image, max_w, quality)
        out = {"image_b64": b64, "width": w, "height": h, "screen_width": image.width,
               "screen_height": image.height, "monitor": area, "area": area, "message": f"{w}x{h} screenshot"}
        if win is not None:
            out["window"] = public_window(win)
            out["message"] += f" of {window_label(win)}"
        return out

    async def _ocr_lines(self, image: Any, targets: list[str] | None = None) -> tuple[list[dict[str, Any]], float]:
        """OCR lines in ``image`` pixels. Wider than 1920 px it is read downscaled first; when a ``targets`` text is
        missing there, again at full resolution (piece by piece - small UI text survives). The OCR engine adds its
        own small-crop passes (:meth:`Ocr.read_targets`)."""
        scale = 1.0
        work = image
        if image.width > 1920:
            from PIL import Image

            scale = image.width / 1920
            work = image.resize((1920, int(image.height / scale)), Image.LANCZOS)
        targets = [str(t) for t in targets or [] if str(t).strip()]
        reader = getattr(self.ocr, "read_targets", None)
        quick = getattr(self.ocr, "read_whole", None) if scale != 1.0 else None
        if reader is None:
            lines = await asyncio.to_thread(self.ocr.read, work)
        elif quick is not None:  # downscaled: one quick look; the pieces are read at full resolution below
            lines = await asyncio.to_thread(quick, work)
        else:
            lines = await asyncio.to_thread(reader, work, targets)
        if scale != 1.0:
            for line in lines:
                line["box"] = [int(v * scale) for v in line["box"]]
            if reader is not None and targets and not all_found(lines, targets):
                lines = merge_lines(lines, await asyncio.to_thread(reader, image, targets))
        return lines, scale

    async def do_ocr_screen(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                            cmd: dict[str, Any]) -> dict[str, Any]:
        """Read the screen - or one window (``expect_window`` focused / ``window`` any) or a ``region`` of it. With
        ``find`` (texts to look for) the matches come back with their screen position: a read-only "locate"."""
        frac = parse_region(args.get("region"))
        fallback = None
        find = args.get("find")
        targets = [str(t)[:120] for t in ([find] if isinstance(find, str) else find or []) if str(t).strip()][:10]
        absent = [_norm_text(str(t)) for t in args.get("absent") or [] if _norm_text(str(t))][:10]
        min_score = max(0.0, min(1.0, float(args.get("min_score") or 0)))
        deadline = time.monotonic() + max(0.0, min(20.0, float(args.get("wait_s") or 0)))
        await progress("Reading the screen…")
        while True:  # with wait_s: read again until a ``find`` text is there and no ``absent`` text (one command)
            async with self.gui_lock:
                win, rect = await self._target(args, verb="nothing was read", background_ok=True)
                image, area = await self._capture(sub_rect(rect, frac) if rect else None, frac,
                                                  int(args.get("monitor", 1)))
            lines, _ = await self._ocr_lines(image, targets)
            scoped = rect is not None or frac is not None or bool(targets)
            if scoped:  # boxes in screen coordinates
                for line in lines:
                    line["box"] = screen_box(line["box"], area, image.width, image.height)
            # the region missed (last look): the whole window once - never for a check with ``absent`` texts (a
            # "the message is in the input box" check must not pass on the same text elsewhere in the window)
            if targets and not absent and frac is not None and rect is not None and not any(
                    (find_text(lines, want, exact=bool(args.get("exact")))[0] or {}).get("score", 0) >= min_score
                    for want in targets) and (time.monotonic() >= deadline or cancel.is_set()):
                async with self.gui_lock:
                    image, area = await self._capture(rect)
                lines, _ = await self._ocr_lines(image, targets)
                for line in lines:
                    line["box"] = screen_box(line["box"], area, image.width, image.height)
                fallback = "window"
            matches = []
            for want in targets:
                pick, _found = find_text(lines, want, exact=bool(args.get("exact")))
                if pick is not None:
                    matches.append({"find": want, "text": pick["text"], "score": pick["score"], "x": pick["x"],
                                    "y": pick["y"], "box": pick["box"]})
            blocked = [ln["text"] for ln in lines if any(a in _norm_text(ln["text"]) for a in absent)]
            found = any(m["score"] >= min_score for m in matches) and not blocked
            if not targets or found or time.monotonic() >= deadline or cancel.is_set():
                break
            await asyncio.sleep(0.6)
        limit = int(args.get("limit") or 150)
        out: dict[str, Any] = {"lines": lines[:limit], "width": image.width, "height": image.height,
                               "monitor": area, "message": f"{len(lines)} text lines"}
        if scoped:
            out["coords"] = "screen"
            out["area"] = area
        if win is not None:
            out["window"] = public_window(win)
        if fallback and matches:
            out["fallback"] = fallback
        if targets:
            out.update(matches=matches, found=found, blocked=blocked[:5])
            out["message"] = f"found {len(matches)} of {len(targets)}" + (
                f": “{matches[0]['text'][:40]}”" if matches else "") + (
                f" (still showing “{blocked[0][:40]}”)" if blocked else "")
        return out

    async def do_click_text(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                            cmd: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("text") or "").strip()
        if not target:
            raise Refused("nothing to click")
        dry = bool(args.get("dry_run"))
        if not dry and window_spec(args.get("window")) and not window_spec(args.get("expect_window")):
            args = {**args, "expect_window": args["window"]}  # a real click only lands in the focused window
        frac = parse_region(args.get("region"))
        await progress(f"Looking for “{target[:60]}” on the screen…")
        async with self.gui_lock:
            win, rect = await self._target(args, verb="nothing was clicked", background_ok=dry)
            image, area = await self._capture(sub_rect(rect, frac) if rect else None, frac)
            lines, _ = await self._ocr_lines(image, [target])
            pick, candidates = find_text(lines, target, nth=int(args.get("nth") or 1), exact=bool(args.get("exact")))
            where = (f" in {'the ' + str(args.get('region')) + ' of ' if frac else ''}{window_label(win)}"
                     if win is not None else (f" in the {args.get('region')} of the screen" if frac else ""))
            if pick is None:
                seen = ", ".join(f"“{c['text'][:30]}”" for c in candidates) or ", ".join(
                    f"“{ln['text'][:30]}”" for ln in lines[:8])
                raise ActionError(f"“{target}” is not on the screen{where} (saw: {seen or 'no text'})")
            x, y = to_screen(pick["x"], pick["y"], area, image.width, image.height)
            shown = [{**c, "x": to_screen(c["x"], c["y"], area, image.width, image.height)[0],
                      "y": to_screen(c["x"], c["y"], area, image.width, image.height)[1],
                      "box": screen_box(c["box"], area, image.width, image.height)} for c in candidates]
            extra: dict[str, Any] = {"box": screen_box(pick["box"], area, image.width, image.height)}
            if win is not None:
                extra["window"] = public_window(win)
            if rect is not None or frac is not None:
                extra["area"] = area
            if dry:
                return {"matched": pick["text"], "score": pick["score"], "x": x, "y": y, "dry_run": True,
                        "candidates": shown, **extra,
                        "message": f"found “{pick['text'][:60]}” at ({x}, {y}){where}"}
            if ai_unapproved(cmd) and sensitive_text(pick.get("target") or pick["text"]):
                # the server only saw the requested text: "Sen" or a typo still lands on "Send"
                raise Refused(f"the text on the screen is “{pick['text'][:60]}” - clicking it {NEEDS_APPROVAL} "
                              "(ask for exactly that text)")
            if win is not None:
                await self._expect(args, "nothing was clicked")  # still the same window right before the click
                if not inside(rect, x, y):
                    raise Refused(f"({x}, {y}) lies outside the {window_label(win)} window - nothing was clicked")
            await progress(f"Clicking “{pick['text'][:60]}”…")
            await asyncio.to_thread(self.gui.click, x, y, str(args.get("button") or "left"),
                                    2 if args.get("double") else 1)
        return {"matched": pick["text"], "score": pick["score"], "x": x, "y": y, "candidates": shown, **extra,
                "message": f"clicked “{pick['text'][:60]}”{where}"}

    # ------------------------------------------------------------------ elements: UI Automation first, then OCR
    def _uia_ok(self, win: dict[str, Any] | None) -> bool:
        """UI Automation can look into this window (Windows, the package installed, a real window handle)."""
        wid = (win or {}).get("id")
        if not isinstance(wid, int) or isinstance(wid, bool) or not self.uia.available():
            return False
        has_window = getattr(self.uia, "has_window", None)
        return bool(has_window(wid)) if has_window is not None else True

    async def _uia_nodes(self, q: ElementQuery, win: dict[str, Any],
                         rect: dict[str, int] | None) -> list[dict[str, Any]]:
        """The window's elements; a Chromium window that has only just started to build them is given a moment."""
        wid = int(win["id"])
        nodes = await self.uia.snapshot(wid, rect)
        if wid in self._uia_awake or not str(win.get("class") or "").lower().startswith("chrome_widgetwin"):
            return nodes
        self._uia_awake.add(wid)
        for pause in UIA_WAKE_PAUSES:
            if len(nodes) >= UIA_WAKE_NODES or rank_uia(nodes, q, None, rect):
                break
            await asyncio.sleep(pause)
            again = await self.uia.snapshot(wid, rect)
            if len(again) < len(nodes) or (nodes and len(again) == len(nodes)):
                break  # nothing more is coming
            nodes = again
        return nodes

    async def _locate(self, q: ElementQuery, *, win: dict[str, Any] | None, rect: dict[str, int] | None,
                      frac: tuple[float, float, float, float] | None, outline: bool = False, use_ocr: bool = True,
                      monitor: int = 1) -> dict[str, Any]:
        """Candidates for ``q`` (best first): UIA elements of the window -> OCR text of the region -> the whole window
        when a region missed (candidates marked ``fallback: "window"``). The caller holds the GUI lock."""
        area = sub_rect(rect, frac) if (rect is not None and frac is not None) else rect
        nodes: list[dict[str, Any]] = []
        used_uia = False
        if self._uia_ok(win):
            nodes = await self._uia_nodes(q, win, rect)  # type: ignore[arg-type]
            used_uia = True
        cands = rank_uia(nodes, q, area, rect) if nodes else []
        fallback = None
        if not cands and nodes and frac is not None:
            cands = rank_uia(nodes, q, None, rect)
            fallback = "window" if cands else None
        lines: list[dict[str, Any]] = []
        need_ocr = use_ocr and bool(q.name) and not cands
        if (need_ocr or (outline and use_ocr)) and self.screen.available() and self.ocr.available():
            image, shown = await self._capture(area, frac, monitor)
            # looked for only when UIA found nothing; for the outline alone one quick look is enough
            lines, _ = await self._ocr_lines(image, [q.name] if need_ocr else None)
            for line in lines:
                line["box"] = screen_box(line["box"], shown, image.width, image.height)
            if need_ocr:
                cands = rank_ocr(lines, q)
                if not cands and frac is not None and rect is not None:
                    whole, whole_area = await self._capture(rect)
                    whole_lines, _ = await self._ocr_lines(whole, [q.name])
                    for line in whole_lines:
                        line["box"] = screen_box(line["box"], whole_area, whole.width, whole.height)
                    cands = rank_ocr(whole_lines, q)
                    fallback = "window" if cands else None
        if fallback:
            for cand in cands:
                cand["fallback"] = fallback
        return {"candidates": cands, "nodes": nodes, "lines": lines, "uia": used_uia}

    async def _element_window(self, args: dict[str, Any], *, verb: str,
                              background_ok: bool) -> tuple[dict[str, Any] | None, dict[str, int] | None]:
        """The window of an element action; reads without a window name use the one that has the focus."""
        win, rect = await self._target(args, verb=verb, background_ok=background_ok)
        if win is None and background_ok:
            fg = await self._focused()
            if fg.get("title") or fg.get("process"):
                win, rect = fg, await self._window_rect(fg)
        return win, rect

    async def do_find_element(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        """Read-only: where a button / input / text is - by its name, placeholder, automation id or visible text,
        never by a fixed position. Nothing is focused, clicked or typed. ``outline`` adds the window's usable
        elements and its OCR text lines (what the app's planner looks at)."""
        q = element_query(args)
        want_outline = bool(args.get("outline"))
        if not (q.name or q.automation_id or q.role != "any" or want_outline):
            raise Refused("say what to look for: name, automation_id or control_type")
        frac = parse_region(args.get("region"))
        use_ocr = args.get("ocr") is not False
        limit = max(1, min(20, int(args.get("limit") or 8)))
        deadline = time.monotonic() + max(0.0, min(20.0, float(args.get("wait_s") or 0)))
        await progress(f"Looking for “{q.label()[:60]}”…")
        while True:
            async with self.gui_lock:
                win, rect = await self._element_window(args, verb="nothing was read", background_ok=True)
                found = await self._locate(q, win=win, rect=rect, frac=frac, outline=want_outline, use_ocr=use_ocr,
                                           monitor=int(args.get("monitor", 1)))
            if not (q.name or q.automation_id or q.role != "any"):
                break  # an outline only
            if found["candidates"] or time.monotonic() >= deadline or cancel.is_set():
                break
            await asyncio.sleep(0.6)
        cands = [public_candidate(c) for c in found["candidates"][:limit]]
        where = f" in {window_label(win)}" if win else ""
        out: dict[str, Any] = {"found": bool(cands), "best": cands[0] if cands else None, "candidates": cands,
                               "window": public_window(win) if win else None, "uia": found["uia"],
                               "focused_element": _focused_node(found["nodes"])}
        if want_outline:
            part = sub_rect(rect, frac) if rect is not None and frac is not None else rect
            out["outline"] = outline_of(found["nodes"], part)
            out["lines"] = [{"text": ln["text"], "score": ln["score"], "box": ln["box"]} for ln in found["lines"][:120]]
        best = cands[0] if cands else None
        out["message"] = (f"found “{best['name'][:60]}” ({best['source']}, {best['role']}) at ({best['x']}, "
                          f"{best['y']}){where}" if best else
                          (f"“{q.label()[:60]}” is not{where or ' on the screen'}" if q.label() != "any"
                           else f"outline of{where or ' the screen'}"))
        return out

    async def do_click_element(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                               cmd: dict[str, Any]) -> dict[str, Any]:
        """Click a button / tab / input found by name (UI Automation first: Invoke for buttons, SetFocus for inputs;
        else a click on its OCR text) - only in the ``expect_window`` app, with the AI click rules of click_text."""
        q = element_query(args)
        if not (q.name or q.automation_id):
            raise Refused("say what to click: name or automation_id")
        dry = bool(args.get("dry_run"))
        if not dry and not window_spec(args.get("expect_window")):
            raise Refused("click_element needs expect_window (the app whose window must have the focus)")
        button = str(args.get("button") or "left")
        if button not in ("left", "right", "middle"):
            raise Refused("button must be left, right or middle")
        double = bool(args.get("double"))
        nth = max(1, min(20, int(args.get("nth") or 1)))
        frac = parse_region(args.get("region"))
        await progress(f"Looking for “{q.label()[:60]}”…")
        async with self.gui_lock:
            win, rect = await self._element_window(args, verb="nothing was clicked", background_ok=dry)
            found = await self._locate(q, win=win, rect=rect, frac=frac)
            cands = found["candidates"]
            where = f" in {window_label(win)}" if win else ""
            if len(cands) < nth:
                seen = ", ".join(f"“{c['name'][:30]}”" for c in cands[:5]) or ", ".join(
                    f"“{ln['text'][:30]}”" for ln in found["lines"][:8])
                raise ActionError(f"“{q.label()[:60]}” is not{where or ' on the screen'} (saw: {seen or 'no match'})")
            pick = cands[nth - 1]
            label = str(pick.get("target") or pick["name"] or pick.get("placeholder") or "")
            extra: dict[str, Any] = {"matched": pick["name"], "source": pick["source"], "role": pick["role"],
                                     "x": pick["x"], "y": pick["y"], "box": pick["box"],
                                     "confidence": pick["confidence"],
                                     "window": public_window(win) if win else None}
            if pick.get("fallback"):
                extra["fallback"] = pick["fallback"]
            if dry:
                return {**extra, "method": "dry_run", "dry_run": True,
                        "candidates": [public_candidate(c) for c in cands[:5]],
                        "message": f"found “{label[:60]}” at ({pick['x']}, {pick['y']}){where}"}
            if ai_unapproved(cmd) and (sensitive_text(label) or sensitive_text(pick["name"])):
                raise Refused(f"the element is “{label[:60]}” - clicking it {NEEDS_APPROVAL} (ask for exactly that "
                              "text)")
            await self._expect(args, "nothing was clicked")  # still the same window right before acting
            method = "click"
            ref = pick.get("ref")
            if pick["source"] == "uia" and ref is not None and button == "left" and not double:
                if pick["role"] in TEXT_INPUT_ROLES:
                    method = "focus" if await self.uia.focus(ref) else "click"
                elif pick.get("invoke"):
                    await progress(f"Pressing “{label[:60]}”…")
                    method = "invoke" if await self.uia.invoke(ref) else "click"
            if method == "click":
                if rect is not None and not inside(rect, pick["x"], pick["y"]):
                    raise Refused(f"({pick['x']}, {pick['y']}) lies outside the {window_label(win)} window - nothing "
                                  "was clicked")
                await progress(f"Clicking “{label[:60]}”…")
                await asyncio.to_thread(self.gui.click, pick["x"], pick["y"], button, 2 if double else 1)
        verb = {"invoke": "pressed", "focus": "put the cursor into", "click": "clicked"}[method]
        return {**extra, "method": method, "message": f"{verb} “{label[:60]}”{where}"}

    async def do_set_text(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                          cmd: dict[str, Any]) -> dict[str, Any]:
        """Put text into an input found by name / placeholder / automation id (or the focused one) of the
        ``expect_window`` app: the cursor must be confirmed in that field first - Ctrl+A ("replace") is never
        pressed anywhere else (in a code editor it would select the whole file)."""
        text = str(args.get("text") or "")
        limit = int(self.policy.section("typing").get("max_chars") or 2000)
        if not text or len(text) > limit:
            raise Refused(f"text must be 1-{limit} characters")
        if SHELL_DANGER_RE.search(text):
            raise Refused("the text looks like a destructive shell command (no arbitrary shell on this device)")
        spec = window_spec(args.get("expect_window"))
        if not spec:
            raise Refused("set_text needs expect_window (the app whose window must have the focus)")
        mode = str(args.get("mode") or "replace")
        if mode not in ("replace", "append"):
            raise Refused("mode must be replace or append")
        q = element_query(args, editable=True)
        targeted = bool(q.name or q.automation_id or q.role != "any")
        if not targeted and mode == "replace":  # the focused element may be a code editor: never Ctrl+A there
            raise Refused("say which field to replace the text of (name, placeholder or automation_id) - without "
                          "one, set_text only adds text at the cursor (mode append)")
        frac = parse_region(args.get("region"))
        async with self.gui_lock:
            fg = await self._expect(args, "nothing was typed") or {}
            if is_terminal(fg) and not self.policy.section("typing").get("allow_terminals"):
                raise Refused(f"typing into {window_label(fg)} (a terminal / command box) is not allowed by this "
                              "device's policy")
            rect = await self._window_rect(fg)
            where = window_label(fg)
            field: dict[str, Any] | None = None
            if targeted:
                await progress(f"Looking for the field “{q.label()[:60]}” in {where}…")
                found = await self._locate(q, win=fg, rect=rect, frac=frac)
                if not found["candidates"]:
                    raise ActionError(f"no field “{q.label()[:60]}” in {where} - nothing was typed")
                field = found["candidates"][0]
            elif self._uia_ok(fg):
                node = await self.uia.focused(int(fg["id"]))
                if node is not None:
                    field = (rank_uia([node], ElementQuery(min_score=0.0)) or [None])[0]
            if field is not None and not self.policy.section("typing").get("allow_terminals") and \
                    TERMINAL_FIELD_RE.search(f"{field.get('class') or ''} {field['name']}"):
                raise Refused(f"“{field['name'][:60] or 'that field'}” is a terminal inside {where} - typing there is "
                              "not allowed by this device's policy")
            if field is not None and not targeted and CODE_EDITOR_RE.search(f"{field.get('class') or ''} "
                                                                            f"{field['name']}"):
                raise Refused(f"the cursor is in the code editor of {where} - name the field to type into; nothing "
                              "was typed")
            ref = field.get("ref") if field else None
            confirmed, uia_checked = False, False
            if field is not None and field["source"] == "uia" and ref is not None:
                uia_checked = True
                confirmed = await self.uia.has_focus(ref) or await self.uia.focus(ref)
                if not confirmed and (rect is None or inside(rect, field["x"], field["y"])):
                    await asyncio.to_thread(self.gui.click, field["x"], field["y"], "left", 1)
                    await asyncio.sleep(0.15)
                    confirmed = await self.uia.has_focus(ref)
            elif field is not None:  # found by its text (OCR): click it, then ask UIA where the cursor is
                label = str(field.get("target") or field["name"])
                if ai_unapproved(cmd) and sensitive_text(label):
                    raise Refused(f"clicking “{label[:60]}” before typing {NEEDS_APPROVAL}")
                if rect is not None and not inside(rect, field["x"], field["y"]):
                    raise Refused(f"the field lies outside the {where} window - nothing was typed")
                await asyncio.to_thread(self.gui.click, field["x"], field["y"], "left", 1)
                await asyncio.sleep(0.15)
                if self._uia_ok(fg):
                    uia_checked = True
                    node = await self.uia.focused(int(fg["id"]))
                    box = (node or {}).get("box")
                    confirmed = bool(node) and _box_ok(box) and box[0] <= field["x"] <= box[2] and \
                        box[1] <= field["y"] <= box[3]
                    ref = node.get("ref") if node else None
            if not confirmed and (mode == "replace" or uia_checked or not targeted):
                raise Refused(f"could not put the cursor into the field “{q.label()[:60]}” in {where} - nothing was "
                              "typed" if targeted else f"could not tell which field of {where} has the cursor - "
                              "nothing was typed")
            await self._expect(args, "nothing was typed")
            await progress(f"Typing into {where}…")
            method = "keys"
            native = not str(fg.get("class") or "").lower().startswith("chrome_widgetwin")
            if confirmed and mode == "replace" and field is not None and field.get("value_writable") and \
                    field.get("role") == "edit" and native and ref is not None and \
                    await self.uia.set_value(ref, text):
                method = "value"
            else:
                if confirmed and mode == "replace":
                    await asyncio.to_thread(self.gui.hotkey, pyautogui_keys(
                        ["cmd" if self.os == "macos" else "ctrl", "a"], self.os))
                if text.isascii():
                    await asyncio.to_thread(self.gui.write, text, float(args.get("interval") or 0.01))
                else:
                    await asyncio.to_thread(self.gui.paste, text)
                    method = "clipboard"
            after = await self._focused()
            if not window_matches(after, spec):
                raise ActionError(f"the focus moved to {describe_window(after)} while typing - some of the "
                                  f"{len(text)} character(s) may have gone there; Enter was not pressed")
            verified = None
            if ref is not None:
                value = await self.uia.read_value(ref)
                if value is not None:
                    verified = _norm_text(text) in _norm_text(value)
            pressed = False
            if args.get("enter"):
                if ref is not None and uia_checked and not await self.uia.has_focus(ref):
                    raise ActionError("the cursor left the field after typing - Enter was not pressed")
                await asyncio.to_thread(self.gui.press, "enter")
                pressed = True
        target = ({"name": field["name"], "role": field["role"], "source": field["source"],
                   "placeholder": field.get("placeholder") or ""} if field else None)
        shown = f"“{field['name'][:40] or field.get('placeholder', '')[:40]}”" if field else "the focused field"
        return {"typed_chars": len(text), "method": method, "target": target, "verified": verified, "enter": pressed,
                "mode": mode, "window": where, "process": str(fg.get("process") or "")[:80], "expect_window": spec,
                "window_checked": True,
                "message": f"typed {len(text)} character(s) into {shown} in {where}" + (" and pressed Enter"
                                                                                       if pressed else "")}

    async def _not_covered(self, args: dict[str, Any], win: dict[str, Any], x: int, y: int) -> None:
        """Refuse a point where another app's window (a notification, an always-on-top tool) lies over ``win``."""
        at_point = getattr(self.windows, "at_point", None)
        try:
            top = (await asyncio.to_thread(at_point, x, y)) if at_point is not None else {}
        except Exception as exc:  # noqa: BLE001 - the check only adds safety: unknown = not judged
            log.debug("window at point failed: %s", exc)
            return
        if not top or top.get("id") == win.get("id") or (top.get("pid") and top.get("pid") == win.get("pid")):
            return
        if not window_matches(top, window_spec(args.get("expect_window"))):
            raise Refused(f"{describe_window(top)} covers ({x}, {y}) of the {window_label(win)} window - nothing was "
                          "clicked")

    async def do_click_xy(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                          cmd: dict[str, Any]) -> dict[str, Any]:
        x, y = int(args.get("x", -1)), int(args.get("y", -1))
        async with self.gui_lock:
            win, rect = await self._target(args, verb="nothing was clicked")
            if args.get("space") == "screenshot":
                width, height = int(args.get("width") or 0), int(args.get("height") or 0)
                if width <= 0 or height <= 0 or not (0 <= x <= width and 0 <= y <= height):
                    raise Refused("screenshot coordinates need width/height and must lie inside the image")
                _image, mon = await self._grab(1)
                x, y = to_screen(x, y, mon, width, height)
            elif win is None:  # inside a window the window check decides (monitors left of the first are negative)
                w, h = await asyncio.to_thread(self.gui.size)
                if not (0 <= x < w * 4 and 0 <= y < h * 4):
                    raise Refused("coordinates outside the screen")
            if win is not None and not inside(rect, x, y):
                raise Refused(f"({x}, {y}) lies outside the {window_label(win)} window - nothing was clicked")
            if win is not None:
                await self._not_covered(args, win, x, y)
            glide = getattr(self.gui, "move", None) if args.get("glide") else None
            if glide is not None:  # show where the cursor goes, then make sure nothing popped up over the point
                await asyncio.to_thread(glide, x, y)
                if win is not None:
                    await self._expect(args, "nothing was clicked")
                    await self._not_covered(args, win, x, y)
            await asyncio.to_thread(self.gui.click, x, y, str(args.get("button") or "left"),
                                    2 if args.get("double") else 1)
        out: dict[str, Any] = {"x": x, "y": y, "message": f"clicked at ({x}, {y})"}
        if win is not None:
            out["window"] = public_window(win)
        return out

    async def do_type_text(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                           cmd: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "")
        limit = int(self.policy.section("typing").get("max_chars") or 2000)
        if not text or len(text) > limit:
            raise Refused(f"text must be 1-{limit} characters")
        if SHELL_DANGER_RE.search(text):
            raise Refused("the text looks like a destructive shell command (no arbitrary shell on this device)")
        spec = window_spec(args.get("expect_window"))
        if args.get("target"):
            click_args: dict[str, Any] = {"text": args["target"]}
            if spec:
                click_args["expect_window"] = spec  # the field is looked for inside that window only
            await self.do_click_text(click_args, progress, cancel, cmd)
            await asyncio.sleep(0.4)
        async with self.gui_lock:
            fg = await self._expect(args, "nothing was typed") or await self._focused()
            if is_terminal(fg) and not self.policy.section("typing").get("allow_terminals"):
                raise Refused(f"typing into {window_label(fg)} (a terminal / command box) is not allowed by this "
                              "device's policy")
            where = window_label(fg)
            await progress(f"Typing into {where}…")
            method = "keys"
            if text.isascii():
                await asyncio.to_thread(self.gui.write, text, float(args.get("interval") or 0.01))
            else:
                await asyncio.to_thread(self.gui.paste, text)
                method = "clipboard"
            if spec:  # the focus must not have moved while typing - and Enter is never pressed in another window
                after = await self._focused()
                if not window_matches(after, spec):
                    raise ActionError(f"the focus moved to {describe_window(after)} while typing - some of the "
                                      f"{len(text)} character(s) may have gone there; Enter was not pressed")
            if args.get("enter"):
                await asyncio.to_thread(self.gui.press, "enter")
        out = {"typed_chars": len(text), "window": where, "process": str(fg.get("process") or "")[:80],
               "method": method, "enter": bool(args.get("enter")),
               "message": f"typed {len(text)} character(s) into {where}"}
        if spec:
            out["expect_window"] = spec
            out["window_checked"] = True
        return out

    async def do_hotkey(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                        cmd: dict[str, Any]) -> dict[str, Any]:
        keys = normalize_keys(list(args.get("keys") or []))
        if combo_in(keys, DENIED_HOTKEYS, self.os):  # cmd is pressed as ctrl here: cmd+alt+t = ctrl+alt+t
            raise Refused("that key combination opens a command runner and is never pressed")
        async with self.gui_lock:
            fg = await self._expect(args, "no key was pressed") or await self._focused()
            if is_terminal(fg) and not self.policy.section("typing").get("allow_terminals") and \
                    set(keys) & {"enter", "return"}:
                raise Refused("pressing Enter in a terminal is not allowed by this device's policy")
            await asyncio.to_thread(self.gui.hotkey, pyautogui_keys(keys, self.os))
        out: dict[str, Any] = {"keys": keys, "window": window_label(fg), "message": "pressed " + "+".join(keys)}
        if window_spec(args.get("expect_window")):
            out["window_checked"] = True
        return out

    async def do_focus_window(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        """Raise and focus the topmost window of an app (``app``) or with a title (``title``); ``wait_s`` waits for
        it to appear (an app that is still starting)."""
        spec = window_spec(args.get("app") or args.get("title"))
        if not spec:
            raise Refused("say which app or window to bring to the front")
        wait = max(0.0, min(30.0, float(args.get("wait_s") or 0)))
        await progress(f"Bringing {spec} to the front…")
        deadline = time.monotonic() + wait
        while True:
            wins = await asyncio.to_thread(self.windows.list)
            found = [w for w in wins if window_matches(w, spec)]
            if found or time.monotonic() >= deadline or cancel.is_set():
                break
            await asyncio.sleep(0.5)
        if not found:
            names = sorted({window_label(w) for w in wins})[:12]
            raise ActionError(f"no open window of {spec} (open: {', '.join(names) or 'none'})")
        win = next((w for w in found if w.get("foreground")), found[0])
        async with self.gui_lock:
            await asyncio.to_thread(self.windows.focus, win)
            fg = await self._focused()
        if process_key(fg.get("process")) in LOCK_PROCESSES:
            raise ActionError("the screen of this device is locked - unlock it first; nothing was done")
        if not window_matches(fg, spec):
            raise ActionError(f"{window_label(win)} did not come to the front - {describe_window(fg)} still has "
                              "the focus (Windows may block it: click its taskbar button once)")
        shown = public_window({**win, "foreground": True})
        return {"focused": True, "window": shown, "message": f"focused {shown['app']}"}

    async def do_list_windows(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        """Open app windows, topmost first (read-only)."""
        wins = await asyncio.to_thread(self.windows.list)
        limit = max(1, min(60, int(args.get("limit") or 40)))
        items = [public_window(w) for w in wins[:limit]]
        current = next((w for w in items if w.get("foreground")), None)
        return {"windows": items, "count": len(wins), "foreground": current,
                "message": f"{len(wins)} open window(s)" + (f", {current['app']} has the focus" if current else "")}

    async def do_list_processes(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                                cmd: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._processes, str(args.get("sort") or "cpu"), int(args.get("limit") or 25))

    @staticmethod
    def _processes(sort: str, limit: int) -> dict[str, Any]:
        import psutil

        procs = list(psutil.process_iter(["pid", "name", "memory_info"]))  # no username: slow on Windows
        for p in procs:
            with contextlib.suppress(Exception):
                p.cpu_percent(None)
        time.sleep(0.5)
        cores = psutil.cpu_count() or 1
        rows = []
        for p in procs:
            try:
                mem = p.info.get("memory_info")
                rows.append({"pid": p.info["pid"], "name": p.info.get("name") or "?",
                             "cpu": round(p.cpu_percent(None) / cores, 1),
                             "memory_mb": round((mem.rss if mem else 0) / 1048576, 1)})
            except Exception:  # noqa: BLE001,S112 - process exited meanwhile
                continue
        rows.sort(key=lambda r: r["memory_mb" if sort == "memory" else "cpu"], reverse=True)
        return {"processes": rows[:max(1, min(100, limit))], "count": len(rows),
                "message": f"{len(rows)} processes"}

    async def do_system_info(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._system_info)

    def _system_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {"os": os_label(), "platform": platform.platform(), "hostname": socket.gethostname(),
                                "machine": platform.machine(), "python": platform.python_version(),
                                "agent": VERSION, "policy": self.policy.summary()}
        with contextlib.suppress(Exception):
            import psutil

            vm = psutil.virtual_memory()
            info.update({"cpu": platform.processor() or platform.machine(), "cpu_count": psutil.cpu_count(),
                         "cpu_percent": psutil.cpu_percent(interval=0.5), "memory_percent": vm.percent,
                         "memory_total_gb": round(vm.total / 1073741824, 1),
                         "memory_total": f"{vm.total / 1073741824:.1f} GB RAM",
                         "uptime_h": round((time.time() - psutil.boot_time()) / 3600, 1)})
            disks = []
            for part in psutil.disk_partitions(all=False)[:8]:
                with contextlib.suppress(Exception):
                    usage = psutil.disk_usage(part.mountpoint)
                    disks.append({"mount": part.mountpoint, "percent": usage.percent,
                                  "free_gb": round(usage.free / 1073741824, 1),
                                  "total_gb": round(usage.total / 1073741824, 1)})
            info["disks"] = disks
            battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
            if battery is not None:
                info["battery"] = {"percent": battery.percent, "plugged": bool(battery.power_plugged)}
        with contextlib.suppress(Exception):
            if self.gui.available():
                w, h = self.gui.size()
                info["screen"] = {"w": w, "h": h}
        info["message"] = f"{info['os']} · {info.get('memory_total', '')}".strip(" ·")
        return info

    async def do_network_info(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        """Read-only: the fixed commands of :func:`network_plan` (``args`` are ignored on purpose)."""
        await progress("Reading the network configuration…")
        outputs: list[tuple[str, str | None, str]] = []
        for argv in network_plan(self.os):
            title = " ".join([re.sub(r"\.exe$", "", ntpath.basename(argv[0].replace("/", "\\")), flags=re.I),
                              *argv[1:]])
            try:
                rc, out, err = await asyncio.to_thread(self._run_console, argv)
            except (OSError, subprocess.SubprocessError) as exc:
                outputs.append((title, None, str(exc)))
                continue
            outputs.append((title, out if (rc == 0 or out.strip()) else None, err))
        if not any(out for _title, out, _err in outputs):
            reason = next((err.strip() for _t, _o, err in outputs if err.strip()), "no output")
            raise ActionError(f"could not read the network configuration: {reason[:300]}")
        text = cap_text(redact_secrets("\n\n".join(
            f"$ {title}\n{out.strip() if out is not None else '(failed: ' + err.strip()[:200] + ')'}"
            for title, out, err in outputs)))
        found = {title: out or "" for title, out, _err in outputs}
        hostname, dns = socket.gethostname(), []
        if self.os == "windows":
            hostname, adapters = parse_ipconfig(next(iter(found.values()), ""))
            hostname = hostname or socket.gethostname()
        elif self.os == "macos":
            adapters, dns = parse_ifconfig(found.get("ifconfig", ""), found.get("netstat -rn", "")), \
                read_resolv_conf()
        else:
            adapters, dns = parse_ip_addr(found.get("ip addr", ""), found.get("ip route", "")), read_resolv_conf()
        return {"command": "; ".join(t for t, _o, _e in outputs), "hostname": hostname[:120], "adapters": adapters[:16],
                "dns": dns, "text": text, "message": network_digest(hostname, adapters, dns)}

    def _run_console(self, argv: list[str]) -> tuple[int, str, str]:
        run_text = getattr(self.runner, "run_text", None)
        if self.os == "windows" and run_text is not None:
            return run_text(argv, timeout=30, encoding=console_encoding(self.os))
        return self.runner.run(argv, timeout=30)

    async def do_system_logs(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        n = max(1, min(200, int(args.get("lines") or 60)))
        if args.get("source") == "agent":
            return {"source": "agent", "lines": list(self.log_lines)[-n:]}
        argv = system_log_plan(self.os, n)
        await progress("Reading the system log…")
        try:
            rc, out, err = await asyncio.to_thread(self.runner.run, argv, timeout=45)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ActionError(f"could not read the system log: {exc}") from exc
        if rc != 0 and not out:
            raise ActionError(f"could not read the system log: {err.strip()[:300]}")
        lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
        return {"source": "system", "lines": lines[-n * 4:] if self.os == "windows" else lines[-n:],
                "message": f"{len(lines)} log lines"}

    async def do_run_console(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        """One allow-listed console command (:data:`CONSOLE_COMMANDS`, policy ``console``) -> its output + exit code.
        Elevated runs (sfc, DISM, chkdsk, or ``elevated``) need the app's approval AND the UAC prompt on this PC."""
        cfg = self.policy.section("console")
        if not cfg.get("enabled"):
            raise Refused("console commands are disabled in this device's policy (policy.json: console.enabled)")
        if self.os != "windows":
            raise Refused("console commands (run_console) are only available on Windows")
        extra = args.get("args") if isinstance(args.get("args"), list) else []
        try:
            parsed = parse_console([str(args.get("program") or ""), *[str(a) for a in extra]])
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        if parsed["program"] not in {str(p).lower() for p in cfg.get("allowed") or []}:
            raise Refused(f"{parsed['program']} is not in console.allowed of this device's policy")
        elevated = bool(args.get("elevated")) or parsed["admin"]
        if (elevated or parsed["maintenance"]) and cmd.get("approved") is not True:
            raise Refused(f"running “{parsed['label']}”{' as administrator' if elevated else ''} {NEEDS_APPROVAL}")
        if elevated and not cfg.get("allow_elevated", True):
            raise Refused("elevated console commands are disabled in this device's policy (console.allow_elevated)")
        limit = max(5, int(cfg.get("max_timeout_s") or 2700))
        timeout = max(5, min(int(args.get("timeout_s") or parsed["timeout_s"]), limit))
        max_chars = max(1, int(cfg.get("max_output_kb") or 256)) * 1024
        if elevated:
            await progress(f"Running {parsed['label']} as administrator - approve the Windows UAC prompt on this PC "
                           f"(up to {timeout // 60 or 1} min)…")
            rc, data = await asyncio.to_thread(self._console_elevated, parsed, timeout)
        else:
            await progress(f"Running {parsed['label']}…")
            try:
                rc, data = await asyncio.to_thread(self.runner.run_bytes, console_argv(parsed), timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise ActionError(f"{parsed['label']} did not finish within {timeout} s (stopped)") from exc
            except OSError as exc:
                raise ActionError(f"could not start {parsed['program']}: {exc}") from exc
        text = redact_secrets(decode_console(data, console_encoding(self.os)))
        truncated = len(text) > max_chars
        text = cap_text(text, max_chars, 1000)
        return {"command": parsed["label"], "program": parsed["program"], "exit_code": rc, "elevated": elevated,
                "text": text, "truncated": truncated,
                "message": f"{parsed['label']} finished with exit code {rc}"}

    def _console_elevated(self, parsed: dict[str, Any], timeout: int) -> tuple[int, bytes]:
        import tempfile

        fd, out_file = tempfile.mkstemp(prefix="elvin-console-", suffix=".txt")
        os.close(fd)
        try:
            argv, env = elevated_plan(parsed, out_file)
            try:
                rc, err = self.runner.run_elevated(argv, env=env, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise ActionError(f"{parsed['label']} did not finish within {timeout} s (or the UAC prompt was not "
                                  "answered)") from exc
            except OSError as exc:
                raise ActionError(f"could not start an elevated {parsed['program']}: {exc}") from exc
            with open(out_file, "rb") as fh:
                data = fh.read()
            if rc != 0 and not data.strip() and re.search(r"cancel|abgebrochen|annul", err, re.I):
                raise ActionError(f"the Windows UAC prompt for {parsed['label']} was declined on this PC - nothing ran")
            if rc != 0 and not data.strip() and err.strip():
                raise ActionError(f"{parsed['label']} could not run as administrator: {err.strip()[:300]}")
            return rc, data
        finally:
            with contextlib.suppress(OSError):
                os.remove(out_file)

    async def do_notify(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                        cmd: dict[str, Any]) -> dict[str, Any]:
        title = str(args.get("title") or "Elvin Ace")[:80]
        message = str(args.get("message") or "")[:300]
        if not message:
            raise Refused("empty notification")
        argv, extra_env = notify_plan(self.os, title, message)
        env = {**os.environ, **extra_env} if extra_env else None
        try:
            rc, _out, err = await asyncio.to_thread(self.runner.run, argv, timeout=30, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ActionError(f"notification failed: {exc}") from exc
        if rc != 0:
            raise ActionError(f"notification failed: {err.strip()[:200]}")
        return {"message": f"notification shown: {title}"}

    async def do_power(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                       cmd: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "")
        cfg = self.policy.section("power")
        if action not in (cfg.get("actions") or []):
            raise Refused(f"power action {action!r} is not allowed by this device's policy")
        window = 0 if action == "lock" else int(args.get("delay_s") if args.get("delay_s") is not None
                                                else cfg.get("cancel_window_s", 30))
        if self.os == "windows" and action in ("shutdown", "restart"):
            plan = power_plan(self.os, action, window)
            await progress(f"{action.title()} in {window} s - cancel with 'shutdown /a' or from the app")
            rc, _out, err = await asyncio.to_thread(self.runner.run, plan[0], timeout=20)
            if rc != 0:
                raise ActionError(f"{action} failed: {err.strip()[:200]}")
            self.scheduled_shutdown[int(cmd.get("id") or 0)] = True
            return {"scheduled": True, "cancel_window_s": window, "message": f"{action} scheduled in {window} s"}
        if window:
            await progress(f"{action.title()} in {window} s - cancel it from the app")
            with contextlib.suppress(Exception):
                argv, extra_env = notify_plan(self.os, "Elvin Ace", f"{action.title()} in {window} seconds "
                                                                    "(cancel from the Elvin Ace app)")
                await asyncio.to_thread(self.runner.run, argv, timeout=15,
                                        env={**os.environ, **extra_env} if extra_env else None)
            try:
                await asyncio.wait_for(cancel.wait(), timeout=window)
                return {"_cancelled": True, "message": f"{action} cancelled during the countdown"}
            except asyncio.TimeoutError:  # noqa: UP041 - distinct class on Python 3.9/3.10
                pass
        plan = power_plan(self.os, action, 0)

        async def after() -> None:  # runs after the result was sent (the device may sleep / power off)
            await asyncio.sleep(1.0)
            for argv in plan:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self.runner.run, argv, timeout=30)

        return {"message": f"{action} now", "_after": after}

    async def cancel_power(self, command_id: int) -> bool:
        if self.scheduled_shutdown.pop(command_id, False) and self.os == "windows":
            rc, _o, _e = await asyncio.to_thread(self.runner.run, ["shutdown", "/a"], timeout=15)
            return rc == 0
        return False

    async def do_kill_process(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                              cmd: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._kill, args)

    @staticmethod
    def _kill(args: dict[str, Any]) -> dict[str, Any]:
        import psutil

        targets = []
        if args.get("pid"):
            try:
                targets = [psutil.Process(int(args["pid"]))]
            except psutil.NoSuchProcess as exc:
                raise ActionError(f"no process {args['pid']}") from exc
        elif args.get("name"):
            want = str(args["name"]).lower()
            targets = [p for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() in
                       (want, want + ".exe")]
        if not targets:
            raise ActionError("no matching process")
        stopped = []
        for proc in targets[:10]:
            name = (proc.name() or "").lower()
            if proc.pid <= 4 or proc.pid == os.getpid() or name in PROTECTED_PROCESSES:
                raise Refused(f"{proc.name()} (pid {proc.pid}) is a protected system process")
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except psutil.TimeoutExpired:
                proc.kill()
            stopped.append({"pid": proc.pid, "name": proc.name() if proc.is_running() else name})
        return {"stopped": stopped, "message": f"stopped {len(stopped)} process(es)"}

    async def do_claude_code(self, args: dict[str, Any], progress: Progress, cancel: asyncio.Event,
                             cmd: dict[str, Any]) -> dict[str, Any]:
        cfg = self.policy.section("claude_code")
        ok, folder = self.policy.folder_allowed(str(args.get("folder") or ""))
        if not ok:
            raise Refused(folder)
        if not await asyncio.to_thread(os.path.isdir, folder):
            raise ActionError(f"folder does not exist: {folder}")
        instruction = str(args.get("instruction") or "").strip()
        if not instruction:
            raise Refused("empty instruction")
        binary = self.claude_binary()
        if not binary:
            raise ActionError("Claude Code CLI not found (install it, or set claude_code.binary in policy.json)")
        argv = claude_argv(binary, cfg)
        timeout = max(30, min(int(args.get("timeout_s") or 900), int(cfg.get("max_timeout_s") or 1800)))
        await progress(f"Starting Claude Code in {folder}…")
        return await run_claude(argv, folder, instruction, timeout, progress, cancel)


async def _no_progress(message: str, level: str = "info") -> None:
    return None


CLAUDE_PROMPT = ("Carry out the task described in the input below. Work only inside the current folder. "
                 "Never delete files unless the task explicitly asks for it.")


def claude_argv(binary: str, cfg: dict[str, Any]) -> list[str]:
    """Fixed arguments only: the user's instruction is sent on stdin (never re-parsed by a shell or cmd.exe)."""
    mode = str(cfg.get("permission_mode") or "dontAsk")
    if mode not in PERMISSION_MODES:
        raise Refused(f"claude_code.permission_mode {mode!r} is not allowed (bypassPermissions is never used)")
    argv = [binary, "-p", CLAUDE_PROMPT, "--output-format", "stream-json", "--verbose", "--permission-mode", mode,
            "--max-turns", str(max(1, min(200, int(cfg.get("max_turns") or 30))))]
    tools = [str(t) for t in cfg.get("allowed_tools") or []]
    bad = [t for t in tools if not TOOL_RULE_RE.match(t)]
    if bad:
        raise Refused(f"invalid claude_code.allowed_tools entries: {bad}")
    if tools:
        argv += ["--allowedTools", ",".join(tools)]
    if cfg.get("bare"):
        argv.append("--bare")
    return argv


def describe_claude_event(event: dict[str, Any]) -> list[str]:
    """Human progress lines from one stream-json event."""
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        return [f"Claude Code started (model {event.get('model', '?')})"]
    if kind == "assistant":
        lines = []
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text") or "").strip():
                lines.append("Claude: " + " ".join(str(block["text"]).split())[:300])
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                target = inp.get("file_path") or inp.get("path") or inp.get("pattern") or inp.get("command") or ""
                lines.append(f"Tool: {block.get('name')} {str(target)[:120]}".rstrip())
        return lines
    return []


async def run_claude(argv: list[str], folder: str, instruction: str, timeout: float, progress: Progress,
                     cancel: asyncio.Event) -> dict[str, Any]:
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(*argv, cwd=folder, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                **_no_window())
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(instruction.encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()
    tail: deque = deque(maxlen=200)
    final: dict[str, Any] = {}

    async def pump() -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                tail.append(line[:500])
                await progress(line[:300])
                continue
            if isinstance(event, dict):
                if event.get("type") == "result":
                    final.update(event)
                for text in describe_claude_event(event):
                    tail.append(text)
                    await progress(text)

    errors: deque = deque(maxlen=60)

    async def pump_err() -> None:  # drained concurrently: a full stderr pipe would stall the process
        assert proc.stderr is not None
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                return
            errors.append(raw.decode("utf-8", errors="replace").rstrip()[:300])

    err_task = asyncio.ensure_future(pump_err())
    pump_task = asyncio.ensure_future(pump())
    cancel_task = asyncio.ensure_future(cancel.wait())
    done, _pending = await asyncio.wait({pump_task, cancel_task}, timeout=timeout,
                                        return_when=asyncio.FIRST_COMPLETED)
    stopped = None
    if pump_task not in done:
        stopped = "cancelled" if cancel_task in done else f"timed out after {int(timeout)} s"
        _kill_tree(proc.pid)
        pump_task.cancel()
    cancel_task.cancel()
    try:
        await asyncio.wait_for(proc.wait(), timeout=15)
    except asyncio.TimeoutError:  # noqa: UP041 - distinct class on Python 3.9/3.10
        _kill_tree(proc.pid)
    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
        await asyncio.wait_for(err_task, timeout=5)
    err = "\n".join(errors)[-2000:]
    if stopped:
        if stopped == "cancelled":
            return {"_cancelled": True, "message": "Claude Code was cancelled", "tail": list(tail)}
        raise ActionError(f"Claude Code {stopped}")
    is_error = bool(final.get("is_error")) or proc.returncode != 0
    result = {"exit_code": proc.returncode, "result": str(final.get("result") or "")[:20000],
              "is_error": is_error, "subtype": final.get("subtype"), "num_turns": final.get("num_turns"),
              "cost_usd": final.get("total_cost_usd"), "session_id": final.get("session_id"),
              "duration_s": round(time.monotonic() - started, 1), "tail": list(tail)[-60:]}
    if is_error:
        raise ActionError((result["result"] or err.strip() or f"Claude Code exited with {proc.returncode}")[:2000])
    result["message"] = "Claude Code finished"
    return result


def _kill_tree(pid: int) -> None:
    try:
        import psutil

        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            with contextlib.suppress(Exception):
                child.kill()
        parent.kill()
    except Exception:  # noqa: BLE001 - already gone, or psutil missing
        with contextlib.suppress(Exception):
            os.kill(pid, signal.SIGTERM)


# =============================================================================== pairing + connection
def local_addresses() -> list[str]:
    """This computer's own IP addresses. The app matches them with the address of the browser you chat from, so
    "this device" in the chat finds this agent even when the browser and the agent use different addresses."""
    found: list[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.append(str(info[4][0]))
    for family, probe in ((socket.AF_INET, ("192.0.2.1", 9)), (socket.AF_INET6, ("2001:db8::1", 9))):
        with contextlib.suppress(OSError), socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect(probe)  # documentation address: no packet is sent, only the route is looked up
            found.append(str(sock.getsockname()[0]))
    out: list[str] = []
    for value in found:
        try:
            addr = ipaddress.ip_address(value.split("%", 1)[0])
        except ValueError:
            continue
        if not (addr.is_loopback or addr.is_unspecified) and str(addr) not in out:
            out.append(str(addr))
    return out[:16]


def agent_features(dispatcher: Dispatcher) -> list[str]:
    """:data:`FEATURES` plus ``uia`` when Windows UI Automation can be used here and ``android`` when adb is installed
    (checked lazily)."""
    found = list(FEATURES)
    with contextlib.suppress(Exception):
        if dispatcher.uia.available():
            found.append("uia")
    with contextlib.suppress(Exception):
        if dispatcher.adb.available():
            found.append("android")
    return found


def system_hello(dispatcher: Dispatcher) -> dict[str, Any]:
    info: dict[str, Any] = {"version": VERSION, "python": platform.python_version(), "platform": platform.platform(),
                            "policy": dispatcher.policy.summary(), "addresses": local_addresses(),
                            "features": agent_features(dispatcher)}
    with contextlib.suppress(Exception):
        if dispatcher.gui.available():
            w, h = dispatcher.gui.size()
            info["screen"] = {"w": w, "h": h}
    return {"os": os_label(), "hostname": socket.gethostname(), "capabilities": dispatcher.capabilities(),
            "info": info}


def watch_parent(pid: int, interval: float = 3.0) -> bool:
    """Exit when process ``pid`` is gone: the Elvin Ace server runs "This PC" as its child, and an agent must never
    keep controlling the desktop after its server stopped (or crashed). The parent's start time is compared too, so a
    reused process id does not count. Returns False when the parent cannot be watched (psutil missing)."""
    try:
        import psutil
    except ImportError:
        log.warning("psutil is missing: --parent-pid is not watched")
        return False

    def started() -> float | None:
        try:
            return float(psutil.Process(pid).create_time())
        except Exception:  # noqa: BLE001 - gone (or not visible): treat as stopped
            return None

    first = started()
    if first is None:
        print(f"The process {pid} that started this agent is not running - exiting.", flush=True)
        os._exit(0)

    def loop() -> None:
        while True:
            time.sleep(interval)
            if started() != first:
                print("The Elvin Ace server that started this agent has stopped - exiting.", flush=True)
                os._exit(0)

    threading.Thread(target=loop, name="parent-watch", daemon=True).start()
    return True


def pair(server: str, code: str, name: str, hello: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps({"code": code, "name": name, "os": hello["os"], "hostname": hello["hostname"],
                       "capabilities": hello["capabilities"], "info": hello["info"], "version": VERSION}).encode()
    req = urllib.request.Request(f"{server}/api/devices/pair", data=body, method="POST", headers={  # noqa: S310
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": f"ElvinAgent/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - validated http(s) LAN URL
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("detail")
        except Exception:  # noqa: BLE001 - not JSON
            detail = exc.reason
        raise SystemExit(f"Pairing failed ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Cannot reach {server}: {exc.reason} (same Wi-Fi? firewall allows port?)") from exc


def heartbeat_stats() -> dict[str, Any]:
    stats: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        import psutil

        vm = psutil.virtual_memory()
        stats.update({"cpu": psutil.cpu_percent(interval=None), "mem": vm.percent,
                      "mem_total_gb": round(vm.total / 1073741824, 1),
                      "uptime_s": int(time.time() - psutil.boot_time())})
        battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
        if battery is not None:
            stats["battery"] = battery.percent
            stats["charging"] = bool(battery.power_plugged)
    return stats


class AgentClient:
    """One Socket.IO connection to /device; reconnects with backoff; runs commands as tasks."""

    def __init__(self, server: str, token: str, dispatcher: Dispatcher, *, config_path: Path | None = None):
        self.server = server
        self.token = token
        self.dispatcher = dispatcher
        self.config_path = config_path
        self.tasks: dict[int, asyncio.Task] = {}
        self.cancels: dict[int, asyncio.Event] = {}
        self.revoked: str | None = None
        self.refused: str | None = None
        self.sio: Any = None

    async def _emit(self, event: str, data: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            if self.sio is not None and self.sio.connected:
                await self.sio.emit(event, data, namespace=NAMESPACE)

    async def run_command(self, cmd: dict[str, Any]) -> None:
        cid = int(cmd.get("id") or 0)
        cancel = self.cancels.setdefault(cid, asyncio.Event())

        async def progress(message: str, level: str = "info") -> None:
            log.info("[%s] %s", cid, message)
            await self._emit("device.progress", {"id": cid, "message": message[:400], "level": level})

        log.info("command %s: %s", cid, cmd.get("action"))
        outcome = await self.dispatcher.handle(cmd, progress, cancel)
        after = None
        result = outcome.get("result")
        if isinstance(result, dict) and callable(result.get("_after")):
            after = result.pop("_after")
        await self._emit("device.result", {"id": cid, "ok": outcome["status"] == "ok", **outcome})
        log.info("command %s -> %s %s", cid, outcome["status"], outcome.get("error") or "")
        self.cancels.pop(cid, None)
        if after is not None:
            await after()

    def _start(self, cmd: dict[str, Any]) -> None:
        cid = int(cmd.get("id") or 0)
        task = asyncio.ensure_future(self.run_command(cmd))
        self.tasks[cid] = task
        task.add_done_callback(lambda _t: self.tasks.pop(cid, None))

    async def _cancel(self, data: dict[str, Any]) -> None:
        cid = int((data or {}).get("id") or 0)
        event = self.cancels.get(cid)
        if event is not None:
            event.set()
        await self.dispatcher.cancel_power(cid)

    def _auth(self) -> dict[str, Any]:
        return {"token": self.token, **system_hello(self.dispatcher)}

    async def connect_once(self) -> None:
        import socketio

        sio = socketio.AsyncClient(reconnection=False, logger=False, engineio_logger=False)
        self.sio = sio
        self.refused = None

        @sio.on("connect", namespace=NAMESPACE)
        async def _connected() -> None:
            print(f"Connected to Elvin Ace at {self.server} - waiting for commands (Ctrl+C to stop).", flush=True)

        @sio.on("connect_error", namespace=NAMESPACE)
        async def _refused(data: Any = None) -> None:
            self.refused = (data or {}).get("message") if isinstance(data, dict) else str(data or "refused")

        @sio.on("disconnect", namespace=NAMESPACE)
        async def _disconnected(*_args: Any) -> None:
            log.info("disconnected")

        @sio.on("device.command", namespace=NAMESPACE)
        async def _command(data: Any) -> None:
            if isinstance(data, dict):
                self._start(data)

        @sio.on("device.cancel", namespace=NAMESPACE)
        async def _cancel(data: Any) -> None:
            await self._cancel(data if isinstance(data, dict) else {})

        @sio.on("device.revoked", namespace=NAMESPACE)
        async def _revoked(data: Any) -> None:
            self.revoked = str((data or {}).get("reason") or "revoked") if isinstance(data, dict) else "revoked"

        await sio.connect(self.server, namespaces=[NAMESPACE], auth=self._auth(), socketio_path="socket.io",
                          wait_timeout=15)
        beat = asyncio.ensure_future(self._heartbeat())
        try:
            await sio.wait()
        finally:
            beat.cancel()

    async def _heartbeat(self) -> None:
        psutil_warm = heartbeat_stats()  # first cpu_percent() call primes the counter
        del psutil_warm
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            stats = heartbeat_stats()
            if self.dispatcher.adb.available():  # the phones connected right now (plugged in or paired)
                with contextlib.suppress(Exception):
                    stats["android"] = await asyncio.to_thread(self.dispatcher.adb.devices)
            await self._emit("heartbeat", stats)

    async def run_forever(self) -> int:
        import socketio

        backoff = 2.0
        while True:
            try:
                await self.connect_once()
                backoff = 2.0
            except socketio.exceptions.ConnectionError as exc:
                reason = self.refused or str(exc) or "connection failed"
                print(f"Connection refused: {reason}", flush=True)
                if "invalid token" in reason:
                    print("This device is not paired (or was removed). Pair it again with --pair <CODE>.", flush=True)
                    return 2
                if "LAN only" in reason:
                    return 3
                if "blocked" in reason:
                    backoff = 300.0
            except Exception as exc:  # noqa: BLE001 - network trouble, server restarting...: keep trying
                print(f"Connection problem: {type(exc).__name__}: {exc}", flush=True)
            if self.revoked:
                if "removed" in self.revoked:
                    print("This device was removed in Elvin Ace - its token was deleted. Pair it again to reconnect.",
                          flush=True)
                    if self.config_path is not None:
                        cfg = load_json(self.config_path)
                        cfg.pop("token", None)
                        save_private_json(self.config_path, cfg)
                    return 4
                if "replaced" in self.revoked:
                    print("Another agent with this device token connected - stopping this one.", flush=True)
                    return 5
                if "blocked" in self.revoked:
                    print("This device was blocked in Elvin Ace - retrying every 5 minutes.", flush=True)
                    backoff = 300.0
                self.revoked = None
            delay = backoff
            print(f"Reconnecting in {int(delay)} s...", flush=True)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0) if backoff < 300 else backoff


# =============================================================================== CLI
class RingHandler(logging.Handler):
    def __init__(self, lines: deque) -> None:
        super().__init__()
        self.lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            self.lines.append(self.format(record))


def set_dpi_awareness() -> None:
    """Windows: physical pixels everywhere, so screenshots and clicks use the same coordinates."""
    if os.name != "nt":
        return
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - older Windows
        with contextlib.suppress(Exception):
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elvin Ace device agent")
    parser.add_argument("--server", help="Elvin Ace URL on your home network, e.g. http://<server-LAN-IP>:8777")
    parser.add_argument("--pair", metavar="CODE", help="one-time pairing code from the Devices page")
    parser.add_argument("--name", help="device name shown in the app (default: hostname)")
    parser.add_argument("--config", help="config file (default: per-user app data folder)")
    parser.add_argument("--policy", help="policy file (default: policy.json next to the config)")
    parser.add_argument("--allow-power", action="store_true", help="enable power actions in the local policy")
    parser.add_argument("--allow-claude-code", metavar="FOLDER", action="append", default=[],
                        help="enable Claude Code for FOLDER in the local policy (repeatable)")
    parser.add_argument("--allow-public-server", action="store_true",
                        help="allow a server outside the home network over plain http (not recommended)")
    parser.add_argument("--print-policy", action="store_true", help="print the effective policy and exit")
    parser.add_argument("--unpair", action="store_true", help="forget the device token and exit")
    parser.add_argument("--parent-pid", type=int, metavar="PID",
                        help="exit when this process stops (the Elvin Ace server that runs this agent on its own PC)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):  # never crash on a console that cannot show a character
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")
    ring: deque = deque(maxlen=300)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    handler = RingHandler(ring)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    if args.parent_pid:
        watch_parent(args.parent_pid)
    set_dpi_awareness()

    config_path = Path(args.config) if args.config else config_dir() / "config.json"
    policy_path = Path(args.policy) if args.policy else config_path.with_name("policy.json")
    policy = Policy.load(policy_path)
    changed = False
    if args.allow_power and not policy.section("power").get("enabled"):
        policy.data["power"]["enabled"] = True
        changed = True
    for folder in args.allow_claude_code:
        real = os.path.realpath(os.path.expanduser(folder))
        if not os.path.isdir(real):
            print(f"--allow-claude-code: {folder} is not a folder", file=sys.stderr)
            return 2
        folders = policy.data["claude_code"].setdefault("allowed_folders", [])
        if real not in folders:
            folders.append(real)
        policy.data["claude_code"]["enabled"] = True
        changed = True
    if changed:
        policy.save()
        print(f"Policy updated: {policy_path}")
    if args.print_policy:
        print(json.dumps(policy.data, indent=2))
        return 0

    config = load_json(config_path)
    if args.unpair:
        config.pop("token", None)
        save_private_json(config_path, config)
        print("Device token removed.")
        return 0
    dispatcher = Dispatcher(policy, log_lines=ring)
    if args.pair:
        if not args.server:
            print("--pair needs --server http://<lan-ip>:8777", file=sys.stderr)
            return 2
        server = validate_server_url(args.server, allow_public=args.allow_public_server)
        hello = system_hello(dispatcher)
        name = args.name or socket.gethostname()
        answer = pair(server, args.pair, name, hello)
        config = {"server": server, "token": answer["token"], "device_id": answer.get("device_id"),
                  "name": answer.get("name") or name, "paired_at": int(time.time())}
        save_private_json(config_path, config)
        print(f"Paired as \"{config['name']}\" (device #{config['device_id']}). Token saved to {config_path}")
    server = (args.server and validate_server_url(args.server, allow_public=args.allow_public_server)) or \
        config.get("server")
    token = config.get("token")
    if not server or not token:
        print("Not paired yet. On the Devices page click \"Add device\", then run:\n"
              "  python elvin_agent.py --server http://<lan-ip>:8777 --pair <CODE> --name \"My PC\"", file=sys.stderr)
        return 2
    print(f"Elvin agent {VERSION} on {os_label()} - capabilities: {', '.join(dispatcher.capabilities())}")
    print(f"Local policy: {policy_path} (power: {'on' if policy.summary()['power'] else 'off'}, "
          f"Claude Code: {'on' if policy.summary()['claude_code'] else 'off'})")
    client = AgentClient(server, token, dispatcher, config_path=config_path)
    try:
        return asyncio.run(client.run_forever())
    except KeyboardInterrupt:
        print("Stopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
