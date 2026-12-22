"""Workspace files for the insights tools: access checks, uploads, generated files, images and PDF pages.

* AI access (tools inside a chat) is limited to files the user granted to that chat (``Chat.granted_file_ids``,
  confirmed in the preview dialog); pages act on the file the user picked themselves.
* Paths only via ``app.services.workspace.resolve`` (no traversal / symlink escapes); quarantined files are refused.
* Uploads: extension allow-list per purpose, magic bytes, size limit, ClamAV scan (fail closed), unique name in the
  category folder, a ``WorkspaceFile`` row and a live ``file`` sync.
* Generated files (receipt spreadsheets) go through the ``files.create`` tool when the files module registered it,
  else they are written here (scanned when ClamAV is enabled) - all-or-nothing: written only when complete.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import logging
import mimetypes
import os
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.models.chat import Chat
from app.models.files import WorkspaceFile
from app.services import workspace
from app.services.insights.common import iso, one_line

logger = logging.getLogger(__name__)

SHEET_EXT = {"xlsx", "csv", "tsv"}  # macro workbooks (.xlsm) are refused by the file policy
IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "gif"}
PDF_EXT = {"pdf"}
PURPOSES: dict[str, set[str]] = {
    "sheet": SHEET_EXT,
    "image": IMAGE_EXT | PDF_EXT,
    "drawing": IMAGE_EXT | PDF_EXT,
    "receipt": IMAGE_EXT | PDF_EXT,
}
MAX_IMAGE_PIXELS = 80_000_000


class FileAccessError(PermissionError):
    pass


class UploadRefused(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def file_dict(wf: WorkspaceFile) -> dict[str, Any]:
    return {"id": wf.id, "name": wf.name, "path": wf.path, "category": wf.category, "size": wf.size,
            "mime": wf.mime, "ext": ext_of(wf.name), "scan_status": wf.scan_status, "origin": wf.origin,
            "created_at": iso(wf.created_at), "updated_at": iso(wf.updated_at),
            "download_url": f"/api/data/files/{wf.id}/download"}


async def list_files(db: AsyncSession, purpose: str, *, q: str = "", offset: int = 0,
                     limit: int = 30) -> tuple[list[WorkspaceFile], bool]:
    exts = PURPOSES.get(purpose)
    if exts is None:
        raise ValueError("unknown purpose")
    name = func.lower(WorkspaceFile.name)
    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False),
                                       or_(*[name.like(f"%.{e}") for e in sorted(exts)]))
    q = one_line(q, 100).replace("%", "").replace("_", "")
    if q:
        stmt = stmt.where(WorkspaceFile.name.ilike(f"%{q}%"))
    rows = (await db.execute(stmt.order_by(WorkspaceFile.updated_at.desc(), WorkspaceFile.id.desc())
                             .offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def get_file(db: AsyncSession, file_id: int, *, chat_id: int | None = None,
                   purpose: str | None = None) -> tuple[WorkspaceFile, Path]:
    """The workspace file + its absolute path, after every access check (grant, quarantine, type, size)."""
    wf = await db.get(WorkspaceFile, int(file_id))
    if wf is None or wf.deleted:
        raise LookupError(f"file #{file_id} not found")
    if chat_id is not None:
        chat = await db.get(Chat, chat_id)
        granted = {int(x) for x in ((chat.granted_file_ids if chat else None) or []) if str(x).isdigit()}
        if wf.id not in granted:
            raise FileAccessError(f"'{wf.name}' has not been granted to this chat - ask for access first "
                                  "(files.request_access): the user confirms the file in a preview dialog.")
    if (wf.scan_status or "").lower() in ("quarantined", "infected"):
        raise FileAccessError(f"'{wf.name}' is quarantined by the virus scanner and cannot be opened")
    if purpose and ext_of(wf.name) not in PURPOSES[purpose]:
        allowed = ", ".join(sorted(PURPOSES[purpose]))
        raise ValueError(f"'{wf.name}' is not a supported file for this tool (allowed: {allowed})")
    try:
        path = workspace.resolve(wf.path)
    except workspace.PathRejected as exc:
        raise FileAccessError(f"refused path: {exc}") from exc
    if not path.is_file():
        raise LookupError(f"'{wf.name}' is missing from the workspace folder")
    if path.stat().st_size > LIMITS["file_mb"] * 1024 * 1024:
        raise ValueError(f"'{wf.name}' is larger than {LIMITS['file_mb']} MB")
    return wf, path


async def granted_files(db: AsyncSession, chat_id: int | None, purpose: str) -> list[WorkspaceFile]:
    """Files granted to a chat that suit ``purpose`` (newest first) - lets skills find "the attached sheet"."""
    if not chat_id:
        return []
    chat = await db.get(Chat, chat_id)
    ids = [int(x) for x in ((chat.granted_file_ids if chat else None) or []) if str(x).isdigit()]
    if not ids:
        return []
    rows = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(ids[-200:]),
                                                         WorkspaceFile.deleted.is_(False))
                             .order_by(WorkspaceFile.updated_at.desc(), WorkspaceFile.id.desc()))).scalars().all()
    return [r for r in rows if ext_of(r.name) in PURPOSES[purpose]]


# ----------------------------------------------------------------------------- images / PDFs
def _open_image(data: bytes, max_side: int) -> Any:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    img = Image.open(io.BytesIO(data))
    img.load()
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        background = Image.new("RGB", img.size, "white")
        if img.mode in ("RGBA", "LA") or "transparency" in img.info:
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        else:
            img = img.convert("RGB")
    elif img.mode == "L":
        img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    return img


def load_images(path: Path, *, max_pages: int = 3, max_side: int = 1600) -> list[Any]:
    """PIL images of an image file or of the first PDF pages (rendered with pypdfium2 when installed, else the
    images embedded in the PDF). Raises ValueError when nothing could be read."""
    ext = path.suffix.lower().lstrip(".")
    if ext in IMAGE_EXT:
        try:
            return [_open_image(path.read_bytes(), max_side)]
        except Exception as exc:
            raise ValueError(f"cannot read the image: {exc}") from exc
    if ext != "pdf":
        raise ValueError(f"unsupported file type .{ext}")
    images: list[Any] = []
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        try:
            for i in range(min(len(pdf), max_pages)):
                page = pdf[i]
                width, height = page.get_size()
                scale = max(0.5, min(4.0, max_side / max(width, height, 1)))
                pil = page.render(scale=scale).to_pil().convert("RGB")
                pil.thumbnail((max_side, max_side))
                images.append(pil)
        finally:
            pdf.close()
    except ImportError:
        images = []
    except Exception as exc:  # noqa: BLE001 - PIL raises many types
        logger.info("pdfium could not render %s: %s", path.name, exc)
        images = []
    if images:
        return images
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        for page in reader.pages[:max_pages]:
            for embedded in page.images[:2]:
                try:
                    images.append(_open_image(embedded.data, max_side))
                except Exception as exc:  # noqa: BLE001 - PIL raises many types; skip images it cannot decode
                    logger.debug("skipping an embedded PDF image: %s", exc)
    except Exception as exc:
        raise ValueError(f"cannot read the PDF: {exc}") from exc
    if not images:
        raise ValueError("no page image could be produced from this PDF (install pypdfium2 to render vector "
                         "drawings)")
    return images


def pdf_text(path: Path, max_pages: int = 5, limit: int = 6000) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        text = "\n".join((page.extract_text() or "") for page in reader.pages[:max_pages])
    except Exception:  # noqa: BLE001 - pypdf raises many types; no text
        return ""
    return text.strip()[:limit]


def image_data_url(img: Any, *, prefer_png: bool = True) -> str:
    buf = io.BytesIO()
    if prefer_png:
        img.save(buf, "PNG", optimize=True)
        if buf.tell() <= 1_500_000:
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


# ----------------------------------------------------------------------------- uploads / generated files
def _magic_ok(head: bytes, ext: str) -> bool:
    from app.services.storage import sniff_matches_extension

    if ext in ("xlsx", "xlsm"):
        return head.startswith(b"PK\x03\x04")
    if ext in ("csv", "tsv"):
        return sniff_matches_extension(head[:4096], "csv")
    if ext == "bmp":
        return head.startswith(b"BM")
    return sniff_matches_extension(head, ext)


async def _scan(data: bytes, *, fail_closed: bool) -> str:
    """ClamAV verdict for in-memory bytes: "clean" / "unscanned"; raises UploadRefused for malware or (when
    ``fail_closed``) an unreachable scanner."""
    settings = get_settings()
    if not settings.CLAMAV_ENABLED:
        return "unscanned"
    from app.services.clamav import ClamAVError, ClamAVUnavailable, get_clamav

    try:
        result = await get_clamav().scan_bytes(data)
    except ClamAVUnavailable as exc:
        if fail_closed and not settings.CLAMAV_FAIL_OPEN:
            raise UploadRefused("The virus scanner is unavailable - the file was not accepted. Try again later.",
                                503) from exc
        return "unscanned"
    except ClamAVError as exc:
        raise UploadRefused("The file could not be virus-scanned (too large or unreadable).", 422) from exc
    if result.infected:
        raise UploadRefused(f"Malware detected ({result.signature}) - the file was rejected.", 422)
    return "clean"


def _unique_rel(folder: str, name: str) -> str:
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    stem = stem[:120] or "file"
    candidate = f"{folder}/{stem}{'.' + ext if ext else ''}"
    n = 1
    while workspace.resolve(candidate).exists():
        n += 1
        candidate = f"{folder}/{stem}-{n}{'.' + ext if ext else ''}"
    return candidate


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".elvin-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


async def _register(db: AsyncSession, name: str, data: bytes, *, origin: str, scan_status: str,
                    meta: dict[str, Any]) -> WorkspaceFile:
    from app.services.storage import clean_filename

    clean = clean_filename(name).replace(" ", "-")
    category = workspace.category_for(clean)
    folder = category if category in workspace.CATEGORIES else "other"
    workspace.ensure_layout()
    rel = workspace.clean_rel(_unique_rel(folder, clean))
    path = workspace.resolve(rel)
    await asyncio.to_thread(_write_atomic, path, data)
    wf = WorkspaceFile(path=rel, name=path.name, category=category,
                       mime=mimetypes.guess_type(path.name)[0] or "application/octet-stream", size=len(data),
                       sha256=hashlib.sha256(data).hexdigest(), origin=origin, scan_status=scan_status, meta=meta)
    db.add(wf)
    await db.flush()
    return wf


def _file_ops() -> Any:
    """The files module's write pipeline (type policy, ClamAV, journaled write, versions, indexing), if present."""
    try:
        from app.services import file_ops
    except ImportError:  # pragma: no cover - the files module is part of the app
        return None
    return file_ops if hasattr(file_ops, "create_file") else None


async def save_upload(db: AsyncSession, filename: str, data: bytes, purpose: str, *,
                      user_id: int | None = None) -> WorkspaceFile:
    """Validate, scan and store an upload in the workspace. Uses the files module's pipeline (journaled write,
    version 1, ClamAV fail-closed, type policy, indexing) - the row is committed when this returns."""
    from app.services.storage import clean_filename

    if purpose not in PURPOSES:
        raise UploadRefused("unknown upload purpose")
    name = clean_filename(filename)
    ext = ext_of(name)
    if ext not in PURPOSES[purpose]:
        raise UploadRefused(f"'.{ext or '?'}' files are not accepted here (allowed: "
                            f"{', '.join(sorted(PURPOSES[purpose]))})")
    if not data:
        raise UploadRefused("the file is empty")
    if len(data) > LIMITS["file_mb"] * 1024 * 1024:
        raise UploadRefused(f"the file is larger than {LIMITS['file_mb']} MB", 413)
    if not _magic_ok(data[:4096], ext):
        raise UploadRefused(f"the content does not look like a .{ext} file")
    ops = _file_ops()
    if ops is not None:
        try:
            return await ops.create_file(db, name=name, data=data, done=True, origin="upload", author="user",
                                         note=f"Uploaded for {purpose} analysis",
                                         meta={"uploaded_via": "insights", "purpose": purpose}, user_id=user_id)
        except ops.FileOpError as exc:
            raise UploadRefused(str(exc), getattr(exc, "status", 400)) from exc
    scan_status = await _scan(data, fail_closed=True)
    try:
        row = await _register(db, name, data, origin="upload", scan_status=scan_status,
                              meta={"uploaded_via": "insights", "purpose": purpose})
    except workspace.PathRejected as exc:
        raise UploadRefused(f"invalid file name: {exc}") from exc
    await db.commit()
    return row


async def store_generated(db: AsyncSession, name: str, data: bytes, *, tool_ctx: Any = None,
                          meta: dict[str, Any] | None = None, user_id: int | None = None,
                          note: str = "Created by Elvin") -> WorkspaceFile:
    """Save a file the AI produced (complete content only, ``done=True``) through the files module's pipeline
    (scanned, versioned, journaled, indexed). Returns the committed WorkspaceFile row."""
    ops = _file_ops()
    if ops is not None:
        try:
            return await ops.create_file(db, name=name, data=data, done=True, origin="ai", author="ai", note=note,
                                         meta=meta or {}, user_id=user_id)
        except ops.FileOpError as exc:
            raise RuntimeError(f"the spreadsheet could not be saved: {exc}") from exc
    scan_status = await _scan(data, fail_closed=False)
    row = await _register(db, name, data, origin="ai", scan_status=scan_status, meta=meta or {})
    await db.commit()
    return row
