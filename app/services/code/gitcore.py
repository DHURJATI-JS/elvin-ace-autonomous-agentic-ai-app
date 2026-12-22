"""Git plumbing shared by GitHub push/create and repository cloning - with hard safety rails.

* ``run_git`` runs the git executable with a minimal environment (no app secrets), no system/global config,
  no prompts, no hooks, no LFS downloads. A token is passed ONLY to the single call that needs it, through
  ``GIT_CONFIG_*`` environment variables (an ``http.extraHeader``) - never in argv, never written to
  ``.git/config``, and scrubbed from any output.
* ``guard_git_args`` refuses force / delete / mirror pushes and other history-rewriting commands, so nothing on
  GitHub can be rewritten or removed from Elvin Ace ("read-only once pushed").
* ``guard_github_api`` allows read-only GitHub API calls plus creating a repository; every other write
  (delete, edit, archive, rename, release delete, ...) is refused.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.core.config import env, get_settings
from app.services.code.fsutil import code_data_root
from app.services.code.procs import LineCallback, ProcResult, base_env, run_process, which

logger = logging.getLogger(__name__)


class GitRefused(PermissionError):
    """A git command or GitHub API call that Elvin Ace never performs (message is safe to show)."""


class GitUnavailable(RuntimeError):
    pass


_FORBIDDEN_PUSH_FLAGS = {"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete", "-d",
                         "--prune", "--all", "--tags", "--follow-tags", "--no-verify"}
_FORBIDDEN_SUBCOMMANDS = {"filter-branch", "filter-repo", "reflog", "gc", "prune", "replace", "update-ref",
                          "push-to-checkout", "daemon", "instaweb", "credential", "credential-store",
                          "credential-cache", "submodule", "lfs"}


def guard_git_args(args: Sequence[str]) -> None:
    """Raise GitRefused for force/delete/mirror pushes, refspec tricks and history-rewriting commands."""
    parts = [str(a) for a in args]
    # skip leading "-c key=value" / "-C dir" options to find the sub-command
    i = 0
    while i < len(parts) and parts[i].startswith("-"):
        if parts[i] in ("-c", "-C"):
            if parts[i] == "-c" and i + 1 < len(parts):
                key = parts[i + 1].split("=", 1)[0].lower()
                if key in ("core.hookspath", "core.fsmonitor", "core.sshcommand", "core.gitproxy") and \
                        parts[i + 1].split("=", 1)[1:] not in ([""], [os.devnull], [str(empty_hooks_dir())]):
                    raise GitRefused(f"git option {key} is not allowed")
            i += 2
            continue
        i += 1
    if i >= len(parts):
        return
    sub = parts[i].lower()
    rest = parts[i + 1:]
    if sub in _FORBIDDEN_SUBCOMMANDS:
        raise GitRefused(f"'git {sub}' is not allowed")
    if sub == "push":
        for arg in rest:
            low = arg.lower()
            if low in _FORBIDDEN_PUSH_FLAGS or low.startswith(("--force", "--mirror", "--delete", "--push-option",
                                                               "--receive-pack", "--exec")):
                raise GitRefused(f"refused: git push {arg} (Elvin Ace never forces, deletes or mirrors on GitHub)")
            if not arg.startswith("-") and (arg.startswith("+") or arg.startswith(":") or ":+" in arg
                                            or re.search(r"^[^:]*:$", arg)):
                raise GitRefused(f"refused refspec {arg!r} (forced updates and remote deletions are not allowed)")
    if sub == "branch" and any(a in ("-D", "-d", "--delete", "-M", "-m", "--move", "-f", "--force") for a in rest):
        raise GitRefused("deleting, renaming or forcing branches is not allowed")
    if sub == "tag" and any(a in ("-d", "--delete", "-f", "--force") for a in rest):
        raise GitRefused("deleting or moving tags is not allowed")
    if sub == "remote" and rest[:1] and rest[0] in ("remove", "rm", "set-url", "rename", "prune"):
        raise GitRefused(f"'git remote {rest[0]}' is not allowed")
    if sub in ("reset", "rebase", "restore", "clean", "stash"):
        raise GitRefused(f"'git {sub}' is not used by Elvin Ace (it can discard work)")
    if sub == "config" and any(a.lower() in ("--global", "--system") for a in rest):
        raise GitRefused("changing global/system git config is not allowed")


_GH_WRITE_ALLOWED = (re.compile(r"^/user/repos/?$"), re.compile(r"^/orgs/[A-Za-z0-9-]{1,39}/repos/?$"))


def guard_github_api(method: str, path: str) -> None:
    """Only read-only GitHub API calls and 'create a repository' are allowed (GitRefused otherwise)."""
    method = method.upper()
    clean = "/" + path.split("?", 1)[0].lstrip("/")
    if method in ("GET", "HEAD"):
        return
    if method == "POST" and any(p.match(clean) for p in _GH_WRITE_ALLOWED):
        return
    raise GitRefused(f"refused GitHub API call {method} {clean}: Elvin Ace never edits, deletes, archives or "
                     "renames anything on GitHub")


# ------------------------------------------------------------------ token + environment
#: The token connected in the UI ("Connect GitHub", encrypted in app_settings) - loaded at startup, after every
#: connect/disconnect and again when older than STORED_TTL_S (other worker processes pick changes up that way).
_STORED: dict[str, Any] = {"token": "", "login": "", "loaded_at": 0.0}
STORED_TTL_S = 15.0


def env_github_token() -> str:
    """GITHUB_TOKEN from .env / the environment ("" when not set)."""
    value = env("GITHUB_TOKEN", "") or ""
    if not value:
        secret = get_settings().GITHUB_TOKEN
        value = secret.get_secret_value() if secret else ""
    return value.strip()


def github_token() -> str:
    """The token for GitHub calls: the one connected in the UI first, else GITHUB_TOKEN from .env."""
    return str(_STORED.get("token") or "") or env_github_token()


def token_source() -> str | None:
    """"ui" (connected in Elvin Ace), "env" (.env) or None (not connected)."""
    if _STORED.get("token"):
        return "ui"
    return "env" if env_github_token() else None


def stored_login() -> str:
    return str(_STORED.get("login") or "")


def remember_stored_token(token: str, login: str = "") -> None:
    _STORED.update(token=token or "", login=login or "", loaded_at=time.monotonic())


async def refresh_stored_token(*, force: bool = False) -> None:
    """Re-read the UI token from the database when the cached copy is older than STORED_TTL_S."""
    if not force and _STORED["loaded_at"] and time.monotonic() - _STORED["loaded_at"] < STORED_TTL_S:
        return
    from app.db.session import get_sessionmaker
    from app.services.settings_store import get_github_token

    try:
        async with get_sessionmaker()() as db:
            data = await get_github_token(db)
    except Exception:  # the table may not exist yet (first start): keep what we have
        logger.debug("could not read the stored GitHub token", exc_info=True)
        return
    remember_stored_token((data or {}).get("token") or "", (data or {}).get("login") or "")


async def current_github_token() -> str:
    """github_token() after refreshing the UI token cache (use this in async code before GitHub calls)."""
    await refresh_stored_token()
    return github_token()


def empty_hooks_dir() -> Path:
    folder = code_data_root() / "git-empty-hooks"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _empty_global_config() -> str:
    path = code_data_root() / "git-empty-global.cfg"
    if not path.exists():
        path.write_text("", encoding="utf-8")
    return str(path)


def git_env(*, token: str | None = None, host: str = "github.com") -> dict[str, str]:
    env_vars = base_env({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": _empty_global_config(),
        "GCM_INTERACTIVE": "never",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_PAGER": "cat",
        "LC_ALL": "C",
    })
    entries = [("core.hooksPath", str(empty_hooks_dir())), ("credential.helper", "")]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        entries.append((f"http.https://{host}/.extraheader", f"AUTHORIZATION: basic {basic}"))
    env_vars["GIT_CONFIG_COUNT"] = str(len(entries))
    for n, (key, value) in enumerate(entries):
        env_vars[f"GIT_CONFIG_KEY_{n}"] = key
        env_vars[f"GIT_CONFIG_VALUE_{n}"] = value
    return env_vars


def scrub(text: str, token: str | None) -> str:
    if not text:
        return text
    if token:
        text = text.replace(token, "***")
        text = text.replace(base64.b64encode(f"x-access-token:{token}".encode()).decode(), "***")
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)


def git_path() -> str:
    path = which("git")
    if not path:
        raise GitUnavailable("git is not installed on this computer")
    return path


async def run_git(args: Sequence[str], *, cwd: Path | str | None, timeout: float = 120.0,
                  token: str | None = None, host: str = "github.com", on_line: LineCallback | None = None,
                  max_output: int = 100_000) -> ProcResult:
    """Run ``git <args>`` safely (guarded, minimal env, optional token for this call only). Output scrubbed."""
    guard_git_args(args)
    result = await run_process([git_path(), *[str(a) for a in args]], timeout=timeout, cwd=str(cwd) if cwd else None,
                               env=git_env(token=token, host=host), max_output=max_output, on_line=on_line)
    result.output = scrub(result.output, token)
    result.error = scrub(result.error, token)
    return result


def summarize(result: ProcResult) -> dict[str, Any]:
    return {"ok": result.ok, "exit_code": result.returncode, "output": result.output[-4000:],
            "timed_out": result.timed_out, "error": result.error}
