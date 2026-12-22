"""Product Q&A never answers from a frozen chart: the linked price chart is rebuilt from the current price history
before every question. Deleting a product deletes its linked visualizations (its own chart and comparison charts
that include it) and their stored Q&A; deleting a chart removes the Q&A the product page mirrored from it."""

# ruff: noqa: F811 - pytest fixtures are imported from tests/test_products_api.py
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_products_api import shop  # noqa: F401  (fixture)
from tests.test_products_extract import JSON_LD, META


@pytest.fixture(autouse=True)
def _viz_api_present():
    from app.skills.tools import TOOLS

    if not ("viz.create" in TOOLS and "viz.ask" in TOOLS):
        pytest.skip("the insights visualizations API is not installed")


def _track(client, shop, url: str, page: str) -> dict[str, Any]:
    shop[url] = page
    r = client.post("/api/products", json={"url": url}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    drain_jobs()
    return r.json()


def _ask(client, ids: list[int], question: str, scope: str = "product") -> dict[str, Any]:
    r = client.post("/api/products/ask", json={"product_ids": ids, "question": question, "scope": scope},
                    headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _viz(client, viz_id: int):
    return client.get(f"/api/viz/{viz_id}", headers=api_headers(client))


def _prices(full: dict[str, Any]) -> list[float]:
    return [p[1] for item in full["data"]["products"] for p in item["points"]]


def test_questions_use_a_chart_rebuilt_from_fresh_prices(auth_client, shop, fake_llm):
    url = "https://fresh.example.com/p/widget"
    product = _track(auth_client, shop, url, JSON_LD)
    pid = product["id"]
    fake_llm.reply = "It has not changed yet."
    _ask(auth_client, [pid], "Did the price change?")
    drain_jobs()
    viz_id = auth_client.get(f"/api/products/{pid}", headers=api_headers(auth_client)).json()["viz_id"]
    assert viz_id and _prices(_viz(auth_client, viz_id).json()) == [149.99]

    shop[url] = JSON_LD.replace('"149.99"', '"99.00"')  # the next check finds a new price
    assert auth_client.post(f"/api/products/{pid}/check", json={}, headers=api_headers(auth_client)).status_code == 200
    drain_jobs()
    asked = _ask(auth_client, [pid], "And now?")
    assert asked["viz_id"] == viz_id
    assert _prices(_viz(auth_client, viz_id).json()) == [149.99, 99.0]  # rebuilt before the answer job runs
    fake_llm.reply = "It dropped to 99.00."
    drain_jobs()
    assert any("99" in str(m.get("content")) and "149.99" in str(m.get("content"))
               for m in fake_llm.calls[-1])  # the model saw the fresh history


def test_a_chart_question_on_the_charts_page_also_sees_fresh_prices(auth_client, shop, fake_llm):
    from app.services.insights import viz as viz_svc

    url = "https://fresh.example.com/p/gadget"
    pid = _track(auth_client, shop, url, JSON_LD)["id"]
    _ask(auth_client, [pid], "Cheapest when?")
    drain_jobs()
    viz_id = auth_client.get(f"/api/products/{pid}", headers=api_headers(auth_client)).json()["viz_id"]
    shop[url] = JSON_LD.replace('"149.99"', '"120.00"')
    auth_client.post(f"/api/products/{pid}/check", json={}, headers=api_headers(auth_client))
    drain_jobs()
    out = asyncio.run(viz_svc.refresh_product_viz(viz_id))
    assert out is not None and _prices(_viz(auth_client, viz_id).json())[-1] == 120.0


def test_deleting_a_product_deletes_its_charts_and_their_qa(auth_client, shop, fake_llm):
    a = _track(auth_client, shop, "https://del.example.com/a", JSON_LD)
    b = _track(auth_client, shop, "https://del.example.com/b", META)
    fake_llm.reply = "Fine."
    _ask(auth_client, [a["id"]], "How is A doing?")
    _ask(auth_client, [a["id"], b["id"]], "Which is cheaper?", scope="compare")
    drain_jobs()
    h = api_headers(auth_client)
    own = auth_client.get(f"/api/products/{a['id']}", headers=h).json()["viz_id"]
    compare = auth_client.get(f"/api/products/compare?ids={a['id']},{b['id']}", headers=h).json()
    compare_viz = compare["qa"][0]["viz_id"]
    assert own and compare_viz and own != compare_viz
    assert _viz(auth_client, own).json()["questions"] == 1 and _viz(auth_client, compare_viz).json()["questions"] == 1

    r = auth_client.delete(f"/api/products/{a['id']}", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["visualizations_deleted"] == 2 and r.json()["questions_deleted"] == 2
    assert _viz(auth_client, own).status_code == 404 and _viz(auth_client, compare_viz).status_code == 404
    left = auth_client.get(f"/api/products/compare?ids={a['id']},{b['id']}", headers=h).json()
    assert left["qa"] == [] and [s["id"] for s in left["series"]] == [b["id"]]
    assert auth_client.get(f"/api/products/{b['id']}", headers=h).status_code == 200  # the other product stays


def test_deleting_the_chart_removes_the_qa_the_product_mirrored(auth_client, shop, fake_llm):
    pid = _track(auth_client, shop, "https://del.example.com/c", JSON_LD)["id"]
    fake_llm.reply = "Stable."
    _ask(auth_client, [pid], "Stable?")
    drain_jobs()
    h = api_headers(auth_client)
    detail = auth_client.get(f"/api/products/{pid}", headers=h).json()
    viz_id = detail["viz_id"]
    assert detail["qa"] and detail["qa"][0]["viz_id"] == viz_id
    assert auth_client.delete(f"/api/viz/{viz_id}", headers=api_headers(auth_client)).status_code == 200
    after = auth_client.get(f"/api/products/{pid}", headers=h).json()
    assert after["viz_id"] is None and after["qa"] == []  # Q&A lives exactly as long as its visualization
    asked = _ask(auth_client, [pid], "Again?")  # a fresh chart is created on the next question
    assert asked["viz_id"] is None
    drain_jobs()
    fresh = auth_client.get(f"/api/products/{pid}", headers=h).json()
    assert fresh["viz_id"] and [q["q"] for q in fresh["qa"]] == ["Again?"]  # (SQLite may reuse the old id)
    assert _viz(auth_client, fresh["viz_id"]).json()["questions"] == 1
