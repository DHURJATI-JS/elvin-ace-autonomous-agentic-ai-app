# Market analyst

> Looks up a stock, index, currency pair or crypto price, simulates possible futures, explains the risks and adds the
> latest market headlines.

## What it does

What you get depends on your words:

- “price” or “quote”: the latest price and how it changed;
- “history”, “chart” or “trend”: the price history as a chart;
- “simulate” or “Monte Carlo”: a simulation of possible future prices, drawn as a chart with percentile bands;
- “should I invest” or “suggest”: careful AI suggestions for the symbols you name, or for your watchlist;
- regular savings ("$1,000 a month for 10 years at 7%"): what they may grow to, with your figures and your currency:
  likely, low and high outcomes, what you paid in, and the chance of ending below it;
- “the news”: the latest stored headlines, with a local and a global part;
- anything else about a symbol ("how is it doing?"): the quote, how it did so far, a simulation and suggestions
  together, with the latest market headlines and scam alerts the app has stored.

Simulations and suggestions are saved as charts you can open and question later.

## When the AI uses it

When you ask about a stock, a crypto coin, your portfolio or the market.

- “Run a Monte Carlo on AAPL for the next year”
- “How is the stock of Microsoft doing?”
- “Show the price history of Tesla shares”
- “Should I invest in NVDA?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `symbol` | text, for example AAPL or BTC-USD | yes | The ticker. Company and coin names in your request are recognised too; at most 3 symbols per request |
| `days` | whole number, 5 to 1,260 | no | Trading days to look back or simulate; default 252, about one year |
| `paths` | whole number, 100 to 5,000 | no | How many simulated price paths; default 2,000 |

**You get:** the numbers with charts and a short explanation of the risks, always marked as not financial advice.

## What needs approval

Nothing: the skill only reads public price data. It never buys, sells or trades anything.

## Limits and safety

- Not financial advice. Simulations use past prices and assumptions, and markets can move against any forecast.
- Suggestions always come with their risks.
- Needs the internet for prices. The headlines are the ones the app fetched last; they are not about your symbol only.
- Run limits: at most 6 steps, 600 seconds per run and 60 runs per hour.

## Version

Version **1.1.3** · built-in skill, file `market-analyst.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `market`: shares, crypto and savings: quotes, history and projections (“what is Apple stock trading at?”). Tools: `market.quote`, `market.history`, `market.montecarlo`, `market.project_savings` and 2 more
- `news`: the latest headlines (“what's in the news today?”). Tools: `news.latest`, `news.update`, `web.search`

Simple requests work without an AI model, through quick steps with `market.project_savings`, `market.quote`, `news.latest`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `market-analyst.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
