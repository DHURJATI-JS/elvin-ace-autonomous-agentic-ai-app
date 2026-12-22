"""Git & GitHub for the coding agent: push a project (or a workspace folder) to GitHub and create repositories.

Nothing happens before the user approves the exact plan in the permission dialog (kinds ``github.push`` and
``github.create_repo``). On top of gitcore's guards (no force / delete / mirror pushes, token only in the
environment of the single push call, read-only GitHub API except "create a repository"):

* **secret scan** - every file that would be committed is scanned (cloud keys, tokens, private keys, passwords,
  database URLs, ``.env``/key files); one hit refuses the push, listing the masked findings. It runs on the
  preview AND again on git's own file list and on the staged files right before the commit;
* **safe .gitignore** - secret files, virtual environments, caches and build output are added to ``.gitignore``
  (merged: the user's own lines are never removed), written through the write-ahead journal and versioned;
* **no-reply commit e-mail** - commits use ``<id>+<login>@users.noreply.github.com`` (per command, nothing is
  written to any git config);
* **never forced** - a rejected (non-fast-forward) push is reported, never retried with force;
* repositories whose ``.git/config`` could start programs or redirect the token (fsmonitor, filters, proxies,
  url rewrites, credential helpers, includes...) are refused.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Project
from app.models.code_models import CodeGithubRepo
from app.services import workspace
from app.services.approvals import approval_executor, create_approval, wait_for_decision
from app.services.code import gitcore
from app.services.code import github_api as gh
from app.services.code.fsutil import atomic_write, project_lock, run_uncancellable
from app.services.code.journal import Change, JournalError, apply_changes
from app.services.code.limits import APPROVAL_TTL_S
from app.services.code.paths import PathRefused, project_root
from app.services.code.projects import get_project, iso
from app.services.code.secrets_scan import risky_file, scan_text
from app.services.code.versions import snapshot_unlocked
from app.services.notifications import notify
from app.services.queue import JobContext, enqueue, job_handler
from app.services.realtime import sync

logger = logging.getLogger(__name__)

PUSH_MAX_FILES = 20_000
PUSH_MAX_FILE_BYTES = 100 * 1024 * 1024  # GitHub refuses larger files
SCAN_BYTES_PER_FILE = 2 * 1024 * 1024
GIT_TIMEOUT_S = 300
PUSH_TIMEOUT_S = 900
NOT_CONFIGURED = gh.NOT_CONFIGURED
GITHUB_DISCLAIMER = ("Read-only once pushed: Elvin Ace never deletes, archives, renames or force-pushes anything on "
                     "GitHub. The secret scan and .gitignore are aids, not guarantees - you are responsible for what "
                     "you publish and for following GitHub's terms.")
GITIGNORE_HEADER = ("# Added by Elvin Ace before pushing to GitHub "
                    "(keeps secrets, caches and build output out of the repository)")
SAFE_GITIGNORE: tuple[str, ...] = (
    ".env", ".env.*", "!.env.example", "!.env.sample", "!.env.template", "!.env.dist",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.ppk", "*.kdbx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".pypirc", ".netrc", "_netrc", ".git-credentials",
    "credentials", "credentials.json", "service-account*.json", "service_account*.json",
    "__pycache__/", "*.py[cod]", ".venv/", "venv/", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/",
    "node_modules/", ".DS_Store", "Thumbs.db", "*.log",
)
#: build output folders: only ignored when they do not exist yet (never silently drop files you have)
CONDITIONAL_GITIGNORE: tuple[str, ...] = ("dist/", "build/")
_ENV_NEGATIONS = ("!.env.example", "!.env.sample", "!.env.template", "!.env.dist")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]{0,99}$")

_DANGEROUS_CONFIG = tuple(re.compile(p) for p in (
    r"^core\.(fsmonitor|sshcommand|pager|editor|askpass|hookspath|gitproxy|worktree|alternaterefscommand)$",
    r"^filter\.", r"^diff\.external$", r"^diff\..+\.(textconv|command)$", r"^merge\..+\.driver$",
    r"^include\.", r"^includeif\.", r"^credential\.", r"^http\.", r"^url\.", r"^protocol\.", r"^uploadpack\.",
    r"^remote\..+\.(receivepack|uploadpack|proxy|vcs)$", r"^gpg\.", r"^(commit|tag)\.gpgsign$",
    r"^sequence\.editor$", r"^push\.recursesubmodules$", r"^ssh\.",
))


class GitHubActionFailed(RuntimeError):
    """A queued push / repository creation did not succeed (message is safe to show)."""


def _fail(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


def _is_link(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if not attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    tag = getattr(st, "st_reparse_tag", None)
    return True if tag is None else bool(tag & 0x20000000)


# ------------------------------------------------------------------ .gitignore (preview without running git)
@dataclass(frozen=True)
class IgnoreRule:
    regex: re.Pattern[str]
    negate: bool
    dir_only: bool


def _glob_to_regex(pat: str) -> str:
    out: list[str] = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if pat[i:i + 2] == "**":
                at_start = i == 0 or pat[i - 1] == "/"
                if at_start and pat[i + 2:i + 3] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                if at_start and i + 2 == n:
                    out.append(".*")
                    i += 2
                    continue
                out.append("[^/]*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pat[j] in "!^":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
                continue
            body = pat[i + 1:j]
            if body[:1] in ("!", "^"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(pat[i + 1]))
            i += 2
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def compile_ignore_line(line: str) -> IgnoreRule | None:
    """One .gitignore line -> rule (None for blanks/comments). Follows git's documented pattern format."""
    text = line.rstrip("\r\n")
    # trailing spaces are dropped unless escaped with a backslash
    text = text[:-2].rstrip(" ") + " " if text.endswith("\\ ") else text.rstrip(" ")
    if not text or text.startswith("#"):
        return None
    negate = False
    if text.startswith("!"):
        negate = True
        text = text[1:]
    elif text.startswith(("\\!", "\\#")):
        text = text[1:]
    dir_only = text.endswith("/")
    text = text.rstrip("/")
    if not text:
        return None
    anchored = "/" in text
    text = text.lstrip("/")
    try:
        regex = re.compile(("^" if anchored else "^(?:.*/)?") + _glob_to_regex(text) + "$")
    except re.error:
        return None
    return IgnoreRule(regex, negate, dir_only)


def parse_gitignore(text: str) -> list[IgnoreRule]:
    return [r for r in (compile_ignore_line(line) for line in text.splitlines()) if r is not None]


def is_ignored(rel: str, is_dir: bool, rule_sets: list[tuple[str, list[IgnoreRule]]]) -> bool:
    """git semantics: the last matching rule wins; deeper .gitignore files are evaluated after higher ones."""
    ignored = False
    for base, rules in rule_sets:
        if base:
            if not rel.startswith(base + "/"):
                continue
            sub = rel[len(base) + 1:]
        else:
            sub = rel
        for rule in rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.match(sub):
                ignored = not rule.negate
    return ignored


def _read_small(path: Path, limit: int = 512 * 1024) -> str:
    try:
        if _is_link(path) or not path.is_file() or path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def gitignore_additions(src: Path) -> tuple[str, list[str]]:
    """(existing root .gitignore text, safe lines that are missing - in order)."""
    existing = _read_small(src / ".gitignore")
    have = {line.strip() for line in existing.splitlines()}
    adds = [e for e in SAFE_GITIGNORE if e not in have and e not in _ENV_NEGATIONS]
    if ".env.*" in adds:  # our .env.* comes after the user's lines: re-include the templates right after it
        idx = adds.index(".env.*") + 1
        adds[idx:idx] = list(_ENV_NEGATIONS)
    else:
        adds.extend(n for n in _ENV_NEGATIONS if n not in have)
    for entry in CONDITIONAL_GITIGNORE:
        if entry not in have and entry.rstrip("/") not in have and not (src / entry.rstrip("/")).exists():
            adds.append(entry)
    if adds and all(a.startswith("!") for a in adds):
        adds = []  # only negations missing: nothing would be ignored additionally
    return existing, adds


def merge_gitignore(existing: str, additions: list[str]) -> str:
    """The user's .gitignore with the safe block appended (never removes a line)."""
    if not additions:
        return existing
    text = existing
    if text and not text.endswith("\n"):
        text += "\n"
    if text:
        text += "\n"
    return text + GITIGNORE_HEADER + "\n" + "\n".join(additions) + "\n"


@dataclass
class FileListing:
    files: list[tuple[str, int]] = field(default_factory=list)
    total: int = 0
    too_big: list[str] = field(default_factory=list)
    links: int = 0
    truncated: bool = False


def collect_files(src: Path, existing: str, additions: list[str], *, max_files: int = PUSH_MAX_FILES
                  ) -> FileListing:
    """Files ``git add -A`` would include (preview, pure Python - git is not run before the approval)."""
    listing = FileListing()
    root_rules = parse_gitignore(merge_gitignore(existing, additions))

    def walk(folder: Path, rel_dir: str, rule_sets: list[tuple[str, list[IgnoreRule]]]) -> None:
        if listing.truncated:
            return
        if rel_dir:
            local = folder / ".gitignore"
            text = _read_small(local)
            if text:
                rule_sets = [*rule_sets, (rel_dir, parse_gitignore(text))]
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name == ".git" or name.startswith(".~elvin-"):
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            path = Path(entry.path)
            if _is_link(path):
                if not is_ignored(rel, False, rule_sets):
                    listing.links += 1
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_ignored(rel, is_dir, rule_sets):
                continue
            if is_dir:
                walk(path, rel, rule_sets)
                if listing.truncated:
                    return
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            listing.files.append((rel, size))
            listing.total += size
            if size > PUSH_MAX_FILE_BYTES:
                listing.too_big.append(rel)
            if len(listing.files) > max_files:
                listing.truncated = True
                return

    if src.is_dir():
        walk(src, "", [("", root_rules)])
    return listing


def scan_files(src: Path, rels: list[str], *, max_findings: int = 200) -> list[dict[str, Any]]:
    """Secret scan of the given files (content + risky file names); findings are masked."""
    findings: list[dict[str, Any]] = []
    for rel in rels:
        flagged = risky_file(rel)
        if flagged:
            findings.append(flagged)
        path = src / rel
        if _is_link(path) or not path.is_file():
            continue
        try:
            with open(path, "rb") as fh:
                data = fh.read(SCAN_BYTES_PER_FILE)
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        findings.extend(scan_text(data.decode("utf-8", "replace"), rel, max_findings=20))
        if len(findings) >= max_findings:
            break
    return findings[:max_findings]


# ------------------------------------------------------------------ repository safety
def parse_git_config_keys(text: str) -> list[str]:
    """Full keys ("section.subsection.name", lower case) of a git config file (values ignored)."""
    keys: list[str] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            m = re.match(r'^\[\s*([A-Za-z0-9.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]', line)
            if not m:
                section = "?"
                continue
            section = m.group(1).lower() + (f".{m.group(2).lower()}" if m.group(2) is not None else "")
            line = line[m.end():].strip()
            if not line or line[0] in "#;":
                continue
        key = re.split(r"[=\s]", line, maxsplit=1)[0].lower()
        if key:
            keys.append(f"{section}.{key}")
    return keys


def repo_config_problems(src: Path) -> list[str]:
    """Reasons not to run git in ``src`` (empty when safe)."""
    git_dir = src / ".git"
    if not os.path.lexists(git_dir):
        return []
    if _is_link(git_dir) or not git_dir.is_dir():
        return [".git is a link or a file (linked worktree / submodule) - Elvin Ace only works with a normal "
                "repository folder"]
    if (git_dir / "commondir").exists():
        return ["this is a linked git worktree - push from the main repository folder instead"]
    cfg = git_dir / "config"
    if os.path.lexists(cfg) and (_is_link(cfg) or not cfg.is_file()):
        return [".git/config is not a regular file"]
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.exists() else ""
    except OSError as exc:
        return [f".git/config is unreadable: {exc}"]
    bad = sorted({k for k in parse_git_config_keys(text) if any(p.search(k) for p in _DANGEROUS_CONFIG)})
    if bad:
        return [f"the repository's .git/config sets {', '.join(bad[:8])} - Elvin Ace will not run git with "
                "settings that can start programs or send your token elsewhere. Remove them (or push a fresh copy)."]
    return []


# ------------------------------------------------------------------ source folder
@dataclass
class GitSource:
    path: Path
    label: str
    folder: str  # workspace-relative path of the folder
    project_id: int | None = None
    project_rel: str = ""  # the folder inside the project ("" = the project root)


async def resolve_source(db: Any, *, project: Any = None, folder: str | None = None) -> GitSource:
    """The folder to push: a project's folder or a workspace folder. Raises LookupError / ValueError."""
    if project is not None and str(project).strip():
        proj = await get_project(db, project)
        base = project_root(proj.slug)
        return GitSource(base, f"project “{proj.name}” (projects/{proj.slug})", f"projects/{proj.slug}", proj.id)
    if folder and folder.strip():
        rel = workspace.clean_rel(folder)
        parts = rel.split("/")
        if any(p.lower() == ".git" for p in parts):
            raise ValueError(".git folders cannot be pushed")
        target = workspace.resolve(rel)
        if _is_link(target) or not target.is_dir():
            raise ValueError(f"folder not found in the workspace: {rel}")
        if parts[0] == "projects":
            if len(parts) == 1:
                raise ValueError("choose one project folder (projects/<name>), not every project at once")
            proj = (await db.execute(select(Project).where(Project.slug == parts[1]))).scalar_one_or_none()
            if proj is not None:
                return GitSource(target, f"folder {rel} (project “{proj.name}”)", rel, proj.id, "/".join(parts[2:]))
        return GitSource(target, f"workspace folder {rel}", rel)
    raise ValueError("say which project or workspace folder to push")


_FOLDER_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary())


def _lock_for(source: GitSource) -> asyncio.Lock:
    if source.project_id is not None:
        return project_lock(source.project_id)
    locks = _FOLDER_LOCKS.setdefault(asyncio.get_running_loop(), {})
    key = str(source.path).lower()
    if key not in locks:
        locks[key] = asyncio.Lock()
    return locks[key]


def check_branch(branch: str | None) -> str:
    value = (branch or "main").strip() or "main"
    if (not BRANCH_RE.match(value) or ".." in value or "//" in value or "@{" in value or value.endswith(("/", "."))
            or value.endswith(".lock") or value.upper() == "HEAD"):
        raise ValueError(f"invalid branch name: {value[:60]!r}")
    return value


def parse_repo(repo: str, login: str) -> tuple[str, str]:
    raw = (repo or "").strip()
    raw = re.sub(r"(?i)^(?:https?://)?(?:www\.)?github\.com/", "", raw).strip("/")
    if raw.lower().endswith(".git"):
        raw = raw[:-4]
    if not raw:
        raise gh.GitHubError("say which repository to push to")
    if raw.count("/") > 1:
        raise gh.GitHubError("use 'name' or 'owner/name' for the repository")
    owner, name = raw.split("/", 1) if "/" in raw else (login, raw)
    return gh.check_owner(owner), gh.check_repo(name)


def _clean_message(message: str | None) -> str:
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", (message or "").strip())[:500]
    return text or f"Update from Elvin Ace ({datetime.now(UTC):%Y-%m-%d %H:%M} UTC)"


def _fmt_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


# ------------------------------------------------------------------ push: preview
async def prepare_push(*, repo: str, project: Any = None, folder: str | None = None, message: str | None = None,
                       branch: str = "main", private: bool = True, create: bool = True) -> dict[str, Any]:
    """Everything the permission dialog shows - computed WITHOUT running git or changing anything."""
    if not await gitcore.current_github_token():
        return _fail(NOT_CONFIGURED)
    try:
        gitcore.git_path()
        branch = check_branch(branch)
        async with get_sessionmaker()() as db:
            source = await resolve_source(db, project=project, folder=folder)
    except (gitcore.GitUnavailable, LookupError, ValueError) as exc:
        return _fail(str(exc))
    problems = repo_config_problems(source.path)
    if problems:
        return _fail(problems[0])
    try:
        acct = await gh.account()
        owner, name = parse_repo(repo, acct["login"])
        info = await gh.repo_info(owner, name)
        if info is None and create and owner.lower() != acct["login"].lower() \
                and await gh.owner_type(owner) != "Organization":
            return _fail(f"{owner}/{name} does not exist and can only be created on your account or an "
                         "organisation you belong to")
    except (gh.GitHubError, gitcore.GitRefused) as exc:
        return _fail(str(exc))
    if info is None and not create:
        return _fail(f"{owner}/{name} does not exist on GitHub (or the token cannot see it) - tick "
                     "'create the repository' to create it")
    if info is not None and info.get("archived"):
        return _fail(f"{owner}/{name} is archived on GitHub (read-only) - nothing can be pushed to it")
    if info is not None and info.get("can_push") is False:
        return _fail(f"the GitHub token is not allowed to push to {owner}/{name}")
    existing, additions = await asyncio.to_thread(gitignore_additions, source.path)
    listing = await asyncio.to_thread(collect_files, source.path, existing, additions)
    if listing.truncated:
        return _fail(f"more than {PUSH_MAX_FILES} files would be committed - add a .gitignore for generated "
                     "folders first")
    if listing.too_big:
        return _fail("GitHub refuses files over 100 MB: " + ", ".join(listing.too_big[:5]) +
                     " - add them to .gitignore (or use Git LFS outside Elvin Ace)")
    if not listing.files and not (source.path / ".git").is_dir():
        return _fail(f"nothing to push: {source.label} has no files that would be committed")
    findings = await asyncio.to_thread(scan_files, source.path, [rel for rel, _ in listing.files])
    if findings:
        return _fail(f"Push refused: {len(findings)} possible secret(s) found in files that would be committed. "
                     "Remove them (or move them to an ignored file such as .env) and try again.",
                     secrets=findings[:50])
    email = gh.noreply_email(acct)
    full = f"{owner}/{name}"
    visibility = ("private" if info.get("private") else "public") if info else ("private" if private else "public")
    by_project = project is not None and str(project).strip() != ""
    spec = {"project_id": source.project_id if by_project else None,
            "folder": None if by_project else source.folder, "link_project_id": source.project_id,
            "owner": owner, "repo": name, "branch": branch, "private": visibility == "private",
            "create": info is None, "message": _clean_message(message), "login": acct["login"],
            "email": email, "label": source.label}
    items = [
        f"Repository: {full} ({visibility})" + (" - will be CREATED on GitHub" if info is None else " - exists"),
        f"Source: {source.label}",
        f"Branch: {branch} (pushed as a normal commit - never forced)",
        f"Files to commit: {len(listing.files)} ({_fmt_bytes(listing.total)})"
        + (f" + {listing.links} link(s)" if listing.links else ""),
        f"Secret scan: no secrets found in {len(listing.files)} file(s)",
        (".gitignore: will add " + ", ".join(additions[:14]) + (" …" if len(additions) > 14 else ""))
        if additions else ".gitignore: already keeps secrets and caches out",
        f"Commit e-mail: {email} (GitHub no-reply - your address stays private)",
        f"Commit message: {spec['message']}",
    ]
    shown = [rel for rel, _ in listing.files[:300]]
    text = "Files that will be committed:\n" + "\n".join(shown) + (
        f"\n… and {len(listing.files) - 300} more" if len(listing.files) > 300 else "")
    summary = (f"**Push {source.label} to GitHub `{full}`** ({visibility}, branch `{branch}`).\n\n"
               "Nothing has been changed yet. After you approve: the safe `.gitignore` is added, the files are "
               "scanned for secrets again, committed with your no-reply e-mail and pushed - never forced.")
    return {"ok": True, "spec": spec, "items": items, "text": text, "summary": summary,
            "title": f"Push to GitHub: {full}", "files": len(listing.files), "gitignore_additions": additions}


# ------------------------------------------------------------------ push: execution (after approval)
Step = Callable[[str], Awaitable[None]] | None


class _PushError(Exception):
    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.extra = extra


def _subcommand(args: list[str]) -> str:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-c", "-C") else 1
    return args[i] if i < len(args) else "git"


async def _git(args: list[str], cwd: Path, *, token: str | None = None, timeout: float = GIT_TIMEOUT_S,
               check: bool = True, max_output: int = 100_000, complete: bool = False) -> Any:
    """Run git (guarded). ``complete=True``: the output is used for a safety decision, so it must not be cut."""
    result = await gitcore.run_git(args, cwd=cwd, token=token, timeout=timeout, max_output=max_output)
    if check and not result.ok:
        tail = (result.error or result.output or "").strip()[-600:]
        raise _PushError(f"git {_subcommand(args)} failed: {tail or 'exit code ' + str(result.returncode)}")
    if complete and result.truncated:
        raise _PushError(f"git {_subcommand(args)} produced too much output to check safely - nothing was pushed")
    return result


def _split_z(output: str) -> list[str]:
    return [p for p in output.replace("\n", "\x00").split("\x00") if p.strip()]


async def _say(step: Step, message: str) -> None:
    if step:
        try:
            await step(message)
        except Exception:  # progress lines never break the push
            logger.debug("progress callback failed", exc_info=True)


async def _write_gitignore(source: GitSource, existing: str, additions: list[str]) -> list[str]:
    if not additions:
        return []
    data = merge_gitignore(existing, additions).encode("utf-8")
    if source.project_id is not None:
        rel = f"{source.project_rel}/.gitignore" if source.project_rel else ".gitignore"
        async with get_sessionmaker()() as db:
            proj = await db.get(Project, source.project_id)
            if proj is None:
                raise _PushError("the project no longer exists")
            base = project_root(proj.slug)
            await run_uncancellable(partial(apply_changes, proj.id, base, [Change(rel, data)], label="safe .gitignore"))
            await snapshot_unlocked(db, proj, label="Safe .gitignore added before pushing to GitHub",
                                    author="system")
    else:
        target = source.path / ".gitignore"
        if _is_link(target):
            raise _PushError(".gitignore is a link - refused")
        await asyncio.to_thread(atomic_write, target, data)
    return additions


def history_findings(log_output: str) -> list[dict[str, Any]]:
    """Secrets in the lines ADDED by earlier commits (``git log -p`` output) - deleting a file later does not
    remove it from the history that a push uploads."""
    added: dict[str, list[str]] = {}
    current = ""
    for line in log_output.splitlines():
        if line.startswith("diff --git "):
            current = ""
        elif line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
            if current:
                added.setdefault(current, [])
        elif current and line.startswith("+"):
            added[current].append(line[1:])
    findings: list[dict[str, Any]] = []
    for path, lines in added.items():
        flagged = risky_file(path)
        if flagged:
            findings.append({**flagged, "file": f"{path} (in git history)"})
        for hit in scan_text("\n".join(lines), path, max_findings=10):
            findings.append({**hit, "file": f"{path} (in git history)", "line": 0})
        if len(findings) >= 100:
            break
    return findings


async def _last_pushed(project_id: int | None, full: str) -> str:
    async with get_sessionmaker()() as db:
        stmt = select(CodeGithubRepo.last_commit).where(CodeGithubRepo.full_name == full)
        stmt = stmt.where(CodeGithubRepo.project_id.is_(None) if project_id is None
                          else CodeGithubRepo.project_id == project_id)
        value = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    return value if value and re.fullmatch(r"[0-9a-f]{40,64}", value) else ""


async def _scan_history(src: Path, since: str) -> list[dict[str, Any]]:
    """Scan the commits a push would upload: everything since our last push (or the whole history)."""
    rng = "HEAD"
    if since and (await _git(["merge-base", "--is-ancestor", since, "HEAD"], src, check=False)).ok:
        rng = f"{since}..HEAD"
    log = await _git(["log", "-p", "--no-color", "--no-ext-diff", "--no-textconv", "-U0", "--format=commit %H",
                      rng], src, timeout=300, max_output=64 * 1024 * 1024, complete=True, check=False)
    if not log.ok:
        return []
    return await asyncio.to_thread(history_findings, log.output)


def _push_error(output: str) -> str:
    low = output.lower()
    if "[rejected]" in low or "non-fast-forward" in low or "fetch first" in low or "stale info" in low:
        return ("GitHub rejected the push: the remote branch has commits this folder does not have "
                "(non-fast-forward). Elvin Ace never force-pushes - merge those commits yourself or push to a new "
                "branch.")
    if "repository not found" in low or ("not found" in low and "remote:" in low):
        return "GitHub says the repository was not found - check the name and that the token can access it."
    if "authentication failed" in low or "401" in low or "invalid username or password" in low:
        return "GitHub rejected the token - connect GitHub again on the GitHub page (or check GITHUB_TOKEN in .env)."
    if "403" in low or "permission to" in low or "denied" in low:
        return "The GitHub token is not allowed to push to this repository (needs Contents: write)."
    if "file size limit" in low or "exceeds github's file size limit" in low or "gh001" in low:
        return "GitHub refused a file over 100 MB - add it to .gitignore."
    if "secret" in low and ("push protection" in low or "gh013" in low):
        return "GitHub push protection found a secret in the commits - remove it; nothing was pushed."
    tail = output.strip()[-400:]
    return f"git push failed: {tail or 'unknown error'}"


async def perform_push(spec: dict[str, Any], *, step: Step = None, user_id: int | None = None) -> dict[str, Any]:
    """Run the approved push. Never raises for expected problems: returns {"ok": False, "error": ...}."""
    token = await gitcore.current_github_token()
    if not token:
        return _fail(NOT_CONFIGURED)
    try:
        owner, name = gh.check_owner(spec.get("owner", "")), gh.check_repo(spec.get("repo", ""))
        branch = check_branch(spec.get("branch"))
        gitcore.git_path()
        async with get_sessionmaker()() as db:
            source = await resolve_source(db, project=spec.get("project_id"), folder=spec.get("folder"))
    except (gh.GitHubError, gitcore.GitUnavailable, LookupError, ValueError) as exc:
        return _fail(str(exc))
    full = f"{owner}/{name}"
    try:
        async with _lock_for(source):
            return await _push_locked(source, spec, token, owner, name, branch, step, user_id)
    except _PushError as exc:
        return _fail(str(exc), repo=full, **exc.extra)
    except (gh.GitHubError, gitcore.GitRefused, gitcore.GitUnavailable, PathRefused, JournalError) as exc:
        return _fail(str(exc), repo=full)


async def _push_locked(source: GitSource, spec: dict[str, Any], token: str, owner: str, name: str, branch: str,
                       step: Step, user_id: int | None) -> dict[str, Any]:
    src = source.path
    full = f"{owner}/{name}"
    problems = repo_config_problems(src)
    if problems:
        raise _PushError(problems[0])
    existing, additions = await asyncio.to_thread(gitignore_additions, src)
    await _say(step, "Adding a safe .gitignore" if additions else ".gitignore already safe")
    added = await _write_gitignore(source, existing, additions)
    if not (src / ".git").is_dir():
        await _say(step, "Creating the local git repository")
        await _git(["init", "-q", "-b", branch], src)
        problems = repo_config_problems(src)
        if problems:
            raise _PushError(problems[0])
    await _say(step, "Scanning every file that will be committed for secrets")
    listed = await _git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], src, timeout=120,
                        max_output=64 * 1024 * 1024, complete=True)
    files = _split_z(listed.output)
    findings = await asyncio.to_thread(scan_files, src, files)
    if findings:
        raise _PushError(f"Push refused: {len(findings)} possible secret(s) in files git would commit - nothing "
                         "was committed or pushed.", secrets=findings[:50])
    if len(files) > PUSH_MAX_FILES:
        raise _PushError(f"more than {PUSH_MAX_FILES} files - add a .gitignore for generated folders")
    await _git(["add", "-A"], src)
    staged = _split_z((await _git(["diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT"], src,
                                  max_output=64 * 1024 * 1024, complete=True)).output)
    late = await asyncio.to_thread(scan_files, src, staged)
    has_head = (await _git(["rev-parse", "--verify", "--quiet", "HEAD"], src, check=False)).ok
    if late:
        await _git(["read-tree", "HEAD"] if has_head else ["read-tree", "--empty"], src, check=False)
        raise _PushError(f"Push refused: {len(late)} possible secret(s) in the staged files - unstaged again, "
                         "nothing was pushed.", secrets=late[:50])
    too_big = [rel for rel in staged if (src / rel).is_file() and (src / rel).stat().st_size > PUSH_MAX_FILE_BYTES]
    if too_big:
        await _git(["read-tree", "HEAD"] if has_head else ["read-tree", "--empty"], src, check=False)
        raise _PushError("GitHub refuses files over 100 MB: " + ", ".join(too_big[:5]))
    committed = 0
    if staged or not has_head:
        if not staged and not has_head:
            raise _PushError("nothing to push: no files to commit (everything is ignored or the folder is empty)")
        await _say(step, f"Committing {len(staged)} file(s) with your no-reply e-mail")
        email = str(spec.get("email") or "")
        if not re.fullmatch(r"[A-Za-z0-9+._-]{1,120}@users\.noreply\.github\.com", email):
            acct = await gh.account()
            email = gh.noreply_email(acct)
        await _git(["-c", "user.name=Elvin Ace", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
                    "commit", "--quiet", f"--message={_clean_message(spec.get('message'))}"], src)
        committed = len(staged)
    if has_head:
        # the folder already had commits made outside this flow: their history is uploaded too
        await _say(step, "Scanning earlier commits for secrets (history is pushed too)")
        in_history = await _scan_history(src, await _last_pushed(source.project_id, full))
        if in_history:
            raise _PushError(f"Push refused: {len(in_history)} possible secret(s) in earlier commits of this "
                             "folder's git history (deleting a file later does not remove it from history). Clean "
                             "the history or push a fresh copy - nothing was pushed.", secrets=in_history[:50])
    created = False
    if spec.get("create"):
        info = await gh.repo_info(owner, name)
        if info is None:
            await _say(step, f"Creating the {'private' if spec.get('private', True) else 'public'} repository {full}")
            acct = await gh.account()
            org = None if owner.lower() == acct["login"].lower() else owner
            await gh.create_repo(name, private=bool(spec.get("private", True)), org=org,
                                 description=f"Pushed from Elvin Ace ({spec.get('label', '')})"[:300])
            created = True
    await _say(step, f"Pushing to {full} ({branch}) - never forced")
    url = f"https://github.com/{owner}/{name}.git"
    pushed = await gitcore.run_git(["push", "--porcelain", url, f"HEAD:refs/heads/{branch}"], cwd=src, token=token,
                                   timeout=PUSH_TIMEOUT_S)
    if not pushed.ok:
        raise _PushError(_push_error(f"{pushed.output}\n{pushed.error}"), created=created)
    up_to_date = "[up to date]" in pushed.output
    sha = (await _git(["rev-parse", "HEAD"], src)).output.strip()[:64]
    remotes = (await _git(["remote"], src, check=False)).output.split()
    if "origin" not in remotes:
        await _git(["remote", "add", "origin", url], src, check=False)
    row = await _record_repo(source.project_id, full, private=bool(spec.get("private", True)), branch=branch,
                             sha=sha, user_id=user_id)
    html_url = f"https://github.com/{full}"
    return {"ok": True, "repo": full, "html_url": html_url, "branch": branch, "commit": sha, "created": created,
            "up_to_date": up_to_date, "committed_files": committed, "gitignore_added": added,
            "record_id": row.get("id"),
            "message": (f"{full} is already up to date" if up_to_date else
                        f"Pushed {committed} changed file(s) to {full} ({branch}) - commit {sha[:7]}"),
            "artifacts": [{"type": "link", "url": html_url, "title": f"{full} on GitHub"}]}


async def _record_repo(project_id: int | None, full: str, *, private: bool, branch: str, sha: str = "",
                       user_id: int | None = None, pushed: bool = True) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        stmt = select(CodeGithubRepo).where(CodeGithubRepo.full_name == full)
        stmt = stmt.where(CodeGithubRepo.project_id.is_(None) if project_id is None
                          else CodeGithubRepo.project_id == project_id)
        row = (await db.execute(stmt.limit(1))).scalar_one_or_none()
        action = "update"
        if row is None:
            row = CodeGithubRepo(project_id=project_id, full_name=full)
            db.add(row)
            action = "create"
        row.html_url = f"https://github.com/{full}"
        row.private = private
        row.default_branch = branch
        if sha:
            row.last_commit = sha
        if pushed:
            row.last_push_at = datetime.now(UTC)
        await db.commit()
        data = repo_row_dict(row)
    await sync(user_id, "code_github", action, data["id"], data)
    return data


def repo_row_dict(row: CodeGithubRepo) -> dict[str, Any]:
    return {"id": row.id, "project_id": row.project_id, "full_name": row.full_name, "html_url": row.html_url,
            "private": row.private, "default_branch": row.default_branch, "last_commit": row.last_commit,
            "last_push_at": iso(row.last_push_at), "created_at": iso(row.created_at),
            "updated_at": iso(row.updated_at)}


# ------------------------------------------------------------------ create a repository
async def prepare_create(*, name: str, private: bool = True, description: str = "", org: str | None = None,
                         project: Any = None) -> dict[str, Any]:
    if not await gitcore.current_github_token():
        return _fail(NOT_CONFIGURED)
    project_id: int | None = None
    if project is not None and str(project).strip():
        try:
            async with get_sessionmaker()() as db:
                project_id = (await get_project(db, project)).id
        except LookupError as exc:
            return _fail(str(exc))
    try:
        name = gh.check_repo(name)
        acct = await gh.account()
        owner = gh.check_owner(org) if org else acct["login"]
        if org and await gh.owner_type(owner) != "Organization":
            return _fail(f"{owner} is not an organisation you can create repositories in")
        if await gh.repo_info(owner, name) is not None:
            return _fail(f"{owner}/{name} already exists on GitHub")
    except (gh.GitHubError, gitcore.GitRefused) as exc:
        return _fail(str(exc))
    visibility = "private" if private else "public"
    spec = {"name": name, "owner": owner, "org": org or None, "private": bool(private),
            "description": (description or "").strip()[:350], "project_id": project_id}
    items = [f"Repository: {owner}/{name}", f"Visibility: {visibility}",
             f"Description: {spec['description'] or '(none)'}",
             "Created empty (no README) - nothing else on GitHub is changed"]
    return {"ok": True, "spec": spec, "items": items, "title": f"Create GitHub repository {owner}/{name}",
            "summary": f"**Create the {visibility} GitHub repository `{owner}/{name}`.**"}


async def perform_create(spec: dict[str, Any], *, user_id: int | None = None,
                         project_id: int | None = None) -> dict[str, Any]:
    if not await gitcore.current_github_token():
        return _fail(NOT_CONFIGURED)
    try:
        data = await gh.create_repo(spec.get("name", ""), private=bool(spec.get("private", True)),
                                    description=spec.get("description", ""), org=spec.get("org"))
    except (gh.GitHubError, gitcore.GitRefused) as exc:
        return _fail(str(exc))
    full = data.get("full_name") or f"{spec.get('owner')}/{spec.get('name')}"
    row = await _record_repo(project_id, full, private=bool(data.get("private", spec.get("private", True))),
                             branch=data.get("default_branch") or "main", user_id=user_id, pushed=False)
    url = data.get("html_url") or f"https://github.com/{full}"
    return {"ok": True, "repo": full, "html_url": url, "private": bool(data.get("private")), "record_id": row["id"],
            "message": f"Created {full} on GitHub",
            "artifacts": [{"type": "link", "url": url, "title": f"{full} on GitHub"}]}


# ------------------------------------------------------------------ tools (approval first, always)
async def _finish_approval(approval_id: int, result: dict[str, Any]) -> None:
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id)
        if appr is not None and appr.status == "approved":
            appr.status = "executed" if result.get("ok") else "failed"
            appr.result = {k: v for k, v in result.items() if k != "artifacts"}
            await db.commit()


async def _approve_then(ctx: Any, *, kind: str, prep: dict[str, Any], risk: str, preview: dict[str, Any],
                        run: Callable[[], Awaitable[dict[str, Any]]], pending: str) -> dict[str, Any]:
    appr = await create_approval(kind, prep["title"], prep.get("summary", ""),
                                 payload={"spec": prep["spec"], "user_id": getattr(ctx, "user_id", None),
                                          "project_id": prep["spec"].get("project_id")},
                                 preview=preview, risk=risk, job_id=getattr(ctx, "job_id", None),
                                 chat_id=getattr(ctx, "chat_id", None), skill=getattr(ctx, "skill", None),
                                 ttl_s=APPROVAL_TTL_S, user_id=getattr(ctx, "user_id", None))
    if not getattr(ctx, "job_id", None):
        return {"ok": True, "pending_approval": appr.id, "message": pending}
    step = getattr(ctx, "step", None)
    if step:
        await _say(step, "Waiting for your approval in the permission dialog")
    decision = await wait_for_decision(appr.id, timeout=APPROVAL_TTL_S)
    if decision != "approved":
        return {"ok": False, "declined": True, "approval_id": appr.id,
                "error": f"Not done: the approval was {decision} - nothing was changed on GitHub."}
    result = await run()
    await _finish_approval(appr.id, result)
    return {**result, "approval_id": appr.id}


async def github_push(ctx: Any, repo: str, project: str | int | None = None, folder: str | None = None,
                      message: str | None = None, *, branch: str = "main", private: bool = True,
                      create: bool = True) -> dict[str, Any]:
    """Tool ``github.push``: push a project (or workspace folder) to a GitHub repository - after approval."""
    prep = await prepare_push(repo=repo, project=project, folder=folder, message=message, branch=branch,
                              private=private, create=create)
    if not prep.get("ok"):
        return prep
    return await _approve_then(
        ctx, kind="github.push", prep=prep, risk="high", preview={"items": prep["items"], "text": prep["text"]},
        run=lambda: perform_push(prep["spec"], step=getattr(ctx, "step", None), user_id=getattr(ctx, "user_id", None)),
        pending=(f"Waiting for your approval to push to {prep['spec']['owner']}/{prep['spec']['repo']} - the "
                 "permission dialog shows the exact plan. Nothing is pushed until you approve."))


async def github_create_repo(ctx: Any, name: str, private: bool = True, description: str = "", *,
                             org: str | None = None, project: str | int | None = None) -> dict[str, Any]:
    """Tool ``github.create_repo``: create an empty repository - after approval (``project`` only links the new
    repository to a project's push history)."""
    prep = await prepare_create(name=name, private=private, description=description, org=org, project=project)
    if not prep.get("ok"):
        return prep
    return await _approve_then(
        ctx, kind="github.create_repo", prep=prep, risk="medium", preview={"items": prep["items"]},
        run=lambda: perform_create(prep["spec"], user_id=getattr(ctx, "user_id", None),
                                   project_id=prep["spec"].get("project_id")),
        pending=(f"Waiting for your approval to create {prep['spec']['owner']}/{prep['spec']['name']} on GitHub."))


# ------------------------------------------------------------------ approvals without a waiting job -> jobs
@approval_executor("github.push")
async def _exec_push(db: Any, appr: Approval) -> dict[str, Any]:
    payload = appr.payload or {}
    spec = payload.get("spec") or {}
    job_id = await enqueue("code.github_push", {"spec": spec, "approval_id": appr.id},
                           title=f"Push to GitHub {spec.get('owner')}/{spec.get('repo')}",
                           user_id=payload.get("user_id"), chat_id=appr.chat_id, enforce_limit=False)
    return {"ok": True, "queued": job_id, "message": "Push queued"}


@approval_executor("github.create_repo")
async def _exec_create(db: Any, appr: Approval) -> dict[str, Any]:
    payload = appr.payload or {}
    spec = payload.get("spec") or {}
    job_id = await enqueue("code.github_create", {"spec": spec, "approval_id": appr.id,
                                                  "project_id": payload.get("project_id")},
                           title=f"Create GitHub repository {spec.get('owner')}/{spec.get('name')}",
                           user_id=payload.get("user_id"), chat_id=appr.chat_id, enforce_limit=False)
    return {"ok": True, "queued": job_id, "message": "Repository creation queued"}


async def _report(result: dict[str, Any], *, user_id: int | None, ok_title: str, fail_title: str,
                  link: str | None) -> None:
    if result.get("ok"):
        await notify(ok_title, result.get("message", ""), level="success", kind="github",
                     link=result.get("html_url") or link, user_id=user_id)
    else:
        await notify(fail_title, result.get("error", ""), level="warn", kind="github", link=link, user_id=user_id)


@job_handler("code.github_push", lane="background", timeout_s=1500, max_attempts=1, title="Push to GitHub")
async def _job_push(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    spec = payload.get("spec") or {}
    result = await perform_push(spec, step=ctx.step, user_id=ctx.user_id)
    link = f"/code/p/{spec['link_project_id']}/git" if spec.get("link_project_id") else "/code/github"
    await _report(result, user_id=ctx.user_id, ok_title="Pushed to GitHub", fail_title="GitHub push not done",
                  link=link)
    if not result.get("ok"):
        raise GitHubActionFailed(result.get("error") or "push failed")
    await ctx.log(result.get("message", "pushed"), level="ok", source="github")
    return {k: v for k, v in result.items() if k != "artifacts"}


@job_handler("code.github_create", lane="background", timeout_s=300, max_attempts=1, title="Create GitHub repository")
async def _job_create(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    result = await perform_create(payload.get("spec") or {}, user_id=ctx.user_id,
                                  project_id=payload.get("project_id"))
    await _report(result, user_id=ctx.user_id, ok_title="GitHub repository created",
                  fail_title="GitHub repository not created", link="/code/github")
    if not result.get("ok"):
        raise GitHubActionFailed(result.get("error") or "create failed")
    return {k: v for k, v in result.items() if k != "artifacts"}


# ------------------------------------------------------------------ local status (read-only git)
async def local_status(src: Path) -> dict[str, Any]:
    """Is the folder a repository, its branch, last 10 commits, remotes and uncommitted changes."""
    out: dict[str, Any] = {"git_installed": True, "is_repo": (src / ".git").is_dir(), "branch": None,
                           "commits": [], "remotes": [], "changes": None, "problems": []}
    try:
        gitcore.git_path()
    except gitcore.GitUnavailable:
        out["git_installed"] = False
        return out
    if not out["is_repo"]:
        return out
    problems = repo_config_problems(src)
    if problems:
        out["problems"] = problems
        return out
    branch = await gitcore.run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=src, timeout=20)
    out["branch"] = (branch.output.strip() or None) if branch.ok else None
    log = await gitcore.run_git(["log", "-n", "10", "--date=iso-strict",
                                 "--pretty=format:%H%x1f%an%x1f%ad%x1f%s"], cwd=src, timeout=30)
    if log.ok:
        for line in log.output.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                out["commits"].append({"sha": parts[0], "short": parts[0][:7], "author": parts[1],
                                       "date": parts[2], "message": parts[3][:200]})
    remotes = await gitcore.run_git(["remote", "-v"], cwd=src, timeout=20)
    if remotes.ok:
        seen: set[tuple[str, str]] = set()
        for line in remotes.output.splitlines():
            bits = line.split()
            if len(bits) >= 2 and (bits[0], bits[1]) not in seen:
                seen.add((bits[0], bits[1]))
                out["remotes"].append({"name": bits[0], "url": gitcore.scrub(bits[1], None)})
    status = await gitcore.run_git(["status", "--porcelain"], cwd=src, timeout=60)
    if status.ok:
        out["changes"] = len([ln for ln in status.output.splitlines() if ln.strip()])
    return out
