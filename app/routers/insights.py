"""News / Scams / Market pages and APIs (feeds, daily + "Update now", scam check, watchlist, history, Monte Carlo,
AI suggestions). Every change is pushed to all devices through Socket.IO ``sync`` events.

Each feed has a Local and a Global section (``region=local|global``; local needs the location from Settings), the
Market tab shows the local market (main index + local currency vs USD) and converted prices in the price
currency ("≈ EUR 1,234 (USD 1,342.10)")."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.insights import NewsItem
from app.services import currency, location
from app.services.insights import feeds, knowledge_bridge, market, scheduler
from app.services.insights.common import DISCLAIMERS
from app.services.queue import enqueue
from app.services.realtime import sync

router = APIRouter(tags=["insights"])
ROUTER_ORDER = 60
NAV = [
    {"label": "News", "href": "/insights/news", "icon": "news", "order": 10, "group": "Insights"},
    {"label": "Scams", "href": "/insights/scams", "icon": "shield", "order": 20, "group": "Insights"},
    {"label": "Market", "href": "/insights/market", "icon": "trend", "order": 30, "group": "Insights"},
]
TABS = {"news": "news", "scams": "scam", "market": "market"}


def _idem(request: Request, prefix: str) -> str | None:
    key = request.headers.get("x-idempotency-key", "").strip()
    return f"{prefix}:{key}"[:80] if key else None


# ----------------------------------------------------------------------------- pages
@router.get("/insights", include_in_schema=False)
async def insights_root(user: CurrentUser) -> RedirectResponse:
    return RedirectResponse("/insights/news", status_code=303)


@router.get("/insights/{tab}", response_class=HTMLResponse, name="insights_page")
async def insights_page(tab: str, user: CurrentUser) -> Response:
    if tab not in TABS:
        return RedirectResponse("/insights/news", status_code=303)
    titles = {"news": "News", "scams": "Scams", "market": "Market"}
    loc = await location.get_location()
    return render("insights/index.html", {
        "title": titles[tab], "tab": tab, "category": TABS[tab], "disclaimers": DISCLAIMERS, "location": loc,
        "fx_disclaimer": currency.DISCLAIMER,
        "hour": scheduler.daily_hour(),
        "feeds": {c: [f["name"] for f in feeds.feeds_for(c)] for c in feeds.CATEGORIES},
        "mc_limits": {"days": LIMITS["monte_carlo_days"], "paths": LIMITS["monte_carlo_paths"]},
        "watchlist_limit": LIMITS["watchlist_symbols"]})


# ----------------------------------------------------------------------------- feeds
class UpdateBody(BaseModel):
    categories: list[str] = Field(default_factory=lambda: list(feeds.CATEGORIES), max_length=3)
    market: bool = True


class ScamBody(BaseModel):
    text: str = Field(min_length=3, max_length=8000)


@router.get("/api/insights/items")
async def api_items(user: CurrentUser, db: DbSession, category: str = "news", q: str = "", offset: int = 0,
                    limit: int = 20, region: str = "") -> dict[str, Any]:
    if category not in feeds.CATEGORIES:
        raise HTTPException(400, "category must be news, scam or market")
    if region not in ("", "all", *feeds.REGIONS):
        raise HTTPException(400, "region must be local, global or all")
    off, lim = page_args(offset, limit, default=20, maximum=50)
    loc = await location.get_location(db)
    if region == "local" and not loc["known"]:
        out = page([], off, lim, False)
        out["location_needed"] = True
        return out
    rows, more = await feeds.list_items(db, category, q=q[:200], offset=off, limit=lim,
                                        region=region if region in feeds.REGIONS else None, country=loc["country"])
    return page([feeds.item_dict(r) for r in rows], off, lim, more)


@router.get("/api/insights/status")
async def api_status(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    status = await scheduler.get_status()
    counts = dict((await db.execute(select(NewsItem.category, func.count()).group_by(NewsItem.category))).all())
    status["counts"] = {c: int(counts.get(c, 0)) for c in feeds.CATEGORIES}
    status["feeds"] = {c: feeds.feeds_for(c) for c in feeds.CATEGORIES}
    loc = await location.get_location(db)
    status["location"] = loc
    status["local_feeds"] = {c: [{"name": f["name"]} for f in feeds.local_feeds_for(c, loc)] for c in feeds.CATEGORIES}
    return status


@router.post("/api/insights/update")
async def api_update(body: UpdateBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    cats = [c for c in body.categories if c in feeds.CATEGORIES]
    if not cats:
        raise HTTPException(400, "choose at least one of news, scam, market")
    job_id, created = await scheduler.enqueue_update(reason="manual", categories=cats, user_id=user.id,
                                                     market=body.market, idempotency_key=_idem(request, "upd"))
    await sync(user.id, "insights_status", "update", None, {"job_id": job_id, "queued": created})
    return {"job_id": job_id, "created": created}


@router.get("/api/insights/techniques")
async def api_techniques(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 12) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=12, maximum=50)
    rows, more = await knowledge_bridge.recent_techniques(db, offset=off, limit=lim)
    return page([knowledge_bridge.technique_dict(k) for k in rows], off, lim, more)


@router.post("/api/insights/scam-check")
async def api_scam_check(body: ScamBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    text = body.text.strip()
    if len(text) < 3:
        raise HTTPException(400, "paste the message you want to check")
    await spam_guard(user.id, f"scam:{text}")
    job_id = await enqueue("scam.check", {"text": text}, title="Scam check", user_id=user.id,
                           idempotency_key=_idem(request, "scam"))
    return {"job_id": job_id}


# ----------------------------------------------------------------------------- market
class SymbolBody(BaseModel):
    symbol: str = Field(min_length=1, max_length=40)
    name: str = Field(default="", max_length=120)


class RefreshBody(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=50)


class MonteCarloBody(BaseModel):
    symbol: str = Field(min_length=1, max_length=40)
    days: int = Field(default=252, ge=1, le=LIMITS["monte_carlo_days"])
    paths: int = Field(default=2000, ge=10, le=LIMITS["monte_carlo_paths"])
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)


class AdviceBody(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=8)
    risk: str = Field(default="moderate", pattern="^(conservative|moderate|aggressive)$")
    horizon: str = Field(default="1-3 years", max_length=40)


async def _rates_for_page() -> dict[str, Any]:
    """Cached rates without waiting on the network; a stale table is refreshed in the background."""
    table = await currency.get_rates(allow_fetch=False)
    if table.get("stale") and currency.fetch_allowed():
        from app.services import bg

        bg.spawn(currency.get_rates(), "fx-refresh")
    return table


def add_conversions(items: list[dict[str, Any]], price_ccy: str, table: dict[str, Any]) -> None:
    """``converted`` = {"value", "currency", "text": "≈ EUR 1,234 (USD 1,342.10)"} for priced items."""
    for item in items:
        ccy, price = item.get("currency"), item.get("last_price")
        if ccy == "GBX" and price is not None:  # London quotes are in pence
            ccy, price = "GBP", price / 100
        item["converted"] = currency.dual(price, ccy, price_ccy, table) if ccy else None


@router.get("/api/market/watchlist")
async def api_watchlist(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await market.ensure_watchlist(db)
    items = await market.watchlist(db)
    price = await currency.get_price_currency(db)
    table = await _rates_for_page()
    add_conversions(items, price["code"], table)
    out = page(items, 0, max(1, len(items)), False, total=len(items))
    out["limit_max"] = LIMITS["watchlist_symbols"]
    out["price_currency"] = price
    out["fx"] = {"as_of": table.get("as_of"), "stale": table.get("stale"), "available": table.get("available"),
                 "sources": currency.sources_public(table), "disclaimer": currency.DISCLAIMER}
    return out


@router.get("/api/market/local")
async def api_local_market(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The local market (main index + local currency vs USD) from the cache; missing data is fetched in the
    background once a day (``market.local_refresh``) and arrives with a ``market`` sync event."""
    from datetime import date

    loc = await location.get_location(db)
    data = await market.local_market(db, loc)
    data["location"] = loc
    if data.get("missing"):
        data["job_id"] = await enqueue("market.local_refresh", {}, title="Refresh the local market",
                                       lane="background", user_id=user.id,
                                       idempotency_key=f"local-market:{loc['country']}:{date.today().isoformat()}")
    return data


@router.post("/api/market/watchlist")
async def api_add_symbol(body: SymbolBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row = await market.add_symbol(db, body.symbol, body.name)
    except FileExistsError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    data = market.symbol_dict(row)
    await sync(user.id, "market", "create", row.id, data)
    data["job_id"] = await enqueue("market.refresh", {"symbols": [row.symbol]}, title=f"Prices for {data['display']}",
                                   lane="background", user_id=user.id)
    return data


@router.delete("/api/market/watchlist/{symbol_id}")
async def api_remove_symbol(symbol_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The page asks in a dialog first (the cached prices of the symbol are deleted too)."""
    row = await market.remove_symbol(db, symbol_id)
    if row is None:
        raise HTTPException(404, "symbol not found")
    await db.commit()
    await sync(user.id, "market", "delete", symbol_id)
    return {"ok": True}


@router.get("/api/market/history")
async def api_history(user: CurrentUser, db: DbSession, symbol: str, days: int = 365) -> dict[str, Any]:
    try:
        return await market.history_payload(db, symbol[:40], max(5, min(int(days), 365 * market.HISTORY_YEARS)))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/market/refresh")
async def api_refresh(body: RefreshBody, user: CurrentUser) -> dict[str, Any]:
    symbols: list[str] = []
    for raw in body.symbols:
        try:
            symbols.append(market.parse_symbol(raw).symbol)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    job_id = await enqueue("market.refresh", {"symbols": symbols}, title="Refresh market data", lane="background",
                           user_id=user.id)
    return {"job_id": job_id}


@router.post("/api/market/montecarlo")
async def api_montecarlo(body: MonteCarloBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    try:
        info = market.parse_symbol(body.symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    job_id = await enqueue("market.montecarlo", {"symbol": info.symbol, "days": body.days, "paths": body.paths,
                                                 "seed": body.seed},
                           title=f"Monte Carlo: {info.display} ({body.days} days)", user_id=user.id,
                           idempotency_key=_idem(request, "mc"))
    return {"job_id": job_id}


@router.get("/api/market/montecarlo/latest")
async def api_latest_mc(user: CurrentUser, db: DbSession, symbol: str) -> dict[str, Any]:
    from app.models.insights import Visualization
    from app.services.insights.viz import viz_dict

    try:
        info = market.parse_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    viz = (await db.execute(select(Visualization).where(Visualization.source_kind == "montecarlo",
                                                        Visualization.source_ref == info.symbol)
                            .order_by(Visualization.created_at.desc(), Visualization.id.desc()).limit(1))).scalar()
    return {"viz": viz_dict(viz, full=True) if viz else None}


@router.post("/api/market/advice")
async def api_advice(body: AdviceBody, request: Request, user: CurrentUser) -> dict[str, Any]:
    await spam_guard(user.id, f"advice:{','.join(body.symbols)}:{body.risk}:{body.horizon}")
    job_id = await enqueue("market.advice", {"symbols": body.symbols, "risk": body.risk, "horizon": body.horizon},
                           title="AI market suggestions", user_id=user.id, idempotency_key=_idem(request, "adv"))
    return {"job_id": job_id}


@router.get("/api/market/advice/latest")
async def api_latest_advice(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return {"viz": await market.latest_advice(db), "disclaimer": DISCLAIMERS["market"]}
