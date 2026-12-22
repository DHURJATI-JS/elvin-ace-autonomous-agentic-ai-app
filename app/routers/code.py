"""Code hub (/code): the Elvin coding agent - projects, tasks (task chat with plan, library checks, diffs,
approvals, sandbox output), editor (ghost-text autocomplete, run, previews, zip upload), history (verify, diff,
restore), vuln scan and project memory. The bug hunt, load test, Git/GitHub and clone tools live in
``app/services/code/api_*.py`` and are included below automatically."""

from __future__ import annotations

import base64
import binascii
import importlib
import mimetypes
import pkgutil
import re
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

import app.services.code as _code_pkg
from app.core.guards import page, page_args, spam_guard
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.approvals import Approval
from app.models.chat import Project
from app.models.code_models import CodeChangeSet, CodeRun, CodeTaskEvent, CodeVersion, CodeVulnScan
from app.models.system import CodeTask
from app.services import approvals as approvals_svc
from app.services.admin_auth import password_ok
from app.services.code import agent, archive, autocomplete, platforms, project_memory, sandbox, versions, vulns
from app.services.code import limits as L
from app.services.code.fsutil import is_text_bytes, project_lock, run_uncancellable, sha256_bytes
from app.services.code.journal import Change, JournalError, apply_changes
from app.services.code.paths import PathRefused, clean_project_rel, iter_files, project_root, resolve_in, tree
from app.services.code.projects import (
    ACTIVE_STATUSES,
    change_dict,
    event_dict,
    project_info,
    run_dict,
    task_dict,
    version_dict,
)
from app.services.code.web import DISCLAIMER, project_or_404, project_page, rate_limit
from app.services.realtime import sync

router = APIRouter(tags=["code"])
ROUTER_ORDER = 60
NAV = [{"label": "Code", "href": "/code", "icon": "code", "order": 10, "group": "Create"}]
IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "svg"}
LANGS = {"py": "python", "js": "javascript", "mjs": "javascript", "cjs": "javascript", "ts": "typescript",
         "tsx": "typescript", "jsx": "javascript", "json": "json", "html": "html", "htm": "html", "css": "css",
         "md": "markdown", "toml": "toml", "yml": "yaml", "yaml": "yaml", "sh": "shell", "ps1": "powershell",
         "sql": "sql", "go": "go", "rs": "rust", "java": "java", "c": "c", "h": "c", "cpp": "cpp", "cs": "csharp",
         "rb": "ruby", "php": "php", "txt": "text", "xml": "xml", "scss": "scss", "less": "less", "kt": "kotlin",
         "kts": "kotlin", "swift": "text", "dockerfile": "dockerfile", "bash": "shell", "zsh": "shell"}


# ------------------------------------------------------------------ helpers
def _refused(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


def _clean(path: str) -> str:
    try:
        return clean_project_rel(path)
    except PathRefused as exc:
        raise _refused(exc) from exc


async def _task_or_404(db: Any, task_id: int) -> CodeTask:
    task = await db.get(CodeTask, task_id)
    if task is None:
        raise HTTPException(404, "task not found")
    return task


def _lang(path: str) -> str:
    name = path.rsplit("/", 1)[-1].lower()
    if name == "dockerfile" or name.startswith("dockerfile."):
        return "dockerfile"
    return LANGS.get(name.rsplit(".", 1)[-1] if "." in name else "", "text")


def _remove_empty_dirs(folder: Any) -> None:
    """Remove ``folder`` and its sub-folders when they are empty (deepest first; never follows links)."""
    if not folder.is_dir():
        return
    subs = sorted((p for p in folder.rglob("*") if p.is_dir() and not p.is_symlink()), key=lambda p: len(p.parts),
                  reverse=True)
    for sub in [*subs, folder]:
        try:
            if sub.is_dir() and not any(sub.iterdir()):
                sub.rmdir()
        except OSError:
            continue


async def _snapshot(db: Any, project: Project, label: str, *, essential: bool = False) -> CodeVersion | None:
    """A version after a user action (skipped while version history is off, unless it is a safety copy)."""
    version, _ = await versions.snapshot_unlocked(db, project, label=label, author="user", essential=essential)
    return version


# ------------------------------------------------------------------ pages
@router.get("/code", response_class=HTMLResponse, name="code_hub")
async def code_hub(user: CurrentUser) -> Response:
    return render("code/hub.html", {"title": "Code", "disclaimer": DISCLAIMER, "limits": {
        "max_steps": L.MAX_STEPS, "prompt_chars": L.TASK_PROMPT_CHARS}})


@router.get("/code/p/{project_id}", response_class=HTMLResponse, name="code_project")
async def code_project(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    return project_page("code/project.html", project, "tasks", f"Elvin · {project.name}",
                        {"limits": {"max_steps": L.MAX_STEPS, "prompt_chars": L.TASK_PROMPT_CHARS}})


@router.get("/code/p/{project_id}/editor", response_class=HTMLResponse, name="code_editor")
async def code_editor(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    return project_page("code/editor.html", project, "editor", f"Editor · {project.name}",
                        {"limits": {"file_bytes": L.MAX_EDITOR_FILE_BYTES, "run_timeout": L.RUN_TIMEOUT_S}})


@router.get("/code/p/{project_id}/history", response_class=HTMLResponse, name="code_history")
async def code_history(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    return project_page("code/history.html", project, "history", f"History · {project.name}")


@router.get("/code/p/{project_id}/vulns", response_class=HTMLResponse, name="code_vulns")
async def code_vulns(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    return project_page("code/vulns.html", project, "vulns", f"Vuln Scan · {project.name}")


# ------------------------------------------------------------------ projects + status
@router.get("/api/code/status")
async def code_status(user: CurrentUser) -> dict[str, Any]:
    ok, reason = await sandbox.docker_status()
    from app.services.model_manager import get_manager

    gpu = get_manager().feature_status().get("code_gpu") or {}
    return {"sandbox": {"available": ok, "reason": reason or None, "python_image": L.sandbox_py_image(),
                        "node_image": L.sandbox_node_image(), "cpus": L.sandbox_cpus(),
                        "memory": L.sandbox_memory(), "timeout_s": L.RUN_TIMEOUT_S},
            "gpu_coder": {"available": bool(gpu.get("available")), "reason": gpu.get("reason")},
            "limits": {"max_steps": L.MAX_STEPS, "active_tasks": L.MAX_ACTIVE_TASKS,
                       "changes_per_step": L.MAX_CHANGES_PER_STEP, "ai_file_kb": L.MAX_AI_FILE_BYTES // 1024}}


@router.get("/api/code/projects")
async def code_projects(user: CurrentUser, db: DbSession, archived: bool = False, offset: int = 0,
                        limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(Project).where(Project.archived == archived)
                             .order_by(Project.sort_order, Project.id).offset(off).limit(lim + 1))).scalars().all()
    ids = [p.id for p in rows[:lim]]
    tasks = dict((await db.execute(select(CodeTask.project_id, func.count()).where(CodeTask.project_id.in_(ids))
                                   .group_by(CodeTask.project_id))).all()) if ids else {}
    active = dict((await db.execute(select(CodeTask.project_id, func.count()).where(
        CodeTask.project_id.in_(ids), CodeTask.status.in_(ACTIVE_STATUSES)).group_by(CodeTask.project_id))).all()) \
        if ids else {}
    vers = dict((await db.execute(select(CodeVersion.project_id, func.max(CodeVersion.version_no))
                                  .where(CodeVersion.project_id.in_(ids)).group_by(CodeVersion.project_id))).all()) \
        if ids else {}
    items = [{**project_info(p), "tasks": int(tasks.get(p.id, 0)), "active": int(active.get(p.id, 0)),
              "versions": int(vers.get(p.id) or 0)} for p in rows[:lim]]
    return page(items, off, lim, len(rows) > lim)


@router.get("/api/code/projects/{project_id}")
async def code_project_info(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    latest = await versions.latest_version(db, project.id)
    files = len(iter_files(project_root(project.slug), max_files=L.SNAPSHOT_MAX_FILES))
    memories = await project_memory.count(db, project.id)
    return {**project_info(project), "files": files, "memories": memories,
            "latest_version": version_dict(latest) if latest else None}


@router.get("/api/code/projects/{project_id}/integrity")
async def code_integrity(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    report = await versions.integrity(db, project)
    for key in ("changed", "deleted", "added"):
        report[f"{key}_count"] = len(report.get(key) or [])
        report[key] = (report.get(key) or [])[:200]
    return report


@router.post("/api/code/projects/{project_id}/integrity/accept")
async def code_integrity_accept(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    version, created = await versions.snapshot(db, project, label="accepted changes made outside Elvin")
    await sync(user.id, "code_version", "create", version.id if version else None, {"project_id": project.id})
    return {"ok": True, "version_id": version.id if version else None, "created": created,
            "message": "The current files were saved as a new version."}


@router.post("/api/code/projects/{project_id}/integrity/restore")
async def code_integrity_restore(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Restore changed/deleted files from the newest version (files added outside Elvin are kept)."""
    project = await project_or_404(db, project_id)
    latest = await versions.latest_version(db, project.id)
    if latest is None:
        raise HTTPException(409, "there is no version to restore from yet")
    result = await versions.restore(db, project, latest.id, password_verified=False, allow_deletes=False,
                                    label=f"restored changed files from v{latest.version_no}")
    await sync(user.id, "code_version", "create", result.get("version_id"), {"project_id": project.id})
    return {**result, "message": f"{len(result['written'])} file(s) restored from v{latest.version_no}."}


@router.post("/api/code/projects/{project_id}/integrity/rebuild")
async def code_integrity_rebuild(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    try:
        result = await versions.rebuild_folder(db, project)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {**result, "message": f"Folder rebuilt from v{result['version_no']} ({result['written']} files)."}


# ------------------------------------------------------------------ tasks
class TaskBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=L.TASK_PROMPT_CHARS)
    effort: str = Field(default="medium", pattern="^(low|medium|high|max)$")
    image: str | None = Field(default=None, max_length=12_000_000)  # data:image/...;base64,...


class DecideBody(BaseModel):
    approve: bool
    selected: list[str] | None = Field(default=None, max_length=200)
    password: str = Field(default="", max_length=1024)


@router.get("/api/code/projects/{project_id}/tasks")
async def code_tasks(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                     limit: int = 20) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=20)
    rows = (await db.execute(select(CodeTask).where(CodeTask.project_id == project_id)
                             .order_by(CodeTask.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    awaiting = [t.id for t in rows[:lim] if t.status == "awaiting"]
    await db.commit()
    for task_id in awaiting:
        await agent.reconcile_task(task_id, user_id=user.id)
    if awaiting:
        rows = (await db.execute(select(CodeTask).where(CodeTask.project_id == project_id)
                                 .order_by(CodeTask.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([task_dict(t) for t in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/tasks")
async def code_create_task(project_id: int, body: TaskBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    text = body.prompt.strip()
    fact = project_memory.parse_remember(text)
    if fact:
        row, created = await project_memory.remember(db, project, fact)
        await db.commit()
        await sync(user.id, "code_memory", "create", row.id, {"project_id": project.id})
        return {"memory": project_memory.memory_dict(row), "created": created,
                "message": "Saved to this project's memory - Elvin uses it in every later task here (and only here)."}
    await spam_guard(user.id, f"code:{project_id}:{text}")
    image: bytes | None = None
    if body.image:
        m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$", body.image, re.S)
        if not m:
            raise HTTPException(400, "the attachment must be a PNG, JPEG, WebP or GIF image")
        try:
            image = base64.b64decode(m.group(2), validate=True)
            await agent.check_image_upload(image)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, str(exc) or "invalid image") from exc
    await db.commit()
    try:
        task = await agent.create_task(db, project, text, effort=body.effort, user_id=user.id, image=image)
    except agent.TaskConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return task_dict(task)


@router.get("/api/code/tasks/{task_id}")
async def code_task(task_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    task = await _task_or_404(db, task_id)
    if task.status == "awaiting":
        await db.commit()
        await agent.reconcile_task(task_id, user_id=user.id)
        await db.refresh(task)
    data = task_dict(task)
    change = (await db.execute(select(CodeChangeSet).where(CodeChangeSet.task_id == task_id)
                               .order_by(CodeChangeSet.id.desc()).limit(1))).scalar_one_or_none()
    data["change"] = change_dict(change) if change else None
    if task.approval_id:
        appr = await db.get(Approval, task.approval_id)
        data["approval"] = approvals_svc.serialize(appr) if appr else None
    return data


@router.get("/api/code/tasks/{task_id}/events")
async def code_task_events(task_id: int, user: CurrentUser, db: DbSession, after: int = 0,
                           limit: int = 200) -> dict[str, Any]:
    await _task_or_404(db, task_id)
    lim = max(1, min(500, limit))
    rows = (await db.execute(select(CodeTaskEvent).where(CodeTaskEvent.task_id == task_id, CodeTaskEvent.id > after)
                             .order_by(CodeTaskEvent.id).limit(lim + 1))).scalars().all()
    items = [event_dict(e) for e in rows[:lim]]
    return {"items": items, "has_more": len(rows) > lim, "last_id": items[-1]["id"] if items else after}


@router.get("/api/code/changes/{change_id}")
async def code_change(change_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    change = await db.get(CodeChangeSet, change_id)
    if change is None:
        raise HTTPException(404, "change set not found")
    return change_dict(change)


@router.post("/api/code/tasks/{task_id}/decide")
async def code_decide(task_id: int, body: DecideBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Approve (optionally only some files/commands) or decline the open change set of a task."""
    task = await _task_or_404(db, task_id)
    if task.status != "awaiting" or not task.approval_id:
        raise HTTPException(409, "this task is not waiting for an approval")
    change = (await db.execute(select(CodeChangeSet).where(CodeChangeSet.task_id == task_id,
                                                           CodeChangeSet.approval_id == task.approval_id)
                               )).scalar_one_or_none()
    if change is None or change.status != "proposed":
        raise HTTPException(409, "the change set is no longer pending")
    approval_id = task.approval_id
    if body.approve:
        allowed = {f["path"] for f in change.files or []} | set(change.deletes or []) | \
            {f"cmd:{i}" for i in range(len(change.commands or []))}
        selected = body.selected
        if selected is not None:
            unknown = [s for s in selected if s not in allowed]
            if unknown:
                raise HTTPException(400, f"unknown items: {', '.join(unknown[:5])}")
            if not selected:
                raise HTTPException(400, "select at least one item - or decline the change set")
        deletes = [d for d in change.deletes or [] if selected is None or d in selected]
        if deletes and not await password_ok(db, user.id, body.password):
            raise HTTPException(403, "Deleting files needs your password - nothing was done.")
        change.selected = selected
    await db.commit()
    appr = await approvals_svc.decide(db, approval_id, body.approve, by="user", user_id=user.id)
    await sync(user.id, "approval", "update", appr.id, approvals_svc.serialize(appr))
    if not body.approve:
        await agent.reconcile_task(task_id, user_id=user.id)
    return {"ok": True, "approval": approvals_svc.serialize(appr)}


class SelectBody(BaseModel):
    selected: list[str] | None = Field(default=None, max_length=200)


@router.post("/api/code/tasks/{task_id}/select")
async def code_select(task_id: int, body: SelectBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Partial approval: remember which files / deletions / commands of the open change set to apply (the
    permission dialog then approves only those). ``null`` = everything."""
    task = await _task_or_404(db, task_id)
    change = (await db.execute(select(CodeChangeSet).where(CodeChangeSet.task_id == task_id,
                                                           CodeChangeSet.approval_id == task.approval_id)
                               )).scalar_one_or_none() if task.approval_id else None
    if task.status != "awaiting" or change is None or change.status != "proposed":
        raise HTTPException(409, "this task has no open change set")
    allowed = {f["path"] for f in change.files or []} | set(change.deletes or []) | \
        {f"cmd:{i}" for i in range(len(change.commands or []))}
    if body.selected is not None:
        unknown = [s for s in body.selected if s not in allowed]
        if unknown:
            raise HTTPException(400, f"unknown items: {', '.join(unknown[:5])}")
        if not body.selected:
            raise HTTPException(400, "select at least one item - or decline the change set")
    change.selected = body.selected
    await db.commit()
    await sync(user.id, "code_change", "update", change.id, {"task_id": task_id, "selected": body.selected})
    return {"ok": True, "selected": body.selected}


@router.post("/api/code/tasks/{task_id}/stop")
async def code_stop(task_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _task_or_404(db, task_id)
    await db.commit()
    task = await agent.stop_task(task_id, user_id=user.id)
    return task_dict(task)


@router.post("/api/code/tasks/{task_id}/retry")
async def code_retry(task_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await _task_or_404(db, task_id)
    await db.commit()
    try:
        task = await agent.retry_task(task_id, user_id=user.id)
    except agent.TaskConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return task_dict(task)


@router.get("/api/code/tasks/{task_id}/image")
async def code_task_image(task_id: int, user: CurrentUser, db: DbSession, step: int | None = None) -> Response:
    await _task_or_404(db, task_id)
    path = agent.task_image_path(task_id, f"-step{int(step)}" if step else "")
    if not path.exists():
        raise HTTPException(404, "no image")
    return Response(path.read_bytes(), media_type="image/png", headers={"Cache-Control": "no-store",
                                                                        "X-Content-Type-Options": "nosniff"})


# ------------------------------------------------------------------ files (editor)
class SaveBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    content: str = Field(max_length=L.MAX_EDITOR_FILE_BYTES)
    base_sha: str | None = Field(default=None, max_length=64)
    create: bool = False


class NewBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    kind: str = Field(default="file", pattern="^(file|folder)$")


class RenameBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    new_path: str = Field(min_length=1, max_length=300)


class DeleteBody(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=200)
    password: str = Field(default="", max_length=1024)


@router.get("/api/code/projects/{project_id}/tree")
async def code_tree(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    return {"tree": tree(project_root(project.slug))}


@router.get("/api/code/projects/{project_id}/file")
async def code_file(project_id: int, path: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    try:
        target = resolve_in(project_root(project.slug), path)
    except PathRefused as exc:
        raise _refused(exc) from exc
    if not target.is_file():
        raise HTTPException(404, "file not found")
    size = target.stat().st_size
    clean = _clean(path)
    ext = clean.rsplit(".", 1)[-1].lower() if "." in clean else ""
    if ext in IMAGE_EXT:
        return {"path": clean, "kind": "image", "size": size, "url": f"/api/code/projects/{project_id}/raw?path="
                + clean.replace("&", "%26").replace("#", "%23").replace("?", "%3F")}
    if size > L.MAX_EDITOR_FILE_BYTES:
        return {"path": clean, "kind": "too_big", "size": size}
    data = target.read_bytes()
    if not is_text_bytes(data):
        return {"path": clean, "kind": "binary", "size": size, "sha": sha256_bytes(data)}
    return {"path": clean, "kind": "text", "size": size, "sha": sha256_bytes(data), "language": _lang(clean),
            "content": data.decode("utf-8"), "run": platforms.commands_for(clean)}


@router.get("/api/code/projects/{project_id}/raw")
async def code_raw(project_id: int, path: str, user: CurrentUser, db: DbSession) -> Response:
    """Image preview only (served with a sandboxing CSP; nothing else is served raw)."""
    project = await project_or_404(db, project_id)
    try:
        target = resolve_in(project_root(project.slug), path)
    except PathRefused as exc:
        raise _refused(exc) from exc
    ext = target.name.rsplit(".", 1)[-1].lower() if "." in target.name else ""
    if ext not in IMAGE_EXT or not target.is_file():
        raise HTTPException(404, "no image preview for this file")
    if target.stat().st_size > L.IMAGE_PREVIEW_MAX_BYTES:
        raise HTTPException(413, "image too large to preview")
    media = "image/svg+xml" if ext == "svg" else (mimetypes.guess_type(target.name)[0] or "application/octet-stream")
    return Response(target.read_bytes(), media_type=media, headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Content-Disposition": "inline"})


@router.put("/api/code/projects/{project_id}/file")
async def code_save(project_id: int, body: SaveBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Ctrl+S: atomic write through the journal + a timestamped version (conflict-checked)."""
    project = await project_or_404(db, project_id)
    await db.commit()  # no read transaction kept open across the file write (SQLite: it would lose the later write)
    path = _clean(body.path)
    data = body.content.encode("utf-8")
    if len(data) > L.MAX_EDITOR_FILE_BYTES:
        raise HTTPException(413, "file too large for the editor")
    async with project_lock(project.id):
        base = project_root(project.slug)
        try:
            target = resolve_in(base, path)
        except PathRefused as exc:
            raise _refused(exc) from exc
        exists = target.is_file()
        if not exists and not body.create and body.base_sha is not None:
            raise HTTPException(409, "the file was deleted meanwhile")
        current = sha256_bytes(target.read_bytes()) if exists else None
        if body.base_sha is not None and current != body.base_sha:
            raise HTTPException(409, "The file changed since you opened it (another device or Elvin). Reload it "
                                     "or save again to overwrite.")
        try:
            await run_uncancellable(apply_changes, project.id, base, [Change(path, data)], label=f"save {path}")
        except (JournalError, PathRefused) as exc:
            raise HTTPException(400, str(exc)) from exc
        version = await _snapshot(db, project, f"saved {path}")
    await sync(user.id, "code_file", "update", None, {"project_id": project.id, "path": path,
                                                      "sha": sha256_bytes(data)})
    await sync(user.id, "code_version", "create", version.id if version else None, {"project_id": project.id})
    return {"ok": True, "path": path, "sha": sha256_bytes(data),
            "version_no": version.version_no if version else None}


@router.post("/api/code/projects/{project_id}/files")
async def code_new(project_id: int, body: NewBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await db.commit()
    path = _clean(body.path)
    async with project_lock(project.id):
        base = project_root(project.slug)
        try:
            target = resolve_in(base, path)
        except PathRefused as exc:
            raise _refused(exc) from exc
        if target.exists():
            raise HTTPException(409, "something with that name already exists")
        if body.kind == "folder":
            target.mkdir(parents=True)
        else:
            await run_uncancellable(apply_changes, project.id, base, [Change(path, b"")], label=f"new {path}")
            await _snapshot(db, project, f"created {path}")
    await sync(user.id, "code_file", "create", None, {"project_id": project.id, "path": path})
    return {"ok": True, "path": path, "kind": body.kind}


@router.post("/api/code/projects/{project_id}/rename")
async def code_rename(project_id: int, body: RenameBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await db.commit()
    old, new = _clean(body.path), _clean(body.new_path)
    async with project_lock(project.id):
        base = project_root(project.slug)
        try:
            src, dst = resolve_in(base, old), resolve_in(base, new)
        except PathRefused as exc:
            raise _refused(exc) from exc
        if not src.exists():
            raise HTTPException(404, "not found")
        if dst.exists():
            raise HTTPException(409, "the new name already exists")
        if src.is_dir():
            moves = [(e.rel, new + e.rel[len(old):]) for e in iter_files(base, folder=old)]
        else:
            moves = [(old, new)]
        changes = []
        for a, b in moves:
            changes.append(Change(b, (base / a).read_bytes()))
            changes.append(Change(a, None))
        try:
            await run_uncancellable(apply_changes, project.id, base, changes, label=f"rename {old} -> {new}")
        except (JournalError, PathRefused) as exc:
            raise HTTPException(400, str(exc)) from exc
        if src.is_dir():
            _remove_empty_dirs(src)
        await _snapshot(db, project, f"renamed {old} to {new}")
    await sync(user.id, "code_file", "update", None, {"project_id": project.id, "path": new})
    return {"ok": True, "path": new, "moved": len(moves)}


@router.post("/api/code/projects/{project_id}/delete")
async def code_delete(project_id: int, body: DeleteBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting files always needs the password; the files stay recoverable in History."""
    project = await project_or_404(db, project_id)
    if not await password_ok(db, user.id, body.password):
        raise HTTPException(403, "Wrong password - nothing was deleted.")
    await db.commit()
    async with project_lock(project.id):
        base = project_root(project.slug)
        targets: list[str] = []
        folders = []
        for raw in body.paths:
            path = _clean(raw)
            try:
                target = resolve_in(base, path)
            except PathRefused as exc:
                raise _refused(exc) from exc
            if target.is_dir():
                folders.append(target)
                targets.extend(e.rel for e in iter_files(base, folder=path))
            elif target.is_file():
                targets.append(path)
        await _snapshot(db, project, "before deleting files", essential=True)  # a safety copy, even with history off
        if targets:
            await run_uncancellable(apply_changes, project.id, base, [Change(p, None) for p in targets],
                                    label="delete files")
        for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
            _remove_empty_dirs(folder)
        version = await _snapshot(db, project, f"deleted {len(targets)} file(s)")
    await sync(user.id, "code_file", "delete", None, {"project_id": project.id, "paths": body.paths[:50]})
    return {"ok": True, "deleted": len(targets), "version_no": version.version_no if version else None}


@router.post("/api/code/projects/{project_id}/upload")
async def code_upload(project_id: int, user: CurrentUser, db: DbSession, files: list[UploadFile] = File(...),
                      dest: str = Form("")) -> dict[str, Any]:
    """Upload files (or a .zip, unpacked safely into its own folder). Every file is scanned by ClamAV."""
    project = await project_or_404(db, project_id)
    folder = _clean(dest) if dest.strip() else ""
    await db.commit()
    if len(files) > 200:
        raise HTTPException(400, "at most 200 files per upload")
    zips = [f for f in files if (f.filename or "").lower().endswith(".zip")]
    results: list[dict[str, Any]] = []
    for upload in zips:
        data = await upload.read()
        target = f"{folder}/{archive.default_folder(upload.filename or '')}" if folder else \
            archive.default_folder(upload.filename or "")
        try:
            results.append(await archive.import_zip(db, project, data, dest=target, user_id=user.id))
        except (archive.ArchiveRefused, PathRefused, JournalError) as exc:
            raise HTTPException(400, f"{upload.filename}: {exc}") from exc
    plain = [f for f in files if f not in zips]
    if plain:
        items: list[tuple[str, bytes]] = []
        for upload in plain:
            data = await upload.read()
            if len(data) > 25 * 1024 * 1024:
                raise HTTPException(413, f"{upload.filename}: larger than 25 MB")
            name = (upload.filename or "file").replace("\\", "/")
            items.append((_clean(f"{folder}/{name}" if folder else name), data))
        try:
            infected = await archive.scan_files(items)
        except archive.ArchiveRefused as exc:
            raise HTTPException(503, str(exc)) from exc
        if infected:
            raise HTTPException(400, "ClamAV found malware, nothing was saved: "
                                + ", ".join(f"{i['path']} ({i['signature']})" for i in infected))
        async with project_lock(project.id):
            base = project_root(project.slug)
            try:
                await run_uncancellable(apply_changes, project.id, base, [Change(p, d) for p, d in items],
                                        label="upload")
            except (JournalError, PathRefused) as exc:
                raise HTTPException(400, str(exc)) from exc
            await _snapshot(db, project, f"uploaded {len(items)} file(s)")
        results.append({"ok": True, "files": len(items)})
    await sync(user.id, "code_file", "create", None, {"project_id": project.id})
    await sync(user.id, "code_version", "create", None, {"project_id": project.id})
    return {"ok": True, "results": results}


# ------------------------------------------------------------------ runs (sandbox)
class RunBody(BaseModel):
    command: str = Field(min_length=1, max_length=2000)


@router.get("/api/code/projects/{project_id}/runs")
async def code_runs(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                    limit: int = 20) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=20)
    rows = (await db.execute(select(CodeRun).where(CodeRun.project_id == project_id).order_by(CodeRun.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    items = [{**run_dict(r, with_output=False), "output_tail": (r.output or "")[-L.RUN_TAIL_CHARS:],
              "output_chars": len(r.output or "")} for r in rows[:lim]]
    return page(items, off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/runs")
async def code_run(project_id: int, body: RunBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Run a command YOU typed (editor Run button / task panel) in the sandbox - no approval needed."""
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "run", L.RUNS_PER_MINUTE)
    await db.commit()
    try:
        return await agent.start_run(db, project, body.command, user_id=user.id, source="editor")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/code/runs/{run_id}")
async def code_run_get(run_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    run = await db.get(CodeRun, run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    return run_dict(run)


@router.get("/api/code/projects/{project_id}/render")
async def code_render(project_id: int, path: str, user: CurrentUser, db: DbSession) -> Response:
    """Render an HTML page of the project to a PNG in network-blocked headless Chromium."""
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "render", 10)
    clean = _clean(path)
    if not clean.lower().endswith((".html", ".htm")):
        raise HTTPException(400, "only HTML pages can be rendered")
    try:
        png = await sandbox.render_html(project_root(project.slug), clean)
    except (sandbox.SandboxRefused, PathRefused) as exc:
        raise HTTPException(503, str(exc)) from exc
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ autocomplete
class CompleteBody(BaseModel):
    path: str = Field(default="", max_length=300)
    prefix: str = Field(max_length=20_000)
    suffix: str = Field(default="", max_length=10_000)


@router.post("/api/code/projects/{project_id}/complete")
async def code_complete(project_id: int, body: CompleteBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await project_or_404(db, project_id)
    await rate_limit(user.id, "complete", L.AUTOCOMPLETE_PER_MINUTE)
    await db.commit()
    text = await autocomplete.complete(body.prefix, body.suffix, path=body.path)
    return {"completion": text}


# ------------------------------------------------------------------ versions (history)
class RestoreBody(BaseModel):
    password: str = Field(default="", max_length=1024)


class VerifyBody(BaseModel):
    version_id: int | None = None


class SnapshotBody(BaseModel):
    label: str = Field(default="manual save point", max_length=200)


@router.get("/api/code/projects/{project_id}/versions")
async def code_versions(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                        limit: int = 30) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(CodeVersion).where(CodeVersion.project_id == project_id)
                             .order_by(CodeVersion.version_no.desc()).offset(off).limit(lim + 1))).scalars().all()
    total = (await db.execute(select(func.count()).select_from(CodeVersion)
                              .where(CodeVersion.project_id == project_id))).scalar_one()
    return page([version_dict(v) for v in rows[:lim]], off, lim, len(rows) > lim, total=int(total))


@router.get("/api/code/versions/{version_id}")
async def code_version(version_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    v = await db.get(CodeVersion, version_id)
    if v is None:
        raise HTTPException(404, "version not found")
    files = [{"path": p, "sha256": item[0], "size": item[1]} for p, item in sorted((v.manifest or {}).items())]
    return {**version_dict(v), "files": files}


@router.post("/api/code/projects/{project_id}/snapshot")
async def code_snapshot(project_id: int, body: SnapshotBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    version, created = await versions.snapshot(db, project, label=body.label.strip() or "manual save point",
                                               force=True)
    await sync(user.id, "code_version", "create", version.id if version else None, {"project_id": project.id})
    return {"ok": True, "created": created, "version": version_dict(version) if version else None}


@router.post("/api/code/projects/{project_id}/verify")
async def code_verify(project_id: int, body: VerifyBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await project_or_404(db, project_id)
    report = await versions.verify(db, project_id, version_id=body.version_id)
    await sync(user.id, "code_version", "update", body.version_id, {"project_id": project_id})
    return report


@router.get("/api/code/projects/{project_id}/diff")
async def code_diff(project_id: int, user: CurrentUser, db: DbSession, a: int, b: int | None = None
                    ) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    try:
        return await versions.diff(db, project, a, b)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/api/code/versions/{version_id}/restore-plan")
async def code_restore_plan(version_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    v = await db.get(CodeVersion, version_id)
    if v is None:
        raise HTTPException(404, "version not found")
    project = await project_or_404(db, v.project_id)
    plan = await versions.restore_plan(db, project, version_id)
    return {**plan, "writes": plan["writes"][:300], "deletes": plan["deletes"][:300],
            "write_count": len(plan["writes"]), "delete_count": len(plan["deletes"])}


@router.post("/api/code/versions/{version_id}/restore")
async def code_restore(version_id: int, body: RestoreBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Restore a version. A restore that removes files needs the password (checked here)."""
    v = await db.get(CodeVersion, version_id)
    if v is None:
        raise HTTPException(404, "version not found")
    project = await project_or_404(db, v.project_id)
    verified = bool(body.password) and await password_ok(db, user.id, body.password)
    if body.password and not verified:
        raise HTTPException(403, "Wrong password - nothing was restored.")
    await db.commit()
    try:
        result = await versions.restore(db, project, version_id, password_verified=verified,
                                        label=f"restored v{v.version_no}")
    except versions.PasswordRequired as exc:
        raise HTTPException(403, str(exc)) from exc
    except (versions.BlobCorrupt, JournalError) as exc:
        raise HTTPException(409, f"Restore refused: {exc}") from exc
    await sync(user.id, "code_version", "create", result.get("version_id"), {"project_id": project.id})
    await sync(user.id, "code_file", "update", None, {"project_id": project.id})
    return result


# ------------------------------------------------------------------ project memory
class MemoryBody(BaseModel):
    fact: str = Field(min_length=3, max_length=600)


@router.get("/api/code/projects/{project_id}/memory")
async def code_memory(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                      limit: int = 50) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=50)
    rows, more = await project_memory.list_memories(db, project_id, offset=off, limit=lim)
    return page([project_memory.memory_dict(m) for m in rows], off, lim, more)


@router.post("/api/code/projects/{project_id}/memory")
async def code_memory_add(project_id: int, body: MemoryBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    fact = project_memory.parse_remember(body.fact) or body.fact.strip()
    row, created = await project_memory.remember(db, project, fact)
    await db.commit()
    await sync(user.id, "code_memory", "create", row.id, {"project_id": project_id})
    return {**project_memory.memory_dict(row), "created": created}


@router.delete("/api/code/projects/{project_id}/memory/{memory_id}")
async def code_memory_delete(project_id: int, memory_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting a memory is confirmed in a UI dialog first."""
    await project_or_404(db, project_id)
    if not await project_memory.delete_memory(db, project_id, memory_id):
        raise HTTPException(404, "memory not found")
    await db.commit()
    await sync(user.id, "code_memory", "delete", memory_id, {"project_id": project_id})
    return {"ok": True}


# ------------------------------------------------------------------ vuln scan
@router.get("/api/code/projects/{project_id}/vulnscans")
async def code_vulnscans(project_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                         limit: int = 20) -> dict[str, Any]:
    await project_or_404(db, project_id)
    off, lim = page_args(offset, limit, default=20)
    rows = (await db.execute(select(CodeVulnScan).where(CodeVulnScan.project_id == project_id)
                             .order_by(CodeVulnScan.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([vulns.scan_dict(s, full=False) for s in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/code/projects/{project_id}/vulnscans")
async def code_vulnscan_start(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "vulnscan", 6)
    await db.commit()
    scan = await vulns.start_scan(db, project, user_id=user.id)
    return vulns.scan_dict(scan)


@router.get("/api/code/vulnscans/{scan_id}")
async def code_vulnscan(scan_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    scan = await db.get(CodeVulnScan, scan_id)
    if scan is None:
        raise HTTPException(404, "scan not found")
    return vulns.scan_dict(scan)


@router.get("/api/code/vulnscans/{scan_id}/fix/{index}")
async def code_vuln_fix_preview(scan_id: int, index: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    scan = await db.get(CodeVulnScan, scan_id)
    if scan is None:
        raise HTTPException(404, "scan not found")
    project = await project_or_404(db, scan.project_id)
    try:
        prev = await vulns.preview_fix(db, project, scan_id, index)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {k: prev[k] for k in ("manifest", "diff", "finding")}


@router.post("/api/code/vulnscans/{scan_id}/fix/{index}")
async def code_vuln_fix(scan_id: int, index: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    scan = await db.get(CodeVulnScan, scan_id)
    if scan is None:
        raise HTTPException(404, "scan not found")
    project = await project_or_404(db, scan.project_id)
    try:
        appr = await vulns.request_fix(db, project, scan_id, index, user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "approval_id": appr.id, "message": "Check the diff in the permission dialog and approve."}


# ------------------------------------------------------------------ the tool routers (bug hunt, load test, git, clone)
def _feature_routers() -> list[APIRouter]:
    found: list[APIRouter] = []
    for info in sorted(pkgutil.iter_modules(_code_pkg.__path__), key=lambda i: i.name):
        if info.name.startswith("api_"):
            module = importlib.import_module(f"{_code_pkg.__name__}.{info.name}")
            sub = getattr(module, "router", None)
            if isinstance(sub, APIRouter):
                found.append(sub)
    return found


routers = [router, *_feature_routers()]

