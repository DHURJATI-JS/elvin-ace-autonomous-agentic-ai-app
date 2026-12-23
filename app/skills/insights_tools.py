"""Insights tools for the planner / skills (names and arguments fixed by docs/TOOLS.md).

news.latest · news.update · scam.check · market.quote · market.history · market.montecarlo · market.advice ·
data.analyze_sheet · data.chart_from_image · viz.create · viz.ask · planner.trip · planner.plan ·
estimate.from_drawing · receipts.to_sheet

Tools run inside the chat-turn job, so they call the services directly (no nested jobs) and report progress through
the ToolContext. Location aware: ``news.latest`` takes ``region`` ("local" = the user's country / city from Settings:
"local news", "scams near me"), ``market.quote`` takes the symbol "local" ("my local market": main index + local
currency vs USD) and every money-producing tool defaults to the user's price currency (Settings -> Location).
File tools only open files granted to the chat (files.request_access). Results never claim success they did not
achieve: failures come back as ``{"ok": False, "error": ...}``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable
from typing import Any

from fastapi import HTTPException

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.services import currency as currency_svc
from app.services import location, table_values
from app.services.insights import chart_image, costs, excel, feeds, market, scam, scheduler, trips
from app.services.insights import viz as viz_svc
from app.services.insights.common import DISCLAIMERS, Reporter, one_line
from app.services.llm_router import LLMUnavailable, StreamBroken
from app.skills import routing
from app.skills.tools import ToolContext, tool

logger = logging.getLogger(__name__)
CATEGORY = "insights"


async def _safe(coro: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    try:
        return await coro
    except LLMUnavailable as exc:
        return {"ok": False, "error": f"No AI model is reachable right now ({str(exc)[:200]}).", "retryable": True}
    except StreamBroken as exc:  # the skill handler crashed with it (training, 2026-12-22)
        return {"ok": False, "error": f"The AI model stopped in the middle of its answer ({str(exc)[:200]}). Please "
                                      "try again.", "retryable": True}
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    except (ValueError, LookupError, PermissionError, market.SourceBlocked) as exc:
        return {"ok": False, "error": str(exc)[:500] or type(exc).__name__}


def _chart_artifact(viz_id: int, title: str) -> dict[str, Any]:
    return {"type": "chart", "url": f"/charts/{viz_id}", "title": title, "viz_id": viz_id}


# ----------------------------------------------------------------------------- news / scams
_LOCAL_HINT = re.compile(r"\b(?:local|near\s+me|nearby|around\s+me|in\s+my\s+(?:area|city|town|country|region))\b",
                         re.I)

@tool("news.latest", "Latest stored news, scam alerts or market news (optionally matching a query). region "
                     "\"local\" = the user's own country / city (\"local news\", \"scams near me\", \"my local "
                     "market news\"), \"global\" = world sources, \"all\" (default) = both.",
      category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["category"],
          "properties": {"category": {"type": "string", "enum": ["news", "scam", "market"]},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                         "query": {"type": "string", "maxLength": 200},
                         "region": {"type": "string", "enum": ["local", "global", "all"]}}})
async def news_latest(ctx: ToolContext, category: str, limit: int = 8, query: str = "",
                      region: str = "all") -> dict[str, Any]:
    loc = await location.get_location()
    note = None
    if region == "all" and _LOCAL_HINT.search(query or ""):  # {"query": "scams near me"} means the local section
        region = "local"
        query = " ".join(_LOCAL_HINT.sub(" ", query).split())
    if region == "local" and not loc["known"]:
        region = "global"
        note = ("The user's location is not set, so these are GLOBAL items. Local items need the location: Settings "
                "-> Location (or the user can tell you where they live).")
    async with get_sessionmaker()() as db:
        rows, _ = await feeds.list_items(db, category, q=query, limit=limit,
                                         region=region if region in feeds.REGIONS else None, country=loc["country"])
        status = await scheduler.get_status()
    items = []
    for r in rows:
        d = feeds.item_dict(r)
        item = {k: v for k, v in d.items() if k in ("title", "url", "feed", "published_at", "summary")}
        item["summary"] = one_line(item["summary"], 300)
        item["section"] = "local" if d.get("region") else "global"
        items.append(item)
    if region == "local" and not items:
        note = (f"No local {category} items for {loc['label']} are stored yet - news.update fetches them "
                "(local Google News search).")
    out = {"ok": True, "category": category, "region": region, "items": items, "last_update": status.get("last_ok"),
           "location": loc["label"] or None,
           "disclaimer": DISCLAIMERS["scam" if category == "scam" else "news"],
           "artifacts": [{"type": "link", "url": f"/insights/{'scams' if category == 'scam' else category}",
                          "title": f"Open {category} feed"}]}
    if note:
        out["note"] = note
    return out


@tool("news.update", "Fetch news, scam and market feeds and market prices now (runs in the background; progress "
                     "in the terminal).", category=CATEGORY, params={
          "type": "object", "additionalProperties": False,
          "properties": {"categories": {"type": "array", "maxItems": 3,
                                        "items": {"type": "string", "enum": ["news", "scam", "market"]}}}})
async def news_update(ctx: ToolContext, categories: list[str] | None = None) -> dict[str, Any]:
    job_id, created = await scheduler.enqueue_update(reason="manual", categories=categories or None,
                                                     user_id=ctx.user_id)
    return {"ok": True, "job_id": job_id, "queued": created,
            "message": "Update started - new items appear on every device as they arrive." if created else
            "An update is already running - its results will appear automatically."}


@tool("scam.check", "Check a message / e-mail / chat text for scam, phishing or manipulation (rules + learned "
                    "techniques + AI verdict with reasons).", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["text"],
          "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 8000}}})
async def scam_check(ctx: ToolContext, text: str) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await scam.check_text(text, user_id=ctx.user_id, source=ctx.skill or "tool")
        res["disclaimer"] = DISCLAIMERS["scam"]
        return res
    return await _safe(run())


# ----------------------------------------------------------------------------- market
_SYMBOL = {"type": "string", "minLength": 1, "maxLength": 40}


async def _local_market(ctx: ToolContext) -> dict[str, Any]:
    """"My local market": the main index of the user's country and the local currency against USD."""
    loc = await location.get_location()
    if not loc["known"]:
        return {"ok": False, "error": "The user's location is not set - ask where they live or point them to "
                                      "Settings -> Location; then the local market can be shown."}
    rep = Reporter.from_tool(ctx)
    for _role, info in market.local_symbols(loc["country"]):
        try:
            await market.ensure_history(info, rep)
        except Exception as exc:  # noqa: BLE001 - report what is missing instead of failing the whole answer
            await rep.log(f"{info.display}: no data ({str(exc)[:120]})", "warn")
    async with get_sessionmaker()() as db:
        data = await market.local_market(db, loc)
    items = [{"what": "main stock index" if i["role"] == "index" else "local currency per 1 USD",
              "symbol": i["display"], "name": i["name"], "value": i["last_price"], "as_of": i["as_of"],
              "change_1d_pct": round(i["change_pct"], 2) if i["change_pct"] is not None else None}
             for i in data["items"]]
    return {"ok": True, "local": True, "location": loc["label"], "currency": data.get("currency"), "items": items,
            "missing": data.get("missing") or [],
            "note": None if data.get("has_index") else f"No main stock index is configured for {loc['label']}.",
            "disclaimer": DISCLAIMERS["market"],
            "artifacts": [{"type": "link", "url": "/insights/market", "title": "Open the market page"}]}


_PER_MONTH = re.compile(r"([$€£₹¥]?\s?\d[\d,.]*\s*(?:[$€£₹¥]|[a-z]{3,8})?)\s*(?:a|per|each|every)\s+month\b", re.I)


def _ticker(symbol: str) -> str:
    """"Apple" -> "aapl.us": the names are in the skill file (market-analyst, routing "names")."""
    return routing.rules("market-analyst").names["symbols"].get(" ".join(symbol.lower().split()), symbol)


@tool("market.quote", "Latest daily close and recent change for a stock, index, FX pair or crypto (e.g. AAPL, "
                      "^SPX, EURUSD, BTC). symbol \"local\" = the user's local market (their country's main index "
                      "and local currency vs USD).", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["symbol"], "properties": {"symbol": _SYMBOL}})
async def market_quote(ctx: ToolContext, symbol: str) -> dict[str, Any]:
    if " ".join(symbol.lower().split()) in market.LOCAL_WORDS:
        return await _safe(_local_market(ctx))

    async def run() -> dict[str, Any]:
        info = market.parse_symbol(_ticker(symbol))
        await market.ensure_history(info, Reporter.from_tool(ctx))
        async with get_sessionmaker()() as db:
            quotes = await market.quotes_for(db, info.symbol, 400)
        if not quotes:
            raise LookupError(f"no price data for {info.display}")
        st = market.stats_from_series([q.day for q in quotes], [q.close for q in quotes],
                                      periods=info.periods_per_year)
        out = {"ok": True, "symbol": info.display, "name": info.name, "kind": info.kind, "price": st["last"],
               "as_of": st["last_day"], "change_1d_pct": st["change_1d"], "change_1m_pct": st["change_1m"],
               "change_1y_pct": st["change_1y"], "volatility_1y_pct": st["volatility_1y"],
               "note": "Daily closing prices (may be delayed).", "disclaimer": DISCLAIMERS["market"]}
        ccy = market.quote_currency(info)
        if ccy:
            price, src = (st["last"] / 100, "GBP") if ccy == "GBX" else (st["last"], ccy)
            target = await currency_svc.default_currency(None)
            converted = currency_svc.dual(price, src, target, await currency_svc.get_rates(allow_fetch=False))
            out["currency"] = ccy
            if converted:
                out["price_in_user_currency"] = converted["text"]
                out["fx_note"] = currency_svc.DISCLAIMER
        return out
    return await _safe(run())


@tool("market.history", "Daily price history summary for a symbol (optionally saved as a chart).", category=CATEGORY,
      params={"type": "object", "additionalProperties": False, "required": ["symbol"],
              "properties": {"symbol": _SYMBOL, "days": {"type": "integer", "minimum": 5, "maximum": 1825},
                             "chart": {"type": "boolean"}}})
async def market_history(ctx: ToolContext, symbol: str, days: int = 365, chart: bool = False) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        info = market.parse_symbol(_ticker(symbol))
        await market.ensure_history(info, Reporter.from_tool(ctx))
        async with get_sessionmaker()() as db:
            payload = await market.history_payload(db, info.symbol, days)
            quotes = await market.quotes_for(db, info.symbol, days)
        if not quotes:
            raise LookupError(f"no price data for {info.display}")
        idx = market.downsample(len(quotes), 60)
        out = {"ok": True, "symbol": info.display, "name": payload["name"], "days": len(quotes),
               "stats": payload["stats"], "closes": [[quotes[i].day.isoformat(), round(quotes[i].close, 4)]
                                                     for i in idx],
               "disclaimer": DISCLAIMERS["market"], "artifacts": []}
        if chart and payload["spec"]:
            st = payload["stats"]
            viz = await viz_svc.save_viz(
                title=f"{info.display} price history ({len(quotes)} days)", source_kind="market",
                source_ref=info.symbol, chart=payload["spec"], data={"symbol": info.symbol, "stats": st},
                insight=f"**{info.display}** last close {st.get('last')} on {st.get('last_day')}; 1-year change "
                        f"{(st.get('change_1y') or 0):+.1f}%, volatility {(st.get('volatility_1y') or 0):.1f}%/yr."
                        f"\n\n_{DISCLAIMERS['market']}_", chat_id=ctx.chat_id, user_id=ctx.user_id)
            out["viz_id"] = viz["id"]
            out["artifacts"] = [_chart_artifact(viz["id"], viz["title"])]
        return out
    return await _safe(run())


@tool("market.montecarlo", "Monte Carlo simulation (GBM from past log returns) of a symbol's price: percentile fan, "
                           "probability of loss, VaR/CVaR. Saved as a visualization.", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["symbol"],
          "properties": {"symbol": _SYMBOL,
                         "days": {"type": "integer", "minimum": 1, "maximum": LIMITS["monte_carlo_days"]},
                         "paths": {"type": "integer", "minimum": 10, "maximum": LIMITS["monte_carlo_paths"]},
                         "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647}}})
async def market_montecarlo(ctx: ToolContext, symbol: str, days: int = 252, paths: int = 2000,
                            seed: int | None = None) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await market.run_montecarlo(Reporter.from_tool(ctx), _ticker(symbol), days=days, paths=paths, seed=seed,
                                          chat_id=ctx.chat_id)
        res["artifacts"] = [_chart_artifact(res["viz_id"], f"Monte Carlo - {res['symbol']}")]
        res["disclaimer"] = DISCLAIMERS["market"]
        return res
    return await _safe(run())


def _as_percent(value: float, said: str) -> float:
    """A percentage as the user meant it. The model sent 0.06 for "6%" (live check: the projection assumed 0.1% a
    year), so a value under 1 is read as a fraction - unless the user's own text has that figure ("at 0.5%")."""
    if 0 < abs(value) < 1:
        written = [float(n) for n in re.findall(r"(\d+(?:\.\d+)?)\s*%", said)]
        return value if any(abs(n - value) < 1e-9 for n in written) else value * 100
    return value


@tool("market.project_savings", "Project regular investing: a monthly amount for N years at an assumed yearly return "
                                "(e.g. $1,000 a month for 10 years at 7%), simulated with volatility -> percentile "
                                "outcomes, total paid in, chance of ending below it. Saved as a visualization.",
      category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["monthly", "years", "annual_return"],
          "properties": {"monthly": {"type": "number", "minimum": 0, "maximum": 10_000_000},
                         "years": {"type": "integer", "minimum": 1, "maximum": 60},
                         "annual_return": {"type": "number", "minimum": -50, "maximum": 50,
                                           "description": "percent per year, e.g. 7"},
                         "volatility": {"type": "number", "minimum": 0, "maximum": 80,
                                        "description": "percent per year, default 15"},
                         "initial": {"type": "number", "minimum": 0, "maximum": 100_000_000},
                         "paths": {"type": "integer", "minimum": 100, "maximum": LIMITS["monte_carlo_paths"]},
                         "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
                         "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$",
                                      "description": "ISO code; default = the user's price currency"}}})
async def market_project_savings(ctx: ToolContext, monthly: float, years: int, annual_return: float,
                                 volatility: float = 15.0, initial: float = 0.0, paths: int = 2000,
                                 seed: int | None = None, currency: str | None = None) -> dict[str, Any]:
    said = str((ctx.extra or {}).get("user_text") or "")
    annual_return, volatility = _as_percent(annual_return, said), _as_percent(volatility, said)
    m = _PER_MONTH.search(said)
    meant = table_values.read_money(m.group(1))[1] if m and currency is None else ()  # "$" can be several

    async def run() -> dict[str, Any]:
        money = await currency_svc.default_currency(currency)
        if meant and money not in meant:  # "200 euros per month" is not 200 rupees
            money = meant[0]
        res = await market.run_savings_projection(Reporter.from_tool(ctx), monthly=monthly, years=years,
                                                  annual_return=annual_return / 100, volatility=volatility / 100,
                                                  initial=initial, paths=paths, seed=seed, chat_id=ctx.chat_id,
                                                  currency=money)
        res["artifacts"] = [_chart_artifact(res["viz_id"], f"Savings projection - {years} years")]
        res["disclaimer"] = DISCLAIMERS["market"]
        return res
    return await _safe(run())


@tool("market.advice", "AI investment suggestions for the watchlist (educational, clearly labelled not financial "
                       "advice), stored with a performance chart.", category=CATEGORY, params={
          "type": "object", "additionalProperties": False,
          "properties": {"symbols": {"type": "array", "maxItems": 8, "items": _SYMBOL},
                         "risk": {"type": "string", "enum": ["conservative", "moderate", "aggressive"]},
                         "horizon": {"type": "string", "maxLength": 40}}})
async def market_advice(ctx: ToolContext, symbols: list[str] | None = None, risk: str = "moderate",
                        horizon: str = "1-3 years") -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await market.market_advice(Reporter.from_tool(ctx), symbols, risk=risk, horizon=horizon,
                                         chat_id=ctx.chat_id)
        res["artifacts"] = [_chart_artifact(res["viz_id"], "AI market suggestions")]
        res["disclaimer"] = DISCLAIMERS["market"]
        return res
    return await _safe(run())


# ----------------------------------------------------------------------------- data / charts
@tool("data.analyze_sheet", "Analyze a spreadsheet the user granted to this chat (xlsx/csv): types, missing data, "
                            "distributions, correlations, trends, categories, outliers -> charts + summary + "
                            "suggestions.", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["file_id"],
          "properties": {"file_id": {"type": "integer", "minimum": 1}, "sheet": {"type": "string", "maxLength": 120}}})
async def data_analyze_sheet(ctx: ToolContext, file_id: int, sheet: str | None = None) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await excel.analyze_sheet(Reporter.from_tool(ctx), file_id, sheet=sheet, chat_id=ctx.chat_id)
        res["artifacts"] = [_chart_artifact(res["viz_id"], f"Analysis - {res['file']}")]
        return res
    return await _safe(run())


@tool("data.chart_from_image", "Detect a chart in an image / PDF the user granted, extract its data table and re-plot "
                               "it as an interactive chart.", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["file_id"],
          "properties": {"file_id": {"type": "integer", "minimum": 1}}})
async def data_chart_from_image(ctx: ToolContext, file_id: int) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await chart_image.chart_from_image(Reporter.from_tool(ctx), file_id, chat_id=ctx.chat_id)
        if res.get("is_chart"):
            res["artifacts"] = [_chart_artifact(res["viz_id"], f"Chart from {res['file']}")]
        res["disclaimer"] = DISCLAIMERS["ocr"]
        return res
    return await _safe(run())


@tool("viz.create", "Save a chart (Chart.js-like spec: {charts: [{type, title, labels, datasets: [{label, data}]}]} "
                    "or one chart object) with its data and an insight; it gets an Ask-AI box.", category=CATEGORY,
      params={"type": "object", "additionalProperties": False, "required": ["title", "chart"],
              "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 200},
                             "chart": {"type": "object"}, "data": {"type": "object"},
                             "insight": {"type": "string", "maxLength": 20000},
                             "source_kind": {"type": "string", "enum": list(viz_svc.SOURCE_KINDS)}}})
async def viz_create(ctx: ToolContext, title: str, chart: dict[str, Any], data: dict[str, Any] | None = None,
                     insight: str = "", source_kind: str | None = None) -> dict[str, Any]:
    kind = source_kind or ("product" if (ctx.skill or "") in ("price-tracker", "products") else "data")

    async def run() -> dict[str, Any]:
        out = await viz_svc.save_viz(title=title, source_kind=kind, chart=chart, data=data or {}, insight=insight,
                                     chat_id=ctx.chat_id, user_id=ctx.user_id)
        return {"ok": True, "viz_id": out["id"], "url": out["url"], "charts": out["charts"],
                "disclaimer": out.get("disclaimer"), "artifacts": [_chart_artifact(out["id"], out["title"])]}
    return await _safe(run())


@tool("viz.ask", "Ask the AI a question about a stored visualization; the question and answer are stored with it.",
      category=CATEGORY, params={"type": "object", "additionalProperties": False, "required": ["viz_id", "question"],
                                 "properties": {"viz_id": {"type": "integer", "minimum": 1},
                                                "question": {"type": "string", "minLength": 2, "maxLength": 2000}}})
async def viz_ask(ctx: ToolContext, viz_id: int, question: str) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        from app.services.realtime import sync

        async with get_sessionmaker()() as db:
            q = await viz_svc.add_question(db, viz_id, question)
            await db.commit()
            qd = viz_svc.question_dict(q)
        await sync(ctx.user_id, "vizq", "create", qd["id"], qd)
        res = await viz_svc.answer_question(Reporter.from_tool(ctx), qd["id"])
        res["artifacts"] = [_chart_artifact(viz_id, "Open the chart")]
        return res
    return await _safe(run())


# ----------------------------------------------------------------------------- planner / estimates
@tool("planner.trip", "Plan a trip: web search for sights, transport and stays, then a detailed visual plan (day-by-"
                      "day timeline, budget chart, packing checklist, places with links, sources).", category=CATEGORY,
      params={"type": "object", "additionalProperties": False, "required": ["destination", "days"],
              "properties": {"destination": {"type": "string", "minLength": 2, "maxLength": 120},
                             "days": {"type": "integer", "minimum": 1, "maximum": trips.MAX_TRIP_DAYS},
                             "budget": {"type": "number", "minimum": 0},
                             "interests": {"type": "array", "maxItems": 10, "items": {"type": "string",
                                                                                      "maxLength": 40}},
                             "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$"},
                             "travelers": {"type": "integer", "minimum": 1, "maximum": 20},
                             "start_date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                             "pace": {"type": "string", "enum": ["relaxed", "balanced", "packed"]}}})
async def planner_trip(ctx: ToolContext, destination: str, days: int, budget: float | None = None,
                       interests: list[str] | None = None, currency: str | None = None, travelers: int = 1,
                       start_date: str | None = None, pace: str = "balanced") -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await trips.plan_trip(Reporter.from_tool(ctx), destination=destination, days=days, budget=budget,
                                    currency=await currency_svc.default_currency(currency), interests=interests,
                                    travelers=travelers,
                                    start_date=start_date, pace=pace, chat_id=ctx.chat_id)
        res["artifacts"] = [{"type": "link", "url": res["url"], "title": res["title"]}]
        if res.get("viz_id"):
            res["artifacts"].append(_chart_artifact(res["viz_id"], f"Budget - {res['title']}"))
        res["disclaimer"] = DISCLAIMERS["planner"]
        return res
    return await _safe(run())


@tool("planner.plan", "Make a day plan, study plan or business plan (visual timeline, checklist, milestones, budget).",
      category=CATEGORY, params={"type": "object", "additionalProperties": False, "required": ["kind", "brief"],
                                 "properties": {"kind": {"type": "string", "enum": ["day", "study", "business"]},
                                                "brief": {"type": "string", "minLength": 3, "maxLength": 2000},
                                                "days": {"type": "integer", "minimum": 1, "maximum": 365},
                                                "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$"}}})
async def planner_plan(ctx: ToolContext, kind: str, brief: str, days: int | None = None,
                       currency: str | None = None) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await trips.make_plan(Reporter.from_tool(ctx), kind=kind, brief=brief, days=days,
                                    currency=await currency_svc.default_currency(currency), chat_id=ctx.chat_id)
        res["artifacts"] = [{"type": "link", "url": res["url"], "title": res["title"]}]
        res["disclaimer"] = DISCLAIMERS["planner"]
        return res
    return await _safe(run())


@tool("estimate.from_drawing", "Cost estimate from a machine / technical drawing (image or PDF the user granted): "
                               "lists components, asks clarifying questions when unsure, searches prices and returns a "
                               "low / likely / high range with sources.", category=CATEGORY, params={
          "type": "object", "additionalProperties": False, "required": ["file_id"],
          "properties": {"file_id": {"type": "integer", "minimum": 1},
                         "answers": {"type": "object", "additionalProperties": {"type": "string", "maxLength": 500}},
                         "force": {"type": "boolean"}, "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$"},
                         "quantity": {"type": "integer", "minimum": 1, "maximum": 100000},
                         "notes": {"type": "string", "maxLength": 600},
                         "estimate_id": {"type": "integer", "minimum": 1}}})
async def estimate_from_drawing(ctx: ToolContext, file_id: int, answers: dict[str, str] | None = None,
                                force: bool = False, currency: str | None = None, quantity: int = 1, notes: str = "",
                                estimate_id: int | None = None) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await costs.estimate_from_drawing(Reporter.from_tool(ctx), file_id, answers=answers, force=force,
                                                currency=await currency_svc.default_currency(currency),
                                                quantity=quantity, notes=notes,
                                                estimate_id=estimate_id, chat_id=ctx.chat_id)
        res["artifacts"] = [{"type": "link", "url": res["url"], "title": "Open the estimate"}]
        if res.get("viz_id"):
            res["artifacts"].append(_chart_artifact(res["viz_id"], "Cost range per component"))
        res["disclaimer"] = DISCLAIMERS["estimate"]
        return res
    return await _safe(run())


@tool("receipts.to_sheet", "Turn receipt photos / PDFs the user granted into a clean spreadsheet (OCR + AI). "
                           "All-or-nothing: nothing is saved unless every receipt is read.", category=CATEGORY,
      params={"type": "object", "additionalProperties": False, "required": ["file_ids"],
              "properties": {"file_ids": {"type": "array", "minItems": 1, "maxItems": 30,
                                          "items": {"type": "integer", "minimum": 1}}}})
async def receipts_to_sheet(ctx: ToolContext, file_ids: list[int]) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        res = await costs.receipts_to_sheet(Reporter.from_tool(ctx), file_ids, chat_id=ctx.chat_id)
        res["artifacts"] = [{"type": "file", "url": res["file"]["download_url"], "title": res["file"]["name"]}]
        if res.get("viz_id"):
            res["artifacts"].append(_chart_artifact(res["viz_id"], "Receipts spending"))
        res["disclaimer"] = DISCLAIMERS["receipts"]
        return res
    return await _safe(run())


# Built-in skill handlers live in app/skills/handlers/*; import them here so they register even when that folder is
# not (yet) a regular package.
def _load_handlers() -> None:
    import importlib

    for name in ("market_analyst", "excel_analyst", "trip_planner", "cost_estimator"):
        try:
            importlib.import_module(f"app.skills.handlers.{name}")
        except Exception:  # never break tool registration because of a handler
            logger.exception("could not load skill handler %s", name)


_load_handlers()
