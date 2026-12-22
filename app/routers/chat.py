"""Chat + projects: pages and APIs (create, send, regenerate, stop, rename, pin, archive, move, reorder, delete).

Sending a message: pictures (``images``: data URLs) are checked, virus-scanned, cleaned and stored as workspace files
(app/services/chat_pictures.py) - the message keeps only their file ids; a folder attached in the composer is
uploaded once as one tree (``POST /api/chats/attach-folder``) and travels with the message as one unit
(``folders``: its upload batch + file ids), so a folder of any size (up to LIMITS["attached_folder_files"]) is not
limited by the per-message attachment count. Every user message records where it was sent from (``meta.origin``:
ip, client id, "<browser> on <os>"), so "this device" / "my device" means the device the user is chatting from.

Regenerating (``POST /api/chats/{id}/messages/{message_id}/regenerate``) writes a new reply for a question: the old
reply and everything below it are deleted (the page asks first when that is more than the reply itself), the
chat's running replies are stopped and the question is answered again; with ``content`` it edits and resends the
user's last message. A reply's steps timeline is ``GET /api/chats/{id}/messages/{message_id}/steps``.

Answering a clarifying question (``POST /api/chats/{id}/messages/{message_id}/answer``, app/services/clarify.py): the
picked option or the user's own words become their message, linked to the question, and the saved task goes on.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import delete, func, select
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.core.access import INTEGRITY
from app.core.config import get_settings
from app.core.guards import client_id, client_ip, page, page_args, spam_guard
from app.core.limits import LIMITS, enforce_count
from app.core.templating import render
from app.db.session import DbSession, get_sessionmaker
from app.decorators.auth import CurrentUser
from app.models.approvals import Approval
from app.models.chat import Chat, Message, Project
from app.models.files import WorkspaceFile
from app.models.jobs import Job
from app.services import api_exchange, api_policy, chat_pictures, clarify, file_ops
from app.services import approvals as approvals_svc
from app.services import chat_service as cs
from app.services import workspace as ws
from app.services.approvals import create_approval
from app.services.browser import page_context
from app.services.llm_router import EFFORTS
from app.services.memory import PROCESSED_KEY
from app.services.planner import runs_without_model
from app.services.queue import QueueFull, _check_job_rate, cancel, enqueue, queue_stats
from app.services.realtime import _label, sync

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])
ROUTER_ORDER = 30
NAV = [
    {"label": "Chat", "href": "/chat", "icon": "chat", "order": 10, "group": "Work"},
    {"label": "Projects", "href": "/projects", "icon": "folder", "order": 20, "group": "Work"},
]
MB = 1024 * 1024


# ------------------------------------------------------------------------- pages
def page_limits() -> dict[str, int | float]:
    """Limits the composer mirrors (the server enforces them all)."""
    from app.services.device_profile import media_limits

    settings = get_settings()
    media = media_limits()  # minutes of video / audio this device reads (MEDIA_*_MAX_MINUTES formulas in .env)
    return {"message_chars": LIMITS["message_chars"], "attachments": LIMITS["attachments_per_message"],
            "pictures": LIMITS["chat_pictures_per_message"], "picture_mb": LIMITS["chat_picture_mb"],
            "folder_files": LIMITS["attached_folder_files"], "folder_mb": LIMITS["attached_folder_mb"],
            "folders": LIMITS["attached_folders_per_message"], "file_mb": file_ops.max_file_bytes() // MB,
            "request_mb": int(settings.MAX_REQUEST_SIZE_MB),
            **{key: int(v) if float(v).is_integer() else v for key, v in (
                ("video_minutes", media.get("MEDIA_VIDEO_MAX_MINUTES")),
                ("audio_minutes", media.get("MEDIA_AUDIO_MAX_MINUTES")))}}


@router.get("/", include_in_schema=False, name="home")
async def home(user: CurrentUser) -> RedirectResponse:
    return RedirectResponse("/chat", status_code=303)


@router.get("/chat", response_class=HTMLResponse, name="chat_page")
async def chat_page(user: CurrentUser, db: DbSession) -> Response:
    return render("chat/index.html", {"title": "Chat", "chat_id": None, "efforts": EFFORTS, "limits": page_limits()})


@router.get("/chat/{chat_id}", response_class=HTMLResponse, name="chat_view")
async def chat_view(chat_id: int, user: CurrentUser, db: DbSession) -> Response:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        return RedirectResponse("/chat", status_code=303)
    return render("chat/index.html", {"title": chat.title, "chat_id": chat.id, "efforts": EFFORTS,
                                      "limits": page_limits()})


@router.get("/projects", response_class=HTMLResponse, name="projects_page")
async def projects_page(user: CurrentUser) -> Response:
    return render("chat/projects.html", {"title": "Projects"})


# ------------------------------------------------------------------------- chats API
class ChatCreate(BaseModel):
    title: str = Field(default="New chat", max_length=200)
    project_id: int | None = None
    effort: str = Field(default="medium", pattern="^(low|medium|high|max)$")


class ChatPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None
    archived: bool | None = None
    project_id: int | None = None
    move_to_project: bool = False
    effort: str | None = Field(default=None, pattern="^(low|medium|high|max)$")
    character_id: int | None = None
    set_character: bool = False


class FolderRef(BaseModel):
    """A folder attached as one unit: its upload batch and the ids of its files (from POST /api/chats/attach-folder)."""

    batch: str = Field(pattern=r"^[A-Za-z0-9_-]{6,40}$")
    file_ids: list[int] = Field(min_length=1, max_length=LIMITS["attached_folder_files"])


class PageRef(BaseModel):
    """The built-in browser's tab a question is about: the server reads the page itself (page_context.py)."""

    tab: str = Field(pattern=r"^[0-9a-f]{6,32}$")


class SendBody(BaseModel):
    content: str = Field(min_length=1, max_length=LIMITS["message_chars"])
    effort: str = Field(default="medium", pattern="^(low|medium|high|max)$")
    attachments: list[int] = Field(default_factory=list, max_length=LIMITS["attachments_per_message"])
    # The composer's "Search the web" toggle: the planner researches the question (planner.force_web). A real boolean.
    web: StrictBool = False
    # data:image/(png|jpeg|webp|gif|bmp);base64,... - stored as files, see app/services/chat_pictures.py
    images: list[str] = Field(default_factory=list, max_length=LIMITS["chat_pictures_per_message"])
    folders: list[FolderRef] = Field(default_factory=list, max_length=LIMITS["attached_folders_per_message"])
    # Retry of a failed/stopped reply: the original question (and its attachments) is sent again as a new turn.
    retry_of: int | None = Field(default=None, ge=1)
    page: PageRef | None = None  # asked from the browser's AI panel: the page's text joins this chat's context


class Reorder(BaseModel):
    ids: list[int] = Field(max_length=1000)


class ChatReorder(BaseModel):
    """Move one chat next to another (``before_id`` / ``after_id``); the server renumbers every chat, so chats that
    are not loaded in the list keep their order. ``ids`` (older clients): those chats in their new order."""

    id: int | None = None
    before_id: int | None = None
    after_id: int | None = None
    ids: list[int] | None = Field(default=None, max_length=1000)


@router.get("/api/chats")
async def api_list_chats(user: CurrentUser, db: DbSession, project_id: int | None = None, archived: bool = False,
                         q: str = "", offset: int = 0, limit: int = 30, all: bool = False) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows, more = await cs.list_chats(db, project_id=project_id, archived=archived, q=q[:100], offset=off, limit=lim,
                                     all_projects=all)
    return page(await api_policy.annotate(db, [cs.chat_dict(c) for c in rows]), off, lim, more)


@router.post("/api/chats")
async def api_create_chat(body: ChatCreate, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        chat = await cs.create_chat(db, title=body.title, project_id=body.project_id, effort=body.effort)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    await db.commit()
    data = cs.chat_dict(chat)
    await sync(user.id, "chat", "create", chat.id, data)
    return data


@router.get("/api/chats/{chat_id}")
async def api_get_chat(chat_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    return (await api_policy.annotate(db, [cs.chat_dict(chat)]))[0]


@router.patch("/api/chats/{chat_id}")
async def api_patch_chat(chat_id: int, body: ChatPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    if body.title is not None:
        chat.title = body.title.strip() or chat.title
    if body.pinned is not None:
        if body.pinned and not chat.pinned:
            pinned_q = select(func.count()).select_from(Chat).where(Chat.pinned.is_(True))
            pinned = (await db.execute(pinned_q)).scalar_one()
            if pinned >= LIMITS["pinned_chats"]:
                raise HTTPException(409, f"At most {LIMITS['pinned_chats']} pinned chats.")
        chat.pinned = body.pinned
    if body.archived is not None:
        chat.archived = body.archived
    if body.move_to_project:
        if body.project_id is not None:
            if await db.get(Project, body.project_id) is None:
                raise HTTPException(404, "project not found")
            await enforce_count(db, Chat, "chats_per_project", Chat.project_id == body.project_id,
                                what="chats in this project")
        chat.project_id = body.project_id
    if body.effort is not None:
        chat.effort = body.effort
    if body.set_character:
        chat.character_id = body.character_id
    await db.commit()
    data = cs.chat_dict(chat)
    await sync(user.id, "chat", "update", chat.id, data)
    return data


@router.post("/api/chats/reorder")
async def api_reorder(body: ChatReorder, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if body.id is not None:
        if body.before_id is None and body.after_id is None:
            raise HTTPException(422, "Say where the chat goes: before_id or after_id.")
        if not await cs.move_chat(db, body.id, before_id=body.before_id, after_id=body.after_id):
            raise HTTPException(404, "chat not found")
        data: dict[str, Any] = {"id": body.id, "before_id": body.before_id, "after_id": body.after_id}
    elif body.ids:
        await cs.reorder(db, body.ids)
        data = {"ids": body.ids}
    else:
        raise HTTPException(422, "Send id with before_id/after_id (or ids).")
    await db.commit()
    await sync(user.id, "chat", "reorder", None, data)
    return {"ok": True}


@router.delete("/api/chats/{chat_id}")
async def api_delete_chat(chat_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deleting needs confirmation: the UI asks in a dialog first; this endpoint is only called after 'Delete'."""
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    if (key_name := await api_policy.protecting_key(db, chat_id)) is not None:
        raise HTTPException(409, f"This chat belongs to the API key “{key_name}” and stays until that key is revoked. "
                                 "Revoke the key on the API keys page (/api-keys), then delete the chat.")
    # Replies still queued or being written for this chat are stopped first: they would answer into nothing.
    pending = (await db.execute(select(Job.id).where(Job.chat_id == chat_id,
                                                     Job.status.in_(("queued", "running", "waiting"))))).scalars().all()
    await api_policy.chat_deleted(db, chat_id)
    await db.delete(chat)
    await db.commit()
    for job_id in pending:
        await cancel(job_id)
    await sync(user.id, "chat", "delete", chat_id)
    return {"ok": True, "jobs_cancelled": len(pending)}


@router.get("/api/chats/{chat_id}/messages")
async def api_messages(chat_id: int, user: CurrentUser, db: DbSession, before: int | None = None,
                       limit: int = 40) -> dict[str, Any]:
    _, lim = page_args(0, limit, default=40, maximum=100)
    stmt = select(Message).where(Message.chat_id == chat_id)
    if before:
        stmt = stmt.where(Message.id < before)
    rows = (await db.execute(stmt.order_by(Message.id.desc()).limit(lim + 1))).scalars().all()
    items = await cs.with_live_cards(db, [cs.message_dict(m) for m in reversed(rows[:lim])])
    items = await cs.with_steps(db, items)
    return {"items": _with_streamed_text(items), "has_more": len(rows) > lim,
            "before": items[0]["id"] if items else None}


@router.get("/api/chats/{chat_id}/messages/{message_id}/steps")
async def api_message_steps(chat_id: int, message_id: int, user: CurrentUser, db: DbSession, offset: int = 0,
                            limit: int = 100) -> dict[str, Any]:
    """A reply's steps timeline (``[{level, text}]``, oldest first, paginated): read from its job's log while it is
    still running - a page opened mid-reply rebuilds the timeline from it, then follows the live ``terminal``
    events - and from the copy saved in ``meta.steps`` once it ended."""
    msg = await db.get(Message, message_id)
    if msg is None or msg.chat_id != chat_id:
        raise HTTPException(404, "message not found")
    off, lim = page_args(offset, limit, default=100, maximum=200)
    saved = (msg.meta or {}).get("steps")
    if msg.status not in cs.OPEN_STATES and isinstance(saved, list):
        items, more, source = saved[off:off + lim], len(saved) > off + lim, "saved"
    elif msg.job_id:
        (items, more), source = await cs.job_steps(db, msg.job_id, offset=off, limit=lim), "job"
    else:
        items, more, source = [], False, "none"
    return {**page(items, off, lim, more), "message_id": msg.id, "status": msg.status, "source": source}


def _with_streamed_text(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A reply still streaming in this process shows everything streamed so far (the database copy is saved about
    once a second): a device that opens the chat mid-answer starts from there and follows the deltas."""
    try:
        from app.services.queue import streamed_text
    except ImportError:  # pragma: no cover - older queue module
        return items
    for item in items:
        if item.get("status") in ("pending", "streaming") and item.get("job_id"):
            live, saved = streamed_text(item["job_id"]) or "", item.get("content") or ""
            if len(live) > len(saved) and live.startswith(saved):
                item["content"] = live
    return items


async def _folder_units(db: DbSession, refs: list[FolderRef]) -> list[dict[str, Any]]:
    """Check folders attached as one unit (every file exists, is not in the recycle bin and belongs to that upload
    batch; size cap) and describe them for the message: ``{"batch", "name", "path", "files", "bytes", "file_ids"}``."""
    units: list[dict[str, Any]] = []
    for ref in refs:
        ids = list(dict.fromkeys(int(i) for i in ref.file_ids))
        rows: list[WorkspaceFile] = []
        for start in range(0, len(ids), 500):
            rows.extend((await db.execute(select(WorkspaceFile).where(
                WorkspaceFile.id.in_(ids[start:start + 500])))).scalars().all())
        by_id = {r.id: r for r in rows}
        good = [by_id[i] for i in ids if i in by_id and not by_id[i].deleted
                and (by_id[i].meta or {}).get("batch") == ref.batch]
        if len(good) != len(ids):
            raise HTTPException(422, "The attached folder changed (files were deleted or moved) - attach it again.")
        total = sum(int(r.size or 0) for r in good)
        if total > LIMITS["attached_folder_mb"] * MB:
            raise HTTPException(413, f"An attached folder may hold at most {LIMITS['attached_folder_mb']} MB.")
        tops = {str((r.meta or {}).get("rel_path") or r.name).split("/", 1)[0] for r in good}
        roots = {(r.meta or {}).get("folder_root") for r in good}
        if len(roots) == 1 and None not in roots:
            path = str(next(iter(roots)))
        else:
            dirs = [r.path.rsplit("/", 1)[0] for r in good if "/" in r.path]
            path = os.path.commonpath(dirs).replace("\\", "/") if len(dirs) == len(good) else ""
        units.append({"batch": ref.batch, "name": next(iter(tops)) if len(tops) == 1 else "folder", "path": path,
                      "files": len(good), "bytes": total, "file_ids": ids})
    return units


async def _retry_source(db: DbSession, chat_id: int, failed_id: int) -> Message | None:
    """The user message a failed/stopped reply answered (None when it no longer exists)."""
    failed = await db.get(Message, failed_id)
    if failed is None or failed.chat_id != chat_id or failed.role != "assistant" \
            or failed.status not in ("error", "stopped"):
        raise HTTPException(409, "Only a failed or stopped reply of this chat can be retried.")
    return await cs.question_of(db, failed)


async def _check_media(db: DbSession, file_ids: list[int]) -> None:
    """Refuse attached audio / video that is longer than this device reads (the message says how to change it)."""
    from app.services import media_understanding

    try:
        await media_understanding.check_attachments(db, file_ids)
    except media_understanding.MediaTooLong as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def message_origin(request: Request) -> dict[str, Any]:
    """Where a user message was sent from (``meta.origin``): other agents resolve "this device" / "my device" to it.
    ``client_id`` is the browser's ``elvin_cid`` cookie (None without one)."""
    return {"ip": client_ip(request), "client_id": client_id(request),
            "label": _label(request.headers.get("user-agent", ""))}


@router.post("/api/chats/{chat_id}/messages")
async def api_send(chat_id: int, body: SendBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    text = body.content.strip()
    origin = await _retry_source(db, chat_id, body.retry_of) if body.retry_of else None
    attached = [*body.attachments, *(i for f in body.folders for i in f.file_ids)]
    await api_exchange.check_admin_message(  # in an API key's chat its policy holds for the admin's messages as well
        db, chat_id, file_ids=attached, pictures=bool(body.images), page=body.page is not None)
    if origin is not None:
        text = origin.content.strip() or text
    if not text:
        raise HTTPException(400, "Empty message")
    if len(body.attachments) + len(body.images) > LIMITS["attachments_per_message"]:
        raise HTTPException(422, f"At most {LIMITS['attachments_per_message']} files and pictures per message - "
                                 "attach a folder to send more files as one unit.")
    try:
        snapshot = (await page_context.capture(body.page.tab, text) if body.page is not None and origin is None
                    else None)
    except page_context.PageRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    await spam_guard(user.id, f"{chat_id}:{text}" + (f":retry:{body.retry_of}" if body.retry_of else ""))
    meta: dict[str, Any] = {"effort": body.effort, "origin": message_origin(request)}
    if origin is not None:  # a retry asks the same question with the same attachments
        meta.update({k: v for k, v in (origin.meta or {}).items()
                     if k in ("attachments", "image_file_ids", "folders", "web", "page", "answer_to") and v})
        meta["retry_of"] = body.retry_of
    else:
        folders = await _folder_units(db, body.folders) if body.folders else []
        if body.attachments:  # audio / video longer than this device's limit (MEDIA_*_MAX_MINUTES in .env): 413
            await _check_media(db, body.attachments)
        try:
            pictures = await chat_pictures.store_pictures(db, body.images, chat=chat, user_id=user.id)
        except chat_pictures.PictureRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except file_ops.FileOpError as exc:
            raise HTTPException(exc.status, f"Picture not accepted: {exc}") from exc
        attached = list(dict.fromkeys([*body.attachments, *(p.id for p in pictures)]))
        if attached:
            # Listed like attached files, so the planner and the tools (charts, receipts, estimates) can use them.
            meta["attachments"] = attached
            if body.attachments:  # granted like uploads, also when the chat did not exist yet at upload time
                await file_ops.grant(db, chat.id, body.attachments)
        if pictures:
            meta["image_file_ids"] = [p.id for p in pictures]
        if folders:
            meta["folders"] = folders
    if body.web:
        meta["web"] = True
    if snapshot is not None:
        meta["page"] = snapshot.meta()
    # The checks above only read: start the writes in a fresh transaction (SQLite/WAL refuses to upgrade a read
    # snapshot that another writer - an indexing job, a worker - has moved past: "database is locked").
    await file_ops.end_read_transaction(db)
    chat.effort = body.effort
    user_msg = await cs.add_message(db, chat, "user", text, meta=meta)
    if snapshot is not None:
        await page_context.store(db, chat.id, user_msg.id, snapshot)
    assistant = await cs.add_message(db, chat, "assistant", "", status="pending",
                                     meta={"effort": body.effort, "reply_to": user_msg.id})
    await db.commit()
    payload = {"chat_id": chat.id, "user_message_id": user_msg.id, "assistant_message_id": assistant.id,
               "effort": body.effort}
    if not {"attachments", "folders", "web", "page"} & set(meta) and await runs_without_model(text):
        payload["no_wait"] = True  # "open YouTube" does not have to wait until the model is free
    try:
        job_id = await enqueue("chat.turn", payload, title=f"Reply in “{chat.title[:40]}”", chat_id=chat.id,
                               user_id=user.id,
                               idempotency_key=request.headers.get("x-idempotency-key") or None)
    except HTTPException:
        await db.delete(assistant)
        await db.delete(user_msg)
        chat.message_count = max(0, chat.message_count - 2)
        await db.commit()
        raise
    assistant.job_id = job_id
    await db.commit()
    await sync(user.id, "message", "create", user_msg.id, cs.message_dict(user_msg))
    await sync(user.id, "message", "create", assistant.id, cs.message_dict(assistant))
    await sync(user.id, "chat", "update", chat.id, cs.chat_dict(chat))
    return {"job_id": job_id, "user_message": cs.message_dict(user_msg),
            "assistant_message": cs.message_dict(assistant)}


class AnswerBody(BaseModel):
    """The answer to a clarifying question: one of its options, or the user's own explanation ("Other")."""

    option: str | None = Field(default=None, pattern=r"^[1-9]$")
    text: str | None = Field(default=None, max_length=clarify.ANSWER_CHARS)


@router.post("/api/chats/{chat_id}/messages/{message_id}/answer")
async def api_answer_question(chat_id: int, message_id: int, body: AnswerBody, request: Request, user: CurrentUser,
                              db: DbSession) -> dict[str, Any]:
    """Answer the poll of an assistant message (``meta.question``) once. The answer is saved on the question and added
    as the user's message (``meta.answer_to``), in one transaction; the chat turn that replies to it carries on with
    the task saved with the question (app/services/planner.py, "Clarifying questions")."""
    chat = await db.get(Chat, chat_id)
    asked = await db.get(Message, message_id)
    question = clarify.question_of(asked) if chat is not None and asked is not None \
        and asked.chat_id == chat_id and asked.role == "assistant" else None
    job = await db.get(Job, asked.job_id) if question is not None and asked is not None and asked.job_id else None
    owners = {question.get("user_id") if question else None, job.user_id if job is not None else None} - {None}
    if chat is None or question is None or owners - {user.id}:  # another user's question looks like no question
        raise HTTPException(404, "question not found")
    option = clarify.option_of(question, body.option) if body.option else None
    text = option["label"] if option else (body.text or "").strip()
    if body.option and option is None:
        raise HTTPException(422, "That is not one of the answers to this question.")
    if not text:
        raise HTTPException(422, "Pick an answer, or choose Other and write your own.")
    if question.get("status") != clarify.OPEN:
        raise HTTPException(409, "This question was already answered.")
    await spam_guard(user.id, f"{chat_id}:answer:{question['id']}:{text}")
    stats = await queue_stats()  # checked first: an answer is only taken when its reply can start
    if not stats["accepting"]:
        raise QueueFull(stats)
    await _check_job_rate(user.id)
    state = question.get("state") if isinstance(question.get("state"), dict) else {}
    effort = str(state.get("effort") or chat.effort or "medium")
    effort = effort if effort in EFFORTS else "medium"
    answer = clarify.answer_dict(question, option_id=option["id"] if option else None, text=text)
    await file_ops.end_read_transaction(db)
    asked = await clarify.locked_message(db, message_id)  # two answers at the same moment: the second one is refused
    answer_msg = await cs.add_message(db, chat, "user", text, meta={
        "effort": effort, "origin": message_origin(request),
        "answer_to": {"message_id": message_id, "question_id": question["id"], "question": question["text"],
                      "option": answer["option"]}})
    if asked is None or not clarify.settle(asked, {**answer, "message_id": answer_msg.id}):
        await db.rollback()
        raise HTTPException(409, "This question was already answered.")
    reply = await cs.add_message(db, chat, "assistant", "", status="pending",
                                 meta={"effort": effort, "reply_to": answer_msg.id})
    await db.commit()
    try:
        job_id = await enqueue("chat.turn", {"chat_id": chat.id, "user_message_id": answer_msg.id,
                                             "assistant_message_id": reply.id, "effort": effort},
                               title=f"Reply in “{chat.title[:40]}”", chat_id=chat.id, user_id=user.id,
                               idempotency_key=f"answer-{question['id']}-{answer_msg.id}", enforce_limit=False)
    except Exception as exc:  # nothing started: the question can be answered again
        await db.delete(reply)
        await db.delete(answer_msg)
        clarify.reopen(asked, question["id"])
        chat.message_count = max(0, chat.message_count - 2)
        await db.commit()
        raise HTTPException(503, "Your answer could not be sent - try again.") from exc
    reply.job_id = job_id
    await db.commit()
    asked_data = cs.message_dict(asked)
    await sync(user.id, "message", "update", asked.id, asked_data)
    await sync(user.id, "message", "create", answer_msg.id, cs.message_dict(answer_msg))
    await sync(user.id, "message", "create", reply.id, cs.message_dict(reply))
    await sync(user.id, "chat", "update", chat.id, cs.chat_dict(chat))
    return {"job_id": job_id, "user_message": cs.message_dict(answer_msg),
            "assistant_message": cs.message_dict(reply), "question": asked_data["meta"]["question"]}


class RegenerateBody(BaseModel):
    effort: str | None = Field(default=None, pattern="^(low|medium|high|max)$")
    # Edit & resend: the new text of the user's last message (only for a user message).
    content: str | None = Field(default=None, max_length=LIMITS["message_chars"])
    # How many messages below the clicked one the user saw (and confirmed in the dialog). When the chat holds a
    # different number now (another device sent or removed one meanwhile), nothing is changed: 409.
    expected_below: int | None = Field(default=None, ge=0)
    # "Search the web" for the new reply (what the composer shows now); None keeps how the question was sent.
    web: StrictBool | None = None


def _approval_ids(metas: list[Any]) -> list[int]:
    """The approvals asked for by cards inside these messages' meta (skill suggestions are not approvals)."""
    ids: list[int] = []
    for meta in metas:
        cards = meta.get("cards") if isinstance(meta, dict) else None
        for card in cards if isinstance(cards, list) else []:
            if isinstance(card, dict) and card.get("type", "approval") == "approval" \
                    and str(card.get("approval_id") or "").isdigit():
                ids.append(int(card["approval_id"]))
    return list(dict.fromkeys(ids))


@router.post("/api/chats/{chat_id}/messages/{message_id}/regenerate")
async def api_regenerate(chat_id: int, message_id: int, request: Request, user: CurrentUser, db: DbSession,
                         body: RegenerateBody | None = None) -> dict[str, Any]:
    """Write a new reply: Retry on any reply, Edit & resend on the user's last message.

    * an assistant message: it and every message below it are deleted, and the question it answered gets a fresh
      reply;
    * the user's LAST message (``content`` replaces its text): every message below it is deleted and it is
      answered again.

    One server-side step: the checks first (AI queue full -> 429 with the queue-full message, nothing deleted),
    then the delete and the new pending reply in one transaction, then every queued / running job of the chat is
    stopped (``queue.cancel``) and the turn is queued with a fresh idempotency key. Every device is told
    (``message`` delete / update / create). Deleting needs confirmation: the page asks in a dialog when more than
    the reply itself goes, and sends what the user saw as ``expected_below``. Pending approvals of the deleted
    replies are declined (nothing they ask for runs any more)."""
    body = body or RegenerateBody()
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    target = await db.get(Message, message_id)
    if target is None or target.chat_id != chat_id:
        raise HTTPException(404, "message not found")
    text = (body.content or "").strip()
    if body.content is not None and not text:
        raise HTTPException(400, "Empty message")
    if target.role == "assistant":
        if body.content is not None:
            raise HTTPException(422, "Only your own message can be edited - a reply is written again instead.")
        question = await cs.question_of(db, target)
        if question is None:
            raise HTTPException(409, "This reply has no question above it to answer again.")
        first_gone = target.id  # the reply itself and everything below it
    elif target.role == "user":
        later = (await db.execute(select(Message.id).where(Message.chat_id == chat_id, Message.role == "user",
                                                           Message.id > target.id).limit(1))).scalar()
        if later is not None:
            raise HTTPException(409, "Only your last message can be edited and sent again.")
        question, first_gone = target, target.id + 1  # everything below it
    else:
        raise HTTPException(409, "Only a reply or your last message can be sent again.")
    gone = (await db.execute(select(Message.id, Message.meta).where(Message.chat_id == chat_id,
                                                                    Message.id >= first_gone)
                             .order_by(Message.id))).all()
    removed = [int(row[0]) for row in gone]
    below = len([i for i in removed if i > target.id])
    if below and body.expected_below is None:  # deletes need the user's confirmation, also for API callers
        raise HTTPException(409, f"This removes the {below} message(s) below it - confirm that first "
                                 "(send expected_below with the number you confirmed).")
    if body.expected_below is not None and body.expected_below != below:
        raise HTTPException(409, "The chat changed on another device - nothing was removed. Check the new "
                                 "messages, then try again.")
    effort = body.effort or str((target.meta or {}).get("effort") or chat.effort or "medium")
    effort = effort if effort in EFFORTS else "medium"
    key = request.headers.get("x-idempotency-key") or uuid.uuid4().hex
    await spam_guard(user.id, f"{chat_id}:again:{message_id}:{key}")  # rate limits; a repeat is never a duplicate
    stats = await queue_stats()
    if not stats["accepting"]:
        raise QueueFull(stats)
    await _check_job_rate(user.id)

    # The writes, in one transaction. The new reply is written first: its id is above every removed one (SQLite
    # reuses the highest id of a deleted row) and the first statement takes the write lock.
    await file_ops.end_read_transaction(db)
    question_meta = {**(question.meta or {}), "origin": message_origin(request)}
    if body.content is not None and text != question.content:
        question.content = text
        question_meta["edited_at"] = datetime.now(UTC).isoformat()
        question_meta.pop(PROCESSED_KEY, None)  # the new text is read for profile signals again
    if body.web is not None:
        question_meta.pop("web", None)
        if body.web:
            question_meta["web"] = True
    question.meta = question_meta
    chat.message_count = max(0, chat.message_count - len(removed))  # room for the new reply in a full chat
    reply = await cs.add_message(db, chat, "assistant", "", status="pending",
                                 meta={"effort": effort, "reply_to": question.id})
    now_gone = (await db.execute(select(Message.id).where(Message.chat_id == chat_id, Message.id >= first_gone,
                                                          Message.id != reply.id).order_by(Message.id))).scalars()
    if list(now_gone) != removed:
        await db.rollback()
        raise HTTPException(409, "The chat changed on another device - nothing was removed. Check the new "
                                 "messages, then try again.")
    if removed:
        res = await db.execute(delete(Message).where(Message.chat_id == chat_id, Message.id.in_(removed)))
        if (res.rowcount or 0) != len(removed):  # removed meanwhile (another device regenerated the same reply)
            await db.rollback()
            raise HTTPException(409, "This reply was already replaced - nothing more was removed.")
    if chat.summary_upto_id and chat.summary_upto_id >= first_gone:
        chat.summary, chat.summary_upto_id = None, None  # it summarised removed messages: rebuilt later
    chat.effort = effort
    chat.message_count = await cs.count_messages(db, chat_id)
    await db.commit()
    for gone_id in removed:
        await sync(user.id, "message", "delete", gone_id, {"chat_id": chat_id})

    running = (await db.execute(select(Job.id).where(Job.chat_id == chat_id,
                                                     Job.status.in_(("queued", "running"))))).scalars().all()
    asked = _approval_ids([row[1] for row in gone])
    if asked:
        asked = list((await db.execute(select(Approval.id).where(Approval.id.in_(asked),
                                                                 Approval.status == "pending"))).scalars())
    await file_ops.end_read_transaction(db)  # SQLite: never upgrade a read snapshot the jobs below move past
    stopped = 0
    for old_job in running:  # best effort: the new reply must get its job whatever happens here
        try:
            stopped += int(await cancel(old_job))
        except Exception:  # it only answers into deleted messages now; the sweeper / its end settle it
            logger.warning("could not stop job %s of chat %s", old_job, chat_id, exc_info=True)
    try:
        job_id = await enqueue("chat.turn", {"chat_id": chat.id, "user_message_id": question.id,
                                             "assistant_message_id": reply.id, "effort": effort},
                               title=f"Reply in “{chat.title[:40]}”", chat_id=chat.id, user_id=user.id,
                               idempotency_key=f"regenerate-{reply.id}-{uuid.uuid4().hex}", enforce_limit=False)
    except Exception as exc:  # the old replies are gone already: the new one says so and offers Retry
        reply.status = "error"
        reply.meta = {**(reply.meta or {}), "error": "The new reply could not be started - try again."}
        await db.commit()
        await sync(user.id, "message", "create", reply.id, cs.message_dict(reply))
        raise HTTPException(503, "The new reply could not be started - press Retry.") from exc
    reply.job_id = job_id
    await db.commit()
    asked_data, reply_data, chat_data = cs.message_dict(question), cs.message_dict(reply), cs.chat_dict(chat)
    await _decline_approvals(asked, user.id)
    await sync(user.id, "message", "update", question.id, asked_data)
    await sync(user.id, "message", "create", reply.id, reply_data)
    await sync(user.id, "chat", "update", chat.id, chat_data)
    return {"job_id": job_id, "user_message": asked_data, "assistant_message": reply_data, "removed_ids": removed,
            "jobs_cancelled": stopped}


async def _decline_approvals(approval_ids: list[int], user_id: int) -> None:
    """What the removed replies asked for never runs now: their pending approvals are declined (best effort - the
    new reply is on its way already, so a problem here is logged, never an error)."""
    for approval_id in approval_ids:
        try:
            async with get_sessionmaker()() as db:
                data = approvals_svc.serialize(await approvals_svc.decide(db, approval_id, False, by="regenerate",
                                                                          user_id=user_id))
        except Exception:
            logger.warning("could not decline approval %s of a removed reply", approval_id, exc_info=True)
            continue
        await sync(user_id, "approval", "update", approval_id, data)


@router.post("/api/chats/{chat_id}/stop")
async def api_stop(chat_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    rows = (await db.execute(select(Message).where(Message.chat_id == chat_id, Message.status.in_(
        ("pending", "streaming"))))).scalars().all()
    stopped = 0
    for m in rows:
        if m.job_id and await cancel(m.job_id):
            stopped += 1
    return {"stopped": stopped}


def _form_int(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@router.post("/api/chats/attach-folder")
async def api_attach_folder(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """A folder attached in the chat composer, uploaded as ONE unit: multipart ``files`` (their relative paths as
    file names), the client's ``batch`` id (the same for every request of one folder: a big folder is sent in
    several requests), optional ``chat_id`` / ``project_id``. Every file is type-checked and virus-scanned before
    anything is written; the folder keeps its whole tree (file_ops.handle_upload ``keep_tree``).
    -> ``{"files": [...], "rejected": [...], "batch", "folders": [{"name", "path", "files", "bytes"}]}``"""
    if INTEGRITY.get("blocked"):
        raise HTTPException(423, "Workspace files need your attention first (open /integrity).")
    async with request.form(max_files=LIMITS["folder_upload_files"], max_fields=20) as form:
        uploads = [v for v in form.getlist("files") if isinstance(v, StarletteUploadFile)]
        if not uploads:
            raise HTTPException(400, "No files were sent (multipart field 'files').")
        batch = str(form.get("batch") or "")[:40]
        if not file_ops.BATCH_RE.fullmatch(batch):
            raise HTTPException(422, "batch: 6-40 letters, digits, '-' or '_' (the same for every part of a folder).")
        try:
            return await file_ops.handle_upload(db, uploads, chat_id=_form_int(form.get("chat_id")),
                                                project_id=_form_int(form.get("project_id")), user_id=user.id,
                                                batch=batch, keep_tree=True)
        except file_ops.FileOpError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except ws.PathRejected as exc:
            raise HTTPException(400, f"Invalid path: {exc}") from exc


# ------------------------------------------------------------------------- projects API
class ProjectBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    color: str = Field(default="#7c5cff", pattern="^#[0-9a-fA-F]{6}$")
    icon: str = Field(default="folder", max_length=32)


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    archived: bool | None = None


class ProjectDelete(BaseModel):
    delete_files: bool = False
    password: str = Field(default="", max_length=1024)


@router.get("/api/projects")
async def api_projects(user: CurrentUser, db: DbSession, archived: bool = False, offset: int = 0,
                       limit: int = 50) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=50)
    rows = (await db.execute(select(Project).where(Project.archived == archived)
                             .order_by(Project.sort_order, Project.id).offset(off).limit(lim + 1))).scalars().all()
    counts = dict((await db.execute(select(Chat.project_id, func.count()).where(Chat.project_id.is_not(None))
                                    .group_by(Chat.project_id))).all())
    return page([cs.project_dict(p, counts.get(p.id, 0)) for p in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/projects")
async def api_create_project(body: ProjectBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await enforce_count(db, Project, "projects_total", what="projects")
    base = cs.slugify(body.name)
    slug = base
    n = 2
    while (await db.execute(select(Project.id).where(Project.slug == slug))).scalar():
        slug = f"{base}-{n}"
        n += 1
    project = Project(name=body.name.strip(), slug=slug, description=body.description, color=body.color, icon=body.icon)
    db.add(project)
    await db.commit()
    try:
        from app.services.workspace import project_dir

        project_dir(slug).mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001,S110 - failsafe: never break the caller
        pass
    data = cs.project_dict(project)
    await sync(user.id, "project", "create", project.id, data)
    return data


@router.patch("/api/projects/{project_id}")
async def api_patch_project(project_id: int, body: ProjectPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    for field in ("name", "description", "color", "archived"):
        value = getattr(body, field)
        if value is not None:
            setattr(project, field, value)
    await db.commit()
    data = cs.project_dict(project)
    await sync(user.id, "project", "update", project.id, data)
    return data


@router.post("/api/projects/{project_id}/delete")
async def api_delete_project(project_id: int, body: ProjectDelete, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Deletes the project and ALL its chats. Files are deleted only when delete_files=True (password required);
    otherwise the project folder is kept under removed-projects/."""
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    from app.services.admin_auth import password_ok

    if body.delete_files and not await password_ok(db, user.id, body.password):
        raise HTTPException(403, "Wrong password - nothing was deleted.")
    slug = project.slug
    from app.services.code.agent import end_tasks_of

    await db.commit()  # it writes with sessions of its own: no open read of this one may be in the way
    await end_tasks_of(project_id, user_id=user.id)
    project = await db.get(Project, project_id, populate_existing=True)
    if project is None:
        raise HTTPException(404, "project not found")
    chats = await cs.delete_project(db, project)
    await db.commit()
    files_result: dict[str, Any] = {}
    try:
        from app.services.workspace import remove_project_files

        files_result = await remove_project_files(slug, delete=body.delete_files)
    except Exception as exc:  # the files module reports its own problems  # noqa: BLE001 - failsafe: never break the caller
        files_result = {"error": str(exc)}
    await sync(user.id, "project", "delete", project_id)
    await sync(user.id, "chat", "bulk")
    return {"ok": True, "chats_deleted": chats, "files": files_result}


@router.post("/api/projects/reorder")
async def api_reorder_projects(body: Reorder, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    for position, pid in enumerate(body.ids):
        project = await db.get(Project, pid)
        if project:
            project.sort_order = position
    await db.commit()
    await sync(user.id, "project", "reorder", None, {"ids": body.ids})
    return {"ok": True}


_ = create_approval
