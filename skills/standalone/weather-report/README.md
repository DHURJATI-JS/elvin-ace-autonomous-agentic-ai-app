# Weather report

> The weather right now and the forecast for the coming days, for your city or any other place.

## What it does

Asks a weather service and answers in plain words:

- the weather right now: sky, temperature, what it feels like, wind, humidity, rain;
- today, tomorrow, a weekday, a weekend or the whole week: lowest and highest temperature, chance of rain, wind, sunrise
  and sunset;
- a part of the day, such as "tomorrow evening".

It says which place and time the numbers are for. If the service does not answer, it says so and does not guess.

## When the AI uses it

When you ask about the weather in any chat.

- “What is the weather right now in my city?”
- “Will it rain in Oslo tomorrow?”
- “What's the weather like in Goa this weekend?”
- “How cold is it in New York, in Celsius?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | Your question |
| `place` | text, up to 120 characters | no | The place; your city from Settings → Location when missing |
| `when` | text, for example tomorrow, this weekend, friday evening | no | The day; today when missing |
| `units` | text: auto, metric or imperial | no | °C and km/h, or °F and mph; what is usual in that place when missing |

You do not fill these in: the AI takes them from your question.

**You get:** the weather for the place and day you asked about, with the source.

## What needs approval

Nothing: it only reads.

## Limits and safety

- Only the name of the place and its rounded position go to the weather service, nothing else about you.
- The forecast reaches 7 days ahead. Change it with `LIMIT_WEATHER_DAYS` in `.env` (at most 16).
- The same question is answered from memory for 15 minutes (`LIMIT_WEATHER_CACHE_MINUTES`).
- For a region or a country it takes the main city and names it.
- Forecasts are estimates. In dangerous weather follow the official warnings of your country.
- Run limits: at most 2 steps, 40 seconds per run and 120 runs per hour.

Weather data by [Open-Meteo.com](https://open-meteo.com/) (CC BY 4.0), free for personal use and without a key. Set
`WEATHER_API_URL` in `.env` to use another Open-Meteo server, or to nothing to switch the weather off.

## Version

Version **1.0.1** · built-in skill, file `weather-report.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `weather`: the weather now and the forecast for a place (“check the weather in Oslo and add a to-do to pack an umbrella”). Tools: `weather.forecast`

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `weather-report.md`. Steps that can need
your approval ask every time.
