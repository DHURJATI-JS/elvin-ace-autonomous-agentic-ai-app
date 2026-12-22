"""Previews of workspace files: cached thumbnails ("preview pictures") and safe text previews.

* Pictures: Pillow thumbnails (EXIF-rotated, decompression-bomb guarded); PDFs: the first page rendered with
  pypdfium2 when it is installed; PowerPoint/Word/Excel files: their embedded preview picture when present;
  everything else (and any file that cannot be rendered) gets a "card": a page-like image with the file type, the
  name and the first lines of its text - so the access dialog always shows a recognisable picture.
* Thumbnails are cached encrypted under data/cache/thumbs/<file_id>-<sha>-<size>.* (rebuilt when the file
  changes) and served by GET /api/files/{id}/thumb.
* Inline previews (/files/{id}/preview) are only sent for images/audio/video, always with
  ``Content-Security-Policy: sandbox`` and ``nosniff``; text is served as text/plain, never as HTML.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import textwrap
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.crypto import CryptoError, decrypt_bytes, encrypt_bytes
from app.models.files import WorkspaceFile
from app.services import file_index, file_ops
from app.services import workspace as ws

logger = logging.getLogger(__name__)

THUMB_SIZES = (160, 320, 640)
MAX_THUMB_PIXELS = 80_000_000  # refuse to decode bigger images (decompression bombs)
THUMB_TIMEOUT_S = 25
TEXT_PREVIEW_CHARS = 200_000
THUMB_PURPOSE = "thumb"
THUMB_RENDERER = 2  # bump when the rendering changes: cached thumbnails are rebuilt
PREVIEW_CSP = ("sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; "
               "font-src 'none'; frame-ancestors 'none'")
SAFE_HEADERS = {"Content-Security-Policy": PREVIEW_CSP, "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin", "Cache-Control": "private, no-cache"}
RASTER_EXTS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "ico"})
INLINE_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "svg"})
INLINE_MEDIA = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "opus": "audio/ogg", "flac": "audio/flac",
    "m4a": "audio/mp4", "aac": "audio/aac", "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm",
    "mov": "video/quicktime", "mkv": "video/x-matroska",
}
CARD_COLORS = {
    "images": (236, 72, 153), "documents": (59, 130, 246), "spreadsheets": (34, 197, 94),
    "presentations": (249, 115, 22), "pdfs": (239, 68, 68), "music": (168, 85, 247), "videos": (14, 165, 233),
    "code": (124, 92, 255), "archives": (120, 113, 108), "text": (100, 116, 139), "other": (107, 114, 128),
}


@lru_cache(maxsize=1)
def _pil_format() -> tuple[str, str, str]:
    try:
        from PIL import features

        if features.check("webp"):
            return "WEBP", "image/webp", "webp"
    except (ImportError, ValueError):  # Pillow without feature info: PNG always works
        logger.debug("Pillow feature check unavailable; thumbnails use PNG")
    return "PNG", "image/png", "png"


def thumb_size(requested: int) -> int:
    for size in THUMB_SIZES:
        if requested <= size:
            return size
    return THUMB_SIZES[-1]


def inline_mime(name: str) -> str | None:
    """Content-Type for safe inline previews (images, audio, video); None = download instead."""
    ext = ws.ext_of(name)
    if ext in INLINE_IMAGE_EXTS:
        return file_ops.mime_for(name)
    return INLINE_MEDIA.get(ext)


# ------------------------------------------------------------------------------------------------ rendering
@lru_cache(maxsize=32)
def _font(kind: str, size: int) -> Any:
    from PIL import ImageFont

    names = (["consola.ttf", "DejaVuSansMono.ttf", "cour.ttf", "LiberationMono-Regular.ttf"] if kind == "mono"
             else ["segoeuib.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"] if kind == "bold"
             else ["segoeui.ttf", "DejaVuSans.ttf", "arial.ttf", "LiberationSans-Regular.ttf"])
    for name in names:
        with contextlib.suppress(OSError):
            return ImageFont.truetype(name, size)
    return ImageFont.load_default(size=size)


def _open_image(path: Path, size: int) -> Any:
    from PIL import Image, ImageOps

    with Image.open(path) as image:
        if image.width * image.height > MAX_THUMB_PIXELS:
            return None
        image.draft("RGB", (size * 2, size * 2))  # JPEG: decode at a reduced scale (fast)
        if getattr(image, "n_frames", 1) > 1:
            image.seek(0)
        picture = ImageOps.exif_transpose(image)
        picture.thumbnail((size, size))
        has_alpha = picture.mode in ("RGBA", "LA", "PA") or (picture.mode == "P" and "transparency" in picture.info)
        return picture.convert("RGBA" if has_alpha else "RGB")


def _pdf_page(path: Path, size: int) -> Any:
    try:
        import pypdfium2 as pdfium
    except ImportError:  # optional: without it PDFs get a text card
        return None
    document = pdfium.PdfDocument(str(path))
    try:
        if len(document) == 0:
            return None
        page = document[0]
        try:
            width, height = page.get_size()
            scale = max(0.05, min(4.0, size / max(width, height, 1)))
            picture = page.render(scale=scale).to_pil()
        finally:
            page.close()
        picture.thumbnail((size, size))
        return picture.convert("RGB")
    finally:
        document.close()


def _office_thumbnail(path: Path, ext: str, size: int) -> Any:
    from PIL import Image

    with open(path, "rb") as fh:
        if file_ops.zip_problem(fh, ext):
            return None
        fh.seek(0)
        with zipfile.ZipFile(fh) as archive:
            for name in ("docProps/thumbnail.jpeg", "docProps/thumbnail.jpg", "docProps/thumbnail.png",
                         "Thumbnails/thumbnail.png"):
                if name in archive.namelist():
                    info = archive.getinfo(name)
                    if info.file_size > 8 * 1024 * 1024:
                        return None
                    data = archive.read(name)
                    with Image.open(io.BytesIO(data)) as image:
                        if image.width * image.height > MAX_THUMB_PIXELS:
                            return None
                        picture = image.convert("RGB")
                    if _is_blank(picture):  # templates often embed an empty page: a text card says more
                        return None
                    picture.thumbnail((size, size))
                    return picture
    return None


def _is_blank(picture: Any) -> bool:
    """Practically one colour (an empty page/slide)."""
    from PIL import ImageStat

    sample = picture.copy()
    sample.thumbnail((64, 64))
    return max(ImageStat.Stat(sample).stddev) < 4.0


def _card(name: str, category: str, text: str, size: int) -> Any:
    """A page-like preview picture: coloured type band, file name and the first lines of text."""
    from PIL import Image, ImageDraw

    width, height = size, int(size * 1.25)
    scale = size / 320
    pad = max(8, int(18 * scale))
    color = CARD_COLORS.get(category, CARD_COLORS["other"])
    card = Image.new("RGB", (width, height), (250, 250, 252))
    draw = ImageDraw.Draw(card)
    band = max(28, int(58 * scale))
    draw.rectangle([0, 0, width, band], fill=color)
    ext = (ws.ext_of(name) or category or "file").upper()[:6]
    draw.text((pad, band // 2), ext, font=_font("bold", max(12, int(24 * scale))), fill=(255, 255, 255), anchor="lm")
    title_font = _font("bold", max(10, int(15 * scale)))
    title = textwrap.shorten(name, width=max(12, int(width / (8.5 * scale))), placeholder="…")
    draw.text((pad, band + pad), title, font=title_font, fill=(20, 22, 31))
    y = band + pad + max(16, int(28 * scale))
    draw.line([pad, y, width - pad, y], fill=(225, 227, 236), width=max(1, int(scale)))
    y += max(6, int(10 * scale))
    mono = category in ("code", "text", "spreadsheets")
    body_px = max(8, int((11 if mono else 12) * scale))
    body_font = _font("mono" if mono else "sans", body_px)
    line_h = int(body_px * 1.45)
    columns = max(10, int((width - 2 * pad) / (body_px * (0.6 if mono else 0.52))))
    lines: list[str] = []
    for raw in (text or "").splitlines():
        raw = raw.replace("\t", "    ").rstrip()
        if not raw.strip():
            if lines and lines[-1]:
                lines.append("")
            continue
        lines.extend(textwrap.wrap(raw, width=columns, drop_whitespace=False) or [""])
        if len(lines) * line_h > height:
            break
    if not any(lines):
        label = {"music": "Audio", "videos": "Video", "archives": "Archive", "images": "Image"}.get(category, "File")
        draw.text((width // 2, (y + height) // 2), label, font=_font("bold", max(14, int(30 * scale))),
                  fill=(*color,), anchor="mm")
    for line in lines:
        if y + line_h > height - pad:
            break
        draw.text((pad, y), line, font=body_font, fill=(70, 76, 94))
        y += line_h
    draw.rectangle([0, 0, width - 1, height - 1], outline=(220, 223, 232))
    return card


def render_thumbnail(path: Path, name: str, category: str, size: int) -> tuple[bytes, str]:
    """Render a preview picture (runs in a worker thread). Never raises for unreadable files: a card is drawn."""
    ext = ws.ext_of(name)
    picture = None
    with contextlib.suppress(Exception):
        if path.is_file():
            if ext in RASTER_EXTS:
                picture = _open_image(path, size)
            elif ext == "pdf":
                picture = _pdf_page(path, size)
            elif ext in ("pptx", "docx", "xlsx", "odt", "ods", "odp"):
                picture = _office_thumbnail(path, ext, size)
    if picture is None:
        text = ""
        if path.is_file() and category not in ("images", "music", "videos", "archives"):
            with contextlib.suppress(Exception):
                text = file_index.extract_text(path, name, max_chars=4000)
        picture = _card(name, category, text, size)
    fmt, mime, _suffix = _pil_format()
    buffer = io.BytesIO()
    if fmt == "WEBP":
        picture.save(buffer, "WEBP", quality=82, method=4)
    else:
        picture.save(buffer, "PNG", optimize=True)
    return buffer.getvalue(), mime


async def thumbnail(row: WorkspaceFile, size: int = 320) -> tuple[bytes, str]:
    """Cached preview picture of a file (rebuilt automatically when its content changes)."""
    size = thumb_size(size)
    _fmt, mime, suffix = _pil_format()
    cache = ws.thumbs_root() / f"{row.id}-{(row.sha256 or 'none')[:16]}-{size}-r{THUMB_RENDERER}.{suffix}"
    if cache.is_file():
        with contextlib.suppress(OSError, CryptoError):
            return decrypt_bytes(await asyncio.to_thread(cache.read_bytes), THUMB_PURPOSE), mime
    path = ws.resolve(row.path)
    try:
        data, mime = await asyncio.wait_for(asyncio.to_thread(render_thumbnail, path, row.name, row.category, size),
                                            timeout=THUMB_TIMEOUT_S)
    except TimeoutError:
        data, mime = await asyncio.to_thread(_card_bytes, row.name, row.category, size)
        return data, mime  # not cached: try the real rendering again next time

    def _store() -> None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(cache.name + ".part")
        tmp.write_bytes(encrypt_bytes(data, THUMB_PURPOSE))
        os.replace(tmp, cache)

    with contextlib.suppress(OSError):
        await asyncio.to_thread(_store)
    return data, mime


def _card_bytes(name: str, category: str, size: int) -> tuple[bytes, str]:
    fmt, mime, _suffix = _pil_format()
    buffer = io.BytesIO()
    _card(name, category, "", size).save(buffer, fmt)
    return buffer.getvalue(), mime


# ------------------------------------------------------------------------------------------------ text previews
async def text_preview(row: WorkspaceFile, *, max_chars: int = TEXT_PREVIEW_CHARS) -> dict[str, Any]:
    """What the Files page shows for non-media files: text (editable when it is plain UTF-8 text), extracted
    document text, or an archive listing."""
    max_chars = max(1000, min(int(max_chars), TEXT_PREVIEW_CHARS))
    ext = ws.ext_of(row.name)
    kind = file_ops.preview_kind(row.name, row.category)
    path = ws.resolve(row.path)
    base = {"id": row.id, "name": row.name, "kind": kind, "sha256": row.sha256, "size": row.size, "language": ext}
    if not path.is_file():
        return {**base, "text": None, "missing": True}
    if ext in file_ops.TEXT_EXTS or kind == "text":
        text, encoding, truncated = await asyncio.to_thread(file_index.read_text_file, path,
                                                            file_ops.TEXT_EDIT_MAX_BYTES)
        if text is None:
            return {**base, "text": None, "binary": True}
        editable = (not truncated and encoding in ("utf-8", "utf-8-sig")
                    and row.size <= file_ops.TEXT_EDIT_MAX_BYTES and row.scan_status != "quarantined")
        return {**base, "text": text[:max_chars], "truncated": truncated or len(text) > max_chars,
                "encoding": encoding, "editable": editable and len(text) <= max_chars, "extracted": False}
    if kind in ("doc", "sheet", "slides", "pdf"):
        try:
            text = await asyncio.wait_for(asyncio.to_thread(file_index.extract_text, path, row.name,
                                                            max_chars=max_chars), timeout=60)
        except Exception as exc:  # noqa: BLE001 - any parser error: show the preview without text
            logger.info("preview extraction failed for %s: %s", row.path, exc)
            text = ""
        return {**base, "text": text, "truncated": len(text) >= max_chars, "editable": False, "extracted": True}
    if ext == "zip":
        try:
            listing = await asyncio.to_thread(file_index.zip_listing, path)
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            return {**base, "text": None, "error": f"Cannot read the archive: {exc}"}
        return {**base, "text": None, "archive": listing}
    return {**base, "text": None}
