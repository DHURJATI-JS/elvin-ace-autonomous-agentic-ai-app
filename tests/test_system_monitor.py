"""System page + monitor: latency statistics from ai_usage, probes that never wake a model, the Gemma source switch,
overview/services APIs, the system.status tool and the page itself."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.conftest import api_headers


def _seed_usage(rows: list[dict]) -> None:
    from app.db.session import get_sessionmaker
    from app.models.system import AiUsage

    async def run() -> None:
        async with get_sessionmaker()() as db:
            for r in rows:
                db.add(AiUsage(**r))
            await db.commit()

    asyncio.run(run())


def _stats(**kw) -> dict:
    from app.db.session import get_sessionmaker
    from app.services import monitor

    async def run() -> dict:
        async with get_sessionmaker()() as db:
            return await monitor.latency_stats(db, **kw)

    return asyncio.run(run())


def test_latency_stats_from_seeded_usage(client):  # client: the app lifespan creates the tables
    base = datetime(2021, 3, 1, 12, 0, tzinfo=UTC)
    rows = []
    for i, lat in enumerate([100, 200, 300, 400]):
        rows.append({"provider": "gateway", "model": "gemma", "route": "general", "ok": True, "latency_ms": lat,
                     "ttft_ms": lat // 2, "tokens_in": 10, "tokens_out": 20, "kind": "chat",
                     "created_at": base - timedelta(minutes=50 - i)})
    rows.append({"provider": "gateway", "model": "gemma", "route": "general", "ok": False, "latency_ms": 9000,
                 "tokens_in": 0, "tokens_out": 0, "kind": "chat", "error": "ReadTimeout",
                 "created_at": base - timedelta(minutes=5)})
    rows.append({"provider": "docker_gemma", "model": "gemma3", "route": "general", "ok": True, "latency_ms": 1000,
                 "tokens_in": 5, "tokens_out": 7, "kind": "chat", "created_at": base - timedelta(minutes=30)})
    # outside the window and a different kind: never counted
    rows.append({"provider": "gateway", "model": "gemma", "route": "general", "ok": True, "latency_ms": 99999,
                 "kind": "chat", "created_at": base - timedelta(hours=5)})
    rows.append({"provider": "gateway", "model": "gemma", "route": "probe", "ok": True, "latency_ms": 7,
                 "kind": "probe", "created_at": base - timedelta(minutes=10)})
    _seed_usage(rows)

    stats = _stats(hours=1, kind="chat", buckets=6, now=base)
    gw = stats["providers"]["gateway"]
    assert gw["count"] == 5 and gw["ok"] == 4 and gw["failed"] == 1
    assert gw["success_rate"] == pytest.approx(0.8)
    assert gw["p50_ms"] == pytest.approx(250.0)  # failures never count in the latency percentiles
    assert gw["p95_ms"] == pytest.approx(385.0)
    assert gw["max_ms"] == 400 and gw["ttft_p50_ms"] == pytest.approx(125.0)
    assert gw["tokens_in"] == 40 and gw["tokens_out"] == 80
    assert gw["last_error"] == "ReadTimeout"
    assert sum(gw["series"]["count"]) == 5 and len(gw["series"]["p50"]) == 6
    assert stats["providers"]["docker_gemma"]["p50_ms"] == 1000
    # every known provider is listed even without data (empty cards on the page)
    assert {"gateway", "docker_gemma", "docker_qwen", "gpu_qwen", "claude"} <= set(stats["providers"])
    assert stats["providers"]["claude"]["count"] == 0 and stats["providers"]["claude"]["p50_ms"] is None
    probes = _stats(hours=1, kind="probe", buckets=6, now=base)
    assert probes["providers"]["gateway"]["count"] == 1 and probes["providers"]["gateway"]["p50_ms"] == 7
    with pytest.raises(ValueError):
        _stats(hours=1, kind="bogus", now=base)


def test_percentile_helper():
    from app.services.monitor import percentile

    assert percentile([], 0.5) is None
    assert percentile([42.0], 0.95) == 42.0
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0


def test_probes_only_list_models_and_skip_unloaded_runtimes(client, monkeypatch):
    """The monitor times providers with GET /models: it never generates and never loads a model."""
    from app.services import monitor
    from app.services.llm_router import get_router

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"object": "list", "data": []})

    router = get_router()
    monkeypatch.setattr(router, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    gpu = router.providers["gpu_qwen"]
    monkeypatch.setattr(gpu, "enabled", True)  # enabled but its managed runtime is not running
    monkeypatch.setattr(monitor, "_last_cloud_probe", {})

    async def run() -> list[dict]:
        from app.services.bg import wait_all

        out = await monitor.probe_all(force=True)
        await wait_all()  # the router stores each probe as an ai_usage row in the background
        return out

    results = asyncio.run(run())
    by_name = {r["name"]: r for r in results}
    assert by_name["gateway"]["ok"] is True and by_name["docker_gemma"]["ok"] is True
    assert by_name["gpu_qwen"]["ok"] is None and "not loaded" in by_name["gpu_qwen"]["skipped"]
    assert by_name["claude"]["skipped"] == "disabled"  # no ANTHROPIC_API_KEY in tests
    assert seen and all(method == "GET" and path.endswith("/models") for method, path in seen)
    assert not any("chat/completions" in path for _, path in seen)
    assert monitor.LAST_PROBES["gateway"]["latency_ms"] is not None


def test_system_page_and_auth(client, auth_client):
    r = auth_client.get("/system", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "Latency per AI provider" in r.text and "js/pages/system.js" in r.text
    assert "disclaimer" in r.text.lower()
    assert 'nonce="' in r.text and "chart.umd.min.js" in r.text


def test_system_api_requires_login(client):
    assert client.get("/api/system/overview").status_code == 401
    r = client.get("/system", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and "/auth/login" in r.headers["location"]


def test_overview_counts_skills_and_lists_providers(auth_client):
    from app.db.session import get_sessionmaker
    from app.models.skills import Skill

    async def seed() -> None:
        async with get_sessionmaker()() as db:
            for name, status in (("t-sys-loaded", "loaded"), ("t-sys-broken", "tampered"), ("t-sys-off", "unloaded")):
                db.add(Skill(name=name, version="1.0.0", title=name, category="test", path=f"skills/{name}.md",
                             checksum="0" * 64, status=status))
            await db.commit()

    asyncio.run(seed())
    data = auth_client.get("/api/system/overview").json()
    names = [p["name"] for p in data["providers"]]
    assert names[:2] == ["gateway", "docker_gemma"] and "gpu_qwen" in names
    assert data["skills"]["loaded"] >= 1 and data["skills"]["invalid"] >= 1 and data["skills"]["unloaded"] >= 1
    assert {"running", "queued", "accepting"} <= set(data["queue"])
    assert "runtimes" in data and "devices" in data and data["gemma_source"] in ("auto", "docker")
    page = auth_client.get("/api/system/skills?status=invalid&limit=50").json()
    assert any(s["name"] == "t-sys-broken" for s in page["items"])
    assert all(s["status"] in ("invalid", "tampered") for s in page["items"])


def test_gemma_source_switch_persists(auth_client):
    from app.db.session import get_sessionmaker
    from app.services.llm_router import get_router
    from app.services.settings_store import get_setting

    h = api_headers(auth_client)
    r = auth_client.post("/api/system/gemma-source", json={"source": "docker"}, headers=h)
    assert r.status_code == 200 and r.json()["gemma_source"] == "docker"
    router = get_router()
    try:
        assert router.gemma_source == "docker"
        assert "gateway" not in [p.name for p in router.chain("general")]

        async def stored() -> str:
            async with get_sessionmaker()() as db:
                return await get_setting(db, "llm.gemma_source")

        assert asyncio.run(stored()) == "docker"
        assert auth_client.post("/api/system/gemma-source", json={"source": "cloud"},
                                headers=api_headers(auth_client)).status_code == 422
    finally:
        r = auth_client.post("/api/system/gemma-source", json={"source": "auto"}, headers=api_headers(auth_client))
        assert r.status_code == 200
    assert router.gemma_source == "auto" and router.chain("general")[0].name == "gateway"


def test_latency_and_services_apis(auth_client, monkeypatch):
    r = auth_client.get("/api/system/latency?hours=6&kind=probe&buckets=12")
    assert r.status_code == 200 and len(r.json()["labels"]) == 12
    assert auth_client.get("/api/system/latency?kind=nope").status_code == 400
    services = auth_client.get("/api/system/services?refresh=true").json()
    by_name = {s["name"]: s for s in services["services"]}
    assert by_name["Database"]["ok"] is True
    assert by_name["Redis"]["ok"] is None and by_name["ClamAV"]["ok"] is None  # disabled in tests
    assert "bytes" in services["disk"]


def test_models_and_gateway_apis_without_network(auth_client, monkeypatch):
    from app.services import monitor

    async def fake_ps() -> list[dict]:
        return [{"model": "ai/gemma3", "detail": "running 12 GB"}]

    async def no_smi() -> None:
        return None

    monkeypatch.setattr(monitor, "dmr_ps", fake_ps)
    monkeypatch.setattr(monitor, "_nvidia_smi", no_smi)
    data = auth_client.get("/api/system/models?refresh=true").json()
    assert data["dmr"][0]["model"] == "ai/gemma3" and data["gpu"]["devices"] is None
    gw = auth_client.get("/api/system/gateway").json()
    assert gw["reachable"] is False  # the test gateway URL points nowhere


def test_gateway_status_normalised(monkeypatch):
    from app.services import monitor
    from app.services.llm_router import get_router

    async def fake_status(self) -> dict:
        return {"this_pc_cpu_percent": 14.0, "gpu_handover": {"state": "released", "by": "elvin-ace:flux"},
                "backends": [{"name": "this-pc", "url": "http://127.0.0.1:8080", "online": True, "busy_slots": "1/2"},
                             {"name": "other-pc", "url": "http://192.168.0.2:8080", "online": False,
                              "busy_slots": "0/2"}]}

    monkeypatch.setattr(type(get_router()), "gateway_status", fake_status)
    gw = asyncio.run(monitor.gateway_overview())
    assert gw["pcs_online"] == 1 and gw["pcs_total"] == 2
    assert gw["slots_busy"] == 1 and gw["slots_total"] == 2
    assert gw["gpu_handover"] == {"state": "released", "by": "elvin-ace:flux"}


def test_system_status_tool_and_metrics(client):
    from app.services import monitor
    from app.skills import tools

    assert "system.status" in tools.TOOLS
    result = asyncio.run(tools.call("system.status", tools.ToolContext()))
    assert result["ok"] is True and result["providers"] and "queue" in result
    metrics = asyncio.run(monitor.collect_metrics())
    assert {"queue", "providers", "runtimes", "host", "gpu_owner", "browsers_online"} <= set(metrics)
    assert metrics["host"]["uptime_s"] >= 0


def test_probe_endpoint_rate_limited(auth_client, monkeypatch):
    from app.services import monitor

    async def fake_probe_all(force: bool = False) -> list[dict]:
        return [{"name": "gateway", "ok": True, "latency_ms": 3}]

    monkeypatch.setattr(monitor, "probe_all", fake_probe_all)
    for _ in range(6):
        assert auth_client.post("/api/system/probe", json={}, headers=api_headers(auth_client)).status_code == 200
    assert auth_client.post("/api/system/probe", json={}, headers=api_headers(auth_client)).status_code == 429


def test_monitor_loops_and_startup_hook(client, monkeypatch):
    """One round of the 60 s probe loop and the 12 s metrics loop, and the startup hook restoring the switch."""
    from app.db.session import get_sessionmaker
    from app.services import monitor, realtime
    from app.services.llm_router import get_router
    from app.services.settings_store import set_setting

    calls = {"probe": 0, "metrics": 0, "prune": 0}

    async def fake_probe_all(force: bool = False) -> list:
        calls["probe"] += 1
        return []

    async def fake_broadcast() -> dict:
        calls["metrics"] += 1
        return {}

    async def fake_prune() -> int:
        calls["prune"] += 1
        return 0

    monkeypatch.setattr(monitor, "probe_all", fake_probe_all)
    monkeypatch.setattr(monitor, "broadcast_metrics", fake_broadcast)
    monkeypatch.setattr(monitor, "prune_probe_rows", fake_prune)

    class Stop(Exception):
        pass

    def sleeper(rounds: int):
        seen: list[float] = []

        async def sleep(seconds: float) -> None:
            seen.append(seconds)
            if len(seen) > rounds:
                raise Stop()

        return sleep, seen

    sleep, seen = sleeper(1)
    with pytest.raises(Stop):
        asyncio.run(monitor._probe_loop(sleep))
    assert calls == {"probe": 1, "metrics": 1, "prune": 1} and seen == [5, monitor.PROBE_INTERVAL_S]

    sleep, seen = sleeper(2)
    monkeypatch.setattr(realtime, "PRESENCE", {})
    with pytest.raises(Stop):
        asyncio.run(monitor._metrics_loop(sleep))
    assert calls["metrics"] == 1  # nobody connected: nothing broadcast
    monkeypatch.setattr(realtime, "PRESENCE", {"sid": {"user_id": 1, "ip": "x", "label": "t", "since": 0}})
    sleep, seen = sleeper(2)
    with pytest.raises(Stop):
        asyncio.run(monitor._metrics_loop(sleep))
    assert calls["metrics"] == 3 and seen[1:] == [monitor.METRICS_INTERVAL_S] * 2

    async def store(value: str) -> None:
        async with get_sessionmaker()() as db:
            await set_setting(db, monitor.GEMMA_SOURCE_KEY, value)
            await db.commit()

    spawned: list = []
    monkeypatch.setattr(monitor, "spawn", lambda coro, name: (spawned.append(name), coro.close()))
    asyncio.run(store("docker"))
    try:
        asyncio.run(monitor._start_monitor(None))
        assert get_router().gemma_source == "docker"
        assert spawned == ["monitor-probes", "monitor-metrics"]
    finally:
        asyncio.run(store("auto"))
        get_router().gemma_source = "auto"
