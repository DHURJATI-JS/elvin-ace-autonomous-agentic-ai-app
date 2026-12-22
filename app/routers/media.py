"""Media library page + APIs: FLUX images, ACE-Step music, uploads, YouTube links, the mood companion.

Page: ``/media`` (nav "Create"). The boilerplate's optional public static folder ``media`` (EXTRA_STATIC_DIRS) is
mounted at ``/media`` by default and the app refuses routes that collide with a static mount, so while that folder
is configured the page is served at ``/library`` instead (see the module report); once ``EXTRA_STATIC_DIRS`` no
longer claims ``/media`` the page moves to ``/media`` automatically and ``/library`` redirects there.

APIs (all need login; unsafe methods need CSRF; AI work goes through the queue so send buttons respect it):

    GET    /api/media/items                 ?kind=&mood=&tag=&q=&favorite=&source=&category=&offset=&limit=
    POST   /api/media/items                 register a workspace file {file_id, rights} or a YouTube video
    GET    /api/media/items/{id}            PATCH {title, moods, tags, favorite, category}   DELETE (library only)
    POST   /api/media/items/{id}/play       play counter (synced)
    GET    /api/media/items/{id}/file       the file (Range requests for seeking; ?download=1)
    GET    /api/media/items/{id}/thumb      cached JPEG thumbnail of an image
    POST   /api/media/upload                multipart file + rights (ClamAV, fail closed) -> library item
    GET    /api/media/features              image / music / voice / stt availability (+ reasons) and limits
    POST   /api/media/generate/image|music|auto   -> {"job_id"} (queued; 503 when the runtime is not installed)
    GET    /api/media/youtube/search        ?q=&mood=  (regex-parsed results via safe_http)
    GET    /api/media/youtube/thumb/{id}    proxied thumbnail (CSP img-src 'self')
    GET    /api/mood/current                current scope mood + what kind of media fits it
    GET    /api/mood/suggestions            ?mood=&q=&kind=&youtube=  library first, then YouTube
    POST   /api/mood/today                  queued "tell me what to do today" plan -> {"job_id"}
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.security_headers import build_csp
from app.core.templating import render
from app.decorators.auth import CurrentUser
from app.services import workspace
from app.services.media import common, images, library, music, youtube
from app.services.media import mood as mood_svc
from app.services.media.library import UploadRefused
from app.services.queue import enqueue
from app.services.storage import clean_filename

logger = logging.getLogger(__name__)

router = APIRouter(tags=["media"])
ROUTER_ORDER = 60


def _static_owns(url: str) -> bool:
    """True when a static folder is mounted at ``url`` (a page route there would stop the app from starting)."""
    from app.core.static import normalize_url_prefix, parse_static_spec

    settings = get_settings()
    taken: set[str] = set()
    specs = [("static", settings.STATIC_URL)]
    for spec in settings.EXTRA_STATIC_DIRS:
        name, folder_url, _path = parse_static_spec(spec)
        specs.append((name, folder_url or f"/{name}"))
    for _name, folder_url in specs:
        try:
            taken.add(normalize_url_prefix(folder_url or ""))
        except ValueError:
            continue
    return any(url == t or url.startswith(t + "/") for t in taken)


PAGE_PATH = "/media" if not _static_owns("/media") else "/library"
NAV = [{"label": "Media", "href": PAGE_PATH, "icon": "image", "order": 10, "group": "Create"}]
STREAM_CACHE = {"Cache-Control": "private, max-age=600"}


def youtube_embeds_allowed() -> bool:
    return any("youtube" in src for src in build_csp(get_settings())["frame-src"])


def feature_payload() -> dict[str, Any]:
    return {
        "image": common.feature("image"), "music": common.feature("music"),
        "voice": common.feature("voice"), "stt": common.feature("stt"),
        "limits": {"images_per_request": LIMITS["images_per_request"],
                   "music_seconds_max": LIMITS["music_seconds_max"], "music_seconds_min": music.DURATION_MIN,
                   "upload_mb": get_settings().MAX_UPLOAD_SIZE_MB, "media_items_max": common.MEDIA_ITEMS_MAX},
        "aspects": {k: list(v) for k, v in images.ASPECTS.items()},
        "moods": list(common.MOODS),
        "youtube_embeds": youtube_embeds_allowed(),
    }


def files_upload_available(request: Request) -> bool:
    try:
        from fastapi.routing import iter_route_contexts

        return any(getattr(ctx, "path", "") == "/api/files/upload" for ctx in iter_route_contexts(request.app.routes))
    except Exception:  # noqa: BLE001 - only a UI hint: the page falls back to its own upload
        return False


# ------------------------------------------------------------------------------------------------ page
@router.get(PAGE_PATH, response_class=HTMLResponse, name="media_page")
async def media_page(request: Request, user: CurrentUser) -> Response:
    return render("media/index.html", {"title": "Media", "features": feature_payload(), "page_path": PAGE_PATH,
                                       "files_upload": files_upload_available(request),
                                       "moods": common.MOODS})


if PAGE_PATH == "/media":
    @router.get("/library", include_in_schema=False)
    async def library_alias(user: CurrentUser) -> RedirectResponse:
        return RedirectResponse("/media", status_code=303)


# ------------------------------------------------------------------------------------------------ library
class ItemPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    moods: list[str] | None = Field(default=None, max_length=6)
    tags: list[str] | None = Field(default=None, max_length=12)
    favorite: bool | None = None
    category: str | None = Field(default=None, max_length=40)


class YouTubeRef(BaseModel):
    video_id: str = Field(pattern=r"^[A-Za-z0-9_-]{11}$")
    title: str = Field(default="YouTube video", max_length=200)
    channel: str = Field(default="", max_length=120)
    duration: str = Field(default="", max_length=12)


class RegisterBody(BaseModel):
    file_id: int | None = None
    youtube: YouTubeRef | None = None
    rights: bool = False
    title: str | None = Field(default=None, max_length=200)
    moods: list[str] = Field(default_factory=list, max_length=6)
    tags: list[str] = Field(default_factory=list, max_length=12)


@router.get("/api/media/items")
async def api_items(user: CurrentUser, kind: str = "", mood: str = "", tag: str = "", q: str = "",
                    favorite: bool = False, source: str = "", category: str = "", offset: int = 0,
                    limit: int = 24) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=24, maximum=100)
    items, more, total = await library.list_items(kind=kind[:40] or None, mood=mood[:120] or None,
                                                  tag=tag[:40] or None, q=q[:100] or None, favorite=favorite,
                                                  source=source[:16] or None, category=category[:40] or None,
                                                  offset=off, limit=lim)
    return page(items, off, lim, more, total)


@router.post("/api/media/items")
async def api_register(body: RegisterBody, user: CurrentUser) -> dict[str, Any]:
    try:
        if body.youtube is not None:
            saved = await library.save_link(body.youtube.model_dump(), moods=body.moods, user_id=user.id)
            return common.item_dict(saved)
        if body.file_id is None:
            raise HTTPException(422, "Send a file_id (a workspace file) or a youtube video.")
        return await library.register_file(body.file_id, rights=body.rights, title=body.title, moods=body.moods,
                                           tags=body.tags, user_id=user.id)
    except UploadRefused as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/api/media/items/{item_id}")
async def api_item(item_id: int, user: CurrentUser) -> dict[str, Any]:
    found = await library.get_item(item_id)
    if found is None:
        raise HTTPException(404, "media item not found")
    return common.item_dict(*found)


@router.patch("/api/media/items/{item_id}")
async def api_patch_item(item_id: int, body: ItemPatch, user: CurrentUser) -> dict[str, Any]:
    data = await library.update_item(item_id, body.model_dump(exclude_unset=True), user_id=user.id)
    if data is None:
        raise HTTPException(404, "media item not found")
    return data


@router.delete("/api/media/items/{item_id}")
async def api_delete_item(item_id: int, user: CurrentUser) -> dict[str, Any]:
    """Removes the entry from the library after the UI's confirmation dialog; the file stays in Files."""
    if not await library.remove_item(item_id, user_id=user.id):
        raise HTTPException(404, "media item not found")
    return {"ok": True, "file_kept": True}


@router.post("/api/media/items/{item_id}/play")
async def api_play(item_id: int, user: CurrentUser) -> dict[str, Any]:
    data = await library.count_play(item_id, user_id=user.id)
    if data is None:
        raise HTTPException(404, "media item not found")
    return data


async def _item_file(item_id: int) -> tuple[Any, Any, Any]:
    found = await library.get_item(item_id)
    if found is None or not found[0].file_id:
        raise HTTPException(404, "media item has no file")
    item, row = found
    if row is None or row.deleted:
        raise HTTPException(404, "the file was deleted or moved to the recycle bin")
    if row.scan_status == "quarantined":
        raise HTTPException(403, "the file is quarantined")
    try:
        path = common.file_path(row)
    except workspace.PathRejected as exc:
        raise HTTPException(404, "file not found") from exc
    if not path.is_file():
        raise HTTPException(404, "the file is missing from the workspace")
    return item, row, path


@router.get("/api/media/items/{item_id}/file")
async def api_item_file(item_id: int, user: CurrentUser, download: bool = False) -> Response:
    _item, row, path = await _item_file(item_id)
    return FileResponse(path, media_type=row.mime or "application/octet-stream", filename=row.name,
                        content_disposition_type="attachment" if download else "inline", headers=STREAM_CACHE)


@router.get("/api/media/items/{item_id}/thumb")
async def api_item_thumb(item_id: int, user: CurrentUser) -> Response:
    item, row, path = await _item_file(item_id)
    if item.kind != "image":
        raise HTTPException(404, "only images have thumbnails")
    thumb = await common.ensure_thumbnail(row)
    if thumb is not None:
        return FileResponse(thumb, media_type="image/jpeg", headers=STREAM_CACHE)
    return FileResponse(path, media_type=row.mime or "image/png", headers=STREAM_CACHE)


async def read_capped(upload: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(1024 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"The file is larger than {limit / (1024 * 1024):g} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


def _split(value: str) -> list[str]:
    return [p.strip() for p in (value or "").split(",") if p.strip()][:12]


@router.post("/api/media/upload")
async def api_upload(user: CurrentUser, file: UploadFile = File(...), rights: bool = Form(False),
                     title: str = Form("", max_length=200), moods: str = Form("", max_length=300),
                     tags: str = Form("", max_length=600), kind: str = Form("", max_length=12)) -> dict[str, Any]:
    if not rights:
        raise HTTPException(422, f"Please confirm: {library.RIGHTS_TEXT}")
    limit_mb = max(get_settings().MAX_UPLOAD_SIZE_MB, common.IMAGE_UPLOAD_MAX_MB)
    data = await read_capped(file, int(limit_mb * 1024 * 1024))
    try:
        return await library.upload(data, filename=clean_filename(file.filename), rights=rights,
                                    title=title.strip() or None, moods=_split(moods), tags=_split(tags),
                                    declared_kind=kind or None, user_id=user.id)
    except UploadRefused as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/api/media/features")
async def api_features(user: CurrentUser) -> dict[str, Any]:
    return feature_payload()


# ------------------------------------------------------------------------------------------------ generation
class ImageGen(BaseModel):
    prompt: str = Field(min_length=3, max_length=images.PROMPT_MAX)
    count: int = Field(default=1, ge=1, le=LIMITS["images_per_request"])
    aspect: Literal["square", "landscape", "portrait", "slide"] = "square"
    purpose: str | None = Field(default=None, max_length=40)
    title: str | None = Field(default=None, max_length=120)
    moods: list[str] = Field(default_factory=list, max_length=6)


class MusicGen(BaseModel):
    prompt: str = Field(min_length=3, max_length=music.PROMPT_MAX)
    lyrics: str = Field(default="", max_length=music.LYRICS_MAX)
    duration: int = Field(default=music.DEFAULT_DURATION, ge=music.DURATION_MIN, le=LIMITS["music_seconds_max"])
    instrumental: bool | None = None
    with_cover: bool = False
    title: str | None = Field(default=None, max_length=120)
    moods: list[str] = Field(default_factory=list, max_length=6)


class AutoGen(BaseModel):
    request: str = Field(min_length=3, max_length=2000)
    count: int | None = Field(default=None, ge=1, le=LIMITS["images_per_request"])
    duration: int | None = Field(default=None, ge=music.DURATION_MIN, le=LIMITS["music_seconds_max"])


def _require(feature_name: str) -> None:
    status = common.feature(feature_name)
    if not status.get("available"):
        raise HTTPException(503, str(common.MediaUnavailable(feature_name, str(status.get("reason") or ""))))


def _idem(request: Request) -> str | None:
    key = request.headers.get("x-idempotency-key", "").strip()
    return f"media:{key}"[:80] if key else None


@router.post("/api/media/generate/image")
async def api_generate_image(body: ImageGen, request: Request, user: CurrentUser) -> dict[str, Any]:
    _require("image")
    await spam_guard(user.id, f"media.image:{body.prompt}")
    job_id = await enqueue("media.image", body.model_dump(), title=f"Image: {body.prompt[:48]}", user_id=user.id,
                           idempotency_key=_idem(request))
    return {"job_id": job_id, "kind": "image"}


@router.post("/api/media/generate/music")
async def api_generate_music(body: MusicGen, request: Request, user: CurrentUser) -> dict[str, Any]:
    _require("music")
    await spam_guard(user.id, f"media.music:{body.prompt}")
    job_id = await enqueue("media.music", body.model_dump(), title=f"Music: {body.prompt[:48]}", user_id=user.id,
                           idempotency_key=_idem(request))
    return {"job_id": job_id, "kind": "music", "cover": body.with_cover and common.feature("image")["available"]}


@router.post("/api/media/generate/auto")
async def api_generate_auto(body: AutoGen, request: Request, user: CurrentUser) -> dict[str, Any]:
    if not common.feature("image").get("available") and not common.feature("music").get("available"):
        raise HTTPException(503, "Neither FLUX nor ACE-Step is installed, so nothing can be generated.")
    await spam_guard(user.id, f"media.auto:{body.request}")
    overrides = {k: v for k, v in {"count": body.count, "duration": body.duration}.items() if v}
    job_id = await enqueue("media.auto", {"request": body.request, "overrides": overrides},
                           title=f"Create: {body.request[:48]}", user_id=user.id, idempotency_key=_idem(request))
    return {"job_id": job_id, "kind": "auto"}


# ------------------------------------------------------------------------------------------------ youtube
@router.get("/api/media/youtube/search")
async def api_youtube_search(user: CurrentUser, q: str = "", mood: str = "", limit: int = 6) -> dict[str, Any]:
    ctx = await mood_svc.mood_context()
    query = " ".join(q.split())[:120]
    if not query:
        if not mood:
            raise HTTPException(400, "Send a search text (q) or a mood.")
        target, _why = mood_svc.media_target(mood[:40], None)
        query = mood_svc.TARGETS[target]["queries"][0]
    try:
        results = await youtube.search(query, limit=max(1, min(limit, 12)), careful=ctx["careful"])
    except youtube.YouTubeError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"items": results, "query": query, "embeds_allowed": youtube_embeds_allowed(), "careful": ctx["careful"]}


@router.get("/api/media/youtube/thumb/{video_id}")
async def api_youtube_thumb(video_id: str, user: CurrentUser) -> Response:
    if not youtube.VIDEO_ID_RE.match(video_id):
        raise HTTPException(404, "invalid video id")
    try:
        data = await youtube.thumbnail(video_id)
    except (youtube.YouTubeError, ValueError) as exc:
        raise HTTPException(404, "no thumbnail") from exc
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------------------------------------------ mood companion
@router.get("/api/mood/current")
async def api_mood_current(user: CurrentUser) -> dict[str, Any]:
    ctx = await mood_svc.mood_context()
    target, why = mood_svc.media_target(None, ctx["mood"])
    return {"mood": ctx["mood"], "careful": ctx["careful"], "target": target,
            "label": mood_svc.TARGETS[target]["label"], "why": why, "disclaimer": mood_svc.DISCLAIMER}


@router.get("/api/mood/suggestions")
async def api_mood_suggestions(user: CurrentUser, mood_word: str = Query("", alias="mood", max_length=40),
                               q: str = "", kind: str = "", youtube_results: bool = Query(False, alias="youtube"),
                               limit: int = 4) -> dict[str, Any]:
    result = await mood_svc.suggestions(mood=mood_word[:40] or None, query=q[:100] or None, kind=kind[:12] or None,
                                    youtube_limit=max(0, min(limit, 8)), include_youtube=youtube_results)
    result["embeds_allowed"] = youtube_embeds_allowed()
    return result


@router.post("/api/mood/today")
async def api_mood_today(request: Request, user: CurrentUser) -> dict[str, Any]:
    job_id = await enqueue("mood.today", {}, title="Plan my day", user_id=user.id, idempotency_key=_idem(request))
    return {"job_id": job_id}
