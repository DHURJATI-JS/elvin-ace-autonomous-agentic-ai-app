"""Market: Stooq CSV / Yahoo / CoinGecko parsing (fixtures), symbols, source fallback, Monte Carlo statistics
(seeded, monotonic percentiles, limits), Monte Carlo + AI suggestion jobs -> visualizations, watchlist API."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from datetime import date, timedelta

import numpy as np
import pytest

from tests.conftest import api_headers, drain_jobs

STOOQ_CSV = """Date,Open,High,Low,Close,Volume
2026-12-10,180.1,182.0,179.5,181.2,51000000
2026-12-11,181.2,183.4,180.0,183.0,48000000
bad,row,here
2026-12-14,183.0,184.0,181.0,182.5,
2026-12-15,182.5,186.0,182.0,185.75,60000000
"""
STOOQ_CHALLENGE = (
    '<!DOCTYPE html><html><head><meta charset="utf-8"></head><body><noscript>This site requires '
    "JavaScript to verify your browser.</noscript></body></html>"
)
YAHOO = {
    "chart": {
        "result": [
            {
                "meta": {"gmtoffset": -18000},
                "timestamp": [1797195600, 1797282000, 1797368400],
                "indicators": {
                    "quote": [
                        {
                            "open": [10, 11, None],
                            "high": [11, 12, 13],
                            "low": [9, 10, 11],
                            "close": [10.5, 11.5, None],
                            "volume": [100, 200, 300],
                        }
                    ]
                },
            }
        ],
        "error": None,
    }
}
COINGECKO = {
    "prices": [[1797206400000, 90000.0], [1797292800000, 91000.0], [1797300000000, 91500.0]],
    "total_volumes": [[1797206400000, 5e10], [1797292800000, 6e10], [1797300000000, 6.1e10]],
}


class FakeResponse:
    def __init__(self, body, status=200):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else body.encode()
        self.headers = {}

    @property
    def text(self):
        return self.content.decode()

    def json(self):
        return json.loads(self.content)


def test_parse_stooq_csv_and_challenge():
    from app.services.insights.market import SourceBlocked, parse_stooq_csv

    rows = parse_stooq_csv(STOOQ_CSV)
    assert [r["day"] for r in rows] == [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15)]
    assert rows[-1]["close"] == 185.75 and rows[-1]["volume"] == 60000000
    assert rows[2]["volume"] == 0.0  # empty volume cell
    assert parse_stooq_csv("No data") == []
    with pytest.raises(SourceBlocked):
        parse_stooq_csv(STOOQ_CHALLENGE)
    # indices / FX have no volume column
    fx = parse_stooq_csv("Date,Open,High,Low,Close\n2026-12-15,1.05,1.06,1.04,1.055\n")
    assert fx[0]["close"] == 1.055 and fx[0]["volume"] == 0.0


def test_parse_yahoo_and_coingecko():
    from app.services.insights.market import parse_coingecko, parse_yahoo_chart

    rows = parse_yahoo_chart(YAHOO)
    assert len(rows) == 2 and rows[0]["close"] == 10.5 and rows[1]["volume"] == 200
    cg = parse_coingecko(COINGECKO)
    assert len(cg) == 2 and cg[-1]["close"] == 91500.0  # last point of the day wins
    assert cg[1]["open"] == 90000.0 and cg[1]["low"] == 90000.0 and cg[1]["high"] == 91500.0


@pytest.mark.parametrize(
    "raw,symbol,kind,yahoo",
    [
        ("AAPL", "aapl.us", "stock", "AAPL"),
        ("btc", "btc", "crypto", "BTC-USD"),
        ("BTC-USD", "btc", "crypto", "BTC-USD"),
        ("^SPX", "^spx", "index", "^GSPC"),
        ("EURUSD", "eurusd", "fx", "EURUSD=X"),
        ("sap.de", "sap.de", "stock", "SAP.DE"),
        ("cg:solana", "cg:solana", "crypto", "SOL-USD"),
        ("brk-b.us", "brk-b.us", "stock", "BRK-B"),
    ],
)
def test_parse_symbol(raw, symbol, kind, yahoo):
    from app.services.insights.market import parse_symbol

    info = parse_symbol(raw)
    assert (info.symbol, info.kind, info.yahoo) == (symbol, kind, yahoo)


@pytest.mark.parametrize("raw", ["", "a" * 40, "aa$pl", "../etc", "<script>"])
def test_parse_symbol_rejects(raw):
    from app.services.insights.market import parse_symbol

    with pytest.raises(ValueError):
        parse_symbol(raw)


def test_fetch_history_falls_back_to_yahoo(monkeypatch):
    from app.services.insights import market, net

    seen: list[str] = []

    async def fake_fetch(url, **kw):
        seen.append(url)
        if "stooq.com" in url:
            return FakeResponse(STOOQ_CHALLENGE)
        if "finance.yahoo.com" in url:
            return FakeResponse(json.dumps(YAHOO))
        return FakeResponse("", 404)

    monkeypatch.setattr(net, "fetch", fake_fetch)
    rows, source = asyncio.run(market.fetch_history(market.parse_symbol("AAPL")))
    assert source == "yahoo" and len(rows) == 2
    assert "s=aapl.us" in seen[0] and "/chart/AAPL?" in seen[1]


def test_montecarlo_statistics_seeded_and_limits():
    from app.core.limits import LIMITS
    from app.services.insights.montecarlo import simulate

    a = simulate(100.0, 0.0004, 0.02, 252, 2000, seed=42)
    b = simulate(100.0, 0.0004, 0.02, 252, 2000, seed=42)
    assert a["percentiles"] == b["percentiles"] and a["prob_loss"] == b["prob_loss"]  # reproducible
    c = simulate(100.0, 0.0004, 0.02, 252, 2000, seed=7)
    assert c["percentiles"]["50"] != a["percentiles"]["50"]
    p = a["percentiles"]
    for i in range(len(p["5"])):
        assert p["5"][i] <= p["25"][i] <= p["50"][i] <= p["75"][i] <= p["95"][i]
    assert p["50"][0] == 100.0 and a["day_index"][0] == 0 and a["day_index"][-1] == 252
    assert 0.0 <= a["prob_loss"] <= 1.0 and a["var95"] <= a["cvar95"] and a["var99"] >= a["var95"]
    assert sum(a["histogram"]["counts"]) == 2000
    with pytest.raises(ValueError):
        simulate(100.0, 0.0, 0.01, 10, LIMITS["monte_carlo_paths"] + 1)
    with pytest.raises(ValueError):
        simulate(100.0, 0.0, 0.01, LIMITS["monte_carlo_days"] + 1, 100)
    with pytest.raises(ValueError):
        simulate(100.0, 0.0, 0.01, 10, 5)
    with pytest.raises(ValueError):
        simulate(-1.0, 0.0, 0.01, 10, 100)


def test_montecarlo_matches_gbm_theory():
    from app.services.insights.montecarlo import estimate_params, simulate

    s0, m, s, n = 50.0, 0.0, 0.01, 252
    sim = simulate(s0, m, s, n, 5000, seed=1)
    # zero log drift: the median path ends near the start, about half the paths lose
    assert abs(sim["final"]["50"] / s0 - 1) < 0.02
    assert abs(sim["prob_loss"] - 0.5) < 0.04
    # mean of a lognormal: s0 * exp(n * (m + s^2/2))
    expected_mean = s0 * math.exp(n * (m + s * s / 2))
    assert abs(sim["final"]["mean"] / expected_mean - 1) < 0.02
    # parameter estimation recovers the generating process
    rng = np.random.default_rng(3)
    closes = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, 1500)))
    est = estimate_params(closes, lookback=1499)
    assert abs(est["sigma_daily"] - 0.015) < 0.0015 and abs(est["mu_daily"] - 0.0005) < 0.0012
    with pytest.raises(ValueError):
        estimate_params([100.0] * 5)


def _seed_quotes(symbol: str, days: int = 400, start: float = 100.0) -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.insights import MarketQuote, MarketSymbol
    from app.services.insights.common import utcnow

    rng = np.random.default_rng(11)
    closes = start * np.exp(np.cumsum(rng.normal(0.0003, 0.012, days)))
    today = date.today()

    async def run():
        async with get_sessionmaker()() as db:
            await db.execute(delete(MarketQuote).where(MarketQuote.symbol == symbol))
            for i, c in enumerate(closes):
                d = today - timedelta(days=days - 1 - i)
                db.add(
                    MarketQuote(
                        symbol=symbol,
                        day=d,
                        open=float(c),
                        high=float(c) * 1.01,
                        low=float(c) * 0.99,
                        close=float(c),
                        volume=1000.0 + i,
                    )
                )
            db.add(
                MarketSymbol(
                    symbol=symbol,
                    name="Fixture Corp",
                    kind="stock",
                    last_price=float(closes[-1]),
                    change_pct=0.5,
                    updated_at=utcnow(),
                )
            )
            await db.commit()

    asyncio.run(run())


def test_montecarlo_job_creates_visualization(auth_client):
    sym = f"t{uuid.uuid4().hex[:4]}.us"
    _seed_quotes(sym)
    h = api_headers(auth_client)
    too_many = auth_client.post("/api/market/montecarlo", json={"symbol": sym, "days": 252, "paths": 999999}, headers=h)
    assert too_many.status_code == 422
    r = auth_client.post(
        "/api/market/montecarlo",
        json={"symbol": sym, "days": 126, "paths": 500, "seed": 5},
        headers=api_headers(auth_client),
    )
    assert r.status_code == 200, r.text
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["paths"] == 500 and res["days"] == 126 and 0 <= res["prob_loss"] <= 1
    viz = auth_client.get(f"/api/viz/{res['viz_id']}", headers=h).json()
    assert viz["source_kind"] == "montecarlo" and viz["source_ref"] == sym and viz["financial"] is True
    types = [c["type"] for c in viz["chart"]["charts"]]
    assert types == ["line", "histogram"]
    fan = viz["chart"]["charts"][0]
    assert len(fan["datasets"]) == 5 and fan["reference"][0]["label"] == "Today"
    assert "Not financial advice" in viz["insight"]
    latest = auth_client.get(f"/api/market/montecarlo/latest?symbol={sym}", headers=h).json()
    assert latest["viz"]["id"] == res["viz_id"]
    hist = auth_client.get(f"/api/market/history?symbol={sym}&days=90", headers=h).json()
    assert hist["spec"]["charts"][0]["type"] == "area" and hist["stats"]["last"] > 0
    assert [c["id"] for c in hist["spec"]["charts"]] == ["price", "volume"]  # never a dual axis


def test_advice_job_labels_not_financial_advice(auth_client, fake_llm, monkeypatch):
    from app.services.insights import market

    sym = f"a{uuid.uuid4().hex[:4]}.us"
    _seed_quotes(sym, start=40.0)
    fake_llm.reply = "Overview: steady trend. Consider diversification and position sizing."
    deltas: list[str] = []
    orig = market.market_advice

    async def spy(rep, symbols=None, **kw):
        real_delta = rep.delta_fn

        async def capture(text):
            deltas.append(text)
            if real_delta:
                await real_delta(text)

        rep.delta_fn = capture
        return await orig(rep, symbols, **kw)

    monkeypatch.setattr(market, "market_advice", spy)
    r = auth_client.post(
        "/api/market/advice", json={"symbols": [sym], "risk": "conservative"}, headers=api_headers(auth_client)
    )
    assert r.status_code == 200, r.text
    drain_jobs()
    h = api_headers(auth_client)
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded", job
    text = job["result"]["text"]
    assert text.startswith("> **Not financial advice.**") and "diversification" in text
    assert "".join(deltas).startswith("> **Not financial advice.**")  # streamed with the banner first
    latest = auth_client.get("/api/market/advice/latest", headers=h).json()
    assert latest["viz"]["id"] == job["result"]["viz_id"] and "Not financial advice" in latest["disclaimer"]
    bad = auth_client.post("/api/market/advice", json={"risk": "yolo"}, headers=api_headers(auth_client))
    assert bad.status_code == 422


def test_watchlist_api_and_sync(auth_client, monkeypatch):
    from app.routers import insights as insights_router

    events: list[tuple] = []

    async def record(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, ident))

    monkeypatch.setattr(insights_router, "sync", record)
    h = api_headers(auth_client)
    sym = f"W{uuid.uuid4().hex[:3].upper()}"
    r = auth_client.post("/api/market/watchlist", json={"symbol": sym}, headers=h)
    assert r.status_code == 200, r.text
    added = r.json()
    assert added["symbol"] == f"{sym.lower()}.us" and added["job_id"]
    dup = auth_client.post("/api/market/watchlist", json={"symbol": sym}, headers=api_headers(auth_client))
    assert dup.status_code == 409
    bad = auth_client.post("/api/market/watchlist", json={"symbol": "no way!"}, headers=api_headers(auth_client))
    assert bad.status_code == 400
    listing = auth_client.get("/api/market/watchlist", headers=h).json()
    assert any(i["id"] == added["id"] for i in listing["items"])
    assert (
        auth_client.delete(f"/api/market/watchlist/{added['id']}", headers=api_headers(auth_client)).status_code == 200
    )
    assert ("market", "create", added["id"]) in events and ("market", "delete", added["id"]) in events
    assert (
        auth_client.delete(f"/api/market/watchlist/{added['id']}", headers=api_headers(auth_client)).status_code == 404
    )
    # the refresh job queued by "add" fails gracefully without network access
    from app.services.insights import net

    async def offline(url, **kw):
        raise OSError("offline")

    monkeypatch.setattr(net, "fetch", offline)
    drain_jobs()


def test_watchlist_limit(auth_client, monkeypatch):
    from app.core import limits

    monkeypatch.setitem(limits.LIMITS, "watchlist_symbols", 0)
    r = auth_client.post(
        "/api/market/watchlist", json={"symbol": f"L{uuid.uuid4().hex[:3]}"}, headers=api_headers(auth_client)
    )
    assert r.status_code == 409 and "Limit reached" in r.json()["detail"]
