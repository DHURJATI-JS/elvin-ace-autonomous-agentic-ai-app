"""AI usage & cost of the coding agent: calls, tokens, latency and estimated cost per provider, plus simple
recommendations ("most tasks finished at medium effort", "the CPU Docker model answered most calls", ...).

* Rows come from ``ai_usage`` (written by the LLM router for every call, and by ``cloud_llm`` for the optional
  cloud Bug Hunt reviewers); health probes are left out.
* Local models (gateway Gemma, the GPU Qwen, the Docker models) cost nothing. Claude uses its public per-token
  prices from :data:`CLAUDE_PRICES_PER_MTOK` (the one place to update them); an OpenAI-compatible reviewer has no
  known price (shown as "n/a").
* ``provider_info`` describes who answered (label, model, CPU or not, fallback or first choice) - the code pages
  use it for the "a slower model is answering" banner.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.system import AiUsage, CodeTask

#: Public Claude API prices in US dollars per million tokens (input, output): Anthropic's first-party rates as
#: published in November 2026. Claude Haiku 5.5: prompts up to 100K tokens (longer prompts cost $0.50 / $2.50).
CLAUDE_PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-mythos-5-2": (8.00, 40.00),
    "claude-fable-5-1": (10.00, 50.00),
    "claude-mythos-5-1": (10.00, 50.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}
#: models that run on this computer or the user's own gateway: free
LOCAL_PROVIDERS = frozenset({"gateway", "docker_gemma", "docker_qwen", "gpu_qwen"})
CPU_PROVIDERS = frozenset({"docker_gemma", "docker_qwen"})
CLOUD_LABELS = {"claude": "Claude (cloud)", "openai": "OpenAI-compatible (cloud)"}
#: routes counted as "coding" (the planner's "general" calls are shared with the chat and not attributable)
CODE_ROUTES = ("code", "code_heavy", "bughunt")
EFFORTS = ("low", "medium", "high", "max")
FINISHED = ("done", "failed", "stopped", "interrupted", "declined", "expired")


def claude_price(model: str | None) -> tuple[float, float] | None:
    """(input, output) USD per million tokens of a Claude model id (exact id, else the longest known prefix)."""
    model = (model or "").strip().lower()
    if not model:
        return None
    if model in CLAUDE_PRICES_PER_MTOK:
        return CLAUDE_PRICES_PER_MTOK[model]
    best = max((k for k in CLAUDE_PRICES_PER_MTOK if model.startswith(k + "-")), key=len, default=None)
    return CLAUDE_PRICES_PER_MTOK[best] if best else None


#: The user's own costs (AI usage panel -> pencil), stored as the setting COSTS_KEY:
#: {"models": {"<provider>|<model>": {"input", "output", "currency"}}, "electricity": {"per_kwh", "watts", "currency"}}
COSTS_KEY = "ai.costs"


async def load_costs(db: AsyncSession) -> dict[str, Any]:
    from app.services.settings_store import get_setting

    value = await get_setting(db, COSTS_KEY, None)
    value = value if isinstance(value, dict) else {}
    models = {str(k): v for k, v in (value.get("models") or {}).items() if isinstance(v, dict)}
    power = value.get("electricity") if isinstance(value.get("electricity"), dict) else None
    return {"models": models, "electricity": power}


def custom_cost(costs: dict[str, Any], provider: str, model: str | None, tokens_in: int, tokens_out: int,
                seconds: float) -> tuple[float, str, str] | None:
    """(amount, currency, how) from the user's own prices: per token, else electricity for local models."""
    price = costs["models"].get(f"{provider}|{model or ''}") or costs["models"].get(f"{provider}|")
    if price is not None:
        amount = (tokens_in * float(price.get("input") or 0) + tokens_out * float(price.get("output") or 0)) / 1_000_000
        return round(amount, 6), str(price.get("currency") or "USD"), "your price"
    power = costs["electricity"]
    if power and provider in LOCAL_PROVIDERS:
        kwh = float(power.get("watts") or 0) / 1000 * seconds / 3600
        return round(kwh * float(power.get("per_kwh") or 0), 6), str(power.get("currency") or "USD"), "electricity"
    return None


def cost_usd(provider: str, model: str | None, tokens_in: int, tokens_out: int) -> float | None:
    """Estimated cost of calls: 0 for local models, Claude by its public prices, None when unknown."""
    if provider in LOCAL_PROVIDERS:
        return 0.0
    if provider == "claude":
        price = claude_price(model)
        if price is None:
            return None
        return round((tokens_in * price[0] + tokens_out * price[1]) / 1_000_000, 6)
    return None


def provider_info(name: str | None, route: str = "code") -> dict[str, Any] | None:
    """Who answered: label, model, whether it runs on the CPU, whether it was a fallback for ``route``."""
    if not name:
        return None
    if name == "openai":
        return {"provider": "openai", "label": CLOUD_LABELS["openai"], "model": get_settings().OPENAI_MODEL,
                "cpu": False, "cloud": True, "fallback": False}
    from app.services.llm_router import get_router

    router = get_router()
    p = router.providers.get(name)
    if p is None:
        return None
    first = None
    with contextlib.suppress(Exception):
        chain = router.chain(route)
        first = chain[0].name if chain else None
    return {"provider": p.name, "label": p.label, "model": p.model, "cpu": bool(p.cpu),
            "cloud": p.kind == "anthropic", "fallback": bool(first and first != p.name)}


def _label(provider: str) -> str:
    if provider in CLOUD_LABELS:
        return CLOUD_LABELS[provider]
    with contextlib.suppress(Exception):
        from app.services.llm_router import get_router

        p = get_router().providers.get(provider)
        if p is not None:
            return p.label
    return provider


async def summary(db: AsyncSession, *, days: int = 7, scope: str = "code") -> dict[str, Any]:
    """Usage per provider/model for the last ``days`` days (``scope`` = "code" routes or "all")."""
    days = max(1, min(90, int(days)))
    since = datetime.now(UTC) - timedelta(days=days)
    where = [AiUsage.created_at >= since, AiUsage.kind != "probe"]
    if scope == "code":
        where.append(AiUsage.route.in_(CODE_ROUTES))
    ok_sum = func.sum(case((AiUsage.ok.is_(True), 1), else_=0))
    rows = (await db.execute(
        select(AiUsage.provider, AiUsage.model, func.count(), ok_sum, func.sum(AiUsage.tokens_in),
               func.sum(AiUsage.tokens_out), func.avg(AiUsage.latency_ms))
        .where(*where).group_by(AiUsage.provider, AiUsage.model))).all()
    routes = dict((await db.execute(select(AiUsage.route, func.count()).where(*where)
                                    .group_by(AiUsage.route))).all())
    providers: list[dict[str, Any]] = []
    total = {"calls": 0, "ok": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "cost_unknown": 0}
    costs = await load_costs(db)
    show, to_usd = await _converter(db)
    for provider, model, calls, ok, t_in, t_out, latency in rows:
        calls, ok, t_in, t_out = int(calls or 0), int(ok or 0), int(t_in or 0), int(t_out or 0)
        seconds = float(latency or 0) / 1000 * calls
        own = custom_cost(costs, provider, model, t_in, t_out, seconds)
        cost = to_usd(own[0], own[1]) if own else cost_usd(provider, model, t_in, t_out)
        providers.append({"provider": provider, "model": model, "label": _label(provider),
                          "local": provider in LOCAL_PROVIDERS, "cpu": provider in CPU_PROVIDERS, "calls": calls,
                          "ok": ok, "failed": calls - ok, "tokens_in": t_in, "tokens_out": t_out,
                          "avg_latency_ms": int(latency or 0), "cost_usd": cost, "key": f"{provider}|{model or ''}",
                          "cost": None if cost is None else show(cost), "cost_source": own[2] if own else None,
                          "price": costs["models"].get(f"{provider}|{model or ''}")})
        total["calls"] += calls
        total["ok"] += ok
        total["tokens_in"] += t_in
        total["tokens_out"] += t_out
        if cost is None:
            total["cost_unknown"] += calls
        else:
            total["cost_usd"] = round(total["cost_usd"] + cost, 6)
    providers.sort(key=lambda p: (-p["calls"], p["provider"], p["model"] or ""))
    tasks = await task_stats(db, since)
    return {"days": days, "scope": scope, "since": since.isoformat(), "providers": providers, "total": total,
            "routes": {str(k): int(v) for k, v in routes.items()}, "tasks": tasks,
            "currency": show.code,
            "total_cost": show(total["cost_usd"]), "electricity": costs["electricity"],
            "recommendations": recommendations(providers, tasks, days=days),
            "pricing": {"claude_per_mtok": {k: {"input": v[0], "output": v[1]}
                                            for k, v in CLAUDE_PRICES_PER_MTOK.items()},
                        "note": "Local models cost nothing unless you set a price or electricity (pencil). Claude: "
                                "public per-token prices; cost is an estimate (the router estimates tokens from the "
                                "text length)."}}


class _Show:
    """Amounts in USD shown in the user's price currency."""

    def __init__(self, code: str, rate: float) -> None:
        self.code, self.rate = code, rate

    def __call__(self, usd: float) -> dict[str, Any]:
        return {"amount": round(usd * self.rate, 4), "currency": self.code}


async def _converter(db: AsyncSession) -> tuple[Any, Any]:
    """(usd -> {"amount", "currency"} in the price currency, (amount, currency) -> usd)."""
    from app.services import currency as fx

    code = (await fx.get_price_currency(db))["code"]
    table = await fx.get_rates(allow_fetch=False)  # the cached daily table; without it, USD as it is
    rate = fx.convert(1.0, "USD", code, table)
    show = _Show(code, rate) if rate else _Show("USD", 1.0)

    def to_usd(amount: float, cur: str) -> float:
        return round(fx.convert(amount, cur, "USD", table) or amount, 6)
    return show, to_usd


async def task_stats(db: AsyncSession, since: datetime) -> dict[str, Any]:
    """Finished coding tasks since ``since`` by effort level (CodeTask.plan is plain JSON: read in Python)."""
    rows = (await db.execute(select(CodeTask.status, CodeTask.plan).where(CodeTask.created_at >= since)
                             .order_by(CodeTask.id.desc()).limit(1000))).all()
    by_effort: dict[str, Counter[str]] = {e: Counter() for e in EFFORTS}
    for status, plan in rows:
        effort = str(((plan or {}).get("meta") or {}).get("effort") or "medium")
        by_effort.setdefault(effort, Counter())[status if status in FINISHED else "active"] += 1
    return {"total": len(rows),
            "by_effort": {e: {"done": c["done"], "failed": c["failed"] + c["interrupted"],
                              "stopped": c["stopped"] + c["declined"] + c["expired"], "active": c["active"],
                              "total": sum(c.values())} for e, c in by_effort.items()}}


def _money(value: float) -> str:
    return f"${value:,.2f}" if value >= 0.01 else f"${value:.4f}"


def recommendations(providers: list[dict[str, Any]], tasks: dict[str, Any], *, days: int) -> list[str]:
    """Plain-language hints from the numbers (never more than six)."""
    tips: list[str] = []
    calls = sum(p["calls"] for p in providers)
    by_effort = tasks.get("by_effort") or {}
    done = {e: v.get("done", 0) for e, v in by_effort.items()}
    total_done = sum(done.values())
    if total_done:
        effort, n = max(done.items(), key=lambda kv: (kv[1], -EFFORTS.index(kv[0]) if kv[0] in EFFORTS else 0))
        tips.append(f"Most tasks finished at {effort} effort ({n} of {total_done} finished tasks) - "
                    f"{effort} is a good default for this kind of work.")
    for effort in ("high", "max"):
        v = by_effort.get(effort) or {}
        if v.get("failed", 0) >= 2 and v.get("failed", 0) > v.get("done", 0):
            tips.append(f"{effort.capitalize()} effort failed {v['failed']} of {v.get('total', 0)} times - check "
                        "that the GPU coder is available, or split the request into smaller tasks.")
    if calls:
        cpu = sum(p["calls"] for p in providers if p.get("cpu"))
        if cpu * 2 > calls:
            tips.append(f"The CPU Docker models answered {round(100 * cpu / calls)}% of the calls - they are slower "
                        "and capped at medium effort. Switch the GPU coder on (QWEN_GPU_ENABLED) or keep the "
                        "gateway online for faster answers.")
        for p in providers:
            if p["calls"] >= 5 and p["failed"] * 5 > p["calls"]:
                tips.append(f"{p['label']} failed {p['failed']} of {p['calls']} calls - check it on the System page.")
            elif p["ok"] and p["avg_latency_ms"] > 60_000:
                tips.append(f"{p['label']} took {round(p['avg_latency_ms'] / 1000)} s per answer on average - "
                            "smaller requests (or a faster model) help.")
        cloud = sum(p["cost_usd"] or 0 for p in providers if p["provider"] == "claude")
        if cloud > 0:
            tips.append(f"Claude cost about {_money(cloud)} in the last {days} day(s); the local models cost nothing.")
    else:
        tips.append(f"No coding AI calls in the last {days} day(s).")
    return tips[:6]
