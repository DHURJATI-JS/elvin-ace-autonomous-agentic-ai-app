"""Optional cloud reviewers for the Bug Hunt: Claude (Anthropic Messages API, ``ANTHROPIC_API_KEY`` +
``ANTHROPIC_MODEL``) and any OpenAI-compatible ``/chat/completions`` endpoint (``OPENAI_API_KEY`` +
``OPENAI_BASE_URL`` + ``OPENAI_MODEL``).

* Offered only while a key is configured, and used only for a run the user started with that reviewer picked
  AND the cloud consent ticked - code never reaches a cloud model otherwise (the default reviewer is local).
* Requests go through ``app.services.safe_http`` (SSRF-safe: public hosts only, size/time capped) without
  following redirects, so an API key is never sent to another host.
* Every call is recorded in ``ai_usage`` (provider ``claude`` / ``openai``, route ``bughunt``) for the usage panel
  (tokens, estimated Claude cost). Claude models that support it get Anthropic's server-side refusal fallback.
* ``local_only(router)``: the local reviewers use the shared LLM router through a view whose chains skip cloud
  providers - its "code" chain ends with Claude when ANTHROPIC_API_KEY is set, and a local review must never fall
  back to it.
"""

from __future__ import annotations

import inspect
import logging
import time
import types
from typing import Any
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models.system import AiUsage
from app.services import safe_http

logger = logging.getLogger(__name__)

ROUTE_CLAUDE = "cloud_claude"
ROUTE_OPENAI = "cloud_openai"
CLOUD_ROUTES = (ROUTE_CLAUDE, ROUTE_OPENAI)
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
#: models that accept the server-side refusal fallback (a declined review is retried on a fallback model)
FALLBACK_MODELS = frozenset({"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5",
                             "claude-sonnet-5-5"})
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_S = 180.0
MAX_ANSWER_BYTES = 4 * 1024 * 1024


class CloudUnavailable(RuntimeError):
    """The reviewer cannot be used at all (no key, key rejected, unknown model, unreachable): stop the review."""


class CloudAnswerError(RuntimeError):
    """This one answer failed (declined, invalid JSON, rate limit): other chunks may still be reviewed."""


class LocalOnly:
    """A view of the shared LLM router whose chains skip cloud providers (Claude). Every method of the router runs
    bound to this view, so its internal ``self.chain(...)`` calls see the filtered chain; all state (providers,
    circuit breakers, HTTP client, usage records) stays the router's own. Nothing about the router is changed."""

    def __init__(self, router: Any) -> None:
        object.__setattr__(self, "_router", router)

    def chain(self, route: str, *, images: bool = False) -> list[Any]:
        return [p for p in self._router.chain(route, images=images) if getattr(p, "kind", "openai") != "anthropic"]

    def __getattr__(self, name: str) -> Any:
        found = inspect.getattr_static(type(self._router), name, None)
        if inspect.isfunction(found):  # a plain method: bind it to the view
            return types.MethodType(found, self)
        return getattr(self._router, name)  # data, static/class methods


def local_only(router: Any) -> LocalOnly:
    return LocalOnly(router)


def _secret(value: Any) -> str:
    return (value.get_secret_value() if value else "").strip()


def claude_key() -> str:
    return _secret(get_settings().ANTHROPIC_API_KEY)


def openai_key() -> str:
    return _secret(get_settings().OPENAI_API_KEY)


def available() -> list[dict[str, Any]]:
    """The cloud reviewers that can be offered right now (only those with a key)."""
    s = get_settings()
    out: list[dict[str, Any]] = []
    if claude_key() and s.ANTHROPIC_MODEL:
        out.append({"route": ROUTE_CLAUDE, "provider": "claude", "model": s.ANTHROPIC_MODEL,
                    "host": "api.anthropic.com", "company": "Anthropic",
                    "label": f"Claude ({s.ANTHROPIC_MODEL}) · cloud"})
    if openai_key() and s.OPENAI_MODEL and s.OPENAI_BASE_URL:
        host = urlsplit(s.OPENAI_BASE_URL).hostname or s.OPENAI_BASE_URL
        out.append({"route": ROUTE_OPENAI, "provider": "openai", "model": s.OPENAI_MODEL, "host": host,
                    "company": host, "label": f"OpenAI-compatible ({s.OPENAI_MODEL}) · cloud"})
    return out


def route_info(route: str) -> dict[str, Any] | None:
    return next((r for r in available() if r["route"] == route), None)


def is_cloud(route: str | None) -> bool:
    return route in CLOUD_ROUTES


async def _record(provider: str, model: str, ok: bool, latency_ms: int, *, tokens_in: int = 0, tokens_out: int = 0,
                  error: str | None = None) -> None:
    try:
        async with get_sessionmaker()() as db:
            db.add(AiUsage(provider=provider, model=(model or "?")[:120], route="bughunt", ok=ok,
                           latency_ms=latency_ms, tokens_in=tokens_in, tokens_out=tokens_out, kind="chat",
                           error=(error or None) and error[:300]))
            await db.commit()
    except Exception:  # usage bookkeeping must never break a review
        logger.debug("cloud usage record failed", exc_info=True)


def _payload(resp: safe_http.SafeResponse) -> dict[str, Any]:
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_text(data: dict[str, Any]) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or "")[:200]
    return str(err or "")[:200]


async def _post(url: str, headers: dict[str, str], body: dict[str, Any], who: str) -> safe_http.SafeResponse:
    try:
        return await safe_http.safe_request("POST", url, headers=headers, json_body=body, timeout=TIMEOUT_S,
                                            max_bytes=MAX_ANSWER_BYTES, follow_redirects=False)
    except safe_http.UnsafeURL as exc:
        raise CloudUnavailable(f"{who} refused: {exc}") from exc
    except Exception as exc:  # network/TLS errors (the API key is never part of the message)
        raise CloudUnavailable(f"{who} is unreachable ({type(exc).__name__})") from exc


async def _claude(system: str, user: str, max_tokens: int) -> tuple[str, int, int, str]:
    model = get_settings().ANTHROPIC_MODEL
    key = claude_key()
    if not key:
        raise CloudUnavailable("ANTHROPIC_API_KEY is not configured")
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json",
               "accept": "application/json"}
    body: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": system,
                            "messages": [{"role": "user", "content": user}]}
    fallback = model in FALLBACK_MODELS
    if fallback:
        headers["anthropic-beta"] = FALLBACK_BETA
        body["fallbacks"] = "default"
    resp = await _post(ANTHROPIC_URL, headers, body, "Anthropic")
    if resp.status_code == 400 and fallback and "fallback" in _error_text(_payload(resp)).lower():
        headers.pop("anthropic-beta", None)  # the account cannot use the fallback beta: plain request
        body.pop("fallbacks", None)
        resp = await _post(ANTHROPIC_URL, headers, body, "Anthropic")
    data = _payload(resp)
    if resp.status_code in (401, 403):
        raise CloudUnavailable(f"Anthropic rejected the API key (HTTP {resp.status_code}) - check ANTHROPIC_API_KEY")
    if resp.status_code == 404:
        raise CloudUnavailable(f"Anthropic does not offer the model {model} - check ANTHROPIC_MODEL")
    if resp.status_code != 200:
        raise CloudAnswerError(f"Anthropic answered HTTP {resp.status_code}: {_error_text(data) or 'error'}")
    if data.get("stop_reason") == "refusal":
        raise CloudAnswerError("Claude declined to review this part of the code")
    text = "".join(str(b.get("text") or "") for b in data.get("content") or []
                   if isinstance(b, dict) and b.get("type") == "text")
    usage = data.get("usage") or {}
    tokens_in = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) + \
        int(usage.get("cache_creation_input_tokens") or 0)
    return text, tokens_in, int(usage.get("output_tokens") or 0), str(data.get("model") or model)


async def _openai(system: str, user: str, max_tokens: int) -> tuple[str, int, int, str]:
    s = get_settings()
    key = openai_key()
    if not key:
        raise CloudUnavailable("OPENAI_API_KEY is not configured")
    base = (s.OPENAI_BASE_URL or "").strip().rstrip("/")
    if not base.lower().startswith("https://"):
        raise CloudUnavailable("OPENAI_BASE_URL must be an https:// address")
    url = base + "/chat/completions"
    host = (urlsplit(base).hostname or "").lower()
    headers = {"authorization": f"Bearer {key}", "content-type": "application/json", "accept": "application/json"}
    limit_key = "max_completion_tokens" if host == "api.openai.com" else "max_tokens"
    body: dict[str, Any] = {"model": s.OPENAI_MODEL, limit_key: max_tokens,
                            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    resp = await _post(url, headers, body, host or "the OpenAI-compatible API")
    if resp.status_code == 400 and "max_" in _error_text(_payload(resp)):
        other = "max_tokens" if limit_key == "max_completion_tokens" else "max_completion_tokens"
        body[other] = body.pop(limit_key)  # the server wants the other spelling of the token limit
        resp = await _post(url, headers, body, host or "the OpenAI-compatible API")
    data = _payload(resp)
    if resp.status_code in (401, 403):
        raise CloudUnavailable(f"{host} rejected the API key (HTTP {resp.status_code}) - check OPENAI_API_KEY")
    if resp.status_code == 404:
        raise CloudUnavailable(f"{host} does not offer {s.OPENAI_MODEL} at {url} - check OPENAI_BASE_URL / "
                               "OPENAI_MODEL")
    if resp.status_code != 200:
        raise CloudAnswerError(f"{host} answered HTTP {resp.status_code}: {_error_text(data) or 'error'}")
    choice = (data.get("choices") or [{}])[0] or {}
    if choice.get("finish_reason") == "content_filter":
        raise CloudAnswerError("the cloud model declined to review this part of the code")
    content = (choice.get("message") or {}).get("content") or ""
    if isinstance(content, list):  # some servers return content parts
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    usage = data.get("usage") or {}
    return (str(content), int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0),
            str(data.get("model") or s.OPENAI_MODEL))


async def review_json(route: str, system: str, user: str, *, schema: dict[str, Any] | None = None,
                      max_tokens: int = 8000) -> dict[str, Any]:
    """Ask the cloud reviewer of ``route`` for strict JSON. Raises CloudUnavailable / CloudAnswerError."""
    import jsonschema

    from app.services.llm_router import extract_json

    if route == ROUTE_CLAUDE:
        provider, model, call = "claude", get_settings().ANTHROPIC_MODEL, _claude
    elif route == ROUTE_OPENAI:
        provider, model, call = "openai", get_settings().OPENAI_MODEL, _openai
    else:
        raise CloudUnavailable(f"unknown cloud reviewer {route!r}")
    started = time.monotonic()
    try:
        text, tokens_in, tokens_out, model = await call(system, user, max_tokens)
    except (CloudUnavailable, CloudAnswerError) as exc:
        await _record(provider, model, False, int((time.monotonic() - started) * 1000), error=str(exc))
        raise
    await _record(provider, model, True, int((time.monotonic() - started) * 1000), tokens_in=tokens_in,
                  tokens_out=tokens_out)
    try:
        data = extract_json(text)
        if schema:
            jsonschema.validate(data, schema)
    except (ValueError, jsonschema.ValidationError) as exc:
        raise CloudAnswerError(f"the answer was not the required JSON ({str(exc)[:120]})") from exc
    if not isinstance(data, dict):
        raise CloudAnswerError("the answer was not a JSON object")
    return data
