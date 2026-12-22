"""``weather.forecast``: the weather now and for the coming days (app/services/weather.py). The wording rules are in the
skill skills/builtin/weather-report.md."""

from __future__ import annotations

from typing import Any

from app.services import weather
from app.skills.tools import FLOWS, PUBLIC, READ, Flow, ToolContext, tool


@tool("weather.forecast", "The weather now and the forecast for a place, from a weather service. place: a city (empty: "
                          "the user's own city); when: the day in words ('tomorrow', 'this weekend', 'friday "
                          "evening'); units: auto, metric or imperial. Always use it for the weather, never answer "
                          "from memory.",
      category="insights", params={"type": "object", "additionalProperties": False, "properties": {
          "place": {"type": "string", "maxLength": 120}, "when": {"type": "string", "maxLength": 80},
          "units": {"type": "string", "enum": ["auto", "metric", "imperial"]}}})
async def weather_forecast(ctx: ToolContext, place: str = "", when: str = "", units: str = "auto") -> dict[str, Any]:
    try:
        out = await weather.forecast(place, when, units)
    except weather.WeatherError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)}
    return {**out, "artifacts": [{"type": "link", "url": weather.SOURCE["url"],
                                  "title": f"Weather data by {weather.SOURCE['name']}"}]}


FLOWS.setdefault("weather.forecast", Flow(PUBLIC, READ))  # like a market quote: only the name of the place is sent
