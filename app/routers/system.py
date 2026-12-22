"""System page (/system): latency per AI provider, gateway status, tasks, skills, model runtimes, services, devices.

APIs (all need the login; live updates arrive over Socket.IO: ``system.metrics`` every ~12 s, ``queue``,
``terminal``, ``job.*``):

* ``GET  /api/system/overview``        providers, queue, runtimes, GPU owner, skills, devices, host (no network)
* ``GET  /api/system/latency``         p50/p95 latency, success rate, tokens per provider + series (``ai_usage``)
* ``GET  /api/system/services``        PostgreSQL, Redis, ClamAV, embeddings, Kokoro, data/ disk usage
* ``GET  /api/system/gateway``         the LLM gateway's /status (PCs online, slots, GPU hand-over)
* ``GET  /api/system/models``          runtimes + ``docker model ps`` + GPU (nvidia-smi)
* ``GET  /api/system/skills``          skills list (paginated) + counts
* ``GET  /api/system/devices``         browsers and device agents online
* ``POST /api/system/gemma-source``    {"source": "auto" | "docker"}
* ``POST /api/system/probe``           probe every provider now (/models only - never wakes a model)
* ``POST /api/system/ask``             {"question": "why is it busy?"} - the system assistant (no AI model needed)
* ``GET  /api/system/self-heal``       what the self-healing watcher looks at, what is down and what it did
Jobs use the core APIs (``/api/jobs``, ``/api/jobs/{id}/cancel``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.guards import page, page_args
from app.core.rate_limit import hit_limit
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.skills import Skill
from app.services import monitor
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["system"])
NAV = [{"label": "System", "href": "/system", "icon": "gauge", "order": 10, "group": "System"}]


@router.get("/system", response_class=HTMLResponse, name="system_page")
async def system_page(user: CurrentUser) -> Response:
    return render("system/index.html", {"title": "System", "probe_s": monitor.PROBE_INTERVAL_S,
                                        "metrics_s": monitor.METRICS_INTERVAL_S})


@router.get("/api/system/overview")
async def api_overview(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return await monitor.overview(db)


@router.get("/api/system/latency")
async def api_latency(user: CurrentUser, db: DbSession, hours: float = 24, kind: str = "chat",
                      buckets: int = 24) -> dict[str, Any]:
    try:
        return await monitor.latency_stats(db, hours=hours, kind=kind, buckets=buckets)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/system/services")
async def api_services(user: CurrentUser, refresh: bool = False) -> dict[str, Any]:
    return await monitor.service_health(force=refresh)


@router.get("/api/system/gateway")
async def api_gateway(user: CurrentUser) -> dict[str, Any]:
    return await monitor.gateway_overview()


@router.get("/api/system/models")
async def api_models(user: CurrentUser, refresh: bool = False) -> dict[str, Any]:
    from app.services.model_manager import get_manager

    st = get_manager().status()
    return {"runtimes": st["runtimes"], "gpu_owner": st["gpu_owner"], "gpu_released": st["gpu_released"],
            "events": list(reversed(st["events"]))[:30], "dmr": await monitor.dmr_models(force=refresh),
            "gpu": await monitor.gpu_overview(force=refresh), "providers": monitor.provider_rows()}


@router.get("/api/system/skills")
async def api_skills(user: CurrentUser, db: DbSession, status: str = "", offset: int = 0,
                     limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    stmt = select(Skill)
    if status == "invalid":
        stmt = stmt.where(Skill.status.in_(("invalid", "tampered")))
    elif status:
        stmt = stmt.where(Skill.status == status[:16])
    rows = (await db.execute(stmt.order_by(Skill.status, Skill.name).offset(off).limit(lim + 1))).scalars().all()
    body = page([monitor.skill_dict(s) for s in rows[:lim]], off, lim, len(rows) > lim)
    body["counts"] = await monitor.skill_counts(db)
    return body


@router.get("/api/system/devices")
async def api_devices(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return await monitor.devices_overview(db)


class GemmaSource(BaseModel):
    source: str = Field(pattern="^(auto|docker)$")


@router.post("/api/system/gemma-source")
async def api_gemma_source(body: GemmaSource, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    source = await monitor.set_gemma_source(db, body.source)
    await audit("llm.gemma_source", source, {}, ip=request.client.host if request.client else None)
    from app.services.activity import log_activity

    await log_activity("Gemma source: " + ("auto - gateway first, Docker as fallback" if source == "auto"
                                           else "Docker only - the gateway is skipped"), source="llm",
                       user_id=user.id)
    await sync(user.id, "system", "gemma_source", None, {"gemma_source": source})
    await monitor.broadcast_metrics()
    return {"ok": True, "gemma_source": source}


@router.post("/api/system/probe")
async def api_probe(user: CurrentUser) -> dict[str, Any]:
    if not hit_limit("6/minute", "system-probe", str(user.id)):
        raise HTTPException(429, "Probes are limited to 6 per minute - the monitor also probes every minute.")
    results = await monitor.probe_all(force=True)
    await monitor.broadcast_metrics()
    return {"ok": True, "results": results}


class SystemQuestion(BaseModel):
    question: str = Field(default="", max_length=300)


@router.post("/api/system/ask")
async def api_ask(body: SystemQuestion, user: CurrentUser) -> dict[str, Any]:
    """Why is it busy, who is using the GPU, how many devices, connections - or "troubleshoot", which also repairs
    Elvin's own parts (app/services/self_heal.py)."""
    from app.services import self_heal, system_diag

    if not hit_limit("20/minute", "system-ask", str(user.id)):
        raise HTTPException(429, "That was a lot of questions at once - try again in a minute.")
    result = await system_diag.answer(body.question, troubleshoot=self_heal.get_healer().troubleshoot)
    return {"ok": True, **{k: result[k] for k in ("known", "topics", "summary", "lines")}}


@router.get("/api/system/self-heal")
async def api_self_heal(user: CurrentUser) -> dict[str, Any]:
    from app.services.self_heal import get_healer

    return get_healer().state()
