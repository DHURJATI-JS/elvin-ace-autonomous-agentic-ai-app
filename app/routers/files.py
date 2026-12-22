"""File manager: the Files page (/files), its JSON API (/api/files/*) and safe download/preview routes.

Every list is paginated (offset/limit -> ``page()``), every change is broadcast with ``sync(user, "file", ...)``
so all devices update live. The folder-aware right-click menus of the page are built from ``rules``
(``file_ops.folder_rules``: what may be created, uploaded, renamed or deleted in a folder) that come with the tree
and the sub-folder listings; folders can be created, renamed and deleted (to the recycle bin), files duplicated.
Deleting moves to the recycle bin (the UI confirms in a dialog first); permanent deletion goes through a
``files.purge`` approval (password + typed CONFIRM). Restoring a version is confirmed in
the UI. Downloads are attachments; inline previews (images/audio/video only) carry ``Content-Security-Policy:
sandbox`` and ``nosniff``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.core.access import INTEGRITY
from app.core.config import get_settings
from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.chat import Project
from app.models.files import FileVersion, WorkspaceFile
from app.services import file_index, file_ops, file_preview
from app.services import workspace as ws
from app.services.approvals import create_approval, serialize
from app.services.realtime import sync

router = APIRouter(tags=["files"])
NAV = [{"label": "Files", "href": "/files", "icon": "folder", "order": 30, "group": "Work"}]

T = TypeVar("T")
SORTS = {"updated": WorkspaceFile.updated_at, "created": WorkspaceFile.created_at, "size": WorkspaceFile.size,
         "name": func.lower(WorkspaceFile.name)}


async def _guard(awaitable: Awaitable[T]) -> T:
    """Service refusals -> HTTP errors with a message the user can read."""
    try:
        return await awaitable
    except file_ops.FileOpError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except ws.PathRejected as exc:
        raise HTTPException(400, f"Invalid path: {exc}") from exc


def _mutations_allowed() -> None:
    if INTEGRITY.get("blocked"):
        raise HTTPException(423, "Workspace files need your attention first (open /integrity).")


async def _active(db: Any, file_id: int) -> WorkspaceFile:
    row = await db.get(WorkspaceFile, file_id)
    if row is None or row.deleted:
        raise HTTPException(404, "file not found")
    return row


def _int_or_none(value: Any) -> int | None:
    with contextlib.suppress(TypeError, ValueError):
        number = int(str(value).strip())
        return number if number > 0 else None
    return None


# ------------------------------------------------------------------------------------------------ page
@router.get("/files", response_class=HTMLResponse, name="files_page")
async def files_page(user: CurrentUser) -> Response:
    folders = [{"key": c, "label": ws.CATEGORY_LABELS[c]} for c in [*ws.CATEGORIES, "other"]]
    managed = [{"key": d, "label": ws.CATEGORY_LABELS[d]} for d in ws.MANAGED_DIRS]
    return render("files/index.html", {
        "title": "Files", "folders": folders, "managed": managed,
        "limits": {"file_mb": file_ops.max_file_bytes() // (1024 * 1024), "files": LIMITS["folder_upload_files"],
                   "versions": LIMITS["versions_per_file"], "recycle_days": LIMITS["recycle_days"],
                   "workspace_files": LIMITS["workspace_files"],
                   "request_mb": int(get_settings().MAX_REQUEST_SIZE_MB)},
        "clamav": get_settings().CLAMAV_ENABLED,
    })


# ------------------------------------------------------------------------------------------------ listing
def _filters(folder: str, category: str, project_id: int | None, q: str) -> list[Any]:
    filters: list[Any] = [WorkspaceFile.deleted.is_(False)]
    if folder:
        try:
            prefix = ws.clean_rel(folder) + "/"
        except ws.PathRejected as exc:
            raise HTTPException(400, f"Invalid folder: {exc}") from exc
        filters.append(WorkspaceFile.path.startswith(prefix, autoescape=True))
    if category:
        filters.append(WorkspaceFile.category == category[:32])
    if project_id is not None:
        filters.append(WorkspaceFile.project_id == project_id)
    if q.strip():
        needle = q.strip()[:100]
        filters.append(or_(WorkspaceFile.name.icontains(needle, autoescape=True),
                           WorkspaceFile.path.icontains(needle, autoescape=True)))
    return filters


@router.get("/api/files")
async def api_list(user: CurrentUser, db: DbSession, folder: str = "", category: str = "",
                   project_id: int | None = None, q: str = "", sort: str = "updated", order: str = "desc",
                   offset: int = 0, limit: int = 40) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=40, maximum=100)
    filters = _filters(folder, category, project_id, q)
    column = SORTS.get(sort, WorkspaceFile.updated_at)
    ordering = column.asc() if order == "asc" else column.desc()
    rows = (await db.execute(select(WorkspaceFile).where(*filters).order_by(ordering, WorkspaceFile.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    total = (await db.execute(select(func.count()).select_from(WorkspaceFile).where(*filters))).scalar_one()
    return page([file_ops.file_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim, int(total))


@router.get("/api/files/tree")
async def api_tree(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Folders with file counts (by location on disk), projects, recycle bin and quarantine counts."""
    async def stats(prefix: str) -> tuple[int, int]:
        n, size = (await db.execute(select(func.count(), func.sum(WorkspaceFile.size)).where(
            WorkspaceFile.deleted.is_(False), WorkspaceFile.path.startswith(prefix, autoescape=True)))).one()
        return int(n or 0), int(size or 0)

    folders = []
    for key in [*ws.CATEGORIES, "other", *ws.MANAGED_DIRS]:
        count, size = await stats(f"{key}/")
        folders.append({"key": key, "label": ws.CATEGORY_LABELS.get(key, key), "path": key, "count": count,
                        "bytes": size, "managed": key in ws.MANAGED_DIRS, "rules": file_ops.folder_rules(key)})
    projects = []
    for project in (await db.execute(select(Project).order_by(Project.sort_order, Project.id).limit(200))).scalars():
        count, size = await stats(f"projects/{project.slug}/")
        path = f"projects/{project.slug}"
        rules = _rules_or_none(path)
        projects.append({"id": project.id, "name": project.name, "slug": project.slug, "color": project.color,
                         "path": path, "count": count, "bytes": size, "archived": project.archived, "rules": rules})
    recycle = (await db.execute(select(func.count()).select_from(WorkspaceFile).where(
        WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined"))).scalar_one()
    quarantine = (await db.execute(select(func.count()).select_from(WorkspaceFile)
                                   .where(WorkspaceFile.scan_status == "quarantined"))).scalar_one()
    return {"folders": folders, "projects": projects, "recycle": int(recycle), "quarantine": int(quarantine),
            "blocked": bool(INTEGRITY.get("blocked")), "root": file_ops.folder_rules("")}


def _rules_or_none(path: str) -> dict[str, Any] | None:
    try:
        return file_ops.folder_rules(path)
    except ws.PathRejected:
        return None


def _clean_folder(folder: str, what: str = "folder") -> str:
    try:
        return ws.clean_rel(folder)
    except ws.PathRejected as exc:
        raise HTTPException(400, f"Invalid {what}: {exc}") from exc


@router.get("/api/files/folders")
async def api_subfolders(user: CurrentUser, db: DbSession, folder: str) -> dict[str, Any]:
    """Immediate sub-folders of a folder (from the files in it, plus empty folders made with "New folder") with
    file counts, and what the page may do in each of them (``rules``: :func:`file_ops.folder_rules`)."""
    base = _clean_folder(folder)
    prefix = base + "/"
    stmt = select(WorkspaceFile.path).where(WorkspaceFile.deleted.is_(False),
                                            WorkspaceFile.path.startswith(prefix, autoescape=True))
    paths = (await db.execute(stmt.limit(20000))).scalars()
    counter: Counter[str] = Counter()
    direct = 0
    for path in paths:
        rest = path[len(prefix):]
        if "/" in rest:
            counter[rest.split("/", 1)[0]] += 1
        else:
            direct += 1
    await file_ops.end_read_transaction(db)
    counts = dict(counter)
    for name in await asyncio.to_thread(file_ops.empty_subfolders, base, set(counter)):
        counts[name] = 0
    ordered = sorted(counts.items(), key=lambda kv: kv[0].lower())
    subfolders = [{"name": name, "path": f"{base}/{name}", "count": n, "rules": _rules_or_none(f"{base}/{name}")}
                  for name, n in ordered]
    return {"folder": base, "files": direct, "subfolders": subfolders, "rules": file_ops.folder_rules(base)}


@router.get("/api/files/folder-rules")
async def api_folder_rules(user: CurrentUser, folder: str = "") -> dict[str, Any]:
    """What may be created / uploaded / renamed / deleted in a folder ("" = the workspace root)."""
    return file_ops.folder_rules(_clean_folder(folder) if folder.strip() else "")


class FolderNew(BaseModel):
    parent: str = Field(min_length=1, max_length=400)
    name: str = Field(min_length=1, max_length=120)


class FolderRename(BaseModel):
    folder: str = Field(min_length=1, max_length=400)
    name: str = Field(min_length=1, max_length=120)


class FolderRef(BaseModel):
    folder: str = Field(min_length=1, max_length=400)


@router.post("/api/files/folders")
async def api_new_folder(body: FolderNew, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """New folder inside a category folder or a project folder (not at the root, in app folders or in projects/)."""
    user_id = user.id
    _mutations_allowed()
    path = await _guard(file_ops.create_folder(db, _clean_folder(body.parent, "parent folder"), body.name,
                                               user_id=user_id))
    return {"ok": True, "path": path, "name": path.rsplit("/", 1)[-1], "rules": file_ops.folder_rules(path)}


@router.post("/api/files/folders/rename")
async def api_rename_folder(body: FolderRename, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Rename a folder inside a top-level folder; its files move with it in one journaled step."""
    user_id = user.id
    _mutations_allowed()
    res = await _guard(file_ops.rename_folder(db, _clean_folder(body.folder), body.name, user_id=user_id))
    return {"ok": True, **res}


@router.post("/api/files/folders/delete")
async def api_delete_folder(body: FolderRef, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Move a folder with every file in it to the recycle bin (the page asks for confirmation in a dialog first)."""
    user_id = user.id
    _mutations_allowed()
    res = await _guard(file_ops.trash_folder(db, _clean_folder(body.folder), user_id=user_id))
    return {"ok": True, **res}


@router.get("/api/files/search")
async def api_search(user: CurrentUser, db: DbSession, q: str = "", category: str = "",
                     project_id: int | None = None, limit: int = 20) -> dict[str, Any]:
    """Semantic search (content meaning) + name/folder matching."""
    items = await file_index.search_files(db, q[:300], category=category or None, project_id=project_id,
                                          limit=max(1, min(limit, 50)))
    return {"items": items, "query": q[:300]}


@router.get("/api/files/usage")
async def api_usage(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return await file_ops.usage(db)


@router.get("/api/files/recycle")
async def api_recycle(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 40) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=40, maximum=100)
    where = [WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined"]
    rows = (await db.execute(select(WorkspaceFile).where(*where).order_by(WorkspaceFile.deleted_at.desc(),
                                                                         WorkspaceFile.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    total = (await db.execute(select(func.count()).select_from(WorkspaceFile).where(*where))).scalar_one()
    return page([file_ops.file_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim, int(total))


@router.get("/api/files/quarantine")
async def api_quarantine(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 40) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=40, maximum=100)
    where = [WorkspaceFile.scan_status == "quarantined"]
    rows = (await db.execute(select(WorkspaceFile).where(*where).order_by(WorkspaceFile.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    total = (await db.execute(select(func.count()).select_from(WorkspaceFile).where(*where))).scalar_one()
    return page([file_ops.file_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim, int(total))


# ------------------------------------------------------------------------------------------------ create / upload
@router.post("/api/files/upload")
async def api_upload(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Multipart ``files`` (many; folders via their relative paths), optional ``chat_id``, ``project_id``, ``batch``.
    Every file is size/type checked and virus-scanned BEFORE anything is written.
    -> ``{"files": [{"id","name","path","category","size",...}], "rejected": [{"name","reason"}], "batch"}``"""
    user_id = user.id
    _mutations_allowed()
    async with request.form(max_files=LIMITS["folder_upload_files"], max_fields=20) as form:
        uploads = [v for v in form.getlist("files") if isinstance(v, StarletteUploadFile)]
        if not uploads:
            raise HTTPException(400, "No files were sent (multipart field 'files').")
        folder = str(form.get("folder") or "").strip()[:400] or None
        return await _guard(file_ops.handle_upload(
            db, uploads, chat_id=_int_or_none(form.get("chat_id")), project_id=_int_or_none(form.get("project_id")),
            user_id=user_id, batch=str(form.get("batch") or "")[:40] or None, folder=folder))


class NewFileBody(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    content: str = Field(default="", max_length=file_ops.TEXT_EDIT_MAX_BYTES)
    folder: str | None = Field(default=None, max_length=400)
    project_id: int | None = None


@router.post("/api/files/new")
async def api_new_file(body: NewFileBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Create a text file (typed by the user in the Files page)."""
    user_id = user.id
    _mutations_allowed()
    row = await _guard(file_ops.create_file(db, name=body.name, data=body.content.encode("utf-8"), done=True,
                                            folder=body.folder or None, project_id=body.project_id, origin="user",
                                            author="user", note="Created in Files", user_id=user_id))
    data = file_ops.file_dict(row)
    await sync(user_id, "file", "create", row.id, data)
    return data


# ------------------------------------------------------------------------------------------------ one file
@router.get("/api/files/{file_id:int}")
async def api_get(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(WorkspaceFile, file_id)
    if row is None:
        raise HTTPException(404, "file not found")
    data = file_ops.file_dict(row)
    data["versions"] = int((await db.execute(select(func.count()).select_from(FileVersion)
                                             .where(FileVersion.file_id == file_id))).scalar_one())
    return data


class PatchBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    folder: str | None = Field(default=None, min_length=1, max_length=400)


@router.patch("/api/files/{file_id:int}")
async def api_patch(file_id: int, body: PatchBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Rename and/or move (into its category folder or a sub-folder, a project folder or an app folder)."""
    user_id = user.id
    _mutations_allowed()
    row = await _active(db, file_id)
    if body.folder is not None:
        row = await _guard(file_ops.move_file(db, row, body.folder, user_id=user_id))
    if body.name is not None:
        row = await _guard(file_ops.rename_file(db, row, body.name, user_id=user_id))
    return file_ops.file_dict(row)


class DuplicateBody(BaseModel):
    folder: str | None = Field(default=None, max_length=400)


@router.post("/api/files/{file_id:int}/duplicate")
async def api_duplicate(file_id: int, user: CurrentUser, db: DbSession,
                        body: DuplicateBody | None = None) -> dict[str, Any]:
    """Copy a file - next to itself ("name (copy).ext") or into ``folder`` (Paste after Copy). The copy obeys the
    folder rules like any new file, is virus-scanned and starts its own version history."""
    user_id = user.id
    _mutations_allowed()
    row = await _active(db, file_id)
    here = row.path.rpartition("/")[0]
    target = _clean_folder(body.folder) if body is not None and (body.folder or "").strip() else here
    path = ws.resolve(row.path)
    if not path.is_file():
        raise HTTPException(409, "The file is missing on disk - run the file check (/integrity).")
    if row.size > file_ops.max_file_bytes():
        raise HTTPException(413, f"Files above {file_ops.max_file_bytes() // (1024 * 1024)} MB cannot be copied here.")
    data = await asyncio.to_thread(path.read_bytes)
    stem, ext = file_ops.split_name(row.name)
    name = row.name if target != here else (f"{stem} (copy).{ext}" if ext else f"{stem} (copy)")
    meta = {k: v for k, v in (row.meta or {}).items() if k in ("office", "editor")}
    copy = await _guard(file_ops.create_file(db, name=name, data=data, done=True, folder=target, origin="user",
                                             author="user", note=f"Copy of {row.name}", meta=meta, user_id=user_id))
    result = file_ops.file_dict(copy)
    await sync(user_id, "file", "create", copy.id, result)
    return result


@router.delete("/api/files/{file_id:int}")
async def api_delete(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Move to the recycle bin (the page asks for confirmation in a dialog before calling this)."""
    user_id = user.id
    _mutations_allowed()
    row = await _active(db, file_id)
    await _guard(file_ops.trash_file(db, row, user_id=user_id))
    return {"ok": True, "id": file_id, "recycle_bin": True}


@router.post("/api/files/{file_id:int}/restore")
async def api_restore_from_recycle(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    user_id = user.id
    _mutations_allowed()
    row = await db.get(WorkspaceFile, file_id)
    if row is None:
        raise HTTPException(404, "file not found")
    row = await _guard(file_ops.restore_from_trash(db, row, user_id=user_id))
    return file_ops.file_dict(row)


@router.post("/api/files/{file_id:int}/purge")
async def api_purge(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Permanent deletion needs an approval with the account password + typed CONFIRM (files.purge)."""
    user_id = user.id
    row = await db.get(WorkspaceFile, file_id)
    if row is None or not row.deleted or row.scan_status == "quarantined":
        raise HTTPException(404, "This item is not in the recycle bin.")
    name, original, size = row.name, (row.meta or {}).get("original_path") or row.name, row.size
    await db.commit()
    approval = await create_approval(
        "files.purge", f"Permanently delete “{name}”",
        f"**{name}** (from `{original}`), all of its saved versions and its preview will be deleted for good. "
        "This cannot be undone.", payload={"file_ids": [file_id]},
        preview={"items": [f"{original} - {size:,} bytes"]}, risk="high", user_id=user_id)
    return {"ok": False, "pending_approval": True, "approval": serialize(approval)}


@router.post("/api/files/recycle/empty")
async def api_empty_recycle(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    user_id = user.id
    rows = (await db.execute(select(WorkspaceFile.name).where(
        WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined").limit(21))).scalars().all()
    total = (await db.execute(select(func.count()).select_from(WorkspaceFile).where(
        WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined"))).scalar_one()
    await db.commit()
    if not total:
        raise HTTPException(409, "The recycle bin is already empty.")
    approval = await create_approval(
        "files.purge", f"Empty the recycle bin ({total} item(s))",
        f"All {total} item(s) in the recycle bin, with their saved versions, will be deleted for good. "
        "This cannot be undone.", payload={"all": True},
        preview={"items": [*rows[:20], *(["…"] if total > 20 else [])]}, risk="high", user_id=user_id)
    return {"ok": False, "pending_approval": True, "approval": serialize(approval)}


@router.delete("/api/files/quarantine/{record_id:int}")
async def api_delete_quarantine(record_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Delete a quarantine record (and its encrypted copy). The page confirms in a dialog first."""
    user_id = user.id
    row = await db.get(WorkspaceFile, record_id)
    if row is None or row.scan_status != "quarantined":
        raise HTTPException(404, "quarantine record not found")
    await _guard(file_ops.delete_quarantine(db, row, user_id=user_id))
    return {"ok": True, "id": record_id}


@router.post("/api/files/{file_id:int}/reindex")
async def api_reindex(file_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    user_id = user.id
    await _active(db, file_id)
    await db.commit()
    jobs = await file_ops.queue_index([file_id], user_id=user_id, force=True)
    return {"ok": bool(jobs), "jobs": jobs}


# ------------------------------------------------------------------------------------------------ text + preview
@router.get("/api/files/{file_id:int}/text")
async def api_text(file_id: int, user: CurrentUser, db: DbSession, max_chars: int = 200_000) -> dict[str, Any]:
    row = await _active(db, file_id)
    await file_ops.end_read_transaction(db)  # extraction can take a moment: hold no transaction meanwhile
    return await _guard(file_preview.text_preview(row, max_chars=max_chars))


class TextBody(BaseModel):
    content: str = Field(max_length=file_ops.TEXT_EDIT_MAX_BYTES)
    base_sha256: str = Field(min_length=64, max_length=64)
    note: str = Field(default="", max_length=300)


@router.put("/api/files/{file_id:int}/text")
async def api_save_text(file_id: int, body: TextBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Save an edit made in the Files page as a new version (only plain UTF-8 text files are editable)."""
    user_id = user.id
    _mutations_allowed()
    row = await _active(db, file_id)
    if row.sha256 != body.base_sha256:
        raise HTTPException(409, "This file was changed meanwhile (maybe on another device) - reload it first.")
    preview = await file_preview.text_preview(row)
    if not preview.get("editable"):
        raise HTTPException(415, "This file cannot be edited here (not a plain UTF-8 text file, or too large).")
    data = body.content.encode("utf-8")
    if preview.get("encoding") == "utf-8-sig":
        data = b"\xef\xbb\xbf" + data
    row = await _guard(file_ops.save_file(db, row, data, done=True, author="user",
                                          note=body.note.strip() or "Edited in Files", user_id=user_id))
    result = file_ops.file_dict(row)
    await sync(user_id, "file", "update", row.id, result)
    return result


@router.get("/api/files/{file_id:int}/thumb")
async def api_thumb(file_id: int, user: CurrentUser, db: DbSession, size: int = 320, v: str = "") -> Response:
    row = await _active(db, file_id)
    await file_ops.end_read_transaction(db)  # rendering can take a moment: hold no transaction meanwhile
    data, mime = await file_preview.thumbnail(row, size)
    headers = {**file_preview.SAFE_HEADERS, "Cache-Control": "private, max-age=86400" if v else "private, max-age=60"}
    return Response(data, media_type=mime, headers=headers)


@router.get("/files/{file_id:int}/download", name="file_download")
async def file_download(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    row = await _active(db, file_id)
    path = ws.resolve(row.path)
    if not path.is_file():
        raise HTTPException(404, "file missing on disk")
    return FileResponse(path, media_type=row.mime or "application/octet-stream", filename=row.name,
                        content_disposition_type="attachment", headers=file_preview.SAFE_HEADERS)


@router.get("/files/{file_id:int}/preview", name="file_preview")
async def file_inline_preview(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    """Inline only for images/audio/video (sandboxed); text as text/plain; anything else is downloaded."""
    row = await _active(db, file_id)
    path = ws.resolve(row.path)
    if not path.is_file():
        raise HTTPException(404, "file missing on disk")
    mime = file_preview.inline_mime(row.name)
    if mime:
        return FileResponse(path, media_type=mime, filename=row.name, content_disposition_type="inline",
                            headers=file_preview.SAFE_HEADERS)
    if file_ops.preview_kind(row.name, row.category) == "text":
        text, _encoding, _truncated = await asyncio.to_thread(file_index.read_text_file, path,
                                                              file_ops.TEXT_EDIT_MAX_BYTES)
        if text is not None:
            return Response(text.encode("utf-8"), media_type="text/plain; charset=utf-8",
                            headers={**file_preview.SAFE_HEADERS, "Content-Disposition": "inline"})
    return FileResponse(path, media_type="application/octet-stream", filename=row.name,
                        content_disposition_type="attachment", headers=file_preview.SAFE_HEADERS)


# ------------------------------------------------------------------------------------------------ versions
@router.get("/api/files/{file_id:int}/versions")
async def api_versions(file_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                       limit: int = 30) -> dict[str, Any]:
    row = await db.get(WorkspaceFile, file_id)
    if row is None:
        raise HTTPException(404, "file not found")
    off, lim = page_args(offset, limit, default=30, maximum=100)
    versions, more = await file_ops.list_versions(db, file_id, offset=off, limit=lim)
    return page([file_ops.version_dict(v, row.sha256) for v in versions], off, lim, more)


@router.get("/api/files/{file_id:int}/versions/{version_no:int}/diff")
async def api_version_diff(file_id: int, version_no: int, user: CurrentUser, db: DbSession,
                           against: int | None = None) -> dict[str, Any]:
    row = await _active(db, file_id)
    return await _guard(file_ops.diff_versions(db, row, version_no, against))


@router.get("/api/files/{file_id:int}/versions/{version_no:int}/download")
async def api_version_download(file_id: int, version_no: int, user: CurrentUser, db: DbSession) -> Response:
    row = await db.get(WorkspaceFile, file_id)
    if row is None:
        raise HTTPException(404, "file not found")
    version = await _guard(file_ops.get_version(db, file_id, version_no))
    data = await _guard(file_ops.read_version(version))
    stem, ext = file_ops.split_name(row.name)
    name = f"{stem} (v{version_no}).{ext}" if ext else f"{stem} (v{version_no})"
    from urllib.parse import quote

    return Response(data, media_type="application/octet-stream", headers={
        **file_preview.SAFE_HEADERS, "Content-Disposition": f"attachment; filename*=utf-8''{quote(name)}"})


@router.post("/api/files/{file_id:int}/versions/{version_no:int}/restore")
async def api_version_restore(file_id: int, version_no: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Restore a version (saved as the newest version). The page asks for confirmation in a dialog first."""
    user_id = user.id
    _mutations_allowed()
    row = await _active(db, file_id)
    row = await _guard(file_ops.restore_version(db, row, version_no, author="user", user_id=user_id))
    return file_ops.file_dict(row)
