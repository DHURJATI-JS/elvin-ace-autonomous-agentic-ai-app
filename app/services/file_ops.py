"""File manager service: safe uploads, all-or-nothing writes with version history, organising, the recycle bin,
quarantine, AI access grants and the actions of the /integrity dialog.

Pipeline of every new content (uploads, AI writes, edits, restores)
1. **Failsafe**: a producer's write is accepted only when it reported ``done: true`` (``done is True``, not merely
   truthy) - otherwise nothing is written and no version is saved (:class:`WriteRefused`).
2. **Type policy** (:func:`inspect_content`): programs, installers, shortcuts, disk images and macro files are
   refused by extension *and* by content (PE/ELF/Mach-O headers); the magic bytes must match the extension;
   text types must contain text; zip containers (docx/xlsx/pptx/odt/zip...) are checked for zip bombs and macros.
3. **ClamAV** scans the content *before anything is written*. Fail closed: scanner down -> refused
   (unless CLAMAV_FAIL_OPEN). Infected -> refused + a quarantine record + an urgent notification.
4. **Atomic, journaled write** (app/services/workspace.py): temp file + fsync, write-ahead journal, swap-in, the
   database commit is the commit point; several files are written all-or-nothing.
5. **Version**: a FileVersion row per save (encrypted blob under data/versions/<file_id>/, at most
   LIMITS["versions_per_file"], oldest pruned; files above FILES_VERSION_BLOB_MAX_MB keep metadata only).
6. Re-indexed for semantic search in the background (app/services/file_index.py).

Other modules that produce files should call :func:`create_file` / :func:`save_file` (or :func:`register_existing`
for a file they wrote into the workspace themselves): every workspace file needs a WorkspaceFile row, otherwise the
startup integrity check reports it as unknown.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import contextvars
import difflib
import hashlib
import io
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
import weakref
import zipfile
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import INTEGRITY
from app.core.config import env, get_settings
from app.core.crypto import CryptoError, decrypt_bytes, encrypt_bytes
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.chat import Chat, Message, Project
from app.models.files import FileChunk, FileVersion, WorkspaceFile
from app.models.media import MediaItem
from app.services import workspace as ws
from app.services.approvals import approval_executor, continue_key
from app.services.clamav import ClamAVError, ClamAVSizeLimitExceeded, ClamAVUnavailable, get_clamav
from app.services.realtime import sync
from app.services.startup import on_startup
from app.services.startup import spawn as spawn_task

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------------------- limits (module constants)
#: Version snapshots are kept for files up to this size (bigger files keep version metadata only).
VERSION_BLOB_MAX_BYTES = int(env("FILES_VERSION_BLOB_MAX_MB", 50, float) * 1024 * 1024)
#: Infected/unknown files up to this size are kept as an encrypted copy in quarantine (bigger ones are moved).
QUARANTINE_ENCRYPT_MAX_BYTES = 256 * 1024 * 1024
#: Text files up to this size can be edited in the Files page.
TEXT_EDIT_MAX_BYTES = 2 * 1024 * 1024
#: Parallel virus scans per upload request (clamd MaxThreads defaults to 10).
SCAN_CONCURRENCY = 4
#: File ids per background indexing job.
INDEX_BATCH = 100
#: Files granted to one chat (oldest grants are dropped first).
MAX_GRANTS_PER_CHAT = 500
#: Zip containers (zip/docx/xlsx/pptx/odt...): refused above these limits (zip-bomb protection).
ZIP_MAX_ENTRIES = 20_000
ZIP_MAX_TOTAL_BYTES = 2 * 1024 ** 3
ZIP_MAX_RATIO = 200
HEAD_BYTES = 8192
BLOB_PURPOSE = "file-version"
QUARANTINE_PURPOSE = "quarantine"
#: Recycle-bin items older than LIMITS["recycle_days"] are purged automatically (FILES_RECYCLE_AUTOPURGE=false: never).
RECYCLE_AUTOPURGE = bool(env("FILES_RECYCLE_AUTOPURGE", True, bool))
BATCH_RE = re.compile(r"[A-Za-z0-9_-]{6,40}")

TEXT_EXTS = frozenset({
    "txt", "log", "ini", "cfg", "md", "csv", "tsv", "json", "xml", "html", "htm", "css", "js", "mjs", "cjs", "ts",
    "tsx", "jsx", "py", "yaml", "yml", "toml", "sh", "ps1", "bat", "sql", "java", "c", "cpp", "h", "hpp", "cs",
    "go", "rs", "rb", "php", "kt", "swift", "ipynb", "svg", "edoc", "esheet", "eslides", "conf", "properties",
    "gitignore", "gitattributes", "dockerignore", "editorconfig", "gradle", "lua", "r", "pl", "scss", "less", "vue",
    "svelte", "tex", "srt", "vtt", "env", "lock", "rst", "dart", "scala", "m", "vb", "asm", "graphql", "proto",
})
#: Programs, installers, shortcuts, script hosts, disk images and macro-enabled Office files.
EXEC_EXTS = frozenset({
    "exe", "dll", "com", "scr", "pif", "cpl", "msi", "msp", "mst", "msix", "msixbundle", "appx", "appxbundle", "sys",
    "drv", "ocx", "efi", "lnk", "url", "scf", "reg", "hta", "vbs", "vbe", "jse", "wsf", "wsh", "wsc", "msc",
    "gadget", "application", "appref-ms", "jar", "apk", "aab", "xap", "ipa", "dmg", "pkg", "deb", "rpm", "run",
    "so", "dylib", "ko", "iso", "img", "vhd", "vhdx", "docm", "dotm", "xlsm", "xltm", "xlam", "xll", "pptm", "potm",
    "ppam", "ppsm", "sldm", "iqy", "slk", "chm", "settingcontent-ms", "library-ms", "inf",
})
ZIP_CONTAINERS = frozenset({"zip", "docx", "xlsx", "pptx", "odt", "ods", "odp"})
OOXML = frozenset({"docx", "xlsx", "pptx"})
ODF = frozenset({"odt", "ods", "odp"})
MIME_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "bmp": "image/bmp", "svg": "image/svg+xml", "tif": "image/tiff", "tiff": "image/tiff", "heic": "image/heic",
    "ico": "image/x-icon", "pdf": "application/pdf", "txt": "text/plain", "log": "text/plain", "md": "text/markdown",
    "csv": "text/csv", "tsv": "text/tab-separated-values", "json": "application/json", "xml": "application/xml",
    "html": "text/html", "htm": "text/html", "css": "text/css", "js": "text/javascript", "py": "text/x-python",
    "yaml": "application/yaml", "yml": "application/yaml", "toml": "application/toml", "ipynb": "application/json",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "doc": "application/msword", "xls": "application/vnd.ms-excel", "ppt": "application/vnd.ms-powerpoint",
    "odt": "application/vnd.oasis.opendocument.text", "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation", "rtf": "application/rtf",
    "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg",
    "m4a": "audio/mp4", "aac": "audio/aac", "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm",
    "mkv": "video/x-matroska", "mov": "video/quicktime", "avi": "video/x-msvideo",
    "zip": "application/zip", "7z": "application/x-7z-compressed", "rar": "application/vnd.rar",
    "gz": "application/gzip", "tar": "application/x-tar",
}
_ISO_BMFF = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"}


# ------------------------------------------------------------------------------------------------ errors
class FileOpError(Exception):
    """A refusal or failure whose message is safe to show to the user; ``status`` = HTTP status for the API."""

    status = 400

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        if status is not None:
            self.status = status


class WriteRefused(FileOpError):
    status = 409


class ContentRefused(FileOpError):
    status = 415


class ScanUnavailable(FileOpError):
    status = 503


class Infected(FileOpError):
    status = 422

    def __init__(self, signature: str) -> None:
        super().__init__(f"Malware detected ({signature}).")
        self.signature = signature


class NotGranted(FileOpError):
    status = 403


class NotFound(FileOpError):
    status = 404


class Blocked(FileOpError):
    status = 423


def ensure_unblocked() -> None:
    if INTEGRITY.get("blocked"):
        raise Blocked("Workspace files need your attention first - open the file check (/integrity).")


def max_file_bytes() -> int:
    mb = min(float(LIMITS["file_mb"]), float(get_settings().MAX_UPLOAD_SIZE_MB))
    return int(mb * 1024 * 1024)


# ------------------------------------------------------------------------------------------------ type policy
def mime_for(name: str) -> str:
    ext = ws.ext_of(name)
    return MIME_TYPES.get(ext) or mimetypes.guess_type(f"x.{ext}")[0] or "application/octet-stream"


def looks_like_text(head: bytes, *, final: bool = True) -> bool:
    """UTF-8 (or UTF-16 with a BOM, or clean 8-bit legacy) text without binary bytes."""
    if not head:
        return True
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return True
    if head.startswith(codecs.BOM_UTF8):
        head = head[3:]
    if b"\x00" in head:
        return False
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=final)
        return True
    except UnicodeDecodeError:
        pass
    controls = sum(1 for b in head if b < 32 and b not in (9, 10, 12, 13, 27))
    return controls == 0


def _zip_magic(head: bytes) -> bool:
    return head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


MAGIC: dict[str, Callable[[bytes], bool]] = {
    "png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "gif": lambda h: h[:6] in (b"GIF87a", b"GIF89a"),
    "webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
    "bmp": lambda h: h[:2] == b"BM",
    "tif": lambda h: h[:4] in (b"II*\x00", b"MM\x00*"),
    "tiff": lambda h: h[:4] in (b"II*\x00", b"MM\x00*"),
    "ico": lambda h: h[:4] == b"\x00\x00\x01\x00",
    "heic": lambda h: h[4:8] == b"ftyp" and h[8:12] in _HEIF_BRANDS,
    "svg": lambda h: looks_like_text(h, final=False) and (b"<svg" in h.lower() or h.lstrip().startswith(b"<?xml")),
    "pdf": lambda h: b"%PDF-" in h[:1024],
    "zip": _zip_magic, "docx": _zip_magic, "xlsx": _zip_magic, "pptx": _zip_magic,
    "odt": _zip_magic, "ods": _zip_magic, "odp": _zip_magic,
    "doc": lambda h: h.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    "xls": lambda h: h.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    "ppt": lambda h: h.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    "rtf": lambda h: h.lstrip()[:5] == b"{\\rtf",
    "7z": lambda h: h.startswith(b"7z\xbc\xaf\x27\x1c"),
    "rar": lambda h: h.startswith(b"Rar!\x1a\x07"),
    "gz": lambda h: h.startswith(b"\x1f\x8b"),
    "tar": lambda h: len(h) > 262 and h[257:262] == b"ustar",
    "mp3": lambda h: h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0),
    "wav": lambda h: h[:4] in (b"RIFF", b"RF64") and h[8:12] == b"WAVE",
    "flac": lambda h: h[:4] == b"fLaC" or h[:3] == b"ID3",
    "ogg": lambda h: h[:4] == b"OggS",
    "opus": lambda h: h[:4] == b"OggS",
    "m4a": lambda h: h[4:8] in _ISO_BMFF,
    "aac": lambda h: h[:3] == b"ID3" or h[:4] == b"ADIF" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xF6) == 0xF0),
    "mp4": lambda h: h[4:8] in _ISO_BMFF,
    "m4v": lambda h: h[4:8] in _ISO_BMFF,
    "mov": lambda h: h[4:8] in _ISO_BMFF,
    "webm": lambda h: h[:4] == b"\x1a\x45\xdf\xa3",
    "mkv": lambda h: h[:4] == b"\x1a\x45\xdf\xa3",
    "avi": lambda h: h[:4] == b"RIFF" and h[8:12] == b"AVI ",
}


def executable_magic(head: bytes) -> bool:
    """Windows PE, ELF, Mach-O, Java class / fat binaries, Android dex."""
    if head[:2] == b"MZ":
        if len(head) >= 0x40:
            offset = int.from_bytes(head[0x3C:0x40], "little")
            if 0 < offset <= len(head) - 4 and head[offset:offset + 4] == b"PE\x00\x00":
                return True
        return not looks_like_text(head)
    return head[:4] in (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                        b"\xca\xfe\xba\xbe", b"dex\n")


def zip_problem(fileobj: BinaryIO, ext: str) -> str | None:
    """Zip-bomb / macro / validity check of a zip container. Reads only the central directory; never extracts."""
    try:
        fileobj.seek(0)
        with zipfile.ZipFile(fileobj) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, EOFError, NotImplementedError):
        return f"The .{ext} file is damaged or not a valid archive."
    finally:
        with contextlib.suppress(OSError, ValueError):
            fileobj.seek(0)
    if len(infos) > ZIP_MAX_ENTRIES:
        return f"The archive has more than {ZIP_MAX_ENTRIES} entries (zip-bomb protection)."
    total = sum(i.file_size for i in infos)
    packed = sum(i.compress_size for i in infos) or 1
    if total > ZIP_MAX_TOTAL_BYTES or (total > 50 * 1024 * 1024 and total / packed > ZIP_MAX_RATIO):
        return "The archive expands to an extreme size (zip-bomb protection)."
    names = {i.filename for i in infos}
    lower = [n.lower() for n in names]
    if ext in OOXML:
        if "[Content_Types].xml" not in names:
            return f"This is not a valid .{ext} file."
        if any(n.endswith("vbaproject.bin") for n in lower):
            return "The document contains macros (a common malware carrier) - not allowed."
    if ext in ODF:
        if "mimetype" not in names:
            return f"This is not a valid .{ext} file."
        if any(n.startswith(("basic/", "scripts/")) for n in lower):
            return "The document contains macros (a common malware carrier) - not allowed."
    return None


def inspect_content(name: str, head: bytes, size: int, fileobj: BinaryIO | None = None) -> str | None:
    """Type policy for a file called ``name``: a refusal reason, or None when the content may be stored."""
    ext = ws.ext_of(name)
    if ext in EXEC_EXTS:
        return f"Programs, installers, shortcuts, disk images and macro files are not allowed (.{ext})."
    if executable_magic(head):
        return "The file contains a program (executable code) - not allowed."
    if size == 0:
        return None if (ext in TEXT_EXTS or ext not in MAGIC) else "The file is empty."
    check = MAGIC.get(ext)
    if check is not None and not check(head):
        return f"The content does not match the .{ext} extension."
    if ext in TEXT_EXTS and not looks_like_text(head, final=size <= len(head)):
        return f"This .{ext} file does not contain text."
    if ext in ZIP_CONTAINERS and fileobj is not None:
        return zip_problem(fileobj, ext)
    return None


# ------------------------------------------------------------------------------------------------ virus scan
async def _iter_file(src: BinaryIO, chunk: int = 256 * 1024) -> AsyncIterator[bytes]:
    await asyncio.to_thread(src.seek, 0)
    while True:
        block = await asyncio.to_thread(src.read, chunk)
        if not block:
            break
        yield block


async def _iter_path(path: Path, chunk: int = 256 * 1024) -> AsyncIterator[bytes]:
    fh = await asyncio.to_thread(open, path, "rb")
    try:
        while True:
            block = await asyncio.to_thread(fh.read, chunk)
            if not block:
                break
            yield block
    finally:
        await asyncio.to_thread(fh.close)


async def scan_source(*, data: bytes | None = None, src: BinaryIO | None = None, path: Path | None = None) -> str:
    """Virus-scan new content BEFORE it is written. Returns "clean", or "unscanned" when scanning is switched off
    (CLAMAV_ENABLED=false) or the scanner is down with CLAMAV_FAIL_OPEN=true.

    Raises :class:`Infected`, :class:`ScanUnavailable` (fail closed) or :class:`ContentRefused` (cannot scan)."""
    settings = get_settings()
    if not settings.CLAMAV_ENABLED:
        return "unscanned"
    client = get_clamav()
    try:
        if data is not None:
            result = await client.scan_bytes(data)
        elif src is not None:
            result = await client.scan_stream(_iter_file(src))
        elif path is not None:
            result = await client.scan_stream(_iter_path(path))
        else:
            raise ValueError("nothing to scan")
    except ClamAVUnavailable as exc:
        if settings.CLAMAV_FAIL_OPEN:
            logger.warning("virus scanner unavailable, accepting unscanned content (CLAMAV_FAIL_OPEN): %s", exc)
            return "unscanned"
        raise ScanUnavailable("The virus scanner (ClamAV) is unavailable, so nothing was saved. Try again later.") \
            from exc
    except ClamAVSizeLimitExceeded as exc:
        raise ContentRefused("The file is too large to be virus-scanned.", 413) from exc
    except ClamAVError as exc:
        raise ContentRefused("The file could not be virus-scanned.") from exc
    finally:
        if src is not None:
            with contextlib.suppress(OSError, ValueError):
                await asyncio.to_thread(src.seek, 0)
    if result.infected:
        raise Infected(result.signature or "unknown signature")
    return "clean"


# ------------------------------------------------------------------------------------------------ locks
_FILE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, weakref.WeakValueDictionary[int, asyncio.Lock]] = (
    weakref.WeakKeyDictionary())
_HELD_FILES: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar("elvin_file_locks", default=frozenset())


def _file_lock(file_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _FILE_LOCKS.get(loop)
    if locks is None:
        locks = _FILE_LOCKS[loop] = weakref.WeakValueDictionary()
    lock = locks.get(file_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[file_id] = lock
    return lock


@contextlib.asynccontextmanager
async def file_locks(ids: Iterable[int]) -> AsyncIterator[None]:
    """Serialise changes of the same files (re-entrant; always acquired in id order, so no deadlocks)."""
    held = _HELD_FILES.get()
    wanted = sorted({int(i) for i in ids if i is not None} - held)
    locks = [_file_lock(i) for i in wanted]
    acquired: list[asyncio.Lock] = []
    token = _HELD_FILES.set(held | frozenset(wanted))
    try:
        for lock in locks:
            await lock.acquire()
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()
        _HELD_FILES.reset(token)


async def end_read_transaction(db: AsyncSession) -> None:
    """Before waiting on ClamAV/parsers: end a read-only transaction so no connection (or SQLite lock) is held.
    A caller's own pending changes are never committed early."""
    if db.in_transaction() and not (db.new or db.dirty or db.deleted):
        await db.commit()


async def _undo(db: AsyncSession, journal: ws.Journal, *, committed: bool = False) -> None:
    """Failure path of a journaled change: roll the database back, then the files (or finish them when the
    database already describes them). If the files cannot be repaired now, the journal is kept for the next
    integrity check instead of being lost."""
    with contextlib.suppress(Exception):
        await db.rollback()
    try:
        await asyncio.to_thread(journal.recover, committed)
    except Exception:  # any OS error: keep the journal, the next check retries
        logger.exception("could not undo file change %s now - kept for the next integrity check", journal.txn)
        journal.release()
        return
    journal.discard()


async def _locked_row(db: AsyncSession, file_id: int) -> WorkspaceFile | None:
    """The current row, locked for this transaction (SELECT ... FOR UPDATE on PostgreSQL)."""
    stmt = (select(WorkspaceFile).where(WorkspaceFile.id == file_id).with_for_update()
            .execution_options(populate_existing=True))
    return (await db.execute(stmt)).scalar_one_or_none()


# ------------------------------------------------------------------------------------------------ small helpers
def _now() -> datetime:
    return datetime.now(UTC)


def _measure(src: BinaryIO) -> tuple[int, str, bytes]:
    src.seek(0)
    digest = hashlib.sha256()
    size = 0
    head = b""
    while chunk := src.read(1024 * 1024):
        if len(head) < HEAD_BYTES:
            head += chunk[: HEAD_BYTES - len(head)]
        digest.update(chunk)
        size += len(chunk)
    src.seek(0)
    return size, digest.hexdigest(), head


def _measure_path(path: Path) -> tuple[int, str, bytes]:
    with open(path, "rb") as fh:
        return _measure(fh)


def _read_all(src: BinaryIO) -> bytes:
    src.seek(0)
    data = src.read()
    src.seek(0)
    return data


def _write_new(path: Path, data: bytes | None, src: BinaryIO | None) -> None:
    """Write content to a new temp file and fsync it (never overwrites: 'x' mode)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as out:
        if data is not None:
            out.write(data)
        elif src is not None:
            src.seek(0)
            shutil.copyfileobj(src, out, 1024 * 1024)
            src.seek(0)
        out.flush()
        os.fsync(out.fileno())


def _write_blob(path: Path, data: bytes, purpose: str = BLOB_PURPOSE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as fh:
        fh.write(encrypt_bytes(data, purpose))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _move_noreplace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        ws.rename_noreplace(src, dst)
    except OSError as exc:
        if isinstance(exc, FileExistsError) or getattr(exc, "errno", None) not in (18,):  # 18 = EXDEV
            raise
        if dst.exists():
            raise FileExistsError(str(dst)) from exc
        shutil.move(str(src), str(dst))


def _drop_thumbs(file_id: int) -> None:
    folder = ws.thumbs_root()
    if folder.exists():
        for path in folder.glob(f"{file_id}-*"):
            with contextlib.suppress(OSError):
                path.unlink()


def _unlink_quiet(path: Path | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


def _blob_abs(blob_path: str) -> Path | None:
    if not blob_path:
        return None
    try:
        return ws.data_abs(blob_path)
    except ws.PathRejected:
        return None


async def _path_taken(db: AsyncSession, rel: str, exclude_id: int | None = None) -> bool:
    stmt = select(WorkspaceFile.id).where(func.lower(WorkspaceFile.path) == rel.lower())
    if exclude_id is not None:
        stmt = stmt.where(WorkspaceFile.id != exclude_id)
    return (await db.execute(stmt.limit(1))).scalar() is not None


def split_name(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return name, ""
    return stem, ext


async def unique_target(db: AsyncSession, rel: str, *, taken: set[str] | None = None, exclude_id: int | None = None,
                        own_path: str | None = None) -> str:
    """``rel`` or the first free "name (2).ext" variant (case-insensitive, checks database and disk)."""
    rel = ws.clean_rel(rel)
    folder, _, name = rel.rpartition("/")
    stem, ext = split_name(name)
    for n in range(1, 10_000):
        candidate_name = name if n == 1 else (f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})")
        candidate = f"{folder}/{candidate_name}" if folder else candidate_name
        low = candidate.lower()
        if taken is not None and low in taken:
            continue
        if await _path_taken(db, candidate, exclude_id):
            continue
        same_file = own_path is not None and own_path.lower() == low
        if not same_file and ws.resolve(candidate).exists():
            continue
        if taken is not None:
            taken.add(low)
        return candidate
    raise FileOpError("Could not find a free file name.", 409)


async def _project_for_rel(db: AsyncSession, rel: str) -> Project | None:
    parts = rel.split("/")
    if len(parts) >= 2 and parts[0] == "projects":
        return (await db.execute(select(Project).where(Project.slug == parts[1]))).scalar_one_or_none()
    return None


async def _active_count(db: AsyncSession) -> int:
    return int((await db.execute(select(func.count()).select_from(WorkspaceFile)
                                 .where(WorkspaceFile.deleted.is_(False)))).scalar_one())


# ------------------------------------------------------------------------------------------------ serialisation
def preview_kind(name: str, category: str) -> str:
    ext = ws.ext_of(name)
    if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "svg"):
        return "image"
    if category == "music":
        return "audio"
    if category == "videos":
        return "video"
    if ext == "pdf":
        return "pdf"
    if ext in ("docx", "odt", "rtf", "doc", "edoc"):
        return "doc"
    if ext in ("xlsx", "xls", "ods", "esheet"):
        return "sheet"
    if ext in ("pptx", "ppt", "odp", "eslides"):
        return "slides"
    if ext in TEXT_EXTS or category in ("text", "code"):
        return "text"
    if category == "archives":
        return "archive"
    return "other"


def _iso(value: datetime | None) -> str | None:
    """ISO time with its zone; naive values (SQLite) are UTC, as the database stored them."""
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def file_dict(f: WorkspaceFile) -> dict[str, Any]:
    meta = f.meta or {}
    sha = f.sha256 or ""
    data = {
        "id": f.id, "name": f.name, "path": f.path, "folder": f.path.rpartition("/")[0], "category": f.category,
        "mime": f.mime, "size": f.size, "sha256": sha, "project_id": f.project_id, "origin": f.origin,
        "scan_status": f.scan_status, "indexed": f.indexed, "deleted": f.deleted, "deleted_at": _iso(f.deleted_at),
        "version_count": f.version_count, "created_at": _iso(f.created_at), "updated_at": _iso(f.updated_at),
        "kind": preview_kind(f.name, f.category), "rel_path": meta.get("rel_path"), "batch": meta.get("batch"),
    }
    if f.scan_status == "quarantined":
        data.update({"signature": meta.get("signature"), "source": meta.get("source"), "reason": meta.get("reason"),
                     "kept_copy": bool(f.trash_path)})
        return data
    if f.deleted:
        data.update({"original_path": meta.get("original_path"), "lost": bool(meta.get("lost"))})
    else:
        data.update({"thumb": f"/api/files/{f.id}/thumb?v={sha[:12]}", "preview": f"/files/{f.id}/preview",
                     "download": f"/files/{f.id}/download"})
    return data


def version_dict(v: FileVersion, current_sha: str | None = None) -> dict[str, Any]:
    return {"id": v.id, "file_id": v.file_id, "version_no": v.version_no, "sha256": v.sha256, "size": v.size,
            "author": v.author, "note": v.note, "created_at": _iso(v.created_at), "has_content": bool(v.blob_path),
            "current": current_sha is not None and v.sha256 == current_sha}


# ------------------------------------------------------------------------------------------------ all-or-nothing writes
@dataclass
class WritePlan:
    """One file of an all-or-nothing write: new content for an existing ``file`` or a new file at ``rel``
    (a free "name (2).ext" variant is chosen when the name is taken)."""

    data: bytes | None = None
    src: BinaryIO | None = None
    file: WorkspaceFile | None = None
    rel: str | None = None
    origin: str = "ai"
    project_id: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    scan_status: str | None = None
    # filled in by commit_writes
    name: str = ""
    sha256: str = ""
    size: int = 0
    checked: bool = False
    changed: bool = True
    row: WorkspaceFile | None = None
    target: str = ""


async def _record_infected(db: AsyncSession, *, name: str, size: int, sha: str, signature: str, source: str,
                           meta: dict[str, Any] | None = None, user_id: int | None = None) -> WorkspaceFile:
    """A quarantine record (metadata only - the infected bytes were never written) + an urgent notification."""
    token = uuid.uuid4().hex[:12]
    record = WorkspaceFile(path=f"@quarantine/{token}/{name}"[:600], name=name[:255], category=ws.category_for(name),
                           mime=mime_for(name), size=size, sha256=sha or "", origin=source[:24],
                           scan_status="quarantined", indexed=False, deleted=True, deleted_at=_now(), trash_path=None,
                           version_count=0, meta={"signature": signature, "source": source, **(meta or {})})
    db.add(record)
    await db.commit()
    with contextlib.suppress(Exception):
        from app.services.notifications import audit, notify

        await audit("files.infected", name, {"signature": signature, "source": source, "sha256": sha}, actor="system")
        await notify("Malware blocked", f"“{name}” was refused: {signature}. It was not saved; a quarantine record "
                     "was kept.", level="urgent", kind="security", link="/files?view=quarantine", user_id=user_id)
    await sync(user_id, "file", "quarantine", record.id, {"name": name, "signature": signature})
    return record


async def record_infected(db: AsyncSession, *, name: str, size: int, sha: str, signature: str, source: str,
                          meta: dict[str, Any] | None = None, user_id: int | None = None) -> WorkspaceFile:
    """For callers outside this module (chat pictures...): record refused infected content that was never written
    (a quarantine record + an urgent notification), like an infected upload."""
    return await _record_infected(db, name=name, size=size, sha=sha, signature=signature, source=source, meta=meta,
                                  user_id=user_id)


async def _prepare(db: AsyncSession, plans: Sequence[WritePlan], *, scan: bool, user_id: int | None) -> None:
    """Check and virus-scan every new content first (no database transaction is held while waiting for the
    scanner), then lock the rows of the existing files (SELECT ... FOR UPDATE on PostgreSQL)."""
    seen: set[str] = set()
    for p in plans:
        if p.file is not None:
            p.name, p.target = p.file.name, p.file.path
        else:
            if not p.rel:
                raise FileOpError("No target path for the new file.")
            p.target = ws.clean_rel(p.rel)
            p.name = p.target.rsplit("/", 1)[-1]
        if p.target.lower() in seen:
            raise FileOpError(f"“{p.name}” appears twice in one save.")
        seen.add(p.target.lower())
        if not p.checked:
            if p.data is not None:
                size, sha, head = len(p.data), hashlib.sha256(p.data).hexdigest(), p.data[:HEAD_BYTES]
                fileobj: BinaryIO | None = io.BytesIO(p.data)
            elif p.src is not None:
                size, sha, head = await asyncio.to_thread(_measure, p.src)
                fileobj = p.src
            else:
                raise FileOpError("No content to save.")
            if size > max_file_bytes():
                raise ContentRefused(f"“{p.name}” is larger than {max_file_bytes() // (1024 * 1024)} MB.", 413)
            reason = await asyncio.to_thread(inspect_content, p.name, head, size, fileobj)
            if reason:
                raise ContentRefused(f"“{p.name}”: {reason}")
            p.size, p.sha256, p.checked = size, sha, True
    unchanged = {id(p) for p in plans if p.file is not None and p.file.sha256 == p.sha256 and p.file.size == p.size}
    await end_read_transaction(db)
    for p in plans:
        if p.scan_status is None and id(p) not in unchanged:
            if scan:
                try:
                    p.scan_status = await scan_source(data=p.data, src=p.src)
                except Infected as exc:
                    await _record_infected(db, name=p.name, size=p.size, sha=p.sha256, signature=exc.signature,
                                           source="ai" if p.origin == "ai" else p.origin, user_id=user_id)
                    raise
            else:
                p.scan_status = "unscanned"
    for p in plans:
        if p.file is None:
            continue
        name = p.name
        row = await _locked_row(db, p.file.id)
        if row is None or row.deleted:
            raise NotFound(f"“{name}” no longer exists (deleted or in the recycle bin).")
        p.row, p.name, p.target = row, row.name, row.path
        if row.sha256 == p.sha256 and row.size == p.size:
            p.changed = False
        elif p.scan_status is None:  # it changed meanwhile, the scan was skipped for an identical content
            p.scan_status = await scan_source(data=p.data, src=p.src) if scan else "unscanned"


async def _next_version_no(db: AsyncSession, file_id: int) -> int:
    current = (await db.execute(select(func.max(FileVersion.version_no))
                                .where(FileVersion.file_id == file_id))).scalar()
    return int(current or 0) + 1


async def _prune_versions(db: AsyncSession, file_id: int, keep: int) -> list[Path]:
    """Delete the oldest versions beyond ``keep`` (rows now; their blobs after the commit)."""
    rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id)
                             .order_by(FileVersion.version_no.desc()))).scalars().all()
    blobs: list[Path] = []
    for version in rows[max(0, keep):]:
        blob = _blob_abs(version.blob_path)
        if blob is not None:
            blobs.append(blob)
        await db.delete(version)
    return blobs


async def _add_version(db: AsyncSession, row: WorkspaceFile, *, sha: str, size: int, author: str, note: str,
                       content: Callable[[], bytes] | None) -> tuple[FileVersion, Path | None, list[Path]]:
    """FileVersion (+ encrypted blob when the file is small enough) and pruning of the oldest versions."""
    number = await _next_version_no(db, row.id)
    blob: Path | None = None
    if content is not None and size <= VERSION_BLOB_MAX_BYTES:
        blob = ws.versions_root() / str(row.id) / f"{number}-{sha[:16]}.bin"
        data = await asyncio.to_thread(content)
        await asyncio.to_thread(_write_blob, blob, data)
    pruned = await _prune_versions(db, row.id, keep=LIMITS["versions_per_file"] - 1)
    version = FileVersion(file_id=row.id, version_no=number, sha256=sha, size=size,
                          blob_path=ws.data_rel(blob) if blob else "", author=(author or "user")[:16],
                          note=(note or "")[:300])
    db.add(version)
    row.version_count = number
    return version, blob, pruned


async def commit_writes(db: AsyncSession, plans: Sequence[WritePlan], *, done: Any, author: str = "ai",
                        note: str = "", scan: bool = True, user_id: int | None = None) -> list[WorkspaceFile]:
    """Write several files all-or-nothing, each with a new version. Refused unless ``done is True``.

    Either every file is written, versioned and committed, or nothing changes (temp files, swapped files, version
    blobs and database rows are rolled back; a crash is repaired from the journal at the next start)."""
    if done is not True:
        raise WriteRefused("Not saved: the producer did not report done=true, so this version was not accepted "
                           "(all-or-nothing failsafe). Nothing was written.")
    if not plans:
        return []
    async with ws.shared_lock(), file_locks(p.file.id for p in plans if p.file is not None):
        await _prepare(db, plans, scan=scan, user_id=user_id)
        active = [p for p in plans if p.changed]
        if active:
            await _apply(db, active, author=author, note=note)
    return [p.row for p in plans if p.row is not None]


async def _apply(db: AsyncSession, plans: Sequence[WritePlan], *, author: str, note: str) -> None:
    journal = ws.Journal().begin()
    taken: set[str] = set()
    pruned: list[Path] = []
    try:
        # 1) the new content goes to fsynced temp files next to the targets
        for n, p in enumerate(plans):
            if p.row is None:
                p.target = await unique_target(db, p.target, taken=taken)
            target = ws.resolve(p.target)
            tmp = target.parent / journal.tmp_name(n)
            if not (ws.abs_path_ok(target) and ws.abs_path_ok(tmp)):
                raise FileOpError(f"The path of “{p.name}” is too long - use shorter folder or file names.")
            journal.ops.append({
                "kind": "write", "file_id": p.row.id if p.row is not None else None, "created": p.row is None,
                "target": ws.data_rel(target), "tmp": ws.data_rel(tmp), "sha": p.sha256,
                "backup": ws.data_rel(target.parent / journal.bak_name(n)) if p.row is not None else None,
                "blob": None, "ws_target": p.target,
            })
        journal.save()
        for p, op in zip(plans, journal.ops, strict=True):
            await asyncio.to_thread(_write_new, ws.data_abs(op["tmp"]), p.data, p.src)
        # 2) database rows, versions and their encrypted blobs
        for p in plans:
            name = p.target.rsplit("/", 1)[-1]
            if p.row is None:
                p.row = WorkspaceFile(path=p.target, name=name, category=ws.category_for(name), mime=mime_for(name),
                                      size=p.size, sha256=p.sha256, project_id=p.project_id, origin=p.origin[:24],
                                      scan_status=p.scan_status or "unscanned", indexed=False, deleted=False,
                                      version_count=0, meta=dict(p.meta))
                db.add(p.row)
            else:
                p.row.size, p.row.sha256, p.row.mime = p.size, p.sha256, mime_for(p.row.name)
                p.row.scan_status = p.scan_status or "unscanned"
                p.row.indexed = False
        await db.flush()
        for p, op in zip(plans, journal.ops, strict=True):
            op["file_id"] = p.row.id
            source = p.data if p.data is not None else None
            reader = (lambda d=source: d) if source is not None else (lambda s=p.src: _read_all(s))
            _version, blob, old = await _add_version(db, p.row, sha=p.sha256, size=p.size, author=author,
                                                     note=p.note or note, content=reader)
            op["blob"] = ws.data_rel(blob) if blob else None
            pruned.extend(old)
        await db.flush()
        # 3) swap the files in (the journal now knows everything needed to undo or finish it)
        journal.mark_committing()
        for p, op in zip(plans, journal.ops, strict=True):
            await _install(db, journal, p, op)
        await db.flush()
        await db.commit()  # <- commit point
    except BaseException:
        await _undo(db, journal)
        raise
    journal.finish()
    for blob in pruned:
        _unlink_quiet(blob)
    for p in plans:
        _drop_thumbs(p.row.id)


async def _install(db: AsyncSession, journal: ws.Journal, p: WritePlan, op: dict[str, Any]) -> None:
    target = ws.data_abs(op["target"])
    tmp = ws.data_abs(op["tmp"])
    assert p.row is not None
    if op["created"]:
        for _attempt in range(25):
            try:
                await asyncio.to_thread(_move_noreplace, tmp, target)
                break
            except FileExistsError:
                # Somebody created this exact name after it was chosen: take the next free variant.
                new_rel = await unique_target(db, p.target, exclude_id=p.row.id)
                p.target = new_rel
                p.row.path, p.row.name = new_rel, new_rel.rsplit("/", 1)[-1]
                target = ws.resolve(new_rel)
                op["target"], op["ws_target"] = ws.data_rel(target), new_rel
                journal.save()
        else:
            raise FileOpError("Could not find a free file name.", 409)
    else:
        backup = ws.data_abs(op["backup"])
        if target.exists():
            try:
                await asyncio.to_thread(os.replace, target, backup)
            except PermissionError as exc:
                raise FileOpError(f"“{p.name}” is open in another program - close it and try again.", 409) from exc
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(os.replace, tmp, target)
    st = await asyncio.to_thread(target.stat)
    p.row.meta = {**(p.row.meta or {}), "mtime_ns": st.st_mtime_ns}


async def resolve_folder(db: AsyncSession, *, name: str, folder: str | None = None,
                         project_id: int | None = None) -> tuple[str, int | None]:
    """Where a new file goes: its category folder, a (valid) folder the caller asked for, or a project folder."""
    category = ws.category_for(name)
    if project_id is not None:
        project = await db.get(Project, project_id)
        if project is None:
            raise NotFound("Project not found.")
        base = f"projects/{project.slug}"
        if folder:
            sub = ws.clean_rel(folder)
            base = sub if (sub == base or sub.startswith(base + "/")) else f"{base}/{sub}"
        return base, project.id
    if folder:
        target = ws.clean_rel(folder)
        if not ws.location_ok(category, f"{target}/{name}"):
            raise FileOpError(f"A {category} file cannot be stored in “{target}” - use {ws.category_folder(category)}/"
                              " (or a sub-folder of it) or a project folder.")
        project = await _project_for_rel(db, target)
        if target.startswith("projects/") and project is None:
            raise NotFound("That project folder does not exist.")
        return target, project.id if project else None
    return ws.category_folder(category), None


async def create_file(db: AsyncSession, *, name: str, data: bytes, done: Any, folder: str | None = None,
                      project_id: int | None = None, origin: str = "ai", author: str = "ai", note: str = "Created",
                      meta: dict[str, Any] | None = None, scan: bool = True,
                      user_id: int | None = None) -> WorkspaceFile:
    """Create a new workspace file (scanned, versioned, journaled). Refused unless ``done is True``."""
    if done is not True:
        raise WriteRefused("Not saved: the producer did not report done=true (all-or-nothing failsafe).")
    clean = ws.safe_name(name)
    base, pid = await resolve_folder(db, name=clean, folder=folder, project_id=project_id)
    plan = WritePlan(data=data, rel=f"{base}/{clean}", origin=origin, project_id=pid, meta=dict(meta or {}), note=note)
    rows = await commit_writes(db, [plan], done=True, author=author, note=note, scan=scan, user_id=user_id)
    await queue_index([r.id for r in rows], user_id=user_id)
    return rows[0]


async def save_file(db: AsyncSession, file: WorkspaceFile, data: bytes, *, done: Any, author: str = "ai",
                    note: str = "", scan: bool = True, user_id: int | None = None) -> WorkspaceFile:
    """Save new content of an existing file as a new version. Refused unless ``done is True``."""
    rows = await commit_writes(db, [WritePlan(data=data, file=file, note=note)], done=done, author=author, note=note,
                               scan=scan, user_id=user_id)
    await queue_index([r.id for r in rows], user_id=user_id)
    return rows[0]


async def save_from_response(db: AsyncSession, file: WorkspaceFile, response: dict[str, Any], *,
                             author: str = "ai", user_id: int | None = None) -> WorkspaceFile:
    """AI failsafe: accept a producer's response only when ``response["done"] is True``.

    ``response`` = ``{"done": true, "content": "<text>"}`` or ``{"done": true, "content_b64": "..."}``."""
    if not isinstance(response, dict) or response.get("done") is not True:
        raise WriteRefused("Not saved: the response did not say done=true, so this version was not permitted.")
    if isinstance(response.get("content"), str):
        data = response["content"].encode("utf-8")
    elif isinstance(response.get("content_b64"), str):
        import base64
        import binascii

        try:
            data = base64.b64decode(response["content_b64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise FileOpError("content_b64 is not valid base64.") from exc
    else:
        raise FileOpError("The response has no content.")
    return await save_file(db, file, data, done=True, author=author, note=str(response.get("note") or "")[:300],
                           user_id=user_id)


async def queue_index(file_ids: Iterable[int], *, user_id: int | None = None, force: bool = False) -> list[str]:
    """Queue background (re)indexing for semantic search. Never fails the caller."""
    ids = [int(i) for i in file_ids]
    if not ids:
        return []
    from app.services import file_index  # noqa: F401  (registers the "files.index" job handler)
    from app.services.queue import enqueue

    jobs: list[str] = []
    for start in range(0, len(ids), INDEX_BATCH):
        chunk = ids[start:start + INDEX_BATCH]
        try:
            jobs.append(await enqueue("files.index", {"file_ids": chunk, "force": force},
                                      title=f"Index {len(chunk)} file(s) for search", user_id=user_id,
                                      enforce_limit=False))
        except Exception:
            logger.warning("could not queue file indexing", exc_info=True)
    return jobs


# ------------------------------------------------------------------------------------------------ uploads
@dataclass
class _Upload:
    upload: Any
    parts: list[str]
    name: str
    display: str
    size: int = 0
    sha: str = ""
    reason: str | None = None
    infected: str | None = None
    scan_status: str | None = None


async def _upload_project(db: AsyncSession, project_id: int | None, chat_id: int | None) -> Project | None:
    if project_id is not None:
        project = await db.get(Project, project_id)
        if project is None:
            raise NotFound("Project not found.")
        return project
    if chat_id is not None:
        chat = await db.get(Chat, chat_id)
        if chat is not None and chat.project_id:
            return await db.get(Project, chat.project_id)
    return None


#: Folders attached in a chat outside any project keep their tree in this project (one sub-folder per folder):
#: outside a project folder every file must live in its category folder, which would split a project-style folder.
CHAT_FOLDERS_SLUG = "chat-folders"
CHAT_FOLDERS_NAME = "Chat folders"


async def chat_folders_project(db: AsyncSession, *, user_id: int | None = None) -> Project | None:
    """The project that holds folders attached in chats (created on first use); None at the project limit."""
    from sqlalchemy.exc import IntegrityError

    from app.core.limits import LimitExceeded, enforce_count

    stmt = select(Project).where(Project.slug == CHAT_FOLDERS_SLUG)
    project = (await db.execute(stmt)).scalar_one_or_none()
    if project is not None:
        return project
    try:
        await enforce_count(db, Project, "projects_total", what="projects")
    except LimitExceeded:
        await db.rollback()
        return None
    project = Project(name=CHAT_FOLDERS_NAME, slug=CHAT_FOLDERS_SLUG, icon="folder", color="#22d3ee",
                      description="Folders attached in chats. Each one keeps its own folder tree.")
    db.add(project)
    try:
        await db.commit()
    except IntegrityError:  # created at the same moment by another upload
        await db.rollback()
        return (await db.execute(stmt)).scalar_one_or_none()
    with contextlib.suppress(OSError, ws.PathRejected):
        ws.project_dir(CHAT_FOLDERS_SLUG).mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception):
        from app.services.chat_service import project_dict

        await sync(user_id, "project", "create", project.id, project_dict(project))
    return project


async def _tree_root(db: AsyncSession, base: str, top: str, batch: str) -> str:
    """Where the folder ``top`` of upload ``batch`` goes inside ``base``: ``base/top``, or ``base/top (2)``... when
    another upload uses that name already. Every request of the same batch finds its own folder again."""
    for n in range(1, 1000):
        root = f"{base}/{top}" if n == 1 else f"{base}/{top} ({n})"
        metas = (await db.execute(select(WorkspaceFile.meta).where(
            WorkspaceFile.path.startswith(root + "/", autoescape=True)).limit(5))).scalars().all()
        if metas:
            if any((m or {}).get("batch") == batch for m in metas):
                return root
            continue
        if ws.resolve(root).exists():  # a folder that is not this upload's
            continue
        return root
    raise FileOpError("Could not find a free folder name.", 409)


async def _tree_usage(db: AsyncSession, root: str) -> tuple[int, int]:
    count, size = (await db.execute(select(func.count(), func.sum(WorkspaceFile.size)).where(
        WorkspaceFile.deleted.is_(False), WorkspaceFile.path.startswith(root + "/", autoescape=True)))).one()
    return int(count or 0), int(size or 0)


async def handle_upload(db: AsyncSession, uploads: Sequence[Any], *, chat_id: int | None = None,
                        project_id: int | None = None, user_id: int | None = None,
                        batch: str | None = None, folder: str | None = None,
                        keep_tree: bool = False) -> dict[str, Any]:
    """Store uploaded files (many, or whole folders with relative paths) after the type policy and the virus scan.

    Files go to their category folder (images/, documents/... keeping the uploaded folder structure inside it) or,
    for a project (``project_id``, a project ``folder`` or a chat that belongs to a project), to projects/<slug>/
    with the structure kept. A ``folder`` inside a category folder (e.g. "images/holiday") receives the files of
    that category; the others still go to their own folders.

    ``keep_tree=True`` (a folder attached in the chat as one unit): the folder is never split into category
    folders - its whole tree stays together in the project folder (the given project or the chat's), otherwise in
    the "Chat folders" project (projects/chat-folders/<folder>/...). Every request of one ``batch`` lands in the
    same folder; another upload with the same folder name gets "<name> (2)". Per folder at most
    LIMITS["attached_folder_files"] files and LIMITS["attached_folder_mb"] MB (over all requests of the batch).
    Every file keeps its relative path in ``meta.rel_path``.
    Returns ``{"files": [...], "rejected": [{"name", "reason"}], "batch", "folders": [{"name", "path", "files",
    "bytes"}]}`` (``folders`` is filled for ``keep_tree`` uploads)."""
    ensure_unblocked()
    batch = batch if (batch and BATCH_RE.fullmatch(batch)) else uuid.uuid4().hex[:16]
    base_folder: str | None = None
    if folder:
        base_folder = ws.clean_rel(folder)
        if base_folder.startswith("projects/") and project_id is None:
            folder_project = await _project_for_rel(db, base_folder)
            if folder_project is None:
                raise NotFound("That project folder does not exist.")
            project_id = folder_project.id
    project = await _upload_project(db, project_id, chat_id)
    project_slug, project_pk = (project.slug, project.id) if project is not None else (None, None)
    if chat_id is not None and await db.get(Chat, chat_id) is None:
        chat_id = None
    limit = max_file_bytes()
    limit_mb = limit // (1024 * 1024)
    rejected: list[dict[str, str]] = []
    items: list[_Upload] = []
    room = LIMITS["workspace_files"] - await _active_count(db)
    max_files = LIMITS["folder_upload_files"]
    for index, upload in enumerate(uploads):
        raw = str(getattr(upload, "filename", "") or "")
        parts = ws.split_upload_path(raw)
        display = parts[-1] if parts else (raw[-120:] or "file")
        if index >= max_files:
            rejected.append({"name": display, "reason": f"At most {max_files} files per upload."})
            continue
        if not parts:
            rejected.append({"name": display, "reason": "The file has no usable name."})
            continue
        if any(part in ws.SKIP_DIR_NAMES for part in parts[:-1]):
            # never walked by the integrity check: a file stored there would be reported missing and lock the app
            rejected.append({"name": "/".join(parts), "reason": "Tool and cache folders (.git, node_modules, "
                                                                "__pycache__, virtual environments) are not uploaded."})
            continue
        size_hint = getattr(upload, "size", None)
        if size_hint is not None and size_hint > limit:
            rejected.append({"name": display, "reason": f"Larger than {limit_mb} MB."})
            continue
        if room <= 0:
            rejected.append({"name": display, "reason": f"The workspace is full ({LIMITS['workspace_files']} files)."})
            continue
        room -= 1
        items.append(_Upload(upload=upload, parts=parts, name=parts[-1], display="/".join(parts)))

    await end_read_transaction(db)
    semaphore = asyncio.Semaphore(SCAN_CONCURRENCY)
    scanner_down: list[str] = []  # set by the first "unavailable": the other files are refused at once

    async def check(item: _Upload) -> None:
        fileobj = item.upload.file
        try:
            size, sha, head = await asyncio.to_thread(_measure, fileobj)
            if size > limit:
                item.reason = f"Larger than {limit_mb} MB."
                return
            reason = await asyncio.to_thread(inspect_content, item.name, head, size, fileobj)
            if reason:
                item.reason = reason
                return
            item.size, item.sha = size, sha
            async with semaphore:
                if scanner_down:
                    raise ScanUnavailable(scanner_down[0])
                item.scan_status = await scan_source(src=fileobj)
        except Infected as exc:
            item.infected = exc.signature
        except ScanUnavailable as exc:
            scanner_down.append(str(exc))
            item.reason = str(exc)
        except FileOpError as exc:
            item.reason = str(exc)
        except OSError as exc:
            item.reason = f"Could not read the file ({exc.__class__.__name__})."

    await asyncio.gather(*(check(i) for i in items))

    for item in items:
        if item.infected:
            rejected.append({"name": item.display, "reason": f"Malware detected ({item.infected}) - refused and "
                                                             "recorded in quarantine."})
            await _record_infected(db, name=item.name, size=item.size, sha=item.sha, signature=item.infected,
                                   source="upload", meta={"chat_id": chat_id, "batch": batch}, user_id=user_id)
        elif item.reason:
            rejected.append({"name": item.display, "reason": item.reason})

    plans: list[WritePlan] = []
    accepted: list[_Upload] = []
    # keep_tree: the base that holds the folder(s) of this upload in one piece
    tree_base: str | None = None
    tree_project: int | None = project_pk
    notice: str | None = None
    if keep_tree and any(not (i.infected or i.reason) for i in items):
        if project_slug:
            tree_base = f"projects/{project_slug}"
            if base_folder and base_folder.startswith(tree_base + "/"):
                tree_base = base_folder
        else:
            holder = await chat_folders_project(db, user_id=user_id)
            if holder is not None:
                tree_base, tree_project = f"projects/{holder.slug}", holder.id
            else:
                notice = ("The project limit is reached, so the folder was filed into the category folders (every "
                          "file keeps its relative path).")
    roots: dict[str, str] = {}  # top folder name -> its folder in the workspace
    usage: dict[str, list[int]] = {}  # folder -> [files, bytes] of this batch so far (earlier requests included)
    max_tree_files = LIMITS["attached_folder_files"]
    max_tree_bytes = LIMITS["attached_folder_mb"] * 1024 * 1024
    for item in items:
        if item.infected or item.reason:
            continue
        category = ws.category_for(item.name)
        tree_root: str | None = None
        if tree_base is not None and len(item.parts) > 1:
            top = item.parts[0]
            try:
                if top not in roots:
                    roots[top] = await _tree_root(db, tree_base, top, batch)
                    usage[roots[top]] = list(await _tree_usage(db, roots[top]))
            except ws.PathRejected as exc:
                rejected.append({"name": item.display, "reason": f"Invalid folder name: {exc}"})
                continue
            tree_root = roots[top]
            used = usage[tree_root]
            if used[0] + 1 > max_tree_files:
                rejected.append({"name": item.display,
                                 "reason": f"An attached folder may hold at most {max_tree_files} files."})
                continue
            if used[1] + item.size > max_tree_bytes:
                rejected.append({"name": item.display, "reason": "An attached folder may hold at most "
                                                                 f"{LIMITS['attached_folder_mb']} MB."})
                continue
            used[0] += 1
            used[1] += item.size
            rel = "/".join([tree_root, *item.parts[1:]])
        elif tree_base is not None:
            rel = "/".join([tree_base, *item.parts])
        elif project_slug:
            root_folder = f"projects/{project_slug}"
            if base_folder and base_folder.startswith(root_folder + "/"):
                root_folder = base_folder
            rel = "/".join([root_folder, *item.parts])
        elif base_folder and ws.location_ok(category, f"{base_folder}/{item.name}"):
            rel = "/".join([base_folder, *item.parts])
        else:
            rel = "/".join([ws.category_folder(category), *item.parts])
        try:
            target = ws.resolve(rel)
        except ws.PathRejected as exc:
            rejected.append({"name": item.display, "reason": f"Invalid name: {exc}"})
            continue
        if len(str(target)) + 24 >= ws.MAX_ABS_PATH:
            rejected.append({"name": item.display,
                             "reason": "The path is too long - use shorter folder or file names."})
            continue
        meta = {"batch": batch, "rel_path": "/".join(item.parts), "chat_id": chat_id}
        if tree_root is not None:
            meta["folder_root"] = tree_root
        plans.append(WritePlan(src=item.upload.file, rel=rel, origin="upload",
                               project_id=tree_project if tree_base is not None else project_pk,
                               scan_status=item.scan_status, name=item.name, size=item.size, sha256=item.sha,
                               checked=True, note="Uploaded", meta=meta))
        accepted.append(item)

    rows: list[WorkspaceFile] = []
    if plans:
        try:
            rows = await commit_writes(db, plans, done=True, author="user", note="Uploaded", scan=False,
                                       user_id=user_id)
        except FileOpError as exc:
            rejected.extend({"name": i.display, "reason": f"Not saved: {exc}"} for i in accepted)
        except OSError as exc:
            logger.exception("upload batch %s could not be written", batch)
            rejected.extend({"name": i.display, "reason": f"Not saved: disk error ({exc.strerror or exc})."}
                            for i in accepted)
    files = [{"id": r.id, "name": r.name, "path": r.path, "category": r.category, "size": r.size,
              "mime": r.mime, "scan_status": r.scan_status, "rel_path": (r.meta or {}).get("rel_path"),
              "folder_root": (r.meta or {}).get("folder_root")} for r in rows]
    folders: list[dict[str, Any]] = []
    for top, tree_root in roots.items():
        mine = [r for r in rows if (r.meta or {}).get("folder_root") == tree_root]
        if mine:
            folders.append({"name": top, "path": tree_root, "files": len(mine), "bytes": sum(r.size for r in mine),
                            "batch": batch})
    if rows:
        if chat_id is not None and tree_base is None:
            # The user attached these files to this chat: that is the confirmation for the AI to use them there.
            # (A folder kept as one tree is granted through the message it is attached to - see is_granted - so a
            # big folder never pushes the chat's other grants out.)
            await grant(db, chat_id, [r.id for r in rows])
        await queue_index([r.id for r in rows], user_id=user_id)
        await sync(user_id, "file", "bulk", None, {"created": [r.id for r in rows], "batch": batch})
        with contextlib.suppress(Exception):
            from app.services.activity import log_activity

            where = "kept as one folder" if tree_base is not None else "filed into their folders"
            await log_activity(f"Uploaded {len(rows)} file(s) - virus-scanned and {where}",
                               level="ok", source="files", user_id=user_id)
    out: dict[str, Any] = {"files": files, "rejected": rejected, "batch": batch, "folders": folders}
    if notice:
        out["notice"] = notice
    return out


# ------------------------------------------------------------------------------------------------ registration
async def register_existing(db: AsyncSession, rel: str, *, origin: str = "import", note: str = "Registered",
                            scan: bool = True, user_id: int | None = None) -> WorkspaceFile:
    """Adopt a file that already sits in the workspace (written by another module or found by the integrity
    check): type policy + virus scan, then a WorkspaceFile row and version 1. Raises Infected/ContentRefused/
    ScanUnavailable without changing anything."""
    rel = ws.clean_rel(rel)
    path = ws.resolve(rel)
    if not path.is_file():
        raise NotFound(f"“{rel}” does not exist.")
    if await _path_taken(db, rel):
        raise FileOpError(f"“{rel}” is already registered.", 409)
    name = rel.rsplit("/", 1)[-1]
    size, sha, head = await asyncio.to_thread(_measure_path, path)

    def _inspect() -> str | None:
        with open(path, "rb") as fh:
            return inspect_content(name, head, size, fh)

    reason = await asyncio.to_thread(_inspect)
    if reason:
        raise ContentRefused(reason)
    await end_read_transaction(db)
    status = await scan_source(path=path) if scan else "unscanned"
    project = await _project_for_rel(db, rel)
    st = await asyncio.to_thread(path.stat)
    row = WorkspaceFile(path=rel, name=name, category=ws.category_for(name), mime=mime_for(name), size=size,
                        sha256=sha, project_id=project.id if project else None, origin=origin[:24],
                        scan_status=status, indexed=False, deleted=False, version_count=0,
                        meta={"mtime_ns": st.st_mtime_ns, "registered": True})
    db.add(row)
    await db.flush()
    blob: Path | None = None
    try:
        _version, blob, _old = await _add_version(db, row, sha=sha, size=size, author="system", note=note,
                                                  content=lambda: path.read_bytes())
        await db.commit()
    except BaseException:
        with contextlib.suppress(Exception):
            await db.rollback()
        _unlink_quiet(blob)
        raise
    return row


async def register_managed(db: AsyncSession, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unknown files in app-managed folders (downloads, screenshots, voices, backgrounds): registered automatically
    (scanned first); infected ones go to quarantine; with the scanner down they stay pending (non-blocking)."""
    results: list[dict[str, Any]] = []
    registered: list[int] = []
    scanner_down = ""
    for item in items:
        rel = item["path"]
        if scanner_down:  # do not wait for the connect timeout once per file
            results.append({"path": rel, "status": "pending", "reason": scanner_down})
            continue
        try:
            row = await register_existing(db, rel, origin="generated", note="Registered automatically")
            registered.append(row.id)
            results.append({"path": rel, "status": "registered", "file_id": row.id})
        except Infected as exc:
            with contextlib.suppress(Exception):
                await quarantine_disk_file(db, ws.root() / rel, signature=exc.signature, source="integrity")
            results.append({"path": rel, "status": "quarantined", "reason": str(exc)})
        except ScanUnavailable as exc:
            scanner_down = str(exc)
            results.append({"path": rel, "status": "pending", "reason": scanner_down})
        except (FileOpError, ws.PathRejected, OSError) as exc:
            results.append({"path": rel, "status": "refused", "reason": str(exc)})
    if registered:
        await queue_index(registered)
    return results


# ------------------------------------------------------------------------------------------------ quarantine
async def quarantine_disk_file(db: AsyncSession, path: Path, *, signature: str | None, source: str,
                               reason: str = "", encrypt: bool = True) -> WorkspaceFile:
    """Take a file out of the workspace into data/quarantine (an encrypted copy, or the file itself when it is
    huge or not suspicious) and keep a quarantine record. Journaled: a crash never loses the file."""
    path = Path(path)
    size, sha, _head = await asyncio.to_thread(_measure_path, path)
    name = ws.safe_name(path.name)
    token = uuid.uuid4().hex[:12]
    record = WorkspaceFile(path=f"@quarantine/{token}/{name}"[:600], name=name[:255], category=ws.category_for(name),
                           mime=mime_for(name), size=size, sha256=sha, origin=source[:24], scan_status="quarantined",
                           indexed=False, deleted=True, deleted_at=_now(), version_count=0,
                           meta={"signature": signature, "source": source, "reason": reason,
                                 "from": ws.rel_of(path) if ws.root() in path.resolve().parents else path.name})
    db.add(record)
    await db.flush()
    copy_mode = encrypt and size <= QUARANTINE_ENCRYPT_MAX_BYTES
    destination = (ws.quarantine_root() / f"{token}.bin") if copy_mode else (ws.quarantine_root() / token / name)
    journal = ws.Journal()
    journal.ops = [{"kind": "quarantine", "mode": "copy" if copy_mode else "move", "file_id": record.id,
                    "src": ws.data_rel(path), "blob": ws.data_rel(destination)}]
    journal.begin()
    try:
        if copy_mode:
            data = await asyncio.to_thread(path.read_bytes)
            await asyncio.to_thread(_write_blob, destination, data, QUARANTINE_PURPOSE)
        else:
            await asyncio.to_thread(_move_noreplace, path, destination)
        record.trash_path = ws.data_rel(destination)
        journal.mark_committing()
        await db.commit()
    except BaseException:
        await _undo(db, journal)
        raise
    if copy_mode:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(path.unlink)
    journal.discard()
    with contextlib.suppress(Exception):
        from app.services.notifications import notify

        if signature:
            await notify("Infected file quarantined", f"“{name}”: {signature}. It was removed from the workspace.",
                         level="urgent", kind="security", link="/files?view=quarantine")
    return record


async def delete_quarantine(db: AsyncSession, record: WorkspaceFile, *, user_id: int | None = None) -> None:
    if record.scan_status != "quarantined":
        raise FileOpError("This is not a quarantine record.")
    kept = _blob_abs(record.trash_path or "")
    record_id, name = record.id, record.name
    await db.delete(record)
    await db.commit()
    if kept is not None:
        await asyncio.to_thread(_unlink_quiet, kept)
        if kept.parent != ws.quarantine_root():
            ws.prune_empty_dirs(kept.parent, ws.quarantine_root())
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("files.quarantine_delete", name, {"id": record_id})
    await sync(user_id, "file", "quarantine", record_id, {"deleted": True})


# ------------------------------------------------------------------------------------------------ organising
async def _journaled_move(db: AsyncSession, row: WorkspaceFile, src: Path, new_rel: str,
                          apply: Callable[[], None]) -> None:
    """Move a file inside the workspace and update its row; all-or-nothing (journaled)."""
    dst = ws.resolve(new_rel)
    if not ws.abs_path_ok(dst):
        raise FileOpError("The new path is too long - use shorter folder or file names.")
    journal = ws.Journal()
    journal.state = "committing"  # the database decides: row.path == ws_dst <=> committed
    journal.ops = [{"kind": "move", "check": "path", "file_id": row.id, "src": ws.data_rel(src),
                    "dst": ws.data_rel(dst), "ws_dst": new_rel}]
    journal.begin()
    try:
        try:
            await asyncio.to_thread(_move_noreplace, src, dst)
        except PermissionError as exc:
            raise FileOpError(f"“{row.name}” is open in another program - close it and try again.", 409) from exc
        apply()
        st = await asyncio.to_thread(dst.stat)
        row.meta = {**(row.meta or {}), "mtime_ns": st.st_mtime_ns}
        await db.commit()
    except BaseException:
        await _undo(db, journal)
        raise
    journal.discard()
    _prune_source_dirs(src.parent)


def _prune_source_dirs(folder: Path) -> None:
    """Remove folders a move left empty - never a category folder or a project's own folder."""
    try:
        rel = ws.rel_of(folder)
    except ValueError:
        return
    parts = rel.split("/")
    keep_depth = 2 if parts[0] == "projects" else 1
    if len(parts) <= keep_depth:
        return
    ws.prune_empty_dirs(folder, ws.root().joinpath(*parts[:keep_depth]))


async def _relocate(db: AsyncSession, file: WorkspaceFile, new_rel: str, *, user_id: int | None) -> WorkspaceFile:
    ensure_unblocked()
    async with ws.shared_lock(), file_locks([file.id]):
        row = await _locked_row(db, file.id)
        if row is None or row.deleted:
            raise NotFound("The file no longer exists.")
        if new_rel.lower() == row.path.lower() and new_rel == row.path:
            return row
        target = await unique_target(db, new_rel, exclude_id=row.id, own_path=row.path)
        src = ws.resolve(row.path)
        if not src.exists():
            raise FileOpError("The file is missing on disk - run the file check (/integrity).", 409)
        project = await _project_for_rel(db, target)
        if target.startswith("projects/") and project is None:
            raise NotFound("That project folder does not exist.")
        old_path = row.path
        name = target.rsplit("/", 1)[-1]

        def apply() -> None:
            row.path, row.name = target, name
            row.category, row.mime = ws.category_for(name), mime_for(name)
            row.project_id = project.id if project else None

        await _journaled_move(db, row, src, target, apply)
    _drop_thumbs(row.id)
    await queue_index([row.id], user_id=user_id, force=True)
    await sync(user_id, "file", "update", row.id, file_dict(row))
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("files.move", f"{old_path} -> {row.path}", {"id": row.id})
    return row


async def rename_file(db: AsyncSession, file: WorkspaceFile, new_name: str, *,
                      user_id: int | None = None) -> WorkspaceFile:
    """Rename (the content must still match the new extension; a new type moves it into its category folder)."""
    name = ws.safe_name(new_name)
    if name == file.name:
        return file
    path = ws.resolve(file.path)
    if path.is_file():
        def _inspect() -> str | None:
            with open(path, "rb") as fh:
                head = fh.read(HEAD_BYTES)
                return inspect_content(name, head, file.size, fh)

        reason = await asyncio.to_thread(_inspect)
        if reason:
            raise ContentRefused(reason)
    folder = file.path.rpartition("/")[0]
    if not ws.location_ok(ws.category_for(name), f"{folder}/{name}"):
        folder = ws.category_folder(ws.category_for(name))
    return await _relocate(db, file, f"{folder}/{name}", user_id=user_id)


async def move_file(db: AsyncSession, file: WorkspaceFile, folder: str, *, user_id: int | None = None) -> WorkspaceFile:
    """Move into another folder: its category folder (or a sub-folder), a project folder or an app folder."""
    target_folder = ws.clean_rel(folder)
    if not ws.location_ok(file.category, f"{target_folder}/{file.name}"):
        raise FileOpError(f"“{file.name}” is a {file.category} file: it can go to {ws.category_folder(file.category)}/"
                          " (or a sub-folder), a project folder or downloads/.")
    return await _relocate(db, file, f"{target_folder}/{file.name}", user_id=user_id)


# ------------------------------------------------------------------------------------------------ recycle bin
async def _tell_library(user_id: int | None, file_id: int, action: str) -> None:
    """A song, picture or video is out of the media library while its file is in the bin: open pages follow at once."""
    async with get_sessionmaker()() as db:  # its own session: the caller's one is done with its work
        items = (await db.execute(select(MediaItem.id).where(MediaItem.file_id == file_id))).scalars().all()
    for item_id in items:
        await sync(user_id, "media", action, item_id)


async def trash_file(db: AsyncSession, file: WorkspaceFile, *, user_id: int | None = None,
                     by: str = "user") -> WorkspaceFile:
    """Delete = move into the recycle bin (data/recycle), restorable until purged."""
    ensure_unblocked()
    async with ws.shared_lock(), file_locks([file.id]):
        row = await _locked_row(db, file.id)
        if row is None:
            raise NotFound("The file no longer exists.")
        if row.deleted:
            return row
        original = row.path
        src = ws.resolve(original)
        trash_rel = f"{row.id}-{uuid.uuid4().hex[:8]}/{row.name}"
        meta = {**(row.meta or {}), "original_path": original, "deleted_by": by}

        def apply() -> None:
            row.meta = meta
            row.path = f"@recycle/{row.id}/{row.name}"[:600]
            row.deleted, row.deleted_at = True, _now()

        if src.exists():
            dst = ws.trash_root() / trash_rel
            journal = ws.Journal()
            journal.state = "committing"
            journal.ops = [{"kind": "move", "check": "trash", "file_id": row.id, "src": ws.data_rel(src),
                            "dst": ws.data_rel(dst), "trash_rel": trash_rel}]
            journal.begin()
            try:
                try:
                    await asyncio.to_thread(_move_noreplace, src, dst)
                except PermissionError as exc:
                    raise FileOpError(f"“{row.name}” is open in another program - close it and try again.", 409) \
                        from exc
                apply()
                row.trash_path = trash_rel
                await db.execute(delete(FileChunk).where(FileChunk.file_id == row.id))
                await db.commit()
            except BaseException:
                await _undo(db, journal)
                raise
            journal.discard()
            _prune_source_dirs(src.parent)
        else:  # already gone from disk: only the history can bring it back
            apply()
            row.trash_path = None
            row.meta = {**meta, "lost": True}
            await db.execute(delete(FileChunk).where(FileChunk.file_id == row.id))
            await db.commit()
    _drop_thumbs(row.id)
    await sync(user_id, "file", "delete", row.id, {"name": row.name})
    await _tell_library(user_id, row.id, "delete")
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("files.delete", original, {"id": row.id, "by": by})
    return row


async def _latest_blob_version(db: AsyncSession, file_id: int) -> FileVersion | None:
    rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id, FileVersion.blob_path != "")
                             .order_by(FileVersion.version_no.desc()))).scalars().all()
    for version in rows:
        blob = _blob_abs(version.blob_path)
        if blob is not None and blob.is_file():
            return version
    return None


async def read_version(version: FileVersion) -> bytes:
    """Decrypted content of a version snapshot (checked against its SHA-256)."""
    blob = _blob_abs(version.blob_path)
    if blob is None or not blob.is_file():
        raise NotFound("No saved copy of this version (it was too large to keep, or pruned).")
    raw = await asyncio.to_thread(blob.read_bytes)
    try:
        data = decrypt_bytes(raw, BLOB_PURPOSE)
    except CryptoError as exc:
        raise FileOpError("The saved copy cannot be decrypted (wrong DATA_ENCRYPTION_KEY?).", 500) from exc
    if hashlib.sha256(data).hexdigest() != version.sha256:
        raise FileOpError("The saved copy is damaged (checksum mismatch).", 500)
    return data


async def _install_bytes(db: AsyncSession, row: WorkspaceFile, data: bytes, *, db_has_it: bool = True) -> None:
    """Write ``data`` (matching the row's recorded hash) to the row's path atomically and commit.

    ``db_has_it``: the committed database already describes this content (restore of a missing file, revert of an
    outside change) - on failure the swap is finished; otherwise (undeleting from the recycle bin) it is undone."""
    target = ws.resolve(row.path)
    journal = ws.Journal()
    tmp = target.parent / journal.tmp_name(0)
    journal.ops = [{"kind": "write", "file_id": row.id, "created": not target.exists(), "target": ws.data_rel(target),
                    "tmp": ws.data_rel(tmp), "backup": ws.data_rel(target.parent / journal.bak_name(0)),
                    "sha": hashlib.sha256(data).hexdigest(), "blob": None, "ws_target": row.path}]
    journal.begin()
    try:
        await asyncio.to_thread(_write_new, tmp, data, None)
        journal.mark_committing()
        backup = ws.data_abs(journal.ops[0]["backup"])
        if target.exists():
            await asyncio.to_thread(os.replace, target, backup)
        await asyncio.to_thread(os.replace, tmp, target)
        st = await asyncio.to_thread(target.stat)
        row.meta = {**(row.meta or {}), "mtime_ns": st.st_mtime_ns}
        row.size = len(data)
        await db.commit()
    except BaseException:
        await _undo(db, journal, committed=db_has_it)
        raise
    journal.finish()
    _drop_thumbs(row.id)


async def restore_from_trash(db: AsyncSession, file: WorkspaceFile, *, user_id: int | None = None) -> WorkspaceFile:
    """Put a recycle-bin item back (its old folder, or its category folder when that project is gone)."""
    ensure_unblocked()
    async with ws.shared_lock(), file_locks([file.id]):
        row = await _locked_row(db, file.id)
        if row is None or not row.deleted or row.scan_status == "quarantined":
            raise NotFound("This item is not in the recycle bin.")
        meta = dict(row.meta or {})
        original = str(meta.get("original_path") or f"{ws.category_folder(row.category)}/{row.name}")
        try:
            original = ws.clean_rel(original)
        except ws.PathRejected:
            original = f"{ws.category_folder(row.category)}/{row.name}"
        project = await _project_for_rel(db, original)
        if original.startswith("projects/") and project is None:
            original = f"{ws.category_folder(row.category)}/{row.name}"
        target = await unique_target(db, original, exclude_id=row.id)
        name = target.rsplit("/", 1)[-1]
        source = ws.trash_root() / row.trash_path if row.trash_path else None
        for key in ("original_path", "deleted_by", "lost"):
            meta.pop(key, None)

        def apply() -> None:
            row.path, row.name = target, name
            row.deleted, row.deleted_at, row.trash_path = False, None, None
            row.project_id = project.id if project else None
            row.meta = meta

        if source is not None and source.is_file():
            dst = ws.resolve(target)
            journal = ws.Journal()
            journal.state = "committing"
            journal.ops = [{"kind": "move", "check": "untrash", "file_id": row.id, "src": ws.data_rel(source),
                            "dst": ws.data_rel(dst), "ws_dst": target}]
            journal.begin()
            try:
                await asyncio.to_thread(_move_noreplace, source, dst)
                apply()
                st = await asyncio.to_thread(dst.stat)
                row.meta = {**meta, "mtime_ns": st.st_mtime_ns}
                await db.commit()
            except BaseException:
                await _undo(db, journal)
                raise
            journal.discard()
            ws.prune_empty_dirs(source.parent, ws.trash_root())
        else:
            version = await _latest_blob_version(db, row.id)
            if version is None:
                raise FileOpError("This file can no longer be restored: its content is gone and no saved copy exists.",
                                  410)
            data = await read_version(version)
            apply()
            row.sha256, row.size = version.sha256, version.size
            await db.flush()
            await _install_bytes(db, row, data, db_has_it=False)
    await queue_index([row.id], user_id=user_id, force=True)
    await sync(user_id, "file", "restore", row.id, file_dict(row))
    await _tell_library(user_id, row.id, "create")
    return row


async def purge(db: AsyncSession, *, ids: Sequence[int] | None = None, everything: bool = False,
                older_than: datetime | None = None, user_id: int | None = None) -> int:
    """Permanently delete recycle-bin items (rows, their content, version history and thumbnails)."""
    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined")
    if ids is not None:
        stmt = stmt.where(WorkspaceFile.id.in_([int(i) for i in ids]))
    elif older_than is not None:
        stmt = stmt.where(WorkspaceFile.deleted_at < older_than)
    elif not everything:
        return 0
    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        return 0
    trash_paths = [ws.trash_root() / r.trash_path for r in rows if r.trash_path]
    file_ids = [r.id for r in rows]
    names = [r.name for r in rows]
    await db.execute(delete(WorkspaceFile).where(WorkspaceFile.id.in_(file_ids)))
    await db.execute(delete(MediaItem).where(MediaItem.file_id.in_(file_ids)))  # their entries in the media library
    await db.commit()

    def _cleanup() -> None:
        for path in trash_paths:
            _unlink_quiet(path)
            ws.prune_empty_dirs(path.parent, ws.trash_root())
        for fid in file_ids:
            _unlink_quiet(ws.versions_root() / str(fid))
            _drop_thumbs(fid)

    await asyncio.to_thread(_cleanup)
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("files.purge", ", ".join(names)[:300], {"ids": file_ids})
    await sync(user_id, "file", "purge", None, {"ids": file_ids})
    return len(file_ids)


def _sweep_trash_orphans(referenced: set[str], max_age_s: float) -> int:
    """Remove old top-level recycle-bin entries no row points to (e.g. untracked files of a deleted project)."""
    base = ws.trash_root()
    if not base.exists():
        return 0
    removed = 0
    limit = time.time() - max_age_s
    for entry in base.iterdir():
        with contextlib.suppress(OSError):
            if entry.name not in referenced and entry.stat().st_mtime < limit:
                _unlink_quiet(entry)
                removed += 1
    return removed


async def auto_purge(db: AsyncSession) -> int:
    """Recycle-bin retention: items deleted more than LIMITS["recycle_days"] ago are removed for good."""
    cutoff = _now() - timedelta(days=LIMITS["recycle_days"])
    count = await purge(db, older_than=cutoff)
    referenced = {str(r).split("/", 1)[0] for r in (await db.execute(
        select(WorkspaceFile.trash_path).where(WorkspaceFile.deleted.is_(True), WorkspaceFile.trash_path.is_not(None),
                                               WorkspaceFile.scan_status != "quarantined"))).scalars()}
    count += await asyncio.to_thread(_sweep_trash_orphans, referenced, LIMITS["recycle_days"] * 86400)
    return count


async def _recycle_loop() -> None:
    await asyncio.sleep(90)
    while True:
        try:
            async with get_sessionmaker()() as db:
                removed = await auto_purge(db)
            if removed:
                logger.info("recycle bin: %d expired item(s) removed", removed)
        except Exception:
            logger.exception("recycle-bin retention failed")
        await asyncio.sleep(6 * 3600)


@on_startup
async def _start_recycle_retention(settings: Any) -> None:
    if RECYCLE_AUTOPURGE:
        spawn_task(_recycle_loop(), "files-recycle-retention")


# ------------------------------------------------------------------------------------------------ versions
async def list_versions(db: AsyncSession, file_id: int, *, offset: int = 0,
                        limit: int = 30) -> tuple[list[FileVersion], bool]:
    rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id)
                             .order_by(FileVersion.version_no.desc()).offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def get_version(db: AsyncSession, file_id: int, version_no: int) -> FileVersion:
    version = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id,
                                                          FileVersion.version_no == version_no))).scalar_one_or_none()
    if version is None:
        raise NotFound("Version not found.")
    return version


async def diff_versions(db: AsyncSession, file: WorkspaceFile, version_no: int, against: int | None = None,
                        *, max_lines: int = 4000, reverse: bool = False) -> dict[str, Any]:
    """Unified diff (text files) from a version to another version (or the current file); ``reverse`` diffs the
    other way round (current -> version: what restoring that version would change)."""
    from app.services.file_index import decode_text

    version = await get_version(db, file.id, version_no)
    label = "current" if against is None else f"version {against}"
    if ws.ext_of(file.name) not in TEXT_EXTS or version.size > TEXT_EDIT_MAX_BYTES or file.size > TEXT_EDIT_MAX_BYTES:
        other_sha = file.sha256 if against is None else (await get_version(db, file.id, against)).sha256
        return {"binary": True, "diff": "", "from": f"version {version_no}", "to": label,
                "changed": version.sha256 != other_sha}
    old = await read_version(version)
    if against is None:
        new = await asyncio.to_thread(ws.resolve(file.path).read_bytes)
    else:
        new = await read_version(await get_version(db, file.id, against))
    source, target = f"version {version_no}", label
    if reverse:
        old, new, source, target = new, old, label, source
    old_text, new_text = decode_text(old), decode_text(new)
    if old_text is None or new_text is None:
        return {"binary": True, "diff": "", "from": source, "to": target, "changed": old != new}
    lines = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), fromfile=source, tofile=target,
                                      lineterm="", n=3))
    truncated = len(lines) > max_lines
    return {"binary": False, "diff": "\n".join(lines[:max_lines]), "truncated": truncated, "from": source,
            "to": target, "changed": old_text != new_text}


async def restore_version(db: AsyncSession, file: WorkspaceFile, version_no: int, *, author: str = "user",
                          user_id: int | None = None) -> WorkspaceFile:
    """Restoring a version = saving its content again as the newest version (history is never rewritten)."""
    ensure_unblocked()
    version = await get_version(db, file.id, version_no)
    data = await read_version(version)
    if file.sha256 == version.sha256:
        raise FileOpError(f"Version {version_no} is already the current content.", 409)
    row = await save_file(db, file, data, done=True, author=author, note=f"Restored version {version_no}",
                          user_id=user_id)
    await sync(user_id, "file", "update", row.id, file_dict(row))
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("files.restore_version", row.path, {"id": row.id, "version": version_no, "by": author})
    return row


# ------------------------------------------------------------------------------------------------ AI access grants
async def is_granted(db: AsyncSession, chat_id: int | None, file_id: int) -> bool:
    """May the AI open/edit this file in this chat? Yes after the preview dialog (files.request_access) or when the
    user attached the file (or a folder holding it) to a message of this chat."""
    if chat_id is None:
        return False
    chat = await db.get(Chat, chat_id)
    if chat is None:
        return False
    if int(file_id) in [int(x) for x in (chat.granted_file_ids or [])]:
        return True
    metas = (await db.execute(select(Message.meta).where(Message.chat_id == chat_id, Message.role == "user")
                              .order_by(Message.id.desc()).limit(500))).scalars().all()
    for meta in metas:
        attached = (meta or {}).get("attachments") or []
        if int(file_id) in [int(x) for x in attached if str(x).isdigit()]:
            await grant(db, chat_id, [int(file_id)])
            return True
        for unit in (meta or {}).get("folders") or []:  # an attached folder: the message itself is the grant
            if isinstance(unit, dict) and int(file_id) in {int(x) for x in unit.get("file_ids") or []
                                                           if str(x).isdigit()}:
                return True
    return False


async def grant(db: AsyncSession, chat_id: int, file_ids: Sequence[int]) -> bool:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        return False
    current = [int(x) for x in (chat.granted_file_ids or [])]
    for fid in file_ids:
        if int(fid) not in current:
            current.append(int(fid))
    chat.granted_file_ids = current[-MAX_GRANTS_PER_CHAT:]
    await db.commit()
    return True


# ------------------------------------------------------------------------------------------------ approvals
async def _continue_after(approval: Any) -> str | None:
    """Run the approval's continuation job (``payload["continue"]``) once its executor succeeded.

    core_api only continues approvals that stay "approved"; an executor marks them "executed", so the continuation
    is started here. Its idempotency key (``continue_key``) makes a second start (anywhere) a no-op."""
    follow = (approval.payload or {}).get("continue")
    if approval.job_id or not isinstance(follow, dict) or not follow.get("kind"):
        return None
    from app.services.queue import enqueue

    try:
        return await enqueue(str(follow["kind"]), follow.get("payload") or {}, title=str(follow.get("title") or ""),
                             chat_id=approval.chat_id, idempotency_key=continue_key(approval),
                             enforce_limit=False)
    except (ValueError, LookupError) as exc:  # unknown job kind
        logger.warning("approval %s: continuation not started: %s", approval.id, exc)
        return None


@approval_executor("files.grant")
async def _exec_grant(db: AsyncSession, approval: Any) -> dict[str, Any]:
    payload = approval.payload or {}
    file_id = int(payload.get("file_id") or 0)
    chat_id = int(payload.get("chat_id") or approval.chat_id or 0)
    row = await db.get(WorkspaceFile, file_id)
    if row is None or row.deleted:
        return {"ok": False, "error": "The file no longer exists."}
    name, path = row.name, row.path
    if not chat_id or not await grant(db, chat_id, [file_id]):
        return {"ok": False, "error": "The chat no longer exists."}
    await sync(None, "file", "grant", file_id, {"chat_id": chat_id})
    job = await _continue_after(approval)
    return {"ok": True, "file_id": file_id, "chat_id": chat_id, "name": name, "path": path, "continued": job}


@approval_executor("files.delete")
async def _exec_delete(db: AsyncSession, approval: Any) -> dict[str, Any]:
    from app.services import removals

    payload = approval.payload or {}
    ids = [int(i) for i in payload.get("ids") or [payload.get("file_id") or 0]]
    out = await removals.remove(db, removals.KINDS["file"], ids)
    if not out["deleted"]:
        return {**out, "ok": False, "error": "; ".join(out["failed"]) or "The file no longer exists."}
    job = await _continue_after(approval)
    return {**out, "file_id": ids[0], "recycle_bin": True, "continued": job}


@approval_executor("files.restore")
async def _exec_restore(db: AsyncSession, approval: Any) -> dict[str, Any]:
    payload = approval.payload or {}
    row = await db.get(WorkspaceFile, int(payload.get("file_id") or 0))
    if row is None or row.deleted:
        return {"ok": False, "error": "The file no longer exists."}
    row = await restore_version(db, row, int(payload.get("version_no") or 0), author="ai")
    job = await _continue_after(approval)
    return {"ok": True, "file_id": row.id, "version_count": row.version_count, "continued": job}


@approval_executor("files.purge")
async def _exec_purge(db: AsyncSession, approval: Any) -> dict[str, Any]:
    payload = approval.payload or {}
    if payload.get("all"):
        count = await purge(db, everything=True)
    else:
        count = await purge(db, ids=[int(i) for i in payload.get("file_ids") or []])
    return {"ok": True, "purged": count}


# ------------------------------------------------------------------------------------------------ integrity dialog
INTEGRITY_CHOICES: dict[str, set[str]] = {
    "moved": {"rearrange", "accept"},
    "changed": {"keep", "revert"},
    "missing": {"restore", "forget"},
    "unknown": {"file", "index", "quarantine"},
}
INTEGRITY_MODES: dict[str, dict[str, str]] = {
    "rearrange": {"moved": "rearrange", "changed": "keep", "missing": "restore", "unknown": "file"},
    "accept": {"moved": "accept", "changed": "keep", "missing": "forget", "unknown": "index"},
}


def _result(kind: str, path: str, status: str, message: str) -> dict[str, Any]:
    return {"kind": kind, "path": path, "status": status, "message": message}


async def _fix_moved(db: AsyncSession, item: dict[str, Any], choice: str) -> dict[str, Any]:
    row = await db.get(WorkspaceFile, item["file_id"])
    if row is None or row.deleted:
        return _result("moved", item["to"], "skipped", "No longer tracked.")
    current = ws.root() / item["to"]
    try:
        clean_to: str | None = ws.clean_rel(item["to"])
    except ws.PathRejected:
        clean_to = None
    if choice == "accept" and clean_to == item["to"] and ws.location_ok(row.category, clean_to):
        project = await _project_for_rel(db, clean_to)
        # A folder of a project that no longer exists is not a valid home: such files are filed instead (below).
        if not clean_to.startswith("projects/") or project is not None:
            st = await asyncio.to_thread(current.stat)
            row.path, row.name = clean_to, clean_to.rsplit("/", 1)[-1]
            row.project_id = project.id if project else None
            row.meta = {**(row.meta or {}), "mtime_ns": st.st_mtime_ns}
            await db.commit()
            return _result("moved", clean_to, "done", "Kept in its new place.")
    wanted = row.path if choice == "rearrange" else f"{ws.category_folder(row.category)}/{row.name}"
    if wanted.startswith("projects/") and await _project_for_rel(db, wanted) is None:
        wanted = f"{ws.category_folder(row.category)}/{row.name}"
    target = await unique_target(db, wanted, exclude_id=row.id)
    name = target.rsplit("/", 1)[-1]
    project = await _project_for_rel(db, target)

    def apply() -> None:
        row.path, row.name = target, name
        row.project_id = project.id if project else None

    await _journaled_move(db, row, current, target, apply)
    return _result("moved", target, "done", f"Moved back from {item['to']}.")


async def _fix_changed(db: AsyncSession, item: dict[str, Any], choice: str) -> tuple[dict[str, Any], int | None]:
    row = await db.get(WorkspaceFile, item["file_id"])
    if row is None or row.deleted:
        return _result("changed", item["path"], "skipped", "No longer tracked."), None
    path = ws.resolve(row.path)
    if choice == "revert":
        version = await _latest_blob_version(db, row.id)
        if version is None or version.sha256 != row.sha256:
            return _result("changed", row.path, "error", "No saved copy of the last version - choose “keep”."), None
        await _install_bytes(db, row, await read_version(version))
        return _result("changed", row.path, "done", f"Reverted to version {version.version_no}."), row.id
    # keep the new content as a new version - after the same checks as any new content
    size, sha, head = await asyncio.to_thread(_measure_path, path)

    def _inspect() -> str | None:
        with open(path, "rb") as fh:
            return inspect_content(row.name, head, size, fh)

    reason = await asyncio.to_thread(_inspect)
    await end_read_transaction(db)
    try:
        if reason:
            raise ContentRefused(reason)
        status = await scan_source(path=path)
    except (Infected, ContentRefused) as exc:
        signature = exc.signature if isinstance(exc, Infected) else None
        await quarantine_disk_file(db, path, signature=signature, source="integrity", reason=str(exc),
                                   encrypt=signature is not None)
        version = await _latest_blob_version(db, row.id)
        if version is not None and version.sha256 == row.sha256:
            await _install_bytes(db, row, await read_version(version))
            return _result("changed", row.path, "done", f"{exc} The new content was quarantined; the last saved "
                                                        "version was put back."), row.id
        await _mark_lost(db, row)
        return _result("changed", row.path, "done", f"{exc} The content was quarantined and the file moved to the "
                                                    "recycle bin."), None
    st = await asyncio.to_thread(path.stat)
    row.size, row.sha256, row.scan_status, row.indexed = size, sha, status, False
    row.meta = {**(row.meta or {}), "mtime_ns": st.st_mtime_ns}
    blob: Path | None = None
    try:
        _v, blob, pruned = await _add_version(db, row, sha=sha, size=size, author="system",
                                              note="Changed outside the app (kept)",
                                              content=lambda: path.read_bytes())
        await db.commit()
    except BaseException:
        with contextlib.suppress(Exception):
            await db.rollback()
        _unlink_quiet(blob)
        raise
    for old in pruned:
        _unlink_quiet(old)
    _drop_thumbs(row.id)
    return _result("changed", row.path, "done", "Kept the new content as a new version."), row.id


async def _mark_lost(db: AsyncSession, row: WorkspaceFile) -> None:
    """A tracked file whose content is gone: into the recycle bin (restorable from history if a copy exists)."""
    row.meta = {**(row.meta or {}), "original_path": row.path, "lost": True, "deleted_by": "integrity"}
    row.path = f"@recycle/{row.id}/{row.name}"[:600]
    row.deleted, row.deleted_at, row.trash_path = True, _now(), None
    await db.execute(delete(FileChunk).where(FileChunk.file_id == row.id))
    await db.commit()
    _drop_thumbs(row.id)


async def _fix_missing(db: AsyncSession, item: dict[str, Any], choice: str) -> tuple[dict[str, Any], int | None]:
    row = await db.get(WorkspaceFile, item["file_id"])
    if row is None or row.deleted:
        return _result("missing", item["path"], "skipped", "No longer tracked."), None
    if choice == "restore":
        version = await _latest_blob_version(db, row.id)
        if version is not None and version.sha256 == row.sha256:
            await _install_bytes(db, row, await read_version(version))
            return _result("missing", row.path, "done", f"Restored from version {version.version_no}."), row.id
    path = row.path
    await _mark_lost(db, row)
    note = "No saved copy existed - " if choice == "restore" else ""
    return _result("missing", path, "done", f"{note}Moved to the recycle bin (restorable while a saved copy "
                                            "exists)."), None


async def _fix_unknown(db: AsyncSession, item: dict[str, Any], choice: str) -> tuple[dict[str, Any], int | None]:
    rel = item["path"]
    current = ws.root() / rel
    if not current.is_file():
        return _result("unknown", rel, "skipped", "The file is gone."), None
    if choice == "quarantine":
        await quarantine_disk_file(db, current, signature=None, source="integrity", encrypt=False,
                                   reason="Moved out of the workspace by the file check.")
        return _result("unknown", rel, "done", "Moved out of the workspace (data/quarantine)."), None
    name = rel.rsplit("/", 1)[-1]
    safe = ws.safe_name(name)
    category = ws.category_for(safe)
    try:
        clean = ws.clean_rel(rel)
    except ws.PathRejected:
        clean = None
    folder = (clean or "").rpartition("/")[0]
    if clean == rel and safe == name and (choice == "index" or ws.location_ok(category, clean)):
        target = clean
    elif choice == "index" and folder and ws.location_ok(category, f"{folder}/{safe}"):
        target = await unique_target(db, f"{folder}/{safe}")
    else:
        target = await unique_target(db, f"{ws.category_folder(category)}/{safe}")
    if target != rel:
        await asyncio.to_thread(_move_noreplace, current, ws.resolve(target))
    try:
        row = await register_existing(db, target, origin="import", note="Added by the file check")
    except Infected as exc:
        await quarantine_disk_file(db, ws.resolve(target), signature=exc.signature, source="integrity")
        return _result("unknown", rel, "done", f"{exc} Quarantined."), None
    except ContentRefused as exc:
        await quarantine_disk_file(db, ws.resolve(target), signature=None, source="integrity", encrypt=False,
                                   reason=str(exc))
        return _result("unknown", rel, "done", f"Not allowed in the workspace ({exc}) - moved to data/quarantine."), \
            None
    moved = f" (filed into {target.rpartition('/')[0]}/)" if target != rel else ""
    return _result("unknown", target, "done", f"Virus-scanned and added{moved}."), row.id


async def resolve_integrity(db: AsyncSession, *, mode: str | None = None, choices: dict[str, str] | None = None,
                            user_id: int | None = None) -> dict[str, Any]:
    """Apply the user's decision from the /integrity dialog, then check again (the gate opens when nothing is left).

    ``mode`` "rearrange" (default) or "accept" picks defaults for every problem type; ``choices`` overrides them per
    type (moved: rearrange|accept, changed: keep|revert, missing: restore|forget, unknown: file|index|quarantine)."""
    plan = dict(INTEGRITY_MODES.get(mode or "rearrange", INTEGRITY_MODES["rearrange"]))
    for key, value in (choices or {}).items():
        if value in INTEGRITY_CHOICES.get(key, set()):
            plan[key] = value
    results: list[dict[str, Any]] = []
    reindex: list[int] = []
    async with ws.exclusive_lock():
        keep = await ws.recover_journals(db)
        report = await ws.scan_workspace(db, keep_internal=keep)
        steps: list[tuple[str, dict[str, Any]]] = [("moved", i) for i in report["moved"]]
        steps += [("changed", i) for i in report["changed"]] + [("missing", i) for i in report["missing"]]
        steps += [("unknown", i) for i in report["unknown"]]
        scanner_down = ""
        for kind, item in steps:
            path = item.get("to") or item.get("path") or ""
            needs_scan = ((kind == "changed" and plan["changed"] == "keep")
                          or (kind == "unknown" and plan["unknown"] != "quarantine"))
            if scanner_down and needs_scan:  # do not wait for the connect timeout once per file
                results.append(_result(kind, path, "error", scanner_down))
                continue
            try:
                if kind == "moved":
                    results.append(await _fix_moved(db, item, plan["moved"]))
                    continue
                fixer = {"changed": _fix_changed, "missing": _fix_missing, "unknown": _fix_unknown}[kind]
                result, file_id = await fixer(db, item, plan[kind])
                results.append(result)
                if file_id:
                    reindex.append(file_id)
            except ScanUnavailable as exc:
                with contextlib.suppress(Exception):
                    await db.rollback()
                scanner_down = str(exc)
                results.append(_result(kind, path, "error", scanner_down))
            except (FileOpError, ws.PathRejected, OSError, FileExistsError) as exc:
                with contextlib.suppress(Exception):
                    await db.rollback()
                results.append(_result(kind, path, "error", str(exc) or exc.__class__.__name__))
        if report["managed"]:
            managed = await register_managed(db, report["managed"])
            results += [{"kind": "managed", "path": r["path"], "status": r["status"],
                         "message": r.get("reason") or r["status"]} for r in managed]
        final = await ws.scan_workspace(db, keep_internal=keep)
    public = ws.set_integrity(final)
    await queue_index(reindex, user_id=user_id, force=True)
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        await audit("integrity.resolve", mode or "custom", {"plan": plan, "done": sum(r["status"] == "done"
                                                                                       for r in results),
                                                            "errors": sum(r["status"] == "error" for r in results)})
    await sync(user_id, "integrity", "update", None, {"blocked": public["blocked"]})
    await sync(user_id, "file", "bulk", None, {"integrity": True})
    return {"ok": not public["blocked"], "blocked": public["blocked"], "plan": plan, "results": results,
            "report": public}


async def run_check(db: AsyncSession, *, user_id: int | None = None) -> dict[str, Any]:
    """Re-run the integrity check now (POST /api/integrity/recheck)."""
    public = await ws.startup_integrity_check(db)
    await sync(user_id, "integrity", "update", None, {"blocked": public["blocked"]})
    return public


# ------------------------------------------------------------------------------------------------ projects
async def remove_project_folder(slug: str, folder: Path, *, to_recycle_bin: bool) -> dict[str, Any]:
    """Project deletion: the folder goes to the recycle bin (``to_recycle_bin``) or to data/removed-projects (kept).

    The rows follow: recycle-bin entries (restorable per file) or, when kept outside the app, removed from the
    file list (with their version history)."""
    prefix = f"projects/{slug}/"
    async with ws.shared_lock(), get_sessionmaker()() as db:
        rows = list((await db.execute(select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False),
                                                                  WorkspaceFile.path.startswith(prefix)))).scalars())
        if not await asyncio.to_thread(folder.exists):  # nothing on disk: only stale rows to tidy up
            for row in rows:
                if to_recycle_bin:
                    await _mark_lost(db, row)
                else:
                    await db.delete(row)
            await db.commit()
            return {"files": "none"}
        stamp = int(time.time())
        if to_recycle_bin:
            destination = ws.trash_root() / f"project-{slug}-{stamp}"
            result = {"files": "moved to the recycle bin", "path": str(destination)}
        else:
            destination = ws.removed_projects_root() / f"{slug}-{stamp}"
            result = {"files": "kept", "path": str(destination)}
        journal = ws.Journal()
        journal.state = "committing"
        journal.ops = [{"kind": "dir", "src": ws.data_rel(folder), "dst": ws.data_rel(destination),
                        "file_ids": [r.id for r in rows], "prefix": prefix}]
        journal.begin()
        ids = [r.id for r in rows]
        try:
            await asyncio.to_thread(shutil.move, str(folder), str(destination))
            for row in rows:
                if to_recycle_bin:
                    sub = row.path[len(prefix):]
                    row.meta = {**(row.meta or {}), "original_path": row.path, "deleted_by": "project"}
                    row.path = f"@recycle/{row.id}/{row.name}"[:600]
                    row.deleted, row.deleted_at = True, _now()
                    row.trash_path = f"project-{slug}-{stamp}/{sub}"
                else:
                    await db.delete(row)
            if ids:
                await db.execute(delete(FileChunk).where(FileChunk.file_id.in_(ids)))
            await db.commit()
        except BaseException:
            await _undo(db, journal)
            raise
        journal.discard()
    if not to_recycle_bin:
        for fid in ids:
            await asyncio.to_thread(_unlink_quiet, ws.versions_root() / str(fid))
    for fid in ids:
        _drop_thumbs(fid)
    await sync(None, "file", "bulk", None, {"project": slug})
    return result


# ------------------------------------------------------------------------------------------------ usage
async def usage(db: AsyncSession) -> dict[str, Any]:
    """Disk usage by category (from the database, fast) + versions, recycle bin, quarantine and free space."""
    per_category = {cat: {"files": int(n), "bytes": int(b or 0)} for cat, n, b in (await db.execute(
        select(WorkspaceFile.category, func.count(), func.sum(WorkspaceFile.size))
        .where(WorkspaceFile.deleted.is_(False)).group_by(WorkspaceFile.category))).all()}
    projects = (await db.execute(select(func.count(), func.sum(WorkspaceFile.size)).where(
        WorkspaceFile.deleted.is_(False), WorkspaceFile.path.startswith("projects/")))).one()
    versions = (await db.execute(select(func.count(), func.sum(FileVersion.size))
                                 .where(FileVersion.blob_path != ""))).one()
    recycle = (await db.execute(select(func.count(), func.sum(WorkspaceFile.size)).where(
        WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined"))).one()
    quarantine = (await db.execute(select(func.count()).select_from(WorkspaceFile)
                                   .where(WorkspaceFile.scan_status == "quarantined"))).scalar_one()
    try:
        disk = shutil.disk_usage(ws.root())
        free = {"total": disk.total, "used": disk.used, "free": disk.free}
    except OSError:
        free = {"total": 0, "used": 0, "free": 0}
    total_files = sum(v["files"] for v in per_category.values())
    return {
        "categories": per_category,
        "files": total_files,
        "bytes": sum(v["bytes"] for v in per_category.values()),
        "projects": {"files": int(projects[0] or 0), "bytes": int(projects[1] or 0)},
        "versions": {"count": int(versions[0] or 0), "bytes": int(versions[1] or 0)},
        "recycle": {"files": int(recycle[0] or 0), "bytes": int(recycle[1] or 0)},
        "quarantine": int(quarantine or 0),
        "disk": free,
        "limits": {"workspace_files": LIMITS["workspace_files"], "file_mb": max_file_bytes() // (1024 * 1024),
                   "versions_per_file": LIMITS["versions_per_file"], "recycle_days": LIMITS["recycle_days"],
                   "folder_upload_files": LIMITS["folder_upload_files"]},
    }


# ------------------------------------------------------------------------------------------------ folders
#: What "New ..." in a folder of the Files page can make: kind -> (category of the new file, its extension).
#: A kind is offered only where a file of that category may live (:func:`app.services.workspace.location_ok`).
NEW_KINDS: dict[str, tuple[str, str]] = {
    "doc": ("documents", "edoc"), "markdown": ("documents", "md"), "sheet": ("spreadsheets", "esheet"),
    "slides": ("presentations", "eslides"), "text": ("text", "txt"), "code": ("code", "py"),
    "image": ("images", "png"), "music": ("music", "mp3"),
}
_SUB_FOLDERS = frozenset({"category-sub", "project-sub", "app-sub"})
_FOLDER_SCAN_MAX = 5000  # directory entries looked at before a folder counts as "holds files"


def folder_kind(rel: str) -> str:
    """root | category | category-sub | projects | project | project-sub | app | app-sub | unknown."""
    if not rel:
        return "root"
    parts = rel.split("/")
    top = parts[0]
    if top == "projects":
        return "projects" if len(parts) == 1 else "project" if len(parts) == 2 else "project-sub"
    if top in ws.MANAGED_DIRS:
        return "app" if len(parts) == 1 else "app-sub"
    if top in ws.CATEGORIES or top == "other":
        return "category" if len(parts) == 1 else "category-sub"
    return "unknown"


def folder_rules(rel: str) -> dict[str, Any]:
    """What the Files page may do in a folder ("" = the workspace root): the single source of its folder-aware
    right-click menus. Raises ``ws.PathRejected`` for an invalid path.

    ``new``: the :data:`NEW_KINDS` that may be created there (each file category keeps to its own folder, project
    folders mix, app folders are filled by Elvin's own features); ``accepts``: ``"*"`` or the categories a file may
    have to be uploaded, moved or pasted into it (at the root every file goes to its category folder);
    ``new_folder`` / ``upload`` / ``rename`` / ``delete``: allowed or not, with the reason in ``why``."""
    rel = ws.clean_rel(rel) if rel else ""
    kind = folder_kind(rel)
    top = rel.split("/", 1)[0]
    why: dict[str, str] = {}
    if kind in ("root", "project", "project-sub"):
        new, accepts = list(NEW_KINDS), "*"
    elif kind in ("category", "category-sub"):
        new = [k for k, (cat, ext) in NEW_KINDS.items() if ws.location_ok(cat, f"{rel}/new.{ext}")]
        accepts = [top]
    elif kind in ("app", "app-sub"):
        new, accepts = [], "*"
        why["new"] = "App folders are filled by Elvin's own features (downloads, screenshots, voices, backgrounds)."
    else:
        new, accepts = [], []
        why["new"] = "Nothing can be created here."
    new_folder = kind in ("category", "category-sub", "project", "project-sub")
    if not new_folder:
        why["new_folder"] = {
            "root": "The workspace root holds the fixed category folders - open one of them (or a project) first.",
            "projects": "New projects are made on the Projects page.",
        }.get(kind, why.get("new", "A folder cannot be created here."))
    sub = kind in _SUB_FOLDERS
    if not sub:
        fixed = "Rename or delete the project on the Projects page." if kind == "project" \
            else "Top-level folders are fixed - only the folders inside them can be renamed or deleted."
        why["rename"] = why["delete"] = fixed
    upload = kind not in ("projects", "unknown")
    if not upload:
        why["upload"] = "Open a project to upload into it."
    return {"path": rel, "kind": kind, "category": top if kind in ("category", "category-sub") else None,
            "new": new, "accepts": accepts, "new_folder": new_folder, "upload": upload, "rename": sub,
            "delete": sub, "why": why}


def _folder_name(name: str) -> str:
    """A new folder name from user input (one path component) or FileOpError."""
    raw = str(name or "").strip()
    if "/" in raw or "\\" in raw:
        raise FileOpError("A folder name cannot contain / or \\.")
    clean = ws.safe_name(raw, fallback="", max_len=80)
    if not clean:
        raise FileOpError("Give the folder a name.")
    if clean.startswith(".") or clean.lower() in {n.lower() for n in ws.SKIP_DIR_NAMES}:
        raise FileOpError("Names that start with a dot and tool folders (.git, node_modules ...) are not allowed.")
    return clean


async def _prefix_taken(db: AsyncSession, rel: str) -> bool:
    """Any workspace file whose path lies under ``rel`` (case-insensitive)?"""
    stmt = select(WorkspaceFile.id).where(WorkspaceFile.deleted.is_(False),
                                          func.lower(WorkspaceFile.path).startswith(rel.lower() + "/", autoescape=True))
    return (await db.execute(stmt.limit(1))).scalar() is not None


def _holds_files(path: Path) -> bool:
    """True when a folder (or any folder below it) holds a file, a link or a tool folder."""
    seen = 0
    for dirpath, dirnames, filenames in os.walk(path):
        if any(not ws.is_junk_name(n) for n in filenames) or any(d in ws.SKIP_DIR_NAMES for d in dirnames):
            return True
        if any(os.path.islink(os.path.join(dirpath, d)) for d in dirnames):
            return True
        seen += len(dirnames) + 1
        if seen > _FOLDER_SCAN_MAX:
            return True
    return False


def empty_subfolders(rel: str, skip: Iterable[str] = ()) -> list[str]:
    """Names of the sub-folders of ``rel`` on disk that hold no file yet (made with "New folder"); folders in
    ``skip`` (already listed from the database) and hidden, tool and internal folders are left out."""
    try:
        folder = ws.resolve(rel)
        entries = list(os.scandir(folder))
    except (ws.PathRejected, OSError):
        return []
    known = {s.lower() for s in skip}
    names: list[str] = []
    for entry in entries:
        name = entry.name
        if name.lower() in known or name.startswith(".") or name in ws.SKIP_DIR_NAMES or ws.is_internal_name(name):
            continue
        try:
            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)() \
                    or not entry.is_dir(follow_symlinks=False):
                continue
            if not _holds_files(Path(entry.path)):
                names.append(name)
        except OSError:
            continue
    return sorted(names, key=str.lower)[:200]


async def create_folder(db: AsyncSession, parent: str, name: str, *, user_id: int | None = None) -> str:
    """Make an empty folder ("New folder" in the Files page) inside a category folder or a project folder. An empty
    folder is listed from disk (:func:`empty_subfolders`) until it holds files. Returns its workspace path."""
    ensure_unblocked()
    parent = ws.clean_rel(parent)
    rules = folder_rules(parent)
    if not rules["new_folder"]:
        raise FileOpError(rules["why"]["new_folder"])
    if parent.startswith("projects/") and await _project_for_rel(db, parent) is None:
        raise NotFound("That project folder does not exist.")
    clean = _folder_name(name)
    rel = ws.clean_rel(f"{parent}/{clean}")
    target = ws.resolve(rel)
    if not ws.abs_path_ok(target / ("x" * 40)):
        raise FileOpError("The folder path is too long - use a shorter name.")
    async with ws.shared_lock():
        if await asyncio.to_thread(target.exists) or await _prefix_taken(db, rel):
            raise FileOpError(f"“{clean}” already exists here.", 409)
        await end_read_transaction(db)
        await asyncio.to_thread(target.mkdir, parents=True)
    await sync(user_id, "file", "folder", None, {"path": rel, "action": "create"})
    return rel


def _unmanaged_files(folder: Path, known: set[str]) -> int:
    """Files (and links / tool folders) below ``folder`` that are not workspace files of the database - e.g. the
    code of a coding project, which keeps its own history. Such folders are not renamed or deleted here."""
    base = ws.root()
    count = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        count += sum(1 for d in dirnames if d in ws.SKIP_DIR_NAMES or os.path.islink(os.path.join(dirpath, d)))
        for name in filenames:
            if ws.is_junk_name(name):
                continue
            path = Path(dirpath) / name
            if path.is_symlink() or path.relative_to(base).as_posix() not in known:
                count += 1
    return count


def _rename_dir(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(str(dst))
    try:
        os.rename(src, dst)
    except OSError as exc:
        if getattr(exc, "errno", None) != 18:  # 18 = EXDEV (another drive): copy + delete instead
            raise
        shutil.move(str(src), str(dst))


async def _move_folder(db: AsyncSession, rel: str, *, new_rel: str | None, user_id: int | None) -> dict[str, Any]:
    """Rename a folder (``new_rel``) or move it into the recycle bin (``new_rel=None``) in one journaled step:
    the folder is moved on disk and every file row follows in the same database commit (each recycle-bin entry
    stays restorable on its own). Refused while the folder holds files the database does not know."""
    ensure_unblocked()
    prefix = rel + "/"
    src = ws.resolve(rel)
    query = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False),
                                        WorkspaceFile.path.startswith(prefix, autoescape=True))
    async with ws.shared_lock():
        rows = list((await db.execute(query)).scalars())
        await end_read_transaction(db)
        if not await asyncio.to_thread(src.is_dir):
            if rows:
                raise FileOpError("The folder is missing on disk - run the file check (/integrity).", 409)
            raise NotFound("That folder does not exist.")
        stray = await asyncio.to_thread(_unmanaged_files, src, {r.path for r in rows})
        if stray:
            raise FileOpError(f"“{rel}” holds {stray} file(s) the Files page does not manage (for example the code of "
                              "a coding project) - change it where those files belong.", 409)
        if new_rel is None and not rows:  # nothing to keep in the recycle bin: an empty folder is simply removed
            await asyncio.to_thread(shutil.rmtree, src)
            await sync(user_id, "file", "bulk", None, {"folder": rel, "to": None, "deleted": True})
            return {"path": rel, "files": 0}
        if new_rel is not None:
            dst = ws.resolve(new_rel)
            if await asyncio.to_thread(dst.exists) or await _prefix_taken(db, new_rel):
                raise FileOpError(f"“{new_rel.rsplit('/', 1)[-1]}” already exists here.", 409)
            for row in rows:
                new_path = f"{new_rel}/{row.path[len(prefix):]}"
                if len(new_path) > ws.MAX_REL_PATH or not ws.abs_path_ok(ws.root() / new_path):
                    raise FileOpError("A path would become too long - use a shorter name.")
        else:
            dst = ws.trash_root() / f"folder-{uuid.uuid4().hex[:8]}-{int(time.time())}"
        ids = [r.id for r in rows]
        async with file_locks(ids):
            rows = list((await db.execute(query.with_for_update().execution_options(populate_existing=True)))
                        .scalars())
            if sorted(r.id for r in rows) != sorted(ids):
                await db.rollback()
                raise FileOpError("The folder changed meanwhile - try again.", 409)
            journal = ws.Journal()
            journal.state = "committing"  # the database decides: rows moved away from ``prefix`` <=> committed
            journal.ops = [{"kind": "dir", "src": ws.data_rel(src), "dst": ws.data_rel(dst), "file_ids": ids,
                            "prefix": prefix}]
            journal.begin()
            try:
                try:
                    await asyncio.to_thread(_rename_dir, src, dst)
                except PermissionError as exc:
                    raise FileOpError("A file in this folder is open in another program - close it and try again.",
                                      409) from exc
                now = _now()
                for row in rows:
                    sub = row.path[len(prefix):]
                    meta = dict(row.meta or {})
                    if new_rel is not None:
                        row.path = f"{new_rel}/{sub}"
                        root_folder = meta.get("folder_root")
                        if isinstance(root_folder, str) and (root_folder == rel or root_folder.startswith(prefix)):
                            meta["folder_root"] = new_rel + root_folder[len(rel):]
                        row.meta = meta
                    else:
                        row.meta = {**meta, "original_path": row.path, "deleted_by": "folder"}
                        row.path = f"@recycle/{row.id}/{row.name}"[:600]
                        row.deleted, row.deleted_at = True, now
                        row.trash_path = f"{dst.name}/{sub}"
                if new_rel is None and ids:
                    await db.execute(delete(FileChunk).where(FileChunk.file_id.in_(ids)))
                await db.commit()
            except BaseException:
                await _undo(db, journal)
                raise
            journal.discard()
    if new_rel is None:
        for fid in ids:
            _drop_thumbs(fid)
    await sync(user_id, "file", "bulk", None, {"folder": rel, "to": new_rel, "deleted": new_rel is None})
    with contextlib.suppress(Exception):
        from app.services.notifications import audit

        if new_rel is None:
            await audit("files.folder_delete", rel, {"files": len(ids)})
        else:
            await audit("files.folder_rename", f"{rel} -> {new_rel}", {"files": len(ids)})
    return {"path": new_rel or rel, "files": len(ids)}


async def rename_folder(db: AsyncSession, folder: str, name: str, *, user_id: int | None = None) -> dict[str, Any]:
    """Rename a folder inside a category, project or app folder (its files keep their names and versions)."""
    rel = ws.clean_rel(folder)
    rules = folder_rules(rel)
    if not rules["rename"]:
        raise FileOpError(rules["why"]["rename"])
    clean = _folder_name(name)
    new_rel = ws.clean_rel(f"{rel.rpartition('/')[0]}/{clean}")
    if new_rel == rel:
        return {"path": rel, "files": 0}
    if new_rel.lower() == rel.lower():
        raise FileOpError("The new name only changes upper/lower case - choose another name.")
    return await _move_folder(db, rel, new_rel=new_rel, user_id=user_id)


async def trash_folder(db: AsyncSession, folder: str, *, user_id: int | None = None) -> dict[str, Any]:
    """Delete a folder: it goes to the recycle bin with every file in it (the page asks for confirmation first;
    each file can be restored on its own, back into this folder)."""
    rel = ws.clean_rel(folder)
    rules = folder_rules(rel)
    if not rules["delete"]:
        raise FileOpError(rules["why"]["delete"])
    return {**await _move_folder(db, rel, new_rel=None, user_id=user_id), "recycle_bin": True}
