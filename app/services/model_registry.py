"""Registry of the AI models and agents the assistant can command ("ask Codex to…", "have the local llama summarise…").

Entry kinds (table ``delegate_models``, app/models/delegation_models.py):

* ``api`` - an OpenAI-compatible ``POST {base_url}/chat/completions`` or Anthropic ``POST {base_url}/v1/messages``.
  The key is encrypted at rest and never returned by the API (``has_key`` only). **Cloud** endpoints go through the
  SSRF guard (app/services/safe_http.py) on every call and never follow redirects (the key cannot be forwarded to
  another host); a prompt sent to one asks the user first. **Local** endpoints - ``localhost``, a loopback or a
  private LAN address the user typed in (Ollama, LM Studio ...) - are allowed only because the user added them
  explicitly; they are called directly and need no approval (the prompt stays on the user's network). Ports of the
  app's own services (database, Redis, ClamAV, this app...) are refused either way.
* ``cli`` - an argv template run on a paired device through the device command channel and that device's policy,
  in the entry's allowed working folder. The template is split into tokens when it is saved and the prompt is put
  into its own token (one argv element): it is never re-parsed by a shell, so quotes, ``;`` or ``&&`` in a prompt
  stay plain text. Templates that name a shell or an interpreter, hold shell syntax, or put the prompt right after an
  "evaluate this" flag (``-c``, ``-e``, ``/c``...) are refused; a prompt starting with ``-`` gets a leading space so
  the CLI cannot read it as an option. Claude Code templates run through the device's ``claude_code`` action; other
  CLIs need a device agent with the ``run_cli`` action and are reported as not available until it has one.
* ``app`` - a desktop chat app on a paired device, driven through its UI with ``device.operate`` (when that tool is
  registered; otherwise "not available yet").

The tools (``models.list``, ``models.ask``), the approvals and the chat delivery live in app/skills/models_tools.py.

Limits - ``LIMIT_<NAME>`` in .env, read like app/core/limits.py (a value there wins once it is added to DEFAULTS):
``LIMIT_AI_MODELS_TOTAL`` (20 entries), ``LIMIT_AI_MODEL_PROMPT_CHARS`` (8000), ``LIMIT_AI_MODEL_REPLY_CHARS``
(12000 characters handed back), ``LIMIT_AI_MODEL_TIMEOUT_S`` (900: the longest timeout an entry may set) and
``LIMIT_AI_MODEL_RESPONSE_KB`` (2048 KB read from an API at most).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS
from app.models.delegation_models import DelegateModel
from app.services import safe_http

logger = logging.getLogger(__name__)

__all__ = ["KINDS", "PRESETS", "PROMPT_TOKEN", "RegistryError", "build_argv", "check_command", "endpoint_scope",
           "entry_dict", "find_entry", "find_in_text", "limit", "needs_approval", "split_template"]

KINDS = ("api", "cli", "app")
PROVIDERS = ("openai", "anthropic")
PROMPT_TOKEN = "{prompt}"  # noqa: S105 - the prompt placeholder, not a secret
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 4096
_LIMIT_DEFAULTS = {"ai_models_total": 20, "ai_model_prompt_chars": 8000, "ai_model_reply_chars": 12000,
                   "ai_model_timeout_s": 900, "ai_model_response_kb": 2048}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,59}$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,39}$")
MAX_ALIASES = 8
MAX_TOKENS = 16
#: Binaries that would run the prompt as code or through a shell: never a CLI model.
SHELLS = frozenset({
    "cmd", "command", "powershell", "powershell_ise", "pwsh", "bash", "sh", "zsh", "dash", "fish", "ksh", "csh",
    "tcsh", "ash", "busybox", "wsl", "wscript", "cscript", "mshta", "rundll32", "regsvr32", "start", "env", "sudo",
    "su", "doas", "runas", "xargs", "nohup", "eval", "exec", "call", "osascript", "open", "explorer", "schtasks",
    "at", "crontab", "ssh", "scp", "curl", "wget", "nc", "ncat", "netcat", "telnet", "certutil", "bitsadmin",
    "python", "python3", "py", "pythonw", "node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "tclsh",
    "wish", "rscript", "julia", "awk", "gawk", "sed", "java", "dotnet", "msbuild", "make", "npx", "uvx", "pipx"})
#: Script files are interpreted (``.cmd`` / ``.bat`` arguments are re-parsed by cmd.exe): never a CLI model's binary.
SCRIPT_EXTENSIONS = (".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".sh",
                     ".py", ".pl", ".rb", ".php", ".lnk", ".scr", ".msi", ".com")
#: Flags that make the next argument code or a shell command: the prompt may never follow one.
EVAL_FLAGS = frozenset({"-c", "/c", "/k", "/r", "-e", "--eval", "-command", "--command", "-encodedcommand", "-ec",
                        "-x", "--exec", "--execute", "-r", "--run-shell", "--shell", "-s"})
_SHELL_CHARS = re.compile(r"[|&;<>`$%\x00-\x1f\x7f]")
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_BINARY_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/)?[A-Za-z0-9 ._+()\\/:-]{1,300}$")
_CLAUDE_BINARIES = {"claude", "claude.exe", "claude-code"}

#: Quick-add presets for the settings page (nothing is registered by default).
PRESETS: list[dict[str, Any]] = [
    {"id": "claude-code", "label": "Claude Code", "kind": "cli", "name": "Claude Code",
     "aliases": ["claude", "claude code"], "command": "claude -p {prompt}", "prompt_via": "stdin",
     "device": "this device", "timeout_s": 540,
     "description": "Anthropic's coding agent: reads and edits the code in its folder, runs tests, explains code."},
    {"id": "codex", "label": "Codex CLI", "kind": "cli", "name": "Codex", "aliases": ["codex", "openai codex"],
     "command": "codex exec {prompt}", "prompt_via": "arg", "device": "this device", "timeout_s": 540,
     "description": "OpenAI's coding agent CLI: code changes, reviews and refactors in its folder."},
    {"id": "gemini", "label": "Gemini CLI", "kind": "cli", "name": "Gemini", "aliases": ["gemini", "gemini cli"],
     "command": "gemini -p {prompt}", "prompt_via": "arg", "device": "this device", "timeout_s": 300,
     "description": "Google's Gemini CLI: second opinions, long documents, coding questions."},
    {"id": "ollama", "label": "Ollama (local)", "kind": "api", "name": "Local llama", "provider": "openai",
     "aliases": ["llama", "local llama", "ollama"], "base_url": "http://127.0.0.1:11434/v1", "model": "llama3.2",
     "timeout_s": 180,
     "description": "A local model in Ollama: private summaries and drafts that never leave this PC."},
    {"id": "openai-compatible", "label": "OpenAI-compatible URL", "kind": "api", "name": "GPT",
     "provider": "openai", "aliases": ["gpt", "chatgpt"], "base_url": "https://api.openai.com/v1",
     "model": "gpt-4o-mini", "timeout_s": 120,
     "description": "Any OpenAI-compatible chat API (OpenAI, OpenRouter, Groq, LM Studio...): general questions."},
    {"id": "anthropic", "label": "Anthropic API", "kind": "api", "name": "Claude API", "provider": "anthropic",
     "aliases": ["claude api"], "base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-5",
     "timeout_s": 120, "description": "Claude through the Anthropic API: careful writing, analysis and reviews."},
]


class RegistryError(ValueError):
    """A registry entry or a call is not allowed; ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def limit(name: str) -> int:
    """A limit of this module: ``LIMITS[name]`` once app/core/limits.py has it, else ``LIMIT_<NAME>`` from the
    environment (a whole number >= 0), else the built-in default."""
    if name in LIMITS:
        return int(LIMITS[name])
    default = _LIMIT_DEFAULTS[name]
    raw = os.environ.get("LIMIT_" + name.upper())
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip().replace("_", ""))
    except ValueError:
        return default
    return value if value >= 0 else default


def _now() -> datetime:
    return datetime.now(UTC)


def norm_name(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


# =========================================================================== validation
def endpoint_scope(url: str) -> tuple[str, str]:
    """``("local" | "cloud", host)`` of an API base URL, or :class:`RegistryError`.

    Local = ``localhost``, a loopback or a private (RFC 1918 / unique-local) address the user typed in. Link-local
    (cloud metadata), CGNAT, multicast, reserved and odd numeric host forms are refused; so are the ports of the
    app's own services. Everything else is a cloud endpoint (checked by the SSRF guard on every call)."""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise RegistryError("The base URL is not a valid URL.") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise RegistryError("The base URL must start with http:// or https://.")
    if parts.username or parts.password:
        raise RegistryError("Put the API key in the key field, not in the URL.")
    if parts.query or parts.fragment:
        raise RegistryError("The base URL must not have a query (?...) or fragment (#...).")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise RegistryError("The base URL has no host.")
    port = port or (443 if parts.scheme.lower() == "https" else 80)
    if port in safe_http.BLOCKED_PORTS:
        raise RegistryError(f"Port {port} belongs to another service (database, cache, this app...) and is never "
                            "used for a model.")
    if host == "localhost" or host.endswith(".localhost"):
        return "local", host
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is None:
        if _numeric_trick(host):
            raise RegistryError("Numeric host forms like 0x7f.1 are not allowed - write the address normally.")
        return "cloud", host
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "local", host
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or \
            (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10")):
        raise RegistryError("That address is not allowed (link-local / cloud metadata, multicast or reserved).")
    if ip.is_private:
        return "local", host
    return "cloud", host


async def check_cloud_url(url: str) -> None:
    """SSRF guard for a cloud endpoint when it is saved: public host names and addresses only. A name that does not
    resolve right now (offline) is kept - every call is checked again by :mod:`app.services.safe_http`."""
    try:
        safe_http.check_url_syntax(url)
        await safe_http.validate_public_url(url)
    except safe_http.UnsafeURL as exc:
        if str(exc).startswith("cannot resolve"):
            return
        raise RegistryError(f"Refused by the SSRF guard: {exc}. Local models must use localhost or a LAN address.") \
            from exc


def split_template(text: str) -> list[str]:
    """Split a command template into argv tokens (quotes group, backslashes stay: Windows paths survive)."""
    lexer = shlex.shlex(str(text or ""), posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError as exc:
        raise RegistryError(f"The command template has unbalanced quotes ({exc}).") from exc


def _binary_name(token: str) -> str:
    base = re.split(r"[\\/]", token)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def check_command(command: Any, prompt_via: str) -> list[str]:
    """Validate a CLI template (a string or a list of tokens) and return its tokens. See the module docstring."""
    if isinstance(command, str) and len(command) > 2000:
        raise RegistryError("The command template is longer than 2000 characters.")
    if isinstance(command, list) and len(command) > MAX_TOKENS:
        raise RegistryError(f"The command has more than {MAX_TOKENS} parts.")
    tokens = split_template(command) if isinstance(command, str) else [str(t) for t in (command or [])]
    if not tokens:
        raise RegistryError("Give the command, e.g. codex exec {prompt}.")
    if len(tokens) > MAX_TOKENS:
        raise RegistryError(f"The command has more than {MAX_TOKENS} parts.")
    binary = tokens[0]
    if not _BINARY_RE.fullmatch(binary) or PROMPT_TOKEN in binary:
        raise RegistryError("The first word must be the program (a name like codex or a full path).")
    name = _binary_name(binary)
    if name.endswith(SCRIPT_EXTENSIONS):
        raise RegistryError("Scripts (.cmd, .bat, .ps1, .sh ...) are not allowed: their arguments are re-read by a "
                            "shell. Use the program itself.")
    if name in SHELLS:
        raise RegistryError(f"“{name}” is a shell, an interpreter or a launcher - the prompt would run as a command. "
                            "Use the AI tool's own program (claude, codex, gemini, ollama...).")
    for token in tokens:
        if len(token) > 300:
            raise RegistryError("A part of the command is longer than 300 characters.")
        if _SHELL_CHARS.search(token):
            raise RegistryError("The command must not contain shell syntax (| & ; < > ` $ % or control characters): "
                                "it runs without a shell.")
        extra = [p for p in _PLACEHOLDER.findall(token) if p != PROMPT_TOKEN]
        if extra:
            raise RegistryError(f"Unknown placeholder {extra[0]} - only {PROMPT_TOKEN} is allowed.")
    places = [i for i, t in enumerate(tokens) if PROMPT_TOKEN in t]
    if prompt_via == "stdin":
        if places:
            raise RegistryError(f"With “prompt on stdin” the command must not contain {PROMPT_TOKEN}.")
    else:
        if len(places) != 1 or tokens[places[0]].count(PROMPT_TOKEN) != 1:
            raise RegistryError(f"Put {PROMPT_TOKEN} exactly once where the prompt goes (one argument).")
        if places[0] > 0 and tokens[places[0] - 1].lower() in EVAL_FLAGS:
            raise RegistryError(f"{PROMPT_TOKEN} must not follow {tokens[places[0] - 1]} (it would run the prompt as "
                                "code).")
    return tokens


def build_argv(command: list[str], prompt: str, prompt_via: str = "arg") -> tuple[list[str], str | None]:
    """``(argv, stdin)`` for one call: the prompt is ONE argv element (or the stdin text), never split or parsed."""
    if "\x00" in prompt:
        raise RegistryError("The prompt contains a NUL character.")
    if prompt_via == "stdin":
        return list(command), prompt
    value = " " + prompt if prompt.startswith("-") else prompt  # never read as an option of the CLI
    return [token.replace(PROMPT_TOKEN, value) if PROMPT_TOKEN in token else token for token in command], None


def is_claude(command: list[str]) -> bool:
    return bool(command) and _binary_name(command[0]) in {b.removesuffix(".exe") for b in _CLAUDE_BINARIES}


def _clean_aliases(values: Any, name: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [v for v in values.split(",")]
    out: list[str] = []
    for value in values:
        alias = " ".join(str(value or "").split())
        if not alias:
            continue
        if not ALIAS_RE.fullmatch(alias):
            raise RegistryError(f"Alias “{alias[:40]}” may only use letters, digits, spaces and . _ + - ( ).")
        if norm_name(alias) != norm_name(name) and norm_name(alias) not in (norm_name(a) for a in out):
            out.append(alias)
    if len(out) > MAX_ALIASES:
        raise RegistryError(f"At most {MAX_ALIASES} aliases.")
    return out


def _clean_folder(value: Any) -> str:
    folder = str(value or "").strip()
    if len(folder) > 400 or any(ord(c) < 32 for c in folder):
        raise RegistryError("Invalid folder.")
    if ".." in re.split(r"[\\/]", folder):
        raise RegistryError("The folder must not contain “..”.")
    return folder


async def validate(data: dict[str, Any], *, current: DelegateModel | None = None) -> dict[str, Any]:
    """Check and normalise an entry (create: everything; update: ``current`` + the changed fields)."""
    merged: dict[str, Any] = {}
    if current is not None:
        merged = {k: getattr(current, k) for k in ("name", "aliases", "description", "kind", "provider", "base_url",
                                                   "model", "command", "prompt_via", "device", "folder", "app",
                                                   "timeout_s", "enabled")}
    merged.update({k: v for k, v in data.items() if v is not None and k not in ("api_key", "clear_key")})
    name = " ".join(str(merged.get("name") or "").split())
    if not NAME_RE.fullmatch(name):
        raise RegistryError("The name may use letters, digits, spaces and . _ + - ( ) (1-60 characters).")
    kind = str(merged.get("kind") or "")
    if kind not in KINDS:
        raise RegistryError("The type must be api, cli or app.")
    out: dict[str, Any] = {"name": name, "kind": kind, "aliases": _clean_aliases(merged.get("aliases"), name),
                           "description": " ".join(str(merged.get("description") or "").split())[:500],
                           "enabled": bool(merged.get("enabled", True))}
    top = max(10, limit("ai_model_timeout_s"))
    try:
        timeout = int(merged.get("timeout_s") or (540 if kind == "cli" else 120))
    except (TypeError, ValueError) as exc:
        raise RegistryError("The timeout must be a number of seconds.") from exc
    if not 10 <= timeout <= top:
        raise RegistryError(f"The timeout must be 10-{top} seconds (LIMIT_AI_MODEL_TIMEOUT_S).")
    out["timeout_s"] = timeout
    blank = {"provider": "openai", "base_url": "", "model": "", "command": [], "prompt_via": "arg", "device": "",
             "folder": "", "app": ""}
    out.update(blank)
    if kind == "api":
        provider = str(merged.get("provider") or "openai")
        if provider not in PROVIDERS:
            raise RegistryError("The API type must be openai (any OpenAI-compatible API) or anthropic.")
        base = str(merged.get("base_url") or ("https://api.anthropic.com" if provider == "anthropic" else "")).strip()
        base = base.rstrip("/")
        if len(base) > 400:
            raise RegistryError("The base URL is too long.")
        scope, _host = endpoint_scope(base)
        if scope == "cloud":
            await check_cloud_url(base)
        model = str(merged.get("model") or "").strip()
        if not model or len(model) > 120 or any(ord(c) < 32 for c in model):
            raise RegistryError("Give the model id (e.g. gpt-4o-mini, llama3.2), at most 120 characters.")
        out.update(provider=provider, base_url=base, model=model)
    elif kind == "cli":
        via = str(merged.get("prompt_via") or "arg")
        if via not in ("arg", "stdin"):
            raise RegistryError("The prompt goes in as an argument (arg) or on stdin.")
        out["command"] = check_command(merged.get("command"), via)
        out["prompt_via"] = via
        out["device"] = _clean_device(merged.get("device"))
        out["folder"] = _clean_folder(merged.get("folder"))
        if not out["folder"]:
            raise RegistryError("A CLI model needs its allowed working folder on the device.")
    else:
        app = " ".join(str(merged.get("app") or "").split())
        if not re.fullmatch(r"[\w .+()\-]{1,80}", app):
            raise RegistryError("Give the desktop app's name (letters, digits, spaces and . + - ( ), max 80).")
        out["app"] = app
        out["device"] = _clean_device(merged.get("device"))
    return out


def _clean_device(value: Any) -> str:
    device = " ".join(str(value or "this device").split())[:80]
    if any(ord(c) < 32 for c in device):
        raise RegistryError("Invalid device name.")
    return device or "this device"


# =========================================================================== reading entries
def scope_of(entry: DelegateModel) -> str:
    """Where a prompt goes: "local" (an API on this PC / LAN), "cloud" (an internet API), "device" (a CLI) or "app"."""
    if entry.kind == "api":
        try:
            return endpoint_scope(entry.base_url)[0]
        except RegistryError:
            return "cloud"
    return "device" if entry.kind == "cli" else "app"


def needs_approval(entry: DelegateModel) -> bool:
    """Everything except a local API model asks the user before the prompt leaves."""
    return scope_of(entry) != "local"


def where_label(entry: DelegateModel) -> str:
    if entry.kind == "api":
        try:
            scope, host = endpoint_scope(entry.base_url)
        except RegistryError:
            return "blocked endpoint"
        return f"{'local' if scope == 'local' else 'cloud'} API at {host}"
    if entry.kind == "cli":
        return f"`{entry.command[0] if entry.command else '?'}` on {entry.device or 'this device'} in {entry.folder}"
    return f"the {entry.app} app on {entry.device or 'this device'}"


def target_of(entry: DelegateModel) -> str:
    """Exactly where a prompt goes (an approval is bound to it): URL + model, or device + command + folder, or app."""
    if entry.kind == "api":
        return f"api|{entry.provider}|{entry.base_url}|{entry.model}"
    if entry.kind == "cli":
        return "cli|" + "|".join([entry.device or "", entry.folder or "", entry.prompt_via or "",
                                  json.dumps(list(entry.command or []))])
    return f"app|{entry.device}|{entry.app}"


def entry_dict(entry: DelegateModel) -> dict[str, Any]:
    """The public view of an entry: never the key (``has_key`` only)."""
    template = " ".join(shlex.quote(t) if (" " in t or not t) else t for t in (entry.command or []))
    return {"id": entry.id, "name": entry.name, "aliases": list(entry.aliases or []), "description": entry.description,
            "kind": entry.kind, "provider": entry.provider if entry.kind == "api" else None,
            "base_url": entry.base_url or None, "model": entry.model or None, "has_key": bool(entry.api_key),
            "command": template or None, "prompt_via": entry.prompt_via if entry.kind == "cli" else None,
            "device": entry.device or None, "folder": entry.folder or None, "app": entry.app or None,
            "timeout_s": entry.timeout_s, "enabled": entry.enabled, "scope": scope_of(entry),
            "needs_approval": needs_approval(entry), "where": where_label(entry),
            "last_used_at": entry.last_used_at.isoformat() if entry.last_used_at else None,
            "created_at": entry.created_at.isoformat() if entry.created_at else None}


async def all_entries(db: AsyncSession, *, enabled_only: bool = False) -> list[DelegateModel]:
    stmt = select(DelegateModel).order_by(DelegateModel.name)
    if enabled_only:
        stmt = stmt.where(DelegateModel.enabled.is_(True))
    return list((await db.execute(stmt)).scalars().all())


def _names(entry: DelegateModel) -> list[str]:
    return [norm_name(entry.name), *(norm_name(a) for a in entry.aliases or [])]


_FILLER = re.compile(r"^(?:the|my|our|a|an)\s+|\s+(?:model|cli|agent|ai|app)$")


async def find_entry(db: AsyncSession, ref: Any) -> DelegateModel:
    """An entry by id, name or alias (case and spacing ignored; "the local llama model" finds "local llama")."""
    entries = await all_entries(db)
    if isinstance(ref, int) or (isinstance(ref, str) and ref.strip().isdigit()):
        for entry in entries:
            if entry.id == int(ref):
                return entry
    wanted = norm_name(ref)
    for _ in range(3):
        for entry in entries:
            if wanted in _names(entry):
                return entry
        stripped = _FILLER.sub("", wanted).strip()
        if stripped == wanted:
            break
        wanted = stripped
    known = ", ".join(e.name for e in entries if e.enabled) or "none yet"
    raise RegistryError(f"No AI model called “{str(ref)[:60]}” is registered (registered: {known}). Add it under "
                        "Settings → AI models the assistant can command.", status=404)


def find_in_text(text: str, entries: list[DelegateModel]) -> tuple[DelegateModel | None, str]:
    """The registered model a request names ("ask codex to…") -> ``(entry, the phrase that named it)``; the longest
    name or alias wins, whole words only."""
    lowered = str(text or "").lower()
    best: tuple[DelegateModel | None, str] = (None, "")
    for entry in entries:
        for name in [entry.name, *(entry.aliases or [])]:
            phrase = norm_name(name)
            if len(phrase) <= len(best[1]) or not phrase:
                continue
            pattern = r"(?<![\w])" + r"\s+".join(re.escape(p) for p in phrase.split()) + r"(?![\w])"
            m = re.search(pattern, lowered)
            if m:
                best = (entry, text[m.start():m.end()])
    return best


# =========================================================================== CRUD
async def create_entry(db: AsyncSession, data: dict[str, Any]) -> DelegateModel:
    clean = await validate(data)
    total = (await db.execute(select(func.count()).select_from(DelegateModel))).scalar_one()
    if total >= limit("ai_models_total"):
        raise RegistryError(f"At most {limit('ai_models_total')} AI models (LIMIT_AI_MODELS_TOTAL).", status=409)
    await _check_unique(db, clean)
    entry = DelegateModel(**clean)
    key = str(data.get("api_key") or "").strip()
    if key:
        entry.api_key = _clean_key(key, clean["kind"])
    db.add(entry)
    await db.flush()
    return entry


async def update_entry(db: AsyncSession, entry: DelegateModel, data: dict[str, Any]) -> DelegateModel:
    clean = await validate(data, current=entry)
    await _check_unique(db, clean, skip=entry.id)
    for key, value in clean.items():
        setattr(entry, key, value)
    key = str(data.get("api_key") or "").strip()
    if data.get("clear_key") or clean["kind"] != "api":
        entry.api_key = None
    if key:
        entry.api_key = _clean_key(key, clean["kind"])
    await db.flush()
    return entry


def _clean_key(key: str, kind: str) -> str:
    if kind != "api":
        raise RegistryError("Only API models take a key.")
    if len(key) > 400 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise RegistryError("The API key may only contain printable characters without spaces (max 400).")
    return key


async def _check_unique(db: AsyncSession, clean: dict[str, Any], *, skip: int | None = None) -> None:
    mine = {norm_name(clean["name"]), *(norm_name(a) for a in clean["aliases"])}
    for other in await all_entries(db):
        if other.id == skip:
            continue
        clash = mine & set(_names(other))
        if clash:
            raise RegistryError(f"“{sorted(clash)[0]}” is already used by {other.name}.", status=409)


# =========================================================================== calling an API model
Step = Callable[[str], Awaitable[None]]


async def _local_request(url: str, *, headers: dict[str, str], body: dict[str, Any], timeout: float,
                         max_bytes: int) -> safe_http.SafeResponse:
    """POST to a local endpoint the user registered: loopback / LAN only (checked again here), no proxy from the
    environment, no redirects, size and time capped."""
    scope, host = endpoint_scope(url)
    if scope != "local":
        raise RegistryError("Not a local endpoint.")
    if not _is_ip(host):
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=5)
        except (TimeoutError, OSError) as exc:
            raise RegistryError(f"Cannot resolve {host}.") from exc
        for info in infos:
            if not ipaddress.ip_address(str(info[4][0]).split("%")[0]).is_loopback:
                raise RegistryError(f"{host} does not resolve to this computer.")
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=8.0), follow_redirects=False,
                                 trust_env=False) as client, \
            client.stream("POST", url, headers=headers, json=body) as response:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise RegistryError(f"The answer is larger than {max_bytes // 1024} KB.")
            chunks.append(chunk)
        return safe_http.SafeResponse(response.status_code, {k.lower(): v for k, v in response.headers.items()},
                                      b"".join(chunks), url)


def _numeric_trick(host: str) -> bool:
    """Hosts like ``2130706433``, ``0x7f.1``, ``017.0.0.1`` that resolvers treat as IPv4 (as app/services/safe_http)."""
    parts = host.split(".")
    if all(p.isdigit() for p in parts) and len(parts) < 4:
        return True
    return any(p.lower().startswith("0x") or (len(p) > 1 and p.startswith("0") and p.isdigit()) for p in parts)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _api_request(entry: DelegateModel, prompt: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    base = entry.base_url.rstrip("/")
    if entry.provider == "anthropic":
        url = base + ("/messages" if base.endswith("/v1") else "/v1/messages")
        headers = {"content-type": "application/json", "anthropic-version": ANTHROPIC_VERSION}
        if entry.api_key:
            headers["x-api-key"] = entry.api_key
        body = {"model": entry.model, "max_tokens": ANTHROPIC_MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}]}
        return url, headers, body
    headers = {"content-type": "application/json", "accept": "application/json"}
    if entry.api_key:
        headers["authorization"] = f"Bearer {entry.api_key}"
    return base + "/chat/completions", headers, {"model": entry.model, "stream": False,
                                                 "messages": [{"role": "user", "content": prompt}]}


def _answer_of(entry: DelegateModel, data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    if entry.provider == "anthropic":
        parts = data.get("content") if isinstance(data.get("content"), list) else []
        return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
    choices = data.get("choices") if isinstance(data.get("choices"), list) else []
    if not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):  # content parts
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or choices[0].get("text") or "")


def _error_of(response: safe_http.SafeResponse, secret: str | None) -> str:
    detail = ""
    try:
        data = response.json()
        err = data.get("error") if isinstance(data, dict) else None
        detail = str(err.get("message") if isinstance(err, dict) else err or data.get("message") or "")
    except (ValueError, AttributeError):
        detail = response.text[:300]
    detail = " ".join(detail.split())[:300]
    if secret:
        detail = detail.replace(secret, "[key]")
    hint = {401: " (check the API key)", 403: " (the key may not have access to this model)",
            404: " (check the base URL and the model id)", 429: " (rate limit or quota reached)"}.get(
                response.status_code, "")
    return f"HTTP {response.status_code}{hint}" + (f": {detail}" if detail else "")


def cap_text(text: str) -> tuple[str, bool]:
    top = limit("ai_model_reply_chars")
    text = str(text or "")
    return (text, False) if len(text) <= top else (text[:top] + "…", True)


async def ask_api(entry: DelegateModel, prompt: str, *, step: Step | None = None) -> dict[str, Any]:
    """Send one prompt to an API model; returns ``{"ok", "answer", "truncated", "log", ...}`` (never the key)."""
    log: list[str] = []

    async def say(line: str) -> None:
        log.append(line)
        if step is not None:
            try:
                await step(line)
            except Exception:  # progress must never break the call
                logger.debug("progress callback failed", exc_info=True)

    scope, host = endpoint_scope(entry.base_url)
    url, headers, body = _api_request(entry, prompt)
    cap = max(16, limit("ai_model_response_kb")) * 1024
    await say(f"Sending the prompt ({len(prompt)} characters) to {entry.name} ({entry.model}) at {host}…")
    started = asyncio.get_running_loop().time()
    if scope == "cloud":
        pending = safe_http.safe_request("POST", url, headers=headers, json_body=body, timeout=float(entry.timeout_s),
                                         max_bytes=cap, follow_redirects=False)
    else:
        pending = _local_request(url, headers=headers, body=body, timeout=float(entry.timeout_s), max_bytes=cap)
    try:  # the whole call, not only each read, is bounded by the entry's timeout
        response = await asyncio.wait_for(pending, timeout=float(entry.timeout_s) + 5)
    except safe_http.UnsafeURL as exc:
        await say(f"Refused by the SSRF guard: {exc}")
        return {"ok": False, "error": f"Refused by the SSRF guard: {exc}", "retryable": False, "log": log}
    except RegistryError as exc:
        await say(str(exc))
        return {"ok": False, "error": str(exc), "retryable": False, "log": log}
    except (httpx.TimeoutException, TimeoutError):
        await say(f"No answer within {entry.timeout_s} s")
        return {"ok": False, "error": f"{entry.name} did not answer within {entry.timeout_s} s.", "log": log}
    except httpx.HTTPError as exc:
        reason = type(exc).__name__
        await say(f"Could not reach {host}: {reason}")
        return {"ok": False, "error": f"Could not reach {entry.name} at {host} ({reason}).", "log": log,
                "retryable": scope == "cloud"}
    seconds = round(asyncio.get_running_loop().time() - started, 1)
    if response.status_code >= 400:
        error = _error_of(response, entry.api_key)
        await say(f"{entry.name} answered with an error: {error}")
        return {"ok": False, "error": f"{entry.name}: {error}", "log": log,
                "retryable": response.status_code in (429, 500, 502, 503, 504)}
    if response.status_code in (301, 302, 303, 307, 308):
        await say("The endpoint redirected - not followed (the key is never sent to another address)")
        return {"ok": False, "error": f"{entry.name} redirected to another address - check the base URL.",
                "retryable": False, "log": log}
    try:
        data = json.loads(response.content)
    except ValueError:
        data = None
    answer = _answer_of(entry, data).strip()
    if not answer:
        await say("The answer had no text")
        return {"ok": False, "error": f"{entry.name} sent no text back (is {entry.model} a chat model?).",
                "log": log}
    text, truncated = cap_text(answer)
    await say(f"{entry.name} answered in {seconds} s ({len(answer)} characters"
              + (f", cut to {len(text) - 1})" if truncated else ")"))
    return {"ok": True, "done": True, "answer": text, "truncated": truncated, "seconds": seconds, "log": log}


async def touch(db: AsyncSession, entry_id: int) -> None:
    entry = await db.get(DelegateModel, entry_id)
    if entry is not None:
        entry.last_used_at = _now()
        await db.commit()


# =========================================================================== "Check" on the settings page
async def check_entry(db: AsyncSession, entry: DelegateModel) -> dict[str, Any]:
    """Can this entry be reached? No prompt is ever sent: an API model lists its models (``GET /models``, through
    the SSRF guard for cloud endpoints, redirects never followed); a CLI / app reports its device."""
    if entry.kind != "api":
        from app.services import devices as dsvc

        try:
            device = await dsvc.resolve_device(db, entry.device or "this device", prefer_online=False)
        except dsvc.DeviceError as exc:
            return {"ok": False, "detail": exc.detail}
        online = dsvc.device_online(device)
        action = "claude_code" if entry.kind == "cli" and is_claude(entry.command or []) else \
            "run_cli" if entry.kind == "cli" else None
        able = action is None or action in (device.capabilities or [])
        detail = f"{device.name} is {'online' if online else 'offline'}"
        if action and not able:
            detail += f"; its agent does not offer {action} yet"
        return {"ok": online and able, "detail": detail}
    scope, host = endpoint_scope(entry.base_url)
    base = entry.base_url.rstrip("/")
    if entry.provider == "anthropic":
        url = base + ("/models" if base.endswith("/v1") else "/v1/models")
        headers = {"anthropic-version": ANTHROPIC_VERSION, **({"x-api-key": entry.api_key} if entry.api_key else {})}
    else:
        url = base + "/models"
        headers = {"authorization": f"Bearer {entry.api_key}"} if entry.api_key else {}
    try:
        if scope == "cloud":
            response = await safe_http.safe_request("GET", url, headers=headers, timeout=15.0, max_bytes=512 * 1024,
                                                    follow_redirects=False)
        else:
            response = await _local_get(url, headers=headers)
    except (safe_http.UnsafeURL, RegistryError) as exc:
        return {"ok": False, "detail": f"refused: {exc}"}
    except httpx.HTTPError as exc:
        return {"ok": False, "detail": f"{host} cannot be reached ({type(exc).__name__})"}
    if response.status_code >= 400:
        return {"ok": False, "detail": _error_of(response, entry.api_key)}
    try:
        data = json.loads(response.content)
    except ValueError:
        data = {}
    rows = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), list) else []
    ids = [str(r.get("id")) for r in rows if isinstance(r, dict) and r.get("id")][:50]
    known = not ids or entry.model in ids
    detail = f"{host} answered" + (f" - {len(ids)} model(s)" if ids else "")
    if not known:
        detail += f"; {entry.model} is not among them"
    return {"ok": known, "detail": detail, "models": ids[:20]}


async def _local_get(url: str, *, headers: dict[str, str]) -> safe_http.SafeResponse:
    if endpoint_scope(url)[0] != "local":
        raise RegistryError("Not a local endpoint.")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False,
                                 trust_env=False) as client:
        response = await client.get(url, headers=headers)
        return safe_http.SafeResponse(response.status_code, {k.lower(): v for k, v in response.headers.items()},
                                      response.content[:512 * 1024], url)
