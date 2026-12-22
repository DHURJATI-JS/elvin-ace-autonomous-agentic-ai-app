"""The OpenAI-compatible client ``LLMGateway`` (``app/services/llm.py``).

Elvin Ace uses it for the embedding server (``LLM_BASE_URL``: ``/v1/embeddings`` for app/services/vectors.py,
``/v1/models`` for the health checks); chat goes through app/services/llm_router.py instead. Chat and streaming
are still part of the client and tested here.

openai talks HTTP through httpx2, so the "upstream server" is an ``httpx2.MockTransport``
plugged into ``openai.DefaultAsyncHttpxClient`` and handed to ``LLMGateway(http_client=...)``.
Nothing here touches the network.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import openai
import pytest

import app.services.llm as llm_module
from app.core.config import Settings, get_settings
from app.services.llm import LLMError, LLMGateway, sse_event

Handler = Callable[[httpx2.Request], httpx2.Response]

MESSAGES = [{"role": "user", "content": "Say hello"}]
GATEWAY_DEFAULTS: dict[str, Any] = {
    "LLM_ENABLED": True,
    "LLM_BASE_URL": "http://llm.test/v1",
    "LLM_API_KEY": None,
    "LLM_MODEL": "test-chat-model",
    "LLM_EMBEDDING_MODEL": "test-embedding-model",
    "LLM_MAX_RETRIES": 0,
    "LLM_TEMPERATURE": 0.25,
    "LLM_MAX_TOKENS": 321,
    "LLM_MAX_TOKENS_PARAM": "max_tokens",
}


# ----------------------------------------------------------------- fake upstream
def completion(content: str = "Hello!") -> httpx2.Response:
    return httpx2.Response(200, json={
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "upstream-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    })


def chunk(content: str | None) -> str:
    return json.dumps({
        "id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "upstream-model",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    })


USAGE_ONLY_CHUNK = json.dumps({
    "id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "upstream-model",
    "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
})


def sse_response(*payloads: str, done: bool = True) -> httpx2.Response:
    body = "".join(f"data: {payload}\n\n" for payload in payloads) + ("data: [DONE]\n\n" if done else "")
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def embeddings_response(vectors: list[list[float]], order: list[int] | None = None) -> httpx2.Response:
    order = order if order is not None else list(range(len(vectors)))
    return httpx2.Response(200, json={
        "object": "list", "model": "upstream-embed",
        "data": [{"object": "embedding", "index": i, "embedding": vectors[i]} for i in order],
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    })


def models_response() -> httpx2.Response:
    return httpx2.Response(200, json={"object": "list", "data": [
        {"id": "test-chat-model", "object": "model", "created": 1, "owned_by": "test"}]})


def error_response(status: int, message: str = "upstream says no") -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"message": message, "type": "test_error", "code": "test"}})


def raises(exc: Exception) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise exc

    return handler


class SlowStream(httpx2.AsyncByteStream):
    """An event stream that sends one chunk and then times out."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield f"data: {chunk('Hel')}\n\n".encode()
        raise httpx2.ReadTimeout("upstream went quiet")


class ChunkedStream(httpx2.AsyncByteStream):
    """One SSE event per network chunk (like a real token stream); records being closed.

    Unlike an in-memory ``content=`` body (fully read, so httpx2 closes it by itself), an
    abandoned ``ChunkedStream`` stays open until somebody closes the response.
    """

    def __init__(self, *payloads: str) -> None:
        self.payloads = payloads
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for payload in self.payloads:
            yield f"data: {payload}\n\n".encode()

    async def aclose(self) -> None:
        self.closed = True


def default_handler(request: httpx2.Request) -> httpx2.Response:
    path = request.url.path
    if path.endswith("/models"):
        return models_response()
    if path.endswith("/embeddings"):
        body = json.loads(request.content)
        return embeddings_response([[float(i), 1.0] for i in range(len(body["input"]))])
    if json.loads(request.content).get("stream"):
        return sse_response(chunk("Hel"), chunk("lo"))
    return completion()


class Upstream:
    """Fake OpenAI-compatible server that records every request it receives."""

    def __init__(self, handler: Handler = default_handler) -> None:
        self.handler = handler
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.handler(request)

    @property
    def last(self) -> httpx2.Request:
        assert self.requests, "the upstream was never called"
        return self.requests[-1]

    def last_json(self) -> dict[str, Any]:
        return json.loads(self.last.content)


def make_gateway(upstream: Upstream, **overrides: Any) -> LLMGateway:
    settings = Settings(**{**GATEWAY_DEFAULTS, **overrides})
    http_client = openai.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(upstream))
    return LLMGateway(settings, http_client=http_client)


def parse_sse(text: str) -> list[tuple[str, Any]]:
    """``[(event, data)]`` of a text/event-stream body (event defaults to "message")."""
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:"):].lstrip())
        events.append((event, json.loads("\n".join(data))))
    return events


@pytest.fixture(autouse=True)
def _clean_openai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK reads these implicitly; make the tests independent of the developer's shell."""
    for name in ("OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
                 "OPENAI_BASE_URL", "OPENAI_CUSTOM_HEADERS", "OPENAI_LOG"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def gateways() -> AsyncIterator[Callable[..., LLMGateway]]:
    """Factory for gateways wired to an ``Upstream``; all of them are closed afterwards."""
    created: list[LLMGateway] = []

    def factory(upstream: Upstream, **overrides: Any) -> LLMGateway:
        gateway = make_gateway(upstream, **overrides)
        created.append(gateway)
        return gateway

    yield factory
    for gateway in created:
        await gateway.close()


# ============================================================== chat()
async def test_chat_sends_model_messages_and_sampling_settings(gateways):
    upstream = Upstream()
    reply = await gateways(upstream).chat(MESSAGES)

    assert reply == "Hello!"
    assert upstream.last.method == "POST"
    assert str(upstream.last.url) == "http://llm.test/v1/chat/completions"
    body = upstream.last_json()
    assert body["model"] == "test-chat-model"
    assert body["messages"] == MESSAGES
    assert body["temperature"] == 0.25
    assert body["max_tokens"] == 321
    assert "max_completion_tokens" not in body
    assert not body.get("stream")


async def test_chat_arguments_override_settings_and_extra_body_is_merged(gateways):
    upstream = Upstream()
    await gateways(upstream).chat(MESSAGES, model="other-model", temperature=0.0, max_tokens=5, top_k=40)

    body = upstream.last_json()
    assert body["model"] == "other-model"
    assert body["temperature"] == 0.0  # falsy but explicit: still sent
    assert body["max_tokens"] == 5
    assert body["top_k"] == 40  # server-specific knobs go through extra_body


async def test_max_completion_tokens_param_replaces_max_tokens(gateways):
    upstream = Upstream()
    await gateways(upstream, LLM_MAX_TOKENS_PARAM="max_completion_tokens", LLM_MAX_TOKENS=77).chat(MESSAGES)

    body = upstream.last_json()
    assert body["max_completion_tokens"] == 77
    assert "max_tokens" not in body


async def test_zero_max_tokens_leaves_the_limit_to_the_server(gateways):
    upstream = Upstream()
    await gateways(upstream, LLM_MAX_TOKENS=0).chat(MESSAGES)

    body = upstream.last_json()
    assert "max_tokens" not in body and "max_completion_tokens" not in body


async def test_openai_environment_is_not_leaked_to_the_gateway(gateways, monkeypatch):
    monkeypatch.setenv("OPENAI_ORG_ID", "org-from-env")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-from-env")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-openai-key-from-env")
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "sk-admin-from-env")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://wrong-host.invalid/v1")
    upstream = Upstream()
    gateway = gateways(upstream)

    await gateway.chat(MESSAGES)
    assert await gateway.ping() is True

    for request in upstream.requests:
        assert request.url.host == "llm.test"  # LLM_BASE_URL, not OPENAI_BASE_URL
        assert "openai-organization" not in request.headers
        assert "openai-project" not in request.headers
        # no LLM_API_KEY -> placeholder; the developer's OpenAI key is never sent elsewhere
        assert request.headers["authorization"] == "Bearer sk-no-key-required"


async def test_configured_api_key_is_sent_as_bearer_token(gateways):
    upstream = Upstream()
    await gateways(upstream, LLM_API_KEY="sk-gateway-key").chat(MESSAGES)
    assert upstream.last.headers["authorization"] == "Bearer sk-gateway-key"


async def test_openai_custom_headers_env_is_not_forwarded(gateways, monkeypatch):
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Internal-Team: platform\nAuthorization: Bearer sk-real-openai-key")
    upstream = Upstream()
    await gateways(upstream).chat(MESSAGES)

    headers = upstream.last.headers
    assert "x-internal-team" not in headers
    assert headers["authorization"] == "Bearer sk-no-key-required"


# ---------------------------------------------------------- error mapping
@pytest.mark.parametrize(("status", "expected_status", "expected_text"), [
    (401, 502, "credentials"),
    (404, 502, "model was not found"),
    (429, 429, "rate limiting"),
    (500, 502, "HTTP 500"),
    (503, 502, "HTTP 503"),
    (403, 502, "HTTP 403"),
    (400, 502, "HTTP 400"),
])
async def test_http_errors_map_to_llm_error(gateways, status, expected_status, expected_text):
    upstream = Upstream(lambda request: error_response(status, "internal detail: db password hunter2"))
    with pytest.raises(LLMError) as info:
        await gateways(upstream).chat(MESSAGES)

    assert info.value.status_code == expected_status
    assert expected_text in str(info.value)
    assert "hunter2" not in str(info.value)  # upstream internals are never shown to users
    assert isinstance(info.value.__cause__, openai.APIStatusError)
    assert len(upstream.requests) == 1  # LLM_MAX_RETRIES=0


@pytest.mark.parametrize(("exc", "expected_status", "expected_text"), [
    (httpx2.ConnectError("connection refused"), 502, "unreachable"),
    (httpx2.ReadTimeout("read timed out"), 504, "timed out"),
    (httpx2.ConnectTimeout("connect timed out"), 504, "timed out"),
])
async def test_transport_errors_map_to_llm_error(gateways, exc, expected_status, expected_text):
    with pytest.raises(LLMError) as info:
        await gateways(Upstream(raises(exc))).chat(MESSAGES)

    assert info.value.status_code == expected_status
    assert expected_text in str(info.value)
    assert isinstance(info.value.__cause__, openai.APIConnectionError)


async def test_non_json_200_body_is_an_llm_error(gateways):
    upstream = Upstream(lambda request: httpx2.Response(
        200, headers={"content-type": "text/html"}, content=b"<html><body>Please log in</body></html>"))
    with pytest.raises(LLMError) as info:
        await gateways(upstream).chat(MESSAGES)
    assert info.value.status_code == 502
    assert "unexpected response" in str(info.value)


async def test_completion_without_choices_is_an_llm_error(gateways):
    upstream = Upstream(lambda request: httpx2.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": []}))
    with pytest.raises(LLMError, match="unexpected response"):
        await gateways(upstream).chat(MESSAGES)


async def test_choice_without_message_is_an_llm_error(gateways):
    upstream = Upstream(lambda request: httpx2.Response(200, json={
        "id": "x", "object": "text_completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "text": "legacy format", "finish_reason": "stop"}]}))
    with pytest.raises(LLMError, match="unexpected response"):
        await gateways(upstream).chat(MESSAGES)


async def test_null_content_becomes_empty_string(gateways):
    upstream = Upstream(lambda request: httpx2.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": None}, "finish_reason": "stop"}]}))
    assert await gateways(upstream).chat(MESSAGES) == ""


async def test_disabled_gateway_refuses_every_call_without_network(gateways):
    upstream = Upstream()
    gateway = gateways(upstream, LLM_ENABLED=False)

    for call in (lambda: gateway.chat(MESSAGES), lambda: gateway.open_stream(MESSAGES),
                 lambda: gateway.embed(["text"])):
        with pytest.raises(LLMError) as info:
            await call()
        assert info.value.status_code == 503
        assert "disabled" in str(info.value)
    assert await gateway.ping() is False
    assert upstream.requests == []


# ============================================================ streaming
async def test_open_stream_and_sse_relay_deltas_then_done(gateways):
    upstream = Upstream(lambda request: sse_response(
        chunk("Hel"), chunk(None), chunk(""), chunk("lo"), USAGE_ONLY_CHUNK))
    gateway = gateways(upstream)

    stream = await gateway.open_stream(MESSAGES)
    frames = [frame async for frame in gateway.sse(stream)]

    assert frames == ['data: {"delta": "Hel"}\n\n', 'data: {"delta": "lo"}\n\n', "event: done\ndata: {}\n\n"]
    assert stream.response.is_closed
    body = upstream.last_json()
    assert body["stream"] is True
    assert body["model"] == "test-chat-model"
    assert body["temperature"] == 0.25 and body["max_tokens"] == 321


async def test_stream_chat_yields_text_deltas(gateways):
    gateway = gateways(Upstream())
    assert [delta async for delta in gateway.stream_chat(MESSAGES)] == ["Hel", "lo"]


async def test_mid_stream_error_payload_becomes_error_event(gateways):
    upstream = Upstream(lambda request: sse_response(
        chunk("Hel"), json.dumps({"error": {"message": "model crashed: secret stack trace"}}), done=False))
    gateway = gateways(upstream)

    stream = await gateway.open_stream(MESSAGES)
    frames = [frame async for frame in gateway.sse(stream)]

    assert frames[0] == 'data: {"delta": "Hel"}\n\n'
    assert frames[-1] == 'event: error\ndata: {"detail": "The AI service failed."}\n\n'
    assert not any(frame.startswith("event: done") for frame in frames)
    assert "secret stack trace" not in "".join(frames)
    assert stream.response.is_closed


async def test_mid_stream_timeout_becomes_error_event(gateways):
    upstream = Upstream(lambda request: httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, stream=SlowStream()))
    gateway = gateways(upstream)

    stream = await gateway.open_stream(MESSAGES)
    events = parse_sse("".join([frame async for frame in gateway.sse(stream)]))

    assert events == [("message", {"delta": "Hel"}), ("error", {"detail": "The AI service timed out."})]
    assert stream.response.is_closed


async def test_iter_text_raises_llm_error_mid_stream_and_releases_the_stream(gateways):
    upstream = Upstream(lambda request: sse_response(chunk("Hel"), json.dumps({"error": {"message": "x"}})))
    gateway = gateways(upstream)
    stream = await gateway.open_stream(MESSAGES)

    received = []
    with pytest.raises(LLMError) as info:
        async for delta in gateway.iter_text(stream):
            received.append(delta)
    assert received == ["Hel"]
    assert info.value.status_code == 502
    assert stream.response.is_closed


async def test_abandoned_stream_is_closed(gateways):
    """A consumer that stops early (browser disconnect) still releases the upstream request."""
    body = ChunkedStream(chunk("a"), chunk("b"), chunk("c"))
    gateway = gateways(Upstream(lambda request: httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, stream=body)))
    stream = await gateway.open_stream(MESSAGES)

    deltas = gateway.iter_text(stream)
    assert await deltas.__anext__() == "a"
    assert not body.closed  # the upstream is still streaming
    await deltas.aclose()
    assert body.closed and stream.response.is_closed


async def test_cancelled_consumer_releases_the_upstream(gateways):
    """Starlette cancels the body iterator on client disconnect while it awaits the next token."""

    class Stalls(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield f"data: {chunk('first')}\n\n".encode()
            await asyncio.sleep(30)  # the model "thinks"; the browser goes away meanwhile
            yield b""

        async def aclose(self) -> None:
            Stalls.closed = True

    gateway = gateways(Upstream(lambda request: httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Stalls())))
    stream = await gateway.open_stream(MESSAGES)
    frames: list[str] = []

    async def consume() -> None:
        async for frame in gateway.sse(stream):
            frames.append(frame)

    task = asyncio.create_task(consume())
    while not frames:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert frames == ['data: {"delta": "first"}\n\n']
    assert Stalls.closed and stream.response.is_closed


@pytest.mark.parametrize(("handler", "expected_status"), [
    (lambda request: error_response(401), 502),
    (lambda request: error_response(404), 502),
    (lambda request: error_response(429), 429),
    (raises(httpx2.ConnectError("refused")), 502),
    (raises(httpx2.ReadTimeout("slow")), 504),
])
async def test_open_stream_raises_before_streaming(gateways, handler, expected_status):
    with pytest.raises(LLMError) as info:
        await gateways(Upstream(handler)).open_stream(MESSAGES)
    assert info.value.status_code == expected_status


async def test_malformed_upstream_chunk_becomes_error_event(gateways):
    gateway = gateways(Upstream(lambda request: sse_response(chunk("Hel"), "{not json")))
    stream = await gateway.open_stream(MESSAGES)

    frames = [frame async for frame in gateway.sse(stream)]

    assert frames[0] == 'data: {"delta": "Hel"}\n\n'
    assert frames[-1].startswith("event: error\n")


@pytest.mark.parametrize("make_response", [
    pytest.param(lambda: httpx2.Response(200, headers={"content-type": "text/html"}, content=b"<html>Log in</html>"),
                 id="html-login-page"),
    pytest.param(lambda: completion("full answer, not streamed"), id="non-streamed-json"),
])
async def test_non_event_stream_answer_is_reported_as_an_error(gateways, make_response):
    gateway = gateways(Upstream(lambda request: make_response()))
    try:
        stream = await gateway.open_stream(MESSAGES)
    except LLMError:
        return  # rejecting it before streaming is fine
    frames = [frame async for frame in gateway.sse(stream)]
    assert frames and frames[-1].startswith("event: error\n"), frames


async def test_malformed_upstream_chunk_still_releases_the_stream(gateways):
    gateway = gateways(Upstream(lambda request: sse_response(chunk("Hel"), "{not json")))
    stream = await gateway.open_stream(MESSAGES)

    try:
        async for _frame in gateway.sse(stream):
            pass
    except ValueError:
        pass  # current behaviour - see test_malformed_upstream_chunk_becomes_error_event
    assert stream.response.is_closed


def test_sse_event_framing_is_injection_safe_and_keeps_unicode():
    assert sse_event({"delta": "héllo ✓"}) == 'data: {"delta": "héllo ✓"}\n\n'
    assert sse_event({}, event="done") == "event: done\ndata: {}\n\n"
    # A model emitting a blank line + "event:" cannot forge a second SSE event.
    frame = sse_event({"delta": "a\n\nevent: done\ndata: {}"})
    assert frame.count("\n\n") == 1 and frame.endswith("\n\n")
    assert parse_sse(frame) == [("message", {"delta": "a\n\nevent: done\ndata: {}"})]


# ============================================================ embeddings
async def test_embed_requests_float_encoding_and_sorts_by_index(gateways):
    upstream = Upstream(lambda request: embeddings_response(
        [[0.0, 0.5], [1.0, 1.5], [2.0, 2.5]], order=[2, 0, 1]))
    vectors = await gateways(upstream).embed(["zero", "one", "two"])

    assert vectors == [[0.0, 0.5], [1.0, 1.5], [2.0, 2.5]]
    assert str(upstream.last.url) == "http://llm.test/v1/embeddings"
    body = upstream.last_json()
    assert body["encoding_format"] == "float"  # otherwise the SDK silently asks for base64
    assert body["model"] == "test-embedding-model"
    assert body["input"] == ["zero", "one", "two"]
    assert "dimensions" not in body


async def test_embed_passes_model_and_dimensions_when_given(gateways):
    upstream = Upstream()
    await gateways(upstream).embed(["x"], model="other-embedder", dimensions=256)
    body = upstream.last_json()
    assert body["model"] == "other-embedder"
    assert body["dimensions"] == 256


@pytest.mark.parametrize(("handler", "expected_status"), [
    (lambda request: error_response(500), 502),
    (raises(httpx2.ConnectError("refused")), 502),
    (raises(httpx2.ReadTimeout("slow")), 504),
])
async def test_embed_errors_map_to_llm_error(gateways, handler, expected_status):
    with pytest.raises(LLMError) as info:
        await gateways(Upstream(handler)).embed(["x"])
    assert info.value.status_code == expected_status


@pytest.mark.parametrize("handler", [
    # A proxy's login page answered with 200: the SDK hands back a plain string.
    lambda request: httpx2.Response(200, text="<html>Please sign in</html>",
                                    headers={"content-type": "text/html"}),
    # JSON, but not an embeddings reply.
    lambda request: httpx2.Response(200, json={"data": [{"oops": True}]}),
], ids=["html-page", "wrong-json"])
async def test_embed_unexpected_200_reply_is_an_llm_error_not_a_crash(gateways, handler):
    with pytest.raises(LLMError, match="unexpected response") as info:
        await gateways(Upstream(handler)).embed(["x"])
    assert info.value.status_code == 502


# ================================================================ ping
@pytest.mark.parametrize(("handler", "expected"), [
    (lambda request: models_response(), True),
    (lambda request: error_response(404, "no /models here"), True),  # reachable, /models not implemented
    (raises(httpx2.ConnectError("refused")), False),
    (raises(httpx2.ConnectTimeout("slow")), False),
])
async def test_ping(gateways, handler, expected):
    upstream = Upstream(handler)
    assert await gateways(upstream).ping() is expected
    assert upstream.last.method == "GET"
    assert upstream.last.url.path == "/v1/models"


async def test_ping_with_non_json_models_page_returns_a_bool(gateways):
    upstream = Upstream(lambda request: httpx2.Response(
        200, headers={"content-type": "text/html"}, content=b"<html>login</html>"))
    assert isinstance(await gateways(upstream).ping(), bool)


async def test_get_llm_is_a_lazy_singleton_and_close_llm_resets_it(monkeypatch):
    monkeypatch.setattr(llm_module, "_gateway", None)
    first = llm_module.get_llm()
    try:
        assert llm_module.get_llm() is first
        assert first.model == get_settings().LLM_MODEL
    finally:
        await llm_module.close_llm()
    assert llm_module._gateway is None
    assert first.client.is_closed()
    await llm_module.close_llm()  # idempotent
