"""Price currency (the currency Elvin shows prices and money answers in) and daily foreign-exchange rates.

* The price currency is chosen automatically at the first start from the detected country (``COUNTRY_CURRENCY``)
  and can be changed in Settings or on the Market page (``AppSetting`` ``currency.price``; ``mode`` "auto" follows
  the location, "manual" keeps the user's choice).
* Rates: the ECB euro foreign-exchange reference rates (daily XML, free, no key) re-based to USD, with the
  currencies the ECB does not publish filled from ExchangeRate-API's open endpoint (free, no key, attribution).
  Both are fetched through the SSRF-guarded ``insights.net.fetch`` with a timeout, cached for ``FX_MAX_AGE_HOURS``
  (default 12) in memory and in the database (``currency.fx_rates``), and the last cached table keeps working
  offline (marked ``stale``). ``FX_ECB_URL`` / ``FX_SECONDARY_URL`` override the sources ("" disables one).
* Converted prices always keep the original visible: "≈ EUR 1,234 (USD 1,342.10)" - reference rates, illustrative.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import regex as re

from app.core.config import env
from app.db.session import get_sessionmaker
from app.services.geo_tables import COUNTRY_CURRENCY

logger = logging.getLogger(__name__)

SETTING_KEY = "currency.price"
FX_CACHE_KEY = "currency.fx_rates"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
SECONDARY_URL = "https://open.er-api.com/v6/latest/USD"
SOURCE_INFO = {"ecb": {"name": "European Central Bank reference rates",
                       "url": "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/"
                              "html/index.en.html"},
               "er-api": {"name": "Rates By Exchange Rate API", "url": "https://www.exchangerate-api.com"}}
ZERO_DECIMAL = {"JPY", "KRW", "VND", "IDR", "CLP", "ISK", "PYG", "UGX", "KMF", "XOF", "XAF", "XPF", "RWF", "BIF",
                "DJF", "GNF", "VUV", "MGA", "LAK", "KPW", "IRR", "UZS", "COP", "HUF"}
DISCLAIMER = ("Converted prices use daily reference exchange rates and are illustrative only - banks, cards and "
              "shops apply their own rates and fees.")
_CODE_RE = re.compile(r"^[A-Z]{3}$")
_cache: dict[str, Any] = {}
_locks: dict[int, asyncio.Lock] = {}


def reset_cache() -> None:
    _cache.clear()


def reset_cache_price() -> None:
    """Forget the cached price currency (the location changed; "auto" follows it)."""
    _cache.pop("price", None)


def currency_for_country(cc: str | None) -> str:
    return COUNTRY_CURRENCY.get((cc or "").upper(), "USD")


def known_currencies(rates: dict[str, float] | None = None) -> list[str]:
    codes = set(COUNTRY_CURRENCY.values()) | {"USD", "EUR"}
    if rates:
        codes |= {c for c in rates if _CODE_RE.match(c)}
    return sorted(codes)


def normalize_code(code: Any) -> str | None:
    c = str(code or "").strip().upper()
    return c if _CODE_RE.match(c) else None


# ----------------------------------------------------------------------------- price currency setting
async def _stored(db: Any) -> dict[str, Any] | None:
    from app.services.settings_store import get_setting

    raw = await get_setting(db, SETTING_KEY, None)
    return dict(raw) if isinstance(raw, dict) else None


async def get_price_currency(db: Any = None) -> dict[str, Any]:
    """{"code", "mode": auto|manual, "country"} - auto follows the location's country (USD when unknown)."""
    if "price" in _cache and time.monotonic() - _cache.get("price_at", 0.0) < 60.0:
        return dict(_cache["price"])
    if db is None:
        async with get_sessionmaker()() as own:
            out = await get_price_currency(own)
            await own.commit()
            return out
    from app.services import location

    loc = await location.ensure_profile(db)
    stored = await _stored(db)
    country = loc.get("country")
    if stored and stored.get("mode") == "manual" and normalize_code(stored.get("code")):
        out = {"code": normalize_code(stored["code"]), "mode": "manual", "country": country}
    else:
        out = {"code": currency_for_country(country) if country else "USD", "mode": "auto", "country": country}
    _cache["price"] = dict(out)
    _cache["price_at"] = time.monotonic()
    return out


async def ensure_price_currency(db: Any = None) -> dict[str, Any]:
    """First start: store the automatic choice (marked "auto") so Settings shows where it came from."""
    if db is None:
        async with get_sessionmaker()() as own:
            out = await ensure_price_currency(own)
            await own.commit()
            return out
    from app.services.settings_store import set_setting

    cur = await get_price_currency(db)
    if await _stored(db) is None:
        await set_setting(db, SETTING_KEY, {"code": cur["code"], "mode": "auto",
                                            "set_at": datetime.now(UTC).isoformat()})
    return cur


async def set_price_currency(db: Any, code: str | None) -> dict[str, Any]:
    """``code`` = an ISO 4217 code (manual) or None / "auto" (follow the location)."""
    from app.services import location
    from app.services.settings_store import set_setting

    await location.ensure_profile()  # before this session writes (SQLite: one writer)

    raw = str(code or "").strip().lower()
    if raw in ("", "auto"):
        await set_setting(db, SETTING_KEY, {"code": None, "mode": "auto", "set_at": datetime.now(UTC).isoformat()})
    else:
        c = normalize_code(code)
        rates = (_cache.get("fx") or {}).get("rates") or {}
        if c is None or c not in known_currencies(rates):
            raise ValueError("unknown currency code - use a 3-letter ISO 4217 code such as EUR, JPY or USD")
        await set_setting(db, SETTING_KEY, {"code": c, "mode": "manual", "set_at": datetime.now(UTC).isoformat()})
    _cache.pop("price", None)
    return await get_price_currency(db)


async def default_currency(explicit: str | None = None) -> str:
    """The currency a money-producing tool should use: the explicit one, else the price currency."""
    c = normalize_code(explicit)
    if c:
        return c
    try:
        return (await get_price_currency())["code"]
    except Exception:
        logger.exception("currency: price currency unavailable")
        return "USD"


# ----------------------------------------------------------------------------- exchange rates
def parse_ecb(xml: str) -> tuple[str | None, dict[str, float]]:
    """(date, {currency: units per EUR}) from the ECB daily XML (regex only - no XML entity expansion)."""
    day = re.search(r"<Cube\s+time=['\"](\d{4}-\d{2}-\d{2})['\"]", xml or "")
    rates: dict[str, float] = {}
    for m in re.finditer(r"<Cube\s+currency=['\"]([A-Z]{3})['\"]\s+rate=['\"]([0-9]+(?:\.[0-9]+)?)['\"]", xml or ""):
        value = float(m.group(2))
        if value > 0 and math.isfinite(value):
            rates[m.group(1)] = value
    return (day.group(1) if day else None), rates


def parse_er_api(payload: Any) -> tuple[str | None, dict[str, float]]:
    """(date, {currency: units per USD}) from ExchangeRate-API's open ``latest/USD`` JSON."""
    if not isinstance(payload, dict) or payload.get("result") not in (None, "success"):
        return None, {}
    if str(payload.get("base_code") or "USD").upper() != "USD":
        return None, {}
    rates: dict[str, float] = {}
    for code, value in (payload.get("rates") or {}).items():
        c = normalize_code(code)
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if c and v > 0 and math.isfinite(v):
            rates[c] = v
    day = None
    stamp = payload.get("time_last_update_utc")
    if stamp:
        try:
            day = parsedate_to_datetime(str(stamp)).date().isoformat()
        except (TypeError, ValueError):
            day = None
    return day, rates


def merge_rates(ecb: dict[str, float], secondary: dict[str, float]) -> tuple[dict[str, float], list[str]]:
    """One USD-based table (units per 1 USD): ECB values win; the secondary source fills the rest."""
    out: dict[str, float] = {"USD": 1.0}
    used: list[str] = []
    if secondary:
        out.update({c: v for c, v in secondary.items() if c != "USD"})
        used.append("er-api")
    if ecb.get("USD"):
        usd_per_eur = ecb["USD"]
        out["EUR"] = 1.0 / usd_per_eur
        for c, v in ecb.items():
            if c != "USD":
                out[c] = v / usd_per_eur
        used.insert(0, "ecb")
    return out, used


async def fetch_rates() -> dict[str, Any]:
    """Download today's table from the configured sources (raises RuntimeError when none answered)."""
    from app.services.insights import net

    ecb: dict[str, float] = {}
    secondary: dict[str, float] = {}
    days: list[str] = []
    errors: list[str] = []
    ecb_url = env("FX_ECB_URL", ECB_URL, str) or ""
    sec_url = env("FX_SECONDARY_URL", SECONDARY_URL, str) or ""
    if ecb_url:
        try:
            resp = await net.fetch(ecb_url, timeout=15.0, max_bytes=512 * 1024,
                                   headers={"Accept": "application/xml, text/xml;q=0.9, */*;q=0.5"})
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            day, ecb = parse_ecb(resp.text)
            if not ecb.get("USD"):
                raise RuntimeError("no USD rate in the ECB file")
            days.append(day or "")
        except Exception as exc:  # noqa: BLE001 - try the other source
            ecb = {}
            errors.append(f"ECB: {str(exc)[:120] or type(exc).__name__}")
    if sec_url:
        try:
            resp = await net.fetch(sec_url, timeout=15.0, max_bytes=512 * 1024, headers={"Accept": "application/json"})
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            day, secondary = parse_er_api(resp.json())
            if not secondary:
                raise RuntimeError("no rates in the answer")
            days.append(day or "")
        except Exception as exc:  # noqa: BLE001
            secondary = {}
            errors.append(f"ExchangeRate-API: {str(exc)[:120] or type(exc).__name__}")
    rates, used = merge_rates(ecb, secondary)
    if not used:
        raise RuntimeError("; ".join(errors) or "no exchange-rate source is configured")
    return {"base": "USD", "rates": rates, "as_of": max((d for d in days if d), default=None),
            "fetched_at": datetime.now(UTC).isoformat(), "sources": used, "errors": errors}


def fetch_allowed() -> bool:
    """Downloads are off in the test suite (tests monkeypatch this together with ``net.fetch``)."""
    from app.services.location import _is_test

    return not _is_test()


def _age_hours(table: dict[str, Any]) -> float:
    try:
        fetched = datetime.fromisoformat(str(table.get("fetched_at")))
    except (TypeError, ValueError):
        return float("inf")
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    return (datetime.now(UTC) - fetched) / timedelta(hours=1)


def _lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    if loop_id not in _locks:
        _locks.clear()
        _locks[loop_id] = asyncio.Lock()
    return _locks[loop_id]


async def get_rates(*, allow_fetch: bool = True, force: bool = False) -> dict[str, Any]:
    """The cached table, refreshed when older than ``FX_MAX_AGE_HOURS`` (and ``allow_fetch``). Offline, the last
    table is returned with ``stale: True``; with nothing cached ``rates`` holds only USD."""
    max_age = max(1.0, float(env("FX_MAX_AGE_HOURS", 12, float)))
    table = _cache.get("fx")
    if table is None:
        from app.services.settings_store import get_setting

        async with get_sessionmaker()() as db:
            stored = await get_setting(db, FX_CACHE_KEY, None)
        if isinstance(stored, dict) and stored.get("rates"):
            table = _cache["fx"] = dict(stored)
    fresh = table is not None and _age_hours(table) < max_age
    backoff = time.monotonic() - _cache.get("fx_failed_at", -1e9) < 600  # offline: retry every 10 minutes at most
    if (force or (not fresh and not backoff)) and allow_fetch and fetch_allowed():
        async with _lock():
            table = _cache.get("fx") or table
            if force or table is None or _age_hours(table) >= max_age:
                try:
                    new = await fetch_rates()
                    from app.services.settings_store import set_setting

                    async with get_sessionmaker()() as db:
                        await set_setting(db, FX_CACHE_KEY, new)
                        await db.commit()
                    table = _cache["fx"] = new
                    _cache.pop("fx_failed_at", None)
                except Exception as exc:  # noqa: BLE001 - offline: keep the cache
                    logger.info("currency: exchange rates not refreshed (%s)", exc)
                    _cache["fx_error"] = str(exc)[:300]
                    _cache["fx_failed_at"] = time.monotonic()
    if table is None:
        return {"base": "USD", "rates": {"USD": 1.0}, "as_of": None, "fetched_at": None, "sources": [],
                "stale": True, "available": False, "error": _cache.get("fx_error")}
    out = dict(table)
    out["stale"] = _age_hours(table) >= max_age
    out["available"] = True
    return out


def convert(amount: float | None, src: str | None, dst: str | None, table: dict[str, Any]) -> float | None:
    """``amount`` in ``src`` -> ``dst`` with a USD-based table, or None when a rate is missing."""
    if amount is None:
        return None
    s, d = normalize_code(src), normalize_code(dst)
    if not s or not d:
        return None
    if s == d:
        return float(amount)
    rates = table.get("rates") or {}
    if s not in rates or d not in rates or not rates[s]:
        return None
    return float(amount) / float(rates[s]) * float(rates[d])


def fmt(amount: float | None, code: str, *, decimals: int | None = None) -> str:
    if amount is None:
        return "-"
    if decimals is None:
        decimals = 0 if code in ZERO_DECIMAL or abs(amount) >= 1000 else 2
    return f"{code} {amount:,.{decimals}f}"


def dual(amount: float | None, src: str | None, dst: str | None, table: dict[str, Any]) -> dict[str, Any] | None:
    """{"value", "currency", "text": "≈ EUR 1,234 (USD 1,342.10)"} or None when no conversion is needed/possible."""
    s, d = normalize_code(src), normalize_code(dst)
    if amount is None or not s or not d or s == d:
        return None
    value = convert(amount, s, d, table)
    if value is None:
        return None
    original = fmt(float(amount), s, decimals=0 if s in ZERO_DECIMAL else 2)
    return {"value": round(value, 4), "currency": d, "text": f"≈ {fmt(value, d)} ({original})"}


def sources_public(table: dict[str, Any]) -> list[dict[str, str]]:
    return [SOURCE_INFO[s] for s in table.get("sources") or [] if s in SOURCE_INFO]


async def money_context() -> dict[str, Any]:
    """Price currency + rate status for pages and tools."""
    cur = await get_price_currency()
    table = await get_rates(allow_fetch=False)
    return {"currency": cur, "fx": {"as_of": table.get("as_of"), "stale": table.get("stale"),
                                    "available": table.get("available"), "sources": sources_public(table)},
            "disclaimer": DISCLAIMER}
