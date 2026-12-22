"""Versioned, all-or-nothing storage of office files (and their media) in the workspace.

Every save is one complete snapshot: the file in its category folder (``documents/x.edoc`` ...) is replaced
atomically, an encrypted copy is kept as a ``FileVersion`` (``data/versions/<file_id>/<n>-<sha>.bin``) - all in one
transaction. If any step fails nothing changes. A save that is not marked ``done`` is refused (Prompt 1: "unless
response['done'] is true that version will not be saved").

Writes go through the files module (``app.services.file_ops``: journaled writes, content checks, ClamAV, version
pruning, search indexing). If that module cannot be imported, an equivalent built-in writer with the same on-disk
conventions is used (version blobs relative to DATA_DIR, encryption purpose ``file-version``).

Optimistic concurrency: ``WorkspaceFile.version_count`` is the latest version number. A save names the version it
was based on; it is compared under the file lock (re-entrant, same lock order as file_ops) so two devices can never
silently overwrite each other - the later one gets :class:`Conflict` and decides in the UI.

Autosave coalescing (the version history keeps at most LIMITS["versions_per_file"] versions): an editor autosave
(author "user", note "autosave") replaces the newest version when that one is also an autosave of the same burst -
a burst lasts :data:`AUTOSAVE_COALESCE_S` from its first autosave. The new version still gets the next number (other
devices see the change), the superseded autosave is removed. Explicit saves, restores and AI edits always add a
version and end the burst.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import CryptoError, decrypt_bytes, encrypt_bytes
from app.core.limits import LIMITS, enforce_count
from app.models.files import FileVersion, WorkspaceFile
from app.services import workspace as ws
from app.services.office.model import EXT_TO_KIND, KINDS, OfficeFormatError, summary, validate

logger = logging.getLogger(__name__)

OFFICE_EXTS = tuple(f".{k['ext']}" for k in KINDS.values())
MEDIA_FOLDERS = ("images", "backgrounds", "screenshots")
IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
              "webp": "image/webp", "bmp": "image/bmp", "svg": "image/svg+xml"}
BLOB_PURPOSE = "file-version"  # same as app.services.file_ops (version snapshots are interchangeable)
INDEX_EVERY_S = 180  # autosaves re-index a file for search at most this often
_LAST_INDEX: dict[int, float] = {}
AUTOSAVE_NOTE = "autosave"
#: Autosaves within this many seconds of the first autosave of a burst replace each other (one version per burst).
AUTOSAVE_COALESCE_S = 10 * 60
_CHAIN_KEY = "office_autosave"  # WorkspaceFile.meta: {"v": newest autosave version, "since": burst start (epoch)}


class OfficeError(Exception):
    status_code = 400

    def __init__(self, message: str, status_code: int | None = None, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        self.extra = extra


class NotFound(OfficeError):
    status_code = 404


class Conflict(OfficeError):
    status_code = 409


class Rejected(OfficeError):
    """All-or-nothing refusal: incomplete (done != true) or invalid content. Nothing was saved."""

    status_code = 422


def _fops() -> ModuleType | None:
    """The files module's write pipeline when it is importable (it is part of the app; tests may disable it)."""
    if _FORCE_FALLBACK:
        return None
    try:
        from app.services import file_ops
    except Exception:  # pragma: no cover - only while that module is broken/missing
        logger.warning("app.services.file_ops unavailable - office files use the built-in writer", exc_info=True)
        return None
    needed = ("commit_writes", "WritePlan", "file_locks", "trash_file", "read_version", "list_versions",
              "get_version", "resolve_folder", "FileOpError", "rename_file", "queue_index")
    return file_ops if all(hasattr(file_ops, n) for n in needed) else None


_FORCE_FALLBACK = False


def _map_fops_error(exc: Exception) -> OfficeError:
    name = type(exc).__name__
    status = int(getattr(exc, "status", 400) or 400)
    if name == "WriteRefused":
        return Rejected(str(exc))
    if name == "NotFound":
        return NotFound(str(exc))
    return OfficeError(str(exc), status)


# --------------------------------------------------------------------------- names & paths
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f~]')


def slug_name(title: str, default: str = "Untitled") -> str:
    s = _BAD_CHARS.sub(" ", title or "")
    s = re.sub(r"\s+", " ", s).strip()[:80].strip(" .")
    if not s:
        s = default
    if s.split(".")[0].lower() in ws.RESERVED:
        s = f"{s}-file"
    return s


async def unique_path(db: AsyncSession, folder: str, stem: str, ext: str, *, exclude_id: int | None = None) -> str:
    for n in range(1, 500):
        candidate = f"{folder}/{stem}.{ext}" if n == 1 else f"{folder}/{stem} ({n}).{ext}"
        rel = ws.clean_rel(candidate)
        stmt = select(WorkspaceFile.id).where(func.lower(WorkspaceFile.path) == rel.lower())
        if exclude_id is not None:
            stmt = stmt.where(WorkspaceFile.id != exclude_id)
        taken = (await db.execute(stmt.limit(1))).scalar()
        if taken is None and not ws.resolve(rel).exists():
            return rel
    return ws.clean_rel(f"{folder}/{stem}-{uuid.uuid4().hex[:8]}.{ext}")


def kind_of(wf: WorkspaceFile) -> str | None:
    ext = wf.name.rsplit(".", 1)[-1].lower() if "." in wf.name else ""
    return EXT_TO_KIND.get(ext)


def editor_url(kind: str, file_id: int) -> str:
    return f"/office/{kind}/{file_id}"


def media_url(file_id: int) -> str:
    return f"/api/office/media/{file_id}"


def _encode(content: dict[str, Any]) -> bytes:
    return json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def file_info(wf: WorkspaceFile) -> dict[str, Any]:
    kind = kind_of(wf)
    office = dict((wf.meta or {}).get("office") or {})
    data: dict[str, Any] = {
        "id": wf.id, "kind": kind, "title": office.get("title") or wf.name.rsplit(".", 1)[0], "name": wf.name,
        "path": wf.path, "version": wf.version_count, "size": wf.size, "origin": wf.origin,
        "project_id": wf.project_id, "created_at": iso(wf.created_at), "updated_at": iso(wf.updated_at),
        "preview": office, "sha": wf.sha256, "deleted": bool(wf.deleted),
    }
    if kind:
        data["url"] = editor_url(kind, wf.id)
        if kind in ("doc", "slides"):
            data["present_url"] = editor_url(kind, wf.id) + "/present"
    return data


def _office_meta(kind: str, content: dict[str, Any]) -> dict[str, Any]:
    return {"office": summary(kind, content), "editor": "office"}


def _needs_scan(data: bytes) -> bool:
    """Office JSON is schema-validated text; only embedded data: URLs (pictures) can carry foreign bytes."""
    return b"data:" in data


async def _index_later(fops: ModuleType, file_id: int, *, user_id: int | None, force: bool = False) -> None:
    now = time.monotonic()
    if force or now - _LAST_INDEX.get(file_id, 0.0) > INDEX_EVERY_S:
        _LAST_INDEX[file_id] = now
        with contextlib.suppress(Exception):
            await fops.queue_index([file_id], user_id=user_id)


# --------------------------------------------------------------------------- disk helpers (fallback writer)
def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".elvin-{uuid.uuid4().hex[:8]}-{path.name}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(12):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: another process (indexer, AV) holds the file for a moment
            if attempt == 11:
                with contextlib.suppress(OSError):
                    tmp.unlink()
                raise
            time.sleep(0.05 * (attempt + 1))


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return None


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def _data_dir() -> Path:
    return get_settings().DATA_DIR.resolve()


def blob_abs(rel: str) -> Path:
    """Resolve a FileVersion.blob_path (relative to DATA_DIR; older layouts relative to data/versions)."""
    p = Path(rel)
    for c in ([p] if p.is_absolute() else [_data_dir() / rel, ws.versions_root() / rel]):
        if c.is_file():
            return c
    return _data_dir() / rel


def _write_blob(file_id: int, version_no: int, sha: str, data: bytes) -> tuple[Path, str]:
    target = ws.versions_root() / str(file_id) / f"{version_no}-{sha[:16]}.bin"
    _atomic_write(target, encrypt_bytes(data, BLOB_PURPOSE))
    return target, target.resolve().relative_to(_data_dir()).as_posix()


def _decrypt_blob(raw: bytes) -> bytes:
    try:
        return decrypt_bytes(raw, BLOB_PURPOSE)
    except CryptoError:
        return decrypt_bytes(raw)  # blobs written with the default purpose


# --------------------------------------------------------------------------- queries
async def get_file(db: AsyncSession, file_id: int, kind: str | None = None, *, include_deleted: bool = False
                   ) -> WorkspaceFile:
    wf = await db.get(WorkspaceFile, file_id)
    if wf is None or (wf.deleted and not include_deleted):
        raise NotFound("file not found")
    k = kind_of(wf)
    if k is None or (kind is not None and k != kind):
        raise NotFound("not an office file of this kind")
    return wf


async def list_files(db: AsyncSession, *, kind: str | None = None, q: str = "", offset: int = 0, limit: int = 30
                     ) -> tuple[list[WorkspaceFile], bool]:
    exts = [f".{KINDS[kind]['ext']}"] if kind in KINDS else list(OFFICE_EXTS)
    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False),
                                       or_(*[func.lower(WorkspaceFile.name).like(f"%{e}") for e in exts]))
    if q:
        stmt = stmt.where(func.lower(WorkspaceFile.name).like(f"%{q.lower()}%"))
    rows = (await db.execute(stmt.order_by(WorkspaceFile.updated_at.desc(), WorkspaceFile.id.desc())
                             .offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def list_media(db: AsyncSession, *, q: str = "", offset: int = 0, limit: int = 40
                     ) -> tuple[list[WorkspaceFile], bool]:
    exts = [f".{e}" for e in IMAGE_MIME if e != "svg"]
    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False),
                                       or_(*[WorkspaceFile.path.like(f"{f}/%") for f in MEDIA_FOLDERS],
                                           WorkspaceFile.path.like("projects/%")),
                                       or_(*[func.lower(WorkspaceFile.name).like(f"%{e}") for e in exts]))
    if q:
        stmt = stmt.where(func.lower(WorkspaceFile.name).like(f"%{q.lower()}%"))
    rows = (await db.execute(stmt.order_by(WorkspaceFile.created_at.desc(), WorkspaceFile.id.desc())
                             .offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def versions(db: AsyncSession, wf: WorkspaceFile, *, offset: int = 0, limit: int = 30
                   ) -> tuple[list[FileVersion], bool]:
    rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == wf.id)
                             .order_by(FileVersion.version_no.desc()).offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


def version_info(v: FileVersion) -> dict[str, Any]:
    return {"version": v.version_no, "size": v.size, "author": v.author, "note": v.note,
            "created_at": iso(v.created_at), "sha": v.sha256, "has_content": bool(v.blob_path)}


# --------------------------------------------------------------------------- reading
def _decode(data: bytes) -> dict[str, Any]:
    obj = json.loads(data.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("office file is not a JSON object")
    return obj


async def _version_bytes(v: FileVersion) -> bytes:
    fops = _fops()
    if fops is not None:
        try:
            return await fops.read_version(v)
        except fops.FileOpError as exc:
            raise _map_fops_error(exc) from exc
    if not v.blob_path:
        raise NotFound("no stored copy of this version")
    raw = await asyncio.to_thread(_read, blob_abs(v.blob_path))
    if raw is None:
        raise NotFound("the stored version is missing")
    data = _decrypt_blob(raw)
    if _sha(data) != v.sha256:
        raise OfficeError("the stored version is damaged (checksum mismatch)", 500)
    return data


async def load(db: AsyncSession, wf: WorkspaceFile) -> dict[str, Any]:
    """Current content. If the workspace file is missing or corrupt the newest stored version is used."""
    raw = await asyncio.to_thread(_read, ws.resolve(wf.path)) if not wf.path.startswith("@") else None
    if raw is not None:
        try:
            return _decode(raw)
        except (ValueError, UnicodeDecodeError):
            logger.warning("office file %s is corrupt on disk - reading its last version", wf.path)
    rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == wf.id, FileVersion.blob_path != "")
                             .order_by(FileVersion.version_no.desc()).limit(5))).scalars().all()
    for v in rows:
        with contextlib.suppress(OfficeError, ValueError, UnicodeDecodeError):
            return _decode(await _version_bytes(v))
    raise NotFound("the file is missing from the workspace and has no stored version")


async def load_version(db: AsyncSession, wf: WorkspaceFile, version_no: int) -> dict[str, Any]:
    v = (await db.execute(select(FileVersion).where(FileVersion.file_id == wf.id,
                                                    FileVersion.version_no == version_no))).scalar_one_or_none()
    if v is None:
        raise NotFound("version not found")
    try:
        return _decode(await _version_bytes(v))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OfficeError("the stored version is not a valid office file", 422) from exc


async def read_binary(wf: WorkspaceFile) -> bytes:
    raw = await asyncio.to_thread(_read, ws.resolve(wf.path)) if not wf.path.startswith("@") else None
    if raw is None:
        raise NotFound("file missing from the workspace")
    return raw


_MEDIA_SRC = re.compile(r"^/api/office/media/([0-9]{1,12})$")


async def media_file(db: AsyncSession, file_id: int) -> WorkspaceFile:
    """A workspace image usable in documents/slides."""
    wf = await db.get(WorkspaceFile, file_id)
    if wf is None or wf.deleted:
        raise NotFound("image not found")
    ext = wf.name.rsplit(".", 1)[-1].lower() if "." in wf.name else ""
    if ext not in IMAGE_MIME:
        raise NotFound("not an image")
    return wf


async def gather_media(db: AsyncSession, srcs: Any) -> dict[str, bytes]:
    """``{src: bytes}`` for image sources (workspace media URLs and data: URLs); missing ones are skipped."""
    out: dict[str, bytes] = {}
    for src in srcs or ():
        if not isinstance(src, str):
            continue
        if src.startswith("data:image/") and "," in src:
            with contextlib.suppress(ValueError):
                out[src] = base64.b64decode(src.split(",", 1)[1], validate=False)
            continue
        m = _MEDIA_SRC.match(src)
        if m:
            with contextlib.suppress(NotFound):
                out[src] = await read_binary(await media_file(db, int(m.group(1))))
    return out


# --------------------------------------------------------------------------- writing
def _validated(kind: str, content: dict[str, Any], done: Any) -> bytes:
    if done is not True:
        raise Rejected("The content was not marked as complete (done=true) - nothing was saved.")
    if kind not in KINDS:
        raise Rejected(f"unknown kind {kind!r}")
    try:
        validate(kind, content)
    except OfficeFormatError as exc:
        raise Rejected(str(exc)) from exc
    return _encode(content)


async def create(db: AsyncSession, *, kind: str, content: dict[str, Any], author: str = "user",
                 note: str = "Created", origin: str = "upload", project_id: int | None = None, done: Any = True,
                 title: str | None = None, folder: str | None = None, user_id: int | None = None) -> WorkspaceFile:
    """Create a new office file with version 1 (all-or-nothing). ``folder`` (optional): a workspace folder that
    may hold this kind (its category folder or a sub-folder of it, a project folder...) - refused otherwise."""
    data = _validated(kind, content, done)
    spec = KINDS[kind]
    name = f"{slug_name(title or content.get('title', ''))}.{spec['ext']}"
    meta = _office_meta(kind, content)
    if folder:
        try:
            folder = ws.clean_rel(folder)
        except ws.PathRejected as exc:
            raise OfficeError(f"Invalid folder: {exc}", 400) from exc
    fops = _fops()
    if fops is not None:
        try:
            await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                                what="files in the workspace")
            base, pid = await fops.resolve_folder(db, name=ws.safe_name(name), folder=folder or None,
                                                  project_id=project_id)
            plan = fops.WritePlan(data=data, rel=f"{base}/{ws.safe_name(name)}", origin=origin, project_id=pid,
                                  meta=meta, note=note, scan_status=None if _needs_scan(data) else "clean")
            rows = await fops.commit_writes(db, [plan], done=True, author=author, note=note, scan=True,
                                            user_id=user_id)
        except fops.FileOpError as exc:
            raise _map_fops_error(exc) from exc
        wf = rows[0]
        await _index_later(fops, wf.id, user_id=user_id, force=True)
        return wf
    await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                        what="files in the workspace")
    base = spec["folder"]
    if folder:
        if not ws.location_ok(spec["folder"], f"{folder}/{name}"):
            raise OfficeError(f"A {spec['label'].lower()} cannot be stored in “{folder}” - use {spec['folder']}/ "
                              "(or a sub-folder of it) or a project folder.", 400)
        base = folder
    rel = await unique_path(db, base, slug_name(title or content.get("title", "")), spec["ext"])
    return await _fallback_new(db, rel=rel, data=data, mime=spec["mime"], category=spec["folder"], origin=origin,
                               author=author, note=note, meta=meta, project_id=project_id)


async def _fallback_new(db: AsyncSession, *, rel: str, data: bytes, mime: str, category: str, origin: str,
                        author: str, note: str, meta: dict[str, Any], project_id: int | None) -> WorkspaceFile:
    sha = _sha(data)
    target = ws.resolve(rel)
    wf = WorkspaceFile(path=rel, name=Path(rel).name, category=category, mime=mime, size=len(data), sha256=sha,
                       project_id=project_id, origin=origin, scan_status="unscanned", indexed=False, version_count=1,
                       meta=meta)
    written: list[Path] = []
    try:
        db.add(wf)
        await db.flush()
        blob, brel = await asyncio.to_thread(_write_blob, wf.id, 1, sha, data)
        written.append(blob)
        await asyncio.to_thread(_atomic_write, target, data)
        written.append(target)
        db.add(FileVersion(file_id=wf.id, version_no=1, sha256=sha, size=len(data), blob_path=brel, author=author,
                           note=note[:300]))
        await db.commit()
    except BaseException:
        await db.rollback()
        for p in written:
            await asyncio.to_thread(_unlink, p)
        raise
    await db.refresh(wf)
    return wf


async def save(db: AsyncSession, wf: WorkspaceFile, content: dict[str, Any], *, base_version: int | None,
               author: str = "user", note: str = "", done: Any = True, force: bool = False,
               user_id: int | None = None) -> dict[str, Any]:
    """Save a new version. Raises Rejected (not done / invalid), Conflict (stale base version)."""
    kind = kind_of(wf)
    if kind is None:
        raise NotFound("not an office file")
    data = _validated(kind, content, done)
    sha = _sha(data)
    file_id = wf.id
    fops = _fops()
    if fops is not None:
        try:
            async with ws.shared_lock(), fops.file_locks([file_id]):
                row = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id == file_id).with_for_update()
                                        .execution_options(populate_existing=True))).scalar_one_or_none()
                if row is None or row.deleted:
                    raise NotFound("This file no longer exists (deleted or in the recycle bin).")
                result = await _save_checked(db, fops, row, kind, content, data, sha, base_version=base_version,
                                             author=author, note=note, force=force, user_id=user_id)
        except fops.FileOpError as exc:
            raise _map_fops_error(exc) from exc
        if not result.get("unchanged"):
            await _index_later(fops, file_id, user_id=user_id, force=note not in ("autosave", ""))
        await db.refresh(wf)
        return result
    return await _fallback_save(db, wf, kind, content, data, sha, base_version=base_version, author=author,
                                note=note, force=force)


def _is_autosave(note: str, author: str, force: bool = False) -> bool:
    """An editor autosave (a forced "keep mine" save after a conflict is a deliberate version, never one)."""
    return note == AUTOSAVE_NOTE and author == "user" and not force


async def _autosave_predecessor(db: AsyncSession, file_id: int, current: int, meta: dict[str, Any] | None, *,
                                auto: bool) -> FileVersion | None:
    """The newest version when this autosave may replace it (same burst of autosaves), else None."""
    if not auto:
        return None
    chain = (meta or {}).get(_CHAIN_KEY) or {}
    try:
        if int(chain.get("v") or 0) != int(current) or time.time() - float(chain.get("since") or 0) \
                >= AUTOSAVE_COALESCE_S:
            return None
    except (TypeError, ValueError):
        return None
    prev = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id,
                                                       FileVersion.version_no == current))).scalar_one_or_none()
    if prev is None or prev.note != AUTOSAVE_NOTE or prev.author != "user":
        return None
    return prev


def _chain_meta(meta: dict[str, Any], *, auto: bool, version: int, coalesced: bool) -> dict[str, Any]:
    out = dict(meta)
    if auto:
        since = float((out.get(_CHAIN_KEY) or {}).get("since") or 0) if coalesced else time.time()
        out[_CHAIN_KEY] = {"v": int(version), "since": since}
    else:
        out.pop(_CHAIN_KEY, None)
    return out


async def _save_checked(db: AsyncSession, fops: ModuleType, row: WorkspaceFile, kind: str, content: dict[str, Any],
                        data: bytes, sha: str, *, base_version: int | None, author: str, note: str, force: bool,
                        user_id: int | None) -> dict[str, Any]:
    current = int(row.version_count or 0)
    if not force and base_version is not None and int(base_version) != current:
        await db.rollback()
        raise Conflict("This file was changed on another device (or by the AI) since you opened it.",
                       version=current)
    old_title = ((row.meta or {}).get("office") or {}).get("title")
    new_title = content.get("title", "")
    if sha == row.sha256 and new_title == old_title:
        await db.commit()
        return {"version": current, "unchanged": True, "sha": sha, "size": row.size, "path": row.path,
                "saved_at": iso(row.updated_at)}
    auto = _is_autosave(note, author, force)
    superseded = await _autosave_predecessor(db, row.id, current, row.meta, auto=auto)
    plan = fops.WritePlan(data=data, file=row, note=note or "saved",
                          scan_status=None if _needs_scan(data) else "clean")
    rows = await fops.commit_writes(db, [plan], done=True, author=author, note=note or "saved", scan=True,
                                    user_id=user_id)
    row = rows[0]
    dropped_blob: str | None = None
    if superseded is not None and int(superseded.version_no) != int(row.version_count):
        dropped_blob = superseded.blob_path or None
        await db.delete(superseded)  # this burst's previous autosave: the new version replaces it
    row.meta = _chain_meta({**(row.meta or {}), **_office_meta(kind, content)}, auto=auto,
                           version=int(row.version_count), coalesced=superseded is not None)
    await db.commit()
    if dropped_blob:
        await asyncio.to_thread(_unlink, blob_abs(dropped_blob))
    renamed = False
    if new_title != old_title and slug_name(new_title) != slug_name(old_title or ""):
        new_name = ws.safe_name(f"{slug_name(new_title)}.{KINDS[kind]['ext']}")
        try:
            row = await fops.rename_file(db, row, new_name, user_id=user_id)
            renamed = True
        except fops.FileOpError as exc:  # the content is saved; only the file name stays as it was
            logger.info("office rename skipped: %s", exc)
    return {"version": int(row.version_count), "unchanged": False, "sha": sha, "size": len(data), "path": row.path,
            "renamed": renamed, "saved_at": iso(row.updated_at)}


async def _fallback_save(db: AsyncSession, wf: WorkspaceFile, kind: str, content: dict[str, Any], data: bytes,
                         sha: str, *, base_version: int | None, author: str, note: str, force: bool) -> dict[str, Any]:
    from sqlalchemy import update

    current = int(wf.version_count or 0)
    file_id = wf.id
    if not force and base_version is not None and int(base_version) != current:
        raise Conflict("This file was changed on another device (or by the AI) since you opened it.",
                       version=current)
    old_title = ((wf.meta or {}).get("office") or {}).get("title")
    new_title = content.get("title", "")
    if sha == wf.sha256 and new_title == old_title:
        return {"version": current, "unchanged": True, "sha": sha, "size": wf.size, "path": wf.path,
                "saved_at": iso(wf.updated_at)}
    new_no = current + 1
    old_rel = wf.path
    old_path = ws.resolve(old_rel)
    new_rel = old_rel
    if new_title != old_title and slug_name(new_title) != slug_name(old_title or ""):
        folder = old_rel.rsplit("/", 1)[0] if "/" in old_rel else KINDS[kind]["folder"]
        new_rel = await unique_path(db, folder, slug_name(new_title), KINDS[kind]["ext"], exclude_id=file_id)
    new_path = ws.resolve(new_rel)
    old_bytes = await asyncio.to_thread(_read, old_path)
    auto = _is_autosave(note, author, force)
    superseded = await _autosave_predecessor(db, file_id, current, wf.meta, auto=auto)
    superseded_id = superseded.id if superseded is not None else None
    meta = _chain_meta({**(wf.meta or {}), **_office_meta(kind, content)}, auto=auto, version=new_no,
                       coalesced=superseded is not None)
    res = await db.execute(
        update(WorkspaceFile).where(WorkspaceFile.id == file_id, WorkspaceFile.version_count == current)
        .values(version_count=new_no, size=len(data), sha256=sha, indexed=False, path=new_rel,
                name=Path(new_rel).name, meta=meta, updated_at=func.now())
        .execution_options(synchronize_session=False))
    if (res.rowcount or 0) != 1:
        await db.rollback()
        now = (await db.execute(select(WorkspaceFile.version_count).where(WorkspaceFile.id == file_id))).scalar()
        await db.commit()
        raise Conflict("This file was saved by another device a moment ago.", version=int(now or 0))
    blob: Path | None = None
    replaced = False
    try:
        blob, brel = await asyncio.to_thread(_write_blob, file_id, new_no, sha, data)
        await asyncio.to_thread(_atomic_write, new_path, data)
        replaced = True
        db.add(FileVersion(file_id=file_id, version_no=new_no, sha256=sha, size=len(data), blob_path=brel,
                           author=author, note=(note or "saved")[:300]))
        await db.commit()
    except BaseException:
        await db.rollback()
        if replaced:
            if new_path != old_path:
                await asyncio.to_thread(_unlink, new_path)
            elif old_bytes is not None:
                await asyncio.to_thread(_atomic_write, old_path, old_bytes)
        if blob is not None:
            await asyncio.to_thread(_unlink, blob)
        raise
    if new_path != old_path:
        await asyncio.to_thread(_unlink, old_path)
    if superseded_id is not None:  # this burst's previous autosave: the new version replaces it
        try:
            old = await db.get(FileVersion, superseded_id)
            if old is not None and old.version_no != new_no:
                blob_rel = old.blob_path
                await db.delete(old)
                await db.commit()
                if blob_rel:
                    await asyncio.to_thread(_unlink, blob_abs(blob_rel))
        except Exception:  # the new version is saved; only the clean-up was skipped
            await db.rollback()
            logger.debug("autosave coalescing skipped", exc_info=True)
    await db.refresh(wf)
    await _fallback_prune(db, wf)
    return {"version": new_no, "unchanged": False, "sha": sha, "size": len(data), "path": new_rel,
            "renamed": new_rel != old_rel, "saved_at": iso(wf.updated_at)}


async def _fallback_prune(db: AsyncSession, wf: WorkspaceFile) -> None:
    cap = LIMITS["versions_per_file"]
    try:
        rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == wf.id)
                                 .order_by(FileVersion.version_no.desc()))).scalars().all()
        old = rows[cap:]
        paths = [blob_abs(v.blob_path) for v in old if v.blob_path]
        for v in old:
            await db.delete(v)
        await db.commit()
        for p in paths:
            await asyncio.to_thread(_unlink, p)
    except Exception:
        await db.rollback()
        logger.debug("version pruning failed", exc_info=True)


async def rename(db: AsyncSession, wf: WorkspaceFile, title: str, *, author: str = "user",
                 user_id: int | None = None) -> dict[str, Any]:
    content = await load(db, wf)
    content["title"] = title.strip()[:200] or content.get("title") or "Untitled"
    return await save(db, wf, content, base_version=None, author=author, note="renamed", force=True, user_id=user_id)


async def trash(db: AsyncSession, wf: WorkspaceFile, *, user_id: int | None = None) -> dict[str, Any]:
    """Move the file to the recycle bin (restorable from the Files page)."""
    fops = _fops()
    if fops is not None:
        try:
            await fops.trash_file(db, wf, user_id=user_id)
        except fops.FileOpError as exc:
            raise _map_fops_error(exc) from exc
        return {"ok": True}
    src = ws.resolve(wf.path)
    dest = ws.trash_root() / f"{wf.id}-{uuid.uuid4().hex[:8]}" / wf.name
    moved = False
    if src.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(os.replace, src, dest)
        moved = True
    try:
        wf.meta = {**(wf.meta or {}), "original_path": wf.path}
        wf.deleted = True
        wf.deleted_at = datetime.now(UTC)
        wf.trash_path = dest.relative_to(ws.trash_root()).as_posix() if moved else None
        await db.commit()
    except BaseException:
        await db.rollback()
        if moved:
            await asyncio.to_thread(os.replace, dest, src)
        raise
    return {"ok": True}


async def store_binary(db: AsyncSession, *, folder: str, name: str, data: bytes, mime: str, origin: str,
                       author: str = "user", note: str = "Created", meta: dict[str, Any] | None = None,
                       dedupe: bool = True, project_id: int | None = None, scan_status: str | None = None,
                       user_id: int | None = None) -> WorkspaceFile:
    """Store a binary file (image, background, export) as a new workspace file with version 1.
    ``scan_status`` = result of a scan the caller already did (None: scanned here)."""
    sha = _sha(data)
    if dedupe:
        same = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.sha256 == sha,
                                                             WorkspaceFile.deleted.is_(False),
                                                             WorkspaceFile.path.like(f"{folder}/%"))
                                 .limit(1))).scalar_one_or_none()
        if same is not None and ws.resolve(same.path).is_file():
            return same
    stem, _, ext = name.rpartition(".")
    if not stem:
        stem, ext = name, "bin"
    clean_ext = re.sub(r"[^a-z0-9]", "", ext.lower())[:8] or "bin"
    fops = _fops()
    if fops is not None:
        try:
            await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                                what="files in the workspace")
            safe = ws.safe_name(f"{slug_name(stem, 'file')}.{clean_ext}")
            base, pid = await fops.resolve_folder(db, name=safe, folder=folder if project_id is None else None,
                                                  project_id=project_id)
            plan = fops.WritePlan(data=data, rel=f"{base}/{safe}", origin=origin, project_id=pid,
                                  meta=dict(meta or {}), note=note, scan_status=scan_status)
            rows = await fops.commit_writes(db, [plan], done=True, author=author, note=note, scan=True,
                                            user_id=user_id)
        except fops.FileOpError as exc:
            raise _map_fops_error(exc) from exc
        await _index_later(fops, rows[0].id, user_id=user_id, force=True)
        return rows[0]
    await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                        what="files in the workspace")
    rel = await unique_path(db, folder, slug_name(stem, "file"), clean_ext)
    return await _fallback_new(db, rel=rel, data=data, mime=mime[:120], category=ws.category_for(rel),
                               origin=origin, author=author, note=note, meta=dict(meta or {}), project_id=project_id)


async def purge_created(db: AsyncSession, file_ids: list[int]) -> None:
    """Undo files created during a failed all-or-nothing operation (e.g. FLUX pictures of a refused AI spec):
    they go to the recycle bin."""
    for fid in file_ids:
        wf = await db.get(WorkspaceFile, fid)
        if wf is not None and not wf.deleted:
            with contextlib.suppress(OfficeError):
                await trash(db, wf)


# --------------------------------------------------------------------------- realtime
async def announce(user_id: int | None, action: str, wf: WorkspaceFile, *, client: str | None = None,
                   author: str = "user") -> None:
    """Tell every device (office hub + editors, and the Files page) that a file changed."""
    from app.services.realtime import sync

    info = file_info(wf)
    data = {"id": wf.id, "kind": info.get("kind"), "title": info.get("title"), "version": wf.version_count,
            "client": client, "author": author, "updated_at": info.get("updated_at"), "url": info.get("url")}
    await sync(user_id, "office", action, wf.id, data)
    if action != "delete":  # trash_file announces deletes on the "file" entity itself
        await sync(user_id, "file", action, wf.id, {"id": wf.id, "path": wf.path, "name": wf.name})
