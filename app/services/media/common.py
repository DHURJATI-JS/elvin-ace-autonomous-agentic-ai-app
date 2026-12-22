"""Shared helpers of the media feature.

* ``runtime_client`` - httpx client for the LOCAL model runtimes (FLUX, ACE-Step, voice server, Kokoro). Internet
  fetches never use it: they go through ``app.services.safe_http``. Tests swap ``TRANSPORT`` for a MockTransport.
* ``Reporter`` - one progress interface over a queued job (JobContext) or a tool call inside a chat turn
  (ToolContext): terminal steps, progress, cancellation.
* ``store_bytes`` - writes a file into a workspace category folder (atomic) and records it as a WorkspaceFile;
  ``create_item`` adds the MediaItem; ``item_dict`` / ``artifact_for`` serialise them for the API and the chat.
* thumbnails (cached under data/cache, never in the workspace), mood/tag vocabulary, magic-byte sniffers.

Database sessions here are always short and closed before anything else that writes (terminal lines, jobs), so
nothing waits on a lock held by a long-running generation.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import regex as re
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.limits import LimitExceeded, enforce_count
from app.db.session import get_sessionmaker
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.services import workspace
from app.services.activity import log_activity
from app.services.model_manager import get_manager
from app.services.queue import JobContext
from app.services.realtime import sync

logger = logging.getLogger(__name__)

#: Tests replace this with ``httpx.MockTransport(handler)``; None = real network (loopback runtimes only).
TRANSPORT: httpx.AsyncBaseTransport | None = None

#: Module limits (reported in the feature docs): media library size and upload sizes.
MEDIA_ITEMS_MAX = 10000
IMAGE_UPLOAD_MAX_MB = 30
AVATAR_MAX_MB = 8
MEDIA_KINDS = ("image", "music", "video", "link")
RUNTIME_LABELS = {"flux": "FLUX", "acestep": "ACE-Step 1.5", "qwen_gpu": "Qwen3-Coder", "voice": "the voice model"}
FEATURE_LABELS = {"image": "Image generation (FLUX)", "music": "Music generation (ACE-Step 1.5)",
                  "voice": "Voice cloning (Chatterbox turbo)", "stt": "Speech recognition (Whisper turbo)"}

MOODS = ("calm", "relaxing", "peaceful", "sleep", "focus", "dreamy", "uplifting", "happy", "energetic", "motivated",
         "romantic", "epic", "sad", "dark")
_MOOD_HINTS: dict[str, str] = {
    "calm": r"calm\w*|chill\w*|soothing|gentle|mellow|serene|tranquil|soft",
    "relaxing": r"relax\w*|spa|lounge|unwind\w*",
    "peaceful": r"peace\w*|nature|forest|ocean|rain|meditat\w*|zen|breath\w*",
    "sleep": r"sleep\w*|lullab\w*|bedtime|night ?time|insomnia",
    "focus": r"focus\w*|study\w*|concentrat\w*|lo-?fi|coding|deep work",
    "dreamy": r"dream\w*|ambient|ethereal|float\w*|nebula",
    "uplifting": r"uplift\w*|hope\w*|inspir\w*|sunrise|positive|feel[- ]good",
    "happy": r"happy|happiness|joy\w*|cheer\w*|fun|playful|sunny|upbeat",
    "energetic": r"energ\w*|dance|edm|workout|party|hype|drum and bass|techno|fast[- ]paced",
    "motivated": r"motivat\w*|anthem|triumph\w*|empower\w*",
    "romantic": r"romanc\w*|romantic|love song|valentine|tender",
    "epic": r"epic|cinematic|orchestra\w*|heroic|trailer",
    "sad": r"sad|sadness|melanchol\w*|heartbreak\w*|grief|sorrow\w*",
    "dark": r"dark|horror|eerie|ominous|creepy|gothic|noir",
}
_MOOD_RES = {mood: re.compile(rf"\b(?:{pattern})\b", re.I) for mood, pattern in _MOOD_HINTS.items()}
_SLUG = re.compile(r"[^a-z0-9]+")
_TAG = re.compile(r"[^a-z0-9 \-]+")


# ---------------------------------------------------------------- errors
class MediaError(RuntimeError):
    """A runtime failed while working (network error, bad answer). Retryable."""


class MediaUnavailable(ValueError):
    """The optional runtime behind a feature is not installed / switched off. Not retryable."""

    def __init__(self, feature: str, reason: str) -> None:
        self.feature = feature
        self.reason = reason or "not configured"
        super().__init__(f"{FEATURE_LABELS.get(feature, feature)} is not available: {self.reason}")


class MediaInputError(ValueError):
    """The request itself is not usable (empty prompt, bad file...). Not retryable; safe to show."""


class MediaStoreError(MediaInputError):
    """The workspace refused the file (type policy, malware, scanner down, locked by the integrity check...)."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


# ---------------------------------------------------------------- runtimes
def runtime_client(timeout: float = 60.0) -> httpx.AsyncClient:
    """HTTP client for the local runtimes (127.0.0.1). Never used for internet URLs."""
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5.0), transport=TRANSPORT, trust_env=False,
                             follow_redirects=False)


def feature(name: str) -> dict[str, Any]:
    """Availability of an optional feature: {"available", "reason", "state", "runtime"}."""
    try:
        status = get_manager().feature_status().get(name)
    except Exception as exc:  # noqa: BLE001 - the manager must never break a page
        logger.warning("feature status failed: %s", exc)
        status = None
    return status or {"available": False, "reason": "unknown feature", "state": "stopped", "runtime": None}


def require_feature(name: str) -> dict[str, Any]:
    status = feature(name)
    if not status.get("available"):
        raise MediaUnavailable(name, str(status.get("reason") or ""))
    return status


def unavailable_result(exc: MediaUnavailable) -> dict[str, Any]:
    return {"ok": False, "unavailable": True, "feature": exc.feature, "reason": exc.reason, "error": str(exc)}


def handover_text(target: str) -> str:
    """'Handing the GPU to FLUX…' (or from the model that holds it now) - shown before an exclusive runtime starts."""
    label = RUNTIME_LABELS.get(target, target)
    try:
        manager = get_manager()
        runtime = manager.runtimes.get(target)
        if runtime is not None and runtime.state == "running":
            return f"{label} is already loaded on the GPU"
        owner = manager.gpu_owner
        other = manager.runtimes.get(owner) if owner else None
        if other is not None and owner != target and other.state in ("running", "starting"):
            return f"Handing the GPU from {RUNTIME_LABELS.get(owner, owner)} to {label}…"
    except Exception as exc:  # noqa: BLE001 - a status line only
        logger.debug("hand-over status unavailable: %s", exc)
    return f"Handing the GPU to {label}…"


# ---------------------------------------------------------------- progress
class Reporter:
    """Progress lines for the terminal, the chat steps and the Dynamic Island - from a job or a tool call."""

    def __init__(self, ctx: Any = None, *, user_id: int | None = None, chat_id: int | None = None,
                 job_id: str | None = None, source: str = "media") -> None:
        self.ctx = ctx
        self.user_id = getattr(ctx, "user_id", None) if ctx is not None else None
        if self.user_id is None:
            self.user_id = user_id
        self.chat_id = getattr(ctx, "chat_id", None) if ctx is not None else None
        if self.chat_id is None:
            self.chat_id = chat_id
        self.job_id = getattr(ctx, "job_id", None) if ctx is not None else None
        if self.job_id is None:
            self.job_id = job_id
        self.source = source

    async def step(self, message: str) -> None:
        fn = getattr(self.ctx, "step", None)
        if callable(fn):
            await fn(message)
            return
        await log_activity(message, level="step", source=self.source, job_id=self.job_id, user_id=self.user_id)

    async def progress(self, value: float, message: str | None = None) -> None:
        fn = getattr(self.ctx, "progress", None)
        if callable(fn):
            await fn(max(0.0, min(1.0, value)), message)
            return
        if message:
            await self.step(message)

    async def log(self, message: str, level: str = "info") -> None:
        if isinstance(self.ctx, JobContext):
            await self.ctx.log(message, level=level, source=self.source)
            return
        fn = getattr(self.ctx, "log", None)
        if callable(fn) and level in ("info", "ok"):
            await fn(message)
            return
        await log_activity(message, level=level, source=self.source, job_id=self.job_id, user_id=self.user_id)

    def check_cancel(self) -> None:
        fn = getattr(self.ctx, "check_cancel", None)
        if callable(fn):
            fn()
            return
        extra = getattr(self.ctx, "extra", None) or {}
        job_ctx = extra.get("job_ctx") if isinstance(extra, dict) else None
        if job_ctx is not None and callable(getattr(job_ctx, "check_cancel", None)):
            job_ctx.check_cancel()


# ---------------------------------------------------------------- text helpers
def iso_utc(value: datetime | str | None) -> str | None:
    """ISO timestamp with an explicit offset (SQLite hands back naive UTC; browsers would read it as local time)."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text and not text.endswith("Z") and "+" not in text[10:] and "-" not in text[10:]:
            return text + "+00:00"
        return text
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def slug(text: str, limit: int = 40) -> str:
    value = _SLUG.sub("-", (text or "").lower()).strip("-")
    return value[:limit].strip("-") or "media"


def clean_text(text: str | None, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def norm_tags(values: Iterable[Any] | None, limit: int = 12) -> list[str]:
    """Lower-case tags / moods: letters, digits, spaces and dashes (safe inside a LIKE pattern), unique."""
    out: list[str] = []
    for raw in values or []:
        tag = _TAG.sub("", str(raw).lower().replace("_", "-")).strip()
        tag = re.sub(r"\s+", " ", tag)[:30].strip(" -")
        if tag and tag not in out:
            out.append(tag)
        if len(out) >= limit:
            break
    return out


def guess_moods(text: str, limit: int = 4) -> list[str]:
    found = [mood for mood, rx in _MOOD_RES.items() if rx.search(text or "")]
    return found[:limit]


# ---------------------------------------------------------------- sniffers (magic bytes, never names)
def sniff_image(head: bytes) -> tuple[str, str] | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def sniff_audio(head: bytes) -> tuple[str, str] | None:
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if head[:4] == b"fLaC":
        return "flac", "audio/flac"
    if head[:4] == b"OggS":
        return "ogg", "audio/ogg"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3", "audio/mpeg"
    if head[4:8] == b"ftyp" and head[8:12] in (b"M4A ", b"M4B ", b"M4P "):
        return "m4a", "audio/mp4"
    return None


def sniff_video(head: bytes) -> tuple[str, str] | None:
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand == b"qt  ":
            return "mov", "video/quicktime"
        if brand not in (b"M4A ", b"M4B ", b"M4P "):
            return "mp4", "video/mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "video/webm"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi", "video/x-msvideo"
    return None


# ---------------------------------------------------------------- workspace files
def unique_rel(folder: str, stem: str, ext: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return workspace.clean_rel(f"{folder}/{slug(stem)}-{stamp}-{secrets.token_hex(3)}.{ext}")


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def file_public(row: WorkspaceFile) -> dict[str, Any]:
    return {"id": row.id, "path": row.path, "name": row.name, "category": row.category, "mime": row.mime,
            "size": row.size, "origin": row.origin, "scan_status": row.scan_status,
            "created_at": iso_utc(row.created_at)}


def _file_ops() -> Any:
    """The Files module's write service (journaled, versioned, indexed) when it is installed."""
    try:
        from app.services import file_ops
    except ImportError:
        return None
    needed = ("WritePlan", "commit_writes", "FileOpError")
    return file_ops if all(hasattr(file_ops, n) for n in needed) else None


async def scan_generated(data: bytes) -> str:
    """Content made by our own local models: scanned when ClamAV is reachable ("clean"), else "unscanned" (never
    refused just because the scanner is down - it is not outside content). Malware is still refused."""
    settings = get_settings()
    if not settings.CLAMAV_ENABLED:
        return "unscanned"
    from app.services.clamav import ClamAVError, get_clamav

    try:
        result = await get_clamav().scan_bytes(data)
    except ClamAVError as exc:
        logger.info("generated media not scanned (%s)", exc)
        return "unscanned"
    if result.infected:
        raise MediaStoreError(f"The generated file was flagged by the virus scanner ({result.signature}).", 422)
    return "clean"


async def store_bytes(data: bytes, *, folder: str, stem: str, ext: str, mime: str, origin: str = "generated",
                      category: str | None = None, scan_status: str | None = None,
                      meta: dict[str, Any] | None = None, user_id: int | None = None,
                      project_id: int | None = None, note: str = "") -> WorkspaceFile:
    """Save ``data`` as ``<folder>/<stem>-<time>-<rand>.<ext>`` inside the workspace and record a WorkspaceFile.

    Goes through the Files module (``file_ops.commit_writes``: type policy, journaled all-or-nothing write, version
    history, search indexing) when it is installed. ``scan_status``: the caller's own ClamAV verdict for uploads;
    None = generated content (scanned here when the scanner is up)."""
    if not data:
        raise MediaError("nothing to save (empty file)")
    if scan_status is None:
        scan_status = await scan_generated(data)
    rel = unique_rel(folder, stem, ext)
    ops = _file_ops()
    if ops is not None:
        async with get_sessionmaker()() as db:
            await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                                what="files in the workspace")
            plan = ops.WritePlan(data=data, rel=rel, origin=origin[:24], project_id=project_id, meta=dict(meta or {}),
                                 note=note or ("Generated" if origin == "generated" else "Added"),
                                 scan_status=scan_status)
            try:
                rows = await ops.commit_writes(db, [plan], done=True, author="ai" if origin == "generated" else "user",
                                               note=plan.note, scan=False, user_id=user_id)
            except ops.FileOpError as exc:
                raise MediaStoreError(str(exc), int(getattr(exc, "status", 422) or 422)) from exc
            row = rows[0]
        with contextlib.suppress(Exception):
            await ops.queue_index([row.id], user_id=user_id)
        await sync(user_id, "file", "create", row.id, ops.file_dict(row) if hasattr(ops, "file_dict")
                   else file_public(row))
        return row
    target = workspace.resolve(rel)
    async with get_sessionmaker()() as db:
        await enforce_count(db, WorkspaceFile, "workspace_files", WorkspaceFile.deleted.is_(False),
                            what="files in the workspace")
        await asyncio.to_thread(_atomic_write, target, data)
        row = WorkspaceFile(path=rel, name=target.name, category=category or workspace.category_for(target.name),
                            mime=mime, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                            project_id=project_id, origin=origin, scan_status=scan_status,
                            meta={**(meta or {}), "mtime_ns": target.stat().st_mtime_ns})
        db.add(row)
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            target.unlink(missing_ok=True)
            raise
    await sync(user_id, "file", "create", row.id, file_public(row))
    return row


def file_path(row: WorkspaceFile) -> Path:
    """Absolute path of a workspace file (raises PathRejected for anything outside the workspace)."""
    return workspace.resolve(row.path)


async def get_file(file_id: int | None) -> WorkspaceFile | None:
    if not file_id:
        return None
    async with get_sessionmaker()() as db:
        return await db.get(WorkspaceFile, int(file_id))


async def read_file_bytes(file_id: int) -> tuple[WorkspaceFile, bytes]:
    row = await get_file(file_id)
    if row is None or row.deleted:
        raise MediaInputError("that file does not exist (or is in the recycle bin)")
    path = file_path(row)
    if not path.is_file():
        raise MediaInputError("the file is missing from the workspace")
    return row, await asyncio.to_thread(path.read_bytes)


async def delete_workspace_file(file_id: int | None, *, user_id: int | None = None) -> bool:
    """Permanently delete a file this feature owns (voice samples, avatars) after the user confirmed in a dialog:
    content, version history and thumbnails (recycle bin + purge of the Files module when it is installed)."""
    if not file_id:
        return False
    ops = _file_ops()
    if ops is not None and hasattr(ops, "trash_file") and hasattr(ops, "purge"):
        try:
            async with get_sessionmaker()() as db:
                row = await db.get(WorkspaceFile, int(file_id))
                if row is None:
                    return False
                if not row.deleted:
                    await ops.trash_file(db, row, user_id=user_id, by="media")
                await ops.purge(db, ids=[int(file_id)], user_id=user_id)
            for thumb in thumb_dir().glob(f"{int(file_id)}-*"):
                thumb.unlink(missing_ok=True)
            return True
        except Exception as exc:  # noqa: BLE001 - e.g. workspace locked by the integrity check: delete directly
            logger.warning("Files module could not delete file %s (%s); deleting it directly", file_id, exc)
    async with get_sessionmaker()() as db:
        row = await db.get(WorkspaceFile, int(file_id))
        if row is None:
            return False
        try:
            path = workspace.trash_root() / row.trash_path if row.deleted and row.trash_path else file_path(row)
        except workspace.PathRejected:
            path = None
        await db.delete(row)
        await db.commit()
    if path is not None:
        await asyncio.to_thread(path.unlink, True)
    versions = workspace.versions_root() / str(int(file_id))
    if versions.is_dir():
        import shutil

        await asyncio.to_thread(shutil.rmtree, versions, True)
    for thumb in thumb_dir().glob(f"{int(file_id)}-*"):
        thumb.unlink(missing_ok=True)
    await sync(user_id, "file", "delete", int(file_id))
    return True


# ---------------------------------------------------------------- thumbnails (cache, not workspace files)
def thumb_dir() -> Path:
    return get_settings().DATA_DIR / "cache" / "media-thumbs"


def _thumb_target(row: WorkspaceFile, size: int) -> Path:
    return thumb_dir() / f"{row.id}-{(row.sha256 or 'x')[:16]}-{size}.jpg"


def _build_thumb(src: Path, target: Path, size: int) -> None:
    from PIL import Image, ImageOps

    with Image.open(src) as img:
        img = ImageOps.exif_transpose(img)
        img.thumbnail((size, size))
        if img.mode not in ("RGB", "L"):
            background = Image.new("RGB", img.size, (18, 20, 28))
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
        img.save(tmp, format="JPEG", quality=84, optimize=True)
        os.replace(tmp, target)


async def ensure_thumbnail(row: WorkspaceFile, size: int = 480) -> Path | None:
    target = _thumb_target(row, size)
    if target.is_file():
        return target
    try:
        src = file_path(row)
    except workspace.PathRejected:
        return None
    if not src.is_file():
        return None
    try:
        await asyncio.to_thread(_build_thumb, src, target, size)
    except Exception as exc:  # noqa: BLE001 - not decodable: the caller serves the original
        logger.debug("thumbnail failed for file %s: %s", row.id, exc)
        return None
    return target


# ---------------------------------------------------------------- media items
async def create_item(*, kind: str, title: str, file_id: int | None = None, url: str | None = None,
                      source: str = "generated", moods: Iterable[str] | None = None, tags: Iterable[str] | None = None,
                      prompt: str | None = None, meta: dict[str, Any] | None = None,
                      user_id: int | None = None) -> MediaItem:
    if kind not in MEDIA_KINDS:
        raise MediaInputError(f"unknown media kind {kind!r}")
    async with get_sessionmaker()() as db:
        count = int((await db.execute(select(func.count()).select_from(MediaItem))).scalar_one())
        if count >= MEDIA_ITEMS_MAX:
            raise LimitExceeded("media_items", MEDIA_ITEMS_MAX, "items in the media library")
        item = MediaItem(kind=kind, title=clean_text(title, 200) or kind.title(), file_id=file_id, url=url,
                         source=source, moods=norm_tags(moods, 6), tags=norm_tags(tags), prompt=prompt or None,
                         meta=meta or {})
        db.add(item)
        await db.commit()
        file_row = await db.get(WorkspaceFile, file_id) if file_id else None
    data = item_dict(item, file_row)
    await sync(user_id, "media", "create", item.id, data)
    return item


def youtube_urls(video_id: str) -> dict[str, str]:
    return {"url": f"https://www.youtube.com/watch?v={video_id}",
            "embed_url": f"https://www.youtube-nocookie.com/embed/{video_id}",
            "thumb": f"/api/media/youtube/thumb/{video_id}"}


def item_dict(item: MediaItem, file_row: WorkspaceFile | None = None) -> dict[str, Any]:
    meta = dict(item.meta or {})
    base = f"/api/media/items/{item.id}"
    url = f"{base}/file" if item.file_id else item.url
    thumb = None
    embed_url = None
    if item.file_id and item.kind == "image":
        thumb = f"{base}/thumb"
    elif meta.get("cover_item_id"):
        thumb = f"/api/media/items/{int(meta['cover_item_id'])}/thumb"
    video_id = meta.get("video_id")
    if video_id:
        yt = youtube_urls(str(video_id))
        thumb = thumb or yt["thumb"]
        embed_url = yt["embed_url"]
    public_meta = {k: v for k, v in meta.items() if k in (
        "width", "height", "aspect", "seed", "duration", "bpm", "key", "instrumental", "lyrics", "category",
        "cover_item_id", "video_id", "channel", "generator", "purpose", "job_id", "music_item_id", "mime")}
    return {
        "id": item.id, "kind": item.kind, "title": item.title, "url": url, "thumb": thumb, "embed_url": embed_url,
        "external_url": item.url, "source": item.source, "moods": list(item.moods or []),
        "tags": list(item.tags or []), "category": meta.get("category") or "", "prompt": item.prompt or "",
        "meta": public_meta, "plays": item.plays, "favorite": bool(item.favorite), "file_id": item.file_id,
        "mime": file_row.mime if file_row is not None else meta.get("mime"),
        "size": file_row.size if file_row is not None else None,
        "download_url": f"{base}/file?download=1" if item.file_id else None,
        "created_at": iso_utc(item.created_at),
        "updated_at": iso_utc(item.updated_at),
    }


def artifact_for(item: MediaItem) -> dict[str, Any]:
    """Chat artifact for a library item (chat.js renders image / audio / link)."""
    data = item_dict(item)
    if item.kind == "image":
        return {"type": "image", "url": data["url"], "thumb": data["thumb"], "title": item.title,
                "media_id": item.id, "file_id": item.file_id}
    if item.kind == "music":
        return {"type": "audio", "url": data["url"], "title": item.title, "media_id": item.id,
                "file_id": item.file_id, "cover": data["thumb"]}
    if item.kind == "video" and item.file_id:
        return {"type": "file", "url": data["url"], "title": f"▶ {item.title}", "media_id": item.id,
                "file_id": item.file_id}
    return {"type": "link", "url": data["external_url"] or data["url"], "title": f"▶ {item.title}",
            "media_id": item.id, "embed_url": data["embed_url"]}
