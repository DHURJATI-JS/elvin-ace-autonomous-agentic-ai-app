# Travel scout

> Finds restaurants, hotels and flight, train and bus prices on several websites and compares them in one table with sources.

## What it does

Searches the web, opens the best pages in the built-in browser and reads what they list. It then puts the offers side by
side:

- **Journeys**: flights, trains, buses and ferries with operator, departure, arrival, duration and price, cheapest first;
- **Places to stay**: name, area, rating and price per night;
- **Restaurants**: name, kitchen, rating, price level and opening hours, best rated first, also only those open now.

Prices are converted to your currency, with the original amount next to them. Under the table you see when it was checked
and which sites had to be skipped. Every row names its source.

If you also ask for a whole itinerary, the trip planner makes it.

## When the AI uses it

When you ask what a journey, a room or a meal costs, or where to find one.

- “Cheap flights from Lisbon to Madrid tomorrow”
- “How do I get from Kandy to Galle by bus on 24 December?”
- “Good Thai restaurants near me that are open now”
- “Find a hotel in Vienna for next Friday, at most 120 EUR”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `kind` | text: food, stays or transport | no | What to compare |
| `place` | text | no | Where to eat or stay; your city from Settings when missing |
| `from` | text | no | Start of the journey; your city from Settings when missing |
| `to` | text | no | Destination of the journey |
| `mode` | text: flight, train, bus or ferry | no | Only this kind of transport |
| `date` | text, such as tomorrow, this weekend or 2027-01-05 | no | The day |
| `return_date` | text | no | Day of the way back, or of checking out |
| `cuisine` | text | no | Kind of food |
| `budget` | text, such as 120 EUR | no | Highest price; without a currency it is yours |
| `open_now` | yes or no | no | Only places that are open right now |

You do not fill these in: the AI takes them from your sentence. The phrases it looks for are in the skill file.

**You get:** a table with at most 6 rows, the sources, the time it was checked, and the sites that were skipped with the
reason.

## What needs approval

Nothing: it only reads public pages. It never books, pays, signs in or fills in a form. If a site shows its prices only
after a form is filled in, it says so and skips the site.

## Limits and safety

- “Near me” is the city in your settings, not a position from your device.
- A site that blocks automated browsers is named and left alone. Many large booking sites do this, so the table is not the
  whole market.
- Prices, times and opening hours are what the sites showed at the time given. Check them before you go or book.
- Nothing is filled in from memory: a value that a page does not show stays empty.
- Run limits: at most 4 sites per comparison (`LIMIT_WEB_COMPARE_PAGES`), 7 minutes per run and 30 runs per hour.

## Version

Version **1.0.1** · built-in skill, file `travel-scout.md` · needs Elvin Ace 1.0.0 or newer and the built-in browser

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `places_and_fares`: finding restaurants and hotels, and flight, train, bus and ferry prices (“cheap flights from Lisbon to Madrid tomorrow”). Tools: `web.compare`, `context.here`, `web.search`, `planner.trip`

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `travel-scout.md`. Steps that can need
your approval ask every time.
