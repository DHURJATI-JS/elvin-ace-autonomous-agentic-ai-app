"""Location (settings > memories > offline system signals), time zone -> country, the price currency (auto from the
country, manual override), exchange rates (ECB + secondary source, merged, cached, offline), the Local / Global split
of the feeds (mocked HTTP), the Settings round-trip and the first-start detection. Every place here is invented or
arbitrary - never the developer's own."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import api_headers, drain_jobs

ECB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
<Cube><Cube time="2026-12-17"><Cube currency="USD" rate="1.2500"/><Cube currency="JPY" rate="150.00"/>
<Cube currency="ISK" rate="140.00"/></Cube></Cube></gesmes:Envelope>"""
ER_JSON = {"result": "success", "base_code": "USD", "time_last_update_utc": "Thu, 17 Dec 2026 00:02:31 +0000",
           "rates": {"USD": 1, "EUR": 0.9, "JPY": 999, "NZD": 1.6, "XTS": 2.0}}

RSS_TMPL = """<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>
<item><title>{a}</title><link>https://{host}/a-{tag}</link><description>first</description>
<pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>{b}</title><link>https://{host}/b-{tag}</link><description>second</description>
<pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate></item></channel></rss>"""


class FakeResponse:
    def __init__(self, body: bytes | str, status: int = 200) -> None:
        self.status_code = status
        self.content = body.encode() if isinstance(body, str) else body
        self.headers = {"content-type": "text/xml"}

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content)


def _run(coro):
    return asyncio.run(coro)


async def _wipe(memory_ids: list[int] | None = None) -> None:
    from app.db.session import get_sessionmaker
    from app.models.memory import Memory
    from app.models.system import AppSetting
    from app.services import currency, location

    async with get_sessionmaker()() as db:
        for key in (location.SETTING_KEY, currency.SETTING_KEY, currency.FX_CACHE_KEY):
            row = await db.get(AppSetting, key)
            if row is not None:
                await db.delete(row)
        for mid in memory_ids or []:
            row = await db.get(Memory, mid)
            if row is not None:
                await db.delete(row)
        await db.commit()


@pytest.fixture
def clean(monkeypatch, client):
    """No stored location / currency / rates before and after; no system signals unless a test sets them."""
    from app.services import currency, location

    created: list[int] = []
    _run(_wipe())
    location.reset_cache()
    currency.reset_cache()
    monkeypatch.setattr(location, "system_signals", lambda: {})
    yield created
    _run(_wipe(created))
    location.reset_cache()
    currency.reset_cache()


async def _add_fact(text: str) -> int:
    from app.db.session import get_sessionmaker
    from app.models.memory import Memory

    async with get_sessionmaker()() as db:
        row = Memory(kind="fact", content=text, meta={}, source="user")
        db.add(row)
        await db.commit()
        return row.id


# ----------------------------------------------------------------------------- pure helpers
def test_timezone_to_country_and_windows_names():
    from app.services import location

    assert location.country_for_timezone("Europe/Paris") == "FR"
    assert location.country_for_timezone("America/Argentina/Buenos_Aires") == "AR"
    assert location.country_for_timezone("Asia/Calcutta") == "IN"  # legacy alias resolved through tzdata links
    assert location.country_for_timezone("Mars/Olympus_Mons") is None
    assert location.country_for_timezone(None) is None
    assert location.WINDOWS_TZ["Tokyo Standard Time"] == "Asia/Tokyo"
    assert all(location.valid_timezone(z) for z in location.WINDOWS_TZ.values())
    assert location.country_name("IS") == "Iceland"


def test_place_from_memory_text():
    from app.services import location

    assert location.place_from_text("I live in Testville, Iceland") == {"city": "Testville", "country": "IS",
                                                                         "strength": "live"}
    assert location.place_from_text("i live in new zealand")["country"] == "NZ"
    assert location.place_from_text("I'm from Fictopolis")["city"] == "Fictopolis"
    assert location.place_from_text("my sister lives in Paris") is None  # someone else's place
    assert location.place_from_text("I like tea") is None


def test_system_signals_choice():
    from app.services import location

    # region left at a default that does not fit the clock -> the time zone's country wins
    assert location.from_system({"windows_region": "US", "timezone": "Asia/Tokyo"})["country"] == "JP"
    # region fits the clock (neighbouring country's zone) -> the region wins
    got = location.from_system({"windows_region": "NL", "timezone": "Europe/Berlin"})
    assert got == {"country": "NL", "timezone": "Europe/Berlin", "source": "windows_region"}
    assert location.from_system({"locale_region": "NZ"})["source"] == "locale"
    assert location.from_system({}) is None


# ----------------------------------------------------------------------------- precedence + first start
def test_first_start_detection_and_precedence(clean, monkeypatch, auth_client):
    from app.services import currency, location

    monkeypatch.setattr(location, "system_signals", lambda: {"windows_region": None, "timezone": "Asia/Tokyo",
                                                             "locale_region": None})
    prof = _run(location.ensure_profile())
    assert prof["country"] == "JP" and prof["mode"] == "auto" and prof["source"] == "timezone"
    # stored: a different PC signal later does not change it until "Detect again"
    monkeypatch.setattr(location, "system_signals", lambda: {"timezone": "Europe/Paris"})
    location.reset_cache()
    assert _run(location.ensure_profile())["country"] == "JP"
    assert _run(currency.get_price_currency())["code"] == "JPY"

    # a fact memory beats the system signals
    clean.append(_run(_add_fact("I live in Testville, Iceland")))
    h = api_headers(auth_client)
    r = auth_client.post("/api/settings/location/detect", headers=h)
    assert r.status_code == 200, r.text
    loc = r.json()["location"]
    assert (loc["country"], loc["city"], loc["source"], loc["mode"]) == ("IS", "Testville", "memory", "auto")
    assert r.json()["currency"] == {"code": "ISK", "mode": "auto", "country": "IS"}

    # the user's own setting beats everything
    r = auth_client.put("/api/settings/location", json={"country": "NZ", "city": "Sampleton", "timezone": ""},
                        headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["location"]["mode"] == "manual" and body["location"]["source"] == "settings"
    assert body["location"]["timezone"].startswith("Pacific/") and body["currency"]["code"] == "NZD"
    location.reset_cache()
    assert auth_client.get("/api/settings/location", headers=h).json()["location"]["city"] == "Sampleton"
    # the daily refresh never overrides a manual location
    assert _run(location.refresh_auto())["country"] == "NZ"


def test_memory_city_with_system_country(clean, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.services import location

    clean.append(_run(_add_fact("I live in Fictopolis")))
    monkeypatch.setattr(location, "system_signals", lambda: {"timezone": "Europe/Paris"})

    async def go():
        async with get_sessionmaker()() as db:
            return await location.detect(db)

    prof = _run(go())
    assert (prof["country"], prof["city"], prof["source"]) == ("FR", "Fictopolis", "memory")


def test_settings_validation_and_auth(clean, auth_client, client):
    h = api_headers(auth_client)
    assert auth_client.put("/api/settings/location", json={"country": "Atlantis"}, headers=h).status_code == 400
    bad_tz = auth_client.put("/api/settings/location", json={"country": "FR", "timezone": "Mars/Base"}, headers=h)
    assert bad_tz.status_code == 400
    bad_city = auth_client.put("/api/settings/location", json={"country": "FR", "city": "<script>"}, headers=h)
    assert bad_city.status_code == 400
    assert auth_client.put("/api/settings/currency", json={"code": "QQQ"}, headers=h).status_code == 400
    opts = auth_client.get("/api/settings/location/options", headers=h).json()
    assert {"code": "IS", "name": "Iceland"} in opts["countries"] and "EUR" in opts["currencies"]
    assert "Europe/Paris" in opts["zones_by_country"]["FR"]
    # by name works too, and the currency can be pinned and set back to auto
    r = auth_client.put("/api/settings/location", json={"country": "France"}, headers=h)
    assert r.json()["location"]["country"] == "FR" and r.json()["currency"]["code"] == "EUR"
    r = auth_client.put("/api/settings/currency", json={"code": "jpy"}, headers=api_headers(auth_client))
    assert r.json()["currency"] == {"code": "JPY", "mode": "manual", "country": "FR"}
    r = auth_client.put("/api/settings/currency", json={"code": "auto"}, headers=api_headers(auth_client))
    assert r.json()["currency"]["code"] == "EUR" and r.json()["currency"]["mode"] == "auto"
    page = auth_client.get("/settings", headers={"accept": "text/html"})
    assert page.status_code == 200 and 'id="location"' in page.text and "settings-location.js" in page.text
    assert 'id="loc-currency"' in page.text and "Detect again" in page.text
    # CSRF is required for changes; anonymous users are refused
    assert auth_client.put("/api/settings/location", json={"country": "FR"},
                           headers={"Accept": "application/json"}).status_code == 403
    auth_client.cookies.clear()
    assert client.get("/api/settings/location", headers={"Accept": "application/json"}).status_code == 401
    assert client.get("/api/market/local", headers={"Accept": "application/json"}).status_code == 401


# ----------------------------------------------------------------------------- currency + exchange rates
def test_currency_for_country():
    from app.services import currency

    assert currency.currency_for_country("FR") == "EUR"
    assert currency.currency_for_country("jp") == "JPY"
    assert currency.currency_for_country("BJ") == "XOF"
    assert currency.currency_for_country(None) == "USD"


def test_rates_merge_convert_and_offline_cache(clean, monkeypatch):
    from app.services import currency
    from app.services.insights import net

    calls: list[str] = []

    async def fake_fetch(url, **kw):
        calls.append(url)
        if "ecb" in url:
            return FakeResponse(ECB_XML)
        return FakeResponse(json.dumps(ER_JSON))

    monkeypatch.setattr(currency, "fetch_allowed", lambda: True)
    monkeypatch.setattr(net, "fetch", fake_fetch)
    table = _run(currency.get_rates(force=True))
    assert table["sources"] == ["ecb", "er-api"] and table["as_of"] == "2026-12-17" and not table["stale"]
    rates = table["rates"]
    assert rates["EUR"] == pytest.approx(0.8) and rates["JPY"] == pytest.approx(120.0)  # ECB wins over 999
    assert rates["NZD"] == pytest.approx(1.6)  # filled from the secondary source
    assert currency.convert(100, "USD", "JPY", table) == pytest.approx(12000)
    assert currency.convert(80, "EUR", "USD", table) == pytest.approx(100)
    assert currency.convert(1, "USD", "ABC", table) is None
    d = currency.dual(175.2, "USD", "JPY", table)
    assert d["text"] == "≈ JPY 21,024 (USD 175.20)"
    assert currency.dual(5, "USD", "USD", table) is None

    # offline: the download fails -> the cached table keeps working (marked stale when out of date)
    async def offline(url, **kw):
        raise OSError("network unreachable")

    monkeypatch.setattr(net, "fetch", offline)
    currency.reset_cache()  # from the database cache
    again = _run(currency.get_rates(force=True))
    assert again["available"] and again["rates"]["JPY"] == pytest.approx(120.0)
    monkeypatch.setenv("FX_MAX_AGE_HOURS", "1")
    currency._cache["fx"]["fetched_at"] = "2026-01-01T00:00:00+00:00"
    stale = _run(currency.get_rates())
    assert stale["stale"] and stale["rates"]["EUR"] == pytest.approx(0.8)
    assert calls and all("ecb" in u or "er-api" in u for u in calls)


def test_no_rates_and_downloads_off_in_tests(clean):
    from app.services import currency

    table = _run(currency.get_rates())
    assert table["available"] is False and table["rates"] == {"USD": 1.0}
    assert currency.convert(10, "USD", "EUR", table) is None


def test_money_tools_default_to_price_currency(clean, auth_client):
    from app.services import currency

    assert _run(currency.default_currency(None)) == "USD"  # nothing known -> USD
    auth_client.put("/api/settings/location", json={"country": "IS"}, headers=api_headers(auth_client))
    assert _run(currency.default_currency(None)) == "ISK"
    assert _run(currency.default_currency("eur")) == "EUR"  # an explicit currency always wins


# ----------------------------------------------------------------------------- local / global feeds
def test_local_feed_url_and_unknown_location():
    from app.services.insights import feeds

    assert feeds.local_feeds_for("news", None) == []
    assert feeds.local_feeds_for("news", {"country": None}) == []
    loc = {"country": "IS", "country_name": "Iceland", "city": "Testville"}
    (feed,) = feeds.local_feeds_for("scam", loc)
    parts = urlsplit(feed["url"])
    q = parse_qs(parts.query)
    assert parts.netloc == "news.google.com" and feed["region"] == "IS"
    assert q["gl"] == ["IS"] and q["ceid"] == ["IS:en"] and q["hl"] == ["en-IS"]
    assert '"Testville" OR "Iceland"' in q["q"][0] and "scam" in q["q"][0]


def test_local_and_global_sections(clean, auth_client, monkeypatch):
    import uuid

    from app.services.insights import feeds, net

    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(feeds, "feeds_for", lambda c: [{"name": f"{c} world", "url": f"https://{c}.example/rss"}])
    seen: list[str] = []

    async def fake_fetch(url, **kw):
        seen.append(url)
        if url.startswith("https://news.google.com/rss/search"):
            return FakeResponse(RSS_TMPL.format(title="Local", a=f"Local one {tag}", b=f"Local two {tag}",
                                                host="local.example", tag=tag))
        if url.startswith("https://news.example"):
            return FakeResponse(RSS_TMPL.format(title="World", a=f"World one {tag}", b=f"World two {tag}",
                                                host="world.example", tag=tag))
        return FakeResponse(b"", 404)

    monkeypatch.setattr(net, "fetch", fake_fetch)
    h = api_headers(auth_client)
    # unknown location: Global only, the Local section asks for the location
    r = auth_client.get("/api/insights/items?category=news&region=local", headers=h).json()
    assert r["items"] == [] and r["location_needed"] is True
    assert auth_client.get("/api/insights/items?category=news&region=moon", headers=h).status_code == 400

    auth_client.put("/api/settings/location", json={"country": "IS", "city": "Testville"}, headers=h)
    job = auth_client.post("/api/insights/update", json={"categories": ["news"], "market": False},
                           headers=api_headers(auth_client)).json()["job_id"]
    drain_jobs()
    result = auth_client.get(f"/api/jobs/{job}", headers=h).json()
    assert result["status"] == "succeeded", result
    assert result["result"]["feeds"]["local"] == {"country": "IS", "feeds": 1}
    assert any("gl=IS" in u for u in seen)

    local = auth_client.get("/api/insights/items?category=news&region=local&limit=50", headers=h).json()["items"]
    world = auth_client.get("/api/insights/items?category=news&region=global&limit=50", headers=h).json()["items"]
    both = auth_client.get("/api/insights/items?category=news&limit=50", headers=h).json()["items"]
    assert {i["title"] for i in local} >= {f"Local one {tag}", f"Local two {tag}"}
    assert all(i["region"] == "IS" for i in local) and all("@region:IS" not in i["tags"] for i in local)
    assert not any(tag in i["title"] and i["title"].startswith("Local") for i in world)
    assert any(i["title"] == f"World one {tag}" for i in world) and all(i["region"] is None for i in world)
    assert {f"Local one {tag}", f"World one {tag}"} <= {i["title"] for i in both}
    # semantic search keeps the section
    found = auth_client.get(f"/api/insights/items?category=news&region=local&q=Local+one+{tag}", headers=h).json()
    assert found["items"] and all(i["region"] == "IS" for i in found["items"])

    # the AI tool understands "local news"
    from app.skills.insights_tools import news_latest
    from app.skills.tools import ToolContext

    out = _run(news_latest(ToolContext(), category="news", region="local", limit=20))
    assert out["ok"] and out["region"] == "local" and out["location"].endswith("Iceland")
    assert out["items"] and all(i["section"] == "local" for i in out["items"])
    hinted = _run(news_latest(ToolContext(), category="news", query="local news", limit=20))
    assert hinted["region"] == "local" and all(i["section"] == "local" for i in hinted["items"])
    page = auth_client.get("/insights/news", headers=h)
    assert page.status_code == 200 and "Local · Iceland" in page.text


def test_tool_local_news_without_location(clean):
    from app.skills.insights_tools import market_quote, news_latest
    from app.skills.tools import ToolContext

    out = _run(news_latest(ToolContext(), category="scam", region="local"))
    assert out["ok"] and out["region"] == "global" and "location is not set" in out["note"]
    near = _run(news_latest(ToolContext(), category="scam", query="scams near me"))
    assert near["region"] == "global" and "location is not set" in near["note"]
    res = _run(market_quote(ToolContext(), symbol="my local market"))
    assert res["ok"] is False and "location" in res["error"]


# ----------------------------------------------------------------------------- local market
def test_local_market_from_cache(clean, auth_client, monkeypatch):
    from datetime import date, timedelta

    from app.db.session import get_sessionmaker
    from app.models.insights import MarketQuote
    from app.services.insights import market

    assert [(r, i.symbol) for r, i in market.local_symbols("JP")] == [("index", "^nkx"), ("fx", "usdjpy")]
    assert [r for r, _ in market.local_symbols("US")] == ["index"]  # USD is local: no FX tile
    assert market.local_symbols(None) == []

    async def seed():
        async with get_sessionmaker()() as db:
            await db.execute(MarketQuote.__table__.delete().where(MarketQuote.symbol.in_(["^nkx", "usdjpy"])))
            for i, close in enumerate([100.0, 110.0]):
                db.add(MarketQuote(symbol="usdjpy", day=date.today() - timedelta(days=1 - i), open=close, high=close,
                                   low=close, close=close, volume=0))
            await db.commit()

    _run(seed())
    h = api_headers(auth_client)
    auth_client.put("/api/settings/location", json={"country": "JP"}, headers=h)
    d = auth_client.get("/api/market/local", headers=h).json()
    assert d["known"] and d["currency"] == "JPY" and d["missing"] == ["^nkx"] and d.get("job_id")
    fx = next(i for i in d["items"] if i["role"] == "fx")
    assert fx["last_price"] == 110.0 and fx["change_pct"] == pytest.approx(10.0) and fx["name"] == "USD/JPY"
    wl = auth_client.get("/api/market/watchlist", headers=h).json()
    assert wl["price_currency"]["code"] == "JPY" and "fx" in wl

    async def unseed():
        async with get_sessionmaker()() as db:
            await db.execute(MarketQuote.__table__.delete().where(MarketQuote.symbol == "usdjpy"))
            await db.commit()

    _run(unseed())


def test_watchlist_conversion_text():
    from app.routers.insights import add_conversions

    table = {"rates": {"USD": 1.0, "EUR": 0.8, "GBP": 0.5}}
    items = [{"currency": "USD", "last_price": 175.2}, {"currency": "GBX", "last_price": 1000.0},
             {"currency": None, "last_price": 5000.0}, {"currency": "EUR", "last_price": 10.0}]
    add_conversions(items, "EUR", table)
    assert items[0]["converted"]["text"] == "≈ EUR 140.16 (USD 175.20)"
    assert items[1]["converted"]["text"] == "≈ EUR 16.00 (GBP 10.00)"  # pence -> pounds first
    assert items[2]["converted"] is None and items[3]["converted"] is None


def test_local_scam_items_do_not_teach_the_knowledge_base(clean, auth_client, fake_llm, monkeypatch):
    import uuid

    from app.services.insights import feeds, net

    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(feeds, "feeds_for", lambda c: [{"name": f"{c} world", "url": f"https://{c}.example/rss"}])

    async def fake_fetch(url, **kw):
        if url.startswith("https://news.google.com/rss/search"):
            return FakeResponse(RSS_TMPL.format(title="Local", a=f"Scammers send fake toll texts {tag}",
                                                b=f"Phishing link steals card data {tag}", host="local.example",
                                                tag=tag))
        return FakeResponse(b"", 404)

    monkeypatch.setattr(net, "fetch", fake_fetch)
    h = api_headers(auth_client)
    auth_client.put("/api/settings/location", json={"country": "IS"}, headers=h)
    job = auth_client.post("/api/insights/update", json={"categories": ["scam"], "market": False},
                           headers=api_headers(auth_client)).json()["job_id"]
    drain_jobs()
    res = auth_client.get(f"/api/jobs/{job}", headers=h).json()
    assert res["status"] == "succeeded" and res["result"]["feeds"]["categories"]["scam"]["new"] == 2
    assert "knowledge" not in res["result"]  # nothing was sent to the learner
    assert all(tag not in str(c) for c in fake_llm.calls)
    local = auth_client.get("/api/insights/items?category=scam&region=local", headers=h).json()["items"]
    assert {i["title"] for i in local} == {f"Scammers send fake toll texts {tag}",
                                           f"Phishing link steals card data {tag}"}
