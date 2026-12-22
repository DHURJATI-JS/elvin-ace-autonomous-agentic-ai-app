---json
{
  "schema_version": "1.0",
  "name": "market-analyst",
  "version": "1.1.3",
  "title": "Market analyst",
  "summary": "Looks at a stock or crypto symbol: quote, price history, Monte Carlo simulation, cautious suggestions, and the latest market headlines and scam alerts.",
  "description": "For a stock or crypto symbol the market analyst fetches the quote and the price history, runs a Monte Carlo simulation of possible future paths (shown as a chart with percentile bands), makes cautious suggestions and adds the latest market headlines and scam alerts the app has stored. Ask for only the quote, the history, a simulation or suggestions, and it does only that. It then summarises the risks and possible scenarios with clear wording: it can make suggestions, but it always explains the uncertainty and never promises returns.",
  "category": "finance",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "intents": [
      {
        "intent": "market",
        "about": "shares, crypto and savings: quotes, history and projections",
        "rank": 200,
        "patterns": [
          "\\b(?:stocks?|stock\\s+market|ticker|shares|share\\s+price|trading\\s+at|crypto|bitcoin|ethereum|invest\\w*|portfolio|monte\\s+carlo|nasdaq|s&p)\\b",
          "\\b(?:save|saving|put\\s+away|set\\s+aside|pay\\s+in)\\b[^.?!\\n]{0,60}\\b(?:a|per|each|every)\\s+month\\b[^.?!\\n]{0,80}\\b\\d{1,2}\\s*(?:years?|yrs?)\\b"
        ],
        "examples": ["what is Apple stock trading at?"],
        "tools": [
          "market.quote", "market.history", "market.montecarlo", "market.project_savings", "market.advice",
          "news.latest"
        ],
        "request_when": ["fresh"],
        "request_if": [
          "\\b(?:quote|trading\\s+at|share\\s+price|stock\\s+price|how\\s+much\\s+is|worth\\s+now|price\\s+of|priced\\s+at|market\\s+cap)\\b",
          "\\b(?:a|per|each|every)\\s+month\\b[^.?!\\n]{0,60}\\b\\d+\\s*(?:years?|yrs?)\\b",
          "\\bmonthly\\b[^.?!\\n]{0,60}\\b\\d+\\s*(?:years?|yrs?)\\b", "\\bend\\s+up\\s+with\\b",
          "\\bcompound(?:ed|ing)?\\b", "\\bretire\\s+with\\b"
        ],
        "instead_of": ["price"],
        "web": "own",
        "direct": {
          "with": [],
          "unless": [
            "^(?![^\\n]{0,160}\\bmonth\\b[^\\n]{0,160}\\d\\s*(?:%|percent))[^\\n]*\\b(?:monte\\s+carlo|simulat\\w*|histor\\w*|chart|project\\w*|invest\\w*|compare|vs|versus|advice|should|buy|sell|month|years?)\\b",
            "\\b(?:and|then|also)\\b"
          ]
        }
      },
      {
        "intent": "news",
        "about": "the latest headlines",
        "rank": 210,
        "patterns": ["\\b(?:news|headlines)\\b"],
        "examples": ["what's in the news today?"],
        "tools": ["news.latest", "news.update", "web.search"],
        "request_when": ["fresh"],
        "request_if": ["^\\W*(?:please\\s+)?(?:(?:give|show|tell|read|get)\\s+me\\s+|what(?:['’]?s|\\s+is|\\s+are)\\s+|any\\s+|is\\s+there\\s+(?:any\\s+)?)?(?:in\\s+)?(?:the\\s+|some\\s+|my\\s+)?(?:(?:latest|newest|today['’]?s|local|top|current|recent|world)\\s+){0,3}(?:news|headlines)\\b(?:\\s+(?:today|now|right\\s+now|this\\s+(?:morning|afternoon|evening|week)|please|for\\s+(?:today|me)|near\\s+(?:me|here)|nearby|around\\s+(?:me|here)|here|(?:in|from)\\s+(?:my|the)\\s+\\w{2,20})){0,2}\\W*$", "^\\W*(?:please\\s+)?(?:(?:give|show|tell|read|get)\\s+me\\s+|any\\s+|is\\s+there\\s+(?:any\\s+)?)?(?:the\\s+|some\\s+)?(?:(?:latest|newest|today['’]?s|local|top|current|recent|world)\\s+){0,3}(?:news|headlines)\\s+(?:about|on|regarding)\\s+(?!(?:my|our|your|his|her|their)\\b)\\w"],
        "web": "own",
        "direct": {"with": ["web"], "unless": ["\\b(?:about|on|regarding|concerning|of|from|and|then|search|google|compare|why|how|summar\\w*|explain|read)\\b"]}
      }
    ],
    "steps": [
      {
        "intent": "market",
        "find": [
          "(?P<monthly>\\d[\\d,.]*)\\s*(?:[$€£₹]|dollars?|euros?|pounds?|rupees?|usd|eur|gbp|inr)?\\s*(?:a|per|each|every)\\s+month\\b",
          "(?P<years>\\d{1,2})\\s*(?:years?|yrs?)\\b",
          "(?P<rate>\\d{1,2}(?:\\.\\d{1,2})?)\\s*(?:%|percent|per\\s+cent)"
        ],
        "tool": "market.project_savings",
        "args": {"monthly": "{{found.monthly|number}}", "years": "{{found.years|number}}", "annual_return": "{{found.rate|number}}"},
        "why": "project the savings",
        "rank": 119
      },
      {
        "intent": "market",
        "unless_planned": ["market.project_savings"],
        "find": ["(?-i:\\$(?P<symbol>[A-Z]{1,5})\\b|\\b(?P<symbol>[A-Z]{2,5})\\b(?=\\s+(?:stock|shares|price|quote|ticker)))"],
        "tool": "market.quote",
        "args": {"symbol": "{{found.symbol|upper}}"},
        "why": "fetch the quote",
        "rank": 120
      },
      {
        "intent": "market",
        "unless_planned": ["market.quote"],
        "find": [
          "\\b(?P<symbol><<companies>>)\\b",
          "\\b(?:trading\\s+at|price|priced|quote|worth|how\\s+much|market\\s+cap)\\b"
        ],
        "unless": ["\\b(?:monte\\s+carlo|simulat\\w*|histor\\w*|chart|project\\w*|invest\\w*|compare|vs|versus|news|month|years?)\\b"],
        "tool": "market.quote",
        "args": {"symbol": "{{found.symbol|lower}}"},
        "why": "fetch the quote",
        "rank": 121
      },
      {
        "intent": "market",
        "unless_planned": ["market.quote"],
        "find": [
          "\\b(?:local|near\\s+me|nearby|around\\s+(?:me|here)|in\\s+my\\s+(?:area|city|town|country|region)|my\\s+(?:area|city|town|country))\\b"
        ],
        "tool": "market.quote",
        "args": {"symbol": "local"},
        "why": "fetch the local market",
        "rank": 130
      },
      {
        "intent": "news",
        "with": ["market"],
        "maybe": [
          "\\b(?P<place>local|near\\s+me|nearby|around\\s+(?:me|here)|in\\s+my\\s+(?:area|city|town|country|region)|my\\s+(?:area|city|town|country))\\b"
        ],
        "tool": "news.latest",
        "args": {"category": "market", "region": "{{found.place|const:\"local\"}}"},
        "why": "latest headlines",
        "rank": 140
      },
      {
        "intent": "news",
        "with": ["scam"],
        "unless_planned": ["news.latest"],
        "maybe": [
          "\\b(?P<place>local|near\\s+me|nearby|around\\s+(?:me|here)|in\\s+my\\s+(?:area|city|town|country|region)|my\\s+(?:area|city|town|country))\\b"
        ],
        "tool": "news.latest",
        "args": {"category": "scam", "region": "{{found.place|const:\"local\"}}"},
        "why": "latest headlines",
        "rank": 141
      },
      {
        "intent": "news",
        "unless_planned": ["news.latest"],
        "maybe": [
          "\\b(?P<place>local|near\\s+me|nearby|around\\s+(?:me|here)|in\\s+my\\s+(?:area|city|town|country|region)|my\\s+(?:area|city|town|country))\\b"
        ],
        "tool": "news.latest",
        "args": {"category": "news", "region": "{{found.place|const:\"local\"}}"},
        "why": "latest headlines",
        "rank": 142
      }
    ],
    "labels": {
      "market.quote": "Fetching the quote for {symbol}…",
      "market.history": "Fetching the price history of {symbol}…",
      "market.montecarlo": "Running a Monte Carlo simulation for {symbol}…",
      "market.project_savings": "Projecting {monthly} a month for {years} years…",
      "news.latest": "Fetching the latest {category} news…"
    },
    "phrases": {
      "montecarlo": "monte ?carlo|simulat|var\\b|value at risk|probabilit",
      "advice": "advi[cs]e|suggest|should i (?:buy|sell|invest)|invest(?:ment)? idea|portfolio",
      "history": "history|chart|trend|performance|over the (?:last|past)",
      "quote": "\\b(?:price|quote|trading at|worth)\\b"
    },
    "names": {
      "symbols": {
        "bitcoin": "btc",
        "ethereum": "eth",
        "solana": "sol",
        "dogecoin": "doge",
        "s&p 500": "^spx",
        "s&p500": "^spx",
        "sp500": "^spx",
        "dow jones": "^dji",
        "nasdaq": "^ndq",
        "apple": "aapl.us",
        "microsoft": "msft.us",
        "nvidia": "nvda.us",
        "tesla": "tsla.us",
        "amazon": "amzn.us",
        "google": "googl.us",
        "alphabet": "googl.us",
        "meta": "meta.us",
        "netflix": "nflx.us",
        "amd": "amd.us",
        "intel": "intc.us",
        "oracle": "orcl.us",
        "disney": "dis.us",
        "coca-cola": "ko.us",
        "coca cola": "ko.us",
        "nike": "nke.us",
        "boeing": "ba.us",
        "uber": "uber.us",
        "airbnb": "abnb.us",
        "paypal": "pypl.us",
        "starbucks": "sbux.us",
        "walmart": "wmt.us",
        "visa": "v.us",
        "mastercard": "ma.us",
        "spotify": "spot.us",
        "adobe": "adbe.us",
        "salesforce": "crm.us",
        "qualcomm": "qcom.us",
        "infosys": "infy.us"
      }
    },
    "words": {
      "companies": ["bitcoin", "ethereum", "solana", "dogecoin", "s&p ?500", "dow jones", "nasdaq", "apple", "microsoft", "nvidia", "tesla", "amazon",
        "google", "alphabet", "meta", "netflix", "amd", "intel", "oracle", "disney", "coca[- ]cola", "nike", "boeing", "uber",
        "airbnb", "paypal", "starbucks", "walmart", "visa", "mastercard", "spotify", "adobe", "salesforce", "qualcomm", "infosys"],
      "no_symbols": [
        "A", "AI", "AN", "AND", "API", "BUY", "CEO", "DAY", "DAYS", "ETF", "EU", "EUR", "FOR", "GBM", "GBP", "HOLD",
        "HOW", "I", "IN", "IPO", "IS", "IT", "MC", "ME", "MY", "NOW", "OF", "OK", "ON", "OR", "PE", "RISK", "RUN",
        "SELL", "SHOW", "THE", "TO", "UK", "US", "USD", "VAR", "VS", "WHAT", "YEAR", "YTD"
      ]
    }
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
  "handler": "builtin:market-analyst",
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
