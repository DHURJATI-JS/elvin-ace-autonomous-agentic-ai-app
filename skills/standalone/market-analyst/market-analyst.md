---json
{
  "schema_version": "1.0",
  "name": "market-analyst",
  "version": "1.1.3",
  "title": "Market analyst",
  "summary": "Looks at a stock or crypto symbol: quote, price history, Monte Carlo simulation, cautious suggestions, and the latest market headlines and scam alerts.",
  "description": "For a stock or crypto symbol the market analyst fetches the quote and the price history, runs a Monte Carlo simulation of possible future paths (shown as a chart with percentile bands), makes cautious suggestions and adds the latest market headlines and scam alerts the app has stored. Ask for only the quote, the history, a simulation or suggestions, and it does only that. It then summarises the risks and possible scenarios with clear wording: it can make suggestions, but it always explains the uncertainty and never promises returns.",
  "category": "finance",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "stock",
      "market",
      "crypto",
      "monte carlo",
      "invest",
      "portfolio",
      "ticker",
      "shares"
    ],
    "patterns": [
      "\\$[A-Z]{1,5}\\b",
      "\\bmonte\\s+carlo\\b"
    ],
    "intents": [
      "market",
      "news"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "symbol": {
        "type": "string",
        "description": "Ticker symbol, e.g. AAPL or BTC-USD",
        "pattern": "^[A-Za-z0-9.^=-]{1,15}$"
      },
      "days": {
        "type": "integer",
        "description": "History/simulation horizon in days",
        "minimum": 5,
        "maximum": 1260
      },
      "paths": {
        "type": "integer",
        "description": "Number of simulated paths",
        "minimum": 100,
        "maximum": 5000
      }
    },
    "required": [
      "symbol"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "summary": {
        "type": "string",
        "description": "What was done and the result"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "market.quote",
    "market.history",
    "market.montecarlo",
    "market.advice",
    "news.latest"
  ],
  "procedure": [
    {
      "id": "quote",
      "title": "Fetch the quote",
      "tool": "market.quote",
      "args": {
        "symbol": "{{input.symbol}}"
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "history",
      "title": "Fetch the price history",
      "tool": "market.history",
      "args": {
        "symbol": "{{input.symbol}}",
        "days": "{{input.days}}"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "sim",
      "title": "Run the Monte Carlo simulation",
      "tool": "market.montecarlo",
      "args": {
        "symbol": "{{input.symbol}}",
        "days": "{{input.days}}",
        "paths": "{{input.paths}}"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "advice",
      "title": "Make careful suggestions",
      "tool": "market.advice",
      "args": {
        "symbols": [
          "{{input.symbol}}"
        ]
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "news",
      "title": "Read the latest market news",
      "tool": "news.latest",
      "args": {
        "category": "market",
        "limit": 5
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "alerts",
      "title": "Read the latest scam alerts",
      "tool": "news.latest",
      "args": {
        "category": "scam",
        "limit": 3
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Never trades, buys or sells anything.",
      "Suggestions always come with the risks and the assumptions of the simulation.",
      "Scam warnings from the news feed are shown, never hidden."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 6,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Run a Monte Carlo on AAPL for the next year",
      "expected": "The simulation as a chart with percentile bands, with its assumptions and risks",
      "inputs": {
        "symbol": "AAPL",
        "days": 252,
        "paths": 2000
      }
    },
    {
      "prompt": "How is bitcoin doing?",
      "expected": "Quote, how it did so far, a simulation, careful suggestions and the latest headlines",
      "inputs": {
        "symbol": "BTC-USD"
      }
    }
  ],
  "disclaimer": "Not financial advice. Simulations use past prices and assumptions; markets can move against any forecast."
}
---
# Market analyst

## What it is

A market dashboard in a skill: quote, history, Monte Carlo simulation with percentile bands, careful suggestions, and the latest market headlines and scam alerts.

## When to use

Use it for questions about a stock or crypto, or to simulate future price ranges. The headlines come with the overview of a symbol; news alone is the app's news page.

## How to use

Name the symbol and optionally a horizon and number of paths. "How is it doing?" gives the whole overview; "quote", "history", "simulate" or "should I invest" give only that part. Open the simulation chart to ask questions; they are stored with the chart.

## Safety & limits

- No trading.
- Max 5000 paths and 1260 days.
- Always shows uncertainty.

## Examples

- "Run a Monte Carlo on AAPL for a year"
- "How is bitcoin doing?"
