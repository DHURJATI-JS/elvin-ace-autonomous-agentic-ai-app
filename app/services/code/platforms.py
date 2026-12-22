"""Platform-aware commands: the right executable names, path separators and shell quoting for every place a
command can run.

Targets:

* ``sandbox`` - the Linux Docker sandbox (``/bin/sh``; ``python`` and ``npm`` from the python / node images);
* ``windows`` - this computer under PowerShell (``python``, ``npm.cmd`` - ``npm.ps1`` is often blocked by the
  execution policy - backslash paths, ``'single'`` quotes with ``''`` escaping, no ``&&`` in Windows PowerShell);
* ``macos`` (zsh) and ``linux`` (bash) - ``python3``, ``npm``, forward slashes, POSIX quoting.

``to_sandbox`` turns a command typed for Windows (``npm.cmd test``, ``py -3 .\\src\\app.py``) into its Linux
form before it runs in the sandbox, ``local_argv`` resolves the real executable for running a tool on this
computer without a shell (``npm`` -> ``...\\npm.cmd`` on Windows, Python -> this interpreter), and
``prompt_note`` tells the models which syntax to use where.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
from typing import Any

SANDBOX = "sandbox"
WINDOWS = "windows"
MACOS = "macos"
LINUX = "linux"
TARGETS = (SANDBOX, WINDOWS, MACOS, LINUX)
SHELLS = {SANDBOX: "sh", WINDOWS: "powershell", MACOS: "zsh", LINUX: "bash"}
OS_LABELS = {SANDBOX: "the Linux sandbox", WINDOWS: "Windows", MACOS: "macOS", LINUX: "Linux"}

#: arguments PowerShell passes through unchanged (no spaces, $, `, ;, &, |, (), {}, @, # or ",")
_PS_SAFE = re.compile(r"^[\w%+=:./\\-]+$")
_PY_TEST = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
_JS_FILE = re.compile(r"\.(mjs|cjs|js)$", re.I)
_JS_TEST = re.compile(r"\.test\.(mjs|cjs|js)$", re.I)
#: Windows spellings of executables -> their name in the Linux sandbox
_SANDBOX_EXE = {"npm.cmd": "npm", "npx.cmd": "npx", "yarn.cmd": "yarn", "pnpm.cmd": "pnpm", "node.exe": "node",
                "python.exe": "python", "python3.exe": "python", "py": "python", "py.exe": "python",
                "pip.exe": "pip", "pip3.exe": "pip", "pytest.exe": "pytest"}
_SEGMENT_SPLIT = re.compile(r"(\s*(?:&&|\|\||;)\s*)")
_FIRST_WORD = re.compile(r"^(\s*)(\S+)")
_PY_LAUNCHER_FLAG = re.compile(r"^(\s*python)\s+-3(?:\.\d+)?(?=\s|$)")
#: a whitespace-separated token that is a relative Windows path (word characters, dots, dashes and backslashes
#: only - never anything quoted or escaped on purpose)
_WIN_PATH_TOKEN = re.compile(r"(?:(?<=\s)|^)((?:\.{1,2}\\)?(?:[\w.-]+\\)*[\w.-]+)(?=\s|$)")


def host_target(platform: str | None = None) -> str:
    """The target of THIS computer: windows | macos | linux."""
    name = (platform if platform is not None else sys.platform).lower()
    if name.startswith(("win", "cygwin", "msys")):
        return WINDOWS
    if name == "darwin":
        return MACOS
    return LINUX


def check_target(target: str) -> str:
    if target not in TARGETS:
        raise ValueError(f"unknown platform {target!r} (use one of {', '.join(TARGETS)})")
    return target


# ------------------------------------------------------------------ executables
def python_exe(target: str) -> str:
    """``python3`` on macOS/Linux (``python`` is often missing there), ``python`` on Windows and in the sandbox."""
    return "python3" if check_target(target) in (MACOS, LINUX) else "python"


def node_exe(target: str) -> str:
    check_target(target)
    return "node"


def npm_exe(target: str) -> str:
    """``npm.cmd`` on Windows (PowerShell may refuse ``npm.ps1``; Popen cannot start ``npm`` without it)."""
    return "npm.cmd" if check_target(target) == WINDOWS else "npm"


def npx_exe(target: str) -> str:
    return "npx.cmd" if check_target(target) == WINDOWS else "npx"


def pip_argv(target: str) -> list[str]:
    return [python_exe(target), "-m", "pip"]


# ------------------------------------------------------------------ paths and quoting
def native_path(rel: str, target: str) -> str:
    """A project-relative path with the target's separator (``src\\app.py`` on Windows)."""
    clean = (rel or "").replace("\\", "/")
    return clean.replace("/", "\\") if check_target(target) == WINDOWS else clean


def quote(arg: str, target: str) -> str:
    """One argument, quoted for the target's shell (POSIX ``sh``/``bash``/``zsh`` or PowerShell)."""
    if check_target(target) == WINDOWS:
        if arg and _PS_SAFE.match(arg):
            return arg
        return "'" + arg.replace("'", "''") + "'"
    return shlex.quote(arg)


def join(argv: list[str], target: str) -> str:
    return " ".join(quote(str(a), target) for a in argv)


def chain(commands: list[str], target: str) -> str:
    """Run the commands one after another, each only when the previous one succeeded."""
    cmds = [c.strip() for c in commands if c and c.strip()]
    if not cmds:
        return ""
    if check_target(target) != WINDOWS:
        return " && ".join(cmds)
    out = cmds[-1]  # Windows PowerShell 5.1 has no "&&": "a; if ($?) { b }"
    for cmd in reversed(cmds[:-1]):
        out = f"{cmd}; if ($?) {{ {out} }}"
    return out


# ------------------------------------------------------------------ commands
def run_file(rel: str, target: str) -> str:
    """The command that runs (or tests) one project file on ``target``; "" when there is no obvious one."""
    check_target(target)
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel:
        return ""
    name = rel.rsplit("/", 1)[-1]
    path = native_path(rel, target)
    if _PY_TEST.search(rel):
        return join([python_exe(target), "-m", "pytest", "-q", path], target)
    if rel.endswith(".py"):
        return join([python_exe(target), path], target)
    if _JS_FILE.search(rel):
        return join([node_exe(target), "--test", path] if _JS_TEST.search(name) else [node_exe(target), path], target)
    if name == "package.json":
        return join([npm_exe(target), "test"], target)
    if rel.endswith(".sh") and target != WINDOWS:
        return join(["sh", path], target)
    return ""


def test_command(kind: str, target: str) -> str:
    """The usual test command of a python / node project."""
    if kind == "node":
        return join([npm_exe(target), "test"], target)
    return join([python_exe(target), "-m", "pytest", "-q"], target)


def install_command(kind: str, packages: list[str], target: str) -> str:
    if kind == "node":
        return join([npm_exe(target), "install", *packages], target)
    return join([*pip_argv(target), "install", *packages], target)


def commands_for(rel: str, *, host: str | None = None) -> dict[str, Any]:
    """Run commands for one file: in the sandbox, and on this computer in its own shell syntax."""
    local = host or host_target()
    return {"sandbox": run_file(rel, SANDBOX), "local": run_file(rel, local), "os": OS_LABELS[local],
            "shell": SHELLS[local]}


def local_argv(tool: str, *args: str) -> list[str]:
    """argv that runs ``tool`` on THIS computer without a shell (subprocess.Popen): this Python interpreter
    for python, the real file for npm/npx/node/git/docker (``npm.CMD`` on Windows). FileNotFoundError when the
    tool is not installed."""
    if tool in ("python", "python3", "py"):
        return [sys.executable, *args]
    found = shutil.which(tool)  # honours PATHEXT on Windows: npm -> ...\npm.CMD
    if found is None and host_target() == WINDOWS and not tool.lower().endswith((".cmd", ".exe", ".bat")):
        found = shutil.which(f"{tool}.cmd") or shutil.which(f"{tool}.exe")
    if found is None:
        raise FileNotFoundError(f"{tool} is not installed on this computer")
    return [found, *args]


def to_sandbox(command: str) -> tuple[str, list[str]]:
    """A command typed for Windows made runnable in the Linux sandbox (``npm.cmd test`` -> ``npm test``,
    ``py -3 .\\src\\app.py`` -> ``python ./src/app.py``). Returns (command, notes); POSIX commands are unchanged."""
    original = (command or "").strip()
    parts = _SEGMENT_SPLIT.split(original)
    out: list[str] = []
    for index, part in enumerate(parts):
        if index % 2:  # a separator (&&, ||, ;)
            out.append(part)
            continue

        def exe(m: re.Match[str]) -> str:
            word = m.group(2)
            return m.group(1) + _SANDBOX_EXE.get(word.lower(), word)

        segment = _FIRST_WORD.sub(exe, part, count=1)
        segment = _PY_LAUNCHER_FLAG.sub(r"\1", segment)  # "py -3 x.py" -> "python x.py"

        def slashes(m: re.Match[str]) -> str:
            token = m.group(1)
            return token.replace("\\", "/") if "\\" in token else token

        out.append(_WIN_PATH_TOKEN.sub(slashes, segment))
    converted = "".join(out)
    notes = [f"converted for the Linux sandbox: {original} -> {converted}"] if converted != original else []
    return converted, notes


def prompt_note(*, host: str | None = None) -> str:
    """One line for the coding prompts: which syntax goes where."""
    local = host or host_target()
    examples = {WINDOWS: "python, npm.cmd, backslash paths, 'a; if ($?) { b }' instead of '&&'",
                MACOS: "python3, npm, forward slashes", LINUX: "python3, npm, forward slashes"}[local]
    return (f"Platform: \"commands\" run in the Linux sandbox (/bin/sh, python, npm, forward slashes). This computer "
            f"runs {OS_LABELS[local]}: instructions for the user's own computer use {SHELLS[local]} syntax "
            f"({examples}).")
