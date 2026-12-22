"""Pictures sent with a chat message: decoded, checked, virus-scanned, cleaned and stored as workspace files.

A chat picture arrives as a ``data:image/<type>;base64,...`` URL. Before anything is kept:

1. the data URL is decoded strictly and capped: ``LIMITS["chat_picture_mb"]`` per picture,
   ``LIMITS["chat_pictures_total_mb"]`` per message, ``LIMITS["chat_pictures_per_message"]`` pictures;
2. ClamAV scans the bytes as sent - fail closed, exactly like file uploads (scanner down -> refused; infected ->
   refused + a quarantine record + an urgent notification);
3. only real raster pictures pass: PNG, JPEG, WebP, GIF or BMP by their magic bytes *and* by Pillow's decoder (SVG -
   a script carrier - and everything else is refused);
4. Pillow decodes it (pixel cap against decompression bombs), applies the EXIF orientation, keeps the first frame,
   drops every piece of metadata (EXIF/GPS, ICC, XMP, comments, text chunks, trailing bytes - the pixels are copied
   into a brand-new image) and re-encodes it with at most ``LIMITS["chat_picture_max_px"]`` on the long side;
5. the clean picture goes through the file pipeline (app/services/file_ops.py: scanned again, journaled, versioned,
   indexed) into ``images/chat-pictures/<date>/`` - or ``projects/<slug>/chat-pictures/<date>/`` for a chat in a
   project - and is granted to the chat. Sending the same picture again reuses the stored file.

The message keeps only the file ids (``meta["image_file_ids"]``, also listed in ``meta["attachments"]`` so the planner
and the tools - chart detection, receipts, cost estimates - see them like attached files). :func:`picture_urls_for`
rebuilds data URLs in memory for the vision model; messages written before this module (``meta["images"]`` with the
data URLs themselves) still work through :func:`legacy_data_urls`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import logging
import re
import time
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS
from app.models.chat import Chat, Project
from app.models.files import WorkspaceFile
from app.services import file_ops
from app.services import workspace as ws
from app.services.realtime import sync

logger = logging.getLogger(__name__)

__all__ = ["PictureRefused", "clean_picture", "decode_data_url", "has_pictures", "legacy_data_urls",
           "model_data_urls", "picture_urls_for", "sniff", "store_pictures"]

MB = 1024 * 1024
#: Declared picture types a data URL may carry (the content decides, see :func:`sniff`).
DECLARED = {"png": "png", "jpeg": "jpeg", "jpg": "jpeg", "pjpeg": "jpeg", "webp": "webp", "gif": "gif",
            "bmp": "bmp", "x-ms-bmp": "bmp", "x-bmp": "bmp"}
DATA_URL_RE = re.compile(r"data:image/([a-z0-9.+-]{1,24});base64,", re.IGNORECASE | re.ASCII)
#: Pillow formats that may stand behind each sniffed kind.
PIL_FORMATS = {"png": {"PNG"}, "jpeg": {"JPEG", "MPO"}, "webp": {"WEBP"}, "gif": {"GIF"}, "bmp": {"BMP", "DIB"}}
ACCEPTED_TEXT = "PNG, JPEG, WebP, GIF or BMP"
#: Decoded size cap (decompression bombs): a tiny file must not expand into gigabytes of pixels.
MAX_PIXELS = 40_000_000
#: Pictures handed to the vision model are downscaled in memory to this (the stored file keeps its size).
MODEL_MAX_SIDE = 1568
#: At most this many pictures of one message go to the model.
MODEL_PICTURES_PER_MESSAGE = 4
FOLDER = "chat-pictures"


class PictureRefused(Exception):
    """A picture that is not accepted; the message is safe to show. ``status`` = HTTP status for the API."""

    def __init__(self, message: str, status: int = 415) -> None:
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------------------------------- checks
def sniff(head: bytes) -> str | None:
    """The raster type by magic bytes: "png" | "jpeg" | "webp" | "gif" | "bmp", or None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:2] == b"BM" and len(head) >= 26:
        return "bmp"
    return None


def _mb(n: int) -> str:
    return f"{n // MB} MB" if n % MB == 0 else f"{n / MB:.1f} MB"


def decode_data_url(url: Any, *, index: int, max_bytes: int) -> bytes:
    """The bytes of one ``data:image/<raster type>;base64,`` URL (strict base64, size capped)."""
    if not isinstance(url, str):
        raise PictureRefused(f"Picture {index} is not a data URL.", 400)
    match = DATA_URL_RE.match(url)
    if match is None:
        if url[:15].lower().startswith("data:image/svg"):
            raise PictureRefused(f"Picture {index}: SVG pictures are refused (they can carry scripts) - send a "
                                 f"{ACCEPTED_TEXT} picture.", 415)
        raise PictureRefused(f"Picture {index} is not a base64 picture (data:image/...;base64,...).", 415)
    declared = match.group(1).lower()
    if declared not in DECLARED:
        why = " (SVG can carry scripts)" if declared.startswith("svg") else ""
        raise PictureRefused(f"Picture {index}: {declared[:24]} pictures are refused{why} - only {ACCEPTED_TEXT}.", 415)
    payload = url[match.end():]
    if len(payload) > (max_bytes + 2) // 3 * 4 + 4:
        raise PictureRefused(f"Picture {index} is larger than {_mb(max_bytes)}.", 413)
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PictureRefused(f"Picture {index} is not valid base64.", 400) from exc
    if not data:
        raise PictureRefused(f"Picture {index} is empty.", 400)
    if len(data) > max_bytes:
        raise PictureRefused(f"Picture {index} is larger than {_mb(max_bytes)}.", 413)
    return data


@dataclass
class CleanPicture:
    data: bytes
    ext: str  # "png" | "jpg"
    width: int
    height: int
    source_kind: str
    source_bytes: int


def _to_mode(img: Any, mode: str) -> Any:
    if img.mode == mode:
        return img
    try:
        return img.convert(mode)
    except ValueError:  # 16-bit / float modes without a direct conversion
        return img.convert("L").convert(mode)


def clean_picture(data: bytes, *, index: int = 1, max_px: int | None = None) -> CleanPicture:
    """Decode a raster picture and re-encode its pixels only (orientation applied, every metadata dropped, at most
    ``max_px`` on the long side). Raises :class:`PictureRefused` for anything that is not a real raster picture."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    max_px = int(max_px or LIMITS["chat_picture_max_px"])
    kind = sniff(data[:32])
    if kind is None:
        raise PictureRefused(f"Picture {index} is not a {ACCEPTED_TEXT} image.", 415)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            if (img.format or "").upper() not in PIL_FORMATS[kind]:
                raise PictureRefused(f"Picture {index} is damaged or not really a {kind.upper()} image.", 415)
            width, height = img.size
            if width < 1 or height < 1 or width * height > MAX_PIXELS:
                raise PictureRefused(f"Picture {index} has too many pixels ({width}x{height}; at most "
                                     f"{MAX_PIXELS // 1_000_000} megapixels).", 413)
            img.seek(0)  # animated GIF/WebP/APNG: the first frame
            img.load()
    except PictureRefused:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning, OSError,
            ValueError, SyntaxError, EOFError, IndexError, TypeError) as exc:
        raise PictureRefused(f"Picture {index} could not be decoded as an image.", 415) from exc
    try:
        img = ImageOps.exif_transpose(img) or img
    except Exception:
        logger.debug("picture %s: EXIF orientation not applied", index, exc_info=True)
    alpha = img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (img.mode == "P" and "transparency" in img.info)
    img = _to_mode(img, "RGBA" if alpha else "RGB")
    if max(img.size) > max_px:
        img.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
    pixels = Image.frombytes(img.mode, img.size, img.tobytes())  # a brand-new image: no metadata survives
    out = io.BytesIO()
    if alpha or kind in ("png", "gif", "bmp"):  # screenshots, charts, drawings: lossless keeps lines and text sharp
        pixels.save(out, "PNG", compress_level=6)
        ext = "png"
    else:
        pixels.save(out, "JPEG", quality=90, optimize=True)
        ext = "jpg"
    return CleanPicture(out.getvalue(), ext, pixels.width, pixels.height, kind, len(data))


# ------------------------------------------------------------------------------------------- storing
async def _destination(db: AsyncSession, chat: Chat) -> tuple[str, str, int | None]:
    """``(dated folder, folder root, project id)``: the chat's project folder, else the images folder."""
    day = time.strftime("%Y-%m-%d")
    if chat.project_id:
        project = await db.get(Project, chat.project_id)
        if project is not None:
            root = f"projects/{project.slug}/{FOLDER}"
            return f"{root}/{day}", root, project.id
    root = f"{ws.category_folder('images')}/{FOLDER}"
    return f"{root}/{day}", root, None


async def _stored_copy(db: AsyncSession, sha: str, root: str) -> WorkspaceFile | None:
    stmt = (select(WorkspaceFile).where(WorkspaceFile.sha256 == sha, WorkspaceFile.deleted.is_(False),
                                        WorkspaceFile.scan_status != "quarantined",
                                        WorkspaceFile.path.startswith(root + "/", autoescape=True))
            .order_by(WorkspaceFile.id).limit(1))
    return (await db.execute(stmt)).scalar_one_or_none()


async def store_pictures(db: AsyncSession, urls: Sequence[Any], *, chat: Chat,
                         user_id: int | None = None) -> list[WorkspaceFile]:
    """Validate, scan, clean and store the pictures of one message (all or nothing). Returns their files in order.

    Raises :class:`PictureRefused` or a :class:`file_ops.FileOpError` (Infected 422, ScanUnavailable 503,
    Blocked 423, ...) - nothing is stored then."""
    if not urls:
        return []
    most = LIMITS["chat_pictures_per_message"]
    if len(urls) > most:
        raise PictureRefused(f"At most {most} pictures per message.", 422)
    per_picture = LIMITS["chat_picture_mb"] * MB
    per_message = LIMITS["chat_pictures_total_mb"] * MB
    raws: list[bytes] = []
    total = 0
    for index, url in enumerate(urls, 1):
        raw = decode_data_url(url, index=index, max_bytes=per_picture)
        total += len(raw)
        if total > per_message:
            raise PictureRefused(f"The pictures of one message may be at most {_mb(per_message)} together.", 413)
        raws.append(raw)
    file_ops.ensure_unblocked()
    await file_ops.end_read_transaction(db)
    for index, raw in enumerate(raws, 1):  # exactly what was sent, before anything else looks at it
        try:
            await file_ops.scan_source(data=raw)
        except file_ops.Infected as exc:
            await file_ops.record_infected(db, name=f"chat-picture-{index}.bin", size=len(raw),
                                           sha=hashlib.sha256(raw).hexdigest(), signature=exc.signature,
                                           source="chat", meta={"chat_id": chat.id}, user_id=user_id)
            raise
    max_px = LIMITS["chat_picture_max_px"]
    cleaned = [await asyncio.to_thread(clean_picture, raw, index=index, max_px=max_px)
               for index, raw in enumerate(raws, 1)]
    folder, root, project_id = await _destination(db, chat)
    stamp = time.strftime("%H%M%S")
    slots: list[WorkspaceFile | file_ops.WritePlan] = []
    for index, pic in enumerate(cleaned, 1):
        sha = hashlib.sha256(pic.data).hexdigest()
        same = await _stored_copy(db, sha, root)
        if same is not None:
            slots.append(same)
            continue
        slots.append(file_ops.WritePlan(
            data=pic.data, rel=f"{folder}/picture-{stamp}-{index}.{pic.ext}", origin="upload", project_id=project_id,
            note="Sent in chat", meta={"source": "chat-picture", "chat_id": chat.id, "width": pic.width,
                                       "height": pic.height, "sent_as": pic.source_kind,
                                       "sent_bytes": pic.source_bytes}))
    plans = [s for s in slots if isinstance(s, file_ops.WritePlan)]
    if plans:
        await file_ops.commit_writes(db, plans, done=True, author="user", note="Sent in chat", user_id=user_id)
    rows = [s.row if isinstance(s, file_ops.WritePlan) else s for s in slots]
    if any(r is None for r in rows):  # pragma: no cover - commit_writes fills every row or raises
        raise file_ops.FileOpError("The pictures could not be saved.", 500)
    files = [r for r in rows if r is not None]
    ids = [r.id for r in files]
    await file_ops.grant(db, chat.id, ids)
    created = [p.row.id for p in plans if p.row is not None]
    if created:
        await file_ops.queue_index(created, user_id=user_id)
        await sync(user_id, "file", "bulk", None, {"created": created})
    return files


# ------------------------------------------------------------------------------------------- for the model
def _model_url(data: bytes, kind: str) -> str | None:
    """A data URL of a stored picture, downscaled in memory for the vision model."""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data))
        if max(img.size) <= MODEL_MAX_SIDE and kind in ("png", "jpeg"):
            return f"data:image/{kind};base64,{base64.b64encode(data).decode('ascii')}"
        img.load()
        alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
        img = _to_mode(img, "RGBA" if alpha else "RGB")
        img.thumbnail((MODEL_MAX_SIDE, MODEL_MAX_SIDE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if alpha:
            img.save(out, "PNG")
            mime = "png"
        else:
            img.save(out, "JPEG", quality=88)
            mime = "jpeg"
    except Exception:
        logger.debug("picture could not be prepared for the model", exc_info=True)
        return None
    return f"data:image/{mime};base64,{base64.b64encode(out.getvalue()).decode('ascii')}"


def _file_data_url(rel: str, sha: str) -> str | None:
    try:
        data = ws.resolve(rel).read_bytes()
    except (ws.PathRejected, OSError):
        return None
    if len(data) > LIMITS["chat_picture_mb"] * MB * 2:
        return None
    if sha and hashlib.sha256(data).hexdigest() != sha:  # changed outside the app: not what was scanned
        return None
    kind = sniff(data[:32])
    return _model_url(data, kind) if kind else None


async def model_data_urls(db: AsyncSession, file_ids: Sequence[Any], *,
                          limit: int = MODEL_PICTURES_PER_MESSAGE) -> list[str]:
    """Data URLs (built in memory) of stored chat pictures, in order; missing/deleted/quarantined ones are skipped."""
    ids = [int(i) for i in file_ids if isinstance(i, int) or str(i).isdigit()][: max(0, limit)]
    if not ids:
        return []
    found = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(ids)))).scalars().all()
    rows = {r.id: r for r in found}
    out: list[str] = []
    for file_id in ids:
        row = rows.get(file_id)
        if row is None or row.deleted or row.scan_status in ("quarantined", "infected"):
            continue
        url = await asyncio.to_thread(_file_data_url, row.path, row.sha256 or "")
        if url:
            out.append(url)
    return out


def legacy_data_urls(items: Any, *, limit: int = MODEL_PICTURES_PER_MESSAGE) -> list[str]:
    """``meta["images"]`` of messages sent before pictures became files: the stored data URLs that really are
    raster pictures (by their magic bytes)."""
    out: list[str] = []
    for url in items if isinstance(items, list) else []:
        if len(out) >= limit:
            break
        if not isinstance(url, str):
            continue
        match = DATA_URL_RE.match(url)
        if match is None or match.group(1).lower() not in DECLARED:
            continue
        head = url[match.end():match.end() + 64]
        try:
            raw = base64.b64decode(head[: len(head) // 4 * 4], validate=True)
        except (binascii.Error, ValueError):
            continue
        if sniff(raw) is not None:
            out.append(url)
    return out


async def picture_urls_for(db: AsyncSession, meta: dict[str, Any] | None, *,
                           limit: int = MODEL_PICTURES_PER_MESSAGE) -> list[str]:
    """The pictures of one user message as data URLs for the vision model (stored files first, then legacy ones)."""
    meta = meta or {}
    urls: list[str] = []
    ids = meta.get("image_file_ids") or []
    if ids and limit > 0:
        urls = await model_data_urls(db, ids, limit=limit)
    if len(urls) < limit and meta.get("images"):
        urls += legacy_data_urls(meta.get("images"), limit=limit - len(urls))
    return urls


def has_pictures(meta: dict[str, Any] | None) -> bool:
    meta = meta or {}
    return bool(meta.get("image_file_ids") or meta.get("images"))
