"""The weather comes from a weather service, never from the model's imagination: the right place is found (the user's
city, "Goa", "Kochi" in the user's country, a country's main city), the day of the question is picked out, and the skill
answers questions about the weather at once - but never swallows a message that asks for something else as well."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from app.services import location, weather
from app.skills import loader, selection
from tests.test_skills_support import clamav, copy_builtin, run, skills_dir  # noqa: F401

DAYS = [f"2026-12-{d}" for d in range(20, 27)]  # a Sunday to a Saturday
PLACES = {
    "pune": [("Pune", "IN", "Maharashtra", "India", 3124458)],
    "kochi": [("Kochi", "JP", "Kochi", "Japan", 332059), ("Kochi", "IN", "Kerala", "India", 633553)],
    "delhi": [("Delhi", "IN", "Delhi", "India", 11034555), ("Delhi", "US", "New York", "United States", 3157)],
    "paris": [("Paris", "FR", "Île-de-France", "France", 2138551), ("Paris", "US", "Texas", "United States", 24171)],
    "panjim": [("Panjim", "IN", "Goa", "India", 70991)], "oslo": [("Oslo", "NO", "Oslo", "Norway", 1082575)]}


@pytest.fixture
def service(monkeypatch):
    """Open-Meteo, with the requests it got."""
    asked: list[dict[str, Any]] = []

    async def fetch(url: str, **kw: Any) -> Any:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        asked.append({"host": urlsplit(url).hostname, **query})
        if "name" in query:
            found = [{"name": n, "country_code": c, "admin1": a, "country": land, "population": p,
                      "latitude": 10.123456, "longitude": 20.987654}
                     for n, c, a, land, p in PLACES.get(query["name"].lower(), [])]
            data: dict[str, Any] = {"results": found} if found else {}
        else:
            hours = [f"{d}T{h:02d}:00" for d in DAYS for h in range(24)]
            n = len(DAYS)
            data = {"current": {"time": "2026-12-20T15:15", "temperature_2m": 21.4, "apparent_temperature": 20.6,
                                "relative_humidity_2m": 40, "precipitation": 0.0, "weather_code": 2,
                                "wind_speed_10m": 7.2, "wind_direction_10m": 88},
                    "hourly": {"time": hours, "temperature_2m": [int(h[11:13]) for h in hours],
                               "precipitation_probability": [70] * len(hours), "weather_code": [61] * len(hours)},
                    "daily": {"time": DAYS, "weather_code": [2, 61, 3, 0, 95, 1, 1], "temperature_2m_max": [22] * n,
                              "temperature_2m_min": [13] * n, "precipitation_probability_max": [0, 80, 10, 0, 90, 0, 0],
                              "precipitation_sum": [0.0] * n, "wind_speed_10m_max": [9.0] * n,
                              "sunrise": [f"{d}T06:15" for d in DAYS], "sunset": [f"{d}T17:02" for d in DAYS]}}
        return SimpleNamespace(content=json.dumps(data).encode())

    async def home(db: Any = None) -> dict[str, Any]:
        return {"country": "IN", "city": "Pune", "region": "Maharashtra", "timezone": "Asia/Kolkata", "mode": "manual"}

    weather._CACHE.clear()
    monkeypatch.setattr(weather.net, "fetch", fetch)
    monkeypatch.setattr(location, "ensure_profile", home)
    yield asked
    weather._CACHE.clear()


@pytest.mark.parametrize("place,label", [
    ("", "Pune, Maharashtra, India"), ("my city", "Pune, Maharashtra, India"), ("here", "Pune, Maharashtra, India"),
    ("Kochi", "Kochi, Kerala, India"),  # the one in the user's country
    ("Delhi", "Delhi, India"), ("Paris", "Paris, Île-de-France, France"),
    ("Paris, Texas", "Paris, Texas, United States"),
    ("goa", "Panjim, Goa, India"), ("Norway", "Oslo, Norway")])
def test_the_right_place_is_meant(service, place, label):
    out = run(weather.forecast(place))
    assert out["place"] == label and out["yours"] is (place in ("", "my city", "here"))


def test_only_the_rounded_position_is_sent(service):
    run(weather.forecast("Oslo"))
    assert service[-1]["latitude"] == "10.12" and service[-1]["longitude"] == "20.99"
    before = len(service)
    run(weather.forecast("Oslo"))
    assert len(service) == before, "the same question again costs no request"


@pytest.mark.parametrize("when,days,part", [
    ("", [20], ""), ("right now", [20], ""), ("tomorrow", [21], ""), ("tomorrow evening", [21], "evening"),
    ("day after tomorrow", [22], ""), ("friday", [25], ""), ("this weekend", [20], ""),  # it is Sunday already
    ("next weekend", [27], ""), ("tonight", [20], "night"), ("next 3 days", [20, 21, 22], ""),
    ("24 december", [24], "")])
def test_the_day_of_the_question(when, days, part):
    found, of_day = weather.wanted_days(when, date(2026, 12, 20))
    assert [d.day for d in found] == days and of_day == part


def test_the_answer_holds_numbers_with_units_for_the_day_asked_about(service):
    out = run(weather.forecast("Oslo", "tomorrow evening"))
    day = out["asked_about"][0]
    assert "days" not in out  # with the whole week there, "this weekend" was answered with seven days
    assert day["day"] == "tomorrow, 21 December" and day["weather"] == "light rain" and day["chance_of_rain"] == "80 %"
    assert day["part"] == "evening: light rain, 18 to 22 °C, chance of rain up to 70 %"
    assert out["now"]["temperature"] == "21 °C" and out["now"]["wind"] == "7 km/h from the east"
    assert "imperial" not in service[-1] and run(weather.forecast("Paris, Texas"))["now"]["temperature"].endswith("°F")
    late = run(weather.forecast("Oslo", "3 january"))
    assert late["asked_about"] is None and "7 days ahead" in late["note"]


def test_no_place_and_no_service_are_said_and_nothing_is_guessed(service, monkeypatch):
    from app.skills.tools import ToolContext, call

    out = run(call("weather.forecast", ToolContext(), {"place": "Zzyzxqwert"}))
    assert out["ok"] is False and "could not find a place" in out["error"] and "now" not in out

    async def down(url: str, **kw: Any) -> Any:
        raise OSError("no network")

    weather._CACHE.clear()
    monkeypatch.setattr(weather.net, "fetch", down)
    out = run(call("weather.forecast", ToolContext(), {"place": "Oslo"}))
    assert out["ok"] is False and "does not answer right now" in out["error"]
    monkeypatch.setenv("WEATHER_API_URL", "")
    assert "switched off" in run(call("weather.forecast", ToolContext(), {"place": "Oslo"}))["error"]


# ------------------------------------------------------------------------------------------------- the skill
@pytest.fixture
def skill(skills_dir, clamav):
    copy_builtin(skills_dir, "weather-report")
    run(loader.startup_sync())
    return run(loader.runtime_skill("weather-report"))


@pytest.mark.parametrize("text", [
    "What is the weather right now in my city?", "what's the weather like in Goa this weekend?",
    "weather in Oslo tomorrow", "will it rain tomorrow?", "is it going to rain in Oslo today",
    "do I need an umbrella today?",
    "how hot is it in Delhi?", "how cold will it be tonight", "Oslo weather", "show me the weather for friday",
    "chance of rain in Pune today?",
    "when is sunset in Oslo?", "is it cold outside?", "and will it snow in Oslo?"])
def test_weather_questions_are_answered_at_once(skill, text):
    found = selection.asked_skill(text)
    assert found is not None and found.name == "weather-report", text


@pytest.mark.parametrize("text", [
    "remind me every morning to check the weather", "write a poem about the rain", "what's the weather in Oslo and "
    "remind me to pack a coat", "check the weather in Oslo, then add a to-do to buy an umbrella",
    "how does a weather forecast work?", "build me a weather app", "what is a weather balloon?", "I love this weather",
    "is it hot in here for my CPU or should I clean the fan? Open the task manager", "explain the water cycle",
    "draw a storm over the sea", "what is the capital of Norway?"])
def test_other_messages_are_left_to_the_planner(skill, text):
    assert selection.asked_skill(text) is None, text


@pytest.mark.parametrize("text,place,days", [
    ("What is the weather right now in my city?", "Pune, Maharashtra, India", [20]),
    ("will it rain in Oslo tomorrow?", "Oslo, Norway", [21]),
    ("what's the weather like in Goa this weekend?", "Panjim, Goa, India", [20]),
    ("how cold is it in Paris, Texas in celsius", "Paris, Texas, United States", [20]),
    ("Oslo weather", "Oslo, Norway", [20]), ("is it cold outside?", "Pune, Maharashtra, India", [20]),
    ("weather for friday evening", "Pune, Maharashtra, India", [25])])
def test_the_skill_reads_the_place_and_the_day(skill, service, text, place, days):
    facts = json.loads(run(selection.read_facts(skill, text)))["weather"]
    assert facts["ok"], facts
    assert facts["place"] == place and [int(d["date"][-2:]) for d in facts["asked_about"]] == days
    if "celsius" in text:
        assert facts["now"]["temperature"].endswith("°C")
