"""Gemma 3's chat template refuses any chat whose roles do not alternate (HTTP 400 "Unable to generate parser for this
template" from llama-server). Live 2026-12-17: an approval leaves two assistant messages in a row, so every later
turn of that chat failed on the gateway, fell back to Docker Gemma (same template, same 400) and, after two such
turns, the circuit breaker sent every chat to Docker for minutes ("Falling back to Gemma (Docker fallback)")."""

from __future__ import annotations

import asyncio

import pytest

from app.services import llm_router
from app.services.llm_router import _text_of, alternate_roles

S = {"role": "system", "content": "Be brief."}
U = {"role": "user", "content": "Say OK."}
A = {"role": "assistant", "content": "OK."}


def valid(messages: list[dict]) -> bool:
    """The shape the probe of the live gateway accepted: [system], then user, assistant, user... starting with user."""
    rest = messages[1:] if messages and messages[0]["role"] == "system" else messages
    return bool(rest) and all(m["role"] == ("user" if i % 2 == 0 else "assistant") for i, m in enumerate(rest))


@pytest.mark.parametrize("shape", [
    [S, U],
    [S, {"role": "system", "content": "Extra."}, U],
    [S, U, U],
    [S, U, A, A, U],  # the approval case (chats 404 and 475, live)
    [S, A, U],
    [S, U, A, {"role": "system", "content": "Now say OK again."}],
    [S, U, A, U],
    [U, A, A],
    [S],
    [{"role": "tool", "content": "42"}, U],
])
def test_every_chat_is_sent_in_the_shape_gemma_accepts(shape):
    out = alternate_roles(shape)
    assert valid(out), out
    sent = " ".join(_text_of(m["content"]) for m in out)
    for m in shape:  # nothing the app wrote is dropped
        assert _text_of(m["content"]) in sent


def test_a_late_system_message_is_marked_as_the_apps_note():
    out = alternate_roles([S, U, A, {"role": "system", "content": "Now say OK again."}])
    assert out[-1] == {"role": "user", "content": "(Note from the app, not the user) Now say OK again."}


def test_pictures_stay_in_their_turn_when_turns_merge():
    pic = [{"type": "text", "text": "What is this?"},
           {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}]
    out = alternate_roles([S, U, {"role": "user", "content": pic}])
    assert out[1]["role"] == "user" and isinstance(out[1]["content"], list)
    assert out[1]["content"][0] == {"type": "text", "text": "Say OK."} and out[1]["content"][-1]["type"] == "image_url"


def test_the_request_body_carries_the_alternating_chat():
    router = llm_router.LLMRouter()
    body = router._body(router.providers["gateway"], [S, U, A, A, U], 50, 0.2, True, False)
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "user"]


def _stream_with(monkeypatch, refusal: str) -> tuple[list[str], llm_router.LLMRouter]:
    router = llm_router.LLMRouter()
    for name in router.providers:
        if name not in ("gateway", "docker_gemma", "docker_qwen"):
            monkeypatch.setattr(router.providers[name], "open_until", 10 ** 12)
    router.chains["general"] = ["gateway", "docker_gemma", "docker_qwen"]
    for name in ("gateway", "docker_gemma", "docker_qwen"):
        monkeypatch.setattr(router.providers[name], "enabled", True)
    monkeypatch.setattr(llm_router, "_gpu_lent_out", lambda: False)

    async def no_gpu(chain, log):
        return None

    monkeypatch.setattr(router, "_gpu_for_chat", no_gpu)
    contacted: list[str] = []

    async def ensure(p, log):
        contacted.append(p.name)
        raise RuntimeError(refusal if p.name != "docker_qwen" else "stop here")

    monkeypatch.setattr(router, "_ensure_managed", ensure)

    async def run():
        async for _ in router.stream([S, U], route="general"):
            pass

    for _ in range(3):  # three refused turns in a row used to open the breaker
        with pytest.raises(llm_router.LLMUnavailable):
            asyncio.run(run())
    return contacted, router


def test_a_refused_request_does_not_open_the_breaker_or_retry_the_same_model(monkeypatch):
    refusal = 'HTTP 400: {"error":{"code":400,"message":"Unable to generate parser for this template."}}'
    contacted, router = _stream_with(monkeypatch, refusal)
    gateway = router.providers["gateway"]
    assert gateway.available() and gateway.failures == 0 and "HTTP 400" in gateway.last_error
    assert "docker_gemma" not in contacted  # same template, same refusal: not loaded onto the GPU for nothing
    assert contacted.count("gateway") == 3  # still tried every turn: it is up, only this request was refused
    assert contacted[:2] == ["gateway", "docker_qwen"]  # another model family may still answer


def test_a_prompt_too_long_for_one_server_may_go_to_another(monkeypatch):
    refusal = 'HTTP 400: {"error":{"message":"request (9000 tokens) exceeds the available context size (8192 tokens)"}}'
    contacted, router = _stream_with(monkeypatch, refusal)
    assert contacted[:3] == ["gateway", "docker_gemma", "docker_qwen"]
    assert router.providers["gateway"].available()


SLIDES = {"type": "object", "properties": {"slides": {"type": "array", "maxItems": 3, "items": {
    "type": "object", "properties": {"title": {"type": "string", "maxLength": 20},
                                     "left": {"type": "array", "items": {"type": "string", "maxLength": 300},
                                              "maxItems": 8}}}}}}


def test_one_value_where_a_list_is_expected_becomes_a_list():
    """Live: a deck was refused because slide 6 had "left": "Ground Shaking: Most immediate effect." (a string)."""
    from app.services.llm_router import coerce_to_schema

    out = coerce_to_schema({"slides": [{"title": "Effects", "left": "Ground Shaking: Most immediate effect."}]},
                           SLIDES)
    assert out["slides"][0]["left"] == ["Ground Shaking: Most immediate effect."]
    lines = coerce_to_schema({"slides": [{"title": "T", "left": "- one\n- two\n\n* three"}]}, SLIDES)
    assert lines["slides"][0]["left"] == ["one", "two", "three"]


def test_lists_and_text_over_their_limits_are_trimmed_not_refused():
    from app.services.llm_router import coerce_to_schema

    out = coerce_to_schema({"slides": [{"title": "A very long slide title indeed", "left": [str(i) for i in range(12)]}]
                            * 5}, SLIDES)
    assert len(out["slides"]) == 3 and len(out["slides"][0]["left"]) == 8
    assert len(out["slides"][0]["title"]) == 20 and out["slides"][0]["title"].endswith("\u2026")
