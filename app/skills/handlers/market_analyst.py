"""Built-in skill handler ``market-analyst``: quotes, price history, Monte Carlo simulations and AI investment
suggestions - always labelled *not financial advice* - and, with the overview of a symbol, the latest market headlines
and scam alerts the app has stored.

Args (all optional when the request text says it): ``symbol`` / ``symbols``, ``action``
(full | quote | history | montecarlo | advice), ``days`` (horizon), ``paths``, ``seed``, ``risk``
(conservative | moderate | aggressive), ``horizon``; or ``request`` text such as "simulate AAPL for 6 months".
"""

from __future__ import annotations

import logging
from typing import Any

import regex as re

from app.core.limits import LIMITS
from app.services.insights import market
from app.services.insights.common import DISCLAIMERS, Reporter
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

logger = logging.getLogger(__name__)

__all__ = ["horizon_days", "run_market_analyst", "symbols_from_text"]

TEXT_KEYS = ("request", "instruction", "prompt", "query", "text", "goal", "task", "message", "user_text")


def request_text(args: dict[str, Any], ctx: ToolContext | None) -> str:
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = (ctx.extra if ctx else {}) or {}
    value = extra.get("user_text") if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) else ""


def symbols_from_text(text: str, limit: int = 5) -> list[str]:
    """Tickers, and the companies and coins by name (skills/builtin/market-analyst.md, routing "names")."""
    rules = routing.rules("market-analyst")
    no_symbols = set(rules.words["no_symbols"])
    found: list[str] = []
    lowered = text.lower()
    for name, sym in rules.names["symbols"].items():
        if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", lowered) and sym not in found:
            found.append(sym)
    for m in re.finditer(r"(?<![\w$^])\$?(\^?[A-Z]{1,5}(?:\.[A-Z]{1,2})?)(?![\w])", text):
        token = m.group(1)
        if token.upper() in no_symbols or (len(token) == 1 and not m.group(0).startswith("$")):
            continue
        try:
            sym = market.parse_symbol(token).symbol
        except ValueError:
            continue
        if sym not in found:
            found.append(sym)
    return found[:limit]


def horizon_days(text: str) -> int | None:
    m = re.search(r"(\d{1,4})\s*(trading\s+)?(day|week|month|year)s?", text, re.I)
    if m:
        n = int(m.group(1))
        unit = m.group(3).lower()
        days = n * {"day": 1, "week": 5, "month": 21, "year": 252}[unit]
        return max(1, min(LIMITS["monte_carlo_days"], days))
    if re.search(r"\b(a|one|next)\s+year\b", text, re.I):
        return 252
    if re.search(r"\b(a|one|next)\s+month\b", text, re.I):
        return 21
    return None


def infer_action(text: str) -> str:
    """The part of the overview the request asks for; its words are in the skill file (routing "phrases")."""
    asks = routing.rules("market-analyst").phrases
    found = (action for action in ("montecarlo", "advice", "history", "quote") if asks[action].search(text))
    return next(found, "full")


async def _headlines(ctx: ToolContext) -> dict[str, Any]:
    """The newest market headlines and scam alerts; a problem with them never costs the figures."""
    from app.skills.insights_tools import news_latest

    out: dict[str, Any] = {}
    for key, category, limit in (("news", "market", 5), ("scam_alerts", "scam", 3)):
        try:
            found = await news_latest(ctx, category, limit=limit)
            out[key] = {k: found[k] for k in ("items", "last_update", "note") if found.get(k)}
        except Exception as exc:  # noqa: BLE001 - reported with the figures
            logger.warning("reading the %s headlines failed: %s", category, exc)
            out[key] = {"error": "the headlines could not be read"}
    return out


@skill_handler("market-analyst")
async def run_market_analyst(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.skills.insights_tools import market_advice, market_history, market_montecarlo, market_quote

    args = dict(args or {})
    text = request_text(args, ctx)
    symbols = [str(s) for s in (args.get("symbols") or []) if str(s).strip()]
    if args.get("symbol"):
        symbols.insert(0, str(args["symbol"]))
    if not symbols:
        symbols = symbols_from_text(text)
    action = str(args.get("action") or infer_action(text))
    days = int(args.get("days") or horizon_days(text) or 252)
    paths = int(args.get("paths") or 2000)
    reporter = Reporter.from_tool(ctx)
    if action == "advice" and not symbols:
        res = await market_advice(ctx, None, risk=str(args.get("risk") or "moderate"),
                                  horizon=str(args.get("horizon") or "1-3 years"))
        res.setdefault("disclaimer", DISCLAIMERS["market"])
        return res
    if not symbols:
        return {"ok": False, "error": "Which symbol? e.g. AAPL, ^SPX, BTC or EURUSD.",
                "disclaimer": DISCLAIMERS["market"]}
    symbols = symbols[:3]
    out: dict[str, Any] = {"ok": True, "action": action, "symbols": [], "artifacts": [],
                           "disclaimer": DISCLAIMERS["market"]}
    errors: list[str] = []
    for sym in symbols:
        await reporter.step(f"Market analysis: {sym.upper()}")
        entry: dict[str, Any] = {"symbol": sym}
        if action in ("quote", "full"):
            entry["quote"] = await market_quote(ctx, sym)
        if action in ("history", "full"):  # the overview gets the figures, the history question also the chart
            entry["history"] = await market_history(ctx, sym, days=min(1825, max(5, days)),
                                                    chart=action == "history")
        if action in ("montecarlo", "full"):
            entry["montecarlo"] = await market_montecarlo(ctx, sym, days=days, paths=paths,
                                                          seed=args.get("seed"))
        for part in entry.values():
            if isinstance(part, dict):
                if part.get("ok") is False:
                    errors.append(f"{sym}: {part.get('error')}")
                out["artifacts"].extend(part.get("artifacts") or [])
        out["symbols"].append(entry)
    if action in ("advice", "full"):
        advice = await market_advice(ctx, symbols, risk=str(args.get("risk") or "moderate"),
                                     horizon=str(args.get("horizon") or "1-3 years"))
        out["advice"] = advice
        if advice.get("ok") is False:
            errors.append(f"advice: {advice.get('error')}")
        out["artifacts"].extend(advice.get("artifacts") or [])
    if action == "full":
        out.update(await _headlines(ctx))
    parts = [v for e in out["symbols"] for v in e.values() if isinstance(v, dict)]
    if "advice" in out:
        parts.append(out["advice"])
    failed = [p for p in parts if p.get("ok") is False]
    if failed:
        out["errors"] = errors
        out["ok"] = len(failed) < len(parts)  # partial results are still useful; all failed = not ok
    return out
