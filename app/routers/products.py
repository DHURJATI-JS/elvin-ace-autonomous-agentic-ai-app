"""Products & price tracking: page + APIs (track, list, history, compare, check now, ask AI about the chart)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS, LimitExceeded
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.insights import ProductPrice, TrackedProduct
from app.services.browser import products as svc
from app.services.queue import QueueFull, enqueue
from app.services.realtime import sync

router = APIRouter(tags=["products"])
ROUTER_ORDER = 61
NAV = [{"label": "Products", "href": "/products", "icon": "trend", "order": 40, "group": "Insights"}]


@router.get("/products", response_class=HTMLResponse, name="products_page")
async def products_page(user: CurrentUser) -> Response:
    return render("products/index.html", {"title": "Products & prices",
                                          "limits": {"products": LIMITS["tracked_products"],
                                                     "questions": LIMITS["questions_per_visualization"]}})


async def _first_prices(db: Any, ids: list[int]) -> dict[int, float]:
    if not ids:
        return {}
    first_ids = (select(ProductPrice.product_id, func.min(ProductPrice.id).label("first_id"))
                 .where(ProductPrice.product_id.in_(ids)).group_by(ProductPrice.product_id).subquery())
    rows = (await db.execute(select(ProductPrice.product_id, ProductPrice.price)
                             .join(first_ids, ProductPrice.id == first_ids.c.first_id))).all()
    return {pid: price for pid, price in rows}


async def _sparks(db: Any, ids: list[int], points: int = 24) -> dict[int, list[float]]:
    out: dict[int, list[float]] = {}
    for pid in ids:
        rows = (await db.execute(select(ProductPrice.price).where(ProductPrice.product_id == pid)
                                 .order_by(ProductPrice.id.desc()).limit(points))).scalars().all()
        out[pid] = list(reversed(rows))
    return out


@router.get("/api/products")
async def api_list(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30, q: str = "",
                   active: bool | None = None) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    stmt = select(TrackedProduct)
    if q:
        like = f"%{q[:100]}%"
        stmt = stmt.where(or_(TrackedProduct.title.ilike(like), TrackedProduct.url.ilike(like),
                              TrackedProduct.store.ilike(like)))
    if active is not None:
        stmt = stmt.where(TrackedProduct.active.is_(active))
    rows = (await db.execute(stmt.order_by(TrackedProduct.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    ids = [p.id for p in rows[:lim]]
    firsts = await _first_prices(db, ids)
    sparks = await _sparks(db, ids)
    total = (await db.execute(select(func.count()).select_from(TrackedProduct))).scalar_one()
    items = [{**svc.product_dict(p, first_price=firsts.get(p.id)), "spark": sparks.get(p.id, [])} for p in rows[:lim]]
    return page(items, off, lim, len(rows) > lim, total=int(total))


class TrackBody(BaseModel):
    url: str = Field(min_length=4, max_length=800)
    target_price: float | None = Field(default=None, gt=0, lt=1e9)
    title: str = Field(default="", max_length=300)


async def _queue_check(product_ids: list[int], user_id: int, *, prefer: str = "browser") -> str | None:
    title = f"Price check ({len(product_ids)} product{'s' if len(product_ids) != 1 else ''})"
    try:
        return await enqueue("products.check", {"product_ids": product_ids, "prefer": prefer}, title=title,
                             lane="interactive", user_id=user_id)
    except QueueFull:  # the AI queue is busy: run it in the background lane instead
        return await enqueue("products.check", {"product_ids": product_ids, "prefer": prefer}, title=title,
                             lane="background", user_id=user_id, enforce_limit=False)


@router.post("/api/products")
async def api_track(body: TrackBody, user: CurrentUser) -> dict[str, Any]:
    try:
        product = await svc.create_product(body.url, body.target_price, title=body.title, user_id=user.id)
    except LimitExceeded:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    job_id = await _queue_check([product.id], user.id)
    return {**svc.product_dict(product), "job_id": job_id}


@router.get("/api/products/compare")
async def api_compare(user: CurrentUser, db: DbSession, ids: str = "") -> dict[str, Any]:
    from app.services.browser.jobs import COMPARE_QA_KEY
    from app.services.settings_store import get_setting

    wanted = sorted({int(i) for i in ids.split(",") if i.strip().isdigit()})[:12]
    if not wanted:
        wanted = list((await db.execute(select(TrackedProduct.id).where(TrackedProduct.active.is_(True))
                                        .order_by(TrackedProduct.id).limit(12))).scalars().all())
    series = []
    for pid in wanted:
        p = await db.get(TrackedProduct, pid)
        if p is None:
            continue
        points = await svc.history(pid, limit=500)
        series.append({"id": pid, "title": (p.title or p.url)[:120], "currency": p.currency,
                       "target_price": p.target_price, "points": points, "stats": svc.stats(points)})
    key = ",".join(str(s["id"]) for s in sorted(series, key=lambda s: s["id"]))
    qa = ((await get_setting(db, COMPARE_QA_KEY, {}) or {}).get(key) or [])[-50:]
    currencies = sorted({s["currency"] for s in series if s["currency"]})
    return {"series": series, "qa": list(reversed(qa)), "ids": [s["id"] for s in series],
            "mixed_currencies": len(currencies) > 1, "currencies": currencies}


@router.get("/api/products/{product_id}")
async def api_get(product_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    p = await db.get(TrackedProduct, product_id)
    if p is None:
        raise HTTPException(404, "product not found")
    points = await svc.history(product_id, limit=1000)
    firsts = await _first_prices(db, [product_id])
    details = p.details or {}
    return {**svc.product_dict(p, first_price=firsts.get(product_id)), "history": points,
            "stats": svc.stats(points), "qa": list(reversed((details.get("qa") or [])[-50:])),
            "description": details.get("description"), "brand": details.get("brand"),
            "reviews": details.get("reviews"), "viz_id": details.get("viz_id")}


class ProductPatch(BaseModel):
    target_price: float | None = Field(default=None, gt=0, lt=1e9)
    clear_target: bool = False
    active: bool | None = None
    title: str | None = Field(default=None, max_length=300)


@router.patch("/api/products/{product_id}")
async def api_patch(product_id: int, body: ProductPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    p = await db.get(TrackedProduct, product_id)
    if p is None:
        raise HTTPException(404, "product not found")
    if body.clear_target:
        p.target_price = None
    elif body.target_price is not None:
        p.target_price = body.target_price
    if body.active is not None:
        p.active = body.active
    if body.title is not None and body.title.strip():
        p.title = body.title.strip()[:300]
    await db.commit()
    firsts = await _first_prices(db, [product_id])
    data = svc.product_dict(p, first_price=firsts.get(product_id))
    await sync(user.id, "product", "update", product_id, data)
    return data


@router.delete("/api/products/{product_id}")
async def api_delete(product_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Stop tracking (the page asks in a dialog first). The price history goes with it, and so do the linked
    visualizations - the product's chart and every comparison chart that includes it - with all their Q&A (Q&A is
    kept exactly as long as its visualization)."""
    from sqlalchemy import delete

    from app.services.browser.jobs import COMPARE_QA_KEY, COMPARE_VIZ_KEY
    from app.services.insights import viz as viz_svc
    from app.services.settings_store import get_setting, set_setting

    p = await db.get(TrackedProduct, product_id)
    if p is None:
        raise HTTPException(404, "product not found")
    viz_ids: set[int] = set()
    own = (p.details or {}).get("viz_id")
    if isinstance(own, int) or (isinstance(own, str) and own.isdigit()):
        viz_ids.add(int(own))
    vizmap = dict(await get_setting(db, COMPARE_VIZ_KEY, {}) or {})
    qa_store = dict(await get_setting(db, COMPARE_QA_KEY, {}) or {})
    compares = [k for k in {*vizmap, *qa_store} if str(product_id) in str(k).split(",")]
    for key in compares:
        linked = vizmap.pop(key, None)
        if isinstance(linked, int) or (isinstance(linked, str) and str(linked).isdigit()):
            viz_ids.add(int(linked))
        qa_store.pop(key, None)
    if compares:
        await set_setting(db, COMPARE_VIZ_KEY, vizmap)
        await set_setting(db, COMPARE_QA_KEY, qa_store)
    questions = 0
    for viz_id in sorted(viz_ids):
        questions += await viz_svc.delete_viz(db, viz_id)
    await db.execute(delete(ProductPrice).where(ProductPrice.product_id == product_id))
    await db.delete(p)
    await db.commit()
    await sync(user.id, "product", "delete", product_id)
    for viz_id in sorted(viz_ids):
        await sync(user.id, "viz", "delete", viz_id)
    return {"ok": True, "visualizations_deleted": len(viz_ids), "questions_deleted": questions}


@router.post("/api/products/{product_id}/check")
async def api_check(product_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    p = await db.get(TrackedProduct, product_id)
    if p is None:
        raise HTTPException(404, "product not found")
    await db.commit()
    return {"ok": True, "job_id": await _queue_check([product_id], user.id)}


class AskBody(BaseModel):
    product_ids: list[int] = Field(min_length=1, max_length=12)
    question: str = Field(min_length=2, max_length=800)
    scope: str = Field(default="product", pattern="^(product|compare)$")


async def _fresh_linked_chart(db: Any, product_ids: list[int], scope: str, user_id: int) -> int | None:
    """Rebuild the visualization linked to this product / comparison from the CURRENT price history before the
    question is answered (never a frozen chart). A link to a visualization that was deleted on the Charts page is
    dropped, so the answer job creates a fresh one. Returns the (still) linked visualization id."""
    from app.services.browser.jobs import COMPARE_VIZ_KEY
    from app.services.insights import viz as viz_svc
    from app.services.settings_store import get_setting, set_setting

    single = scope == "product" and len(product_ids) == 1
    key = ",".join(map(str, sorted(set(product_ids))))
    if single:
        p = await db.get(TrackedProduct, product_ids[0])
        linked = (p.details or {}).get("viz_id") if p is not None else None
    else:
        linked = (await get_setting(db, COMPARE_VIZ_KEY, {}) or {}).get(key)
    await db.commit()
    if not (isinstance(linked, int) or (isinstance(linked, str) and linked.isdigit())):
        return None
    if await viz_svc.refresh_product_viz(int(linked), user_id=user_id) is not None:
        return int(linked)
    if single:  # the visualization is gone: forget the stale link
        p = await db.get(TrackedProduct, product_ids[0])
        if p is not None and (p.details or {}).get("viz_id") == linked:
            p.details = {k: v for k, v in (p.details or {}).items() if k != "viz_id"}
    else:
        vizmap = dict(await get_setting(db, COMPARE_VIZ_KEY, {}) or {})
        if vizmap.pop(key, None) is not None:
            await set_setting(db, COMPARE_VIZ_KEY, vizmap)
    await db.commit()
    return None


@router.post("/api/products/ask")
async def api_ask(body: AskBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await spam_guard(user.id, body.question)
    for pid in body.product_ids:
        if await db.get(TrackedProduct, pid) is None:
            raise HTTPException(404, f"product {pid} not found")
    if body.scope == "product" and len(body.product_ids) == 1:
        p = await db.get(TrackedProduct, body.product_ids[0])
        if len((p.details or {}).get("qa") or []) >= LIMITS["questions_per_visualization"]:
            raise HTTPException(409, "Limit reached: questions per chart "
                                     f"(max {LIMITS['questions_per_visualization']}).")
    await db.commit()
    viz_id = await _fresh_linked_chart(db, body.product_ids, body.scope, user.id)
    job_id = await enqueue("products.ask", {"product_ids": body.product_ids, "question": body.question,
                                            "scope": body.scope},
                           title=f"Ask AI about the price chart: {body.question[:50]}", user_id=user.id)
    return {"ok": True, "job_id": job_id, "viz_id": viz_id}
