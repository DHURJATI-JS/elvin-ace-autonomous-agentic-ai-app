"""Built-in skill handler ``price-tracker``: track product prices, re-check them, compare and explain the charts.

Actions (``action`` argument, guessed from the request when missing):
* ``track``   - ``url`` (+ ``target_price``): opens the page, extracts title/price/currency/specs (JSON-LD, meta tags,
  DOM, OCR of the screenshot, Gemma vision) and starts the history; alerts fire at the target price.
* ``check``   - ``product_id`` now, or queue a check of every product not checked today.
* ``list``    - the tracked products with their latest prices (compact).
* ``compare`` - ``product_ids`` (or all): first/last/min/max/change per product + a link to the comparison chart.
* ``ask``     - ``question`` about one product's chart (``product_id``) or the comparison (``product_ids``); the
  Q&A is stored with the chart.

Prices come from shop pages and may be wrong (OCR misreads, regional prices, coupons) - results say so.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import select

from app.core.limits import LimitExceeded
from app.db.session import get_sessionmaker
from app.models.insights import TrackedProduct
from app.services.browser import products as svc
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

logger = logging.getLogger(__name__)

__all__ = ["guess_action", "run_price_tracker"]

DISCLAIMER = ("Prices are read from the shop's page (structured data, page text, OCR or AI vision) and may be wrong or "
              "out of date - verify on the shop's site before buying.")
_URL = re.compile(r"https?://[^\s<>\"']{4,800}", re.I)
TEXT_KEYS = ("request", "instruction", "task", "query", "text", "goal", "message", "user_text")


def _text(args: dict[str, Any], ctx: ToolContext) -> str:
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    value = (ctx.extra or {}).get("user_text")
    return value.strip() if isinstance(value, str) else ""


def guess_action(args: dict[str, Any], text: str) -> str:
    if args.get("action") in ("track", "check", "list", "compare", "ask"):
        return args["action"]
    asks = routing.rules("price-tracker").phrases  # skills/builtin/price-tracker.md
    if args.get("question") or ("?" in text and asks["ask"].search(text) and not _URL.search(text)):
        return "ask"
    if args.get("url") or _URL.search(text):
        return "track"
    return next((action for action in ("compare", "check") if asks[action].search(text)), "list")


async def _all_products(active_only: bool = False) -> list[TrackedProduct]:
    async with get_sessionmaker()() as db:
        stmt = select(TrackedProduct).order_by(TrackedProduct.id)
        if active_only:
            stmt = stmt.where(TrackedProduct.active.is_(True))
        return list((await db.execute(stmt.limit(100))).scalars().all())


@skill_handler("price-tracker")
async def run_price_tracker(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = dict(args or {})
    text = _text(args, ctx)
    action = guess_action(args, text)
    try:
        if action == "track":
            url = args.get("url") or (_URL.search(text).group(0) if _URL.search(text) else "")
            if not url:
                return {"ok": False, "error": "Give me the product's link to track."}
            target = args.get("target_price")
            wish = routing.rules("price-tracker").phrases["target_price"].search(text)  # "below $40"
            if target is None and wish:
                target = svc.parse_amount(wish.group("price"))
            try:
                product = await svc.create_product(url, float(target) if target else None, user_id=ctx.user_id)
            except LimitExceeded as exc:
                return {"ok": False, "error": exc.detail}
            await ctx.say(f"Tracking {product.url[:100]} - reading the price")
            res = await svc.check_product(product.id, prefer="browser", ctx=ctx, user_id=ctx.user_id)
            info = res.get("product") or svc.product_dict(product)
            price = svc.fmt_price(res.get("price"), res.get("currency", ""))
            summary = (f"Now tracking **{info['title'][:120]}** at {price}"
                       f" (read via {res.get('method')}, confidence {res.get('confidence')})" if res.get("ok") else
                       f"Now tracking {info['title'][:120]}, but no price was found yet: {res.get('error')}")
            if target:
                summary += f"; I'll alert you at {svc.fmt_price(float(target), info.get('currency') or '')} or below."
            return {"ok": True, "action": "track", "summary": summary, "product": info, "price": res.get("price"),
                    "currency": res.get("currency"), "disclaimer": DISCLAIMER,
                    "artifacts": [{"type": "link", "url": f"/products?id={product.id}", "title": "Price history"}]}
        if action == "check":
            if args.get("product_id"):
                res = await svc.check_product(int(args["product_id"]), prefer="browser", ctx=ctx, user_id=ctx.user_id)
                return {"action": "check", **res, "disclaimer": DISCLAIMER}
            from app.services.queue import enqueue

            ids = await svc.due_products(limit=50)
            if not ids:
                return {"ok": True, "action": "check", "summary": "Every tracked product was checked within a day."}
            job_id = await enqueue("products.check", {"product_ids": ids, "prefer": "static"},
                                   title=f"Price check ({len(ids)} products)", lane="background",
                                   user_id=ctx.user_id, enforce_limit=False)
            return {"ok": True, "action": "check", "queued": len(ids), "job_id": job_id,
                    "summary": f"Checking {len(ids)} product(s) in the background."}
        if action in ("list", "compare"):
            rows = await _all_products()
            wanted = {int(i) for i in (args.get("product_ids") or [])}
            if wanted:
                rows = [r for r in rows if r.id in wanted]
            items = []
            for p in rows[:30]:
                points = await svc.history(p.id, limit=400)
                st = svc.stats(points)
                items.append({"id": p.id, "title": (p.title or p.url)[:100], "price": p.current_price,
                              "currency": p.currency, "target": p.target_price, "checks": st.get("count", 0),
                              "min": st.get("min"), "max": st.get("max"), "change_pct": st.get("change_pct")})
            link = "/products" + (f"?compare={','.join(str(i['id']) for i in items)}" if action == "compare" else "")
            return {"ok": True, "action": action, "products": items, "disclaimer": DISCLAIMER,
                    "artifacts": [{"type": "link", "url": link, "title": "Open the price charts"}]}
        # ask
        from app.services.browser.jobs import answer_chart_question

        question = str(args.get("question") or text).strip()
        ids = [int(i) for i in (args.get("product_ids") or ([args["product_id"]] if args.get("product_id") else []))]
        if not ids:
            ids = [p.id for p in await _all_products(active_only=True)][:12]
        if not ids:
            return {"ok": False, "error": "No products are tracked yet."}
        res = await answer_chart_question(ctx, ids, question, scope="compare" if len(ids) > 1 else "product",
                                          user_id=ctx.user_id)
        return {"ok": True, "action": "ask", **res, "disclaimer": DISCLAIMER}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
