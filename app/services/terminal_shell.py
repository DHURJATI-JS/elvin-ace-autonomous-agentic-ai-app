"""Elvin's terminal shell (NEURONYX nyxsh parity): ``POST /api/terminal/exec`` -> ``{"ok": bool, "lines": [...]}``
plus an optional ``"client"`` object with instructions for the browser that typed the command (``cwd`` for the
prompt, ``voice`` on/off, ``say`` text, a ``download`` URL, the chat ``job`` whose answer to read aloud).

A fixed table of Python commands - it NEVER runs operating-system commands, never spawns a shell and never passes
user input to a process. Shell programs and shell syntax (``bash``, ``sudo``, ``$(...)``, ``a | b``, ``C:\\``...) are
refused with a hint; any other text that is not a command is sent to the AI ("talk"), exactly like ``ask``.

Commands: help, status, system (why is it busy? who is using the GPU? troubleshoot - app/services/system_diag.py),
jobs, kill/cancel, queue, models, gpu, devices, uptime, neofetch, date, history, features, selftest, clear
· ask, code, do, voice on|off, say, chars, search, memory, chats, export · todo, note, remind ·
ls, cd, pwd, cat, rm, trash, restore (sandboxed to the workspace, app/services/terminal_fs.py) · whoami, apikey.

Productivity commands use the registered tools (``todo.add``, ``todo.complete``, ``notes.add``, ``reminder.add``,
``skills.load``... see docs/TOOLS.md) when the owning module is loaded; to-dos and notes fall back to the shared
models directly. ``ask`` (and plain text) queues a normal chat turn (queue limit, spam guard and all) in a "Terminal"
chat and prints the answer in the terminal when the job is done; ``code`` streams the answer from the coding route;
``do`` hands a task to the agent (risky steps ask for approval). Commands that take no arguments treat extra words as
a sentence for the AI ("date ideas for Friday?", "help me write a cover letter").
"""

from __future__ import annotations

import asyncio
import difflib
import inspect
import logging
import platform
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import regex as re
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS, enforce_count
from app.models.chat import Chat, Message
from app.models.jobs import Job
from app.models.memory import MEMORY_KINDS, Memory
from app.models.productivity import Note, Todo
from app.models.system import ApiKey
from app.models.user import User
from app.services import monitor
from app.services.queue import JobContext, job_handler, scrub_error
from app.services.settings_store import get_setting, set_setting

logger = logging.getLogger(__name__)

MAX_COMMAND_CHARS = 1000
HISTORY_KEY = "terminal.history"
HISTORY_MAX = 200
TERMINAL_CHAT_TITLE = "Terminal"
#: How many recent chats are scanned when matching titles (they are encrypted at rest, so not searchable in SQL).
CHAT_TITLE_SCAN = 500
ANSWER_LINES_MAX = 30
#: How long the terminal waits for an `ask` answer before giving up printing it (it stays in the chat).
RELAY_TIMEOUT_S = 1800
#: Vector-only search hits below this cosine similarity (and without shared words) are not shown.
MIN_SIMILARITY = 0.3
SENSITIVE_KINDS = {"health"}
ACTIVE_JOB_STATES = ("queued", "running", "waiting")
FINISHED_JOB_STATES = ("succeeded", "failed", "cancelled", "dead")
EFFORTS = ("low", "medium", "high", "max")
#: Programs people run in a real shell: refused with an explanation (a line ending in "?" is a question for the AI).
SHELL_WORDS = {"rmdir", "cp", "mv", "mkdir", "sudo", "su", "bash", "sh", "zsh", "cmd", "powershell", "pwsh",
               "python", "python3", "node", "exec", "eval", "curl", "wget", "chmod", "chown", "shutdown", "reboot",
               "mkfs", "dd", "git", "pip", "npm", "docker", "taskkill", "reg", "netsh", "ssh", "scp", "env"}
#: Shell commands that are also everyday words: refused only with shell-looking arguments ("copy a.txt b.txt",
#: "start notepad.exe", "set PATH=x"); "start a timer for 5 minutes" goes to the AI.
WORDY_SHELL_WORDS = {"copy", "move", "start", "set", "format"}
#: Flags, drive letters, paths, variables, redirections, URLs and file names ("set an alarm for 7:30" is not one).
_OS_ARG_RE = re.compile(r"^[-/\\]|^[A-Za-z]:|[\\=*<>|]|\$[A-Za-z_{(]|%[A-Za-z_]|://|\.[A-Za-z][A-Za-z0-9]{0,4}$")
OS_REFUSAL = ("Try `help`. Files: ls · cd · cat · rm work inside your workspace only. Or just type what you want "
              "done: plain text goes to the AI, and risky steps always ask for your approval.")
#: Single words this close to a command get "did you mean …?" instead of going to the AI.
SUGGEST_CUTOFF = 0.8
#: The coding route (``code`` command): Qwen Coder first, then Gemma, then the cloud fallbacks.
CODE_JOB = "terminal.code"
CODE_SYSTEM = ("This request came from the terminal's `code` command: answer as a senior engineer - working code "
               "first (fenced, with the language), then a short explanation. Keep it compact.")
SELFTEST_JOB = "terminal.selftest"
SELFTEST_MAX_JOBS = 16
SELFTEST_MAX_SECONDS = 10.0
#: How long the self-test watcher waits for its jobs before giving up on the summary line.
SELFTEST_WATCH_S = 180.0
EXPORT_FORMATS = {"md": "Markdown", "markdown": "Markdown", "txt": "plain text", "text": "plain text",
                  "json": "JSON"}


class ShellError(Exception):
    """A command failed with a message for the user."""


class ChatFallback(Exception):
    """The words after a command read like a sentence ("date ideas?", "help me write…"): ask the AI instead."""

    def __init__(self, note: str = "") -> None:
        super().__init__(note)
        self.note = note


@dataclass
class Shell:
    db: AsyncSession
    user: User
    ip: str = "?"
    session_digest: str | None = None
    lines: list[str] = field(default_factory=list)
    #: Working folder inside the workspace ("" = ~), per login (app/services/terminal_fs.py).
    cwd: str = ""
    #: Instructions for this browser's terminal (voice on/off, say, cwd, download, the job to follow...).
    client: dict[str, Any] = field(default_factory=dict)
    #: ``--system`` was typed: the system assistant answers whatever follows (never handed to the AI).
    explicit_system: bool = False

    def out(self, *lines: str) -> None:
        for line in lines:
            self.lines.extend(str(line).splitlines() or [""])


Handler = Callable[[Shell, list[str], str], Awaitable[None]]


@dataclass
class Command:
    name: str
    usage: str
    help: str
    group: str
    fn: Handler
    aliases: tuple[str, ...] = ()
    #: Takes no arguments: extra words mean the line is a sentence for the AI ("status of my order?").
    noargs: bool = False


COMMANDS: dict[str, Command] = {}
ALIASES: dict[str, str] = {}
GROUPS = ("System", "AI & memory", "Productivity", "Files", "Account")
GROUP_TITLES = {"Files": "Files (sandboxed: ~ = your workspace, data/workspace)",
                "AI & memory": "AI & memory (plain text that is not a command is sent to the AI)"}


def command(name: str, usage: str, help_text: str, group: str = "System",
            aliases: tuple[str, ...] = (), noargs: bool = False) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        COMMANDS[name] = Command(name, usage, help_text, group, fn, aliases, noargs)
        for alias in aliases:
            ALIASES[alias] = name
        return fn
    return deco


def lookup(name: str) -> Command | None:
    name = (name or "").lower()
    return COMMANDS.get(name) or COMMANDS.get(ALIASES.get(name, ""))


def catalog() -> list[dict[str, Any]]:
    return [{"name": c.name, "usage": c.usage, "help": c.help, "group": c.group, "aliases": list(c.aliases)}
            for c in COMMANDS.values()]


# --------------------------------------------------------------------------- formatting
def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def ago(dt: datetime | float | None) -> str:
    if dt is None:
        return "never"
    ts = dt if isinstance(dt, (int, float)) else (_aware(dt) or datetime.now(UTC)).timestamp()
    s = max(0, int(time.time() - ts))
    if s < 45:
        return "just now"
    if s < 3600:
        return f"{round(s / 60)} min ago"
    if s < 86400:
        return f"{round(s / 3600)} h ago"
    return f"{round(s / 86400)} d ago"


def duration(seconds: float | None) -> str:
    s = int(seconds or 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def size(n: float | None) -> str:
    if not n:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    value = float(n)
    while value >= 1024 and i < len(units) - 1:
        value /= 1024
        i += 1
    return f"{value:.0f} {units[i]}" if i == 0 else f"{value:.1f} {units[i]}"


def ms(value: float | None) -> str:
    return "–" if value is None else f"{value:.0f} ms"


def after_first(rest: str) -> str:
    """The raw text after the first word ('add "buy milk"' -> 'buy milk'); one pair of outer quotes is removed."""
    text = re.sub(r"^\s*\S+\s*", "", rest or "", count=1).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text


def _clip(text: str, n: int = 90) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


# --------------------------------------------------------------------------- execution
_LINE_RE = re.compile(r"^\s*(\S+)\s*(.*)$", re.S)


def split_args(text: str) -> list[str]:
    """POSIX-style quoting, but backslashes stay literal (Windows paths) and ``#`` is not a comment."""
    if not text:
        return []
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:  # an unbalanced quote: plain words
        return text.split()


#: Shell operators: a line with these is shell syntax ("status && reboot", "jobs | grep x"), never talk.
SHELL_OPERATORS = ("`", "$(", "${", "&&", "||", "|")


def _refusal(word: str) -> list[str]:
    return [f"{word}: Elvin's terminal never runs operating-system commands.", OS_REFUSAL]


def _os_refusal(word: str, name: str, args: list[str], line: str) -> list[str] | None:
    """The refusal for an operating-system command or shell syntax, or None when the line is talk for the AI."""
    shellish = (word.startswith(("`", "./", ".\\", "\\", "/")) or re.match(r"[$%][A-Za-z_({]", word) is not None
                or word[-1:] in (";", "|", "&") or any(tok in line for tok in SHELL_OPERATORS))
    question = line.rstrip().endswith("?") and word.isalpha()
    refused = (shellish or (name in SHELL_WORDS and not question)
               or (name in WORDY_SHELL_WORDS and any(_OS_ARG_RE.search(a) for a in args)))
    return _refusal(word) if refused else None


def _suggest(name: str) -> str | None:
    """A command a one-word typo most likely meant ("stauts" -> "status")."""
    if len(name) < 3:
        return None
    hit = difflib.get_close_matches(name, sorted({*COMMANDS, *ALIASES}), n=1, cutoff=SUGGEST_CUTOFF)
    return hit[0] if hit else None


def _result(shell: Shell, ok: bool, *extra: str) -> dict[str, Any]:
    body: dict[str, Any] = {"ok": ok, "lines": [*shell.lines, *extra]}
    if ok and shell.client:
        body["client"] = shell.client
    return body


async def _load_cwd(shell: Shell) -> None:
    from app.services import terminal_fs  # imports this module, so it is loaded lazily here

    shell.cwd = await terminal_fs.load_cwd(shell.db, shell.session_digest)


async def execute(db: AsyncSession, user: User, command_line: str, *, ip: str = "?",
                  session_digest: str | None = None) -> dict[str, Any]:
    line = (command_line or "").strip()
    if not line:
        return {"ok": True, "lines": []}
    if len(line) > MAX_COMMAND_CHARS:
        return {"ok": False, "lines": [f"command too long (max {MAX_COMMAND_CHARS} characters)"]}
    m = _LINE_RE.match(line)
    word, rest = (m.group(1), m.group(2).strip()) if m else (line, "")
    if word.startswith("/") and len(word) > 1 and lookup(word[1:]) is not None:
        word = word[1:]  # "/help", as in chat apps
    name = word.lower()
    args = split_args(rest)
    cmd = lookup(name)
    shell = Shell(db=db, user=user, ip=ip, session_digest=session_digest, explicit_system=name == "--system")
    await _remember(db, line)
    try:
        if sa_inspect(user).expired_attributes:  # _remember rolled back (e.g. a busy database): reload the user
            await db.refresh(user)
        await _load_cwd(shell)
        try:
            if cmd is None:
                refusal = _os_refusal(word, name, args, line)
                if refusal:
                    return {"ok": False, "lines": refusal}
                close = None if rest else _suggest(name)
                if close:
                    return {"ok": False, "lines": [f"unknown command: {word} - did you mean `{close}`? "
                                                   f"(type help - or ask the AI with `ask {word}`)"]}
                await talk(shell, line)
            elif cmd.noargs and rest:
                raise ChatFallback()
            else:
                await cmd.fn(shell, args, rest)
        except ChatFallback as fallback:
            if any(tok in rest for tok in SHELL_OPERATORS):  # "status && reboot" is shell syntax, not a sentence
                return {"ok": False, "lines": _refusal(word)}
            shell.lines.clear()
            shell.client.clear()
            await talk(shell, line, note=fallback.note or f"› `{word}` with those words reads like a question - "
                                                           "asking the AI")
        return _result(shell, True)
    except ShellError as exc:
        return _result(shell, False, str(exc))
    except HTTPException as exc:
        return _result(shell, False, str(exc.detail))
    except Exception as exc:
        logger.exception("terminal command %r failed", name)
        await db.rollback()
        return _result(shell, False, f"{name}: internal error ({type(exc).__name__})")


async def _remember(db: AsyncSession, line: str) -> None:
    try:
        history = list(await get_setting(db, HISTORY_KEY, []) or [])
        if not history or history[-1].get("c") != line:
            history.append({"c": line[:MAX_COMMAND_CHARS], "t": time.time()})
            await set_setting(db, HISTORY_KEY, history[-HISTORY_MAX:])
            await db.commit()
    except Exception:
        logger.debug("could not store terminal history", exc_info=True)
        await db.rollback()


async def _tool(shell: Shell, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Call a registered tool (None when its module is not loaded)."""
    from app.services.activity import log_activity
    from app.skills import tools

    if name not in tools.TOOLS:
        return None

    async def log(message: str) -> None:
        await log_activity(message, source="terminal", user_id=shell.user.id)

    ctx = tools.ToolContext(user_id=shell.user.id, skill="terminal", log=log, step=log)
    try:
        result = await tools.call(name, ctx, args)
    except tools.ToolError as exc:
        raise ShellError(str(exc)) from exc
    return result if isinstance(result, dict) else {"ok": bool(result)}


def _tool_message(result: dict[str, Any], fallback: str) -> str:
    for key in ("message", "summary", "text"):
        if isinstance(result.get(key), str) and result[key].strip():
            return _clip(result[key], 200)
    return fallback


async def _sync(user_id: int, entity: str, action: str, ident: Any = None) -> None:
    from app.services.realtime import sync

    await sync(user_id, entity, action, ident)


# --------------------------------------------------------------------------- System
@command("help", "help [command]", "list the commands (or explain one)", aliases=("?", "man", "commands"))
async def _help(shell: Shell, args: list[str], rest: str) -> None:
    if args:
        cmd = lookup(args[0])
        if cmd is None:
            raise ChatFallback()  # "help me write a cover letter" is a request for the AI
        shell.out(f"{cmd.usage}", f"  {cmd.help}")
        if cmd.aliases:
            shell.out(f"  aliases: {', '.join(cmd.aliases)}")
        if cmd.noargs:
            shell.out("  (takes no arguments - with more words the line is sent to the AI)")
        return
    shell.out("Elvin terminal (nyxsh) - fixed commands, never an operating-system shell. "
              "Plain text that is not a command is sent to the AI.",
              "Local (this browser): clear · open <page> · ↑/↓ history · Ctrl+` opens and closes the terminal")
    for group in GROUPS:
        cmds = [c for c in COMMANDS.values() if c.group == group]
        if not cmds:
            continue
        shell.out(f"{GROUP_TITLES.get(group, group)}:")
        for c in cmds:
            shell.out(f"  {c.usage:<40} {c.help}")
        if group == "AI & memory":
            shell.out(f"  {'<anything else>':<40} talk: sent to the AI like `ask` - e.g. what's due tomorrow?")


@command("status", "status", "one-screen health summary: queue, AI providers, GPU, models, skills, devices",
         noargs=True)
async def _status(shell: Shell, args: list[str], rest: str) -> None:
    st = await monitor.quick_status()
    q = st["queue"]
    devices = await monitor.devices_overview(shell.db)
    source = "auto (gateway first)" if st["gemma_source"] == "auto" else "Docker only"
    shell.out(f"Elvin Ace · up {duration(st['uptime_s'])} · Gemma source: {source}")
    shell.out(f"queue    {q['running']} running · {q['queued']} queued · send slots {q['inflight']}/{q['limit']} · "
              f"{'accepting' if q['accepting'] else 'FULL'}{'' if q.get('redis') else ' · in-process (no Redis)'}")
    parts = []
    for p in st["providers"]:
        mark = "✓" if p["available"] else "✗"
        parts.append(f"{mark} {p['label']} {ms(p['latency_ms']) if p['latency_ms'] is not None else ''}".strip())
    shell.out("AI       " + " · ".join(parts))
    shell.out(f"GPU      owner: {st['gpu_owner']}")
    shell.out("models   " + " · ".join(f"{r['name']} {r['state']}" for r in st["runtimes"]))
    sk = st["skills"]
    shell.out(f"skills   {sk['loaded']} loaded · {sk['unloaded']} unloaded · {sk['invalid']} invalid · "
              f"{sk['pending']} pending")
    shell.out(f"devices  {devices['browsers_online']} browser(s) · {devices['agents_online']} agent(s) online")


@command("jobs", "jobs [all|failed]", "active jobs (or the latest / failed ones)")
async def _jobs(shell: Shell, args: list[str], rest: str) -> None:
    mode = (args[0].lower() if args else "active")
    if len(args) > 1 or mode not in ("active", "all", "failed", "ls", "list"):
        raise ChatFallback()  # "jobs for students?" is a question
    stmt = select(Job)
    if mode == "failed":
        stmt = stmt.where(Job.status.in_(("failed", "dead")))
    elif mode != "all":
        stmt = stmt.where(Job.status.in_(ACTIVE_JOB_STATES))
    rows = (await shell.db.execute(stmt.order_by(Job.created_at.desc()).limit(15))).scalars().all()
    if not rows:
        shell.out("no active jobs" if mode == "active" else "no jobs")
        return
    for j in rows:
        shell.out(f"{j.id[:8]}  {j.status:<9} {round((j.progress or 0) * 100):>3}%  {j.kind:<16} {_clip(j.title, 60)}"
                  + (f"  ! {_clip(scrub_error(j.error), 60)}" if j.error and j.status in ("failed", "dead") else ""))


@command("kill", "kill <job-id>", "cancel a queued or running job (the first characters of its id are enough)",
         aliases=("cancel",))
async def _kill(shell: Shell, args: list[str], rest: str) -> None:
    from app.services.queue import cancel

    if len(args) > 1:
        raise ChatFallback()  # "kill some time ideas" is a sentence
    if not args or len(args[0]) < 4:
        raise ShellError("usage: kill <job-id> (at least 4 characters - see `jobs`)")
    prefix = args[0].lower()
    rows = (await shell.db.execute(select(Job.id).where(Job.status.in_(ACTIVE_JOB_STATES)))).scalars().all()
    matches = [j for j in rows if j.lower().startswith(prefix)]
    if not matches:
        raise ShellError(f"no active job starts with {prefix}")
    if len(matches) > 1:
        raise ShellError(f"{len(matches)} jobs match {prefix} - type more characters")
    ok = await cancel(matches[0])
    shell.out(f"cancel requested for {matches[0][:8]}" if ok else f"{matches[0][:8]} already finished")


@command("queue", "queue", "work-queue statistics (4 parallel workers, send limit)", noargs=True)
async def _queue(shell: Shell, args: list[str], rest: str) -> None:
    from app.services.queue import queue_stats, workers_alive

    q = await queue_stats()
    shell.out(f"workers {q['workers']} ({workers_alive()} alive in this process) · "
              f"{'Redis Streams' if q.get('redis') else 'in-process (Redis unavailable)'}",
              f"interactive  running {q['interactive_running']} · queued {q['interactive_queued']}",
              f"background   running {q['background_running']} · queued {q['background_queued']}",
              f"send limit   {q['inflight']}/{q['limit']} · " + ("accepting new AI work" if q["accepting"]
                                                                  else "FULL - AI send buttons are disabled on every "
                                                                       "device"))


@command("models", "models", "AI providers, model runtimes and Docker Model Runner", noargs=True)
async def _models(shell: Shell, args: list[str], rest: str) -> None:
    from app.services.model_manager import get_manager

    shell.out("AI providers (failover order per route; probes never wake a model):")
    for p in monitor.provider_rows():
        mark = "✓" if p["available"] and p["enabled"] else ("–" if not p["enabled"] else "✗")
        note = "disabled" if not p["enabled"] else (p["last_error"][:60] if not p["available"] else "")
        shell.out(f"  {mark} {p['name']:<13} {_clip(p['label'], 28):<28} {ms(p['latency_ms']):>8}  {note}")
    shell.out("runtimes:")
    for rt in get_manager().status()["runtimes"]:
        reason = "" if rt["configured"] else f"  ({_clip(rt['reason'], 60)})"
        shell.out(f"  {rt['name']:<9} {rt['state']:<9} gpu:{rt['gpu']:<9} in use:{rt['inflight']}{reason}")
    rows = await monitor.dmr_models()
    shell.out("docker model ps: " + (", ".join(f"{r['model']} ({_clip(r['detail'], 40)})" for r in rows)
                                     if rows else "no model loaded (or Docker Model Runner unavailable)"))


@command("gpu", "gpu", "who owns the GPU, gateway hand-over state, utilisation", noargs=True)
async def _gpu(shell: Shell, args: list[str], rest: str) -> None:
    g = await monitor.gpu_overview()
    gw = await monitor.gateway_overview()
    shell.out(f"owner: {g['owner']} · handed over by the gateway: {'yes' if g['released'] else 'no'}")
    if gw.get("reachable"):
        h = gw["gpu_handover"]
        shell.out(f"gateway: {gw['pcs_online']}/{gw['pcs_total']} PC(s) online · slots {gw['slots_busy']}/"
                  f"{gw['slots_total']} · GPU hand-over state: {h['state']}{' by ' + h['by'] if h['by'] else ''}")
    else:
        shell.out("gateway control endpoint not reachable")
    for d in g["devices"] or []:
        shell.out(f"{d['name']} · {d['util_percent'] or 0:.0f}% · "
                  f"{d['mem_used_mb'] or 0:.0f}/{d['mem_total_mb'] or 0:.0f} MB · {d['temp_c'] or 0:.0f}°C · "
                  f"{d['power_w'] or 0:.0f} W")
    mem = g.get("memory")
    if mem:
        total = f"/{mem['total_mb']} MB" if mem["total_mb"] else " MB"
        free = f" · {mem['free_mb']} MB free" if mem["free_mb"] is not None else ""
        shell.out(f"GPU memory: {mem['used_mb']}{total} used · {mem['shared_mb']} MB in system RAM{free}")
    elif g["devices"] is None:
        shell.out("nvidia-smi not available on this computer")
    for rt in g["exclusive_runtimes"]:
        shell.out(f"  exclusive runtime {rt['name']}: {rt['state']}")


@command("devices", "devices", "browsers and device agents online", noargs=True)
async def _devices(shell: Shell, args: list[str], rest: str) -> None:
    d = await monitor.devices_overview(shell.db)
    shell.out(f"browsers online: {d['browsers_online']}")
    for b in d["browsers"]:
        shell.out(f"  {b['label']:<26} {b['ip']:<16} {b['tabs']} tab(s) · since {ago(b['since'])}")
    shell.out(f"device agents: {len(d['agents'])} paired · {d['agents_online']} online")
    for a in d["agents"]:
        state = "blocked" if a["blocked"] else ("online" if a["online"] else "offline")
        last = ago(datetime.fromisoformat(a["last_seen_at"])) if a["last_seen_at"] else "never"
        shell.out(f"  #{a['id']:<3} {_clip(a['name'], 24):<24} {a['os'] or '?':<10} {state:<8} last seen {last}")


SYSTEM_USAGE = 'system [question] | system troubleshoot | system fix <step>'


@command("system", SYSTEM_USAGE, "ask about this PC: why is it busy? who is using the gpu? how many devices? "
         "troubleshoot my connections", aliases=("--system",))
async def _system(shell: Shell, args: list[str], rest: str) -> None:
    from app.services import self_heal, system_diag

    if args and args[0].lower() == "fix" and len(args) <= 2:
        fix = self_heal.FIXES.get(args[1].lower()) if len(args) == 2 else None
        if fix is None:
            raise ShellError("usage: system fix <step> - steps: " + ", ".join(self_heal.FIXES)
                             + " (each one asks for your approval first)")
        await self_heal.request_fix(fix.id, user_id=shell.user.id)
        shell.out(f"Waiting for your approval: {fix.title} ({' '.join(fix.command)}). Nothing runs before you approve "
                  "it in the dialog.")
        return
    question = after_first(f"system {rest}")  # without the quotes of: system "why is it busy?"
    if question and not system_diag.classify(question) and not shell.explicit_system:
        raise ChatFallback()  # "system of a down songs?" is a question for the AI
    result = await system_diag.answer(question, troubleshoot=self_heal.get_healer().troubleshoot)
    shell.out(*result["lines"])


@command("elvin", "elvin --system [question]", "the same as `system`, as typed in a Windows terminal")
async def _elvin(shell: Shell, args: list[str], rest: str) -> None:
    if not args or args[0].lower() not in ("--system", "-system"):
        raise ChatFallback()  # "elvin, what's the weather?" is talk
    shell.explicit_system = True
    await _system(shell, args[1:], after_first(rest))


@command("uptime", "uptime", "how long Elvin Ace and this computer have been running", noargs=True)
async def _uptime(shell: Shell, args: list[str], rest: str) -> None:
    h = monitor.host_metrics()
    boot = h.get("boot_time")
    shell.out(f"Elvin Ace up {duration(h['uptime_s'])}"
              + (f" · computer up {duration(time.time() - boot)}" if boot else "")
              + (f" · CPU {h.get('cpu_percent', 0):.0f}% · RAM {h.get('ram_percent', 0):.0f}%" if "cpu_percent" in h
                 else ""))


@command("neofetch", "neofetch", "system information with style", noargs=True)
async def _neofetch(shell: Shell, args: list[str], rest: str) -> None:
    from app import __version__
    from app.services.queue import queue_stats

    h = monitor.host_metrics()
    q = await queue_stats()
    skills = await monitor.skill_counts(shell.db)
    memories = int((await shell.db.execute(select(func.count()).select_from(Memory))).scalar_one())
    providers = monitor.provider_rows()
    up = sum(1 for p in providers if p["enabled"] and p["available"])
    logo = ["      ▄▄▄▄▄▄▄      ", "    ▄█▀     ▀█▄    ", "   ██  ELVIN  ██   ", "   ██   ACE   ██   ",
            "    ▀█▄     ▄█▀    ", "      ▀▀▀▀▀▀▀      ", "                   ", "                   "]
    info = [f"{shell.user.email}@elvin-ace", "-" * 22,
            f"Version: {__version__}",
            f"OS: {platform.system()} {platform.release()} · Python {sys.version.split()[0]}",
            f"Uptime: {duration(h['uptime_s'])}",
            f"AI: {up}/{len(providers)} providers up · Gemma source {get_router_source()}",
            f"Queue: {q['running']} running · limit {q['limit']} · {'Redis' if q.get('redis') else 'local'}",
            f"Skills: {skills['loaded']} loaded / {skills['total']} · Memories: {memories}"]
    if "ram_total" in h:
        info.append(f"Memory: {size(h['ram_used'])} / {size(h['ram_total'])} · process {size(h['proc_rss'])}")
    for i in range(max(len(logo), len(info))):
        left = logo[i] if i < len(logo) else " " * 19
        shell.out(f"{left}  {info[i] if i < len(info) else ''}".rstrip())


def get_router_source() -> str:
    from app.services.llm_router import get_router

    return get_router().gemma_source


@command("date", "date", "server date and time", noargs=True)
async def _date(shell: Shell, args: list[str], rest: str) -> None:
    now = datetime.now().astimezone()
    shell.out(f"{now:%A %d %B %Y %H:%M:%S %Z} · UTC {datetime.now(UTC):%H:%M}")


@command("history", "history [n]", "the last commands typed on any of your devices")
async def _history(shell: Shell, args: list[str], rest: str) -> None:
    n = 20
    if args:
        try:
            n = max(1, min(HISTORY_MAX, int(args[0])))
        except ValueError as exc:
            raise ShellError("usage: history [n]") from exc
    history = list(await get_setting(shell.db, HISTORY_KEY, []) or [])
    items = history[-n:]
    start = len(history) - len(items) + 1
    for i, item in enumerate(items):
        stamp = datetime.fromtimestamp(item.get("t", 0)).strftime("%d %b %H:%M")
        shell.out(f"{start + i:>4}  {stamp}  {item.get('c', '')}")


@command("features", "features", "optional features (image, music, voice...) and why one is unavailable",
         noargs=True)
async def _features(shell: Shell, args: list[str], rest: str) -> None:
    from app.services.model_manager import get_manager

    for name, f in get_manager().feature_status().items():
        shell.out(f"{name:<11} {'available' if f['available'] else 'unavailable':<12} {f.get('state', ''):<8} "
                  f"{_clip(f.get('reason') or '', 70)}")


@command("clear", "clear", "clear the terminal (handled by your browser)", noargs=True)
async def _clear(shell: Shell, args: list[str], rest: str) -> None:
    return None


# --------------------------------------------------------------------------- skills
@command("skills", "skills [ls|load <name>|unload <name>|verify <name>|info <name>|untrusted]",
         "skill registry: counts, load/unload, re-verify checksum + integrity, details, untrusted files")
async def _skills(shell: Shell, args: list[str], rest: str) -> None:
    from app.models.skills import Skill

    sub = args[0].lower() if args else "ls"
    if sub in ("verify", "info", "untrusted"):
        from app.skills.loader import terminal_command

        res = await terminal_command([sub, *args[1:2]])
        for line in res.get("lines") or []:
            shell.out(str(line))
        if not res.get("ok", True):
            raise ShellError(res.get("error") or f"skills {sub} failed")
        return
    if sub in ("load", "unload"):
        if len(args) < 2:
            raise ShellError(f"usage: skills {sub} <name>")
        name = args[1].strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
            raise ShellError("invalid skill name")
        result = await _tool(shell, f"skills.{sub}", {"name": name})
        if result is None:
            result = await _registry_call(shell, sub, name)
        if result is None:
            raise ShellError("the skills engine is not loaded - skills cannot be loaded or unloaded right now")
        if not result.get("ok", False):
            raise ShellError(f"skills {sub} {name}: {result.get('error') or result.get('message') or 'refused'}")
        shell.out(f"✓ {_tool_message(result, f'skill {name} {sub}ed')}")
        await _sync(shell.user.id, "skill", "update", name)
        return
    if sub not in ("ls", "list"):
        raise ShellError("usage: skills [ls|load <name>|unload <name>|verify <name>|info <name>|untrusted]")
    counts = await monitor.skill_counts(shell.db)
    shell.out(f"{counts['total']} skill(s): {counts['loaded']} loaded · {counts['unloaded']} unloaded · "
              f"{counts['invalid']} invalid/tampered · {counts['pending']} pending approval")
    rows = (await shell.db.execute(select(Skill).order_by(Skill.status, Skill.name).limit(40))).scalars().all()
    for s in rows:
        shell.out(f"  {s.status:<9} {s.name:<28} {_clip(s.title, 40)}{'  (built-in)' if s.builtin else ''}")


async def _registry_call(shell: Shell, action: str, name: str) -> dict[str, Any] | None:
    from app.skills import registry

    fn = None
    for attr in (f"{action}_skill", action):
        candidate = getattr(registry, attr, None)
        if callable(candidate):
            fn = candidate
            break
    if fn is None:
        return None
    params = list(inspect.signature(fn).parameters)
    result = fn(shell.db, name) if params and params[0] in ("db", "session") else fn(name)
    if inspect.isawaitable(result):
        result = await result
    await shell.db.commit()
    if isinstance(result, dict):
        return result
    return {"ok": bool(result) if result is not None else True}


# --------------------------------------------------------------------------- productivity
@command("todo", "todo [ls [all]|add <title>|done <id>]", "your to-do list", group="Productivity")
async def _todo(shell: Shell, args: list[str], rest: str) -> None:
    sub = args[0].lower() if args else "ls"
    if sub in ("ls", "list"):
        show_all = len(args) > 1 and args[1].lower() in ("all", "-a")
        stmt = select(Todo)
        if not show_all:
            stmt = stmt.where(Todo.done.is_(False))
        rows = (await shell.db.execute(stmt.order_by(Todo.done, Todo.priority, Todo.due_at.is_(None), Todo.due_at,
                                                     Todo.id.desc()).limit(25))).scalars().all()
        if not rows:
            shell.out("nothing to do 🎉" if not show_all else "no to-dos")
            return
        for t in rows:
            due = f" · due {_aware(t.due_at):%d %b %H:%M}" if t.due_at else ""
            prio = {1: " !", 3: " ·"}.get(t.priority, "")
            shell.out(f"#{t.id:<4} [{'x' if t.done else ' '}]{prio} {_clip(t.title, 80)}{due}")
        return
    if sub == "add":
        title = after_first(rest)
        if not title:
            raise ShellError("usage: todo add <title>")
        title = title[:300]
        result = await _tool(shell, "todo.add", {"title": title})
        if result is not None:
            if not result.get("ok", False):
                raise ShellError(f"todo add: {result.get('error') or 'refused'}")
            new_id = (result.get("todo") or {}).get("id")
            shell.out(f"✓ {_tool_message(result, f'added to-do #{new_id}: {title}' if new_id else 'added: ' + title)}")
            return
        await enforce_count(shell.db, Todo, "todos_total", what="to-dos")
        todo = Todo(title=title, priority=2)
        shell.db.add(todo)
        await shell.db.commit()
        await _sync(shell.user.id, "todo", "create", todo.id)
        shell.out(f"✓ added to-do #{todo.id}: {title}")
        return
    if sub in ("done", "complete", "check"):
        if len(args) < 2 or not args[1].lstrip("#").isdigit():
            raise ShellError("usage: todo done <id>")
        todo_id = int(args[1].lstrip("#"))
        result = await _tool(shell, "todo.complete", {"todo_id": todo_id})
        if result is not None:
            if not result.get("ok", False):
                raise ShellError(f"todo done: {result.get('error') or 'refused'}")
            shell.out(f"✓ {_tool_message(result, f'completed #{todo_id}')}")
            return
        todo = await shell.db.get(Todo, todo_id)
        if todo is None:
            raise ShellError(f"no to-do #{todo_id}")
        todo.done = True
        todo.done_at = datetime.now(UTC)
        await shell.db.commit()
        await _sync(shell.user.id, "todo", "update", todo.id)
        shell.out(f"✓ done: #{todo.id} {_clip(todo.title, 80)}")
        return
    raise ShellError("usage: todo [ls [all]|add <title>|done <id>]")


@command("note", "note [ls [query]|add <title> [| body]|show <id>]", "your notes", group="Productivity",
         aliases=("notes",))
async def _note(shell: Shell, args: list[str], rest: str) -> None:
    from app.services import vectors

    sub = args[0].lower() if args else "ls"
    if sub in ("ls", "list", "search"):
        query = after_first(rest) if args else ""
        if query:
            hits = await vectors.hybrid_search(shell.db, Note, query, task="search",
                                               text_of=lambda n: f"{n.title}\n{n.body}", k=10)
            rows = [n for n, _ in hits]
        else:
            rows = (await shell.db.execute(select(Note).order_by(Note.pinned.desc(), Note.updated_at.desc())
                                           .limit(15))).scalars().all()
        if not rows:
            shell.out("no notes" + (f" match “{query}”" if query else ""))
            return
        for n in rows:
            shell.out(f"#{n.id:<4} {'📌 ' if n.pinned else ''}{_clip(n.title, 60)} · {ago(n.updated_at)}")
        return
    if sub == "add":
        text = after_first(rest)
        title, _, body = text.partition("|")
        title, body = title.strip()[:200], body.strip()[:20000]
        if not title:
            raise ShellError("usage: note add <title> [| body]")
        result = await _tool(shell, "notes.add", {"title": title, "body": body})
        if result is not None:
            if not result.get("ok", False):
                raise ShellError(f"note add: {result.get('error') or 'refused'}")
            new_id = (result.get("note") or {}).get("id")
            done = f"saved note #{new_id}: {title}" if new_id else f"note saved: {title}"
            shell.out(f"✓ {_tool_message(result, done)}")
            return
        await enforce_count(shell.db, Note, "notes_total", what="notes")
        note = Note(title=title, body=body, tags=[])
        note.embedding = await vectors.embed_document(f"{title}\n{body}", title=title)
        shell.db.add(note)
        await shell.db.commit()
        await _sync(shell.user.id, "note", "create", note.id)
        shell.out(f"✓ saved note #{note.id}: {title}")
        return
    if sub == "show":
        if len(args) < 2 or not args[1].lstrip("#").isdigit():
            raise ShellError("usage: note show <id>")
        note = await shell.db.get(Note, int(args[1].lstrip("#")))
        if note is None:
            raise ShellError(f"no note #{args[1]}")
        shell.out(f"# {note.title}  ({ago(note.updated_at)})")
        body = (note.body or "").splitlines() or ["(empty)"]
        shell.out(*body[:40])
        if len(body) > 40:
            shell.out(f"… {len(body) - 40} more line(s) - open the Notes page")
        return
    raise ShellError("usage: note [ls [query]|add <title> [| body]|show <id>]")


_WHEN_START = re.compile(r"(?:^|\s)(?=(?:in\s+(?:\d+(?:\.\d+)?|an?|half\s+an)\s*\w|today\b|tonight\b|tomorrow\b|"
                         r"next\s+\w|this\s+(?:morning|afternoon|evening|weekend)\b|"
                         r"on\s+(?:mon|tue|wed|thu|fri|sat|sun)\w*\b|at\s+\d|every\s+\w|"
                         r"\d{4}-\d{2}-\d{2}|\d{1,2}[:.]\d{2}\b|\d{1,2}\s*(?:am|pm)\b))", re.I)


def split_reminder(rest: str) -> tuple[str, str]:
    """'call mom tomorrow at 9am' -> ('call mom', 'tomorrow at 9am'). Also 'what | when' and quoted pairs."""
    rest = rest.strip()
    if "|" in rest:
        what, _, when = rest.partition("|")
        return what.strip(), when.strip()
    if rest[:1] in ("'", '"'):
        try:
            parts = shlex.split(rest)
        except ValueError:
            parts = []
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
    for m in _WHEN_START.finditer(rest):
        idx = m.end()
        what, when = rest[:idx].strip(), rest[idx:].strip()
        if what and when:
            return what, when
    return rest, ""


@command("remind", "remind <what> <when>", "set a reminder - e.g. remind call mom tomorrow at 9am",
         group="Productivity")
async def _remind(shell: Shell, args: list[str], rest: str) -> None:
    what, when = split_reminder(rest)
    if not what:
        raise ShellError("usage: remind <what> <when> - e.g. `remind stretch in 20 minutes`, "
                         "`remind call mom tomorrow at 9am` or `remind pay rent | 2027-01-01 09:00`")
    # Without a recognisable time phrase the whole sentence goes to the reminder tool, which parses it itself.
    args = {"text": what[:1000], "when": when[:200]} if when else {"text": what[:1000]}
    try:
        result = await _tool(shell, "reminder.add", args)
    except ShellError as exc:
        raise ShellError("remind: no time found - use e.g. `remind stretch in 20 minutes`") from exc
    if result is None:
        raise ShellError("reminders are not available (the reminders module is not loaded) - nothing was saved")
    if not result.get("ok", False):
        raise ShellError(f"remind: {result.get('error') or 'could not understand the time'}")
    at = result.get("remind_at") or result.get("when") or when
    shell.out(f"✓ {_tool_message(result, f'reminder set: {what} ({at})')}")


# --------------------------------------------------------------------------- AI & memory
def _memory_line(m: Memory, reveal: bool = False) -> str:
    label = MEMORY_KINDS.get(m.kind, m.kind)
    sensitive = m.kind in SENSITIVE_KINDS or bool((m.meta or {}).get("sensitive"))
    content = "•••• (sensitive - add --reveal)" if sensitive and not reveal else _clip(m.content, 110)
    scope = ""
    if m.invalidated_at:
        scope = " · invalidated"
    elif m.valid_until:
        until = _aware(m.valid_until)
        scope = f" · valid until {until:%d %b %H:%M}" if until and until > datetime.now(UTC) else " · expired"
    return f"[{label}] {content}{scope}"


@command("memory", "memory <query> [--reveal]", "what Elvin remembers about you (semantic search)",
         group="AI & memory", aliases=("mem", "recall"))
async def _memory(shell: Shell, args: list[str], rest: str) -> None:
    from app.services import vectors

    reveal = "--reveal" in args
    query = " ".join(a for a in args if a != "--reveal").strip()
    if not query:
        raise ShellError("usage: memory <query> - e.g. `memory what music do I like`")
    hits = await vectors.hybrid_search(shell.db, Memory, query, task="memory", text_of=lambda m: m.content, k=8,
                                       where=[Memory.invalidated_at.is_(None)],
                                       recent_fallback=Memory.created_at.desc(), min_score=MIN_SIMILARITY)
    if not hits:
        shell.out(f"nothing remembered about “{query}”")
        return
    for m, _score in hits:
        shell.out(f"#{m.id:<5} {_memory_line(m, reveal)}")


@command("search", "search <query>", "search memories, chats, messages and notes at once", group="AI & memory",
         aliases=("find",))
async def _search(shell: Shell, args: list[str], rest: str) -> None:
    from app.services import vectors

    query = rest.strip()
    if not query:
        raise ShellError("usage: search <query>")
    found = 0
    mems = await vectors.hybrid_search(shell.db, Memory, query, task="memory", text_of=lambda m: m.content, k=5,
                                       where=[Memory.invalidated_at.is_(None)], min_score=MIN_SIMILARITY)
    if mems:
        shell.out("memories:")
        for m, _ in mems:
            shell.out(f"  #{m.id:<5} {_memory_line(m)}")
        found += len(mems)
    # Chat titles are encrypted at rest: match them in Python over the most recent chats.
    needle = query.casefold()[:100]
    recent = (await shell.db.execute(select(Chat).order_by(Chat.last_message_at.desc().nulls_last(), Chat.id.desc())
                                     .limit(CHAT_TITLE_SCAN))).scalars().all()
    chats = [c for c in recent if needle in (c.title or "").casefold()][:5]
    if chats:
        shell.out("chats:")
        for c in chats:
            shell.out(f"  #{c.id:<5} {_clip(c.title, 70)} · {c.message_count} msg · /chat/{c.id}")
        found += len(chats)
    msgs = await vectors.hybrid_search(shell.db, Message, query, task="chat", text_of=lambda m: m.content, k=5,
                                       where=[Message.role.in_(("user", "assistant"))], min_score=MIN_SIMILARITY)
    if msgs:
        shell.out("messages:")
        for m, _ in msgs:
            shell.out(f"  chat #{m.chat_id:<4} {m.role:<9} {_clip(m.content, 90)}")
        found += len(msgs)
    notes = await vectors.hybrid_search(shell.db, Note, query, task="search", text_of=lambda n: f"{n.title}\n{n.body}",
                                        k=3, min_score=MIN_SIMILARITY)
    if notes:
        shell.out("notes:")
        for n, _ in notes:
            shell.out(f"  #{n.id:<5} {_clip(n.title, 80)}")
        found += len(notes)
    if not found:
        shell.out(f"no results for “{query}”")


async def terminal_chat(db: AsyncSession, *, create: bool, effort: str = "medium") -> Chat | None:
    """The "Terminal" chat that ``ask`` / talk / ``code`` / ``do`` write into (a new one when it is full)."""
    from app.services import chat_service as cs

    recent = (await db.execute(select(Chat).where(Chat.archived.is_(False))
                               .order_by(Chat.id.desc()).limit(CHAT_TITLE_SCAN))).scalars().all()
    chat = next((c for c in recent if c.title == TERMINAL_CHAT_TITLE), None)  # titles are encrypted at rest
    if create and (chat is None or chat.message_count >= LIMITS["messages_per_chat"] - 2):
        character_id = chat.character_id if chat is not None else None
        chat = await cs.create_chat(db, title=TERMINAL_CHAT_TITLE, effort=effort)
        chat.character_id = character_id  # the terminal's character (``chars use``) carries over
    return chat


async def queue_question(shell: Shell, prompt: str, *, kind: str = "chat.turn", via: str = "terminal") -> str:
    """Queue a chat turn (``kind`` = chat.turn, or the coding route) in the Terminal chat; the answer is printed in
    every open terminal when it is ready, and this browser is told which job to follow (voice on reads it aloud)."""
    from app.core.config import get_settings
    from app.core.guards import spam_guard
    from app.services import chat_service as cs
    from app.services.bg import spawn
    from app.services.queue import enqueue
    from app.services.realtime import sync

    prompt = prompt.strip()
    if not prompt:
        raise ShellError("usage: ask <prompt>")
    if len(prompt) > LIMITS["message_chars"]:
        raise ShellError(f"prompt too long (max {LIMITS['message_chars']} characters)")
    await spam_guard(shell.user.id, f"terminal:{prompt}")
    effort = (shell.user.prefs or {}).get("default_effort", "medium")
    effort = effort if effort in EFFORTS else "medium"
    db = shell.db
    chat = await terminal_chat(db, create=True, effort=effort)
    assert chat is not None
    user_msg = await cs.add_message(db, chat, "user", prompt, meta={"effort": effort, "via": via})
    assistant = await cs.add_message(db, chat, "assistant", "", status="pending",
                                     meta={"effort": effort, "reply_to": user_msg.id})
    await db.commit()
    try:
        job_id = await enqueue(kind, {"chat_id": chat.id, "user_message_id": user_msg.id,
                                      "assistant_message_id": assistant.id, "effort": effort},
                               title=f"Terminal: {_clip(prompt, 40)}", chat_id=chat.id, user_id=shell.user.id)
    except HTTPException as exc:
        await db.delete(assistant)
        await db.delete(user_msg)
        chat.message_count = max(0, chat.message_count - 2)
        await db.commit()
        raise ShellError(str(exc.detail)) from exc
    assistant.job_id = job_id
    await db.commit()
    await sync(shell.user.id, "message", "create", user_msg.id, cs.message_dict(user_msg))
    await sync(shell.user.id, "message", "create", assistant.id, cs.message_dict(assistant))
    await sync(shell.user.id, "chat", "update", chat.id, cs.chat_dict(chat))
    s = get_settings()
    # Tests on SQLite run background coroutines later, one by one (app/services/bg.py): never wait there.
    wait_s = 0 if (s.is_test and s.is_sqlite) else RELAY_TIMEOUT_S
    spawn(relay_answer(job_id, assistant.id, chat.id, shell.user.id, timeout_s=wait_s),
          name=f"terminal-ask-{job_id[:8]}")
    shell.client["job"] = {"id": job_id, "chat_id": chat.id, "message_id": assistant.id}
    route = " · coding model" if kind == CODE_JOB else ""
    shell.out(f"queued job {job_id[:8]} (effort {effort}{route}) - the answer streams into chat #{chat.id} "
              f"(/chat/{chat.id}) and is printed here when it is ready")
    return job_id


async def talk(shell: Shell, text: str, *, note: str = "") -> None:
    """Plain text that is not a command (NEURONYX "command-line talking"): a question for the AI, like ``ask``."""
    shell.out(note or "› asking the AI…")
    await queue_question(shell, text, via="terminal:talk")


@command("ask", "ask <prompt>", "ask the AI - queued like a chat message; the answer is printed here when ready",
         group="AI & memory")
async def _ask(shell: Shell, args: list[str], rest: str) -> None:
    if not rest.strip():
        raise ShellError("usage: ask <prompt>")
    await queue_question(shell, rest)


@command("code", "code <request>", "a coding question, answered by the coding model (Qwen Coder first)",
         group="AI & memory")
async def _code(shell: Shell, args: list[str], rest: str) -> None:
    if not rest.strip():
        raise ShellError("usage: code <request> - e.g. `code a python function that validates an IBAN`")
    await queue_question(shell, rest, kind=CODE_JOB, via="terminal:code")


@command("do", "do <task in plain words>", "hand a task to the agent (e-mail, document, reminder, music…) - "
         "risky steps ask for approval first", group="AI & memory")
async def _do(shell: Shell, args: list[str], rest: str) -> None:
    task = rest.strip()
    if not task:
        raise ShellError("usage: do <task> - e.g. `do remind me to stretch in 20 minutes` or "
                         "`do write a one-page brief on solar energy`")
    try:
        from app.services import planner

        intent = planner.detect_intents(task)
        reads_like_task = intent.actionable or planner.needs_intent_fallback(task, intent)
        found = [i for i in intent.intents if i not in ("general",)] if intent.actionable else []
    except ImportError:  # the agent layer is optional: the chat turn still answers
        reads_like_task, found = True, []
    if found:
        shell.out(f"◆ task: {', '.join(found)} - the agent plans and runs it; risky steps (send, delete, post, "
                  "pay, power…) open an approval dialog first")
    elif reads_like_task:
        shell.out("◆ task - the agent works out the steps; risky ones open an approval dialog first")
    else:
        shell.out("› no concrete task found in that - asking the AI instead")
    await queue_question(shell, task, via="terminal:do")


@job_handler(CODE_JOB, lane="interactive", timeout_s=1800, max_attempts=1, title="Terminal: code")
async def _code_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    """The ``code`` command: the chat turn on the coding route (no planner, no tools)."""
    from app.db.session import get_sessionmaker
    from app.services import agent
    from app.services.llm_router import LLMResult, LLMUnavailable, StreamBroken, get_router
    from app.services.realtime import sync

    chat_id = int(payload["chat_id"])
    user_message_id = int(payload["user_message_id"])
    assistant_id = int(payload["assistant_message_id"])
    effort = payload.get("effort") if payload.get("effort") in EFFORTS else "medium"
    await ctx.step("Asking the coding model (Qwen Coder first, then the fallbacks)…")
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        user_msg = await db.get(Message, user_message_id)
        if chat is None or user_msg is None:
            raise ValueError("chat or message no longer exists")
        messages = await agent.build_messages(db, chat, user_msg.content, extra_system=CODE_SYSTEM)
    meta: dict[str, Any] = {"effort": effort, "route": "code", "via": "terminal:code"}

    async def on_provider(res: LLMResult) -> None:
        meta.update({"provider": res.provider, "model": res.model, "fallback": res.fallback})
        await ctx.event("job.provider", {"provider": res.provider, "model": res.model, "fallback": res.fallback,
                                         "message_id": assistant_id})

    parts: list[str] = []
    status = "done"
    started = last_save = time.monotonic()
    try:
        async for piece in get_router().stream(messages, route="code", effort=effort, on_provider=on_provider):
            parts.append(piece)
            await ctx.delta(piece)
            if time.monotonic() - last_save > 1.5:
                last_save = time.monotonic()
                await _save_answer(assistant_id, "".join(parts), "streaming", meta)
            if ctx.cancelled():
                status = "stopped"
                break
    except StreamBroken as exc:
        parts = [exc.partial, f"\n\n_(The model stopped mid-answer: {exc.provider}. The partial reply is kept.)_"]
        status = "error"
    except LLMUnavailable as exc:
        parts = [f"⚠️ No AI model is reachable right now. {exc}"]
        status = "error"
    await ctx.flush()
    text = "".join(parts).strip() or "…"
    meta["latency_ms"] = int((time.monotonic() - started) * 1000)
    await _save_answer(assistant_id, text, status, meta)
    await sync(None, "message", "update", assistant_id, {"chat_id": chat_id, "status": status})
    return {"message_id": assistant_id, "status": status, "provider": meta.get("provider")}


async def _save_answer(message_id: int, text: str, status: str, meta: dict[str, Any]) -> None:
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        if msg is None:
            return
        msg.content = text
        msg.status = status
        msg.meta = {**(msg.meta or {}), **meta}
        await db.commit()


@command("voice", "voice [on|off]", "talk out loud: read the AI's answers to what you ask here aloud (this browser)",
         group="AI & memory")
async def _voice(shell: Shell, args: list[str], rest: str) -> None:
    arg = args[0].lower() if args else "toggle"
    if len(args) > 1 or arg not in ("on", "off", "toggle", "status"):
        raise ChatFallback()  # "voice cloning, how does it work?"
    shell.client["voice"] = {"on": True, "off": False}.get(arg, arg)
    if arg == "on":
        shell.out("voice ON - answers to what you ask or type here are read aloud (the terminal character's voice, "
                  "then Kokoro, then this browser's own voice)")
    elif arg == "off":
        shell.out("voice OFF - answers are printed only")


@command("say", "say <text>", "speak a text aloud in this browser (in the terminal character's voice)",
         group="AI & memory")
async def _say(shell: Shell, args: list[str], rest: str) -> None:
    text = rest.strip()
    if not text:
        raise ShellError("usage: say <text>")
    chat = await terminal_chat(shell.db, create=False)
    shell.client["say"] = {"text": text[:2000], "chat_id": chat.id if chat is not None and chat.character_id else None}
    shell.out(f"🔊 {_clip(text, 200)}")


def _voice_label(c: Any) -> str:
    if getattr(c, "voice_mode", "") == "clone" and getattr(c, "voice_name", None):
        return "cloned voice"
    return f"kokoro:{c.voice_name}" if getattr(c, "voice_name", None) else "default voice"


@command("chars", "chars [ls] | chars use <name|id> | chars off", "characters (persona + voice) for terminal talk",
         group="AI & memory", aliases=("characters",))
async def _chars(shell: Shell, args: list[str], rest: str) -> None:
    from app.models.media import Character
    from app.services import chat_service as cs
    from app.services.realtime import sync

    sub = args[0].lower() if args else "ls"
    people = list((await shell.db.execute(select(Character).order_by(Character.name))).scalars().all())
    chat = await terminal_chat(shell.db, create=False)
    active = chat.character_id if chat is not None else None
    if sub in ("ls", "list"):
        if len(args) > 1:
            raise ChatFallback()
        if not people:
            shell.out("no characters yet - create one on the Characters page (/characters)")
            return
        for c in people:
            shell.out(f"{'*' if c.id == active else ' '} #{c.id:<4} {_clip(c.name, 24):<24} {_voice_label(c):<16} "
                      f"{_clip(c.persona or '', 60)}")
        shell.out("* = answers in the terminal · chars use <name> switches · chars off = plain Elvin")
        return
    if sub in ("off", "none", "reset"):
        if chat is not None and chat.character_id:
            chat.character_id = None
            await shell.db.commit()
            await sync(shell.user.id, "chat", "update", chat.id, cs.chat_dict(chat))
        shell.out("✓ the terminal talks as plain Elvin again")
        return
    if sub != "use":
        raise ChatFallback()  # "chars in a tweet?" and other sentences
    wanted = after_first(rest)
    if not wanted:
        raise ShellError("usage: chars use <name|id> - see `chars`")
    match = next((c for c in people if wanted.lstrip("#").isdigit() and c.id == int(wanted.lstrip("#"))), None)
    if match is None:
        exact = [c for c in people if c.name.casefold() == wanted.casefold()]
        prefix = [c for c in people if c.name.casefold().startswith(wanted.casefold())]
        if not exact and len(prefix) > 1:
            raise ShellError(f"“{wanted}” matches {', '.join(c.name for c in prefix[:6])} - type more of the name")
        match = (exact or prefix or [None])[0]
    if match is None:
        raise ShellError(f"no character named “{wanted}” (see `chars`)")
    chat = await terminal_chat(shell.db, create=True)
    assert chat is not None
    chat.character_id = match.id
    await shell.db.commit()
    await sync(shell.user.id, "chat", "update", chat.id, cs.chat_dict(chat))
    shell.out(f"✓ {match.name} now answers in the terminal (persona) and speaks `say` and voice-on answers "
              f"({_voice_label(match)})")


@command("chats", "chats [words]", "your recent chats with their ids (to export one)", group="AI & memory")
async def _chats(shell: Shell, args: list[str], rest: str) -> None:
    needle = rest.strip().casefold()[:100]
    rows = (await shell.db.execute(select(Chat).order_by(Chat.last_message_at.desc().nulls_last(), Chat.id.desc())
                                   .limit(CHAT_TITLE_SCAN))).scalars().all()
    if needle:  # titles are encrypted at rest: matched here, never in SQL
        rows = [c for c in rows if needle in (c.title or "").casefold()]
    if not rows:
        shell.out("no chats" + (f" match “{rest.strip()}”" if needle else " yet"))
        return
    for c in rows[:15]:
        when = ago(c.last_message_at or c.created_at)
        shell.out(f"#{c.id:<5} {_clip(c.title, 56):<56} {c.message_count:>4} msg · {when}"
                  + (" · archived" if c.archived else ""))
    shell.out("export <id> [md|txt|json] downloads one")


@command("export", "export [<chat-id>|last] [md|txt|json]", "download a chat as Markdown, plain text or JSON",
         group="AI & memory")
async def _export(shell: Shell, args: list[str], rest: str) -> None:
    fmt = "md"
    target: int | None = None
    for arg in args:
        low = arg.lower().lstrip(".")
        if low in EXPORT_FORMATS:
            fmt = {"markdown": "md", "text": "txt"}.get(low, low)
        elif arg.lstrip("#").isdigit():
            target = int(arg.lstrip("#"))
        elif low not in ("last", "latest", "recent", "chat", "as"):
            raise ChatFallback()  # "export my notes as a pdf" is a request for the AI
    if target is None:
        chat = (await shell.db.execute(select(Chat).order_by(Chat.last_message_at.desc().nulls_last(),
                                                             Chat.id.desc()).limit(1))).scalar()
        if chat is None:
            raise ShellError("export: there are no chats yet")
    else:
        chat = await shell.db.get(Chat, target)
        if chat is None:
            raise ShellError(f"export: no chat #{target} (see `chats`)")
    url = f"/api/chats/{chat.id}/export?format={fmt}"
    shell.client["download"] = url
    shell.out(f"chat #{chat.id} “{_clip(chat.title, 60)}” -> {EXPORT_FORMATS[fmt]}, {chat.message_count} "
              "message(s) - downloading in this browser", f"(direct link: {url})")


# --------------------------------------------------------------------------- self-test (parallel workers)
@command("selftest", "selftest [jobs] [seconds]", "watch the parallel workers: N sleeping jobs of S seconds "
         "(default one per worker, 2 s)")
async def _selftest(shell: Shell, args: list[str], rest: str) -> None:
    from app.core.config import get_settings
    from app.services.bg import spawn
    from app.services.queue import enqueue

    s = get_settings()
    workers = max(1, int(s.QUEUE_WORKERS))
    try:
        count = int(args[0]) if args else workers
        seconds = float(args[1]) if len(args) > 1 else 2.0
    except ValueError as exc:
        raise ShellError("usage: selftest [jobs 1-16] [seconds 0.1-10] - e.g. `selftest 8 1.5`") from exc
    if len(args) > 2 or not 1 <= count <= SELFTEST_MAX_JOBS or not 0.1 <= seconds <= SELFTEST_MAX_SECONDS:
        raise ShellError(f"selftest: 1-{SELFTEST_MAX_JOBS} jobs of 0.1-{SELFTEST_MAX_SECONDS:g} seconds")
    ids = [await enqueue(SELFTEST_JOB, {"seconds": seconds, "n": n, "of": count},
                         title=f"Self-test {n}/{count} ({seconds:g} s)", user_id=shell.user.id, enforce_limit=False)
           for n in range(1, count + 1)]
    wait_s = 0 if (s.is_test and s.is_sqlite) else SELFTEST_WATCH_S
    spawn(watch_selftest(ids, seconds, shell.user.id, timeout_s=wait_s), name="terminal-selftest")
    shell.out(f"spawned {count} job(s) × {seconds:g} s on {workers} parallel worker(s): "
              + " ".join(j[:8] for j in ids),
              "watch them run here; a summary follows when they are done (AI sends wait while the self-test fills "
              "the queue · kill <id> stops one)")


@job_handler(SELFTEST_JOB, lane="interactive", timeout_s=60, max_attempts=1, title="Self-test")
async def _selftest_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    seconds = min(SELFTEST_MAX_SECONDS, max(0.1, float(payload.get("seconds") or 1.0)))
    n, of = int(payload.get("n") or 1), int(payload.get("of") or 1)
    await ctx.step(f"self-test {n}/{of}: sleeping {seconds:g} s")
    started = time.monotonic()
    for _ in range(4):
        await asyncio.sleep(seconds / 4)
        ctx.check_cancel()
    return {"slept_s": round(time.monotonic() - started, 2), "n": n}


async def watch_selftest(job_ids: list[str], seconds: float, user_id: int | None, *,
                         timeout_s: float = SELFTEST_WATCH_S) -> str:
    """Wait for the self-test jobs, then print one summary line: wall time vs. the serial time."""
    from app.db.session import get_sessionmaker
    from app.services.activity import log_activity

    deadline = time.monotonic() + timeout_s
    while True:
        async with get_sessionmaker()() as db:
            rows = (await db.execute(select(Job.status, Job.started_at, Job.finished_at)
                                     .where(Job.id.in_(job_ids)))).all()
        done = [r for r in rows if r[0] in FINISHED_JOB_STATES]
        if len(done) >= len(job_ids) or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)
    if len(done) < len(job_ids):
        if timeout_s:
            await log_activity(f"selftest: {len(done)}/{len(job_ids)} finished after {timeout_s:.0f} s - the workers "
                               "are busy", level="warn", source="selftest", user_id=user_id)
        return "timeout"
    ok = sum(1 for r in rows if r[0] == "succeeded")
    starts = [_aware(r[1]) for r in rows if r[1]]
    ends = [_aware(r[2]) for r in rows if r[2]]
    wall = max(0.0, (max(ends) - min(starts)).total_seconds()) if starts and ends else 0.0
    serial = seconds * len(job_ids)
    speed = f" → {serial / wall:.1f}× faster than one after another" if wall > 0 else ""
    await log_activity(f"selftest: {ok}/{len(job_ids)} ok · {serial:g} s of work in {wall:.1f} s wall time{speed}",
                       level="ok" if ok == len(job_ids) else "warn", source="selftest", user_id=user_id)
    return "done"


async def relay_answer(job_id: str, message_id: int, chat_id: int, user_id: int,
                       timeout_s: float = RELAY_TIMEOUT_S) -> str:
    """Wait for the chat job, then print its answer in every open terminal (live only, never stored as a log line:
    chat messages are encrypted at rest and must not be copied into plaintext logs)."""
    from app.db.session import get_sessionmaker
    from app.services.activity import log_activity

    deadline = time.monotonic() + timeout_s
    delay = 0.0  # look once right away, then poll with a growing interval
    status = "timeout"
    content = ""
    error = ""
    while True:
        if delay:
            await asyncio.sleep(delay)
        delay = min(3.0, delay + 1.0)
        async with get_sessionmaker()() as db:
            job = await db.get(Job, job_id)
            if job is None:
                return "missing"
            if job.status in FINISHED_JOB_STATES:
                status = job.status
                # Never the raw text (SQL, bound parameters, enc1: values): that stays in the server log and job row.
                error = scrub_error(job.error, 200) if job.error else ""
                msg = await db.get(Message, message_id)
                content = msg.content if msg else ""
                break
        if time.monotonic() >= deadline:
            break
    if status == "succeeded" and content.strip():
        lines = content.strip().splitlines()
        await log_activity(f"answer (chat #{chat_id}):", level="ok", source="ask", user_id=user_id, persist=False)
        for line in lines[:ANSWER_LINES_MAX]:
            await log_activity(line[:400] or " ", level="info", source="ask", user_id=user_id, persist=False)
        if len(lines) > ANSWER_LINES_MAX:
            await log_activity(f"… {len(lines) - ANSWER_LINES_MAX} more line(s) in /chat/{chat_id}", level="info",
                               source="ask", user_id=user_id, persist=False)
    elif status != "timeout":
        await log_activity(f"ask {job_id[:8]} {status}{': ' + error if error else ''}", level="error",
                           source="ask", user_id=user_id, persist=False)
    return status


# --------------------------------------------------------------------------- account
@command("whoami", "whoami", "your account, this device and the devices online", group="Account", noargs=True)
async def _whoami(shell: Shell, args: list[str], rest: str) -> None:
    from app.core.config import get_settings
    from app.models.user_session import UserSession

    u = shell.user
    row = await shell.db.get(UserSession, shell.session_digest) if shell.session_digest else None
    device = (row.device_label if row and row.device_label else "this browser")
    since = f" · signed in {ago(row.created_at)}" if row else ""
    shell.out(f"{u.email} (the single Elvin Ace account) · {device} ({shell.ip}){since}")
    sessions = int((await shell.db.execute(select(func.count()).select_from(UserSession)
                                           .where(UserSession.user_id == u.id))).scalar_one())
    d = await monitor.devices_overview(shell.db)
    prefs = u.prefs or {}
    shell.out(f"logins: {sessions}/{LIMITS['sessions_total']} · online now: {d['browsers_online']} browser(s), "
              f"{d['agents_online']} device agent(s)")
    shell.out(f"theme {prefs.get('theme', 'dark')} · default effort {prefs.get('default_effort', 'medium')} · "
              f"legal notice {'accepted' if u.legal_accepted == get_settings().LEGAL_VERSION else 'not accepted'}")


@command("apikey", "apikey [ls|new <name>|revoke <id> -y]", "API keys for the OpenAI-compatible API (/v1)",
         group="Account", aliases=("apikeys",))
async def _apikey(shell: Shell, args: list[str], rest: str) -> None:
    from app.services import api_keys, api_policy
    from app.services.notifications import audit

    sub = args[0].lower() if args else "ls"
    if sub in ("ls", "list"):
        rows = (await shell.db.execute(select(ApiKey).order_by(ApiKey.revoked, ApiKey.id.desc()).limit(30))
                ).scalars().all()
        if not rows:
            shell.out("no API keys - create one with `apikey new <name>` or on the Settings page")
        for k in rows:
            shell.out(f"#{k.id:<4} {k.prefix}…  {_clip(k.name, 30):<30} {'REVOKED' if k.revoked else 'active':<8} "
                      f"last used {ago(k.last_used_at)}")
        return
    if sub == "new":
        name = after_first(rest)
        try:
            row, raw = await api_keys.create_key(shell.db, name)
        except api_keys.ApiKeyError as exc:
            raise ShellError(str(exc)) from exc
        await api_policy.ensure(shell.db, row)  # its policy (least rights) and its chat
        await shell.db.commit()
        await audit("api_key.create", row.name, {"id": row.id, "via": "terminal"}, ip=shell.ip)
        await _sync(shell.user.id, "api_key", "create", row.id)
        shell.out(f"✓ API key #{row.id} “{row.name}” - copy it now, it is shown only once:", raw,
                  "use it as: Authorization: Bearer <key> with base URL <this site>/v1")
        return
    if sub == "revoke":
        if len(args) < 2 or not args[1].lstrip("#").isdigit():
            raise ShellError("usage: apikey revoke <id> -y")
        if "-y" not in args[2:]:
            raise ShellError(f"this cannot be undone - repeat with -y: apikey revoke {args[1]} -y")
        try:
            row = await api_keys.revoke_key(shell.db, int(args[1].lstrip("#")))
        except LookupError as exc:
            raise ShellError(str(exc)) from exc
        await shell.db.commit()
        await audit("api_key.revoke", row.name, {"id": row.id, "via": "terminal"}, ip=shell.ip)
        await _sync(shell.user.id, "api_key", "update", row.id)
        shell.out(f"✓ revoked API key #{row.id} “{row.name}”")
        return
    raise ShellError("usage: apikey [ls|new <name>|revoke <id> -y]")



# The sandboxed file commands (ls, cd, pwd, cat, rm, trash, restore) live in their own module; importing it here
# registers them whenever the shell is loaded (that module imports this one: it must come last).
from app.services import terminal_fs as _terminal_fs  # noqa: E402,F401
