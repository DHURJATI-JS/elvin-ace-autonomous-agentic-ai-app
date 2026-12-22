"""Built-in skill handler ``trip-planner``: searches the web and crafts a detailed visual plan - trips (day-by-day
timeline, budget chart, packing checklist, places with links, sources) and day / study / business plans.

Args: ``destination``, ``days``, ``budget``, ``currency``, ``interests``, ``travelers``, ``start_date``, ``pace``;
or ``kind`` (trip | day | study | business) + ``brief``; or ``request`` text ("plan 5 days in Lisbon under $1500").
"""

from __future__ import annotations

from typing import Any

import regex as re

from app.services.insights import trips
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

__all__ = ["parse_trip_request", "run_trip_planner"]

TEXT_KEYS = ("request", "instruction", "prompt", "query", "text", "goal", "task", "message", "user_text", "brief")
_CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY"}


def request_text(args: dict[str, Any], ctx: ToolContext | None) -> str:
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = (ctx.extra if ctx else {}) or {}
    value = extra.get("user_text") if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) else ""


def infer_kind(text: str) -> str:
    """A trip, or a study, business or day plan; the words are in skills/builtin/trip-planner.md ("phrases")."""
    asks = routing.rules("trip-planner").phrases
    return next((kind for kind in ("study", "business", "day") if asks[f"{kind}_plan"].search(text)), "trip")


def parse_trip_request(text: str) -> dict[str, Any]:
    asks = routing.rules("trip-planner").phrases
    out: dict[str, Any] = {}
    m = asks["place"].search(text)
    if m:
        out["destination"] = m.group("place").strip(" ,.")
    m = re.search(r"(\d{1,2})\s*[- ]?(?:day|night)s?\b", text, re.I)
    if m:
        out["days"] = int(m.group(1))
    elif re.search(r"\b(a|one)\s+week\b", text, re.I):
        out["days"] = 7
    elif re.search(r"\bweekend\b", text, re.I):
        out["days"] = 2
    m = re.search(r"([$€£₹¥])\s?(\d[\d,]*(?:\.\d+)?)\s*(k)?|(\d[\d,]*(?:\.\d+)?)\s*(k)?\s*(usd|eur|gbp|inr|jpy|dollars|"
                  r"euros|pounds|rupees)", text, re.I)
    if m:
        if m.group(1):
            amount = float(m.group(2).replace(",", "")) * (1000 if m.group(3) else 1)
            out["currency"] = _CURRENCY.get(m.group(1), "USD")
        else:
            amount = float(m.group(4).replace(",", "")) * (1000 if m.group(5) else 1)
            word = m.group(6).lower()
            out["currency"] = {"dollars": "USD", "euros": "EUR", "pounds": "GBP", "rupees": "INR"}.get(word,
                                                                                                    word.upper())
        out["budget"] = amount
    m = re.search(r"(\d{1,2})\s+(?:people|persons|travell?ers|adults|of us)", text, re.I)
    if m:
        out["travelers"] = int(m.group(1))
    m = re.search(r"\b(20\d\d-\d\d-\d\d)\b", text)
    if m:
        out["start_date"] = m.group(1)
    interests = asks["interest"].findall(text)
    if interests:
        out["interests"] = sorted({i.lower() for i in interests})[:8]
    return out


@skill_handler("trip-planner")
async def run_trip_planner(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.skills.insights_tools import planner_plan, planner_trip

    args = dict(args or {})
    text = request_text(args, ctx)
    kind = str(args.get("kind") or ("trip" if args.get("destination") else infer_kind(text)))
    if kind in ("day", "study", "business"):
        brief = str(args.get("brief") or text)
        if len(brief.strip()) < 3:
            return {"ok": False, "error": f"Tell me what the {kind} plan is for."}
        days = args.get("days")
        return await planner_plan(ctx, kind, brief[:2000], days=int(days) if days else None)
    parsed = parse_trip_request(text) if text else {}
    destination = str(args.get("destination") or parsed.get("destination") or "").strip()
    if not destination:
        return {"ok": False, "needs": "destination", "error": "Where would you like to go, and for how many days?"}
    days = int(args.get("days") or parsed.get("days") or 3)
    days = max(1, min(trips.MAX_TRIP_DAYS, days))
    budget = args.get("budget", parsed.get("budget"))
    return await planner_trip(
        ctx, destination=destination[:120], days=days, budget=float(budget) if budget else None,
        interests=[str(i)[:40] for i in (args.get("interests") or parsed.get("interests") or [])][:10],
        currency=str(args.get("currency") or parsed.get("currency") or "USD")[:3].upper(),
        travelers=int(args.get("travelers") or parsed.get("travelers") or 1),
        start_date=args.get("start_date") or parsed.get("start_date"),
        pace=str(args.get("pace") or "balanced"))
