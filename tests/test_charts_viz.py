"""Visualizations: spec validation, CRUD + pagination + sync, Ask-AI questions answered by a queued job (streamed),
stored until the visualization is deleted (cascade), question limit, LLM outage, auth / CSRF, tools."""

from __future__ import annotations

import asyncio
import math
import uuid

import pytest

from tests.conftest import api_headers, drain_jobs

SPEC = {
    "type": "bar",
    "title": "Sales by region",
    "labels": ["North", "South", "East"],
    "datasets": [{"label": "Revenue", "data": [120, 80.5, None]}],
    "y_title": "USD",
    "format": "currency",
    "currency": "USD",
}


def test_normalize_spec_rules():
    from app.services.insights.viz import SpecInvalid, normalize_spec

    spec = normalize_spec(SPEC)
    assert spec["version"] == 1 and len(spec["charts"]) == 1
    chart = spec["charts"][0]
    assert chart["id"] == "c1" and chart["datasets"][0]["data"] == [120.0, 80.5, None]
    # NaN / inf / strings are cleaned, short data is padded to the labels
    odd = normalize_spec(
        {
            "type": "line",
            "labels": ["a", "b", "c"],
            "datasets": [{"label": "x", "data": [float("nan"), "12.5%", math.inf]}],
        }
    )
    assert odd["charts"][0]["datasets"][0]["data"] == [None, 12.5, None]
    # too many series -> first 8 kept with a note; scatter keeps x/y points
    many = normalize_spec(
        {"type": "line", "labels": [1, 2], "datasets": [{"label": f"s{i}", "data": [i, i]} for i in range(10)]}
    )
    assert len(many["charts"][0]["datasets"]) == 8 and "first 8 of 10" in many["charts"][0]["note"]
    sc = normalize_spec(
        {"type": "scatter", "datasets": [{"label": "p", "data": [{"x": 1, "y": 2}, [3, 4], {"x": "bad"}]}]}
    )
    assert sc["charts"][0]["datasets"][0]["data"] == [{"x": 1.0, "y": 2.0}, {"x": 3.0, "y": 4.0}]
    hbar = normalize_spec({"type": "hbar", "labels": ["a"], "datasets": [{"data": [1]}]})
    assert hbar["charts"][0]["type"] == "bar" and hbar["charts"][0]["horizontal"] is True
    for bad in (
        {"type": "radar", "datasets": [{"data": [1]}]},
        {"type": "bar"},
        {"charts": []},
        "nope",
        {"charts": [SPEC] * 9},
    ):
        with pytest.raises(SpecInvalid):
            normalize_spec(bad)
    # unknown keys (e.g. JS callbacks) are dropped - only the declarative subset is stored
    clean = normalize_spec({**SPEC, "options": {"onClick": "alert(1)"}, "datasets": [{"data": [1], "onHover": "x"}]})
    assert "options" not in clean["charts"][0] and "onHover" not in clean["charts"][0]["datasets"][0]


def test_summary_for_ai_is_compact_and_factual():
    from app.models.insights import Visualization
    from app.services.insights.viz import normalize_spec, summarize_for_llm

    labels = [f"2026-{m:02d}" for m in range(1, 13)]
    viz = Visualization(
        title="Monthly revenue",
        source_kind="excel",
        source_ref="file:1",
        chart=normalize_spec(
            {
                "type": "line",
                "labels": labels,
                "datasets": [{"label": "Revenue", "data": [10, 12, 9, 15, 20, 22, 18, 25, 30, 28, 35, 40]}],
            }
        ),
        data={"rows": list(range(5000)), "main_measure": "Revenue"},
        insight="Revenue grew.",
    )
    text = summarize_for_llm(viz)
    assert "min 9 (2026-03)" in text and "max 40 (2026-12)" in text and "+300.0%" in text
    assert "main_measure" in text and "4999" not in text  # heavy raw rows are not sent to the model
    assert len(text) <= 5200


def test_viz_crud_pagination_and_sync(auth_client, monkeypatch):
    from app.routers import charts as charts_router

    events: list[tuple] = []

    async def record(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident))

    monkeypatch.setattr(charts_router, "sync", record)
    h = api_headers(auth_client)
    tag = uuid.uuid4().hex[:6]
    ids = []
    for i in range(3):
        r = auth_client.post(
            "/api/viz",
            json={"title": f"Chart {i} {tag}", "chart": SPEC, "data": {"n": i}, "insight": "**Bold** insight"},
            headers=api_headers(auth_client),
        )
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    assert ("viz", "create", ids[0]) in events
    page = auth_client.get(f"/api/viz?q={tag}&limit=2", headers=h).json()
    assert len(page["items"]) == 2 and page["next_offset"] == 2 and page["items"][0]["questions"] == 0
    page2 = auth_client.get(f"/api/viz?q={tag}&limit=2&offset=2", headers=h).json()
    assert len(page2["items"]) == 1 and page2["next_offset"] is None
    r = auth_client.patch(f"/api/viz/{ids[1]}", json={"pinned": True, "title": f"Pinned {tag}"}, headers=h)
    assert r.json()["pinned"] is True and ("viz", "update", ids[1]) in events
    first = auth_client.get(f"/api/viz?q={tag}", headers=h).json()["items"][0]
    assert first["id"] == ids[1]  # pinned first
    full = auth_client.get(f"/api/viz/{ids[0]}", headers=h).json()
    assert full["chart"]["charts"][0]["title"] == "Sales by region" and full["data"] == {"n": 0} and full["disclaimer"]
    bad = auth_client.post(
        "/api/viz",
        json={"title": "x", "chart": {"type": "radar", "datasets": [{"data": [1]}]}},
        headers=api_headers(auth_client),
    )
    assert bad.status_code == 422
    assert auth_client.delete(f"/api/viz/{ids[2]}", headers=api_headers(auth_client)).json()["ok"] is True
    assert auth_client.get(f"/api/viz/{ids[2]}", headers=h).status_code == 404
    assert ("viz", "delete", ids[2]) in events
    # pages
    assert auth_client.get(f"/charts/{ids[0]}", headers={"accept": "text/html"}).status_code == 200
    assert (
        auth_client.get("/charts/99999999", headers={"accept": "text/html"}, follow_redirects=False).status_code == 303
    )
    listing = auth_client.get("/charts", headers={"accept": "text/html"})
    assert listing.status_code == 200 and "chart.umd.min.js" in listing.text and "nonce=" in listing.text


def test_questions_answered_stored_and_deleted_with_viz(auth_client, fake_llm, monkeypatch):
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.insights import VizQuestion
    from app.services.insights import viz as viz_svc

    events: list[tuple] = []

    async def record(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, data))

    monkeypatch.setattr(viz_svc, "sync", record)
    fake_llm.reply = "North leads with 120 USD; East has no value."
    h = api_headers(auth_client)
    vid = auth_client.post("/api/viz", json={"title": "Q&A chart", "chart": SPEC}, headers=h).json()["id"]
    r = auth_client.post(
        f"/api/viz/{vid}/questions", json={"question": "Which region leads?"}, headers=api_headers(auth_client)
    )
    assert r.status_code == 200, r.text
    q = r.json()
    assert q["status"] == "pending" and q["job_id"]
    drain_jobs()
    items = auth_client.get(f"/api/viz/{vid}/questions", headers=h).json()["items"]
    assert len(items) == 1 and items[0]["status"] == "done" and items[0]["answer"].startswith("North leads")
    prompt = fake_llm.calls[-1][1]["content"]
    assert "North=120" in prompt and "QUESTION: Which region leads?" in prompt
    assert [e[2]["status"] for e in events if e[0] == "vizq"] == ["streaming", "done"]
    # a second question sees the earlier Q&A
    auth_client.post(
        f"/api/viz/{vid}/questions", json={"question": "And the lowest?"}, headers=api_headers(auth_client)
    )
    drain_jobs()
    assert "EARLIER Q&A" in fake_llm.calls[-1][1]["content"]
    assert auth_client.get(f"/api/viz/{vid}", headers=h).json()["questions"] == 2
    # questions live exactly as long as the visualization
    assert auth_client.delete(f"/api/viz/{vid}", headers=api_headers(auth_client)).json()["questions_deleted"] == 2

    async def remaining():
        async with get_sessionmaker()() as db:
            return (
                await db.execute(select(func.count()).select_from(VizQuestion).where(VizQuestion.viz_id == vid))
            ).scalar_one()

    assert asyncio.run(remaining()) == 0
    assert (
        auth_client.post(
            f"/api/viz/{vid}/questions", json={"question": "Still there?"}, headers=api_headers(auth_client)
        ).status_code
        == 404
    )


def test_question_delete_limit_and_outage(auth_client, monkeypatch):
    from app.core import limits
    from app.services import llm_router

    h = api_headers(auth_client)
    vid = auth_client.post("/api/viz", json={"title": "Limits", "chart": SPEC}, headers=h).json()["id"]

    async def down(self, *a, **kw):
        raise llm_router.LLMUnavailable("no model")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(llm_router.LLMRouter, "stream", down)
    q = auth_client.post(
        f"/api/viz/{vid}/questions", json={"question": "Why?"}, headers=api_headers(auth_client)
    ).json()
    drain_jobs()
    item = auth_client.get(f"/api/viz/{vid}/questions", headers=h).json()["items"][0]
    assert item["status"] == "error" and "No AI model is reachable" in item["answer"]  # honest, not a fake answer
    monkeypatch.setitem(limits.LIMITS, "questions_per_visualization", 1)
    over = auth_client.post(
        f"/api/viz/{vid}/questions", json={"question": "Another?"}, headers=api_headers(auth_client)
    )
    assert over.status_code == 409
    assert (
        auth_client.delete(f"/api/viz/{vid}/questions/{q['id']}", headers=api_headers(auth_client)).status_code == 200
    )
    assert auth_client.get(f"/api/viz/{vid}/questions", headers=h).json()["items"] == []


def test_viz_auth_and_csrf(auth_client, client):
    h = api_headers(auth_client)
    vid = auth_client.post("/api/viz", json={"title": "Auth", "chart": SPEC}, headers=h).json()["id"]
    no_csrf = auth_client.delete(f"/api/viz/{vid}", headers={"Accept": "application/json"})
    assert no_csrf.status_code == 403
    assert (
        auth_client.post(
            f"/api/viz/{vid}/questions", json={"question": "hi"}, headers={"Accept": "application/json"}
        ).status_code
        == 403
    )
    auth_client.cookies.clear()
    assert client.get("/api/viz", headers={"Accept": "application/json"}).status_code == 401
    assert client.get(f"/api/viz/{vid}/questions", headers={"Accept": "application/json"}).status_code == 401
    page = client.get("/charts", headers={"accept": "text/html"}, follow_redirects=False)
    assert page.status_code in (302, 303, 307) and "/auth/login" in page.headers["location"]


def test_viz_tools(client, fake_llm):
    from app.skills.tools import TOOLS, ToolContext, call

    for name in (
        "viz.create",
        "viz.ask",
        "news.latest",
        "news.update",
        "market.quote",
        "market.history",
        "market.montecarlo",
        "data.analyze_sheet",
        "data.chart_from_image",
        "planner.trip",
        "estimate.from_drawing",
        "receipts.to_sheet",
        "scam.check",
    ):
        assert name in TOOLS, name
    ctx = ToolContext(user_id=1)
    made = asyncio.run(call("viz.create", ctx, {"title": "Tool chart", "chart": SPEC, "insight": "x"}))
    assert made["ok"] and made["artifacts"][0]["type"] == "chart" and made["artifacts"][0]["url"] == made["url"]
    bad = asyncio.run(
        call("viz.create", ctx, {"title": "Bad", "chart": {"type": "radar", "datasets": [{"data": [1]}]}})
    )
    assert bad["ok"] is False and "not supported" in bad["error"]
    fake_llm.reply = "Revenue peaks in the North."
    ans = asyncio.run(call("viz.ask", ctx, {"viz_id": made["viz_id"], "question": "Where is the peak?"}))
    assert ans["ok"] and ans["answer"] == "Revenue peaks in the North." and ans["status"] == "done"
    missing = asyncio.run(call("viz.ask", ctx, {"viz_id": 99999999, "question": "?" * 3}))
    assert missing["ok"] is False


def test_alternate_chart_shapes_from_other_modules(client):
    """The products module sends {"series": [{"name", "points": [[date, price]]}]}; Chart.js-style specs work too."""
    from app.services.insights.viz import normalize_spec
    from app.skills.tools import ToolContext, call

    spec = normalize_spec({"type": "line", "series": [
        {"name": "Phone A", "points": [["2026-12-10", 199.0], ["2026-12-12", 189.5]]},
        {"name": "Phone B", "points": [{"date": "2026-12-11", "price": 210}, ["2026-12-12", 205]]}]})
    chart = spec["charts"][0]
    assert chart["labels"] == ["2026-12-10", "2026-12-11", "2026-12-12"]
    assert [d["data"] for d in chart["datasets"]] == [[199.0, None, 189.5], [None, 210.0, 205.0]]
    native = normalize_spec({"type": "bar", "data": {"labels": ["a", "b"],
                                                     "datasets": [{"name": "x", "data": [1, 2]}]}})
    assert native["charts"][0]["datasets"] == [{"label": "x", "data": [1.0, 2.0]}]
    res = asyncio.run(call("viz.create", ToolContext(user_id=1, skill="price-tracker"),
                           {"title": "Price history", "chart": {"type": "line", "series": [
                               {"name": "Phone A", "points": [["2026-12-10", 199.0]]}]}}))
    assert res["ok"] is True
    from app.db.session import get_sessionmaker
    from app.models.insights import Visualization

    async def kind():
        async with get_sessionmaker()() as db:
            return (await db.get(Visualization, res["viz_id"])).source_kind

    assert asyncio.run(kind()) == "product"  # price charts from the products skill are filed as product data
