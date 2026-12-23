"""Chat has priority over an idle image/music model: right after a media step the answer needs Gemma, which is away
only because Elvin gave the GPU to FLUX / ACE-Step (found in the post-restart smoke run: the reply fell into offline
mode for minutes). A busy model is never interrupted, and another app's hand-over is not ours to undo."""

from __future__ import annotations

import asyncio
import contextlib

import pytest


@pytest.fixture
def mgr(monkeypatch):
    from app.services import model_manager as mm_mod

    manager = mm_mod.ModelManager()
    manager.calls = []
    manager.stopped = []

    async def control(action, body=None):
        manager.calls.append(action)
        return True

    async def noop(*args, **kwargs):
        return 0

    async def stop(rt):
        manager.stopped.append(rt.name)
        rt.state = "stopped"

    class Status:
        status_code = 200

        @staticmethod
        def json():
            return {"gpu_handover": {"state": "held"}}

    async def get(*args, **kwargs):
        return Status()

    monkeypatch.setattr(manager, "_control", control)
    monkeypatch.setattr(manager, "_stop", stop)
    monkeypatch.setattr(manager, "unload_dmr_idle", noop)
    monkeypatch.setattr(manager, "rebalance_aux", noop)
    monkeypatch.setattr(manager._http, "get", get)
    return manager


def _hold(manager, name: str = "flux", inflight: int = 0):
    rt = manager.runtimes[name]
    assert rt.gpu == "exclusive"
    rt.state, rt.inflight = "running", inflight
    manager.gpu_released, manager.gpu_owner = True, name
    return rt


def test_an_idle_exclusive_model_gives_the_gpu_back_for_an_answer(mgr):
    _hold(mgr)
    assert asyncio.run(mgr.yield_gpu_for_llm(wait_s=2)) is True
    assert mgr.stopped == ["flux"] and mgr.calls == ["restore"]
    assert not mgr.gpu_released and mgr.gpu_owner is None


def test_a_working_model_is_never_interrupted(mgr):
    _hold(mgr, inflight=1)
    assert asyncio.run(mgr.yield_gpu_for_llm(wait_s=1)) is False
    assert mgr.stopped == [] and mgr.calls == [] and mgr.gpu_released


def test_another_apps_hand_over_is_left_alone(mgr):
    _hold(mgr)
    mgr.external_handover = True
    assert asyncio.run(mgr.yield_gpu_for_llm(wait_s=1)) is False and mgr.calls == []


def test_the_router_takes_the_gpu_back_and_clears_the_gateway_breaker(monkeypatch, mgr):
    from app.services import llm_router, model_manager

    _hold(mgr)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.get_router()
    gateway = router.providers["gateway"]
    monkeypatch.setattr(gateway, "failures", 3)
    monkeypatch.setattr(gateway, "open_until", 10 ** 12)
    lines = []
    asyncio.run(router._gpu_for_chat(router.chain("general"), lines.append))
    assert mgr.calls == ["restore"] and gateway.available() and gateway.failures == 0
    assert lines == ["The GPU went back to Gemma for this answer"]


def test_an_incomplete_hand_over_is_reported_once(monkeypatch, mgr):
    """The AI Server confirmed the release but its Gemma server still answers: say so (once), never silently slow."""
    notes = []

    class Resp:
        def __init__(self, status, data=None):
            self.status_code, self._data = status, data

        def json(self):
            return self._data

    async def get(url, **kwargs):
        if url.endswith("/status"):
            return Resp(200, {"backends": [{"name": "this-pc", "url": "http://127.0.0.1:8080"}]})
        return Resp(200, {"status": "ok"})  # /health of the model server: still running

    async def fake_notify(title, body="", **kwargs):
        notes.append(title)

    from app.services import notifications

    monkeypatch.setattr(mgr._http, "get", get)
    monkeypatch.setattr(notifications, "notify", fake_notify)
    mgr.gpu_released = True
    assert asyncio.run(mgr._verify_released("flux", wait_s=0)) is False
    assert asyncio.run(mgr._verify_released("acestep", wait_s=0)) is False
    assert notes == ["GPU hand-over incomplete"]  # one notice per start
    assert any("still running" in e.get("message", "") for e in mgr.events)


def test_a_real_hand_over_says_nothing(monkeypatch, mgr):
    import httpx

    async def get(url, **kwargs):
        if url.endswith("/status"):
            class Resp:
                status_code = 200

                @staticmethod
                def json():
                    return {"backends": [{"name": "this-pc", "url": "http://127.0.0.1:8080"}]}
            return Resp()
        raise httpx.ConnectError("refused")  # the model server is really gone

    monkeypatch.setattr(mgr._http, "get", get)
    mgr.gpu_released = True
    assert asyncio.run(mgr._verify_released("flux", wait_s=0)) is True


def test_small_schema_slips_are_fixed_before_validation():
    """Live stress run: a trip plan failed with "[11] is not of type 'integer', 'string', 'null'"."""
    from app.services.llm_router import coerce_to_schema

    schema = {"type": "object", "properties": {
        "days": {"type": ["integer", "string", "null"]}, "budget": {"type": "number"}, "title": {"type": "string"},
        "stops": {"type": "array", "items": {"type": "object", "properties": {"day": {"type": "integer"}}}},
        "tags": {"type": "array", "items": {"type": "string"}}}}
    data = {"days": [11], "budget": "1,200.50", "title": 2027, "stops": [{"day": "2"}, {"day": [3]}],
            "tags": ["a", "b"]}
    assert coerce_to_schema(data, schema) == {"days": 11, "budget": 1200.5, "title": "2027",
                                              "stops": [{"day": 2}, {"day": 3}], "tags": ["a", "b"]}
    # several values where one is expected: joined when text is allowed; an unparsable number is left alone
    assert coerce_to_schema({"days": [1, 2], "budget": "a lot"}, schema) == {"days": "1, 2", "budget": "a lot"}


def test_chat_waits_for_a_busy_music_job_instead_of_loading_a_second_gemma(monkeypatch, mgr):
    """AI soak test: while ACE-Step had the GPU, chat fell back to Docker Model Runner, which loaded Gemma 12B onto
    the same GPU (14.8 GB) - every answer took minutes and the copy stayed loaded afterwards."""
    from app.services import llm_router, model_manager

    rt = _hold(mgr, "acestep", inflight=1)

    async def finish_soon():
        await asyncio.sleep(0.3)
        rt.inflight = 0

    async def scenario():
        asyncio.get_running_loop().create_task(finish_soon())
        router = llm_router.get_router()
        lines = []
        await router._gpu_for_chat(router.chain("general"), lines.append)
        return lines

    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    lines = asyncio.run(scenario())
    assert lines[0].startswith("Another job is using the GPU")
    assert mgr.stopped == ["acestep"] and mgr.calls == ["restore"]  # then the GPU went back to the gateway


def test_chat_waits_for_the_gateway_model_to_load_after_a_hand_back(monkeypatch, mgr):
    from app.services import llm_router, model_manager

    states = iter([False, False, True])

    async def refresh():
        mgr.gateway_model_up = next(states)
        return mgr.gateway_model_up

    monkeypatch.setattr(mgr, "refresh_gateway_model", refresh)
    monkeypatch.setattr(model_manager.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    mgr.restored_at = model_manager.time.monotonic()
    mgr.gateway_model_up = False
    router = llm_router.get_router()
    gateway = router.providers["gateway"]
    monkeypatch.setattr(gateway, "failures", 2)
    monkeypatch.setattr(gateway, "open_until", 10 ** 12)  # the 503s while it loaded opened the breaker
    lines = []
    asyncio.run(router._gpu_for_chat(router.chain("general"), lines.append))
    assert lines == ["Waiting for Gemma to finish loading…"] and gateway.available() and gateway.failures == 0


async def _no_sleep(*_args, **_kwargs):
    return None


def test_an_optional_field_set_to_null_is_dropped():
    """AI soak test: a whole spreadsheet was rejected over "color_scale": null (schema: an optional string)."""
    import jsonschema

    from app.services.llm_router import coerce_to_schema

    schema = {"type": "object", "required": ["title", "sheets"], "properties": {
        "title": {"type": "string"},
        "sheets": {"type": "array", "items": {"type": "object", "required": ["name"], "properties": {
            "name": {"type": "string"}, "color_scale": {"type": "string", "pattern": "^[a-z-]+$"},
            "note": {"type": ["string", "null"]}}}}}}
    data = {"title": "budget", "sheets": [{"name": "S1", "color_scale": None, "note": None}]}
    fixed = coerce_to_schema(data, schema)
    jsonschema.validate(fixed, schema)
    assert fixed == {"title": "budget", "sheets": [{"name": "S1", "note": None}]}  # a nullable field keeps its null
    assert coerce_to_schema({"title": None, "sheets": []}, schema) == {"title": None, "sheets": []}  # required stays


def test_an_open_breaker_closes_when_the_gateway_model_answers_again(monkeypatch, mgr):
    """The breaker opened on 503s while Gemma loaded; afterwards replies kept going to the Docker fallback (loaded
    onto the GPU next to Gemma) until the cool-down ended."""
    from app.services import llm_router, model_manager

    async def healthy():
        mgr.gateway_model_up = True
        return True

    monkeypatch.setattr(mgr, "refresh_gateway_model", healthy)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.get_router()
    gateway = router.providers["gateway"]
    monkeypatch.setattr(gateway, "failures", 3)
    monkeypatch.setattr(gateway, "open_until", 10 ** 12)
    asyncio.run(router._gpu_for_chat(router.chain("general"), None))
    assert gateway.available() and gateway.failures == 0


def test_no_docker_fallback_while_the_gpu_is_lent_out(monkeypatch, mgr):
    """AI soak test: a reply caught in the hand-over to FLUX fell back to the Docker Gemma, which loaded onto the
    same GPU. While the GPU is lent out, Docker models are skipped; the reply waits for the job and retries."""
    from app.services import llm_router, model_manager

    waited = []
    rt = _hold(mgr, "flux", inflight=1)  # FLUX is busy: the GPU stays lent out while the reply is first routed

    async def wait_idle(max_s=180.0):
        waited.append("exclusive")
        if waited.count("exclusive") >= 2:
            rt.inflight = 0  # the image is done the second time we wait
        return rt.inflight == 0

    async def wait_gateway(max_s=90.0):
        waited.append("gateway")
        return False

    monkeypatch.setattr(mgr, "wait_exclusive_idle", wait_idle)
    monkeypatch.setattr(mgr, "wait_gateway_model", wait_gateway)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.get_router()
    for name in ("gateway", "claude"):
        monkeypatch.setattr(router.providers[name], "open_until", 10 ** 12)  # unavailable: only Docker would remain
    monkeypatch.setattr(router.providers["gateway"], "failures", 3)
    contacted = []

    async def ensure(p, log):
        contacted.append((p.name, mgr.gpu_released))
        raise RuntimeError("offline in this test")

    monkeypatch.setattr(router, "_ensure_managed", ensure)

    async def run():
        async for _ in router.stream([{"role": "user", "content": "hi"}], route="general"):
            pass

    with pytest.raises(llm_router.LLMUnavailable):
        asyncio.run(run())
    # first pass: the gateway was down and the Docker Gemma skipped (nothing contacted while the GPU was lent out);
    # then it waited for the FLUX job and the gateway, and the retry tried the gateway first, with the GPU back
    assert waited == ["exclusive", "exclusive", "gateway"]
    assert contacted[0] == ("gateway", False) and all(not lent for _, lent in contacted)


def test_a_lease_left_by_a_previous_run_is_given_back_at_start(monkeypatch, mgr):
    """Restarting Elvin while FLUX held the GPU left the gateway's Gemma off for 2 minutes (503s)."""
    async def status(*args, **kwargs):
        class R:
            status_code = 200

            @staticmethod
            def json():
                return {"gpu_handover": {"state": "released", "by": "elvin-ace:flux"}}
        return R()

    async def quiet(*args, **kwargs):
        return None

    monkeypatch.setattr(mgr._http, "get", status)
    monkeypatch.setattr(mgr, "_watch", quiet)
    monkeypatch.setattr(mgr, "refresh_gateway_model", quiet)
    mgr._lock_fd = object()  # this process owns the model servers
    asyncio.run(mgr.start())
    assert mgr.calls == ["restore"] and not mgr.stale_handover


def test_a_loading_gateway_is_waited_for_not_replaced_by_docker(monkeypatch, mgr):
    """After a restart the gateway answered 503 "No model server is available right now" while Gemma loaded; replies
    fell back to the Docker Gemma, which loaded onto the same GPU (Gemma at 1.7 tokens/s)."""
    from app.services import llm_router, model_manager

    waited = []

    async def wait_gateway(max_s=90.0):
        waited.append("gateway")
        return True

    monkeypatch.setattr(mgr, "wait_gateway_model", wait_gateway)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.get_router()
    monkeypatch.setattr(router.providers["claude"], "open_until", 10 ** 12)
    contacted = []

    async def ensure(p, log):
        contacted.append(p.name)
        if p.name == "gateway" and len(contacted) == 1:
            raise RuntimeError('HTTP 503: {"detail":"No model server is available right now."}')
        raise RuntimeError("stop here")

    monkeypatch.setattr(router, "_ensure_managed", ensure)

    async def run():
        async for _ in router.stream([{"role": "user", "content": "hi"}], route="general"):
            pass

    with pytest.raises(llm_router.LLMUnavailable):
        asyncio.run(run())
    assert contacted[:2] == ["gateway", "gateway"] and waited == ["gateway"]  # Docker skipped, then gateway retried


def test_a_managed_model_is_called_with_its_own_key(monkeypatch):
    """Live: the GPU Qwen answered every call with HTTP 401 - the router sent no key to the server the model manager
    had started with a random one, and each retry handed the gateway's GPU over again."""
    from types import SimpleNamespace

    from app.services import llm_router, model_manager

    router = llm_router.LLMRouter()
    qwen = router.providers["gpu_qwen"]
    monkeypatch.setattr(qwen, "api_key", "")

    class Mgr:
        async def ensure(self, name):
            return SimpleNamespace(key="per-run-secret")

    monkeypatch.setattr(model_manager, "get_manager", lambda: Mgr())
    asyncio.run(router._ensure_managed(qwen, None))
    assert router._headers(qwen)["authorization"] == "Bearer per-run-secret"


def test_the_gateways_own_online_flag_decides_when_gemma_is_back(monkeypatch, mgr):
    """The model server's /health said 200 a few seconds before the gateway routed to it (its own health check runs
    every 5 s): a reply retried in that gap got "No model server is available"."""
    states = iter([{"online": False, "handed_over": False}, {"online": True, "handed_over": False}])

    class Resp:
        status_code = 200

        def __init__(self, local):
            self.local = local

        def json(self):
            return {"backends": [{"name": "this-pc", "url": "http://127.0.0.1:8080", **self.local}]}

    async def get(url, **kwargs):
        assert url.endswith("/status")  # never the model server's /health when the gateway says "online"
        return Resp(next(states))

    monkeypatch.setattr(mgr._http, "get", get)
    assert asyncio.run(mgr.refresh_gateway_model()) is False
    assert asyncio.run(mgr.refresh_gateway_model()) is True


@pytest.mark.parametrize(("lent", "first"), [(False, "gateway"), (True, "gpu_qwen")])
def test_a_code_question_does_not_wait_for_the_coding_agent(monkeypatch, lent, first):
    """The code model wrote for the coding agent on the processor, and a one-line question waited 402 seconds for its
    turn (training, 2026-12-20). Gemma answers it, unless Gemma is away because the GPU is lent to the code model."""
    from app.services import llm_router

    router = llm_router.LLMRouter()
    qwen = router.providers["gpu_qwen"]
    qwen.enabled = True
    tried, said = [], []
    monkeypatch.setattr(llm_router, "_gpu_lent_out", lambda: lent)

    async def ensure(p, log):
        tried.append(p.name)
        raise RuntimeError("no model in this test")

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(router, "_ensure_managed", ensure)
    monkeypatch.setattr(router, "_gpu_for_chat", nothing)

    async def run(route: str) -> None:
        tried.clear()
        with contextlib.suppress(llm_router.LLMUnavailable):
            async for _ in router.stream([{"role": "user", "content": "reverse a string"}], route=route,
                                         log=said.append, _retrying=True):
                pass

    async def scenario() -> None:
        await qwen.sem.acquire()  # the coding agent is at work
        await run("chat_code")
        assert tried[0] == first, tried
        assert any("Gemma answers" in line for line in said) is not lent
        qwen.failures, qwen.open_until = 0, 0.0
        await run("code_heavy")  # the coding agent itself waits for its model
        assert tried[0] == "gpu_qwen", tried

    asyncio.run(scenario())


def test_a_running_code_answer_is_never_interrupted(monkeypatch, mgr):
    """Found live (2026-12-20): requests to Qwen were not counted as work, so a chat message that had waited for the
    GPU stopped Qwen one second after it had loaded, in the middle of the coding agent's answer."""
    from app.services import llm_router, model_manager

    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.LLMRouter()
    qwen = router.providers["gpu_qwen"]
    qwen.enabled, seen = True, {}

    async def ensure(name):
        return _hold(mgr, name)  # loaded, and nothing is counted yet

    class Answer:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "def f(): "}}]}'
            seen["busy"] = mgr.exclusive_busy()
            seen["taken"] = await mgr.yield_gpu_for_llm(wait_s=1)  # a chat message arrives now
            yield 'data: {"choices": [{"delta": {"content": "return 1"}}]}'
            yield "data: [DONE]"

    async def no_record(*args, **kwargs):
        return None

    monkeypatch.setattr(mgr, "ensure", ensure)
    monkeypatch.setattr(router, "_client", type("C", (), {"stream": lambda self, *a, **k: Answer()})())
    monkeypatch.setattr(router, "_record", no_record)
    monkeypatch.setattr(router, "chain", lambda route, images=False: [qwen])

    async def run():
        ask = router.stream([{"role": "user", "content": "hi"}], route="code_heavy")
        text = "".join([piece async for piece in ask])
        idle = mgr.exclusive_busy()
        return text, idle, await mgr.yield_gpu_for_llm(wait_s=2)

    text, busy_after, given_back = asyncio.run(run())
    assert text == "def f(): return 1" and seen == {"busy": True, "taken": False}
    assert busy_after is False and given_back is True and mgr.stopped == ["qwen_gpu"]  # afterwards chat has priority


def test_a_stopped_answer_is_no_longer_counted(monkeypatch, mgr):
    from app.services import llm_router, model_manager

    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    router = llm_router.LLMRouter()
    rt = _hold(mgr, "qwen_gpu")
    with pytest.raises(RuntimeError), router._at_work(router.providers["gpu_qwen"]):
        assert rt.inflight == 1
        raise RuntimeError("the user pressed Stop")
    assert rt.inflight == 0
    with router._at_work(router.providers["gateway"]):  # not a model of this app: counted for the hand-over only
        assert rt.inflight == 0 and len(mgr.gateway_work) == 1
    assert mgr.gateway_work == set()


def test_a_hand_over_lets_the_answers_of_gemma_finish_first(monkeypatch, mgr):
    """The trip planner's plan broke off in the middle when Qwen took the GPU (training, 2026-12-22). A hand-over waits
    for the answers Gemma is writing at that moment, not for those asked for later."""
    from app.services import llm_router, model_manager

    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    _gateway(monkeypatch, mgr, stops=True)
    router = llm_router.LLMRouter()
    gemma, released = router.providers["gateway"], []
    release = mgr._release_gpu

    async def released_now(by):
        released.append(set(mgr.gateway_work))  # what Gemma was still writing at that moment
        await release(by)

    monkeypatch.setattr(mgr, "_release_gpu", released_now)

    async def scenario() -> tuple[set[int], set[int]]:
        plan = router._at_work(gemma)  # the trip plan is being written
        plan.__enter__()
        writing = set(mgr.gateway_work)
        qwen = asyncio.create_task(mgr.ensure("qwen_gpu"))
        for _ in range(30):
            await asyncio.sleep(0)
        assert not released, "the GPU was taken in the middle of an answer"
        later = router._at_work(gemma)  # a chat answer asked for after the hand-over began
        later.__enter__()
        asked_later = set(mgr.gateway_work) - writing
        plan.__exit__(None, None, None)
        await qwen
        later.__exit__(None, None, None)
        return writing, asked_later

    writing, asked_later = asyncio.run(scenario())
    assert len(writing) == 1 and released == [asked_later]  # the later one was not waited for
    assert mgr.gpu_owner == "qwen_gpu" and mgr.gateway_work == set()


def test_the_wait_for_gemma_has_a_limit(monkeypatch, mgr):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "gpu_handover_wait_s", 0)
    mgr.gateway_work.add(7)  # an answer that does not end
    asyncio.run(asyncio.wait_for(mgr._wait_gateway_answers("Qwen3-Coder (GPU)"), timeout=5))
    assert any("waits until 1 AI answer" in e["message"] for e in mgr.events)


# ------------------------------------------------------------------------------- a hand-over that fails
def _gateway(monkeypatch, mgr, *, stops: bool):
    """The gateway confirms every hand-over; its model server really stops, or goes on answering."""
    import httpx

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"backends": [{"name": "this-pc", "url": "http://127.0.0.1:8080", "online": True}],
                    "gpu_handover": {"state": "running"}}

    async def get(url, **kwargs):
        if not url.endswith("/status") and stops:
            raise httpx.ConnectError("refused")
        return Resp()

    async def said(*args, **kwargs):
        return None

    from app.services import model_manager as mm_mod
    from app.services import notifications

    monkeypatch.setattr(mgr._http, "get", get)
    monkeypatch.setattr(notifications, "notify", said)
    monkeypatch.setattr(mm_mod, "HANDOVER_CHECK_S", 0.0)
    monkeypatch.setattr(mgr, "_gpu_is_free", lambda wait_s=0.0: type(mgr)._gpu_is_free(mgr, 0.0))
    started = []

    async def start(rt):
        argv, _env, _cwd = mm_mod._argv(rt)
        started.append((rt.name, rt.device, "-ngl" in argv, "none" in argv))
        rt.state, rt.proc = "running", type("P", (), {"poll": lambda self: None, "pid": 1})()

    monkeypatch.setattr(mgr, "_start", start)
    real = asyncio.sleep
    monkeypatch.setattr(mm_mod.asyncio, "sleep", lambda s: real(0))
    return started


def test_a_real_hand_over_puts_the_code_model_on_the_gpu(monkeypatch, mgr):
    started = _gateway(monkeypatch, mgr, stops=True)
    asyncio.run(mgr.ensure("qwen_gpu"))
    assert started == [("qwen_gpu", "gpu", True, False)] and set(mgr.calls) == {"release"}  # and its renewals
    assert mgr.gpu_released and mgr.gpu_owner == "qwen_gpu" and mgr.exclusive_active()


def test_when_gemma_does_not_make_way_the_code_model_runs_on_the_processor(monkeypatch, mgr):
    """Measured 2026-12-20: both on one card gave 8-10 tokens/s for Qwen and 3 for Gemma, for minutes."""
    import psutil

    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("V", (), {"available": 64 * 2**30})())
    started = _gateway(monkeypatch, mgr, stops=False)
    rt = asyncio.run(mgr.ensure("qwen_gpu"))
    assert started == [("qwen_gpu", "cpu", False, True)] and not rt.holds_gpu
    assert mgr.calls == ["release", "restore"] and not mgr.gpu_released and mgr.gpu_owner is None
    assert not mgr.exclusive_active()  # chats go on with Gemma meanwhile
    rt.inflight = 1
    assert not mgr.exclusive_busy()
    # the next code question does not ask for a hand-over again that is known to fail
    rt.inflight, rt.state = 0, "stopped"
    asyncio.run(mgr.ensure("qwen_gpu"))
    assert mgr.calls == ["release", "restore"] and started[-1] == ("qwen_gpu", "cpu", False, True)
    # a quarter of an hour later it does
    mgr.handover_failed_at -= 1000
    rt.state = "stopped"
    asyncio.run(mgr.ensure("qwen_gpu"))
    assert mgr.calls == ["release", "restore"] * 2


def test_without_the_memory_for_it_the_next_model_answers(monkeypatch, mgr):
    import psutil

    from app.services.model_manager import FeatureUnavailable

    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("V", (), {"available": 2**28})())
    started = _gateway(monkeypatch, mgr, stops=False)
    with pytest.raises(FeatureUnavailable, match="needs the GPU"):
        asyncio.run(mgr.ensure("qwen_gpu"))
    assert started == [] and not mgr.gpu_released and mgr.gpu_owner is None


def test_an_image_model_still_takes_the_gpu_when_the_hand_over_is_incomplete(monkeypatch, mgr):
    started = _gateway(monkeypatch, mgr, stops=False)
    monkeypatch.setattr("app.services.model_manager._argv", lambda rt: (["sd-server", "-ngl"], {}, None))
    asyncio.run(mgr.ensure("flux"))
    assert started[0][:2] == ("flux", "gpu") and mgr.gpu_owner == "flux" and mgr.gpu_released


def test_the_file_pages_of_a_model_on_the_processor_are_no_shortage(monkeypatch, mgr):
    """17 GB of the code model counted as used memory: "the PC is almost out of memory", and every answer waited
    (live, 2026-12-20). They are only a copy of the model's file."""
    import psutil

    from app.services import model_manager, resource_governor

    gib = 2**30
    memory = type("M", (), {"rss": 16 * gib, "private": 4 * gib})()
    monkeypatch.setattr(psutil, "Process", lambda pid: type("P", (), {"memory_info": lambda self: memory})())
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    rt = mgr.runtimes["qwen_gpu"]
    rt.state, rt.proc = "running", type("P", (), {"pid": 5})()
    assert mgr.mapped_bytes() == 0  # on the GPU
    rt.device = "cpu"
    assert mgr.mapped_bytes() == 12 * gib and resource_governor._mapped_bytes() == 12 * gib
    rt.state = "stopped"
    assert mgr.mapped_bytes() == 0


# ------------------------------------------------------------------------------------- Docker models and leftovers
def test_a_docker_model_is_only_loaded_when_it_fits(monkeypatch):
    """With 8 GB free the Docker code model (25 GB) was loaded as a fallback: the PC swapped, and every chat answer
    took minutes (training, 2026-12-20)."""
    from types import SimpleNamespace

    import psutil

    from app.services import llm_router, model_manager

    router = llm_router.LLMRouter()
    qwen, gateway = router.providers["docker_qwen"], router.providers["gateway"]
    loaded: list[dict[str, str]] = []

    async def ps():
        return loaded

    monkeypatch.setattr(model_manager, "dmr_ps", ps)
    monkeypatch.setattr(llm_router, "get_settings", lambda: SimpleNamespace(is_test=False))
    free = {"gb": 8}
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=free["gb"] * 2**30))
    assert asyncio.run(llm_router._docker_has_room(qwen)) is False
    assert asyncio.run(llm_router._docker_has_room(gateway)) is True  # not a Docker model
    free["gb"] = 40
    assert asyncio.run(llm_router._docker_has_room(qwen)) is True
    free["gb"] = 2
    loaded.append({"model": qwen.model.rsplit("/", 1)[-1].lower(), "detail": ""})  # it is there already: use it
    assert asyncio.run(llm_router._docker_has_room(qwen)) is True


def test_the_next_model_answers_when_the_docker_one_does_not_fit(monkeypatch):
    from app.services import llm_router

    router = llm_router.LLMRouter()
    tried, said = [], []

    async def no_room(p):
        return not p.name.startswith("docker_")

    async def ensure(p, log):
        tried.append(p.name)
        raise RuntimeError("no model in this test")

    monkeypatch.setattr(llm_router, "_docker_has_room", no_room)
    monkeypatch.setattr(router, "_ensure_managed", ensure)

    async def scenario():
        with contextlib.suppress(llm_router.LLMUnavailable):
            async for _ in router.stream([{"role": "user", "content": "x"}], route="code", log=said.append,
                                         _retrying=True):
                pass

    asyncio.run(scenario())
    assert tried[0] == "gateway" and any("does not fit into the free memory" in line for line in said)


def test_a_docker_model_that_still_computes_is_not_called_unloaded(monkeypatch):
    from app.services import model_manager

    class Proc:
        async def wait(self):
            return 0

    async def run_docker(*args, **kwargs):
        return Proc()

    there = [{"model": "qwen3-coder:30b-a3b-ud-q4_k_xl", "detail": ""}]

    async def ps():
        return there

    monkeypatch.setattr(asyncio, "create_subprocess_exec", run_docker)
    monkeypatch.setattr(model_manager, "dmr_ps", ps)
    name = "docker.io/ai/qwen3-coder:30B-A3B-UD-Q4_K_XL"
    assert asyncio.run(model_manager._dmr_unload(name)) is False
    there.clear()
    assert asyncio.run(model_manager._dmr_unload(name)) is True


def test_the_coding_agent_uses_the_apps_own_code_model():
    from app.services.code.agent import route_for

    assert [route_for(e) for e in ("low", "medium", "high", "max")] == ["code", *["code_heavy"] * 3]


def test_the_log_of_a_model_server_does_not_grow_for_ever(tmp_path, monkeypatch):
    from app.services import model_manager as mm

    started = []
    monkeypatch.setattr(mm.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    monkeypatch.setitem(mm.LIMITS, "model_log_mb", 1)
    log = tmp_path / "rerank.log"
    log.write_bytes(b"old line\n")
    mm._spawn_process(["x"], None, {}, log)
    assert log.read_bytes() == b"old line\n"  # small: it goes on
    log.write_bytes(b"x" * (2**20 + 1))
    mm._spawn_process(["x"], None, {}, log)
    assert log.read_bytes() == b"" and (tmp_path / "rerank.log.1").stat().st_size == 2**20 + 1 and len(started) == 2
