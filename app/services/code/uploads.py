"""Folder upload into a project (folder picker with ``webkitdirectory`` or drag & drop), in three steps:

1. ``plan`` - the browser announces every relative path and size first; nothing is uploaded before all of them
   pass. An escaping path (``..``, ``/abs``, ``C:\\x``, ``\\\\server``) refuses the whole upload (like zip-slip),
   so do Windows-reserved names, bad characters, two paths that collide (also case-insensitively) and a path that
   is both a file and a folder. ``.git``, dependency/cache folders (node_modules, __pycache__, .venv ...) and OS
   junk (.DS_Store, Thumbs.db, __MACOSX) are skipped. Limits: UPLOAD_MAX_FILES files, UPLOAD_MAX_TOTAL_BYTES in
   total, UPLOAD_MAX_FILE_BYTES per file.
2. ``receive`` - batches below the request size limit are staged OUTSIDE the workspace
   (``data/code/uploads/<id>/``); each file must have exactly its announced size and is scanned by ClamAV. Malware
   or an unreachable scanner (fail closed) cancels the whole upload - nothing is written.
3. ``commit`` - every file goes through the write-ahead journal in one transaction (all-or-nothing; a symlink or
   junction anywhere on the way is refused by ``resolve_in``) and the project is saved as one version.

Browsers never upload links themselves (they read the files they point at); the staged files are plain files
written by this module. Unfinished uploads are deleted after UPLOAD_SESSION_TTL_S.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import time
import weakref
from pathlib import Path
from typing import Any

from app.models.chat import Project
from app.services.code import archive, versions
from app.services.code import limits as L
from app.services.code.fsutil import atomic_write, code_data_root, project_lock, run_uncancellable, sha256_bytes
from app.services.code.journal import Change, JournalError, apply_changes
from app.services.code.paths import SKIP_DIRS, PathRefused, clean_project_rel, project_root, resolve_in

JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini", "__macosx"})
_ID = re.compile(r"^[a-f0-9]{24}$")
_DRIVE = re.compile(r"^[A-Za-z]:")
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = weakref.WeakKeyDictionary()


class UploadRefused(ValueError):
    """The upload (or this batch) was refused; nothing was written to the project. Message is safe to show."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def uploads_root() -> Path:
    root = code_data_root() / "uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _dir(upload_id: str) -> Path:
    if not _ID.match(upload_id or ""):
        raise LookupError("upload not found")
    return uploads_root() / upload_id


def _load(upload_id: str, project_id: int) -> dict[str, Any]:
    try:
        data = json.loads((_dir(upload_id) / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LookupError("upload not found (finished, cancelled or expired)") from exc
    if int(data.get("project_id") or 0) != int(project_id):
        raise LookupError("upload not found")
    return data


def _save(data: dict[str, Any]) -> None:
    atomic_write(_dir(data["id"]) / "session.json", json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _lock(upload_id: str) -> asyncio.Lock:
    locks = _LOCKS.setdefault(asyncio.get_running_loop(), {})
    return locks.setdefault(upload_id, asyncio.Lock())


def _forget_lock(upload_id: str) -> None:
    """Drop the lock of a finished or cancelled upload (called on the event loop)."""
    _LOCKS.get(asyncio.get_running_loop(), {}).pop(upload_id, None)


def _skip(parts: list[str]) -> bool:
    low = [p.lower() for p in parts]
    return (".git" in low or any(p in SKIP_DIRS for p in parts[:-1]) or any(p in JUNK_NAMES for p in low)
            or low[-1].startswith(".~elvin-"))


def _size(n: int) -> str:
    return f"{n / (1024 * 1024):.0f} MB" if n >= 1024 * 1024 else f"{n // 1024} KB"


# ------------------------------------------------------------------ 1. plan
def plan(project_id: int, user_id: int | None, dest: str, files: list[dict[str, Any]]) -> dict[str, Any]:
    """Check every announced path and size; create the staging session. Raises UploadRefused / PathRefused."""
    if len(files) > L.UPLOAD_MAX_LISTED:
        raise UploadRefused(f"the folder lists {len(files)} files (at most {L.UPLOAD_MAX_LISTED} can be checked)")
    folder = clean_project_rel(dest) if (dest or "").strip() else ""
    accepted: list[dict[str, Any]] = []
    skipped: list[str] = []
    seen: dict[str, str] = {}
    for item in files:
        raw = str(item.get("path") or "")
        size = int(item.get("size") or 0)
        norm = raw.replace("\\", "/")
        parts = [p for p in norm.split("/") if p not in ("", ".")]
        if norm.startswith("/") or _DRIVE.match(norm) or ".." in parts or not parts:
            raise UploadRefused(f"refused path {raw[:160]!r}: it would leave the project folder - nothing was "
                                "uploaded")
        if _skip(parts):
            skipped.append(raw)
            continue
        target = clean_project_rel(f"{folder}/{'/'.join(parts)}" if folder else "/".join(parts))
        if size < 0:
            raise UploadRefused(f"{raw[:160]}: invalid size")
        if size > L.UPLOAD_MAX_FILE_BYTES:
            raise UploadRefused(f"{raw[:160]} is larger than {_size(L.UPLOAD_MAX_FILE_BYTES)} - nothing was uploaded")
        key = target.lower()
        if key in seen:
            raise UploadRefused(f"{raw[:160]} and {seen[key][:160]} would be the same file - nothing was uploaded")
        seen[key] = raw
        accepted.append({"path": raw, "target": target, "size": size, "got": False, "sha": None})
    if not accepted:
        raise UploadRefused("there is nothing to upload" + (f" ({len(skipped)} file(s) in .git, dependency folders "
                                                            "or OS junk are skipped)" if skipped else ""))
    total = sum(a["size"] for a in accepted)
    if len(accepted) > L.UPLOAD_MAX_FILES:
        raise UploadRefused(f"{len(accepted)} files - at most {L.UPLOAD_MAX_FILES} per upload")
    if total > L.UPLOAD_MAX_TOTAL_BYTES:
        raise UploadRefused(f"{_size(total)} in total - at most {_size(L.UPLOAD_MAX_TOTAL_BYTES)} per upload")
    for a in accepted:  # "src" as a file and "src/app.py" in the same upload cannot both exist
        parts = a["target"].lower().split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in seen:
                raise UploadRefused(f"{'/'.join(a['target'].split('/')[:i])} is both a file and a folder in this "
                                    "upload - nothing was uploaded")
    cleanup_stale()
    open_now = [d for d in uploads_root().iterdir() if d.is_dir()]
    if len(open_now) >= L.UPLOAD_SESSIONS_MAX:
        raise UploadRefused("too many unfinished uploads - wait for them or cancel one", 429)
    data = {"id": secrets.token_hex(12), "project_id": int(project_id), "user_id": user_id, "dest": folder,
            "created": time.time(), "files": accepted, "skipped_count": len(skipped)}
    _dir(data["id"]).mkdir(parents=True)
    _save(data)
    return {"upload_id": data["id"], "dest": folder, "files": [{"path": a["path"], "target": a["target"]}
                                                              for a in accepted],
            "count": len(accepted), "total_bytes": total, "skipped": skipped[:50], "skipped_count": len(skipped),
            "batch_files": L.UPLOAD_BATCH_FILES, "batch_bytes": L.UPLOAD_BATCH_BYTES,
            "max_file_bytes": L.UPLOAD_MAX_FILE_BYTES}


# ------------------------------------------------------------------ 2. receive a batch
async def receive(upload_id: str, project_id: int, items: list[tuple[str, bytes]]) -> dict[str, Any]:
    """Stage one batch after checking sizes and scanning every file with ClamAV (fail closed)."""
    async with _lock(upload_id):
        data = _load(upload_id, project_id)
        index = {f["path"]: i for i, f in enumerate(data["files"])}
        batch: list[tuple[int, bytes]] = []
        for raw, content in items:
            i = index.get(raw)
            if i is None:
                raise UploadRefused(f"{raw[:160]} is not part of this upload")
            entry = data["files"][i]
            if entry["got"] or any(j == i for j, _ in batch):
                raise UploadRefused(f"{raw[:160]} was sent twice")
            if len(content) != int(entry["size"]):
                raise UploadRefused(f"{raw[:160]}: {len(content)} bytes arrived but {entry['size']} were announced "
                                    "(the file changed while uploading?)")
            batch.append((i, content))
        try:
            infected = await archive.scan_files([(data["files"][i]["target"], c) for i, c in batch])
        except archive.ArchiveRefused as exc:
            abort(upload_id, project_id)
            _forget_lock(upload_id)
            raise UploadRefused(f"{exc} - the upload was cancelled", 503) from exc
        if infected:
            abort(upload_id, project_id)
            _forget_lock(upload_id)
            raise UploadRefused("ClamAV found malware, the whole upload was cancelled and nothing was saved: "
                                + ", ".join(f"{x['path']} ({x['signature']})" for x in infected[:10]))

        def stage() -> None:
            folder = _dir(upload_id)
            for i, content in batch:
                atomic_write(folder / f"{i}.bin", content)
                data["files"][i]["got"] = True
                data["files"][i]["sha"] = sha256_bytes(content)
            _save(data)

        await asyncio.to_thread(stage)
    got = [f for f in data["files"] if f["got"]]
    return {"received": len(got), "total": len(data["files"]), "bytes": sum(int(f["size"]) for f in got),
            "scanned": len(batch)}


# ------------------------------------------------------------------ 3. commit
def _read_staged(upload_id: str, data: dict[str, Any]) -> list[Change]:
    folder = _dir(upload_id)
    changes: list[Change] = []
    for i, f in enumerate(data["files"]):
        content = (folder / f"{i}.bin").read_bytes()
        if sha256_bytes(content) != f.get("sha"):
            raise UploadRefused(f"the staged copy of {f['path'][:160]} changed - upload it again")
        changes.append(Change(f["target"], content))
    return changes


def _existing(base: Path, targets: list[str]) -> int:
    n = 0
    for target in targets:
        try:
            n += resolve_in(base, target).is_file()
        except PathRefused:
            continue
    return n


async def commit(db: Any, project: Project, upload_id: str) -> dict[str, Any]:
    """Write every staged file at once (journal, all-or-nothing) and save one version."""
    async with _lock(upload_id):
        data = _load(upload_id, project.id)
        missing = [f["path"] for f in data["files"] if not f["got"]]
        if missing:
            raise UploadRefused(f"{len(missing)} file(s) have not arrived yet (e.g. {missing[0][:120]})", 409)
        try:
            changes = await asyncio.to_thread(_read_staged, upload_id, data)
        except OSError as exc:
            abort(upload_id, project.id)
            raise UploadRefused("the staged files are incomplete - upload the folder again") from exc
        dest = data.get("dest") or ""
        try:
            async with project_lock(project.id):
                base = project_root(project.slug)
                replaced = await asyncio.to_thread(_existing, base, [c.path for c in changes])
                result = await run_uncancellable(apply_changes, project.id, base, changes,
                                                 label=f"folder upload ({len(changes)} files)")
                version, _ = await versions.snapshot_unlocked(
                    db, project, label=f"uploaded {len(changes)} file(s)" + (f" into {dest}" if dest else ""),
                    author="user")
        except (PathRefused, JournalError) as exc:
            raise UploadRefused(f"nothing was written: {exc}") from exc
        finally:
            abort(upload_id, project.id)
            _forget_lock(upload_id)
    return {"ok": True, "files": len(changes), "written": len(result["written"]),
            "unchanged": len(result["unchanged"]), "replaced": replaced, "dest": dest,
            "skipped_count": int(data.get("skipped_count") or 0),
            "version_no": version.version_no if version else None}


# ------------------------------------------------------------------ cancel / cleanup
def abort(upload_id: str, project_id: int | None = None) -> bool:
    """Delete an upload's staging folder (nothing was written to the project). True when it existed."""
    try:
        folder = _dir(upload_id)
    except LookupError:
        return False
    if project_id is not None:
        try:
            _load(upload_id, project_id)
        except LookupError:
            return False
    existed = folder.exists()
    shutil.rmtree(folder, ignore_errors=True)
    return existed


def cleanup_stale(max_age_s: float | None = None) -> int:
    """Remove staging folders of uploads older than UPLOAD_SESSION_TTL_S."""
    limit = time.time() - (L.UPLOAD_SESSION_TTL_S if max_age_s is None else max_age_s)
    removed = 0
    for folder in uploads_root().iterdir():
        try:
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed
