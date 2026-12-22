"""The media library: generated + uploaded images, music and videos, plus saved YouTube links.

* ``list_items`` - filters (kind, mood, tag, text, favourites, source, category) + offset/limit pagination.
* ``upload`` - an uploaded file: size cap, magic-byte type check (never the name), ClamAV scan (fail closed when the
  scanner is enabled but unreachable), stored in the right workspace folder, registered as a MediaItem. The user
  must confirm they own the rights (checkbox) - checked here, not only in the browser.
* ``register_file`` - an existing workspace file (e.g. uploaded through the Files module) joins the library.
* ``save_link`` - a YouTube video as a library entry (mood-tagged, so the mood companion finds it next time).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.services import workspace
from app.services.clamav import ClamAVError, ClamAVSizeLimitExceeded, ClamAVUnavailable, get_clamav
from app.services.media import common
from app.services.media.common import MediaInputError
from app.services.realtime import sync

logger = logging.getLogger(__name__)

RIGHTS_TEXT = "I own this media or have permission to use it."


class UploadRefused(MediaInputError):
    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def detect_kind(head: bytes, declared: str | None = None) -> tuple[str, str, str]:
    """(kind, ext, mime) from the first bytes. ``declared`` (image|music|video) only breaks ties (WebM, Ogg)."""
    image = common.sniff_image(head)
    if image:
        return "image", image[0], image[1]
    if declared == "music" and head[:4] == b"\x1a\x45\xdf\xa3":
        return "music", "webm", "audio/webm"
    audio = common.sniff_audio(head)
    if audio:
        return "music", audio[0], audio[1]
    video = common.sniff_video(head)
    if video:
        return "video", video[0], video[1]
    raise UploadRefused("Unsupported file: upload PNG, JPEG, GIF or WebP images; MP3, WAV, FLAC, Ogg or M4A audio; "
                        "MP4, WebM, MOV or AVI video.", 415)


async def scan_upload(data: bytes) -> str:
    """ClamAV verdict for uploaded bytes: "clean" / "unscanned" (scanner switched off). Raises UploadRefused."""
    settings = get_settings()
    if not settings.CLAMAV_ENABLED:
        return "unscanned"
    try:
        result = await get_clamav().scan_bytes(data)
    except ClamAVUnavailable as exc:
        if settings.CLAMAV_FAIL_OPEN:
            logger.warning("ClamAV unreachable, accepting the upload unscanned (CLAMAV_FAIL_OPEN): %s", exc)
            return "unscanned"
        raise UploadRefused("The virus scanner is not reachable, so the file was refused. Try again shortly.",
                            503) from exc
    except ClamAVSizeLimitExceeded as exc:
        raise UploadRefused("The file is too large to be virus-scanned.", 413) from exc
    except ClamAVError as exc:
        raise UploadRefused(f"The file could not be virus-scanned ({exc}).", 422) from exc
    if result.infected:
        raise UploadRefused(f"Malware detected ({result.signature}) - the file was refused.", 422)
    return "clean"


def _like(column: Any, value: str) -> Any:
    return cast(column, String).like(f'%"{value}"%')


def not_in_bin() -> Any:
    """An entry whose file is in the recycle bin (or was deleted for good) is not in the library; it is back as soon as
    the file is restored. Saved links have no file."""
    there = select(WorkspaceFile.id).where(WorkspaceFile.id == MediaItem.file_id, WorkspaceFile.deleted.is_(False))
    return or_(MediaItem.file_id.is_(None), there.exists())


async def list_items(*, kind: str | None = None, mood: str | None = None, tag: str | None = None,
                     q: str | None = None, favorite: bool | None = None, source: str | None = None,
                     category: str | None = None, ids: list[int] | None = None, offset: int = 0,
                     limit: int = 30) -> tuple[list[dict[str, Any]], bool, int]:
    stmt = select(MediaItem).where(not_in_bin())
    if kind:
        kinds = [k for k in kind.split(",") if k in common.MEDIA_KINDS]
        if kinds:
            stmt = stmt.where(MediaItem.kind.in_(kinds))
    if mood:
        moods = common.norm_tags(mood.split(","), 8)
        if moods:
            stmt = stmt.where(or_(*[_like(MediaItem.moods, m) for m in moods]))
    if tag:
        tags = common.norm_tags([tag], 1)
        if tags:
            stmt = stmt.where(_like(MediaItem.tags, tags[0]))
    if q:
        needle = f"%{common.clean_text(q, 100).lower()}%"
        stmt = stmt.where(or_(func.lower(MediaItem.title).like(needle), cast(MediaItem.tags, String).like(needle)))
    if favorite:
        stmt = stmt.where(MediaItem.favorite.is_(True))
    if source:
        stmt = stmt.where(MediaItem.source == source)
    if category:
        stmt = stmt.where(cast(MediaItem.meta, String).like(f'%"category": "{common.clean_text(category, 40)}"%'))
    if ids:
        stmt = stmt.where(MediaItem.id.in_(ids))
    async with get_sessionmaker()() as db:
        total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
        rows = (await db.execute(stmt.order_by(MediaItem.created_at.desc(), MediaItem.id.desc())
                                 .offset(offset).limit(limit + 1))).scalars().all()
        page_rows = list(rows[:limit])
        file_ids = [r.file_id for r in page_rows if r.file_id]
        files = {}
        if file_ids:
            files = {f.id: f for f in (await db.execute(select(WorkspaceFile)
                                                        .where(WorkspaceFile.id.in_(file_ids)))).scalars()}
    items = [common.item_dict(r, files.get(r.file_id)) for r in page_rows]
    return items, len(rows) > limit, total


async def get_item(item_id: int) -> tuple[MediaItem, WorkspaceFile | None] | None:
    async with get_sessionmaker()() as db:
        item = await db.get(MediaItem, item_id)
        if item is None:
            return None
        file_row = await db.get(WorkspaceFile, item.file_id) if item.file_id else None
        return item, file_row


async def update_item(item_id: int, changes: dict[str, Any], *, user_id: int | None) -> dict[str, Any] | None:
    async with get_sessionmaker()() as db:
        item = await db.get(MediaItem, item_id)
        if item is None:
            return None
        if changes.get("title") is not None:
            item.title = common.clean_text(changes["title"], 200) or item.title
        if changes.get("moods") is not None:
            item.moods = common.norm_tags(changes["moods"], 6)
        if changes.get("tags") is not None:
            item.tags = common.norm_tags(changes["tags"])
        if changes.get("favorite") is not None:
            item.favorite = bool(changes["favorite"])
        if changes.get("category") is not None:
            item.meta = {**(item.meta or {}), "category": common.clean_text(changes["category"], 40)}
            flag_modified(item, "meta")
        await db.commit()
        file_row = await db.get(WorkspaceFile, item.file_id) if item.file_id else None
        data = common.item_dict(item, file_row)
    await sync(user_id, "media", "update", item_id, data)
    return data


async def count_play(item_id: int, *, user_id: int | None) -> dict[str, Any] | None:
    async with get_sessionmaker()() as db:
        item = await db.get(MediaItem, item_id)
        if item is None:
            return None
        item.plays = (item.plays or 0) + 1
        await db.commit()
        data = {"id": item.id, "plays": item.plays}
    await sync(user_id, "media_stats", "play", item_id, data)  # not "media": lists must not reload on every play
    return data


async def remove_item(item_id: int, *, user_id: int | None) -> bool:
    """Removes the library entry only - the file itself stays in the workspace (Files page / recycle bin)."""
    async with get_sessionmaker()() as db:
        item = await db.get(MediaItem, item_id)
        if item is None:
            return False
        linked = [v for k, v in (item.meta or {}).items() if k in ("cover_item_id", "music_item_id")]
        await db.delete(item)
        for other_id in linked:
            other = await db.get(MediaItem, int(other_id))
            if other is not None:
                other.meta = {k: v for k, v in (other.meta or {}).items()
                              if k not in ("cover_item_id", "music_item_id") or int(v) != item_id}
                flag_modified(other, "meta")
        await db.commit()
    await sync(user_id, "media", "delete", item_id)
    return True


async def upload(data: bytes, *, filename: str, rights: bool, title: str | None = None,
                 moods: list[str] | None = None, tags: list[str] | None = None, declared_kind: str | None = None,
                 user_id: int | None = None) -> dict[str, Any]:
    if not rights:
        raise UploadRefused(f"Please confirm: {RIGHTS_TEXT}", 422)
    if not data:
        raise UploadRefused("The file is empty.", 422)
    kind, ext, mime = detect_kind(data[:64], declared_kind)
    limit_mb = common.IMAGE_UPLOAD_MAX_MB if kind == "image" else get_settings().MAX_UPLOAD_SIZE_MB
    if len(data) > limit_mb * 1024 * 1024:
        raise UploadRefused(f"The file is larger than {limit_mb:g} MB.", 413)
    if kind == "image":
        _verify_image(data)
    scan_status = await scan_upload(data)
    stem = (title or filename.rsplit(".", 1)[0] or kind)[:60]
    try:
        # the folder follows the extension's category (the Files module's rule), the library kind may differ
        folder = workspace.category_folder(workspace.category_for(f"file.{ext}"))
        row = await common.store_bytes(data, folder=folder, stem=stem, ext=ext, mime=mime,
                                       origin="upload", scan_status=scan_status,
                                       meta={"uploaded_as": common.clean_text(filename, 120)}, user_id=user_id)
    except common.MediaStoreError as exc:
        raise UploadRefused(str(exc), exc.status_code) from exc
    if kind == "image":
        await common.ensure_thumbnail(row)
    item = await common.create_item(kind=kind, title=title or filename.rsplit(".", 1)[0] or kind.title(),
                                    file_id=row.id, source="upload", moods=moods, tags=tags,
                                    meta={"category": "upload", "rights_confirmed": True, "mime": mime},
                                    user_id=user_id)
    return common.item_dict(item, row)


def _verify_image(data: bytes) -> None:
    import io

    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception as exc:
        raise UploadRefused("The image file is damaged or not really an image.", 422) from exc


async def register_file(file_id: int, *, rights: bool, title: str | None = None, moods: list[str] | None = None,
                        tags: list[str] | None = None, user_id: int | None = None) -> dict[str, Any]:
    """Add an existing workspace file (already scanned by the Files module) to the library."""
    if not rights:
        raise UploadRefused(f"Please confirm: {RIGHTS_TEXT}", 422)
    async with get_sessionmaker()() as db:
        row = await db.get(WorkspaceFile, int(file_id))
        existing = (await db.execute(select(MediaItem.id).where(MediaItem.file_id == int(file_id)))).scalar()
    if row is None or row.deleted:
        raise UploadRefused("That file does not exist.", 404)
    if existing:
        raise UploadRefused("That file is already in the media library.", 409)
    if row.scan_status == "quarantined":
        raise UploadRefused("That file is quarantined.", 422)
    path = common.file_path(row)
    if not path.is_file():
        raise UploadRefused("The file is missing from the workspace.", 404)
    head = await asyncio.to_thread(_read_head, path)
    kind, _ext, mime = detect_kind(head)
    if kind == "image":
        await common.ensure_thumbnail(row)
    item = await common.create_item(kind=kind, title=title or row.name.rsplit(".", 1)[0], file_id=row.id,
                                    source="upload", moods=moods, tags=tags,
                                    meta={"category": "upload", "rights_confirmed": True, "mime": mime},
                                    user_id=user_id)
    return common.item_dict(item, row)


def _read_head(path: Any, size: int = 64) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(size)


async def find_link(video_id: str) -> MediaItem | None:
    async with get_sessionmaker()() as db:
        return (await db.execute(select(MediaItem).where(_like(MediaItem.meta, video_id),
                                                         MediaItem.source == "youtube").limit(1))).scalar()


async def save_link(video: dict[str, Any], *, moods: list[str] | None = None, user_id: int | None = None) -> MediaItem:
    """A YouTube video as a library entry (deduplicated by video id; moods are merged)."""
    video_id = str(video["video_id"])
    existing = await find_link(video_id)
    if existing is not None:
        merged = common.norm_tags([*(existing.moods or []), *(moods or [])], 6)
        if merged != list(existing.moods or []):
            await update_item(existing.id, {"moods": merged}, user_id=user_id)
            existing.moods = merged
        return existing
    urls = common.youtube_urls(video_id)
    return await common.create_item(kind="video", title=video.get("title") or "YouTube video", url=urls["url"],
                                    source="youtube", moods=moods, tags=["youtube"],
                                    meta={"video_id": video_id, "channel": video.get("channel"),
                                          "duration": video.get("duration"), "category": "youtube"},
                                    user_id=user_id)
