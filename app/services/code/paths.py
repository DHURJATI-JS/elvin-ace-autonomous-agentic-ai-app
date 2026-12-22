"""The project folder boundary: every read, write and deletion of the coding agent goes through here.

Refused (and reported to the user): absolute paths (``/x``, ``C:\\x``, ``\\\\server``), ``..``, ``~``, ``.git``
anywhere in the path, Windows-reserved names (CON, NUL, COM1...), characters Windows cannot store, alternate data
streams (``:``), control characters, trailing dots/spaces, over-long names, and anything that is (or passes
through) a symlink or junction - so nothing can ever land outside ``projects/<slug>/`` of the workspace.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from app.services.workspace import PathRejected, project_dir

#: never versioned, listed, scanned or written by the agent (rebuilt by tools, or private to git)
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache",
                       ".ruff_cache", ".tox", ".next", ".cache", ".parcel-cache", ".gradle", ".eggs"})
RESERVED = frozenset({"con", "prn", "aux", "nul", "clock$", "conin$", "conout$",
                      *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10)),
                      "com¹", "com²", "com³", "lpt¹", "lpt²", "lpt³"})
_BAD_CHARS = set('<>:"|?*') | {chr(c) for c in range(32)} | {"\x7f"}
MAX_PATH_CHARS = 240
MAX_PART_CHARS = 120


class PathRefused(PathRejected):
    """A path outside the project boundary (message is safe to show)."""


def clean_project_rel(rel: str) -> str:
    """Normalise a project-relative path ("src/app.py") or raise :class:`PathRefused`."""
    if not isinstance(rel, str):
        raise PathRefused("path must be text")
    raw = rel.replace("\\", "/").strip()
    if not raw:
        raise PathRefused("empty path")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":") or raw.startswith("//"):
        raise PathRefused(f"absolute paths are not allowed: {rel[:120]}")
    while raw.startswith("./"):
        raw = raw[2:]
    parts: list[str] = []
    for part in PurePosixPath(raw).parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise PathRefused(f"'..' is not allowed: {rel[:120]}")
        if part.startswith("~"):
            raise PathRefused(f"'~' paths are not allowed: {rel[:120]}")
        if part.lower() == ".git":
            raise PathRefused(f".git is off limits: {rel[:120]}")
        if any(ch in _BAD_CHARS for ch in part):
            raise PathRefused(f"invalid character in: {rel[:120]}")
        if part.endswith((" ", ".")):
            raise PathRefused(f"names may not end with a dot or space: {rel[:120]}")
        if part.split(".")[0].lower() in RESERVED:
            raise PathRefused(f"reserved Windows name: {part}")
        if len(part) > MAX_PART_CHARS:
            raise PathRefused(f"name too long: {part[:40]}…")
        parts.append(part)
    if not parts:
        raise PathRefused("empty path")
    out = "/".join(parts)
    if len(out) > MAX_PATH_CHARS:
        raise PathRefused("path too long")
    return out


def _is_link(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    # Windows junctions / mount points are reparse points that os.path.islink does not report. Only "name
    # surrogate" reparse tags redirect to another path (symlink, junction, WSL link); cloud placeholders
    # (OneDrive) are reparse points too but stay where they are.
    attrs = getattr(st, "st_file_attributes", 0)
    if not attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    tag = getattr(st, "st_reparse_tag", None)
    return True if tag is None else bool(tag & 0x20000000)


def resolve_in(base: Path, rel: str) -> Path:
    """Absolute path of ``rel`` inside ``base``. Refuses links anywhere on the way and any escape."""
    clean = clean_project_rel(rel)
    root = base.resolve()
    if _is_link(base):
        raise PathRefused("the project folder itself is a link")
    current = root
    for part in clean.split("/"):
        current = current / part
        if _is_link(current):
            raise PathRefused(f"symlinks/junctions are not allowed: {clean}")
    target = current.resolve(strict=False)
    if target != root and root not in target.parents:
        raise PathRefused(f"path escapes the project folder: {clean}")
    return target


def rel_of(base: Path, path: Path) -> str:
    return path.resolve().relative_to(base.resolve()).as_posix()


def project_root(slug: str, *, create: bool = True) -> Path:
    """The project's folder inside the workspace (``projects/<slug>``)."""
    folder = project_dir(slug)
    if _is_link(folder):
        raise PathRefused("the project folder is a link")
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


@dataclass(frozen=True)
class FileEntry:
    rel: str
    path: Path
    size: int
    mtime: float


def iter_files(base: Path, *, folder: str = "", max_files: int = 20000,
               skip_dirs: frozenset[str] = SKIP_DIRS) -> list[FileEntry]:
    """Regular files under ``base`` (or a sub-folder), sorted, never following links, skipping SKIP_DIRS."""
    root = base.resolve()
    start = resolve_in(root, folder) if folder else root
    out: list[FileEntry] = []
    if not start.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not _is_link(here / d))
        for name in sorted(filenames):
            p = here / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or _is_link(p) or name.startswith(".~elvin-"):
                continue
            out.append(FileEntry(p.relative_to(root).as_posix(), p, st.st_size, st.st_mtime))
            if len(out) >= max_files:
                return out
    return out


def tree(base: Path, *, max_entries: int = 5000) -> list[dict[str, Any]]:
    """Nested file tree for the editor: [{"name", "path", "type": "dir"|"file", "size", "children"}]."""
    root = base.resolve()
    count = 0

    def walk(folder: Path) -> list[dict[str, Any]]:
        nonlocal count
        items: list[dict[str, Any]] = []
        try:
            entries = sorted(os.scandir(folder), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        except OSError:
            return items
        for entry in entries:
            if count >= max_entries:
                break
            p = Path(entry.path)
            if _is_link(p) or entry.name.startswith(".~elvin-"):
                continue
            rel = p.relative_to(root).as_posix()
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIP_DIRS:
                    items.append({"name": entry.name, "path": rel, "type": "dir", "skipped": True, "children": []})
                    continue
                count += 1
                items.append({"name": entry.name, "path": rel, "type": "dir", "children": walk(p)})
            elif entry.is_file(follow_symlinks=False):
                count += 1
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    size = 0
                items.append({"name": entry.name, "path": rel, "type": "file", "size": size})
        return items

    return walk(root) if root.exists() else []
