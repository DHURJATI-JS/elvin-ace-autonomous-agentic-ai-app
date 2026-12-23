"""Smart LLM routing with failover. Gateway Gemma is PRIMARY; Docker Model Runner Gemma is the fallback.

Chains (first healthy provider wins; failover happens before the first token):
    general     gateway(gemma) -> docker gemma -> claude (only if ANTHROPIC_API_KEY)
    code        docker qwen3-coder -> gateway(gemma) -> docker gemma -> claude
    code_heavy  GPU qwen3-coder (managed, GPU hand-over) -> docker qwen -> gateway -> docker gemma
    vision      gateway(gemma 3 vision) -> claude
Each provider has a circuit breaker (2 failures -> open with exponential cool-down), its own concurrency slots,
and usage/latency rows (ai_usage) for the System page. Effort (low/medium/high/max) sets the token budget;
CPU-only models are capped at "medium" and the caller is told.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import regex as re

from app.core.config import env, get_settings
from app.db.session import get_sessionmaker
from app.models.system import AiUsage
from app.services.bg import spawn

logger = logging.getLogger(__name__)
#: numbers for the requests to the gateway's Gemma that a GPU hand-over waits for (:meth:`LLMRouter._at_work`)
_GATEWAY_WORK = itertools.count(1)

EFFORT_TOKENS = {"low": 700, "medium": 1400, "high": 2400, "max": 3600}
EFFORT_TEMPERATURE = {"low": 0.4, "medium": 0.6, "high": 0.7, "max": 0.7}
EFFORTS = tuple(EFFORT_TOKENS)

#: Free memory (GB) before a Docker model may be loaded: its weights and the long context Docker gives it. The code
#: model was loaded with 8 GB free, took 25 and the graphics card, and every answer needed minutes (training,
#: 2026-12-20). ``DMR_QWEN_FREE_GB`` / ``DMR_GEMMA_FREE_GB`` in .env change it; 0 = never check.
DOCKER_NEEDS_GB: dict[str, float] = {"docker_qwen": env("DMR_QWEN_FREE_GB", 28.0, float),
                                     "docker_gemma": env("DMR_GEMMA_FREE_GB", 6.0, float)}


async def _docker_has_room(p: Any) -> bool:
    """Is there room to load this Docker model, or is it loaded already?"""
    need = DOCKER_NEEDS_GB.get(p.name, 0.0)
    if need <= 0 or get_settings().is_test:  # the tests' answers must not depend on the memory of the PC they run on
        return True
    import psutil

    if psutil.virtual_memory().available >= need * 2**30:
        return True
    from app.services.model_manager import dmr_ps

    name = p.model.rsplit("/", 1)[-1].lower()
    return any(name in str(row.get("model") or row.get("name") or "").lower() for row in await dmr_ps())


def _gpu_lent_out() -> bool:
    """Has this app handed the gateway's GPU to one of its exclusive models (FLUX, ACE-Step, GPU Qwen)?"""
    try:
        from app.services.model_manager import get_manager

        mgr = get_manager()
        # gpu_owner is set BEFORE the gateway is asked to release: the gateway stops Gemma (503) a moment before
        # gpu_released turns true, and a reply caught in that gap loaded the Docker Gemma next to FLUX.
        return bool(mgr.gpu_released or mgr.gpu_owner or mgr.exclusive_active())
    except Exception:  # noqa: BLE001 - never block an answer on GPU bookkeeping
        return False


_SCALARS = {"integer", "number", "string", "boolean", "null"}


def _allows_null(schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    if kind is None:
        options = schema.get("anyOf") or schema.get("oneOf")
        return not options or any(isinstance(o, dict) and _allows_null(o) for o in options)
    return kind == "null" or (isinstance(kind, list) and "null" in kind)


def coerce_to_schema(value: Any, schema: dict[str, Any], _depth: int = 0) -> Any:
    """Fix the small, unambiguous slips a model makes against a JSON schema before validating: a scalar wrapped in a
    one-element list (``"days": [11]`` - the live stress run's trip plan failed on exactly that), a number sent as a
    string ("3") where only a number is allowed, a number where only text is allowed, or an optional field set to
    null. Anything else is left for jsonschema to reject (and the one repair round to fix)."""
    if _depth > 12 or not isinstance(schema, dict):
        return value
    kind = schema.get("type")
    kinds = set(kind) if isinstance(kind, list) else ({kind} if isinstance(kind, str) else set())
    if kinds and kinds <= _SCALARS and isinstance(value, list) and value \
            and not any(isinstance(v, (list, dict)) for v in value):
        if len(value) == 1:
            value = value[0]
        elif "string" in kinds:  # "source": [1, 3] where one value is expected (a trip plan failed on it)
            value = ", ".join(str(v) for v in value)
        elif kinds & {"integer", "number"} and all(isinstance(v, (int, float)) for v in value):
            value = value[0]
    items = schema.get("items") if isinstance(schema.get("items"), dict) else None
    if "array" in kinds and value is not None and not isinstance(value, list) and items is not None:
        # one value where a list is expected - "left": "Ground Shaking: Most immediate effect." for a slide's bullet
        # list (live: the whole deck was refused). Text with one item per line becomes those items.
        item_kinds = items.get("type")
        if isinstance(value, str) and item_kinds in ("string", ["string"]) and "\n" in value.strip():
            value = [line.strip(" \t-*\u2022") for line in value.splitlines() if line.strip(" \t-*\u2022")]
        else:
            value = [value]
    if isinstance(value, list) and items is not None and items.get("type") == "array" and value \
            and all(isinstance(v, dict) for v in value):
        # a table as objects - [{"Item": "Rent", "Cost": 50}, ...] - where rows of cells are expected
        header = list(dict.fromkeys(k for row in value for k in row))
        value = [header, *[[row.get(k) for k in header] for row in value]]
    if kinds and "string" not in kinds and isinstance(value, str) and kinds & {"integer", "number"}:
        text = value.strip().replace(",", "")
        try:
            number = float(text)
        except ValueError:
            return value
        if "integer" in kinds and number.is_integer():
            return int(number)
        return number if "number" in kinds else value
    if kinds == {"string"} and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        closed = schema.get("additionalProperties") is False
        out: dict[str, Any] = {}
        for k, v in value.items():
            sub = props.get(k)
            if sub is None and closed:
                continue  # a field the schema does not have
            if v is None and isinstance(sub, dict) and k not in required and not _allows_null(sub):
                continue  # an optional field set to null means "not given" (a sheet was lost over color_scale: null)
            if isinstance(sub, dict) and k not in required and isinstance(sub.get("enum"), list) \
                    and v not in sub["enum"]:
                continue  # an optional value outside its list ("source_kind": "manual")
            out[k] = coerce_to_schema(v, sub, _depth + 1) if isinstance(sub, dict) else v
        return out
    if isinstance(value, list) and isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
        value = value[: schema["maxItems"]]  # 10 bullets where 8 fit: the first 8, not a refused document
    if isinstance(value, str) and isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"] > 1:
        value = value[: schema["maxLength"] - 1].rstrip() + "\u2026"
    if isinstance(value, list) and items is not None:
        return [coerce_to_schema(v, items, _depth + 1) for v in value]
    return value


class LLMUnavailable(RuntimeError):
    """No provider in the chain could answer."""


# ------------------------------------------------------------------------------------------ chat shape
#: "This request is wrong", not "the server is down": never opens the circuit breaker (live 2026-12-17: Gemma refused
#: a chat whose roles did not alternate, the breaker opened after two such turns and every chat went to Docker).
_REQUEST_ERROR = re.compile(r"^HTTP (?:400|413|422)\b")
_CONTEXT_ERROR = re.compile(r"(?i)context (?:size|length|window)|too many tokens|maximum context")
_NOTE = "(Note from the app, not the user) "


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content
                         if isinstance(part, dict) and part.get("type") == "text")
    return "" if content is None else str(content)


def _merged(a: Any, b: Any) -> Any:
    if isinstance(a, str) and isinstance(b, str):
        return f"{a}\n\n{b}" if a and b else (a or b)

    def parts(value: Any) -> list[Any]:
        if isinstance(value, list):
            return list(value)
        return [{"type": "text", "text": str(value)}] if value else []

    return [*parts(a), *parts(b)]


def alternate_roles(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The chat in the shape strict chat templates accept (Gemma 3 refuses anything else with HTTP 400): at most one
    system message first, then turns alternating user / assistant / user..., starting with the user.

    * leading system messages become one; a later system message becomes a note in the user's turn;
    * consecutive messages of one role are merged (an approval leaves two assistant messages in a row - live, every
      later turn of those chats failed);
    * an opening assistant message is kept as context in the system prompt.
    Content is never dropped and pictures stay in their turn."""
    system: list[str] = []
    turns: list[dict[str, Any]] = []
    for m in messages:
        role, content = m.get("role"), m.get("content")
        if role == "system":
            if not turns:
                if text := _text_of(content).strip():
                    system.append(text)
                continue
            role = "user"
            content = _NOTE + content if isinstance(content, str) else \
                _merged([{"type": "text", "text": _NOTE.strip()}], content)
        elif role not in ("user", "assistant"):
            role = "user"  # a tool / function result is data for the next turn
        if turns and turns[-1]["role"] == role:
            turns[-1] = {**turns[-1], "content": _merged(turns[-1]["content"], content)}
        else:
            turns.append({**m, "role": role, "content": content})
    while turns and turns[0]["role"] == "assistant":
        said = _text_of(turns.pop(0)["content"]).strip()
        if said:
            system.append("Earlier in this conversation you (the assistant) said:\n" + said)
    if not turns and system:  # only instructions: they are the request
        return [{"role": "user", "content": "\n\n".join(system)}]
    out: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system)}] if system else []
    return out + turns


def _family(p: Any) -> str:
    """Providers running the same model family share a chat template: a request one of them refused as malformed,
    another refuses the same way (gateway Gemma -> Docker Gemma, live)."""
    ident = f"{p.name} {p.model}".lower()
    return next((fam for fam in ("gemma", "qwen", "claude", "llama", "mistral", "phi") if fam in ident), p.name)


class StreamBroken(RuntimeError):
    def __init__(self, partial: str, provider: str, cause: str) -> None:
        super().__init__(f"{provider} stopped mid-answer: {cause}")
        self.partial = partial
        self.provider = provider


@dataclass
class Provider:
    name: str
    label: str
    base_url: str
    api_key: str
    model: str
    kind: str = "openai"  # openai | anthropic
    cpu: bool = False
    vision: bool = False
    slots: int = 2
    context: int = 8192
    ttft_timeout: float = 90.0
    managed: str | None = None  # model_manager runtime that must be running first
    enabled: bool = True
    # breaker
    failures: int = 0
    open_until: float = 0.0
    last_error: str = ""
    last_ok: float = 0.0
    last_latency_ms: int | None = None
    sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))

    def available(self) -> bool:
        return self.enabled and time.monotonic() >= self.open_until

    def ok(self, latency_ms: int) -> None:
        self.failures = 0
        self.open_until = 0.0
        self.last_ok = time.time()
        self.last_latency_ms = latency_ms

    def fail(self, error: str) -> None:
        self.failures += 1
        self.last_error = error[:300]
        if self.failures >= 2:
            self.open_until = time.monotonic() + min(300.0, 15.0 * (2 ** (self.failures - 2)))

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "model": self.model, "cpu": self.cpu, "vision": self.vision,
                "enabled": self.enabled, "available": self.available(), "failures": self.failures,
                "last_error": self.last_error, "last_ok": self.last_ok, "latency_ms": self.last_latency_ms,
                "open_for_s": max(0, round(self.open_until - time.monotonic())), "base_url": self.base_url}


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    latency_ms: int
    fallback: bool = False
    effort: str = "medium"
    capped: bool = False


def _secret(value: Any) -> str:
    return value.get_secret_value() if value else ""


class LLMRouter:
    def __init__(self) -> None:
        s = get_settings()
        self.providers: dict[str, Provider] = {}
        self._add(Provider("gateway", "Gemma (gateway)", s.GATEWAY_BASE_URL.rstrip("/"), _secret(s.GATEWAY_API_KEY),
                           s.GATEWAY_MODEL, vision=s.GATEWAY_VISION, slots=max(1, s.GATEWAY_SLOTS),
                           context=s.GATEWAY_CONTEXT_TOKENS, ttft_timeout=120))
        self._add(Provider("docker_gemma", "Gemma (Docker fallback)", s.DMR_BASE_URL.rstrip("/"), "", s.DMR_GEMMA_MODEL,
                           cpu=True, slots=1, context=s.DMR_CONTEXT_TOKENS, ttft_timeout=180))
        self._add(Provider("docker_qwen", "Qwen3-Coder 30B (Docker)", s.DMR_BASE_URL.rstrip("/"), "",
                           s.DMR_QWEN_MODEL, cpu=True, slots=1, context=s.DMR_CONTEXT_TOKENS, ttft_timeout=240))
        self._add(Provider("gpu_qwen", "Qwen3-Coder 30B (GPU)", f"http://127.0.0.1:{s.QWEN_GPU_PORT}/v1", "",
                           "qwen-coder", slots=1, context=s.QWEN_GPU_CTX, ttft_timeout=240, managed="qwen_gpu",
                           enabled=bool(s.QWEN_GPU_ENABLED and s.QWEN_GPU_MODEL_PATH)))
        self._add(Provider("claude", "Claude (cloud, optional)", "https://api.anthropic.com",
                           _secret(s.ANTHROPIC_API_KEY),
                           s.ANTHROPIC_MODEL, kind="anthropic", vision=True, slots=4, context=100000, ttft_timeout=60,
                           enabled=bool(s.ANTHROPIC_API_KEY)))
        self.chains: dict[str, list[str]] = {
            "general": ["gateway", "docker_gemma", "claude"],
            "code": ["docker_qwen", "gateway", "docker_gemma", "claude"],
            # Code questions in chat: Qwen3-Coder 30B on the whole GPU (the user's choice, 2026-12-17). Gemma steps
            # aside for it (a 10-30 s swap; 88-97 tokens/s), and Gemma answers if it cannot run. Never the Docker
            # Qwen first: Docker Model Runner runs on the GPU here without a hand-over (28 GB next to Gemma).
            "chat_code": ["gpu_qwen", "gateway", "docker_qwen", "docker_gemma", "claude"],
            "code_heavy": ["gpu_qwen", "docker_qwen", "gateway", "docker_gemma", "claude"],
            "vision": ["gateway", "claude"],
            "fast": ["gateway", "docker_gemma"],
        }
        self.gemma_source = "auto"  # auto | docker (System page switch)
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=8.0), trust_env=False)

    def _add(self, p: Provider) -> None:
        p.sem = asyncio.Semaphore(p.slots)
        self.providers[p.name] = p

    def chain(self, route: str, *, images: bool = False) -> list[Provider]:
        names = self.chains["vision"] if images else self.chains.get(route, self.chains["general"])
        if self.gemma_source == "docker" and not images:
            names = [n for n in names if n != "gateway"]
        return [self.providers[n] for n in names if n in self.providers and self.providers[n].enabled]

    async def _gpu_for_chat(self, chain: list[Provider], log: Callable[[str], Any] | None) -> None:
        """The gateway's Gemma is away only because *we* gave the GPU to an idle image/music model: take it back
        first (chat has priority), so the answer does not fall into offline mode right after a media step."""
        gateway = chain[0] if chain and chain[0].name == "gateway" else None
        if gateway is None:  # another model comes first (e.g. Qwen for the coding agent): never take the GPU back
            return
        try:
            from app.services.model_manager import get_manager

            mgr = get_manager()
            if mgr.gpu_released and mgr.exclusive_busy():
                # An image / music job has the GPU: wait for it rather than loading the Docker Gemma onto the same GPU
                if log:
                    await _maybe_await(log("Another job is using the GPU right now - waiting for it to finish…"))
                await mgr.wait_exclusive_idle()
            if await mgr.yield_gpu_for_llm():
                gateway.failures = 0  # it was away because of our own hand-over, not broken
                gateway.open_until = 0.0
                if log:
                    await _maybe_await(log("The GPU went back to Gemma for this answer"))
            if mgr.gateway_warming() and await mgr.refresh_gateway_model() is False:  # loading after the hand-back
                if log:
                    await _maybe_await(log("Waiting for Gemma to finish loading…"))
                if await mgr.wait_gateway_model():
                    gateway.failures = 0  # its 503s while loading were no fault
                    gateway.open_until = 0.0
            elif not gateway.available() and await mgr.refresh_gateway_model() is True:
                # The breaker opened on 503s while Gemma loaded; it answers again: use it rather than load the Docker
                # fallback onto the GPU next to it (the soak test saw that fallback loaded and unloaded three times).
                gateway.failures = 0
                gateway.open_until = 0.0
        except Exception:  # never block an answer on GPU bookkeeping
            logger.debug("giving the GPU back for a chat answer failed", exc_info=True)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def estimate_tokens(text: str) -> int:
        return int(len(text) / 3.6) + 4

    def budget(self, route: str = "general") -> int:
        first = next(iter(self.chain(route)), None)
        return first.context if first else 8192

    def _effort(self, p: Provider, effort: str) -> tuple[str, bool]:
        effort = effort if effort in EFFORT_TOKENS else "medium"
        if p.cpu and effort in ("high", "max"):
            return "medium", True
        return effort, False

    async def _record(self, p: Provider, route: str, ok: bool, latency_ms: int, *, ttft_ms: int | None = None,
                      tokens_in: int = 0, tokens_out: int = 0, error: str | None = None, kind: str = "chat") -> None:
        try:
            async with get_sessionmaker()() as db:
                db.add(AiUsage(provider=p.name, model=p.model[:120], route=route[:16], ok=ok, latency_ms=latency_ms,
                               ttft_ms=ttft_ms, tokens_in=tokens_in, tokens_out=tokens_out, kind=kind,
                               error=(error or None) and error[:300]))
                await db.commit()
        except Exception:
            logger.debug("usage record failed", exc_info=True)

    def _headers(self, p: Provider) -> dict[str, str]:
        if p.kind == "anthropic":
            return {"x-api-key": p.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        headers = {"content-type": "application/json"}
        if p.api_key:
            headers["authorization"] = f"Bearer {p.api_key}"
        return headers

    def _body(self, p: Provider, messages: Sequence[dict[str, Any]], max_tokens: int, temperature: float,
              stream: bool, json_mode: bool) -> dict[str, Any]:
        shaped = alternate_roles(messages)
        if p.kind == "anthropic":
            system = "\n\n".join(_text_of(m["content"]) for m in shaped if m["role"] == "system")
            msgs = [m for m in shaped if m["role"] != "system"]
            body: dict[str, Any] = {"model": p.model, "max_tokens": max_tokens, "messages": msgs, "stream": stream}
            if system:
                body["system"] = system
            return body
        body = {"model": p.model, "messages": shaped, "max_tokens": max_tokens, "temperature": temperature,
                "stream": stream}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def _url(self, p: Provider) -> str:
        return f"{p.base_url}/v1/messages" if p.kind == "anthropic" else f"{p.base_url}/chat/completions"

    async def _ensure_managed(self, p: Provider, log: Callable[[str], Any] | None) -> None:
        if not p.managed:
            return
        from app.services.model_manager import get_manager

        if log:
            await _maybe_await(log(f"Loading {p.label} (GPU hand-over)…"))
        rt = await get_manager().ensure(p.managed)
        if log and rt.gpu == "exclusive" and not rt.holds_gpu:
            await _maybe_await(log("The GPU could not be freed, so the code model runs on the processor (slower)"))
        # The managed server is started with its own random key (model_manager): send that one. Without it every
        # call got HTTP 401 and the GPU was handed over and back for nothing (found live, 2026-12-17).
        p.api_key = rt.key or p.api_key

    @contextlib.contextmanager
    def _at_work(self, p: Provider) -> Iterator[None]:
        """A request to a model this app runs itself counts as work in progress until its answer is complete, so nothing
        takes the GPU away from it. Found live (2026-12-20): a chat message stopped Qwen one second after it had loaded,
        in the middle of the coding agent's first answer, and the model was loaded all over again. A request to the
        gateway's Gemma is counted too: a GPU hand-over lets it finish (model_manager._wait_gateway_answers)."""
        from app.services.model_manager import get_manager

        mgr = get_manager()
        rt = mgr.runtimes.get(p.managed) if p.managed else None
        if rt is None:
            if p.name != "gateway":
                yield
                return
            token = next(_GATEWAY_WORK)
            mgr.gateway_work.add(token)
            try:
                yield
            finally:
                mgr.gateway_work.discard(token)
            return
        rt.inflight += 1
        try:
            yield
        finally:
            rt.inflight -= 1
            rt.last_used = time.monotonic()

    # ------------------------------------------------------------------ streaming
    async def stream(self, messages: Sequence[dict[str, Any]], *, route: str = "general", effort: str = "medium",
                     max_tokens: int | None = None, temperature: float | None = None, json_mode: bool = False,
                     on_provider: Callable[[LLMResult], Any] | None = None,
                     log: Callable[[str], Any] | None = None, _retrying: bool = False) -> AsyncIterator[str]:
        images = _has_images(messages)
        errors: list[str] = []
        chain = self.chain(route, images=images)
        await self._gpu_for_chat(chain, log)
        skipped_for_gpu = False
        gateway_loading = False
        refused: set[str] = set()  # model families that refused THIS request as malformed
        for index, p in enumerate(chain):
            if not p.available():
                errors.append(f"{p.name}: circuit open")
                continue
            if _family(p) in refused:
                errors.append(f"{p.name}: skipped - the same model refused this request")
                continue
            if p.name.startswith("docker_") and (gateway_loading or _gpu_lent_out()):
                # The GPU is lent to an image / music / GPU-code model, or the gateway's Gemma is (re)loading: Docker
                # Model Runner would load onto the same GPU next to it (AI soak test: 28 GB on a 16 GB card, replies
                # at 2 tokens/s). Wait for the GPU / Gemma instead (below).
                errors.append(f"{p.name}: skipped while the GPU is lent out")
                skipped_for_gpu = True
                continue
            if p.name in DOCKER_NEEDS_GB and not await _docker_has_room(p):
                errors.append(f"{p.name}: not enough free memory to load it")
                if log and index + 1 < len(chain):
                    await _maybe_await(log(f"{p.label} does not fit into the free memory - "
                                           f"{chain[index + 1].label} answers instead"))
                continue
            if route == "chat_code" and p.managed and p.sem.locked() and not _gpu_lent_out() and index + 1 < len(chain):
                # it writes for the coding agent on the processor: a one-line question waited 402 s for its turn while
                # Gemma had nothing to do (training, 2026-12-20)
                errors.append(f"{p.name}: busy with another task")
                if log:
                    await _maybe_await(log("The code model is busy with a coding task - Gemma answers this question"))
                continue
            eff, capped = self._effort(p, effort)
            tokens = max_tokens or EFFORT_TOKENS[eff]
            temp = EFFORT_TEMPERATURE[eff] if temperature is None else temperature
            started = time.monotonic()
            got_first = False
            out: list[str] = []
            try:
                await self._ensure_managed(p, log)
                if p.name.startswith("docker_"):
                    _touch_dmr(p.model)
                with self._at_work(p):  # right after loading, before anything is awaited
                    if index > 0 and log:
                        await _maybe_await(log(f"Falling back to {p.label}"))
                    async with p.sem, self._client.stream(
                            "POST", self._url(p), headers=self._headers(p),
                            json=self._body(p, messages, tokens, temp, True, json_mode)) as resp:
                        if resp.status_code >= 400:
                            text = (await resp.aread()).decode("utf-8", "replace")[:300]
                            raise RuntimeError(f"HTTP {resp.status_code}: {text}")
                        lines = resp.aiter_lines()
                        while True:
                            timeout = p.ttft_timeout if not got_first else 120.0
                            try:
                                line = await asyncio.wait_for(lines.__anext__(), timeout=timeout)
                            except StopAsyncIteration:
                                break
                            piece = _parse_sse_line(p, line)
                            if piece is None:
                                continue
                            if piece == "[DONE]":
                                break
                            if not got_first:
                                got_first = True
                                ttft = int((time.monotonic() - started) * 1000)
                                if on_provider:
                                    await _maybe_await(on_provider(LLMResult("", p.name, p.model, ttft, index > 0,
                                                                             eff, capped)))
                            out.append(piece)
                            yield piece
                latency = int((time.monotonic() - started) * 1000)
                p.ok(latency)
                if p.name.startswith("docker_"):
                    _touch_dmr(p.model)
                spawn(self._record(p, route, True, latency, tokens_in=self.estimate_tokens(
                    json.dumps(messages, default=str)[:20000]), tokens_out=self.estimate_tokens("".join(out))))
                if not got_first:
                    raise RuntimeError("empty answer")
                return
            except (TimeoutError, httpx.HTTPError, RuntimeError, OSError) as exc:
                latency = int((time.monotonic() - started) * 1000)
                msg = f"{type(exc).__name__}: {exc}"[:300]
                if _REQUEST_ERROR.match(str(exc)):
                    # the server answered: it is up, the request was refused. No breaker (two refusals used to send
                    # every chat to Docker for minutes) and no retry on the same model family - unless the prompt
                    # was only too long for this server's context, which another server may have room for.
                    p.last_error = msg
                    if not _CONTEXT_ERROR.search(str(exc)):
                        refused.add(_family(p))
                else:
                    p.fail(msg)
                spawn(self._record(p, route, False, latency, error=msg))
                if got_first:
                    raise StreamBroken("".join(out), p.name, msg) from exc
                errors.append(f"{p.name}: {msg}")
                logger.warning("LLM %s failed: %s", p.name, msg)
                if "HTTP 401" in msg or "HTTP 403" in msg:
                    # a key / configuration problem: retrying it soon only repeats it (for a GPU model, with another
                    # hand-over of the gateway's GPU each time) - skip it for 10 minutes
                    p.open_until = time.monotonic() + 600
                if p.name == "gateway" and "No model server" in msg:
                    gateway_loading = True  # its model is (re)starting: wait for it rather than load Docker's copy
                continue
        if skipped_for_gpu and not _retrying:
            if log:
                await _maybe_await(log("Waiting for Gemma (its model is loading or the GPU is lent out)…"))
            waited = False
            try:
                from app.services.model_manager import get_manager

                mgr = get_manager()
                await mgr.wait_exclusive_idle(300.0)
                await mgr.yield_gpu_for_llm()
                await mgr.wait_gateway_model(120.0)
                waited = True
            except Exception:  # GPU bookkeeping never turns "no model" into a crash
                logger.debug("waiting for the GPU / Gemma failed", exc_info=True)
            if waited:
                gateway = self.providers.get("gateway")
                if gateway is not None:
                    gateway.failures, gateway.open_until = 0, 0.0
                async for piece in self.stream(messages, route=route, effort=effort, max_tokens=max_tokens,
                                               temperature=temperature, json_mode=json_mode, on_provider=on_provider,
                                               log=log, _retrying=True):
                    yield piece
                return
        raise LLMUnavailable("No AI model could answer right now (" + "; ".join(errors) + ")")

    async def chat(self, messages: Sequence[dict[str, Any]], *, route: str = "general", effort: str = "medium",
                   max_tokens: int | None = None, temperature: float | None = None, json_mode: bool = False,
                   log: Callable[[str], Any] | None = None) -> LLMResult:
        """The whole answer at once. A stream that broke in the middle is asked for once more: nobody saw its first
        half (the gateway closed the connection mid-answer and the trip planner crashed; training, 2026-12-22)."""
        info: dict[str, Any] = {}

        def remember(res: LLMResult) -> None:
            info["res"] = res

        started = time.monotonic()
        parts: list[str] = []
        for again in (False, True):
            parts.clear()
            try:
                async for piece in self.stream(messages, route=route, effort=effort, max_tokens=max_tokens,
                                               temperature=temperature, json_mode=json_mode, on_provider=remember,
                                               log=log):
                    parts.append(piece)
                break
            except StreamBroken as exc:
                if again:
                    raise
                logger.warning("%s - asking once more", exc)
        res: LLMResult = info.get("res") or LLMResult("", "?", "?", 0)
        res.text = "".join(parts)
        res.latency_ms = int((time.monotonic() - started) * 1000)
        return res

    async def json(self, messages: Sequence[dict[str, Any]], *, schema: dict[str, Any] | None = None,
                   route: str = "general", effort: str = "medium", retries: int = 1, max_tokens: int | None = None,
                   log: Callable[[str], Any] | None = None,
                   fix: Callable[[Any], Any] | None = None) -> dict[str, Any]:
        """Ask for strict JSON; extract, tidy (``coerce_to_schema``, then the caller's ``fix``), validate (jsonschema)
        and repair once if needed."""
        import jsonschema

        convo = list(messages)
        last_error = ""
        for attempt in range(retries + 1):
            res = await self.chat(convo, route=route, effort=effort, max_tokens=max_tokens, temperature=0.2,
                                  json_mode=False, log=log)
            try:
                data = extract_json(res.text)
                if fix is not None:
                    data = fix(data)
                if schema:
                    data = coerce_to_schema(data, schema)
                    jsonschema.validate(data, schema)
                if isinstance(data, dict):
                    data.setdefault("_provider", res.provider)
                return data
            except (ValueError, jsonschema.ValidationError) as exc:
                last_error = str(exc)[:400]
                if attempt < retries:
                    convo = [*list(messages), {"role": "assistant", "content": res.text[:4000]},
                             {"role": "user", "content": "Your answer was not valid JSON for the required schema "
                              f"({last_error}). Reply again with ONLY the corrected JSON object, no prose."}]
        raise ValueError(f"model did not return valid JSON: {last_error}")

    # ------------------------------------------------------------------ health
    async def probe(self, name: str) -> dict[str, Any]:
        p = self.providers[name]
        if not p.enabled:
            return {"name": name, "ok": False, "detail": "disabled"}
        url = f"{p.base_url}/models" if p.kind == "openai" else "https://api.anthropic.com/v1/models"
        started = time.monotonic()
        try:
            r = await self._client.get(url, headers=self._headers(p), timeout=6.0)
            ok = r.status_code < 400
            detail = "" if ok else f"HTTP {r.status_code}"
        except (httpx.HTTPError, OSError) as exc:
            ok, detail = False, type(exc).__name__
        latency = int((time.monotonic() - started) * 1000)
        if ok:
            p.last_latency_ms = latency
            if p.failures and time.monotonic() >= p.open_until:  # healthy again once any cool-down has passed
                p.failures = 0
        else:
            # A failed probe counts exactly like a failed call: two in a row open the breaker, so a model that is
            # down stops being tried (and chosen) until it answers again.
            p.fail(f"probe: {detail}")
        spawn(self._record(p, "probe", ok, latency, error=detail or None, kind="probe"))
        return {"name": name, "ok": ok, "latency_ms": latency, "detail": detail}

    async def gateway_status(self) -> dict[str, Any] | None:
        s = get_settings()
        try:
            r = await self._client.get(s.GATEWAY_CONTROL_URL.rstrip("/") + "/status", timeout=4.0)
            return r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, OSError):
            return None

    def status(self) -> dict[str, Any]:
        return {"providers": [p.public() for p in self.providers.values()], "chains": self.chains,
                "gemma_source": self.gemma_source}

    async def close(self) -> None:
        await self._client.aclose()


# ------------------------------------------------------------------ parsing helpers
def _parse_sse_line(p: Provider, line: str) -> str | None:
    line = line.strip()
    if not line or not line.startswith("data:"):
        return None
    data = line[5:].strip()
    if data == "[DONE]":
        return "[DONE]"
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    if p.kind == "anthropic":
        if obj.get("type") == "content_block_delta":
            return obj.get("delta", {}).get("text") or None
        if obj.get("type") == "message_stop":
            return "[DONE]"
        return None
    choices = obj.get("choices") or []
    if not choices:
        return None
    delta = choices[0].get("delta") or {}
    text = delta.get("content")
    return text or None


def _has_images(messages: Sequence[dict[str, Any]]) -> bool:
    for m in messages:
        content = m.get("content")
        if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "image_url" for c in content):
            return True
    return False


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.S)


def extract_json(text: str) -> Any:
    """First JSON object/array in ``text`` (fenced or bare, balanced braces). Raises ValueError."""
    text = text.strip()
    m = _FENCE.search(text)
    if m:
        try:
            return json.loads(m.group(1))
        except ValueError:
            pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        while start != -1:
            depth = 0
            in_str = False
            esc = False
            for i in range(start, len(text)):
                ch = text[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[start:i + 1])
                        except ValueError:
                            break
            start = text.find(opener, start + 1)
    raise ValueError("no JSON object found")


def _touch_dmr(model: str) -> None:
    """Tell the model manager a Docker Model Runner model is in use (idle unloading + GPU hand-over)."""
    try:
        from app.services.model_manager import get_manager

        get_manager().touch_dmr(model)
    except Exception:
        logger.debug("touch_dmr failed", exc_info=True)


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


_router: LLMRouter | None = None


def get_router() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router


async def close_router() -> None:
    global _router
    if _router is not None:
        await _router.close()
        _router = None
