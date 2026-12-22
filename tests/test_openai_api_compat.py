"""OpenAI-compatible API (/v1): Bearer API keys (no cookie, CSRF-exempt), models, chat completions with and
without streaming, elvin-agent memory, routing, validation, back-pressure, outages, stop sequences, per-key limit."""

from __future__ import annotations

import asyncio
import json

import pytest


def _key(name: str = "test") -> str:
    from app.db.session import get_sessionmaker
    from app.services.api_keys import create_key

    async def go() -> str:
        async with get_sessionmaker()() as db:
            _row, raw = await create_key(db, name)
            await db.commit()
            return raw

    return asyncio.run(go())


@pytest.fixture
def key(client) -> str:  # client: the app lifespan creates the tables
    return _key()


def auth(k: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {k}"}


def chat(client, k: str, **body):
    body.setdefault("model", "elvin-auto")
    body.setdefault("messages", [{"role": "user", "content": "Hello there"}])
    return client.post("/v1/chat/completions", json=body, headers=auth(k))


def sse_events(text: str) -> list:
    out = []
    for line in text.splitlines():
        if line.startswith("data: "):
            data = line[6:]
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def test_models_need_a_valid_key(client, key):
    r = client.get("/v1/models")
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_api_key"
    assert r.headers["www-authenticate"] == "Bearer"
    bad = client.get("/v1/models", headers=auth("elv_" + "x" * 43))
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_api_key"
    ok = client.get("/v1/models", headers=auth(key))
    assert ok.status_code == 200
    ids = [m["id"] for m in ok.json()["data"]]
    assert ids == ["elvin-agent", "elvin-auto", "gemma", "qwen-coder"] and ok.json()["object"] == "list"
    assert client.get("/v1/models/gemma", headers=auth(key)).json()["id"] == "gemma"
    assert client.get("/v1/models/gpt-9", headers=auth(key)).status_code == 404


def test_completion_without_stream(client, key, fake_llm):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.system import AiUsage

    fake_llm.reply = "Hi from the fake Gemma."
    r = chat(client, key)  # no CSRF header, no cookie: the bearer key is the credential
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion" and body["model"] == "elvin-auto"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hi from the fake Gemma."}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"]["prompt_tokens"] > 0 and body["usage"]["completion_tokens"] > 0
    assert r.headers["x-elvin-provider"] == "gateway" and r.headers["x-elvin-route"] == "general"

    async def usage() -> list:
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(AiUsage).where(AiUsage.kind == "api"))).scalars().all())

    rows = asyncio.run(usage())
    assert rows and rows[-1].model == "elvin-auto" and rows[-1].ok is True and rows[-1].provider == "gateway"


def test_completion_streaming(client, key, fake_llm):
    fake_llm.reply = "Streaming works across several chunks of text."
    r = chat(client, key, stream=True, stream_options={"include_usage": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = sse_events(r.text)
    assert events[-1] == "[DONE]"
    chunks = [e for e in events if e != "[DONE]"]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert content == "Streaming works across several chunks of text."
    assert any(c["choices"] and c["choices"][0]["finish_reason"] == "stop" for c in chunks)
    assert chunks[-1]["usage"]["completion_tokens"] > 0 and chunks[-1]["choices"] == []
    assert all(c["object"] == "chat.completion.chunk" and c["id"] == chunks[0]["id"] for c in chunks)


def test_elvin_agent_adds_memory(client, key, fake_llm):
    from app.services import memory

    asyncio.run(memory.remember("like", "Likes: Zanzibar spice tea every morning", dedupe=False))
    r = chat(client, key, model="elvin-agent", messages=[{"role": "user", "content": "What tea do I like to drink?"}])
    assert r.status_code == 200
    system = fake_llm.calls[-1][0]
    assert system["role"] == "system" and "Elvin Ace" in system["content"]
    assert "Zanzibar spice tea" in system["content"]
    auto = chat(client, key, model="elvin-auto", messages=[{"role": "user", "content": "What tea do I like to drink?"}])
    assert auto.status_code == 200 and fake_llm.calls[-1][0]["role"] == "user"  # no memory for elvin-auto


def test_model_routing(client, key, fake_llm):
    code = "Fix this python function:\n```python\ndef f(x): return x +\n```"
    routed = chat(client, key, model="elvin-auto", messages=[{"role": "user", "content": code}])
    assert routed.headers["x-elvin-route"] == "code"
    assert chat(client, key, model="gemma").headers["x-elvin-route"] == "general"
    assert chat(client, key, model="qwen-coder").headers["x-elvin-route"] == "code"
    r = chat(client, key, reasoning_effort="high")
    assert r.headers["x-elvin-effort"] == "high"


def test_request_validation(client, key, fake_llm):
    r = chat(client, key, model="gpt-4o")
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
    remote = [{"role": "user", "content": [{"type": "text", "text": "what is this?"},
                                           {"type": "image_url", "image_url": {"url": "http://169.254.169.254/x.png"}}]}]
    r = chat(client, key, messages=remote)
    assert r.status_code == 400 and r.json()["error"]["code"] == "remote_image_refused"
    png = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    inline = [{"role": "user", "content": [{"type": "text", "text": "what is this?"}, png]}]
    assert chat(client, key, messages=inline).status_code == 200
    assert chat(client, key, tools=[{"type": "function", "function": {"name": "x"}}]).status_code == 400
    assert chat(client, key, messages=[{"role": "tool", "content": "42"}]).status_code == 400
    assert chat(client, key, messages=[{"role": "system", "content": "only system"}]).status_code == 400
    assert chat(client, key, n=2).status_code == 400
    assert chat(client, key, messages=[]).status_code == 400
    raw = client.post("/v1/chat/completions", content=b"{not json",
                      headers={**auth(key), "Content-Type": "application/json"})
    assert raw.status_code == 400 and "error" in raw.json()


def test_queue_full_and_outage(client, key, fake_llm, monkeypatch):
    from app.core.config import get_settings
    from app.services import llm_router

    monkeypatch.setattr(get_settings(), "QUEUE_SEND_LIMIT", 0)
    r = chat(client, key)
    assert r.status_code == 429 and r.json()["error"]["code"] == "queue_full" and r.headers["retry-after"]
    monkeypatch.setattr(get_settings(), "QUEUE_SEND_LIMIT", 4)

    async def down(self, messages, **kwargs):
        raise llm_router.LLMUnavailable("No AI model could answer right now (gateway: circuit open)")
        yield ""  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(llm_router.LLMRouter, "stream", down)
    for stream in (False, True):
        r = chat(client, key, stream=stream)
        assert r.status_code == 503 and r.json()["error"]["code"] == "model_unavailable"


def test_stop_sequences(client, key, fake_llm):
    fake_llm.reply = "Hello there STOP and the rest is hidden"
    r = chat(client, key, stop=["STOP"])
    assert r.json()["choices"][0]["message"]["content"] == "Hello there "
    events = sse_events(chat(client, key, stop="STOP", stream=True).text)
    content = "".join(e["choices"][0]["delta"].get("content", "") for e in events if e != "[DONE]" and e["choices"])
    assert content == "Hello there "


def test_per_key_rate_limit_and_revocation(client, key, fake_llm, monkeypatch):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.system import ApiKey
    from app.routers import openai_api
    from app.services.api_keys import hash_key, revoke_key

    monkeypatch.setattr(openai_api, "OPENAI_RATE", "2/minute")
    assert [client.get("/v1/models", headers=auth(key)).status_code for _ in range(3)] == [200, 200, 429]
    other = _key("second")
    assert client.get("/v1/models", headers=auth(other)).status_code == 200  # limits are per key

    async def revoke() -> None:
        async with get_sessionmaker()() as db:
            row = (await db.execute(select(ApiKey).where(ApiKey.key_hash == hash_key(other)))).scalar_one()
            await revoke_key(db, row.id)
            await db.commit()

    asyncio.run(revoke())
    assert client.get("/v1/models", headers=auth(other)).status_code == 401
