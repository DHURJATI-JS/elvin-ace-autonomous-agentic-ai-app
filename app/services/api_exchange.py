"""What external apps do through the API (``/api/ext/v1``, app/routers/ext_api.py): chats, messages, files.

* **Messages** are ordinary messages of the key's chat, so the app shows them live and the admin can answer there. The
  reply is written by the normal chat turn, inside the key's scope (app/services/api_scope.py). Each message an app
  sends has a *turn* (``api_turns``), settled when its reply ends; the app waits for it or asks again later. When no
  AI model answers, the message is removed and nothing answers it later: the app gets ``503 ai_unavailable``.
* **Files** always travel as a list. The sender gives each file's SHA-256; a file is stored only when every file of
  the request has the right checksum, a permitted type whose content matches it, and passed the virus scan. One bad
  file stops the request: nothing of it is stored. Downloads are checked against the stored checksum and carry it.

Every refusal is an :class:`ApiProblem`: an HTTP status, a stable code, a message and details."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.api_models import ApiChat, ApiKeyPolicy, ApiMemory, ApiTurn
from app.models.chat import Chat, Message
from app.models.files import WorkspaceFile
from app.models.jobs import Job
from app.models.system import ApiKey
from app.models.user import User
from app.services import api_scope, file_ops
from app.services import chat_service as cs
from app.services import workspace as ws
from app.services.api_policy import PAYLOAD_TYPES, iso, payload_type
from app.services.queue import enqueue, queue_stats, register_finalizer
from app.services.realtime import sync

logger = logging.getLogger(__name__)

BASE = "/api/ext/v1"
EFFORTS = ("low", "medium", "high")
POLL_S = 0.25
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_FILE_URL = re.compile(r"/files(?:\?open=|/)(\d+)")


class ApiProblem(Exception):
    """A refusal or failure the external app gets as ``{"error": {"code", "message", "details"}}``."""

    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details, self.headers = details or {}, headers or {}

    def body(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


async def admin_id(db: AsyncSession) -> int | None:
    """The single account of the app: live updates go to its devices."""
    return (await db.execute(select(User.id).order_by(User.id).limit(1))).scalar_one_or_none()


# =============================================================================================== chats
async def chat_for(db: AsyncSession, key: ApiKey, policy: ApiKeyPolicy, ref: str | None) -> Chat:
    """The chat a request is about. A bound key always means its one chat, whatever ``ref`` says. A chat that is not
    this key's does not exist for it."""
    if policy.bound:
        chat = await db.get(Chat, policy.bound_chat_id) if policy.bound_chat_id else None
        if chat is None:
            raise ApiProblem(409, "chat_missing", "The chat this key is bound to no longer exists. The owner of the "
                                                  "app can choose another one.")
        return chat
    if ref is None:  # POST /messages without a chat: the chat made together with the key
        mark = (await db.execute(select(ApiChat).where(ApiChat.key_id == key.id)
                                 .order_by(ApiChat.main.desc(), ApiChat.chat_id).limit(1))).scalar_one_or_none()
    else:
        mark = await db.get(ApiChat, int(ref)) if ref.isascii() and ref.isdigit() and len(ref) < 12 else None
    chat = await db.get(Chat, mark.chat_id) if mark is not None and mark.key_id == key.id else None
    if chat is None:
        raise ApiProblem(404, "not_found", "There is no such chat for this key.", {"chat_id": ref})
    return chat


def chat_json(chat: Chat, policy: ApiKeyPolicy, mark: ApiChat | None = None) -> dict[str, Any]:
    return {"id": chat.id, "title": chat.title, "messages": chat.message_count,
            "created_at": iso(chat.created_at), "last_message_at": iso(chat.last_message_at),
            "bound": bool(policy.bound and policy.bound_chat_id == chat.id),
            "main": bool(mark.main) if mark is not None else False}


async def list_chats(db: AsyncSession, key: ApiKey, policy: ApiKeyPolicy, *, offset: int,
                     limit: int) -> tuple[list[dict[str, Any]], bool]:
    stmt = select(Chat, ApiChat).join(ApiChat, ApiChat.chat_id == Chat.id).where(ApiChat.key_id == key.id)
    if policy.bound:
        stmt = stmt.where(Chat.id == (policy.bound_chat_id or 0))
    rows = (await db.execute(stmt.order_by(Chat.id.desc()).offset(offset).limit(limit + 1))).all()
    return [chat_json(chat, policy, mark) for chat, mark in rows[:limit]], len(rows) > limit


# =============================================================================================== files
def _refused(status: int, code: str, message: str, name: str, **details: Any) -> ApiProblem:
    return ApiProblem(status, code, message, {"file": name, **details})


def file_json(row: WorkspaceFile, *, downloadable: bool = True) -> dict[str, Any]:
    out = {"id": row.id, "name": row.name, "type": payload_type(row.name), "mime": row.mime, "size": row.size,
           "sha256": row.sha256, "created_at": iso(row.created_at)}
    if downloadable:
        out["url"] = f"{BASE}/files/{row.id}"
    else:
        out["withheld"] = "this key may not receive this type of file"
    return out


async def _check_upload(upload: Any, checksum: str, policy: ApiKeyPolicy) -> file_ops.WritePlan:
    parts = ws.split_upload_path(str(getattr(upload, "filename", "") or ""))
    if not parts:
        raise ApiProblem(422, "invalid_name", "Every file needs a name with its extension, like report.pdf.")
    name = parts[-1]  # only the file name: folders in it are dropped
    kind = payload_type(name)
    if kind not in (policy.send_types or []):
        raise _refused(403, "type_not_permitted", f"This key may not send {PAYLOAD_TYPES[kind].lower()}.", name,
                       type=kind, permitted=list(policy.send_types or []))
    if not _SHA256.fullmatch(checksum or ""):
        raise _refused(422, "checksum_missing", "Send the SHA-256 of every file (64 hex digits), one sha256 field per "
                                                "file, in the same order as the files.", name)
    limit = file_ops.max_file_bytes()
    size, sha, head = await asyncio.to_thread(file_ops._measure, upload.file)  # noqa: SLF001 - the files service
    if size > limit:
        raise _refused(413, "too_large", f"A file may have at most {limit // (1024 * 1024)} MB.", name, size=size,
                       max_bytes=limit)
    if not hmac.compare_digest(sha, checksum.lower()):
        raise _refused(422, "checksum_mismatch", "The file does not match its checksum: it was damaged on the way or "
                                                 "the checksum is of another file. Nothing was stored.", name,
                       expected=checksum.lower(), received=sha)
    reason = await asyncio.to_thread(file_ops.inspect_content, name, head, size, upload.file)
    if reason:
        raise _refused(415, "unsupported_type", reason, name)
    return file_ops.WritePlan(src=upload.file, name=name, size=size, sha256=sha, checked=True, origin="upload")


async def _scan(plan: file_ops.WritePlan, key: ApiKey, user_id: int | None) -> None:
    """ClamAV, always, and fail closed: a file that could not be scanned is refused (also with CLAMAV_FAIL_OPEN)."""
    try:
        clean = get_settings().CLAMAV_ENABLED and await file_ops.scan_source(src=plan.src) == "clean"
    except file_ops.Infected as exc:
        async with get_sessionmaker()() as db:
            await file_ops.record_infected(db, name=plan.name, size=plan.size, sha=plan.sha256,
                                           signature=exc.signature, source="api", meta={"api_key_id": key.id},
                                           user_id=user_id)
        raise _refused(422, "infected", "The virus scanner found malware in this file. Nothing was stored.",
                       plan.name, signature=exc.signature) from exc
    except file_ops.ScanUnavailable as exc:
        raise _refused(503, "scanner_unavailable", "The virus scanner is not available, so no files are accepted right "
                                                   "now. Try again later.", plan.name) from exc
    except file_ops.FileOpError as exc:
        status = exc.status if exc.status in (413, 415) else 415
        raise _refused(status, "unsupported_type", str(exc), plan.name) from exc
    if not clean:
        raise _refused(503, "scanner_unavailable", "Files are accepted only while the virus scanner is on.", plan.name)
    plan.scan_status = "clean"


async def _check_room(db: AsyncSession, key: ApiKey, plans: list[file_ops.WritePlan]) -> None:
    """The workspace's file limit, and the storage one key may use (its files live in <category>/api-<key id>/)."""
    count, used = (await db.execute(select(func.count(), func.sum(WorkspaceFile.size)).where(
        WorkspaceFile.deleted.is_(False), WorkspaceFile.path.contains(f"/api-{key.id}/", autoescape=True)))).one()
    total = int((await db.execute(select(func.count()).select_from(WorkspaceFile)
                                  .where(WorkspaceFile.deleted.is_(False)))).scalar_one())
    most = LIMITS["api_storage_mb_per_key"] * 1024 * 1024
    if int(used or 0) + sum(p.size for p in plans) > most or total + len(plans) > LIMITS["workspace_files"]:
        raise ApiProblem(409, "storage_full", "There is no room for more files of this key. The owner of the app can "
                                              "delete some on the Files page.",
                         {"files": int(count or 0), "used_bytes": int(used or 0), "max_bytes": most})


async def store_files(key: ApiKey, policy: ApiKeyPolicy, uploads: list[Any], checksums: list[str],
                      *, chat_id: int | None) -> list[WorkspaceFile]:
    """All files of a request, or none: checked (name, type, size, checksum, content), then scanned, then stored."""
    if len(uploads) > LIMITS["api_files_per_request"]:
        raise ApiProblem(422, "too_many_files", f"At most {LIMITS['api_files_per_request']} files per request.",
                         {"max": LIMITS["api_files_per_request"], "sent": len(uploads)})
    if len(checksums) != len(uploads):
        raise ApiProblem(422, "checksum_missing", "Send one sha256 field per file, in the same order as the files.",
                         {"files": len(uploads), "checksums": len(checksums)})
    try:
        file_ops.ensure_unblocked()
    except file_ops.FileOpError as exc:
        raise ApiProblem(503, "unavailable", "Files are not accepted until the owner has checked the app's files.") \
            from exc
    plans = [await _check_upload(u, s, policy) for u, s in zip(uploads, checksums, strict=True)]
    async with get_sessionmaker()() as db:
        user_id = await admin_id(db)
        await _check_room(db, key, plans)
    for plan in plans:
        await _scan(plan, key, user_id)
    taken: set[str] = set()
    for plan in plans:
        folder = f"{ws.category_folder(ws.category_for(plan.name))}/api-{key.id}"
        name, n = plan.name, 2
        while f"{folder}/{name}".lower() in taken:  # two files of the same name in one request
            stem, ext = file_ops.split_name(plan.name)
            name, n = f"{stem} ({n}){'.' + ext if ext else ''}", n + 1
        taken.add(f"{folder}/{name}".lower())
        plan.rel = f"{folder}/{name}"
        plan.meta = {"api_key_id": key.id, "chat_id": chat_id, "rel_path": plan.name}
    async with get_sessionmaker()() as db:
        try:
            rows = await file_ops.commit_writes(db, plans, done=True, author="user", scan=False, user_id=user_id,
                                                note=f"Received through the API key “{key.name}”"[:300])
        except file_ops.FileOpError as exc:
            raise ApiProblem(exc.status if exc.status in (409, 413) else 409, "not_stored", str(exc)) from exc
        except ws.PathRejected as exc:
            raise ApiProblem(422, "invalid_name", f"This file name cannot be used: {exc}") from exc
    await file_ops.queue_index([r.id for r in rows], user_id=user_id)
    await sync(user_id, "file", "bulk", None, {"created": [r.id for r in rows]})
    return rows


async def _artifact_files(db: AsyncSession, meta: dict[str, Any]) -> list[int]:
    """The workspace files a reply made or shows (``meta.artifacts``)."""
    from app.models.media import MediaItem

    ids: list[int] = []
    for item in meta.get("artifacts") or []:
        if not isinstance(item, dict) or item.get("type") == "link":
            continue
        if isinstance(item.get("file_id"), int):
            ids.append(item["file_id"])
        elif isinstance(item.get("media_id"), int):
            media = await db.get(MediaItem, item["media_id"])
            if media is not None and media.file_id:
                ids.append(int(media.file_id))
        elif (m := _FILE_URL.search(str(item.get("url") or ""))) is not None:
            ids.append(int(m.group(1)))
    return list(dict.fromkeys(ids))


async def _message_files(db: AsyncSession, msg: Message) -> list[int]:
    meta = msg.meta or {}
    if msg.role == "assistant":
        return await _artifact_files(db, meta)
    ids = [*(meta.get("attachments") or []), *(meta.get("image_file_ids") or [])]
    for unit in meta.get("folders") or []:
        ids += (unit.get("file_ids") or []) if isinstance(unit, dict) else []
    return list(dict.fromkeys(int(i) for i in ids if str(i).isdigit()))


async def file_for(db: AsyncSession, key: ApiKey, policy: ApiKeyPolicy, file_id: int) -> WorkspaceFile:
    """A file this key may download: one it sent, or one in a message of its chats. Any other file does not exist for
    it - files the AI may only read in the chat included."""
    missing = ApiProblem(404, "not_found", "There is no such file for this key.", {"file_id": file_id})
    row = await db.get(WorkspaceFile, file_id)
    if row is None or row.deleted or row.scan_status == "quarantined":
        raise missing
    if (row.meta or {}).get("api_key_id") != key.id:
        chats = [policy.bound_chat_id] if policy.bound else list((await db.execute(
            select(ApiChat.chat_id).where(ApiChat.key_id == key.id))).scalars())
        offset, found = 0, False
        while not found:
            batch = (await db.execute(select(Message).where(Message.chat_id.in_([c for c in chats if c]))
                                      .order_by(Message.id.desc()).offset(offset).limit(200))).scalars().all()
            for msg in batch:
                if file_id in await _message_files(db, msg):
                    found = True
                    break
            offset += len(batch)
            if len(batch) < 200:
                break
        if not found:
            raise missing
    kind = payload_type(row.name)
    if kind not in (policy.receive_types or []):
        raise _refused(403, "type_not_permitted", f"This key may not receive {PAYLOAD_TYPES[kind].lower()}.", row.name,
                       type=kind, permitted=list(policy.receive_types or []))
    return row


async def open_file(row: WorkspaceFile) -> Any:
    """The path of a file that is about to be sent: still the stored bytes (checksum), and scanned."""
    path = ws.resolve(row.path)
    try:
        size, sha, _ = await asyncio.to_thread(file_ops._measure_path, path)  # noqa: SLF001 - the files service
    except OSError as exc:
        raise ApiProblem(404, "not_found", "The file is missing on the server.", {"file_id": row.id}) from exc
    if sha != row.sha256 or size != row.size:
        raise ApiProblem(500, "integrity_error", "The stored file does not match its checksum, so it was not sent.",
                         {"file_id": row.id})
    if row.scan_status != "clean":
        try:
            clean = get_settings().CLAMAV_ENABLED and await file_ops.scan_source(path=path) == "clean"
        except file_ops.Infected as exc:
            raise _refused(422, "infected", "The virus scanner found malware in this file, so it was not sent.",
                           row.name, signature=exc.signature) from exc
        except file_ops.FileOpError:
            clean = False
        if not clean:
            raise _refused(503, "scanner_unavailable", "The file was never virus-scanned and the scanner is not "
                                                       "available now. Try again later.", row.name)
        async with get_sessionmaker()() as db:
            fresh = await db.get(WorkspaceFile, row.id)
            if fresh is not None and fresh.sha256 == sha:
                fresh.scan_status = "clean"
                await db.commit()
    return path


# =============================================================================================== messages
async def messages_json(db: AsyncSession, msgs: list[Message], policy: ApiKeyPolicy) -> list[dict[str, Any]]:
    """Messages as the external app sees them: author, text, files, refused tools. Nothing of the app's internals
    (plans, steps, tool results, device names) is in here."""
    ids = {m.id: await _message_files(db, m) for m in msgs}
    wanted = {i for group in ids.values() for i in group}
    files = {r.id: r for r in (await db.execute(select(WorkspaceFile).where(
        WorkspaceFile.id.in_(wanted), WorkspaceFile.deleted.is_(False)))).scalars()} if wanted else {}
    turns = {t.reply_id: t for t in (await db.execute(select(ApiTurn).where(
        ApiTurn.reply_id.in_([m.id for m in msgs])))).scalars()} if msgs else {}
    receive = set(policy.receive_types or [])
    live = {d["id"]: d["meta"].get("cards") or [] for d in await cs.with_live_cards(db, [  # approvals as they are now
        {"id": m.id, "meta": {"cards": (m.meta or {}).get("cards")}} for m in msgs])}
    out = []
    for m in msgs:
        meta = m.meta or {}
        author = "assistant" if m.role == "assistant" else ("client" if meta.get("via") == "api" else "admin")
        item: dict[str, Any] = {
            "id": m.id, "chat_id": m.chat_id, "author": author, "status": m.status,
            "text": m.content if "text" in receive else None, "created_at": iso(m.created_at),
            "files": [file_json(files[i], downloadable=payload_type(files[i].name) in receive)
                      for i in ids[m.id] if i in files]}
        if "text" not in receive:
            item["withheld"] = "this key may not receive text"
        if m.role == "assistant":
            item["reply_to"] = meta.get("reply_to")
            turn = turns.get(m.id)
            if turn is not None and turn.refused:
                item["errors"] = turn.refused
            cards = [c for c in live[m.id] if isinstance(c, dict)]
            if any(c.get("type", "approval") == "approval" and c.get("status") == "pending" for c in cards):
                item["awaiting_approval"] = True  # the owner decides in the app; the outcome is a later message
            if m.status in ("error", "stopped") and meta.get("error"):
                item["error"] = str(meta["error"])[:300]
        out.append(item)
    return out


async def new_messages(key: ApiKey, policy: ApiKeyPolicy, ref: str | None, *, since_id: int, limit: int,
                       wait: float) -> dict[str, Any]:
    """Messages after ``since_id``, oldest first. A reply still being written - and everything after it - comes once it
    is finished, so no message is ever delivered half. ``wait``: hold the request until something is there."""
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        async with get_sessionmaker()() as db:
            chat = await chat_for(db, key, policy, ref)
            rows = list((await db.execute(select(Message).where(
                Message.chat_id == chat.id, Message.id > since_id, Message.role.in_(("user", "assistant")))
                .order_by(Message.id).limit(limit + 1))).scalars())
            done: list[Message] = []
            for m in rows[:limit]:
                if m.status in cs.OPEN_STATES:
                    break
                done.append(m)
            pending = len(done) < len(rows[:limit])
            if done or asyncio.get_running_loop().time() >= deadline:
                items = await messages_json(db, done, policy)
                return {"chat_id": chat.id, "messages": items, "last_id": items[-1]["id"] if items else since_id,
                        "pending": pending, "has_more": len(rows) > limit and not pending}
        await asyncio.sleep(POLL_S * 2)


def _files_text(files: list[WorkspaceFile]) -> str:
    return "(sent files: " + ", ".join(f.name for f in files) + ")"


async def _own_uploads(db: AsyncSession, key: ApiKey, policy: ApiKeyPolicy, ids: list[int]) -> list[WorkspaceFile]:
    """Files this key uploaded before (POST /files), to attach to a message."""
    rows = []
    for file_id in dict.fromkeys(ids):
        row = await db.get(WorkspaceFile, file_id)
        if row is None or row.deleted or row.scan_status != "clean" or (row.meta or {}).get("api_key_id") != key.id:
            raise ApiProblem(404, "not_found", "There is no such file for this key: upload it first.",
                             {"file_id": file_id})
        if payload_type(row.name) not in (policy.send_types or []):
            raise _refused(403, "type_not_permitted", "This key may not send this type of file.", row.name)
        rows.append(row)
    return rows


async def turn_by_idempotency(key: ApiKey, idempotency_key: str | None) -> ApiTurn | None:
    if not idempotency_key:
        return None
    async with get_sessionmaker()() as db:
        return (await db.execute(select(ApiTurn).where(
            ApiTurn.key_id == key.id, ApiTurn.idempotency_key == idempotency_key))).scalar_one_or_none()


async def send(key: ApiKey, policy: ApiKeyPolicy, ref: str | None, *, text: str, file_ids: list[int],
               uploads: list[Any], checksums: list[str], effort: str, ip: str,
               idempotency_key: str | None) -> int:
    """Put a message into the key's chat and start its reply. Returns the turn id."""
    text = text.strip()
    if text and "text" not in (policy.send_types or []):
        raise ApiProblem(403, "type_not_permitted", "This key may not send text, only files.",
                         {"type": "text", "permitted": list(policy.send_types or [])})
    if not text and not uploads and not file_ids:
        raise ApiProblem(422, "validation_error", "Send a text, files, or both.")
    if len(text) > LIMITS["message_chars"]:
        raise ApiProblem(422, "validation_error", f"A message may have at most {LIMITS['message_chars']} characters.",
                         {"max": LIMITS["message_chars"], "sent": len(text)})
    if len(uploads) + len(file_ids) > LIMITS["attachments_per_message"]:
        raise ApiProblem(422, "too_many_files", f"At most {LIMITS['attachments_per_message']} files per message.")
    async with get_sessionmaker()() as db:
        chat = await chat_for(db, key, policy, ref)
        chat_id, count = chat.id, chat.message_count
        old = await _own_uploads(db, key, policy, file_ids)
    if count + 2 > LIMITS["messages_per_chat"]:
        raise ApiProblem(409, "chat_full", "This chat is full. Start another chat.",
                         {"max_messages": LIMITS["messages_per_chat"]})
    if not (await queue_stats())["accepting"]:
        raise ApiProblem(503, "busy", "The AI is busy with other work. Try again in a few seconds.",
                         headers={"Retry-After": "5"})
    new = await store_files(key, policy, uploads, checksums, chat_id=chat_id) if uploads else []
    files = [*old, *new]
    pictures = [f.id for f in files if payload_type(f.name) == "images"]
    meta: dict[str, Any] = {"effort": effort, "via": "api", "api_key_id": key.id,
                            "origin": {"ip": ip, "client_id": None, "label": f"API · {key.name}"}}
    if files:
        meta["attachments"] = [f.id for f in files]
    if pictures:
        meta["image_file_ids"] = pictures
    async with get_sessionmaker()() as db:
        user_id = await admin_id(db)
        chat = await db.get(Chat, chat_id)
        if chat is None:
            raise ApiProblem(404, "not_found", "The chat was deleted.")
        await file_ops.end_read_transaction(db)
        msg = await cs.add_message(db, chat, "user", text or _files_text(files), meta=meta)
        reply = await cs.add_message(db, chat, "assistant", "", status="pending",
                                     meta={"effort": effort, "reply_to": msg.id})
        turn = ApiTurn(key_id=key.id, chat_id=chat_id, message_id=msg.id, reply_id=reply.id, status="pending",
                       refused=[], new_files=[f.id for f in new], idempotency_key=idempotency_key)
        db.add(turn)
        try:
            await db.commit()
        except IntegrityError as exc:  # the same Idempotency-Key at the same moment: the first one counts
            await db.rollback()
            first = await turn_by_idempotency(key, idempotency_key)
            if first is None:
                raise ApiProblem(409, "conflict", "The message could not be saved. Try again.") from exc
            return first.id
        title = chat.title
        data = [cs.message_dict(msg), cs.message_dict(reply), cs.chat_dict(chat)]
        turn_id, msg_id, reply_id = turn.id, msg.id, reply.id
    if files:
        async with get_sessionmaker()() as db:
            await file_ops.grant(db, chat_id, [f.id for f in files])
    try:
        job_id = await enqueue("chat.turn", {"chat_id": chat_id, "user_message_id": msg_id,
                                             "assistant_message_id": reply_id, "effort": effort},
                               title=f"Reply in “{title[:40]}” (API)", chat_id=chat_id, user_id=user_id,
                               enforce_limit=False)  # (the key has its own limits, and the queue was checked above)
    except Exception as exc:  # nothing will answer it: the message must not stay behind
        logger.exception("the reply of an external app's message could not be queued")
        await discard(turn_id, code="busy")
        raise ApiProblem(503, "busy", "The message could not be queued. Try again in a few seconds.",
                         headers={"Retry-After": "5"}) from exc
    async with get_sessionmaker()() as db:
        row, waiting = await db.get(ApiTurn, turn_id), await db.get(Message, reply_id)
        if row is not None:
            row.job_id = job_id
        if waiting is not None:
            waiting.job_id = job_id
            data[1]["job_id"] = job_id
        await db.commit()
    await sync(user_id, "message", "create", msg_id, data[0])
    await sync(user_id, "message", "create", reply_id, data[1])
    await sync(user_id, "chat", "update", chat_id, data[2])
    return turn_id


async def wait_for(turn_id: int, seconds: float) -> None:
    """Until the reply is settled, at most ``seconds``. No database connection is held between the looks."""
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        async with get_sessionmaker()() as db:
            status = (await db.execute(select(ApiTurn.status).where(ApiTurn.id == turn_id))).scalar_one_or_none()
        if status != "pending":
            return
        await asyncio.sleep(POLL_S)


async def answer(turn_id: int, policy: ApiKeyPolicy) -> tuple[int, dict[str, Any], dict[str, str]]:
    """What came of a message: ``(status, body, headers)`` - 200 with the reply, or 202 while it is being written.
    Raises the problem when there will be no reply."""
    async with get_sessionmaker()() as db:
        turn = await db.get(ApiTurn, turn_id)
        if turn is None:
            raise ApiProblem(404, "not_found", "There is no such message for this key.")
        if turn.status == "discarded":
            if turn.error_code == "busy":
                raise ApiProblem(503, "busy", "The message could not be queued. Send it again.",
                                 {"message_id": turn.message_id, "discarded": True}, {"Retry-After": "5"})
            raise ApiProblem(503, "ai_unavailable", "No AI model is reachable right now. The message was discarded: "
                                                    "nothing will answer it. Send it again later.",
                             {"message_id": turn.message_id, "discarded": True}, {"Retry-After": "30"})
        msg = await db.get(Message, turn.message_id)
        reply = await db.get(Message, turn.reply_id) if turn.reply_id else None
        if reply is None and msg is not None:  # written again in the app (Regenerate): the reply that is there now
            reply = (await db.execute(select(Message).where(
                Message.chat_id == turn.chat_id, Message.role == "assistant", Message.id > turn.message_id)
                .order_by(Message.id).limit(1))).scalar_one_or_none()
        if msg is None:
            raise ApiProblem(404, "not_found", "The message was deleted in the app.", {"message_id": turn.message_id})
        items = await messages_json(db, [msg], policy)
        body: dict[str, Any] = {"status": turn.status, "chat_id": turn.chat_id, "message_id": turn.message_id,
                                "message": items[0]}
        if turn.status == "pending" or (reply is not None and reply.status in cs.OPEN_STATES):
            url = f"{BASE}/messages/{turn.message_id}"
            return 202, {**body, "status": "pending", "reply": None, "poll": url}, {"Location": url, "Retry-After": "2"}
        if reply is None:
            raise ApiProblem(404, "not_found", "The reply was deleted in the app.", {"message_id": turn.message_id})
        body["reply"] = (await messages_json(db, [reply], policy))[0]
        if reply.status == "error":
            raise ApiProblem(502, "reply_failed", body["reply"].get("error") or "The AI could not finish the reply.",
                             {"message_id": turn.message_id, "reply": body["reply"]})
        return 200, {**body, "status": "stopped" if reply.status == "stopped" else "done"}, {}


async def turn_of_message(key: ApiKey, message_id: int) -> ApiTurn:
    async with get_sessionmaker()() as db:
        turn = (await db.execute(select(ApiTurn).where(ApiTurn.key_id == key.id, ApiTurn.message_id == message_id)
                                 .order_by(ApiTurn.id.desc()).limit(1))).scalar_one_or_none()
    if turn is None:
        raise ApiProblem(404, "not_found", "There is no such message for this key.", {"message_id": message_id})
    return turn


# =============================================================================================== how a turn ends
async def turn_of_job(payload: dict[str, Any]) -> api_scope.Turn | None:
    """The turn a chat.turn job answers; None when the message was written in the app (or is answered again there)."""
    async with get_sessionmaker()() as db:
        turn = (await db.execute(select(ApiTurn).where(
            ApiTurn.message_id == int(payload.get("user_message_id") or 0),
            ApiTurn.reply_id == int(payload.get("assistant_message_id") or 0),
            ApiTurn.status == "pending"))).scalar_one_or_none()
        return api_scope.Turn(turn.id, turn.message_id, turn.reply_id) if turn is not None else None


async def settle(turn_id: int, *, refused: list[dict[str, Any]] | None = None, status: str = "",
                 error: str = "") -> None:
    """The reply ended: its outcome is what the external app gets now."""
    async with get_sessionmaker()() as db:
        turn = await db.get(ApiTurn, turn_id)
        if turn is None or turn.status != "pending":
            return
        reply = await db.get(Message, turn.reply_id) if turn.reply_id else None
        found = {"done": "done", "stopped": "stopped", "error": "error"}.get(reply.status if reply else "", "error")
        turn.status = status or found
        turn.error_code = "reply_failed" if turn.status == "error" else None
        turn.error = error[:300] or None
        turn.refused = list(refused or [])
        turn.finished_at = datetime.now(UTC)
        await db.commit()


async def discard(turn_id: int, *, code: str = "ai_unavailable") -> None:
    """Remove a message nothing can answer, with everything that came with it: its reply, the files sent along with it
    (to the recycle bin) and what was remembered from it."""
    async with get_sessionmaker()() as db:
        turn = await db.get(ApiTurn, turn_id)
        if turn is None or turn.status == "discarded":
            return
        user_id = await admin_id(db)
        chat_id, gone = turn.chat_id, [i for i in (turn.message_id, turn.reply_id) if i]
        await db.execute(delete(Message).where(Message.chat_id == chat_id, Message.id.in_(gone)))
        await db.execute(delete(ApiMemory).where(ApiMemory.source_message_id == turn.message_id,
                                                 ApiMemory.key_id == turn.key_id))
        chat = await db.get(Chat, chat_id)
        if chat is not None:
            chat.message_count = int((await db.execute(select(func.count()).select_from(Message)
                                                       .where(Message.chat_id == chat_id))).scalar_one())
        turn.status, turn.error_code, turn.finished_at = "discarded", code, datetime.now(UTC)
        turn.idempotency_key = None  # sending it again later - also with the same key - is a new message
        files = list(turn.new_files or [])
        await db.commit()
        data = cs.chat_dict(chat) if chat is not None else None
    for file_id in files:
        try:
            async with get_sessionmaker()() as db:
                row = await db.get(WorkspaceFile, file_id)
                if row is not None and not row.deleted:
                    await file_ops.trash_file(db, row, user_id=user_id)
        except Exception:  # it stays in the workspace, marked as this key's
            logger.warning("could not remove file %s of a discarded API message", file_id, exc_info=True)
    for message_id in gone:
        await sync(user_id, "message", "delete", message_id, {"chat_id": chat_id})
    if data is not None:
        await sync(user_id, "chat", "update", chat_id, data)


async def _ended(job: Job, status: str, user_message: str) -> None:
    """The turn's job was stopped, failed for good or died with its worker (runs after the chat finalizer)."""
    turn = await turn_of_job(job.payload or {})
    if turn is None:
        return
    if status != "cancelled" and "no AI model is reachable" in user_message:  # queue.failure_reason
        await discard(turn.id)
        return
    await settle(turn.id, status="stopped" if status == "cancelled" else "error", error=user_message)


register_finalizer("chat.turn", _ended)


# =============================================================================================== messages of the admin
async def check_admin_message(db: AsyncSession, chat_id: int, *, file_ids: list[int], pictures: bool,
                              page: bool) -> None:
    """The admin writes in a key's chat: the key's rules hold for that message too. What the key may not receive
    cannot be attached (the external app gets every message of its chat), nor can a browser page without that area."""
    scope = await api_scope.scope_of(chat_id)
    if scope is None:
        return
    policy = await db.get(ApiKeyPolicy, scope.key_id)
    permitted = set(policy.receive_types or []) if policy is not None else set()
    if page and not scope.allows("browser"):
        raise HTTPException(403, f"This chat is limited by the API key “{scope.key_name}”: pages of your browser may "
                                 "not be shared with it.")
    rows = (await db.execute(select(WorkspaceFile.name).where(WorkspaceFile.id.in_(file_ids)))).scalars().all() \
        if file_ids else []
    kinds = {payload_type(name) for name in rows} | ({"images"} if pictures else set())
    if refused := sorted(kinds - permitted):
        raise HTTPException(403, f"This chat is limited by the API key “{scope.key_name}”: it may not receive "
                                 + ", ".join(PAYLOAD_TYPES[k].lower() for k in refused)
                                 + ". Change the key's policy to send them here.")
