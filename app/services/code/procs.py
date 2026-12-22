"""Subprocesses without leaking secrets or blocking the event loop.

* Runs ``subprocess.Popen`` in a worker thread (works with every asyncio loop - uvicorn may use the selector loop
  on Windows, which cannot spawn subprocesses itself).
* Child processes get a minimal environment (PATH, system folders, Docker variables) - never the app's own
  secrets from .env (database URL, API keys, GITHUB_TOKEN...). Callers add exactly what one call needs.
* Output is streamed line by line to an optional callback, capped (the tail is kept), and the process is killed
  on timeout or when the awaiting task is cancelled (Stop), optionally running an extra kill command
  (``docker kill <name>``) first.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

#: environment variables a child process may inherit (everything else is dropped)
SAFE_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
                 "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
                 "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS",
                 "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL", "TZ", "DOCKER_HOST", "DOCKER_CONFIG",
                 "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "XDG_RUNTIME_DIR")


def base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV_KEYS}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


def which(cmd: str) -> str | None:
    return shutil.which(cmd)


@dataclass
class ProcResult:
    returncode: int | None
    output: str
    timed_out: bool = False
    cancelled: bool = False
    duration_ms: int = 0
    truncated: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.error


LineCallback = Callable[[str], Awaitable[None] | None]
_PENDING: set[asyncio.Future[Any]] = set()
logger = logging.getLogger(__name__)


async def run_process(args: Sequence[str], *, timeout: float, env: dict[str, str] | None = None,
                      cwd: str | None = None, max_output: int = 200_000, on_line: LineCallback | None = None,
                      kill_cmd: Sequence[str] | None = None, stdin_data: bytes | None = None) -> ProcResult:
    """Run ``args`` (no shell). Never raises for process failures: see :class:`ProcResult`."""
    loop = asyncio.get_running_loop()
    started = time.monotonic()
    lines: list[str] = []
    size = 0
    truncated = False
    state: dict[str, Any] = {"proc": None, "timed_out": False}
    stop = threading.Event()

    def deliver(line: str) -> None:
        if on_line is None:
            return

        def _call() -> None:
            try:
                res = on_line(line)
                if asyncio.iscoroutine(res):
                    task = asyncio.ensure_future(res)
                    _PENDING.add(task)
                    task.add_done_callback(_PENDING.discard)
            except Exception:  # a UI callback must never break the run
                logger.debug("output callback failed", exc_info=True)

        loop.call_soon_threadsafe(_call)

    def kill() -> None:
        proc = state["proc"]
        if kill_cmd:
            with contextlib.suppress(Exception):
                subprocess.run(list(kill_cmd), capture_output=True, timeout=20, env=base_env(),  # noqa: S603
                               creationflags=_flags())
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.kill()

    def work() -> int | None:
        nonlocal size, truncated
        try:
            proc = subprocess.Popen(  # noqa: S603 - args are built by the caller, never a shell string
                list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                env=env if env is not None else base_env(), cwd=cwd, creationflags=_flags())
        except (OSError, ValueError) as exc:
            state["error"] = f"could not start {args[0]}: {exc}"
            return None
        state["proc"] = proc

        def watchdog() -> None:
            if not stop.wait(timeout):
                state["timed_out"] = True
                kill()

        threading.Thread(target=watchdog, daemon=True).start()
        if stdin_data is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.write(stdin_data)
                proc.stdin.close()
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            size += len(line) + 1
            lines.append(line)
            while size > max_output and len(lines) > 1:
                size -= len(lines.pop(0)) + 1
                truncated = True
            deliver(line)
        proc.stdout.close()
        code = proc.wait()
        stop.set()
        return code

    future = loop.run_in_executor(None, work)
    cancelled = False
    try:
        code = await asyncio.shield(future)
    except asyncio.CancelledError:
        cancelled = True
        kill()
        with contextlib.suppress(Exception):  # let the reader thread drain and exit
            await asyncio.wait_for(asyncio.shield(future), timeout=30)
        stop.set()
        raise
    finally:
        if not cancelled:
            stop.set()
    output = "\n".join(lines)
    if truncated:
        output = "… (earlier output truncated)\n" + output
    return ProcResult(returncode=code, output=output, timed_out=state["timed_out"], cancelled=cancelled,
                      duration_ms=int((time.monotonic() - started) * 1000), truncated=truncated,
                      error=state.get("error", ""))


def _flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
