"""Weather now and the forecast, from Open-Meteo (free, no key, attribution: https://open-meteo.com/).

A question about the weather used to be researched on web pages (45 seconds) or, worse, was answered from the model's
imagination. This asks a weather service: one request finds the place, one gets the numbers, both through the
SSRF-guarded ``insights.net.fetch`` and cached for ``LIMIT_WEATHER_CACHE_MINUTES``.

* Only the name of a place and its rounded coordinates leave the app, never the user's exact position.
* Without a place the user's city from Settings → Location is meant.
* °C and km/h, or °F and mph where those are used; the question can ask for the other.
* ``WEATHER_API_URL`` / ``WEATHER_PLACES_URL`` in .env name another Open-Meteo server ("" switches the tool off).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import regex as re

from app.core.config import env
from app.core.limits import LIMITS
from app.services import location
from app.services.insights import net

logger = logging.getLogger(__name__)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
PLACES_URL = "https://geocoding-api.open-meteo.com/v1/search"
SOURCE = {"name": "Open-Meteo", "url": "https://open-meteo.com/"}
FAHRENHEIT = frozenset({"US", "LR", "BS", "BZ", "KY", "PW", "FM", "MH"})
#: WMO weather codes in words
CODES = {0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
         51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
         61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
         71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
         82: "violent showers", 85: "light snow showers", 86: "heavy snow showers", 95: "thunderstorm",
         96: "thunderstorm with light hail", 99: "thunderstorm with heavy hail"}
#: Regions and islands people ask about by name -> the city whose weather is meant (the place service only knows cities)
REGIONS = {
    "goa": "Panjim, India", "kerala": "Kochi, India", "rajasthan": "Jaipur, India", "gujarat": "Ahmedabad, India",
    "punjab": "Amritsar, India", "haryana": "Gurugram, India", "himachal": "Shimla, India",
    "himachal pradesh": "Shimla, India", "uttarakhand": "Dehradun, India", "kashmir": "Srinagar, India",
    "ladakh": "Leh, India", "sikkim": "Gangtok, India", "assam": "Guwahati, India", "meghalaya": "Shillong, India",
    "tamil nadu": "Chennai, India", "karnataka": "Bengaluru, India", "telangana": "Hyderabad, India",
    "andhra pradesh": "Visakhapatnam, India", "maharashtra": "Mumbai, India", "west bengal": "Kolkata, India",
    "odisha": "Bhubaneswar, India", "bihar": "Patna, India", "jharkhand": "Ranchi, India",
    "madhya pradesh": "Bhopal, India", "uttar pradesh": "Lucknow, India", "chhattisgarh": "Raipur, India",
    "andaman": "Port Blair, India", "lakshadweep": "Kavaratti, India", "bali": "Denpasar, Indonesia",
    "java": "Jakarta, Indonesia", "phuket": "Phuket, Thailand", "tuscany": "Florence, Italy",
    "sicily": "Palermo, Italy", "sardinia": "Cagliari, Italy", "crete": "Heraklion, Greece",
    "santorini": "Thira, Greece", "corsica": "Ajaccio, France", "provence": "Marseille, France",
    "brittany": "Rennes, France", "normandy": "Rouen, France", "bavaria": "Munich, Germany",
    "tyrol": "Innsbruck, Austria",
    "andalusia": "Seville, Spain", "catalonia": "Barcelona, Spain", "mallorca": "Palma, Spain",
    "ibiza": "Eivissa, Spain", "tenerife": "Santa Cruz de Tenerife, Spain", "algarve": "Faro, Portugal",
    "madeira": "Funchal, Portugal", "azores": "Ponta Delgada, Portugal", "scotland": "Edinburgh, United Kingdom",
    "wales": "Cardiff, United Kingdom", "england": "London, United Kingdom", "cornwall": "Truro, United Kingdom",
    "california": "Los Angeles, California", "florida": "Miami, Florida", "texas": "Dallas, Texas",
    "hawaii": "Honolulu, Hawaii", "alaska": "Anchorage, Alaska", "colorado": "Denver, Colorado",
    "ontario": "Toronto, Canada", "quebec": "Québec, Canada", "british columbia": "Vancouver, Canada",
    "tasmania": "Hobart, Australia", "queensland": "Brisbane, Australia", "dubai": "Dubai, United Arab Emirates"}
_WINDS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")
#: "in my city", "here", "outside": the user's own place
_OWN = re.compile(r"^\W*(?:(?:in|at|around|near)\s+)?(?:(?:my|our|this|the)\s+(?:own\s+)?(?:city|town|village|place|"
                  r"area|region|location|home|current\s+location|house|neighbou?rhood)|here|home|me|outside|near\s*by|"
                  r"local(?:ly)?)\W*$", re.I)
_CACHE: dict[str, tuple[float, Any]] = {}


class WeatherError(ValueError):
    """Why there is no weather - written for the user."""


def available() -> bool:
    return bool(env("WEATHER_API_URL", FORECAST_URL).strip() and env("WEATHER_PLACES_URL", PLACES_URL).strip())


async def _get(url: str, query: dict[str, Any]) -> Any:
    full = f"{url}?{urlencode(query)}"
    kept = _CACHE.get(full)
    if kept is not None and time.monotonic() - kept[0] < LIMITS["weather_cache_minutes"] * 60:
        return kept[1]
    try:
        resp = await net.fetch(full, timeout=12.0, max_bytes=256 * 1024, headers={"Accept": "application/json"})
        data = json.loads(resp.content)
    except Exception as exc:
        logger.info("the weather service did not answer: %s", type(exc).__name__)
        raise WeatherError("The weather service does not answer right now. Try again in a few minutes.") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise WeatherError("The weather service could not answer this question.")
    if len(_CACHE) > 200:
        _CACHE.clear()
    _CACHE[full] = (time.monotonic(), data)
    return data


#: Short names of countries, and the main city where the first time zone is called after another one
COUNTRY_WORDS = frozenset({"usa", "us", "america", "uk", "britain", "great britain", "holland", "uae", "emirates"})
MAIN_CITY = {"CN": "Beijing", "IN": "New Delhi", "AU": "Sydney", "BR": "São Paulo", "CA": "Toronto", "ID": "Jakarta",
             "CH": "Zurich", "TR": "Ankara", "NZ": "Auckland", "ZA": "Johannesburg", "VN": "Hanoi", "US": "New York",
             "RU": "Moscow", "MX": "Mexico City", "ES": "Madrid", "PT": "Lisbon", "AR": "Buenos Aires",
             "CL": "Santiago", "KZ": "Astana", "MN": "Ulaanbaatar", "UA": "Kyiv", "EC": "Quito",
             "MY": "Kuala Lumpur", "CD": "Kinshasa", "CY": "Nicosia", "GL": "Nuuk"}


def _zone_city(country: str) -> str:
    zones = location.timezones_for_country(country)
    first = location._first_zone(country)  # noqa: SLF001 - same package
    return (first or (zones[0] if zones else country)).rsplit("/", 1)[-1].replace("_", " ")


async def find_place(name: str, home: str | None = None) -> dict[str, Any]:
    """The place a name means: "Paris", "Paris, Texas". A big city wins; between small ones the user's country."""
    name = REGIONS.get(name.strip(" .,").casefold(), name)
    asked = re.sub(r"^the\s+", "", name.strip(" .,").casefold())
    country = location.country_for_name(asked)
    if country and asked in {location.country_name(country).casefold(), *COUNTRY_WORDS}:
        # "Norway": its main city (the one its time zone is called after), not the middle of the map
        name = f"{MAIN_CITY.get(country) or _zone_city(country)}, {location.country_name(country)}"
    parts = [p.strip() for p in name.split(",") if p.strip()]
    if not parts:
        raise WeatherError("Which place?")
    data = await _get(env("WEATHER_PLACES_URL", PLACES_URL), {"name": parts[0], "count": 10, "language": "en"})
    found = [r for r in data.get("results") or [] if isinstance(r, dict) and "latitude" in r and "longitude" in r]
    for more in parts[1:]:
        want = more.casefold()
        code = (location.country_for_name(more) or more).upper()
        fits = [r for r in found if r.get("country_code") == code or any(
            want in str(r.get(k) or "").casefold() for k in ("country", "admin1", "admin2"))]
        found = fits or found
    if not found:
        raise WeatherError(f"I could not find a place called “{name[:80]}”.")
    best = found[0]
    mine = next((r for r in found if home and r.get("country_code") == home), None)
    if len(parts) == 1 and mine is not None and (int(mine.get("population") or 0) >= 100_000
                                                 or int(best.get("population") or 0) < 500_000):
        return mine
    return best


def _label(place: dict[str, Any]) -> str:
    parts = [place.get("name"), place.get("admin1"), place.get("country")]
    return ", ".join(dict.fromkeys(str(p) for p in parts if p))


def wanted_days(when: str, today: date) -> tuple[list[date], str]:
    """The days a question is about, and what part of the day: "tomorrow evening" -> ([tomorrow], "evening")."""
    text = " ".join((when or "").lower().split())
    part = next((p for p in ("morning", "afternoon", "evening", "night") if re.search(rf"\b(?:to)?{p}\b", text)), "")
    if not text or re.search(r"\b(?:now|today|tonight|this\s+(?:morning|afternoon|evening))\b", text):
        return [today], part
    if re.search(r"\bday\s+after\s+tomorrow\b", text):
        return [today + timedelta(days=2)], part
    if "tomorrow" in text:
        return [today + timedelta(days=1)], part
    if "weekend" in text:
        saturday = today + timedelta(days=(5 - today.weekday()) % 7 if today.weekday() != 6 else 0)
        days = [saturday] if saturday.weekday() == 6 else [saturday, saturday + timedelta(days=1)]
        return ([d + timedelta(days=7) for d in days] if "next" in text else days), part
    m = re.search(r"\b(\d{1,2})\s+days?\b", text)
    if m or "week" in text or "days" in text:
        return [today + timedelta(days=i) for i in range(min(int(m.group(1)) if m else 7, 14))], part
    names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    m = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b", text)
    if m:
        ahead = (names.index(m.group(1)) - today.weekday()) % 7
        return [today + timedelta(days=ahead or (7 if "next" in text else 0))], part
    from app.services.reminders import WhenError, parse_when

    try:
        return [parse_when(when, now=datetime(today.year, today.month, today.day).astimezone()).local.date()], part
    except WhenError:
        return [today], part


_HOURS = {"morning": (6, 11), "afternoon": (12, 17), "evening": (18, 22), "night": (22, 23)}


def _part_of_day(hourly: dict[str, Any], day: date, part: str, t: str) -> str:
    first, last = _HOURS[part]
    rows = [i for i, h in enumerate(hourly.get("time") or [])
            if h.startswith(day.isoformat()) and first <= int(h[11:13]) <= last]
    temps = [hourly["temperature_2m"][i] for i in rows if hourly["temperature_2m"][i] is not None]
    rain = [hourly["precipitation_probability"][i] or 0 for i in rows]
    codes = [hourly["weather_code"][i] for i in rows if hourly["weather_code"][i] is not None]
    if not temps:
        return ""
    sky = CODES.get(max(set(codes), key=codes.count), "") if codes else ""
    return (f"{part}: {sky}, {round(min(temps))} to {round(max(temps))} {t}, chance of rain up to "
            f"{max(rain, default=0)} %")


async def forecast(place: str = "", when: str = "", units: str = "auto") -> dict[str, Any]:
    """Now, the days the question is about, and the coming days. Raises :class:`WeatherError`."""
    if not available():
        raise WeatherError("The weather service is switched off (WEATHER_API_URL in .env).")
    here = location.public(await location.get_location())
    name = "" if _OWN.match(place or "") else " ".join((place or "").split())
    yours = not name
    if yours:
        name = ", ".join(p for p in (here["city"] or here["region"], here["country_name"]) if p)
        if not (here["city"] or here["region"]):
            raise WeatherError("I do not know your city. Name a place, or set it under Settings → Location.")
    spot = await find_place(name, here["country"])
    fahrenheit = units == "imperial" or (units != "metric" and spot.get("country_code") in FAHRENHEIT)
    t, speed = ("°F", "mph") if fahrenheit else ("°C", "km/h")
    days_ahead = max(1, min(int(LIMITS["weather_days"]), 16))
    data = await _get(env("WEATHER_API_URL", FORECAST_URL), {
        "latitude": round(float(spot["latitude"]), 2), "longitude": round(float(spot["longitude"]), 2),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,wind_speed_10m,"
                   "wind_direction_10m,is_day",
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,"
                 "wind_speed_10m_max,sunrise,sunset",
        "timezone": "auto", "forecast_days": days_ahead,
        **({"temperature_unit": "fahrenheit", "wind_speed_unit": "mph"} if fahrenheit else {})})
    now, daily = data.get("current") or {}, data.get("daily") or {}
    if not now or not daily.get("time"):
        raise WeatherError("The weather service sent no data for that place.")
    today = date.fromisoformat(daily["time"][0])
    asked, part = wanted_days(when, today)
    days = []
    for i, iso in enumerate(daily["time"]):
        day = date.fromisoformat(iso)
        text = _part_of_day(data.get("hourly") or {}, day, part, t) if part and day in asked else ""
        days.append({
            "day": ("today" if i == 0 else "tomorrow" if i == 1 else f"{day:%A}") + f", {day.day} {day:%B}",
            "weather": CODES.get(daily["weather_code"][i], "unknown"),
            "high": f"{round(daily['temperature_2m_max'][i])} {t}",
            "low": f"{round(daily['temperature_2m_min'][i])} {t}",
            "chance_of_rain": f"{daily['precipitation_probability_max'][i] or 0} %",
            "rain": f"{daily['precipitation_sum'][i] or 0} mm",
            "wind_up_to": f"{round(daily['wind_speed_10m_max'][i])} {speed}",
            "sunrise": daily["sunrise"][i][11:16], "sunset": daily["sunset"][i][11:16], "date": iso,
            **({"part": text} if text else {})})
    wind = _WINDS[round((now.get("wind_direction_10m") or 0) / 45) % 8]
    current = {"time": str(now.get("time") or "")[11:16], "weather": CODES.get(now.get("weather_code"), "unknown"),
               "temperature": f"{round(now['temperature_2m'])} {t}",
               "feels_like": f"{round(now['apparent_temperature'])} {t}",
               "wind": f"{round(now['wind_speed_10m'])} {speed} from the {wind}",
               "humidity": f"{now['relative_humidity_2m']} %", "rain_now": f"{now.get('precipitation') or 0} mm"}
    wanted = [d for d in days if date.fromisoformat(d["date"]) in asked]
    label = _label(spot)
    out: dict[str, Any] = {"ok": True, "place": label, "yours": yours, "now": current, "asked_about": wanted or None,
                           "source": SOURCE["name"]}
    if not (when or "").strip() or not wanted:  # with all seven days there, "this weekend" got the whole week
        out["days"] = days
    if not wanted:
        out["note"] = f"The forecast reaches {days_ahead} days ahead; the day asked about is later than that."
    first = (wanted or days)[0]
    out["summary"] = (f"{label}, {current['time']}: {current['weather']}, {current['temperature']} (feels like "
                      f"{current['feels_like']}). {first['day'][0].upper() + first['day'][1:]}: {first['weather']}, "
                      f"{first['low']} to {first['high']}, chance of rain {first['chance_of_rain']}.")
    return out
