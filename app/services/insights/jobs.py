"""Queue job handlers of the insights package (pages enqueue them; tools inside chat turns call the services
directly). Every handler writes progressive lines to the terminal and syncs its results to every device."""

from __future__ import annotations

import logging
from typing import Any

from app.services.currency import default_currency
from app.services.insights import (
    chart_image,
    costs,
    excel,
    feeds,
    knowledge_bridge,
    market,
    scam,
    scheduler,
    trips,
    viz,
)
from app.services.insights.common import Reporter
from app.services.queue import JobContext, job_handler
from app.services.realtime import sync

logger = logging.getLogger(__name__)


@job_handler("insights.update", lane="background", timeout_s=1800, max_attempts=2,
             title="Update news, scams & market")
async def update_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    rep = Reporter.from_job(ctx)
    reason = str(payload.get("reason") or "manual")
    categories = [c for c in payload.get("categories") or feeds.CATEGORIES if c in feeds.CATEGORIES]
    with_market = bool(payload.get("market", True))
    result: dict[str, Any] = {"reason": reason}
    ok = True
    try:
        await _refresh_location_and_rates(rep)
        stats = await feeds.update_feeds(rep, categories, progress_span=(0.02, 0.6 if with_market else 0.85))
        result["feeds"] = {k: v for k, v in stats.items() if k not in ("new_items", "local_new_items")}
        # Only the trusted security feeds teach the knowledge base - local items come from a news search.
        untrusted = set((stats.get("local_new_items") or {}).get("scam") or [])
        scam_ids = [i for i in stats["new_items"].get("scam") or [] if i not in untrusted]
        if scam_ids:
            result["knowledge"] = await knowledge_bridge.learn_from_items(rep, scam_ids)
        if with_market:
            result["market"] = await market.refresh_all(rep, progress_span=(0.75, 0.95))
            local = await market.refresh_local(rep)
            if local["updated"] or local["errors"]:
                result["local_market"] = local
        errors = len(result["feeds"]["errors"]) + len((result.get("market") or {}).get("errors") or [])
        new = sum(c["new"] for c in result["feeds"]["categories"].values())
        await rep.progress(1.0, f"Update finished: {new} new item(s)" + (f", {errors} source error(s)" if errors
                                                                           else ""))
        ok = stats["feeds_total"] > len(stats["errors"])  # at least one feed answered
        return result
    except Exception as exc:
        ok = False
        result["error"] = str(exc)[:300]
        raise
    finally:
        await scheduler.save_status(result, reason=reason, ok=ok)
        await sync(ctx.user_id, "insights_status", "update", None, {"reason": reason, "ok": ok})


async def _refresh_location_and_rates(rep: Reporter) -> None:
    """Daily: an automatic location picks up new "I live in ..." memories; exchange rates are refreshed."""
    from app.services import currency, location

    try:
        await location.refresh_auto()
        currency.reset_cache()
        table = await currency.get_rates()
        if table.get("available"):
            await rep.log(f"Exchange rates as of {table.get('as_of') or 'unknown date'}"
                          + (" (offline - cached)" if table.get("stale") else ""), "info")
    except Exception as exc:  # noqa: BLE001 - feeds still update
        logger.warning("insights: location / exchange rates not refreshed: %s", exc)


@job_handler("market.local_refresh", lane="background", timeout_s=600, max_attempts=1,
             title="Refresh the local market")
async def market_local_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await market.refresh_local(Reporter.from_job(ctx))


@job_handler("market.refresh", lane="background", timeout_s=900, max_attempts=2, title="Refresh market data")
async def market_refresh_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    rep = Reporter.from_job(ctx)
    symbols = [str(s) for s in payload.get("symbols") or []] or None
    return await market.refresh_all(rep, symbols, progress_span=(0.05, 1.0))


@job_handler("market.montecarlo", lane="interactive", timeout_s=600, max_attempts=1, title="Monte Carlo simulation")
async def montecarlo_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    rep = Reporter.from_job(ctx)
    seed = payload.get("seed")
    return await market.run_montecarlo(rep, str(payload["symbol"]), days=int(payload.get("days") or 252),
                                       paths=int(payload.get("paths") or 2000),
                                       seed=int(seed) if seed is not None else None, chat_id=ctx.chat_id)


@job_handler("market.advice", lane="interactive", timeout_s=900, max_attempts=1, title="AI market suggestions")
async def advice_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    rep = Reporter.from_job(ctx)
    return await market.market_advice(rep, payload.get("symbols") or None, risk=str(payload.get("risk") or
                                                                                    "moderate"),
                                      horizon=str(payload.get("horizon") or "1-3 years"), chat_id=ctx.chat_id)


@job_handler("scam.check", lane="interactive", timeout_s=300, max_attempts=1, title="Scam check")
async def scam_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    await ctx.step("Checking the message for scam signals")
    result = await scam.check_text(str(payload.get("text") or ""), user_id=ctx.user_id, source="scam-tab")
    await ctx.log(f"Scam check: {result['verdict']} ({result['score']}/100)",
                  level="warn" if result["verdict"] != "safe" else "ok")
    return result


@job_handler("viz.ask", lane="interactive", timeout_s=600, max_attempts=1, title="Answer a chart question")
async def viz_ask_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await viz.answer_question(Reporter.from_job(ctx), int(payload["question_id"]))


@job_handler("data.analyze_sheet", lane="interactive", timeout_s=900, max_attempts=1, title="Analyze spreadsheet")
async def analyze_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await excel.analyze_sheet(Reporter.from_job(ctx), int(payload["file_id"]),
                                     sheet=payload.get("sheet") or None, chat_id=ctx.chat_id)


@job_handler("data.chart_from_image", lane="interactive", timeout_s=600, max_attempts=1, title="Chart from image")
async def chart_image_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await chart_image.chart_from_image(Reporter.from_job(ctx), int(payload["file_id"]), chat_id=ctx.chat_id)


@job_handler("planner.trip", lane="interactive", timeout_s=1800, max_attempts=1, title="Plan a trip")
async def trip_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    p = payload
    return await trips.plan_trip(Reporter.from_job(ctx), destination=str(p.get("destination") or ""),
                                 days=int(p.get("days") or 1), budget=p.get("budget"),
                                 currency=await default_currency(p.get("currency")),
                                 interests=p.get("interests") or [],
                                 travelers=int(p.get("travelers") or 1), start_date=p.get("start_date") or None,
                                 pace=str(p.get("pace") or "balanced"), notes=str(p.get("notes") or ""),
                                 chat_id=ctx.chat_id)


@job_handler("planner.plan", lane="interactive", timeout_s=1200, max_attempts=1, title="Make a plan")
async def plan_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await trips.make_plan(Reporter.from_job(ctx), kind=str(payload.get("kind") or "day"),
                                 brief=str(payload.get("brief") or ""), days=payload.get("days"),
                                 currency=await default_currency(payload.get("currency")), chat_id=ctx.chat_id)


@job_handler("planner.export", lane="interactive", timeout_s=900, max_attempts=1, title="Export plan to a document")
async def export_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await trips.export_to_office(Reporter.from_job(ctx), int(payload["plan_id"]))


@job_handler("estimate.from_drawing", lane="interactive", timeout_s=1500, max_attempts=1,
             title="Cost estimate from a drawing")
async def estimate_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    p = payload
    return await costs.estimate_from_drawing(Reporter.from_job(ctx), int(p["file_id"]), answers=p.get("answers") or {},
                                             force=bool(p.get("force")),
                                             currency=await default_currency(p.get("currency")),
                                             quantity=int(p.get("quantity") or 1), notes=str(p.get("notes") or ""),
                                             estimate_id=p.get("estimate_id"), chat_id=ctx.chat_id)


@job_handler("receipts.to_sheet", lane="interactive", timeout_s=1500, max_attempts=1,
             title="Receipts to spreadsheet")
async def receipts_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await costs.receipts_to_sheet(Reporter.from_job(ctx), [int(f) for f in payload.get("file_ids") or []],
                                         chat_id=ctx.chat_id)
