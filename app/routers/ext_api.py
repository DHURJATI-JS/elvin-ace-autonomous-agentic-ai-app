"""The external API: other apps talk to Elvin Ace with an API key (``Authorization: Bearer elv_...``). docs/API.md.

Every request passes :class:`ExtRoute`, in this order: requests per minute of its IP address; the block after too many
wrong keys; the key (found by its hash, compared in constant time), its expiry and its allowed addresses; requests per
minute and per day of the key; the size of the request; requests in progress at once. Only then is a body read. Every
outcome - refusals included - has the same error format and is written to the API log (app/services/api_logs.py).

An API key opens nothing but these endpoints: the app's own pages and APIs only accept its login session, and here
every chat and file is looked up as "of this key"."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException  # the base class: FastAPI's and the form parser's

from app.core.config import get_settings
from app.core.guards import client_ip, norm_ip
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.decorators.csrf import csrf_exempt
from app.decorators.rate_limiting import rate_limit_exempt
from app.models.api_models import ApiChat, ApiKeyPolicy
from app.models.system import ApiKey
from app.services import api_exchange as ex
from app.services import api_keys, api_limits, api_logs, api_policy, chat_details
from app.services import chat_service as cs
from app.services.api_exchange import BASE, ApiProblem
from app.services.realtime import sync

logger = logging.getLogger(__name__)
MB = 1024 * 1024
_CODES = {400: "bad_request", 401: "invalid_key", 403: "not_permitted", 404: "not_found", 405: "method_not_allowed",
          409: "conflict", 411: "length_required", 413: "too_large", 415: "unsupported_type", 422: "validation_error",
          423: "chat_bound", 429: "rate_limited", 503: "unavailable"}


@dataclass
class Call:
    """One request of an external app, for its limits and its log line."""

    ip: str
    started: float = field(default_factory=time.monotonic)
    key: ApiKey | None = None
    policy: ApiKeyPolicy | None = None
    lease: str | None = None
    windows: list[api_limits.Window] = field(default_factory=list)
    chat_id: int | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""

    async def release(self) -> None:
        lease, self.lease = self.lease, None
        if lease and self.key is not None:
            await api_limits.release(self.key.id, lease)


def _limited(window: api_limits.Window, message: str) -> ApiProblem:
    return ApiProblem(429, "rate_limited", message, window.details(), {"Retry-After": str(window.retry_after)})


async def _admit(request: Request, call: Call) -> None:
    window = await api_limits.ip_window(call.ip)
    if window.exceeded:
        raise _limited(window, f"Too many requests from this address: at most {window.limit} per minute.")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    digest = api_keys.hash_key(token.strip()[:200])
    failed = await api_limits.failed_keys(call.ip)
    if failed.exceeded and not await api_limits.known_good(call.ip, digest):
        raise _limited(failed, "Too many wrong API keys from this address. Wait until the window ends.")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiProblem(401, "missing_key", "Send the API key: Authorization: Bearer <key>.",
                         headers={"WWW-Authenticate": "Bearer"})
    made = 0
    async with get_sessionmaker()() as db:
        key, reason = await api_keys.check_key(db, token.strip(), ip=call.ip)
        if key is not None:
            call.key = key
        if reason in ("invalid", "revoked"):
            await api_limits.count_failed_key(call.ip)
            raise ApiProblem(401, "invalid_key" if reason == "invalid" else "key_revoked",
                             "This API key is not valid." if reason == "invalid" else "This API key was revoked.",
                             headers={"WWW-Authenticate": "Bearer"})
        if reason == "expired":
            raise ApiProblem(401, "key_expired", "This API key has expired.", headers={"WWW-Authenticate": "Bearer"})
        if reason == "ip":
            raise ApiProblem(403, "ip_not_allowed", "This API key may not be used from this address.")
        if await db.get(ApiKeyPolicy, key.id) is None:  # a key from before policies: the least rights, and its chat
            call.policy = await api_policy.ensure(db, key)
            made = (await api_policy.chats_of(db, key.id))[0].chat_id
        else:
            call.policy = await db.get(ApiKeyPolicy, key.id)
        await db.commit()
        user_id = await ex.admin_id(db) if made else None
    await api_limits.mark_good(call.ip, digest)
    if made:
        await sync(user_id, "chat", "create", made)
    for take, name in ((api_limits.key_window, "per_minute"), (api_limits.day_window, "per_day")):
        window = await take(call.key.id, api_policy.limit_of(call.policy, name))
        call.windows.append(window)
        if window.exceeded:
            unit = "minute" if name == "per_minute" else "day (UTC)"
            raise _limited(window, f"This API key may send at most {window.limit} requests per {unit}.")
    if request.method not in ("GET", "HEAD", "OPTIONS", "DELETE"):
        most = min(LIMITS["api_request_mb"] * MB, get_settings().max_request_bytes or 1 << 62)
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise ApiProblem(411, "length_required", "Send the request with a Content-Length header.")
        if int(length) > most:
            raise ApiProblem(413, "too_large", f"A request may have at most {most // MB} MB.",
                             {"max_bytes": most, "sent": int(length)})
    call.lease, window = await api_limits.acquire(call.key.id, api_policy.limit_of(call.policy, "max_concurrent"))
    if call.lease is None:
        raise _limited(window, f"This API key may have at most {window.limit} requests in progress at once (replies "
                               "still being written count).")


def _problem(exc: Exception) -> ApiProblem:
    if isinstance(exc, ApiProblem):
        return exc
    if isinstance(exc, (RequestValidationError, ValidationError)):  # what is wrong where - never what was sent
        fields = [{"field": ".".join(str(p) for p in e.get("loc", ()) if p not in ("body", "query", "path")) or "body",
                   "message": str(e.get("msg", "invalid"))[:200]} for e in exc.errors()[:20]]
        return ApiProblem(422, "validation_error", "Some values of the request are not valid.", {"fields": fields})
    if isinstance(exc, HTTPException):
        if str(exc.detail).startswith("Too many files"):  # the form parser stops at the limit
            return ApiProblem(422, "too_many_files", f"At most {LIMITS['api_files_per_request']} files per request.",
                              {"max": LIMITS["api_files_per_request"]})
        code = _CODES.get(exc.status_code, "internal_error" if exc.status_code >= 500 else "bad_request")
        message = str(exc.detail) if exc.status_code < 500 or exc.status_code == 503 else "Something went wrong."
        return ApiProblem(exc.status_code, code, message[:300], headers=dict(exc.headers or {}))
    logger.error("external API request failed", exc_info=exc)
    return ApiProblem(500, "internal_error", "Something went wrong on our side. The error was logged.")


class ExtRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            call = request.state.ext = Call(ip=norm_ip(client_ip(request)))
            code: str | None = None
            try:
                await _admit(request, call)
                # (the app's own double-submit guard keys on this header for every visitor alike; API clients use
                # Idempotency-Key, which counts per key and returns the first answer again)
                request.scope["headers"] = [h for h in request.scope["headers"] if h[0] != b"x-idempotency-key"]
                response = await original(Request(request.scope, request.receive))
            except Exception as exc:  # noqa: BLE001 - every failure leaves in the API's own error format
                problem = _problem(exc)
                code = problem.code
                response = JSONResponse(problem.body(), status_code=problem.status, headers=problem.headers)
            finally:
                await call.release()
            for name, value in api_limits.headers(call.windows).items():
                response.headers.setdefault(name, value)
            response.headers.setdefault("Cache-Control", "no-store")
            await _log(request, call, response, code)
            return response

        return handler


async def _log(request: Request, call: Call, response: Response, code: str | None) -> None:
    size = response.headers.get("content-length") or len(getattr(response, "body", b"") or b"")
    length = request.headers.get("content-length", "")
    await api_logs.write(
        method=request.method, path=request.url.path.removeprefix(BASE) or "/", status=response.status_code,
        error_code=code, key_id=call.key.id if call.key else None, key_name=call.key.name if call.key else "",
        ip=call.ip, latency_ms=int((time.monotonic() - call.started) * 1000),
        bytes_in=int(length) if length.isdigit() else 0, bytes_out=int(size), chat_id=call.chat_id,
        files=call.files, summary=call.summary)


router = APIRouter(prefix=BASE, tags=["external-api"], route_class=ExtRoute)


def _ext(fn: Callable[..., Any]) -> Callable[..., Any]:
    """No session cookie is involved, so no CSRF token; the limits above replace the app's per-address default."""
    return rate_limit_exempt(csrf_exempt(fn))


def _call(request: Request) -> Call:
    return request.state.ext


def _seconds(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def _wait(value: float) -> float:
    return max(0.0, min(float(value), float(LIMITS["api_wait_s"])))


# =============================================================================================== the key and its chats
@router.get("/me")
@_ext
async def me(request: Request) -> Response:
    """What this key may do, and how much of its limits is used."""
    call = _call(request)
    policy = call.policy
    limits = {n: api_policy.limit_of(policy, n) for n in ("per_minute", "per_day", "max_concurrent")}
    return JSONResponse({
        "name": call.key.name, "send_types": policy.send_types, "receive_types": policy.receive_types,
        "tools": policy.exec_permission, "memory_categories": policy.memory_kinds, "data_areas": policy.data_areas,
        "bound_chat_id": policy.bound_chat_id if policy.bound else None, "limits": limits,
        "usage": await api_limits.usage(call.key.id, **limits), "expires_at": api_policy.iso(policy.expires_at)})


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=200)


@router.post("/chats", status_code=201)
@_ext
async def start_chat(request: Request, body: ChatIn | None = None) -> Response:
    call = _call(request)
    if call.policy.bound:
        raise ApiProblem(423, "chat_bound", "This key is bound to one chat and cannot start others.",
                         {"chat_id": call.policy.bound_chat_id})
    async with get_sessionmaker()() as db:
        key = await db.get(ApiKey, call.key.id)
        chat = await api_policy.start_chat(db, key, (body.title if body else "") or key.name)
        await db.commit()
        data, user_id = ex.chat_json(chat, call.policy), await ex.admin_id(db)
        shown = cs.chat_dict(chat)
    call.chat_id = data["id"]
    call.summary = f"Started the chat “{data['title']}”"
    await sync(user_id, "chat", "create", data["id"], shown)
    return JSONResponse(data, status_code=201, headers={"Location": f"{BASE}/chats/{data['id']}"})


@router.get("/chats")
@_ext
async def chats(request: Request, offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)) -> Response:
    call = _call(request)
    async with get_sessionmaker()() as db:
        items, more = await ex.list_chats(db, call.key, call.policy, offset=offset, limit=limit)
    return JSONResponse({"chats": items, "next_offset": offset + limit if more else None})


@router.get("/chats/{chat_id}")
@_ext
async def one_chat(request: Request, chat_id: str) -> Response:
    call = _call(request)
    async with get_sessionmaker()() as db:
        chat = await ex.chat_for(db, call.key, call.policy, chat_id)
        mark = (await db.execute(select(ApiChat).where(ApiChat.chat_id == chat.id))).scalar_one_or_none()
    call.chat_id = chat.id
    return JSONResponse(ex.chat_json(chat, call.policy, mark))


@router.get("/chats/{chat_id}/details")
@_ext
async def details(request: Request, chat_id: str,
                  context: int = Query(chat_details.DEFAULT_LEVEL, ge=1, le=chat_details.MAX_LEVEL)) -> Response:
    """Exactly what was asked in the chat, and a summary: 1-2 the latest question, 8-10 the whole chat in detail."""
    call = _call(request)
    if "text" not in (call.policy.receive_types or []):
        raise ApiProblem(403, "type_not_permitted", "This key may not receive text.")
    async with get_sessionmaker()() as db:
        call.chat_id = (await ex.chat_for(db, call.key, call.policy, chat_id)).id
    call.summary = f"Chat details, context {context}"
    try:
        return JSONResponse(await chat_details.details(call.chat_id, context))
    except LookupError as exc:
        raise ApiProblem(404, "not_found", "There is no such chat for this key.") from exc
    except chat_details.DetailsUnavailable as exc:
        raise ApiProblem(503, "ai_unavailable", str(exc) + " The requests and the latest prompt are in the details.",
                         exc.partial, {"Retry-After": "30"}) from exc


# =============================================================================================== messages
class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=200_000)
    file_ids: list[int] = Field(default_factory=list, max_length=100)
    wait: float = Field(default=0, ge=0, le=3600)
    effort: Literal["low", "medium", "high"] = "medium"


def _idempotency(request: Request) -> str | None:
    value = request.headers.get("idempotency-key", "").strip()
    if len(value) > 80:
        raise ApiProblem(422, "validation_error", "The Idempotency-Key may have at most 80 characters.")
    return value or None


async def _checksums(form: Any) -> list[str]:
    sums = [str(v).strip() for v in form.getlist("sha256")]
    return [s.strip() for s in sums[0].split(",")] if len(sums) == 1 and "," in sums[0] else sums


async def _receive(request: Request, call: Call, ref: str | None) -> tuple[int, float]:
    """Read the message (JSON, or multipart with files) and start its reply: ``(turn id, seconds to wait)``."""
    idempotency = _idempotency(request)
    if (known := await ex.turn_by_idempotency(call.key, idempotency)) is not None:
        call.summary = "Repeated request (same Idempotency-Key)"
        return known.id, _wait(_seconds(request.query_params.get("wait")))
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind == "multipart/form-data":
        async with request.form(max_files=LIMITS["api_files_per_request"], max_fields=200) as form:
            allowed = {"text", "wait", "effort", "file_ids", "sha256", "files"}
            if unknown := sorted(set(form.keys()) - allowed):
                raise ApiProblem(422, "validation_error", "Unknown form fields.", {"fields": unknown[:20]})
            ids = [p for v in form.getlist("file_ids") for p in str(v).split(",") if p.strip()]
            body = MessageIn.model_validate({"text": str(form.get("text") or ""), "file_ids": ids,
                                             "wait": form.get("wait") or 0, "effort": form.get("effort") or "medium"})
            uploads = [v for v in form.getlist("files") if isinstance(v, StarletteUploadFile)]
            _note_message(call, body, uploads)
            turn_id = await ex.send(call.key, call.policy, ref, text=body.text, file_ids=body.file_ids,
                                    uploads=uploads, checksums=await _checksums(form), effort=body.effort, ip=call.ip,
                                    idempotency_key=idempotency)
    elif kind == "application/json":
        try:
            raw = await request.json()
        except ValueError as exc:
            raise ApiProblem(400, "invalid_json", "The body is not valid JSON.") from exc
        body = MessageIn.model_validate(raw)
        _note_message(call, body, [])
        turn_id = await ex.send(call.key, call.policy, ref, text=body.text, file_ids=body.file_ids, uploads=[],
                                checksums=[], effort=body.effort, ip=call.ip, idempotency_key=idempotency)
    else:
        raise ApiProblem(415, "unsupported_type", "Send the message as application/json, or as multipart/form-data "
                                                  "with files.", {"content_type": kind[:80]})
    return turn_id, _wait(body.wait)


def _note_message(call: Call, body: MessageIn, uploads: list[Any]) -> None:
    call.summary = f"Message: “{body.text[:200]}”" if body.text.strip() else "Message without text"
    if body.file_ids:
        call.summary += f" with {len(body.file_ids)} uploaded file(s)"
    _note_files(call, uploads)


def _note_files(call: Call, uploads: list[Any]) -> None:
    call.files = [{"name": str(u.filename or "").replace("\\", "/").rsplit("/", 1)[-1][:200], "size": u.size or 0,
                   "type": api_policy.payload_type(str(u.filename or ""))} for u in uploads]


async def _answer(call: Call, turn_id: int, wait: float) -> Response:
    await call.release()  # from here on the turn itself counts as the request in progress
    await ex.wait_for(turn_id, wait)
    status, body, headers = await ex.answer(turn_id, call.policy)
    call.chat_id = body["chat_id"]
    if body.get("reply"):
        call.summary += f" → “{(body['reply'].get('text') or '')[:120]}”"
        if body["reply"].get("errors"):
            call.summary += " (tools refused: " + ", ".join(e["tool"] for e in body["reply"]["errors"][:5]) + ")"
    return JSONResponse(body, status_code=status, headers=headers)


@router.post("/messages")
@_ext
async def send_to_default(request: Request) -> Response:
    """A message to the key's bound chat, or else to the chat made with the key."""
    call = _call(request)
    turn_id, wait = await _receive(request, call, None)
    return await _answer(call, turn_id, wait)


@router.post("/chats/{chat_id}/messages")
@_ext
async def send(request: Request, chat_id: str) -> Response:
    call = _call(request)
    turn_id, wait = await _receive(request, call, chat_id)
    return await _answer(call, turn_id, wait)


@router.get("/chats/{chat_id}/messages")
@_ext
async def messages(request: Request, chat_id: str, since_id: int = Query(0, ge=0),
                   limit: int = Query(50, ge=1, le=100), wait: float = Query(0, ge=0, le=3600)) -> Response:
    """Messages after ``since_id``: of the external app, of the owner of the app, and the AI's replies."""
    call = _call(request)
    body = await ex.new_messages(call.key, call.policy, chat_id, since_id=since_id, limit=limit, wait=_wait(wait))
    call.chat_id = body["chat_id"]
    call.summary = f"{len(body['messages'])} message(s) after #{since_id}"
    return JSONResponse(body)


@router.get("/messages/{message_id}")
@_ext
async def message_status(request: Request, message_id: int, wait: float = Query(0, ge=0, le=3600)) -> Response:
    """What came of a message: 200 with its reply, 202 while it is being written."""
    call = _call(request)
    turn = await ex.turn_of_message(call.key, message_id)
    call.chat_id = turn.chat_id
    return await _answer(call, turn.id, _wait(wait))


# =============================================================================================== files
@router.post("/files", status_code=201)
@_ext
async def upload(request: Request) -> Response:
    """Files (a list, each with its SHA-256) to use in messages later (``file_ids``)."""
    call = _call(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
        raise ApiProblem(415, "unsupported_type", "Send files as multipart/form-data: files and sha256 fields.")
    async with request.form(max_files=LIMITS["api_files_per_request"], max_fields=50) as form:
        uploads = [v for v in form.getlist("files") if isinstance(v, StarletteUploadFile)]
        if not uploads:
            raise ApiProblem(422, "validation_error", "Send at least one file (form field 'files').")
        _note_files(call, uploads)
        call.summary = f"Uploaded {len(uploads)} file(s)"
        rows = await ex.store_files(call.key, call.policy, uploads, await _checksums(form), chat_id=None)
    return JSONResponse({"files": [ex.file_json(r) for r in rows]}, status_code=201)


async def _file(request: Request, file_id: int) -> tuple[Call, Any]:
    call = _call(request)
    async with get_sessionmaker()() as db:
        row = await ex.file_for(db, call.key, call.policy, file_id)
    call.files = [{"name": row.name, "type": api_policy.payload_type(row.name), "size": row.size}]
    return call, row


@router.get("/files/{file_id}/info")
@_ext
async def file_info(request: Request, file_id: int) -> Response:
    _, row = await _file(request, file_id)
    return JSONResponse(ex.file_json(row))


@router.get("/files/{file_id}")
@_ext
async def download(request: Request, file_id: int) -> Response:
    """The file, as an attachment, with its SHA-256 in ``X-Checksum-SHA256``."""
    _, row = await _file(request, file_id)
    path = await ex.open_file(row)
    headers = {"X-Checksum-SHA256": row.sha256, "ETag": f'"{row.sha256}"', "X-Content-Type-Options": "nosniff"}
    return FileResponse(path, media_type="application/octet-stream", filename=row.name, headers=headers,
                        stat_result=path.stat())


# =============================================================================================== anything else
@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                  include_in_schema=False)
@_ext
async def nothing_here(request: Request, path: str) -> Response:
    """Unknown paths and methods: refused in the API's own format (and only after the key was checked)."""
    known = [m for r in router.routes if isinstance(r, APIRoute) and r.name != "nothing_here"
             and r.path_regex.match(request.url.path) for m in r.methods]
    if known:
        raise ApiProblem(405, "method_not_allowed", f"Use {', '.join(sorted(known))} here.",
                         headers={"Allow": ", ".join(sorted(known))})
    raise ApiProblem(404, "not_found", "There is no such endpoint. See docs/API.md.", {"path": f"/{path[:200]}"})

