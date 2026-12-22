"""Photo editor back end: the image viewer's "Save as new version" / "Save as a copy" (js/core/photo-viewer.js).

* ``GET  /api/photo-editor/source?url=<same-site path>`` - which workspace file an image on the page shows
  (``/files/{id}/preview|download``, ``/api/files/{id}/thumb``, ``/api/files/{id}/versions/{n}/download``,
  ``/api/media/items/{id}/file|thumb``) -> ``{file_id, name, size, mime, versionable, ...}``; 404 when it is not
  an active file (unknown, in the recycle bin, quarantined).
* ``POST /api/photo-editor/save`` (multipart: ``image``, ``mode`` = version|copy, ``file_id``, optional
  ``base_sha256`` and ``name``) - the edited picture, made in the browser on a canvas.

Every upload is decoded with Pillow (PNG, JPEG and WebP only - the bytes decide, not the name or the browser's
type), checked against ``LIMIT_PHOTO_EDIT_MB`` / ``LIMIT_PHOTO_EDIT_MAX_SIDE_PX`` / ``LIMIT_PHOTO_EDIT_MAX_MEGAPIXELS``
and re-encoded from its pixels, so EXIF/GPS, XMP, text chunks and colour profiles are dropped. The result goes
through the files service like any other write: virus scan (fail closed), the workspace file cap, the size cap,
the version history (``versions_per_file``) and a ``file`` sync event for every device. Auth, CSRF and the
double-submit guard (``X-Idempotency-Key``) are the app's global ones.
"""

from __future__ import annotations

import asyncio
import io
import re
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from PIL import Image, UnidentifiedImageError
from sqlalchemy import func, select
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.core.limits import LIMITS
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.services import file_ops
from app.services import workspace as ws
from app.services.realtime import sync

router = APIRouter(tags=["photo-editor"])

#: Pillow format -> the extension a saved copy gets.
FORMATS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}
#: A file's extension -> the format its new version is written in (an edit never changes a file's type).
EXT_FORMAT = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "jfif": "JPEG", "webp": "WEBP"}
#: Where "Save as a copy" puts the edited picture (a sub-folder of the images category folder).
COPY_FOLDER = "images/Edited images"
MODES = ("version", "copy")
_SOURCES = (
    (re.compile(r"^/files/(\d{1,12})/(?:preview|download)/?$"), "file"),
    (re.compile(r"^/api/files/(\d{1,12})/(?:thumb|text)/?$"), "file"),
    (re.compile(r"^/api/files/(\d{1,12})/versions/\d{1,9}/download/?$"), "file"),
    (re.compile(r"^/api/media/items/(\d{1,12})/(?:file|thumb)/?$"), "media"),
)


def max_bytes() -> int:
    """The edited picture's byte cap: LIMIT_PHOTO_EDIT_MB, never above the workspace's own file cap."""
    return min(int(LIMITS["photo_edit_mb"]) * 1024 * 1024, file_ops.max_file_bytes())


async def _active(db: Any, file_id: int) -> WorkspaceFile:
    row = await db.get(WorkspaceFile, file_id)
    if row is None or row.deleted or row.scan_status == "quarantined":
        raise HTTPException(404, "file not found")
    return row


def _source_ref(url: str) -> tuple[str, int] | None:
    """("file"|"media", id) for a same-site image URL of a workspace file, else None (other sites, data: URLs)."""
    raw = (url or "").strip()
    if not raw or len(raw) > 600:
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or not parts.path.startswith("/"):
        return None  # only this site's own paths: a full URL is resolved by the browser to a path first
    for pattern, kind in _SOURCES:
        match = pattern.match(parts.path)
        if match:
            return kind, int(match.group(1))
    return None


def _describe(row: WorkspaceFile) -> dict[str, Any]:
    ext = ws.ext_of(row.name)
    return {"file_id": row.id, "name": row.name, "size": row.size, "mime": row.mime, "sha256": row.sha256 or "",
            "path": row.path, "versions": row.version_count, "download": f"/files/{row.id}/download",
            "original": f"/files/{row.id}/preview", "versionable": ext in EXT_FORMAT,
            "format": EXT_FORMAT.get(ext, "")}


@router.get("/api/photo-editor/source")
async def api_source(user: CurrentUser, db: DbSession, url: str = "") -> dict[str, Any]:
    """The workspace file behind an image the viewer shows (name, size, whether it can take a new version)."""
    ref = _source_ref(url)
    if ref is None:
        raise HTTPException(404, "This picture is not a file in your Files.")
    kind, ident = ref
    if kind == "media":
        item = await db.get(MediaItem, ident)
        if item is None or not item.file_id:
            raise HTTPException(404, "This picture is not a file in your Files.")
        ident = int(item.file_id)
    row = await _active(db, ident)
    if file_ops.preview_kind(row.name, row.category) != "image":
        raise HTTPException(404, "That file is not a picture.")
    return _describe(row)


def _decode(data: bytes) -> tuple[Image.Image, str]:
    """Decode the whole picture (not just its header). Raises HTTPException 415/413 with a readable reason."""
    max_side = int(LIMITS["photo_edit_max_side_px"])
    max_pixels = int(LIMITS["photo_edit_max_megapixels"]) * 1_000_000
    try:
        img = Image.open(io.BytesIO(data))  # reads the header only: the size is checked before any pixel is decoded
        fmt = (img.format or "").upper()
        if fmt not in FORMATS:
            raise HTTPException(415, "Only PNG, JPEG and WebP pictures can be saved here.")
        width, height = img.size
        if width < 1 or height < 1:
            raise HTTPException(415, "The picture is empty.")
        if width > max_side or height > max_side or width * height > max_pixels:
            raise HTTPException(413, f"The picture is too large ({width}×{height}); the limit is {max_side} px "
                                     f"per side and {max_pixels // 1_000_000} megapixels.")
        if getattr(img, "n_frames", 1) > 1:
            img.seek(0)  # animated WebP/PNG: the edit is a still picture - keep its first frame
        img.load()
    except HTTPException:
        raise
    except Image.DecompressionBombError as exc:
        raise HTTPException(413, "The picture has too many pixels.") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise HTTPException(415, "That is not a valid PNG, JPEG or WebP picture.") from exc
    return img, fmt


def _encode(img: Image.Image, fmt: str) -> bytes:
    """Re-encode from the pixels only: no EXIF/GPS, XMP, ICC profile or text chunks survive."""
    img.info = {k: v for k, v in img.info.items() if k == "transparency"}  # PNG would carry the ICC profile over
    out = io.BytesIO()
    if fmt == "JPEG":
        if img.mode not in ("RGB", "L"):
            background = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.getchannel("A"))
            img = background
        img.save(out, "JPEG", quality=92, optimize=True)
    elif fmt == "WEBP":
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() or img.mode == "P" else "RGB")
        img.save(out, "WEBP", quality=92, method=4)
    else:
        if img.mode not in ("RGB", "RGBA", "L", "LA", "P", "1", "I;16"):
            img = img.convert("RGBA")
        img.save(out, "PNG", optimize=False)
    return out.getvalue()


def _clean_copy_name(wanted: str, fallback: str, ext: str) -> str:
    stem = (wanted or "").strip()
    if not stem:
        stem = f"{file_ops.split_name(fallback)[0] or 'picture'} (edited)"
    else:
        stem = file_ops.split_name(stem)[0] if "." in stem else stem
    return ws.safe_name(f"{stem[:120]}.{ext}", fallback=f"edited.{ext}")


async def _workspace_full(db: Any) -> bool:
    count = (await db.execute(select(func.count()).select_from(WorkspaceFile)
                              .where(WorkspaceFile.deleted.is_(False)))).scalar_one()
    return int(count) >= LIMITS["workspace_files"]


async def _guard(awaitable: Any) -> Any:
    try:
        return await awaitable
    except file_ops.FileOpError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except ws.PathRejected as exc:
        raise HTTPException(400, f"Invalid path: {exc}") from exc


def _int_field(value: Any, what: str) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.isdigit() or len(text) > 12 or int(text) < 1:
        raise HTTPException(400, f"{what} must be a positive whole number.")
    return int(text)


@router.post("/api/photo-editor/save")
async def api_save(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Save an edited picture as a new version of ``file_id`` (mode=version) or as a new file in
    "images/Edited images" (mode=copy). -> the file (``file_ops.file_dict``) + ``mode``."""
    user_id = user.id
    limit = max_bytes()
    async with request.form(max_files=1, max_fields=8) as form:
        mode = str(form.get("mode") or "").strip().lower()
        if mode not in MODES:
            raise HTTPException(400, "mode must be 'version' or 'copy'.")
        file_id = _int_field(form.get("file_id"), "file_id")
        base_sha = str(form.get("base_sha256") or "").strip().lower()
        wanted_name = str(form.get("name") or "")[:150]
        upload = form.get("image")
        if not isinstance(upload, StarletteUploadFile):
            raise HTTPException(400, "No picture was sent (multipart field 'image').")
        data = await upload.read(limit + 1)
    if not data:
        raise HTTPException(400, "The picture is empty.")
    if len(data) > limit:
        raise HTTPException(413, f"The edited picture is larger than {limit // (1024 * 1024)} MB.")
    if base_sha and not re.fullmatch(r"[0-9a-f]{64}", base_sha):
        raise HTTPException(400, "base_sha256 must be a SHA-256 hex digest.")
    img, fmt = await asyncio.to_thread(_decode, data)
    try:
        file_ops.ensure_unblocked()  # the workspace check found problems: no writes until they are resolved
    except file_ops.FileOpError as exc:
        raise HTTPException(exc.status, str(exc)) from exc

    if mode == "version":
        if file_id is None:
            raise HTTPException(400, "Choose the file to save a new version of (file_id).")
        row = await _active(db, file_id)
        target = EXT_FORMAT.get(ws.ext_of(row.name))
        if file_ops.preview_kind(row.name, row.category) != "image" or target is None:
            raise HTTPException(415, "Only PNG, JPEG and WebP files can take an edited version - save a copy instead.")
        if base_sha and row.sha256 != base_sha:
            raise HTTPException(409, "This picture was changed meanwhile (maybe on another device) - reopen it, "
                                     "or save your edit as a copy.")
        encoded = await asyncio.to_thread(_encode, img, target)
        row = await _guard(file_ops.save_file(db, row, encoded, done=True, author="user",
                                              note="Edited in the photo editor", user_id=user_id))
        result = file_ops.file_dict(row)
        await sync(user_id, "file", "update", row.id, result)
        return {**result, "mode": mode}

    source_name = "picture"
    if file_id is not None:
        source_name = (await _active(db, file_id)).name
    if await _workspace_full(db):
        raise HTTPException(409, f"Limit reached: the workspace is full ({LIMITS['workspace_files']} files).")
    encoded = await asyncio.to_thread(_encode, img, fmt)
    name = _clean_copy_name(wanted_name, source_name, FORMATS[fmt])
    row = await _guard(file_ops.create_file(
        db, name=name, data=encoded, done=True, folder=COPY_FOLDER, origin="upload", author="user",
        note="Edited copy (photo editor)", meta={"edited_from": file_id} if file_id else None, user_id=user_id))
    result = file_ops.file_dict(row)
    await sync(user_id, "file", "create", row.id, result)
    return {**result, "mode": mode}
