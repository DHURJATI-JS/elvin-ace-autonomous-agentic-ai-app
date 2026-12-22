---json
{
  "schema_version": "1.0",
  "name": "cost-estimator",
  "version": "1.1.0",
  "title": "Cost estimator",
  "summary": "Estimates the cost of a build from drawings: extracts the component list, finds web prices and gives a low/likely/high range with sources, asking when unsure.",
  "description": "The cost estimator reads an architectural or technical drawing (image or PDF), extracts the components and quantities into a bill of materials, looks up current prices on the web and returns a cost range - low, likely and high - with every price linked to its source. When a dimension, material or quantity is unclear it asks you instead of guessing, and it lists its assumptions so the estimate can be refined.",
  "category": "finance",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "estimate",
      "cost",
      "drawing",
      "blueprint",
      "floor plan",
      "bill of materials",
      "how much would it cost",
      "quote"
    ],
    "patterns": [
      "\\bhow\\s+much\\b.{0,40}\\b(?:cost|build|renovat\\w*)\\b"
    ],
    "intents": [
      "cost"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "cost",
        "about": "estimating what something costs to build, from a drawing",
        "rank": 320,
        "patterns": [
          "\\b(?:estimate|how\\s+much\\s+(?:would|will|does)\\s+it\\s+cost|bill\\s+of\\s+materials|blueprint|floor\\s*plan|drawings?)\\b"
        ],
        "examples": ["how much would it cost to build this?"],
        "tools": ["estimate.from_drawing", "web.search", "files.search"],
        "request_when": ["attachment"],
        "web": "join"
      }
    ],
    "steps": [
      {
        "intent": "cost",
        "when": ["attachments"],
        "tool": "estimate.from_drawing",
        "args": {"file_id": "{{attachments.0}}"},
        "why": "estimate the cost from the drawing",
        "rank": 250
      }
    ],
    "labels": {"estimate.from_drawing": "Reading the drawing and pricing the components…"},
    "phrases": {"receipts": "receipts?|expenses?|invoices? to (?:a )?(?:sheet|spreadsheet|excel)"}
  },
  "inputs": {
    "type": "object",
    "properties": {
      "file_id": {
        "type": "integer",
        "description": "The drawing file (image or PDF)",
        "minimum": 1
      },
      "notes": {
        "type": "string",
        "description": "Extra context: region, quality level, quantities",
        "minLength": 2,
        "maxLength": 1000
      }
    },
    "required": [
      "file_id"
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
    "estimate.from_drawing",
    "answer.compose"
  ],
  "procedure": [
    {
      "id": "estimate",
      "title": "Extract components and price them with sources",
      "tool": "estimate.from_drawing",
      "args": {
        "file_id": "{{input.file_id}}"
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "report",
      "title": "Present the low / likely / high range",
      "tool": "answer.compose",
      "args": {
        "instruction": "Present the component list and the low / likely / high cost range with the source of each price. List assumptions and ask about anything unclear. Context: {{input.notes|default:\"none\"}}",
        "data": "{{steps.estimate}}",
        "style": "table",
        "max_words": 400
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "handler": "builtin:cost-estimator",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Asks you when a dimension, material or quantity is unclear instead of guessing.",
      "Every price shows its source; results are ranges, not quotes.",
      "Never orders materials or contacts suppliers."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 900,
    "max_steps": 2,
    "max_calls_per_hour": 20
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
      "prompt": "How much would it cost to build this floor plan?",
      "expected": "Component list with a cost range",
      "inputs": {
        "file_id": 31,
        "notes": "mid-range finishes"
      }
    }
  ],
  "disclaimer": "Estimates are indicative only and not a professional quote; get quotes from qualified suppliers before committing."
}
---
# Cost estimator

## What it is

A drawing-to-budget estimator inspired by the cost-estimator-from-drawings project: drawing → components → web prices → range with sources.

## When to use

Use it when you have a drawing, floor plan or blueprint and want to know roughly what it would cost.

## How to use

Attach the drawing and add context (region, quality level). Answer its questions about unclear parts to narrow the range.

## Safety & limits

- Ranges with sources, never exact quotes.
- Asks when unsure.
- No orders.

## Examples

- "How much would it cost to build this floor plan?"
