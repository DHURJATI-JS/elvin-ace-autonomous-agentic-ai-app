"""Products & price tracking API: auth, track -> queued check -> history -> alerts, compare, ask AI, limits."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from tests.conftest import api_headers, drain_jobs
from tests.test_products_extract import JSON_LD, META

PAGES: dict[str, str] = {}


@pytest.fixture
def shop(monkeypatch):
    from app.services.browser import products as svc
    from app.services.browser import service

    async def validate(url):
        return url

    async def fetch(url):
        if url not in PAGES:
            raise RuntimeError("the shop answered HTTP 404")
        return PAGES[url], url

    monkeypatch.setattr(svc, "validate_product_url", validate)
    monkeypatch.setattr(svc, "_fetch_static", fetch)
    monkeypatch.setattr(type(service.rt()), "enabled", lambda self: (False, "browser disabled in this test"))
    PAGES.clear()
    return PAGES


def test_auth_required(client):
    assert client.get("/products", headers={"accept": "text/html"}, follow_redirects=False).status_code in (303, 307)
    assert client.get("/api/products", headers={"accept": "application/json"}).status_code == 401
    assert client.post("/api/products", json={"url": "https://x.test/p"},
                       headers={"accept": "application/json"}).status_code in (401, 403)


def test_page_renders_with_disclaimer_and_chart_js(auth_client):
    r = auth_client.get("/products", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "may be wrong" in r.text.lower() or "can be wrong" in r.text.lower()
    assert "chart.umd.min.js" in r.text and "js/pages/products.js" in r.text
    assert 'href="/products"' in r.text  # nav entry (Insights)


def test_track_check_history_alert_and_delete(auth_client, shop, fake_llm):
    shop["https://shop.example.com/p/1"] = JSON_LD
    h = api_headers(auth_client)
    r = auth_client.post("/api/products", json={"url": "https://shop.example.com/p/1", "target_price": 120}, headers=h)
    assert r.status_code == 200, r.text
    product = r.json()
    assert product["status"] == "pending" and product["job_id"]
    pid = product["id"]
    drain_jobs()
    items = auth_client.get("/api/products", headers=h).json()["items"]
    first = next(p for p in items if p["id"] == pid)
    assert first["current_price"] == 149.99 and first["currency"] == "USD" and first["method"] == "jsonld"
    assert first["title"] == "Super Widget 3000" and first["spark"] == [149.99] and not first["below_target"]
    # the price drops below the target on the next check -> urgent notification
    shop["https://shop.example.com/p/1"] = JSON_LD.replace('"149.99"', '"99.00"')
    assert auth_client.post(f"/api/products/{pid}/check", json={}, headers=api_headers(auth_client)).status_code == 200
    drain_jobs()
    detail = auth_client.get(f"/api/products/{pid}", headers=h).json()
    assert [p["price"] for p in detail["history"]] == [149.99, 99.0]
    assert detail["stats"]["min"] == 99.0 and detail["below_target"] is True and detail["change_pct"] < 0
    assert detail["specs"]["Weight"] == "1.2 kg"
    notes = auth_client.get("/api/notifications?limit=20", headers=h).json()["items"]
    assert any(n["title"].startswith("Price alert") and n["level"] == "urgent" for n in notes)
    # edit + pause
    r = auth_client.patch(f"/api/products/{pid}", json={"target_price": 80, "active": False},
                          headers=api_headers(auth_client))
    assert r.json()["target_price"] == 80 and r.json()["active"] is False
    r = auth_client.patch(f"/api/products/{pid}", json={"clear_target": True}, headers=api_headers(auth_client))
    assert r.json()["target_price"] is None
    # delete (the page confirms in a dialog first)
    assert auth_client.delete(f"/api/products/{pid}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.get(f"/api/products/{pid}", headers=h).status_code == 404


def test_no_price_is_reported_not_faked(auth_client, shop):
    shop["https://shop.example.com/about"] = "<html><head><title>About</title></head><body>Hello</body></html>"
    r = auth_client.post("/api/products", json={"url": "https://shop.example.com/about"}, headers=api_headers(auth_client))
    pid = r.json()["id"]
    drain_jobs()
    detail = auth_client.get(f"/api/products/{pid}", headers=api_headers(auth_client)).json()
    assert detail["current_price"] is None and detail["status"] == "no_price" and detail["error"]
    assert detail["history"] == []


def _two_products(auth_client, shop):
    shop["https://a.example.com/1"] = JSON_LD
    shop["https://b.example.com/2"] = META
    a = auth_client.post("/api/products", json={"url": "https://a.example.com/1"}, headers=api_headers(auth_client)).json()
    b = auth_client.post("/api/products", json={"url": "https://b.example.com/2"}, headers=api_headers(auth_client)).json()
    drain_jobs()
    return a, b


def test_compare_and_ask_ai_local_storage(auth_client, shop, fake_llm, monkeypatch):
    """Without the insights visualizations API the Q&A is answered here and stored in details["qa"]."""
    from app.services.browser import jobs

    async def no_viz():
        return False

    monkeypatch.setattr(jobs, "_viz_tools_available", no_viz)
    a, b = _two_products(auth_client, shop)
    h = api_headers(auth_client)
    cmp_ = auth_client.get(f"/api/products/compare?ids={a['id']},{b['id']}", headers=h).json()
    assert [s["id"] for s in cmp_["series"]] == sorted([a["id"], b["id"]])
    assert cmp_["mixed_currencies"] is True and set(cmp_["currencies"]) == {"USD", "EUR"}
    assert all(s["points"] and s["stats"]["count"] == 1 for s in cmp_["series"])
    fake_llm.reply = "Widget A is the cheaper one relative to its first check."
    r = auth_client.post("/api/products/ask", json={"product_ids": [a["id"]], "question": "When was it cheapest?",
                                                    "scope": "product"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["job_id"]
    r = auth_client.post("/api/products/ask", json={"product_ids": [a["id"], b["id"]], "question": "Which is better?",
                                                    "scope": "compare"}, headers=api_headers(auth_client))
    assert r.status_code == 200
    drain_jobs()
    detail = auth_client.get(f"/api/products/{a['id']}", headers=h).json()
    assert detail["qa"] and detail["qa"][0]["q"] == "When was it cheapest?" and "cheaper" in detail["qa"][0]["a"]
    prompt = fake_llm.calls[-2][-1]["content"]
    assert "BEGIN DATA" in prompt and "149.99" in prompt  # the chart data, marked as data
    cmp_ = auth_client.get(f"/api/products/compare?ids={a['id']},{b['id']}", headers=h).json()
    assert cmp_["qa"] and cmp_["qa"][0]["q"] == "Which is better?"


def test_ask_ai_uses_the_visualizations_api_when_present(auth_client, shop, fake_llm):
    """With the insights module's viz.create / viz.ask tools the chart is stored as a visualization (its Q&A lives
    as long as the visualization) and the answer is mirrored on the product."""
    from app.skills.tools import TOOLS

    if not ("viz.create" in TOOLS and "viz.ask" in TOOLS):
        pytest.skip("the insights visualizations API is not installed")
    a, _ = _two_products(auth_client, shop)
    fake_llm.reply = "It was cheapest at the first check."
    r = auth_client.post("/api/products/ask", json={"product_ids": [a["id"]], "question": "When was it cheapest?",
                                                    "scope": "product"}, headers=api_headers(auth_client))
    assert r.status_code == 200
    drain_jobs()
    detail = auth_client.get(f"/api/products/{a['id']}", headers=api_headers(auth_client)).json()
    assert detail["viz_id"] and detail["qa"] and detail["qa"][0]["q"] == "When was it cheapest?"
    assert any("149.99" in str(m.get("content")) for call in fake_llm.calls for m in call)  # data reached the model


def test_validation_and_limits(auth_client, shop, monkeypatch):
    from app.core import limits

    h = api_headers(auth_client)
    assert auth_client.post("/api/products", json={"url": "x"}, headers=h).status_code == 422
    assert auth_client.post("/api/products", json={"url": "https://ok.example.com/p", "target_price": -5},
                            headers=api_headers(auth_client)).status_code == 422
    count = auth_client.get("/api/products?limit=1", headers=h).json()["total"]
    monkeypatch.setitem(limits.LIMITS, "tracked_products", count)
    r = auth_client.post("/api/products", json={"url": "https://new.example.com/p"}, headers=api_headers(auth_client))
    assert r.status_code == 409 and "Limit reached" in r.json()["detail"]
    assert auth_client.post("/api/products/ask", json={"product_ids": [999999], "question": "hi there"},
                            headers=api_headers(auth_client)).status_code == 404


def test_real_url_validation_refuses_private_targets():
    from app.services.browser import products as svc

    async def run():
        for url in ("http://127.0.0.1:8777/", "http://10.0.0.1/shop", "file:///etc/passwd"):
            with pytest.raises(ValueError):
                await svc.validate_product_url(url)

    asyncio.run(run())


def test_due_products_and_scheduler_job(auth_client, shop):
    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services.browser import products as svc

    shop["https://due.example.com/x"] = META
    pid = auth_client.post("/api/products", json={"url": "https://due.example.com/x"},
                           headers=api_headers(auth_client)).json()["id"]

    async def run():
        due = await svc.due_products()
        assert pid in due  # never checked yet
        from app.services.browser.jobs import products_check  # noqa: F401 - handler registered

        async with get_sessionmaker()() as db:
            jobs = (await db.execute(select(Job).where(Job.kind == "products.check"))).scalars().all()
        assert jobs

    asyncio.run(run())
    drain_jobs()

    async def after():
        return await svc.due_products()

    assert pid not in asyncio.run(after())  # checked within the last day
