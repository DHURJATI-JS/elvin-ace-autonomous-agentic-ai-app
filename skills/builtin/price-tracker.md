---json
{
  "schema_version": "1.0",
  "name": "price-tracker",
  "version": "1.1.0",
  "title": "Price tracker",
  "summary": "Tracks product prices from product pages - reading details with OCR when needed - keeps a price history chart and alerts you when a target price is reached.",
  "description": "The price tracker opens a product page in the built-in browser, reads the product details (title, price, availability) from the page and, when the price is only visible as an image, with OCR. It saves the product with a price history that is checked daily, draws a chart across products and notifies you when the price drops below your target. It never buys anything.",
  "category": "shopping",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "price",
      "track price",
      "deal",
      "discount",
      "price drop",
      "product",
      "cheaper",
      "price history"
    ],
    "patterns": [
      "\\btrack\\b.{0,30}\\bprice\\b",
      "\\bprice\\b.{0,20}\\bdrops?\\b"
    ],
    "intents": [
      "price"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "price",
        "about": "product prices, deals and price drops",
        "rank": 190,
        "patterns": ["\\b(?:prices?|track\\s+(?:the\\s+)?(?:price|product)|deals?|discount|cheapest|price\\s+drop)\\b"],
        "examples": ["track the price of this camera"],
        "tools": ["products.track", "products.check", "web.search"],
        "web": "join"
      }
    ],
    "steps": [
      {
        "intent": "price",
        "find": ["(?-i:(?P<url>https?://[^\\s<>\\\"')]+))"],
        "tool": "products.track",
        "args": {"url": "{{found.url}}"},
        "why": "track the product page",
        "rank": 170
      }
    ],
    "labels": {"products.track": "Tracking the product price…"},
    "phrases": {
      "target_price": "(?:below|under|less than|drops? to|target(?: price)?(?: of)?|at most|<=?)\\s*(?:[$€£₹]|rs\\.?|usd|eur|gbp|inr)?\\s*(?P<price>\\d[\\d.,]*)",
      "ask": "chart|price",
      "compare": "compare|comparison",
      "check": "check|update|refresh"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "url": {
        "type": "string",
        "description": "Product page URL",
        "minLength": 8,
        "maxLength": 2000
      },
      "target_price": {
        "type": "number",
        "description": "Alert me below this price",
        "minimum": 0
      }
    },
    "required": [
      "url"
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
    "browser.open",
    "browser.ocr",
    "products.track"
  ],
  "procedure": [
    {
      "id": "page",
      "title": "Open the product page",
      "tool": "browser.open",
      "args": {
        "url": "{{input.url}}"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "read",
      "title": "Read the product details with OCR",
      "tool": "browser.ocr",
      "args": {},
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "track",
      "title": "Track the product and its price history",
      "tool": "products.track",
      "args": {
        "url": "{{input.url}}",
        "target_price": "{{input.target_price}}"
      },
      "on_fail": "abort",
      "confirm": false
    }
  ],
  "handler": "builtin:price-tracker",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Never purchases or adds items to a cart.",
      "At most 100 tracked products.",
      "Prices are read automatically and can be wrong - the shop page is the reference."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 300,
    "max_steps": 3,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "browser",
      "ocr"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Track the price of https://shop.example.com/item/42 and tell me under 199",
      "expected": "Reads the product and starts tracking with a 199 alert",
      "inputs": {
        "url": "https://shop.example.com/item/42",
        "target_price": 199
      }
    }
  ],
  "disclaimer": "Prices are read automatically and may be wrong or out of date; always check the shop before buying. Nothing is purchased for you."
}
---
# Price tracker

## What it is

A price watcher with history charts, OCR reading and target-price alerts.

## When to use

Use it when you want to follow a product's price, compare prices over time or get notified about a drop.

## How to use

Paste the product URL and optionally a target price. The product appears on the insights page with its history chart; ask the chart questions like "what was the lowest price?".

## Safety & limits

- No purchases.
- Max 100 products.
- Daily checks plus a manual 'check now'.

## Examples

- "Track this product and tell me under 199"
