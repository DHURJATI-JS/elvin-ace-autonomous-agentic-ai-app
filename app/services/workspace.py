"""Workspace (the app's folder boundary): data/workspace with one folder per file category + project folders.

Every file the app or the AI touches lives under WORKSPACE_ROOT; paths are resolved and checked so nothing can
escape it (no "..", drive letters, UNC paths, alternate data streams, reserved device names or symlink escapes).
This module is the core API: paths and names, the workspace lock, the write-ahead journal and the startup
integrity check. The Files feature builds the file manager on top of it (app/services/file_ops.py,
file_index.py, file_preview.py, app/routers/files.py and app/routers/integrity.py).

Write-ahead journal (data/journal/<txn>.json)
    Every multi-step change of workspace files (writes, moves, recycle-bin moves, quarantine) is described in a
    journal *before* the first file is touched. New content goes to temp files (fsynced) next to the target, the
    journal is marked "committing", the files are swapped in, and the database commit is the commit point.
    A crash anywhere leaves the journal behind; :func:`recover_journals` (first step of every integrity check)
    rolls the change back when the database was not committed and forward when it was.

Integrity check (startup, and POST /api/integrity/recheck)
    Disk and database are compared: files moved out of their folder (found elsewhere by SHA-256), missing files,
    files changed outside the app (size/mtime differ *and* the hash changed) and unknown new files. Unknown files
    in folders that the app's own features write to (downloads, screenshots, voices, backgrounds) are
    virus-scanned and registered automatically; every other problem sets ``INTEGRITY["blocked"]`` and the access
    gate (app/core/access.py) sends every page to /integrity until the user decides in the dialog.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import shutil
import time
import unicodedata
import uuid
import weakref
from collections import defaultdict
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import INTEGRITY
from app.core.config import get_settings
from app.models.files import FileVersion, WorkspaceFile

logger = logging.getLogger(__name__)

CATEGORIES: dict[str, set[str]] = {
    "images": {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "tif", "tiff", "heic", "ico"},
    "documents": {"docx", "doc", "odt", "rtf", "md", "edoc"},
    "spreadsheets": {"xlsx", "xls", "ods", "csv", "tsv", "esheet"},
    "presentations": {"pptx", "ppt", "odp", "eslides"},
    "pdfs": {"pdf"},
    "music": {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus"},
    "videos": {"mp4", "webm", "mkv", "mov", "avi", "m4v"},
    "code": {"py", "js", "ts", "tsx", "jsx", "html", "css", "json", "yaml", "yml", "toml", "sh", "ps1", "bat", "sql",
             "java", "c", "cpp", "h", "cs", "go", "rs", "rb", "php", "kt", "swift", "ipynb", "xml"},
    "archives": {"zip", "7z", "tar", "gz", "rar"},
    "text": {"txt", "log", "ini", "cfg"},
}
SPECIAL_DIRS = ("projects", "downloads", "screenshots", "voices", "backgrounds", "other")
#: Folders the app's own features write into (browser downloads, screenshots, voice samples, FLUX backgrounds).
#: Unknown files found there are scanned and registered automatically instead of blocking the app.
MANAGED_DIRS = ("downloads", "screenshots", "voices", "backgrounds")
#: Tool/VCS/cache folders inside code projects: never walked (the coding agent guards project files itself).
SKIP_DIR_NAMES = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
                            ".ruff_cache", ".tox", ".elvin"})
CATEGORY_LABELS = {
    "images": "Images", "documents": "Documents", "spreadsheets": "Spreadsheets", "presentations": "Presentations",
    "pdfs": "PDFs", "music": "Music", "videos": "Videos", "code": "Code", "archives": "Archives", "text": "Text",
    "other": "Other", "projects": "Projects", "downloads": "Downloads", "screenshots": "Screenshots",
    "voices": "Voices", "backgrounds": "Backgrounds",
}
#: Well-known names without (or with an unusual) extension that still belong to a category.
SPECIAL_NAMES = {
    "dockerfile": "code", "makefile": "code", "procfile": "code", "jenkinsfile": "code", "gemfile": "code",
    "rakefile": "code", "vagrantfile": "code", "brewfile": "code", ".gitignore": "code", ".gitattributes": "code",
    ".dockerignore": "code", ".editorconfig": "code", ".prettierrc": "code", ".eslintrc": "code", ".npmrc": "code",
    "license": "text", "licence": "text", "readme": "text", "changelog": "text", "authors": "text",
    "notice": "text", "copying": "text", "contributors": "text",
}
RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$", *(f"com{i}" for i in range(10)),
            *(f"lpt{i}" for i in range(10)), "com¹", "com²", "com³", "lpt¹", "lpt²", "lpt³"}
#: OS / editor clutter that is never reported or indexed (Explorer thumbnails, Finder data, Office lock files).
JUNK_NAMES = {"desktop.ini", "thumbs.db", "ehthumbs.db", "ehthumbs_vista.db", ".ds_store", ".localized"}
INTERNAL_PREFIX = ".elvin-"  # temp/backup files of the journal (users can never create such names)
TMP_PREFIX = ".elvin-tmp-"
BAK_PREFIX = ".elvin-bak-"
MAX_REL_PATH = 600  # = WorkspaceFile.path column size
MAX_PART = 200  # one path component
MAX_ABS_PATH = 255 if os.name == "nt" else 4000  # Windows MAX_PATH without the long-path opt-in
REPORT_LIST_MAX = 400  # items per problem list shown in the integrity dialog (counts are always complete)
_FORBIDDEN = frozenset('<>:"|?*\\')


class PathRejected(ValueError):
    pass


# ----------------------------------------------------------------------------------------------- folders
def root() -> Path:
    return (get_settings().DATA_DIR / "workspace").resolve()


def versions_root() -> Path:
    return (get_settings().DATA_DIR / "versions").resolve()


def trash_root() -> Path:
    return (get_settings().DATA_DIR / "recycle").resolve()


def quarantine_root() -> Path:
    return (get_settings().DATA_DIR / "quarantine").resolve()


def journal_root() -> Path:
    return (get_settings().DATA_DIR / "journal").resolve()


def thumbs_root() -> Path:
    return (get_settings().DATA_DIR / "cache" / "thumbs").resolve()


def removed_projects_root() -> Path:
    return (get_settings().DATA_DIR / "removed-projects").resolve()


def ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def category_for(name: str) -> str:
    special = SPECIAL_NAMES.get((name or "").lower())
    if special:
        return special
    ext = ext_of(name)
    for cat, exts in CATEGORIES.items():
        if ext in exts:
            return cat
    return "other"


def ensure_layout() -> None:
    for folder in [*CATEGORIES, *SPECIAL_DIRS]:
        (root() / folder).mkdir(parents=True, exist_ok=True)
    for extra in (versions_root(), trash_root(), quarantine_root(), get_settings().DATA_DIR / "logs",
                  removed_projects_root(), journal_root(), thumbs_root()):
        extra.mkdir(parents=True, exist_ok=True)


# ----------------------------------------------------------------------------------------------- paths
def clean_rel(rel: str) -> str:
    """Normalise a workspace-relative path or raise PathRejected."""
    raw = (rel or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or "\x00" in raw or ":" in raw or raw.startswith("//"):
        raise PathRejected("invalid path")
    if len(raw) > MAX_REL_PATH:
        raise PathRejected("path too long")
    parts = []
    for part in PurePosixPath(raw).parts:
        if part in ("", "."):
            continue
        if part == ".." or part.startswith("~"):
            raise PathRejected("path traversal is not allowed")
        if any(ord(ch) < 32 or ch in _FORBIDDEN for ch in part):
            raise PathRejected(f"invalid character in {part!r}")
        if len(part) > MAX_PART:
            raise PathRejected("name too long")
        stem = part.split(".")[0].lower().rstrip(" ")
        if stem in RESERVED or part.endswith((" ", ".")):
            raise PathRejected(f"reserved name: {part}")
        parts.append(part)
    if not parts:
        raise PathRejected("empty path")
    return "/".join(parts)


def resolve(rel: str) -> Path:
    """Absolute path inside the workspace (symlink/junction escapes rejected)."""
    rel = clean_rel(rel)
    base = root()
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise PathRejected("path escapes the workspace")
    return target


def project_dir(slug: str) -> Path:
    return resolve(f"projects/{clean_rel(slug)}")


def rel_of(path: Path) -> str:
    """Workspace-relative "/" path of an absolute path inside the workspace."""
    return Path(path).resolve().relative_to(root()).as_posix()


def is_internal_name(name: str) -> bool:
    return name.lower().startswith(INTERNAL_PREFIX)


def is_junk_name(name: str) -> bool:
    low = name.lower()
    return low in JUNK_NAMES or name.startswith("~") or low.startswith(".~lock.")


def safe_name(name: str, *, fallback: str = "file", max_len: int = 150) -> str:
    """A safe file-name component made from user/AI input (never raises): Unicode-normalised, control and
    reserved characters replaced, no leading "~", no trailing dots/spaces, no device names, extension kept."""
    value = unicodedata.normalize("NFKC", str(name or "")).replace("/", "_")
    value = "".join("_" if ch in _FORBIDDEN else ch for ch in value if ch.isprintable() or ch == " ")
    value = value.strip().rstrip(". ").lstrip("~").strip()
    if value in ("", ".", ".."):
        value = fallback
    if value.split(".")[0].lower().rstrip(" ") in RESERVED:
        value = "_" + value
    if is_internal_name(value):
        value = "_" + value
    if len(value) > max_len:
        stem, dot, ext = value.rpartition(".")
        if dot and stem and len(ext) <= 16:
            value = stem[: max_len - len(ext) - 1].rstrip(". ") + "." + ext
        else:
            value = value[:max_len].rstrip(". ")
    return value or fallback


def split_upload_path(raw: str, *, max_depth: int = 12) -> list[str]:
    """Components of an uploaded file's (webkitdirectory) relative path, each made safe; "" / "." / ".." dropped."""
    parts = [p for p in str(raw or "").replace("\\", "/").split("/") if p.strip() not in ("", ".", "..")]
    if not parts:
        return []
    folders = [safe_name(p, fallback="folder", max_len=80) for p in parts[:-1]][-max_depth:]
    return [*folders, safe_name(parts[-1])]


def category_folder(category: str) -> str:
    return category if category in CATEGORIES else "other"


def location_ok(category: str, rel: str) -> bool:
    """May a file of ``category`` live at ``rel``? Its own category folder (any depth), a project folder or a
    folder the app's features manage. ("Each file in its respective folder" - the integrity check enforces it.)"""
    parts = rel.split("/")
    top = parts[0]
    if top == "projects":
        return len(parts) >= 3
    if top in MANAGED_DIRS:
        return len(parts) >= 2
    return len(parts) >= 2 and top == category_folder(category)


def abs_path_ok(path: Path) -> bool:
    return len(str(path)) < MAX_ABS_PATH


def data_rel(path: Path) -> str:
    """Path relative to DATA_DIR (journal entries, version blob paths)."""
    return Path(path).resolve().relative_to(get_settings().DATA_DIR.resolve()).as_posix()


def data_abs(rel: str) -> Path:
    base = get_settings().DATA_DIR.resolve()
    target = (base / rel).resolve()
    if base not in target.parents:
        raise PathRejected("path escapes the data folder")
    return target


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def fsync_dir(path: Path) -> None:
    """Make a rename durable (POSIX only: Windows cannot open directories for fsync)."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def rename_noreplace(src: Path, dst: Path) -> None:
    """Rename without ever overwriting: FileExistsError when ``dst`` exists (Windows rename semantics)."""
    if os.name == "nt":
        os.rename(src, dst)
        return
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError:  # file system without hard links
        if dst.exists():
            raise FileExistsError(str(dst)) from None
        os.rename(src, dst)
        return
    os.unlink(src)


def prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove empty folders from ``start`` upwards, never ``stop`` itself or anything above it."""
    with contextlib.suppress(OSError, ValueError):
        current = start.resolve()
        stop = stop.resolve()
        while current != stop and stop in current.parents:
            if any(current.iterdir()):
                return
            current.rmdir()
            current = current.parent


# ----------------------------------------------------------------------------------------------- locking
class _RWLock:
    """Readers (file writes) share the workspace; the integrity check takes it exclusively (writer first)."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    async def acquire_shared(self) -> None:
        async with self._cond:
            await self._cond.wait_for(lambda: not self._writer and self._waiting_writers == 0)
            self._readers += 1

    async def release_shared(self) -> None:
        async with self._cond:
            self._readers -= 1
            self._cond.notify_all()

    async def acquire_exclusive(self) -> None:
        async with self._cond:
            self._waiting_writers += 1
            try:
                await self._cond.wait_for(lambda: not self._writer and self._readers == 0)
            finally:
                self._waiting_writers -= 1
            self._writer = True

    async def release_exclusive(self) -> None:
        async with self._cond:
            self._writer = False
            self._cond.notify_all()


# asyncio primitives must not cross event loops (tests and manage.py start several): one lock per loop.
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _RWLock] = weakref.WeakKeyDictionary()
_HELD: contextvars.ContextVar[str | None] = contextvars.ContextVar("elvin_workspace_lock", default=None)


def _rwlock() -> _RWLock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = _RWLock()
    return lock


@contextlib.asynccontextmanager
async def shared_lock() -> AsyncIterator[None]:
    """Hold while changing workspace files (re-entrant inside the same task)."""
    if _HELD.get():
        yield
        return
    lock = _rwlock()
    await lock.acquire_shared()
    token = _HELD.set("shared")
    try:
        yield
    finally:
        _HELD.reset(token)
        await lock.release_shared()


@contextlib.asynccontextmanager
async def exclusive_lock() -> AsyncIterator[None]:
    """Hold while comparing/repairing the whole workspace: no write runs meanwhile."""
    held = _HELD.get()
    if held == "exclusive":
        yield
        return
    if held == "shared":
        raise RuntimeError("the workspace lock cannot be upgraded from shared to exclusive")
    lock = _rwlock()
    await lock.acquire_exclusive()
    token = _HELD.set("exclusive")
    try:
        yield
    finally:
        _HELD.reset(token)
        await lock.release_exclusive()


# ----------------------------------------------------------------------------------------------- journal
_ACTIVE_TXNS: set[str] = set()


def _process_started() -> float:
    try:
        import psutil

        return float(psutil.Process(os.getpid()).create_time())
    except Exception:  # noqa: BLE001 - psutil missing or restricted: only the pid is compared
        return 0.0


_STARTED_AT = _process_started()


class Journal:
    """Write-ahead journal of one all-or-nothing change of workspace files (see the module docstring).

    Operations (paths relative to DATA_DIR):

    * ``write``: ``target``, ``tmp`` (new content), ``backup`` (old content while swapping), ``sha``, ``created``,
      ``blob`` (version blob), ``file_id``, ``ws_target`` - committed when the row has that path + hash;
    * ``move``: ``src`` -> ``dst`` with ``check`` "path" | "trash" | "untrash" (+ ``ws_dst`` / ``trash_rel``);
    * ``quarantine``: ``src`` moved out of the workspace into ``blob`` - committed when the record exists;
    * ``dir``: a project folder moved to the recycle bin / removed-projects (``file_ids``, ``prefix``).
    """

    def __init__(self, txn: str | None = None) -> None:
        self.txn = txn or uuid.uuid4().hex[:16]
        self.state = "prepared"
        self.ops: list[dict[str, Any]] = []
        self.created = time.time()
        self.pid = os.getpid()
        self.pid_started = _STARTED_AT

    @property
    def path(self) -> Path:
        return journal_root() / f"{self.txn}.json"

    def tmp_name(self, n: int) -> str:
        return f"{TMP_PREFIX}{self.txn}-{n}"

    def bak_name(self, n: int) -> str:
        return f"{BAK_PREFIX}{self.txn}-{n}"

    def begin(self) -> Journal:
        _ACTIVE_TXNS.add(self.txn)
        self.save()
        return self

    def save(self) -> None:
        payload = json.dumps({"txn": self.txn, "state": self.state, "created": self.created, "pid": self.pid,
                              "pid_started": self.pid_started, "ops": self.ops}, ensure_ascii=False)
        folder = journal_root()
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"{self.txn}.json.tmp"
        with open(tmp, "wb") as fh:
            fh.write(payload.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        fsync_dir(folder)

    def mark_committing(self) -> None:
        self.state = "committing"
        self.save()

    def release(self) -> None:
        """No longer owned by a running write: the next integrity check may recover it."""
        _ACTIVE_TXNS.discard(self.txn)

    def discard(self) -> None:
        self.release()
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()

    def finish(self) -> None:
        """After the database commit: drop the backups of replaced files, then the journal itself."""
        for op in self.ops:
            if op.get("backup"):
                with contextlib.suppress(OSError, PathRejected):
                    data_abs(op["backup"]).unlink(missing_ok=True)
        self.discard()

    @classmethod
    def load(cls, path: Path) -> Journal:
        data = json.loads(path.read_text(encoding="utf-8"))
        journal = cls(str(data["txn"]))
        journal.state = str(data.get("state", "prepared"))
        journal.ops = list(data.get("ops") or [])
        journal.created = float(data.get("created") or 0)
        journal.pid = int(data.get("pid") or 0)
        journal.pid_started = float(data.get("pid_started") or 0)
        return journal

    def is_live(self) -> bool:
        """Still owned by a running transaction (this process, or another worker process that is alive)."""
        if self.pid == os.getpid() and abs(self.pid_started - _STARTED_AT) < 1.0:
            return self.txn in _ACTIVE_TXNS
        try:
            import psutil

            proc = psutil.Process(self.pid)
            return not self.pid_started or abs(proc.create_time() - self.pid_started) < 1.0
        except Exception:  # noqa: BLE001 - no such process (or psutil unavailable): the owner is gone
            return False

    def referenced(self) -> set[str]:
        names: set[str] = set()
        for op in self.ops:
            for key in ("tmp", "backup"):
                if op.get(key):
                    names.add(op[key])
        return names

    # ------------------------------------------------------------------ recovery (runs in a worker thread)
    def recover(self, committed: bool) -> None:
        for op in (self.ops if committed else list(reversed(self.ops))):
            kind = op.get("kind")
            if kind == "write":
                self._recover_write(op, committed)
            elif kind in ("move", "dir"):
                self._recover_move(op, committed)
            elif kind == "quarantine":
                self._recover_quarantine(op, committed)

    @staticmethod
    def _recover_write(op: dict[str, Any], committed: bool) -> None:
        target = data_abs(op["target"])
        tmp = data_abs(op["tmp"]) if op.get("tmp") else None
        backup = data_abs(op["backup"]) if op.get("backup") else None
        blob = data_abs(op["blob"]) if op.get("blob") else None
        if committed:
            if tmp is not None and tmp.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, target)
            if backup is not None and backup.exists():
                backup.unlink()
            return
        if tmp is not None and tmp.exists():
            tmp.unlink()
        if backup is not None and backup.exists():
            os.replace(backup, target)
        elif op.get("created") and target.exists():
            with contextlib.suppress(OSError):
                if sha256_file(target) == op.get("sha"):  # only ever delete our own new file
                    target.unlink()
        if blob is not None and blob.exists():
            blob.unlink()

    @staticmethod
    def _recover_move(op: dict[str, Any], committed: bool) -> None:
        src, dst = data_abs(op["src"]), data_abs(op["dst"])
        if committed:
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
        elif dst.exists() and not src.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))

    @staticmethod
    def _recover_quarantine(op: dict[str, Any], committed: bool) -> None:
        if op.get("mode") == "move":  # the file itself was moved out of the workspace
            Journal._recover_move({"src": op["src"], "dst": op["blob"]}, committed)
            return
        src, blob = data_abs(op["src"]), data_abs(op["blob"])  # an encrypted copy was made, then src deleted
        if committed:
            if src.exists() and blob.exists():
                src.unlink()
        elif blob.exists() and src.exists():  # never delete the copy when it is the only one left
            blob.unlink()


async def _op_committed(db: AsyncSession, op: dict[str, Any]) -> bool | None:
    """Did the database commit the change of this journal operation? None = cannot tell from this op."""
    kind = op.get("kind")
    if kind == "dir":
        ids = op.get("file_ids") or []
        if not ids:
            return None
        row = await db.get(WorkspaceFile, int(ids[0]))
        return row is None or bool(row.deleted) or not row.path.startswith(op.get("prefix", "\x00"))
    fid = op.get("file_id")
    if not fid:
        return None
    row = await db.get(WorkspaceFile, int(fid))
    if kind == "write":
        return row is not None and row.sha256 == op.get("sha") and row.path == op.get("ws_target")
    if kind == "move":
        check = op.get("check", "path")
        if check == "trash":
            return row is not None and bool(row.deleted) and row.trash_path == op.get("trash_rel")
        return row is not None and not row.deleted and row.path == op.get("ws_dst")
    if kind == "quarantine":
        return row is not None and row.scan_status == "quarantined"
    return None


async def _journal_committed(db: AsyncSession, journal: Journal) -> bool:
    decided: bool | None = None
    for op in journal.ops:
        verdict = await _op_committed(db, op)
        if verdict is True:
            return True
        if verdict is False:
            decided = False
    return decided is None  # nothing in the database depends on it (e.g. untracked folder): finish it


async def recover_journals(db: AsyncSession) -> set[str]:
    """Roll interrupted changes back (database not committed) or forward (committed).

    Returns the temp/backup files that still belong to live transactions of other processes (kept by the
    leftover sweep of the integrity scan)."""
    keep: set[str] = set()
    folder = journal_root()
    if not folder.exists():
        return keep
    for path in sorted(folder.glob("*.json")):
        try:
            journal = Journal.load(path)
        except (OSError, ValueError, KeyError):
            logger.error("unreadable file journal %s - moved aside", path.name)
            with contextlib.suppress(OSError):
                path.replace(path.with_name(path.name + ".bad"))
            continue
        if journal.is_live():
            keep |= journal.referenced()
            continue
        committed = journal.state == "committing" and await _journal_committed(db, journal)
        try:
            await asyncio.to_thread(journal.recover, committed)
        except (OSError, PathRejected):
            logger.exception("could not recover file journal %s (kept for the next check)", journal.txn)
            keep |= journal.referenced()
            continue
        journal.discard()
        logger.warning("interrupted file change %s %s", journal.txn, "completed" if committed else "rolled back")
    for leftover in folder.glob("*.json.tmp"):
        with contextlib.suppress(OSError):
            leftover.unlink()
    return keep


# ----------------------------------------------------------------------------------------------- integrity
def _walk_disk(keep_internal: set[str]) -> tuple[dict[str, tuple[int, int]], list[str]]:
    """Every regular file in the workspace: {rel: (size, mtime_ns)}. Links are reported, never followed; journal
    leftovers that no live transaction owns are deleted; OS clutter is ignored."""
    base = root()
    files: dict[str, tuple[int, int]] = {}
    links: list[str] = []
    stack = [base]
    data_base = get_settings().DATA_DIR.resolve()
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                rel = Path(entry.path).relative_to(base).as_posix()
                junction = getattr(entry, "is_junction", lambda: False)()
                if entry.is_symlink() or junction:
                    links.append(rel)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIR_NAMES:
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if is_internal_name(entry.name):
                    if Path(entry.path).resolve().relative_to(data_base).as_posix() not in keep_internal:
                        with contextlib.suppress(OSError):
                            os.unlink(entry.path)
                    continue
                if is_junk_name(entry.name):
                    continue
                st = entry.stat(follow_symlinks=False)
                files[rel] = (int(st.st_size), int(st.st_mtime_ns))
            except (OSError, ValueError):
                continue
    return files, sorted(links)


async def _latest_blobs(db: AsyncSession, ids: list[int]) -> dict[int, FileVersion]:
    """Newest version with a stored copy (blob on disk) per file id."""
    found: dict[int, FileVersion] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows = (await db.execute(select(FileVersion).where(FileVersion.file_id.in_(chunk), FileVersion.blob_path != "")
                                 .order_by(FileVersion.file_id, FileVersion.version_no.desc()))).scalars().all()
        for version in rows:
            if version.file_id in found:
                continue
            with contextlib.suppress(PathRejected, OSError):
                if data_abs(version.blob_path).is_file():
                    found[version.file_id] = version
    return found


def in_skipped_dir(rel: str) -> bool:
    """True when a workspace path lies inside a folder the integrity walk skips (SKIP_DIR_NAMES)."""
    return any(part in SKIP_DIR_NAMES for part in rel.replace("\\", "/").split("/")[:-1])


async def scan_workspace(db: AsyncSession, *, keep_internal: set[str] | None = None) -> dict[str, Any]:
    """Compare disk and database (read-only except for refreshing unchanged files' mtime bookkeeping)."""
    disk, links = await asyncio.to_thread(_walk_disk, keep_internal or set())
    rows = list((await db.execute(select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False)))).scalars())
    if db.in_transaction() and not (db.new or db.dirty or db.deleted):
        await db.commit()  # hashing can take a while: hold no read transaction (SQLite lock) meanwhile
    by_path = {r.path: r for r in rows}
    changed: list[dict[str, Any]] = []
    missing_rows: list[WorkspaceFile] = []
    touched = False
    for row in rows:
        if in_skipped_dir(row.path):
            continue  # the walk never enters .git / node_modules / venv...: such files are neither missing nor changed
        info = disk.get(row.path)
        if info is None:
            missing_rows.append(row)
            continue
        size, mtime = info
        meta = dict(row.meta or {})
        if size == row.size and meta.get("mtime_ns") == mtime:
            continue  # unchanged (same size and modification time as when the app wrote it)
        try:
            sha = await asyncio.to_thread(sha256_file, root() / row.path)
        except OSError:
            continue
        if sha == row.sha256:
            meta["mtime_ns"] = mtime
            row.meta = meta
            touched = True
        else:
            changed.append({"file_id": row.id, "name": row.name, "path": row.path, "category": row.category,
                            "old_size": row.size, "new_size": size, "old_sha256": row.sha256, "new_sha256": sha})
    unknown_paths = sorted(p for p in disk if p not in by_path)
    moved: list[dict[str, Any]] = []
    matched: set[str] = set()
    if missing_rows and unknown_paths:
        by_size: dict[int, list[str]] = defaultdict(list)
        for p in unknown_paths:
            by_size[disk[p][0]].append(p)
        hashes: dict[str, str] = {}
        for row in missing_rows:
            for p in by_size.get(row.size, ()):
                if p in matched:
                    continue
                if p not in hashes:
                    try:
                        hashes[p] = await asyncio.to_thread(sha256_file, root() / p)
                    except OSError:
                        hashes[p] = ""
                if hashes[p] == row.sha256:
                    moved.append({"file_id": row.id, "name": row.name, "category": row.category, "from": row.path,
                                  "to": p, "size": row.size, "accept_ok": location_ok(row.category, p)})
                    matched.add(p)
                    break
    moved_ids = {m["file_id"] for m in moved}
    lost = [r for r in missing_rows if r.id not in moved_ids]
    blobs = await _latest_blobs(db, [r.id for r in lost] + [c["file_id"] for c in changed])
    missing = [{"file_id": r.id, "name": r.name, "path": r.path, "category": r.category, "size": r.size,
                "restorable": r.id in blobs} for r in lost]
    for item in changed:
        item["revertable"] = item["file_id"] in blobs
    unknown: list[dict[str, Any]] = []
    managed: list[dict[str, Any]] = []
    for p in unknown_paths:
        if p in matched:
            continue
        if p.startswith("projects/"):
            # Unregistered files in a project folder belong to the coding agent, which keeps its own hash-chained
            # index and versions (app/services/code): they are never "unknown" here and never lock the app.
            continue
        name = p.rsplit("/", 1)[-1]
        cat = category_for(name)
        item = {"path": p, "name": name, "size": disk[p][0], "category": cat, "in_place_ok": location_ok(cat, p)}
        (managed if p.split("/", 1)[0] in MANAGED_DIRS else unknown).append(item)
    if touched:
        await db.commit()
    report = {"checked_at": time.time(), "moved": moved, "missing": missing, "changed": changed, "unknown": unknown,
              "managed": managed, "links": links, "files_on_disk": len(disk), "files_in_db": len(rows)}
    report["problems"] = len(moved) + len(missing) + len(changed) + len(unknown)
    return report


def public_report(report: dict[str, Any]) -> dict[str, Any]:
    """The report as shown in the dialog: complete counts, lists capped at REPORT_LIST_MAX."""
    out = {k: v for k, v in report.items() if not isinstance(v, list)}
    out["counts"] = {}
    out["truncated"] = False
    for key in ("moved", "missing", "changed", "unknown", "managed", "links", "auto"):
        items = list(report.get(key) or [])
        out["counts"][key] = len(items)
        out[key] = items[:REPORT_LIST_MAX]
        out["truncated"] = out["truncated"] or len(items) > REPORT_LIST_MAX
    out["blocked"] = report.get("problems", 0) > 0
    return out


def set_integrity(report: dict[str, Any]) -> dict[str, Any]:
    public = public_report(report)
    INTEGRITY["report"] = public
    INTEGRITY["blocked"] = bool(public["blocked"])
    return public


async def startup_integrity_check(db: AsyncSession) -> dict[str, Any]:
    """Recover interrupted writes, then compare the workspace with the database (see the module docstring).

    Sets ``INTEGRITY`` (read by the access gate) and returns the report shown by the /integrity dialog."""
    from app.services import file_ops  # the file manager service builds on this module

    ensure_layout()
    async with exclusive_lock():
        keep = await recover_journals(db)
        report = await scan_workspace(db, keep_internal=keep)
        if report["managed"]:
            report["auto"] = await file_ops.register_managed(db, report["managed"])
            waiting = {r["path"] for r in report["auto"] if r["status"] in ("pending", "refused")}
            report["managed"] = [m for m in report["managed"] if m["path"] in waiting]
    public = set_integrity(report)
    if public["blocked"]:
        counts = public["counts"]
        logger.warning("workspace integrity: %s - the app is locked until the user decides (/integrity)", counts)
        with contextlib.suppress(Exception):
            from app.services.notifications import notify

            await notify("Workspace files need your attention",
                         f"{counts['moved']} moved, {counts['missing']} missing, {counts['changed']} changed outside "
                         f"the app, {counts['unknown']} unknown. Open the file check to decide what to do.",
                         level="warn", kind="files", link="/integrity")
    return public


# ----------------------------------------------------------------------------------------------- projects
async def remove_project_files(slug: str, *, delete: bool) -> dict[str, Any]:
    """Called when a project is deleted: its folder goes to the recycle bin (``delete=True``, restorable per file)
    or is kept outside the workspace under data/removed-projects. Returns ``{"files": ..., "path": ...}``."""
    from app.services import file_ops

    return await file_ops.remove_project_folder(slug, project_dir(slug), to_recycle_bin=delete)


def disk_usage() -> dict[str, Any]:
    total = 0
    count = 0
    for dirpath, _dirs, files in os.walk(root()):
        for f in files:
            try:
                total += (Path(dirpath) / f).stat().st_size
                count += 1
            except OSError:
                pass
    return {"bytes": total, "files": count}
