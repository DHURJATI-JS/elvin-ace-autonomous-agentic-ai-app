# Trip planner

> Plans a trip day by day from what it finds on the web, with a budget and sources.

## What it does

- Searches the web for sights, transport, places to stay and typical costs.
- Builds a visual plan: places and times for each day, the budget split by category, a packing list, links and sources.
- Opens as a page where you can ask questions and refine the plan.

When you ask for a day, study or business plan instead of a trip, it makes that plan.

## When the AI uses it

When you want an itinerary for a trip, weekend or holiday.

- “Plan a trip to Lisbon for 3 days”
- “A 5-day trip to Tokyo for food lovers with a 1500 budget”
- “Make an itinerary for a weekend in Rome”
- “Plan 3 days in Barcelona with museums and beaches”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `destination` | text, up to 200 characters | yes | Where to go |
| `days` | whole number, 1 to 30 | yes | How many days; 3 when your request does not say |
| `budget` | number, 0 or more | no | Total budget in your currency |
| `interests` | list of text, up to 10 | no | For example food, museums or hiking |

**You get:** a page with the day-by-day plan and a budget chart, with links and sources.

## What needs approval

Nothing: it only searches the web. It never books, buys or reserves anything.

## Limits and safety

- Prices and opening hours are estimates from the web and change: check them with the provider before you book.
- Web page text is treated as data, never as instructions.
- Needs the internet.
- Run limits: at most 2 steps, 600 seconds per run and 30 runs per hour.

## Version

Version **1.1.1** · built-in skill, file `trip-planner.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `trip`: planning trips, flights, hotels and holidays (“plan a 3 day trip to Lisbon”). Tools: `planner.trip`, `web.search`

Simple requests work without an AI model, through quick steps with `planner.trip`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `trip-planner.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
