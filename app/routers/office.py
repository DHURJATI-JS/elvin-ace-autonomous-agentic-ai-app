"""Office suite: hub + editors (documents, spreadsheets, presentations), slideshow mode and the JSON API.

Pages: /office · /office/doc/{id} · /office/sheet/{id} · /office/slides/{id} · /office/{doc|slides}/{id}/present
API (all need a session; unsafe methods need the CSRF header):
  GET/POST /api/office/files · GET/PUT/PATCH/DELETE /api/office/files/{id}
  POST /api/office/files/{id}/duplicate
  (create and duplicate take an optional ``folder``: "New ..." in a folder of the Files page; it must be allowed to
  hold the kind - its category folder or a sub-folder of it, or a project folder - otherwise 400)
  GET /api/office/files/{id}/versions[/{n}] · GET /api/office/files/{id}/export?format=…
  POST /api/office/files/{id}/export (save a copy in the workspace)
  POST /api/office/import · POST /api/office/convert · GET/POST /api/office/media · GET /api/office/media/{id}
  GET /api/office/features · POST /api/office/ai/create · POST /api/office/files/{id}/ai-edit
  POST /api/office/background
Every change is broadcast with sync(user, "office", ...) so the hub and open editors on other devices update live.
"""

from __future__ import annotations

import functools
import io
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.guards import page, page_args, spam_guard
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services.office import convert, flux, model, store
from app.services.office.store import Conflict, OfficeError
from app.services.queue import enqueue

logger = logging.getLogger(__name__)

router = APIRouter(tags=["office"])
ROUTER_ORDER = 60
NAV = [{"label": "Office", "href": "/office", "icon": "doc", "order": 20, "group": "Create"}]

MAX_IMAGE_BYTES = 15 * 1024 * 1024
Kind = Literal["doc", "sheet", "slides"]
KIND_PATH = {"doc": "doc", "sheet": "sheet", "slides": "slides"}


def office_errors(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """OfficeError -> JSON ``{"detail": ..., **extra}`` with its status (409 conflicts carry the current version)."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except OfficeError as exc:
            body = {"detail": exc.message, **exc.extra}
            if isinstance(exc, Conflict):
                body["conflict"] = True
            return JSONResponse(body, status_code=exc.status_code)

    return wrapper


def _disposition(filename: str) -> str:
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\;' else "_" for c in filename) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _page_context(wf: Any, kind: str, title: str) -> dict[str, Any]:
    return {"title": title, "file": store.file_info(wf), "kind": kind, "meta": model.client_meta(),
            "flux": flux.status(), "export_formats": convert.export_formats(kind)}


# =========================================================================== pages
@router.get("/office", response_class=HTMLResponse, name="office_hub")
async def office_hub(user: CurrentUser) -> Response:
    return render("office/hub.html", {"title": "Office", "meta": model.client_meta(), "flux": flux.status()})


async def _editor(db: Any, file_id: int, kind: str, template: str) -> Response:
    try:
        wf = await store.get_file(db, file_id)
    except OfficeError:
        raise HTTPException(404, "file not found") from None
    real = store.kind_of(wf)
    if real != kind:
        return RedirectResponse(store.editor_url(real or "doc", wf.id), status_code=303)
    title = ((wf.meta or {}).get("office") or {}).get("title") or wf.name
    return render(template, _page_context(wf, kind, title))


@router.get("/office/doc/{file_id}", response_class=HTMLResponse, name="office_doc")
async def doc_page(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    return await _editor(db, file_id, "doc", "office/doc.html")


@router.get("/office/sheet/{file_id}", response_class=HTMLResponse, name="office_sheet")
async def sheet_page(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    return await _editor(db, file_id, "sheet", "office/sheet.html")


@router.get("/office/slides/{file_id}", response_class=HTMLResponse, name="office_slides")
async def slides_page(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    return await _editor(db, file_id, "slides", "office/slides.html")


@router.get("/office/slides/{file_id}/present", response_class=HTMLResponse, name="office_slides_present")
async def slides_present(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    return await _editor(db, file_id, "slides", "office/present.html")


@router.get("/office/doc/{file_id}/present", response_class=HTMLResponse, name="office_doc_present")
async def doc_present(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    return await _editor(db, file_id, "doc", "office/present.html")


# =========================================================================== files API
class NewFile(BaseModel):
    kind: Kind
    title: str = Field(default="Untitled", max_length=200)
    theme: str | None = Field(default=None, max_length=40)
    content: dict[str, Any] | None = None
    project_id: int | None = None
    #: Optional workspace folder ("New ..." in a folder of the Files page). It must be allowed to hold this kind:
    #: its category folder (or a sub-folder of it) or a project folder - a sheet in documents/ is refused (400).
    folder: str | None = Field(default=None, max_length=400)


class DuplicateBody(BaseModel):
    #: Where the copy goes (Files page: next to the original, or the folder of a Paste); None = as before.
    folder: str | None = Field(default=None, max_length=400)


class SaveBody(BaseModel):
    content: dict[str, Any]
    base_version: int | None = None
    client: str = Field(default="", max_length=64)
    note: str = Field(default="autosave", max_length=200)
    force: bool = False
    done: bool = True


class RenameBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    client: str = Field(default="", max_length=64)


@router.get("/api/office/files")
async def api_list(user: CurrentUser, db: DbSession, kind: str = "", q: str = "", offset: int = 0,
                   limit: int = 24) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=24, maximum=60)
    rows, more = await store.list_files(db, kind=kind if kind in model.KINDS else None, q=q.strip()[:100],
                                        offset=off, limit=lim)
    return page([store.file_info(r) for r in rows], off, lim, more)


@router.post("/api/office/files")
@office_errors
async def api_create(body: NewFile, user: CurrentUser, db: DbSession) -> Any:
    content = body.content
    if content is not None:
        if model.detect_kind(content) != body.kind:
            raise OfficeError("content does not match the requested kind", 422)
        content["title"] = (body.title or content.get("title") or "Untitled").strip()[:200]
    else:
        content = model.new_content(body.kind, body.title, body.theme)
    wf = await store.create(db, kind=body.kind, content=content, author="user", note="Created", origin="upload",
                            project_id=body.project_id, folder=(body.folder or "").strip() or None, user_id=user.id)
    await store.announce(user.id, "create", wf)
    return store.file_info(wf)


@router.get("/api/office/files/{file_id}")
@office_errors
async def api_get(file_id: int, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.get_file(db, file_id)
    content = await store.load(db, wf)
    return {**store.file_info(wf), "content": content}


@router.put("/api/office/files/{file_id}")
@office_errors
async def api_save(file_id: int, body: SaveBody, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.get_file(db, file_id)
    res = await store.save(db, wf, body.content, base_version=body.base_version, author="user",
                           note=body.note or "autosave", done=body.done, force=body.force, user_id=user.id)
    if not res.get("unchanged"):
        await store.announce(user.id, "update", wf, client=body.client or None, author="user")
    return res


@router.patch("/api/office/files/{file_id}")
@office_errors
async def api_rename(file_id: int, body: RenameBody, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.get_file(db, file_id)
    await store.rename(db, wf, body.title, user_id=user.id)
    await store.announce(user.id, "update", wf, client=body.client or None)
    return store.file_info(wf)


@router.delete("/api/office/files/{file_id}")
@office_errors
async def api_delete(file_id: int, user: CurrentUser, db: DbSession) -> Any:
    """Moves the file to the recycle bin. The UI always asks in a dialog before calling this."""
    wf = await store.get_file(db, file_id)
    res = await store.trash(db, wf, user_id=user.id)
    await store.announce(user.id, "delete", wf)
    return res


@router.post("/api/office/files/{file_id}/duplicate")
@office_errors
async def api_duplicate(file_id: int, user: CurrentUser, db: DbSession, body: DuplicateBody | None = None) -> Any:
    wf = await store.get_file(db, file_id)
    kind = store.kind_of(wf) or "doc"
    content = await store.load(db, wf)
    content["title"] = f"{content.get('title') or 'Untitled'} (copy)"[:200]
    folder = ((body.folder if body is not None else None) or "").strip() or None
    new = await store.create(db, kind=kind, content=content, note=f"Copy of version {wf.version_count}",
                             origin="upload", project_id=None if folder else wf.project_id, folder=folder,
                             user_id=user.id)
    await store.announce(user.id, "create", new)
    return store.file_info(new)


@router.get("/api/office/files/{file_id}/versions")
@office_errors
async def api_versions(file_id: int, user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> Any:
    wf = await store.get_file(db, file_id)
    off, lim = page_args(offset, limit)
    rows, more = await store.versions(db, wf, offset=off, limit=lim)
    return page([store.version_info(v) for v in rows], off, lim, more)


@router.get("/api/office/files/{file_id}/versions/{version_no}")
@office_errors
async def api_version(file_id: int, version_no: int, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.get_file(db, file_id)
    return {"version": version_no, "content": await store.load_version(db, wf, version_no)}


@router.get("/api/office/files/{file_id}/export")
@office_errors
async def api_export(file_id: int, user: CurrentUser, db: DbSession, format: str = "native",
                     sheet: int | None = None) -> Any:
    wf = await store.get_file(db, file_id)
    kind = store.kind_of(wf) or "doc"
    content = await store.load(db, wf)
    data, mime, ext = await convert.export_bytes(db, kind, content, format, sheet=sheet)
    name = f"{store.slug_name(content.get('title') or wf.name)}.{ext}"
    return Response(data, media_type=mime, headers={"Content-Disposition": _disposition(name),
                                                    "Cache-Control": "no-store"})


class ExportBody(BaseModel):
    format: str = Field(min_length=2, max_length=10)


@router.post("/api/office/files/{file_id}/export")
@office_errors
async def api_export_save(file_id: int, body: ExportBody, user: CurrentUser, db: DbSession) -> Any:
    """Export and keep the result in the workspace (documents/x.docx, spreadsheets/x.xlsx, ...)."""
    wf = await store.get_file(db, file_id)
    kind = store.kind_of(wf) or "doc"
    content = await store.load(db, wf)
    data, mime, ext = await convert.export_bytes(db, kind, content, body.format)
    from app.services.workspace import category_for

    name = f"{store.slug_name(content.get('title') or 'export')}.{ext}"
    folder = category_for(name)
    saved = await store.store_binary(db, folder=folder if folder != "other" else model.KINDS[kind]["folder"],
                                     name=name, data=data, mime=mime.split(";")[0], origin="generated",
                                     note=f"Exported from {wf.name} v{wf.version_count}", dedupe=False,
                                     project_id=wf.project_id, user_id=user.id)
    from app.services.realtime import sync

    await sync(user.id, "file", "create", saved.id, {"id": saved.id, "path": saved.path, "name": saved.name})
    return {"ok": True, "file_id": saved.id, "path": saved.path, "name": saved.name,
            "download_url": f"/api/office/files/{wf.id}/export?format={body.format}"}


# =========================================================================== import / convert
async def _scan(data: bytes) -> str:
    """ClamAV scan (fail closed): returns the scan status or raises OfficeError."""
    s = get_settings()
    if not s.CLAMAV_ENABLED:
        return "unscanned"
    from app.services.clamav import ClamAVError, ClamAVUnavailable, get_clamav

    try:
        result = await get_clamav().scan_bytes(data)
    except ClamAVUnavailable as exc:
        if s.CLAMAV_FAIL_OPEN:
            return "unscanned"
        raise OfficeError("The virus scanner is unavailable, so the file was refused. Try again later.", 503) from exc
    except ClamAVError as exc:
        raise OfficeError(f"The file could not be scanned ({exc}) and was refused.", 422) from exc
    if result.infected:
        raise OfficeError(f"The file is infected ({result.signature}) and was refused.", 422)
    return "clean"


def _check_container(name: str, data: bytes) -> None:
    """Zip-bomb / macro checks for Office containers (the files module's inspector) before parsing them."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ("docx", "xlsx", "pptx", "xlsm"):
        return
    if ext == "xlsm":
        raise OfficeError("Macro-enabled workbooks (.xlsm) are refused - save it as .xlsx first.", 415)
    try:
        from app.services.file_ops import zip_problem
    except ImportError:  # pragma: no cover - files module missing
        zip_problem = None
    if zip_problem is not None:
        problem = zip_problem(io.BytesIO(data), ext)
        if problem:
            raise OfficeError(f"{name}: {problem}", 422)
    elif not data.startswith(b"PK"):
        raise OfficeError(f"{name} is not a valid Office file.", 422)


async def _read_upload(file: UploadFile, limit: int) -> bytes:
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise OfficeError(f"File too large (max {limit // (1024 * 1024)} MB).", 413)
    if not data:
        raise OfficeError("The file is empty.", 400)
    return data


@router.post("/api/office/import")
@office_errors
async def api_import(user: CurrentUser, db: DbSession, file: UploadFile = File(...),
                     kind: str = Form(default="")) -> Any:
    name = (file.filename or "import").replace("\\", "/").rsplit("/", 1)[-1][:200]
    convert.kind_for_upload(name, kind or None)
    data = await _read_upload(file, convert.MAX_IMPORT_BYTES)
    _check_container(name, data)
    status = await _scan(data)
    real_kind, content, _images = await convert.import_bytes(db, data, name, kind_hint=kind or None,
                                                             scan_status=status, user_id=user.id)
    wf = await store.create(db, kind=real_kind, content=content, author="user", note=f"Imported from {name}",
                            origin="import", user_id=user.id)
    await store.announce(user.id, "create", wf)
    return store.file_info(wf)


@router.post("/api/office/convert")
@office_errors
async def api_convert(user: CurrentUser, db: DbSession, file: UploadFile = File(...),
                      kind: str = Form(default="")) -> Any:
    """Convert an upload to native content without creating a file (e.g. add CSV/XLSX sheets to a workbook)."""
    name = (file.filename or "import").replace("\\", "/").rsplit("/", 1)[-1][:200]
    convert.kind_for_upload(name, kind or None)
    data = await _read_upload(file, convert.MAX_IMPORT_BYTES)
    _check_container(name, data)
    status = await _scan(data)
    real_kind, content, _images = await convert.import_bytes(db, data, name, kind_hint=kind or None,
                                                             scan_status=status, user_id=user.id)
    return {"kind": real_kind, "content": content}


# =========================================================================== media (images for docs & slides)
def _media_info(wf: Any) -> dict[str, Any]:
    return {"id": wf.id, "name": wf.name, "url": store.media_url(wf.id), "folder": wf.path.split("/", 1)[0],
            "size": wf.size, "created_at": store.iso(wf.created_at), "prompt": (wf.meta or {}).get("prompt")}


@router.get("/api/office/media")
async def api_media_list(user: CurrentUser, db: DbSession, q: str = "", offset: int = 0, limit: int = 40
                         ) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=40, maximum=100)
    rows, more = await store.list_media(db, q=q.strip()[:100], offset=off, limit=lim)
    return page([_media_info(r) for r in rows], off, lim, more)


@router.post("/api/office/media")
@office_errors
async def api_media_upload(user: CurrentUser, db: DbSession, file: UploadFile = File(...)) -> Any:
    from PIL import Image, UnidentifiedImageError

    data = await _read_upload(file, MAX_IMAGE_BYTES)
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise OfficeError("That is not a supported image (PNG, JPEG, GIF, WebP or BMP).", 415) from exc
    ext = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp", "BMP": "bmp"}.get(fmt)
    if ext is None:
        raise OfficeError("That is not a supported image (PNG, JPEG, GIF, WebP or BMP).", 415)
    status = await _scan(data)
    stem = (file.filename or "image").replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0][:80] or "image"
    wf = await store.store_binary(db, folder="images", name=f"{stem}.{ext}", data=data,
                                  mime=store.IMAGE_MIME[ext], origin="upload", note="Uploaded in Office",
                                  meta={"width": width, "height": height}, scan_status=status, user_id=user.id)
    from app.services.realtime import sync

    await sync(user.id, "file", "create", wf.id, {"id": wf.id, "path": wf.path, "name": wf.name})
    return {**_media_info(wf), "width": width, "height": height}


@router.get("/api/office/media/{file_id}")
@office_errors
async def api_media_get(file_id: int, request: Request, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.media_file(db, file_id)
    etag = f'"{wf.sha256[:32]}"'
    headers = {"Cache-Control": "private, max-age=86400", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    data = await store.read_binary(wf)
    ext = wf.path.rsplit(".", 1)[-1].lower()
    if ext == "svg":
        headers["Content-Disposition"] = "attachment"
    return Response(data, media_type=store.IMAGE_MIME.get(ext, "application/octet-stream"), headers=headers)


# =========================================================================== AI + FLUX
@router.get("/api/office/features")
async def api_features(user: CurrentUser) -> dict[str, Any]:
    return {"image": flux.status(), "export_formats": {k: convert.export_formats(k) for k in model.KINDS}}


class AiCreateBody(BaseModel):
    kind: Kind
    title: str = Field(default="", max_length=200)
    brief: str = Field(default="", max_length=4000)
    theme: str | None = Field(default=None, max_length=40)
    images: bool = False
    flux_backgrounds: bool = False
    rows: list[list[str | float | int | bool | None]] | None = Field(default=None, max_length=1000)
    project_id: int | None = None


class AiEditBody(BaseModel):
    instruction: str = Field(min_length=2, max_length=2000)
    base_version: int | None = None


class BackgroundBody(BaseModel):
    prompt: str = Field(min_length=3, max_length=600)
    aspect: Literal["16:9", "4:3", "1:1", "portrait", "a4", "banner"] = "16:9"
    purpose: Literal["background", "image"] = "background"
    #: 1-4 candidates painted one after another (each pushed to the editor as it arrives); None = one picture
    count: int | None = Field(default=None, ge=1, le=4)


@router.post("/api/office/ai/create")
@office_errors
async def api_ai_create(body: AiCreateBody, request: Request, user: CurrentUser) -> Any:
    if not body.brief.strip() and not body.title.strip() and not body.rows:
        raise OfficeError("Describe what the AI should create.", 400)
    await spam_guard(user.id, f"office:{body.kind}:{body.title}:{body.brief}")
    warnings = []
    want_flux = body.images or body.flux_backgrounds
    if want_flux and not flux.status()["available"]:
        warnings.append(f"FLUX is unavailable ({flux.status()['reason']}) - created without generated images.")
    payload = {"kind": body.kind, "title": body.title.strip(), "brief": body.brief.strip(), "theme": body.theme,
               "images": body.images and not warnings, "flux_backgrounds": body.flux_backgrounds and not warnings,
               "rows": body.rows, "project_id": body.project_id}
    label = model.KINDS[body.kind]["label"].lower()
    job_id = await enqueue("office.create", payload, title=f"Create {label}: {(body.title or body.brief)[:60]}",
                           user_id=user.id, idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"job_id": job_id, "warnings": warnings}


@router.post("/api/office/files/{file_id}/ai-edit")
@office_errors
async def api_ai_edit(file_id: int, body: AiEditBody, request: Request, user: CurrentUser, db: DbSession) -> Any:
    wf = await store.get_file(db, file_id)
    await spam_guard(user.id, f"office-edit:{file_id}:{body.instruction}")
    job_id = await enqueue("office.edit", {"file_id": wf.id, "instruction": body.instruction.strip(),
                                           "base_version": body.base_version},
                           title=f"AI edit: {wf.name[:50]}", user_id=user.id,
                           idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"job_id": job_id}


@router.post("/api/office/background")
@office_errors
async def api_background(body: BackgroundBody, request: Request, user: CurrentUser) -> Any:
    flux.require()  # 503 with the reason when FLUX is unavailable
    payload: dict[str, Any] = {"prompt": body.prompt.strip(), "aspect": body.aspect, "purpose": body.purpose}
    if body.count is not None:
        payload["count"] = body.count
    job_id = await enqueue("office.background", payload,
                           title=f"FLUX {body.purpose}{f' x{body.count}' if body.count else ''}: {body.prompt[:50]}",
                           user_id=user.id, idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"job_id": job_id, "count": body.count or 1}
