"""Settings -> Location & currency: the detected / chosen location ("Detect again"), the price currency and the
exchange-rate status. Location data stays on this PC (stored encrypted); nothing here uses IP geolocation."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.services import currency, location
from app.services.realtime import sync

router = APIRouter(tags=["settings"])


class LocationBody(BaseModel):
    country: str = Field(min_length=2, max_length=80)
    region: str = Field(default="", max_length=80)
    city: str = Field(default="", max_length=80)
    timezone: str = Field(default="", max_length=64)


class CurrencyBody(BaseModel):
    code: str = Field(default="auto", min_length=3, max_length=8)


async def _payload(db: Any) -> dict[str, Any]:
    loc = await location.get_location(db)
    price = await currency.get_price_currency(db)
    table = await currency.get_rates(allow_fetch=False)
    return {"location": loc, "currency": price,
            "local_currency": currency.currency_for_country(loc["country"]) if loc["known"] else None,
            "fx": {"as_of": table.get("as_of"), "fetched_at": table.get("fetched_at"), "stale": table.get("stale"),
                   "available": table.get("available"), "sources": currency.sources_public(table),
                   "count": len(table.get("rates") or {})},
            "disclaimer": currency.DISCLAIMER}


async def _changed(user_id: int, data: dict[str, Any]) -> None:
    currency.reset_cache_price()
    await sync(user_id, "location", "update", None, data)
    await sync(user_id, "settings", "update", None, {"location": data["location"], "currency": data["currency"]})


@router.get("/api/settings/location")
async def api_location(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return await _payload(db)


@router.get("/api/settings/location/options")
async def api_location_options(user: CurrentUser) -> dict[str, Any]:
    """Countries, time zones and currencies for the Settings form (static lists)."""
    table = await currency.get_rates(allow_fetch=False)
    countries = sorted(({"code": cc, "name": name} for cc, name in location.country_names().items()),
                       key=lambda c: c["name"])
    zones, _ = location.zone_table()
    by_country: dict[str, list[str]] = {}
    for zone, cc in sorted(zones.items()):
        by_country.setdefault(cc, []).append(zone)
    return {"countries": countries, "timezones": location.all_timezones(), "zones_by_country": by_country,
            "currencies": currency.known_currencies(table.get("rates"))}


@router.put("/api/settings/location")
async def api_set_location(body: LocationBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        await location.set_manual(db, country=body.country, region=body.region, city=body.city,
                                  timezone=body.timezone)
    except location.LocationError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    data = await _payload(db)
    await _changed(user.id, data)
    return {"ok": True, **data}


@router.post("/api/settings/location/detect")
async def api_detect_location(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """"Detect again": memories first, then this PC's region and time zone (offline)."""
    await location.redetect(db)
    await db.commit()
    data = await _payload(db)
    await _changed(user.id, data)
    return {"ok": True, **data}


@router.put("/api/settings/currency")
async def api_set_currency(body: CurrencyBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        await currency.set_price_currency(db, body.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    data = await _payload(db)
    await _changed(user.id, data)
    return {"ok": True, **data}


@router.post("/api/settings/currency/rates")
async def api_refresh_rates(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Download today's exchange rates now (the cached table keeps working when offline)."""
    table = await currency.get_rates(force=True)
    data = await _payload(db)
    await sync(user.id, "location", "update", None, data)
    return {"ok": bool(table.get("available")) and not table.get("stale"), **data,
            "error": None if not table.get("stale") else "Exchange rates could not be downloaded - using the cache."}


@router.get("/api/currency/convert")
async def api_convert(user: CurrentUser, amount: float, src: str = "USD", dst: str = "") -> dict[str, Any]:
    target = currency.normalize_code(dst) or (await currency.get_price_currency())["code"]
    source = currency.normalize_code(src)
    if source is None:
        raise HTTPException(400, "src must be a 3-letter currency code")
    table = await currency.get_rates(allow_fetch=False)
    value = currency.convert(amount, source, target, table)
    if value is None:
        raise HTTPException(404, f"no exchange rate for {source} -> {target} yet")
    return {"amount": amount, "src": source, "dst": target, "value": round(value, 4),
            "text": (currency.dual(amount, source, target, table) or {}).get("text") or currency.fmt(value, target),
            "as_of": table.get("as_of"), "stale": table.get("stale"), "disclaimer": currency.DISCLAIMER}
