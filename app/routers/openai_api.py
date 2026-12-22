"""OpenAI-compatible API: ``GET /v1/models``, ``GET /v1/models/{id}``, ``POST /v1/chat/completions`` (stream + not).

Authentication: ``Authorization: Bearer elv_...`` with an in-app API key (Settings -> API keys; stored as an HMAC
hash). CSRF-exempt because there is no cookie involved; rate limited per key (OPENAI_API_RATE, default 60/minute);
refused with 429 while the AI work queue is full (the same back-pressure as the app's send buttons). Every call is
logged as usage (``ai_usage`` kind="api" + a terminal line without the content).

Models:
* ``elvin-agent`` - Elvin's system prompt + what it remembers about you (memory, current mood, lessons) + smart
  routing (code -> Qwen coder, pictures -> vision, everything else -> Gemma; failover as in the app).
* ``elvin-auto``  - smart routing only (no memory).
* ``gemma``       - the general chain (gateway Gemma -> Docker Gemma -> optional Claude).
* ``qwen-coder``  - the code chain (Docker Qwen3-Coder -> gateway -> Docker Gemma -> optional Claude).
Pictures: ``image_url`` parts must be inline ``data:image/...;base64`` URLs (remote URLs are refused - the server
never fetches anything). Responses carry ``X-Elvin-Provider`` / ``X-Elvin-Route`` naming the backend that answered.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.core.config import env
from app.core.guards import client_ip, norm_ip
from app.core.rate_limit import hit_limit
from app.db.session import DbSession, get_sessionmaker
from app.decorators.csrf import csrf_exempt
from app.models.system import AiUsage, ApiKey
from app.models.user import User
from app.services import api_keys, api_scope
from app.services.llm_router import LLMResult, LLMUnavailable, StreamBroken, get_router

router = APIRouter(prefix="/v1", tags=["openai-compatible"])
logger = logging.getLogger(__name__)

OPENAI_RATE: str = env("OPENAI_API_RATE", "60/minute")
MAX_MESSAGES = 100
MAX_TOTAL_CHARS = 120_000
MAX_IMAGES = 4
MAX_IMAGE_CHARS = 11_000_000  # ~8 MB of image data as base64
CREATED = 1765843200  # 2025-12-16, a fixed "created" stamp for the model list
MODELS: dict[str, dict[str, Any]] = {
    "elvin-agent": {"route": None, "memory": True,
                    "description": "Elvin's persona + your memories + smart routing (code/vision/general)"},
    "elvin-auto": {"route": None, "memory": False, "description": "smart routing only (code -> Qwen, else Gemma)"},
    "gemma": {"route": "general", "memory": False, "description": "gateway Gemma, Docker Gemma as fallback"},
    "qwen-coder": {"route": "code", "memory": False, "description": "Qwen3-Coder 30B, Gemma as fallback"},
}
EFFORT_ALIASES = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "max": "max"}


class ApiError(Exception):
    def __init__(self, status: int, message: str, type_: str = "invalid_request_error", code: str | None = None,
                 param: str | None = None, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.type, self.code, self.param = status, message, type_, code, param
        self.headers = headers

    def response(self) -> JSONResponse:
        return JSONResponse({"error": {"message": self.message, "type": self.type, "param": self.param,
                                       "code": self.code}}, status_code=self.status, headers=self.headers)


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[dict[str, Any]] | None = None


class CompletionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str = Field(min_length=1, max_length=64)
    messages: list[MessageIn] = Field(min_length=1, max_length=MAX_MESSAGES)
    stream: bool = False
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=8192)
    temperature: float | None = Field(default=None, ge=0, le=2)
    reasoning_effort: str | None = None
    effort: str | None = None
    stop: str | list[str] | None = None
    n: int | None = Field(default=None, ge=1, le=8)
    tools: list[Any] | None = None
    stream_options: dict[str, Any] | None = None


# --------------------------------------------------------------------------- auth / helpers
async def _authenticate(request: Request, db: Any) -> ApiKey:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "Missing API key: send `Authorization: Bearer <key>` (create one in Settings -> API keys).",
                       code="missing_api_key", headers={"WWW-Authenticate": "Bearer"})
    key = await api_keys.verify_key(db, token.strip(), ip=norm_ip(client_ip(request)))
    if key is None:
        raise ApiError(401, "Invalid or revoked API key.", code="invalid_api_key",
                       headers={"WWW-Authenticate": "Bearer"})
    await db.commit()  # last_used_at
    if not hit_limit(OPENAI_RATE, "openai-api", str(key.id)):
        raise ApiError(429, f"Rate limit reached for this key ({OPENAI_RATE}).", "rate_limit_error",
                       "rate_limit_exceeded", headers={"Retry-After": "30"})
    return key


def _model_obj(model_id: str) -> dict[str, Any]:
    return {"id": model_id, "object": "model", "created": CREATED, "owned_by": "elvin-ace",
            "description": MODELS[model_id]["description"]}


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def normalize_messages(messages: list[MessageIn]) -> tuple[list[dict[str, Any]], int]:
    """OpenAI messages -> router messages. Returns (messages, image count). Raises ApiError."""
    out: list[dict[str, Any]] = []
    images = 0
    total = 0
    for i, m in enumerate(messages):
        if m.role == "tool":
            raise ApiError(400, "Function/tool calling is not supported by this API.", param=f"messages[{i}]",
                           code="unsupported_role")
        role = "system" if m.role == "developer" else m.role
        if isinstance(m.content, list):
            parts: list[dict[str, Any]] = []
            for part in m.content:
                kind = part.get("type") if isinstance(part, dict) else None
                if kind == "text":
                    parts.append({"type": "text", "text": str(part.get("text", ""))})
                    total += len(str(part.get("text", "")))
                elif kind == "image_url":
                    if role != "user":
                        raise ApiError(400, "Pictures are only accepted in user messages.", param=f"messages[{i}]")
                    url = (part.get("image_url") or {}).get("url", "") if isinstance(part.get("image_url"), dict) \
                        else str(part.get("image_url") or "")
                    if not url.startswith(("data:image/png;base64,", "data:image/jpeg;base64,",
                                           "data:image/webp;base64,", "data:image/gif;base64,")):
                        raise ApiError(400, "Only inline data:image/...;base64 pictures are accepted - remote image "
                                            "URLs are refused (the server never fetches anything).",
                                       param=f"messages[{i}].content", code="remote_image_refused")
                    if len(url) > MAX_IMAGE_CHARS:
                        raise ApiError(413, "Picture too large (max ~8 MB).", param=f"messages[{i}].content")
                    images += 1
                    parts.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    raise ApiError(400, f"Unsupported content part type: {kind}", param=f"messages[{i}].content")
            content: Any = parts if any(p["type"] == "image_url" for p in parts) else "\n".join(
                p["text"] for p in parts)
        else:
            content = m.content or ""
            total += len(content)
        out.append({"role": role, "content": content})
    if images > MAX_IMAGES:
        raise ApiError(400, f"At most {MAX_IMAGES} pictures per request.")
    if total > MAX_TOTAL_CHARS:
        raise ApiError(413, f"The conversation is too long for the local models (max {MAX_TOTAL_CHARS:,} characters).",
                       code="context_length_exceeded")
    if not any(m["role"] == "user" for m in out):
        raise ApiError(400, "At least one user message is required.", param="messages")
    return out, images


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m["role"] == "user":
            return _text_of(m["content"])
    return ""


async def _prepare(body: CompletionIn, db: Any, key: ApiKey) -> tuple[list[dict[str, Any]], str, str]:
    """(router messages, route, effort) for the requested model."""
    from app.services.agent import _looks_like_code

    spec = MODELS.get(body.model)
    if spec is None:
        raise ApiError(404, f"The model `{body.model}` does not exist. Available: {', '.join(MODELS)}.",
                       param="model", code="model_not_found")
    if body.tools:
        raise ApiError(400, "Function/tool calling is not supported by this API.", param="tools")
    if body.n and body.n > 1:
        raise ApiError(400, "n > 1 is not supported.", param="n")
    messages, _images = normalize_messages(body.messages)
    last = _last_user_text(messages)
    route = spec["route"] or ("code" if _looks_like_code(last) else "general")
    user = (await db.execute(select(User).order_by(User.id).limit(1))).scalar_one_or_none()  # the single account
    effort = EFFORT_ALIASES.get((body.reasoning_effort or body.effort or "").lower()) or \
        ((user.prefs or {}).get("default_effort") if user else None) or "medium"
    effort = effort if effort in ("low", "medium", "high", "max") else "medium"
    if spec["memory"]:
        from app.services import memory as memory_svc
        from app.services.chat_service import SYSTEM_PROMPT

        system = SYSTEM_PROMPT + f"\n\nCurrent local time: {time.strftime('%A %d %B %Y, %H:%M')}."
        # the policy of a key holds here as well: its own memories and the categories it permits, never all of them
        scope = await api_scope.scope_of_key(db, key)
        block = await api_scope.context_block(scope, last[:2000], budget_tokens=700) if scope is not None else \
            await memory_svc.context_block(db, last[:2000], budget_tokens=700)
        await db.commit()
        if block:
            system += f"\n\nWhat you know about the user (relevant to this message):\n{block}"
        system += "\n\nThis conversation comes from an external app through Elvin's OpenAI-compatible API."
        messages = [{"role": "system", "content": system}, *messages]
    return messages, route, effort


def _stops(stop: str | list[str] | None) -> list[str]:
    if stop is None:
        return []
    items = [stop] if isinstance(stop, str) else list(stop)
    if len(items) > 4:
        raise ApiError(400, "At most 4 stop sequences.", param="stop")
    return [s for s in items if isinstance(s, str) and s]


def _cut(text: str, stops: list[str]) -> int | None:
    found = [i for i in (text.find(s) for s in stops) if i >= 0]
    return min(found) if found else None


async def _record(*, key: ApiKey, model: str, provider: str, route: str, ok: bool, started: float, tokens_in: int,
                  tokens_out: int, ttft_ms: int | None, error: str | None = None) -> None:
    from app.services.activity import log_activity

    latency = int((time.monotonic() - started) * 1000)
    try:
        async with get_sessionmaker()() as db:
            db.add(AiUsage(provider=(provider or "none")[:32], model=model[:120], route=route[:16], ok=ok,
                           latency_ms=latency, ttft_ms=ttft_ms, tokens_in=tokens_in, tokens_out=tokens_out, kind="api",
                           error=(error or None) and error[:300]))
            await db.commit()
    except Exception:
        logger.debug("could not store API usage", exc_info=True)
    outcome = f"answered by {provider}" if ok else "failed"
    await log_activity(f"API {model} (key “{key.name}”): {outcome} in {latency} ms"
                       + (f" - {error[:120]}" if error and not ok else ""), level="info" if ok else "warn",
                       source="api")


# --------------------------------------------------------------------------- endpoints
@router.get("/models")
async def list_models(request: Request, db: DbSession) -> Response:
    try:
        await _authenticate(request, db)
    except ApiError as exc:
        return exc.response()
    return JSONResponse({"object": "list", "data": [_model_obj(m) for m in MODELS]})


@router.get("/models/{model_id}")
async def get_model(model_id: str, request: Request, db: DbSession) -> Response:
    try:
        await _authenticate(request, db)
    except ApiError as exc:
        return exc.response()
    if model_id not in MODELS:
        return ApiError(404, f"The model `{model_id}` does not exist.", code="model_not_found").response()
    return JSONResponse(_model_obj(model_id))


@router.post("/chat/completions")
@csrf_exempt
async def chat_completions(request: Request, db: DbSession) -> Response:
    from app.services.queue import can_accept

    started = time.monotonic()
    try:
        key = await _authenticate(request, db)
        try:
            raw = await request.json()
        except ValueError as exc:
            raise ApiError(400, "The request body must be JSON.") from exc
        try:
            body = CompletionIn.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(p) for p in first.get("loc", ()))
            raise ApiError(400, f"Invalid request: {loc} - {first.get('msg', 'invalid')}", param=loc or None) from exc
        messages, route, effort = await _prepare(body, db, key)
        stops = _stops(body.stop)
        if not await can_accept():
            raise ApiError(429, "The AI work queue is full right now - retry in a few seconds.", "rate_limit_error",
                           "queue_full", headers={"Retry-After": "5"})
    except ApiError as exc:
        return exc.response()
    max_tokens = body.max_completion_tokens or body.max_tokens
    llm = get_router()
    info: dict[str, Any] = {}
    tokens_in = llm.estimate_tokens(json.dumps(messages, default=str)[:200000])

    def on_provider(res: LLMResult) -> None:
        info.update(provider=res.provider, model=res.model, ttft_ms=res.latency_ms)

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    stream = llm.stream(messages, route=route, effort=effort, max_tokens=max_tokens, temperature=body.temperature,
                        on_provider=on_provider)
    iterator = stream.__aiter__()
    try:  # failover happens before the first token: an outage is a clean 503, not a broken stream
        first = await iterator.__anext__()
    except StopAsyncIteration:
        first = ""
    except LLMUnavailable as exc:
        await _record(key=key, model=body.model, provider="", route=route, ok=False, started=started,
                      tokens_in=tokens_in, tokens_out=0, ttft_ms=None, error=str(exc))
        return ApiError(503, str(exc), "server_error", "model_unavailable", headers={"Retry-After": "15"}).response()
    except StreamBroken as exc:
        await _record(key=key, model=body.model, provider=exc.provider, route=route, ok=False, started=started,
                      tokens_in=tokens_in, tokens_out=0, ttft_ms=None, error=str(exc))
        return ApiError(502, f"The model stopped mid-answer ({exc.provider}).", "server_error",
                        "stream_broken").response()
    headers = {"X-Elvin-Provider": info.get("provider", ""), "X-Elvin-Route": route,
               "X-Elvin-Model": str(info.get("model", ""))[:120], "X-Elvin-Effort": effort}

    if not body.stream:
        parts = [first]
        error = None
        try:
            async for piece in iterator:
                parts.append(piece)
        except StreamBroken as exc:
            error = str(exc)
        finally:  # release the provider slot right away, even if the client went away
            with anyio.CancelScope(shield=True):
                await stream.aclose()
        text = "".join(parts)
        finish = "stop"
        idx = _cut(text, stops)
        if idx is not None:
            text = text[:idx]
        tokens_out = llm.estimate_tokens(text)
        await _record(key=key, model=body.model, provider=info.get("provider", ""), route=route, ok=error is None,
                      started=started, tokens_in=tokens_in, tokens_out=tokens_out, ttft_ms=info.get("ttft_ms"),
                      error=error)
        if error is not None:
            return ApiError(502, f"The model stopped mid-answer: {error}", "server_error", "stream_broken").response()
        return JSONResponse({
            "id": completion_id, "object": "chat.completion", "created": created, "model": body.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "logprobs": None,
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out,
                      "total_tokens": tokens_in + tokens_out},
        }, headers=headers)

    include_usage = bool((body.stream_options or {}).get("include_usage"))

    def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
        payload = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": body.model,
                   "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}]}
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    async def events() -> AsyncIterator[str]:
        emitted: list[str] = []
        error: str | None = None
        hold = max((len(s) for s in stops), default=1) - 1
        buffer = ""
        stopped = False
        try:
            yield chunk({"role": "assistant", "content": ""})
            pending = [first]
            while True:
                for piece in pending:
                    buffer += piece
                    idx = _cut(buffer, stops) if stops else None
                    if idx is not None:
                        if buffer[:idx]:
                            emitted.append(buffer[:idx])
                            yield chunk({"content": buffer[:idx]})
                        buffer = ""
                        stopped = True
                        break
                    if len(buffer) > hold:
                        cut = len(buffer) - hold
                        out, buffer = (buffer[:cut], buffer[cut:]) if hold else (buffer, "")
                        emitted.append(out)
                        yield chunk({"content": out})
                if stopped:
                    break
                try:
                    pending = [await iterator.__anext__()]
                except StopAsyncIteration:
                    break
            if buffer and not stopped:
                emitted.append(buffer)
                yield chunk({"content": buffer})
            yield chunk({}, "stop")
        except StreamBroken as exc:
            error = str(exc)
            err = {"error": {"message": f"The model stopped mid-answer ({exc.provider}).", "type": "server_error",
                             "param": None, "code": "stream_broken"}}
            yield f"data: {json.dumps(err)}\n\n"
        finally:
            tokens_out = llm.estimate_tokens("".join(emitted))
            with anyio.CancelScope(shield=True):  # a client that disconnects is still logged as usage
                await stream.aclose()  # frees the provider slot now (stop sequence, disconnect or done)
                await _record(key=key, model=body.model, provider=info.get("provider", ""), route=route,
                              ok=error is None, started=started, tokens_in=tokens_in, tokens_out=tokens_out,
                              ttft_ms=info.get("ttft_ms"), error=error)
        if include_usage:
            usage = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": body.model,
                     "choices": [], "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out,
                                              "total_tokens": tokens_in + tokens_out}}
            yield f"data: {json.dumps(usage)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
