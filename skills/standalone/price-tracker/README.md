# Price tracker

> Watches product prices, keeps a price history and tells you when a price drops to your target.

## What it does

- Opens the product page in the built-in browser and reads the name, price and currency from the page. When the price
  shows only in a picture, it reads it with OCR or the vision model.
- Adds the product to your tracked products and checks its price about once a day.
- Draws the price history, compares tracked products and answers questions about the charts.
- Sends an alert when the price reaches your target or goes below it.

## When the AI uses it

When you want to follow a price, hear about a price drop or look at price history.

- “Track the price of https://shop.example.com/item/42 and tell me when it is under 199”
- “Compare the price of my tracked products”
- “What was the lowest price on the chart?”
- “Check the price of my tracked products now”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `url` | text, up to 2,000 characters | yes | The product page. Comparing, checking and asking work without it |
| `target_price` | number, 0 or more | no | Alert me at or below this price; also read from “under 199” in your request |

**You get:** the product with its current price, how the price was read and how sure it is, and a link to its price
history; or a comparison, or an answer about a chart.

## What needs approval

Nothing: it only reads shop pages. It never buys anything or puts anything in a cart.

## Limits and safety

- Prices are read automatically and can be wrong or out of date: check the shop before you buy.
- At most 100 tracked products (`LIMIT_TRACKED_PRODUCTS`).
- Needs the built-in browser and OCR, and the internet.
- Run limits: at most 3 steps, 300 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `price-tracker.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `price`: product prices, deals and price drops (“track the price of this camera”). Tools: `products.track`, `products.check`, `web.search`

Simple requests work without an AI model, through quick steps with `products.track`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `price-tracker.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
