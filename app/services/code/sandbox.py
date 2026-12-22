"""The sandbox: project commands run in a throw-away Docker container, never on this computer.

Run container (``build_run_args``): ``--network none``, CPU / memory / process limits, read-only root file
system, all capabilities dropped, no-new-privileges, unprivileged user, a read-only copy of the project at /src
that is copied into a tmpfs /work, no host secrets (only a handful of fixed variables) and a 180 s time limit
(the container is killed afterwards). Nothing a command does can change or delete the real project files.

Dependencies (``requirements.txt`` / ``package.json`` / ``pip install`` / ``npm install`` in the command) are
first checked by the library gate; approved ones are installed ONCE into a cache folder by a separate install
container that runs no project code (``pip --only-binary=:all:``, ``npm --ignore-scripts``) and are mounted
read-only into the run container. If Docker is not available, nothing is run and the user is told why.

``render_html`` renders a project HTML page to a PNG in headless Chromium with every network request blocked
(only the project's own files are served) - used by "design from a screenshot" and the editor preview.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.services.code import gate as gate_mod
from app.services.code import limits as L
from app.services.code import platforms
from app.services.code.fsutil import code_data_root
from app.services.code.paths import SKIP_DIRS, PathRefused, iter_files, resolve_in
from app.services.code.procs import ProcResult, base_env, run_process, which

logger = logging.getLogger(__name__)

Say = Callable[[str], Awaitable[None]] | None

DOCKER_DOWN = ("Docker is not available, so nothing was run. Start Docker Desktop (or install Docker) to run "
               "code in the isolated sandbox - Elvin never runs project code directly on this computer.")

#: refused even inside the sandbox (pointless or abusive there)
_DANGEROUS = [
    (re.compile(r":\s*\(\s*\)\s*\{.*\|.*&\s*\}\s*;"), "fork bombs are not allowed"),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(/|/\*|~|\$HOME)(\s|$)"),
     "deleting the whole file system is refused"),
    (re.compile(r"\b(curl|wget|nc|ncat|netcat|ssh|scp|telnet|ftp)\b"), "network tools are not available (no network)"),
    (re.compile(r"\b(sudo|su|doas|docker|podman|kubectl|mount|umount|chroot|nsenter|mkfs\S*|insmod|modprobe)\b"),
     "privileged or container commands are refused"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff|kill\s+-9\s+-1)\b"), "power and kill-all commands are refused"),
    (re.compile(r"\bdd\s+if=/dev/(zero|random|urandom)"), "disk-filling commands are refused"),
    (re.compile(r"/var/run/docker\.sock|/proc/sys|/sys/fs/cgroup"), "host interfaces are not reachable"),
]
_NODE_CMD = re.compile(r"^\s*(node|npm|npx|yarn|pnpm|tsc|jest|vitest|mocha)\b")
_PY_CMD = re.compile(r"^\s*(python3?|pip3?|pytest|py\.test)\b")

_docker_cache: dict[str, Any] = {"t": 0.0, "ok": False, "reason": ""}


class SandboxRefused(RuntimeError):
    """The command was not run (message is safe to show)."""


@dataclass
class RunResult:
    status: str  # ok | failed | timeout | refused | error
    exit_code: int | None = None
    output: str = ""
    duration_ms: int = 0
    image: str = ""
    command: str = ""
    deps: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "exit_code": self.exit_code, "output": self.output,
                "duration_ms": self.duration_ms, "image": self.image, "command": self.command, "deps": self.deps,
                "notes": self.notes}


# ------------------------------------------------------------------ docker availability
def docker_cli() -> str | None:
    return which("docker")


async def docker_status(*, force: bool = False) -> tuple[bool, str]:
    """(available, reason). Cached for 20 s."""
    now = time.monotonic()
    if not force and now - _docker_cache["t"] < 20:
        return _docker_cache["ok"], _docker_cache["reason"]
    cli = docker_cli()
    if not cli:
        ok, reason = False, "the docker command is not installed"
    else:
        res = await run_process([cli, "version", "--format", "{{.Server.Version}}"], timeout=12, max_output=2000)
        ok = res.returncode == 0 and bool(res.output.strip()) and not res.timed_out
        reason = "" if ok else ("Docker did not answer in time" if res.timed_out else
                                (res.output.strip().splitlines() or [res.error or "Docker engine is not running"])[-1])
    _docker_cache.update({"t": now, "ok": ok, "reason": reason[:300]})
    return ok, reason


# ------------------------------------------------------------------ command analysis
def refuse_reason(command: str) -> str | None:
    if not command or not command.strip():
        return "empty command"
    if len(command) > 2000:
        return "command too long"
    if "\x00" in command:
        return "invalid characters in the command"
    for pattern, why in _DANGEROUS:
        if pattern.search(command):
            return why
    return None


def project_kind(base: Path) -> str:
    """python | node (by the project's files)."""
    has_pkg = (base / "package.json").is_file()
    has_py = (base / "requirements.txt").is_file() or (base / "pyproject.toml").is_file() or \
        any(e.rel.endswith(".py") for e in iter_files(base, max_files=400))
    if has_pkg and not has_py:
        return "node"
    return "python"


def choose_kind(command: str, base: Path) -> str:
    first = command.strip().split("&&")[0]
    if _NODE_CMD.match(first):
        return "node"
    if _PY_CMD.match(first):
        return "python"
    return project_kind(base)


def image_for(kind: str) -> str:
    return L.sandbox_node_image() if kind == "node" else L.sandbox_py_image()


def split_installs(command: str) -> tuple[list[str], str]:
    """(install commands, remaining command). ``pip install x && pytest`` -> (["pip install x"], "pytest")."""
    installs: list[str] = []
    rest: list[str] = []
    for part in re.split(r"\s*&&\s*", command.strip()):
        if gate_mod.installs_packages(part) and not re.search(r"[;|]", part):
            installs.append(part)
        elif part:
            rest.append(part)
    return installs, " && ".join(rest)


def collect_deps(base: Path, kind: str, command: str, installs: list[str]) -> list[gate_mod.Dep]:
    deps: list[gate_mod.Dep] = []
    for cmd in installs:
        deps.extend(gate_mod.deps_from_command(cmd))
    if kind == "python":
        for name in ("requirements.txt", "requirements-dev.txt"):
            path = base / name
            if path.is_file() and (name == "requirements.txt" or "-r requirements-dev.txt" in " ".join(installs)
                                   or name in command):
                deps.extend(gate_mod.deps_from_requirements(path.read_text("utf-8", "replace"), name))
        if re.search(r"\b(pytest|py\.test)\b", command) and not any(d.name.lower() == "pytest" for d in deps):
            deps.append(gate_mod.Dep("PyPI", "pytest", None, "sandbox", "pytest"))
    else:
        pkg = base / "package.json"
        if pkg.is_file():
            deps.extend(gate_mod.deps_from_package_json(pkg.read_text("utf-8", "replace"), "package.json"))
    return deps


def build_run_args(*, name: str, image: str, src_dir: Path, command: str, kind: str,
                   deps_dir: Path | None = None) -> list[str]:
    """The exact ``docker run`` argv of a sandbox run (no network, limits, read-only project copy)."""
    script = "cp -R /src/. /work/ 2>/dev/null; cd /work; "
    env_args = ["-e", "HOME=/tmp", "-e", "CI=1", "-e", "NO_COLOR=1", "-e", "TERM=dumb",
                "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONUNBUFFERED=1", "-e", "PIP_NO_INPUT=1"]
    mounts = ["-v", f"{src_dir}:/src:ro"]
    if deps_dir is not None:
        mounts += ["-v", f"{deps_dir}:/deps:ro"]
        if kind == "node":
            script += "[ -e node_modules ] || ln -s /deps/node_modules node_modules; "
            env_args += ["-e", "PATH=/work/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"]
        else:
            env_args += ["-e", "PYTHONPATH=/deps", "-e", "PATH=/deps/bin:/usr/local/bin:/usr/bin:/bin"]
    return ["docker", "run", "--rm", "--name", name,
            "--network", "none",
            "--cpus", L.sandbox_cpus(), "--memory", L.sandbox_memory(), "--memory-swap", L.sandbox_memory(),
            "--pids-limit", str(L.SANDBOX_PIDS),
            "--read-only", "--tmpfs", "/tmp:rw,exec,nosuid,size=256m",  # noqa: S108 - inside the container
            "--tmpfs", "/work:rw,exec,nosuid,size=768m,mode=1777",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            *env_args, *mounts, "-w", "/work", "--entrypoint", "/bin/sh", image, "-c", script + command]


def build_deps_args(*, name: str, image: str, kind: str, req_dir: Path, deps_dir: Path) -> list[str]:
    """Install container: network on, but it runs NO project code (wheels only / no install scripts)."""
    common = ["docker", "run", "--rm", "--name", name, "--cpus", "2", "--memory", "2g", "--memory-swap", "2g",
              "--pids-limit", "512", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE",
              "--cap-add", "FOWNER", "--security-opt", "no-new-privileges", "-e", "HOME=/tmp",
              "-e", "PIP_NO_INPUT=1", "-e", "npm_config_update_notifier=false"]
    if kind == "node":
        return [*common, "-v", f"{deps_dir}:/deps", "-w", "/deps", "--entrypoint", "/bin/sh", image, "-c",
                "if [ -f package-lock.json ]; then npm ci --ignore-scripts --no-audit --no-fund; "
                "else npm install --ignore-scripts --no-audit --no-fund; fi"]
    return [*common, "-v", f"{req_dir}:/req:ro", "-v", f"{deps_dir}:/deps", "--entrypoint", "pip", image,
            "install", "--no-cache-dir", "--disable-pip-version-check", "--only-binary=:all:", "--target", "/deps",
            "-r", "/req/requirements.txt"]


# ------------------------------------------------------------------ helpers
def _runs_root() -> Path:
    root = code_data_root() / "sandbox" / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _deps_root() -> Path:
    root = code_data_root() / "sandbox" / "deps"
    root.mkdir(parents=True, exist_ok=True)
    return root


def copy_project(base: Path, dest: Path) -> int:
    """Copy the project (minus SKIP_DIRS and links) into ``dest``; returns bytes copied (capped)."""
    total = 0
    for entry in iter_files(base, max_files=L.SNAPSHOT_MAX_FILES):
        if total + entry.size > L.SNAPSHOT_MAX_TOTAL_BYTES:
            break
        target = dest / entry.rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry.path, target)
        total += entry.size
    return total


async def _ensure_image(image: str, say: Say) -> None:
    res = await run_process(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=30,
                            max_output=2000)
    if res.returncode == 0:
        return
    if say:
        await say(f"Downloading the sandbox image {image} (first run only)…")
    pull = await run_process(["docker", "pull", image], timeout=900, max_output=20_000)
    if pull.returncode != 0:
        raise SandboxRefused(f"could not download the sandbox image {image}: "
                             f"{(pull.output.strip().splitlines() or ['no output'])[-1][:200]}")


async def prepare_deps(base: Path, kind: str, image: str, deps: list[gate_mod.Dep], say: Say
                       ) -> tuple[Path | None, list[dict[str, Any]], list[str]]:
    """Gate-check and install dependencies into the cache. Returns (deps dir or None, verdicts, notes)."""
    notes: list[str] = []
    if not deps:
        return None, [], notes
    if say:
        await say(f"Checking {len(deps)} dependenc{'y' if len(deps) == 1 else 'ies'} on OSV.dev and the registry…")
    verdicts = await gate_mod.check(deps)
    bad = [v for v in verdicts if v.status in ("blocked", "unverified")]
    if bad:
        lines = [f"{v.name}: {v.status} - {v.reason}" + (f" (use {v.alternative})" if v.alternative else "")
                 for v in bad]
        raise SandboxRefused("dependencies were not installed:\n" + "\n".join(lines))
    upgrades = {v.name: v.safe_version for v in verdicts if v.status == "upgrade" and v.safe_version}
    if upgrades:
        notes.append("pinned to safe versions: " + ", ".join(f"{k}=={v}" for k, v in upgrades.items()))
    if kind == "node":
        pkg_text = (base / "package.json").read_text("utf-8", "replace") if (base / "package.json").is_file() else ""
        lock = (base / "package-lock.json").read_text("utf-8", "replace") \
            if (base / "package-lock.json").is_file() and not upgrades else ""
        if not pkg_text:
            pkg_text = json.dumps({"name": "sandbox", "private": True, "dependencies": {
                d.name: (upgrades.get(d.name) or d.version or "latest") for d in deps}})
        elif upgrades:
            pkg_text = gate_mod.pin_package_json(pkg_text, upgrades)
        key = hashlib.sha256(f"{image}\n{pkg_text}\n{lock}".encode()).hexdigest()[:24]
    else:
        lines = []
        for d in deps:
            if d.ecosystem != "PyPI":
                continue
            version = upgrades.get(d.name) or d.version
            lines.append(f"{d.name}=={version}" if version else d.name)
        req_text = "\n".join(sorted(set(lines))) + "\n"
        key = hashlib.sha256(f"{image}\n{req_text}".encode()).hexdigest()[:24]
    deps_dir = _deps_root() / f"{kind}-{key}"
    if (deps_dir / ".elvin-ok").exists():
        notes.append("dependencies from the sandbox cache")
        return deps_dir, [v.to_dict() for v in verdicts], notes
    shutil.rmtree(deps_dir, ignore_errors=True)
    deps_dir.mkdir(parents=True)
    req_dir = _deps_root() / f"{kind}-{key}.req"
    shutil.rmtree(req_dir, ignore_errors=True)
    req_dir.mkdir(parents=True)
    if kind == "node":
        (deps_dir / "package.json").write_text(pkg_text, encoding="utf-8")
        if lock:
            (deps_dir / "package-lock.json").write_text(lock, encoding="utf-8")
    else:
        (req_dir / "requirements.txt").write_text(req_text, encoding="utf-8")
    if say:
        await say("Installing approved dependencies into the sandbox cache (no project code runs)…")
    name = f"elvin-deps-{uuid.uuid4().hex[:10]}"
    res = await run_process(build_deps_args(name=name, image=image, kind=kind, req_dir=req_dir, deps_dir=deps_dir),
                            timeout=L.DEPS_TIMEOUT_S, max_output=60_000, kill_cmd=["docker", "kill", name])
    shutil.rmtree(req_dir, ignore_errors=True)
    if res.returncode != 0 or res.timed_out:
        shutil.rmtree(deps_dir, ignore_errors=True)
        tail = "\n".join(res.output.strip().splitlines()[-15:])
        raise SandboxRefused(("installing dependencies timed out" if res.timed_out else
                              "installing dependencies failed") + (f":\n{tail}" if tail else ""))
    (deps_dir / ".elvin-ok").write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return deps_dir, [v.to_dict() for v in verdicts], notes


# ------------------------------------------------------------------ run
async def run_command(base: Path, command: str, *, timeout: int = L.RUN_TIMEOUT_S, say: Say = None,
                      on_line: Callable[[str], Any] | None = None) -> RunResult:
    """Run ``command`` for the project at ``base`` in the sandbox. Never raises: see ``RunResult.status``.
    A command typed for Windows (``npm.cmd test``, ``python .\\app.py``) is first converted to its Linux form."""
    command, converted = platforms.to_sandbox((command or "").strip())
    why = refuse_reason(command)
    if why:
        return RunResult("refused", output=f"Refused: {why}", command=command, notes=converted)
    ok, reason = await docker_status()
    if not ok:
        return RunResult("refused", output=f"{DOCKER_DOWN}\n({reason})", command=command, notes=converted)
    installs, rest = split_installs(command)
    kind = choose_kind(rest or command, base)
    image = image_for(kind)
    result = RunResult("error", image=image, command=command, notes=list(converted))
    if converted and on_line is not None:
        shown = on_line(f"({converted[0]})")
        if asyncio.iscoroutine(shown):
            await shown
    try:
        await _ensure_image(image, say)
        deps = collect_deps(base, kind, rest, installs)
        deps_dir, verdicts, notes = await prepare_deps(base, kind, image, deps, say)
        result.deps, result.notes = verdicts, [*converted, *notes]
    except SandboxRefused as exc:
        result.status, result.output = "refused", f"Refused: {exc}"
        return result
    if not rest:
        result.status, result.exit_code = "ok", 0
        result.output = "Dependencies installed in the sandbox cache (they are available to every later run)."
        return result
    run_dir = _runs_root() / uuid.uuid4().hex[:16]
    src = run_dir / "src"
    src.mkdir(parents=True)
    name = f"elvin-sbx-{uuid.uuid4().hex[:12]}"
    try:
        await asyncio.to_thread(copy_project, base, src)
        if say:
            await say(f"Running in the sandbox ({image}, no network, {L.sandbox_cpus()} CPU, "
                      f"{L.sandbox_memory()} RAM, {timeout} s): {rest[:120]}")
        args = build_run_args(name=name, image=image, src_dir=src, command=rest, kind=kind, deps_dir=deps_dir)
        res: ProcResult = await run_process(args, timeout=timeout, env=base_env(), max_output=L.RUN_OUTPUT_MAX,
                                            on_line=on_line, kill_cmd=["docker", "kill", name])
    finally:
        await asyncio.to_thread(shutil.rmtree, run_dir, True)
    result.duration_ms = res.duration_ms
    result.exit_code = res.returncode
    result.output = (f"({converted[0]})\n" if converted else "") + res.output
    if res.error:
        result.status, result.output = "error", res.error
    elif res.timed_out:
        result.status = "timeout"
        result.output = (res.output + f"\n… stopped: the {timeout} s time limit was reached").strip()
    else:
        result.status = "ok" if res.returncode == 0 else "failed"
    return result


def cleanup_cache(max_age_days: int = 30) -> int:
    """Delete dependency caches not used for ``max_age_days`` and stale run folders."""
    removed = 0
    cutoff = time.time() - max_age_days * 86400
    run_cutoff = time.time() - 3600  # a run folder lives only while its run does (max a few minutes)
    for folder, limit in ((_deps_root(), cutoff), (_runs_root(), run_cutoff)):
        for item in folder.iterdir():
            try:
                if item.stat().st_mtime < limit:
                    shutil.rmtree(item, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    return removed


# ------------------------------------------------------------------ HTML rendering (network-blocked Chromium)
_RENDER_HOST = "http://elvin-render.invalid/"


def _render_sync(base: Path, rel: str, width: int, height: int) -> bytes:
    from playwright.sync_api import sync_playwright

    root = base.resolve()

    def handler(route: Any) -> None:
        url = route.request.url
        if not url.startswith(_RENDER_HOST):
            route.abort()  # no network at all: only the project's own files are served
            return
        rel_path = url[len(_RENDER_HOST):].split("?", 1)[0].split("#", 1)[0] or "index.html"
        try:
            from urllib.parse import unquote

            target = resolve_in(root, unquote(rel_path))
            if not target.is_file() or any(p in SKIP_DIRS for p in target.relative_to(root).parts[:-1]):
                route.fulfill(status=404, body="not found")
                return
            import mimetypes

            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            route.fulfill(status=200, body=target.read_bytes(), headers={"content-type": ctype})
        except (PathRefused, OSError):
            route.fulfill(status=404, body="not found")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--disable-gpu", "--no-first-run"])
        try:
            context = browser.new_context(viewport={"width": width, "height": height}, service_workers="block",
                                          accept_downloads=False, permissions=[])
            context.route("**/*", handler)
            page = context.new_page()
            page.goto(_RENDER_HOST + rel, wait_until="load", timeout=20_000)
            page.wait_for_timeout(400)
            return page.screenshot(full_page=False, type="png")
        finally:
            browser.close()


async def render_html(base: Path, rel: str, *, width: int = 1280, height: int = 800) -> bytes:
    """PNG screenshot of a project HTML page (raises SandboxRefused when Chromium is unavailable)."""
    resolve_in(base, rel)  # boundary check before anything starts
    try:
        return await asyncio.wait_for(asyncio.to_thread(_render_sync, base, rel, width, height), timeout=60)
    except ImportError as exc:
        raise SandboxRefused("Playwright is not installed, so HTML pages cannot be rendered") from exc
    except TimeoutError as exc:
        raise SandboxRefused("rendering the page took too long") from exc
    except Exception as exc:
        raise SandboxRefused(f"could not render the page: {str(exc).splitlines()[0][:200]}") from exc
