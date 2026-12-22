---json
{
  "schema_version": "1.0",
  "name": "auto-apple-current-price-stock",
  "version": "1.0.0",
  "title": "Document Automation",
  "summary": "Automates document creation and population using templates and data sources. Reduces manual effort, improves accuracy, and accelerates document workflows.",
  "description": "This skill leverages document templates and structured data to automatically generate documents like contracts, reports, or letters. It populates the templates with the provided data, ensuring consistency and minimizing errors. Simply provide the template and the necessary data fields, and the skill will create the completed document.",
  "category": "finance",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace skill builder (AI)",
  "triggers": {
    "keywords": [
      "document",
      "template",
      "automation",
      "generate"
    ],
    "patterns": [],
    "intents": [
      "market"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "quote_symbol": {
        "type": "string",
        "description": "'symbol' for market.quote",
        "minLength": 1,
        "maxLength": 4000
      }
    },
    "required": [
      "quote_symbol"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "summary": {
        "type": "string",
        "description": "What was done"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "market.quote"
  ],
  "procedure": [
    {
      "id": "s1",
      "title": "To get the latest price and change for Apple stock.",
      "tool": "market.quote",
      "args": {
        "symbol": "{{input.quote_symbol}}"
      },
      "on_fail": "abort",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "The skill cannot modify existing documents; it only generates new ones from templates.",
      "Complex formatting or logic within the template may not be fully supported.",
      "Large document sizes or complex data sources may impact performance.",
      "Ensure the template is properly structured with clear placeholders for data insertion.",
      "Only runs the listed steps with the values you give it.",
      "Every risky step (sending, deleting, posting, pushing, power actions) asks for your approval first."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 1,
    "max_calls_per_hour": 30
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
      "prompt": "What's the current price of Apple stock?",
      "expected": "Runs market.quote and reports what happened",
      "inputs": {
        "quote_symbol": "AAPL"
      }
    }
  ],
  "disclaimer": "The accuracy of the generated document depends on the quality of the template and the provided data."
}
---
# Document Automation

## What it is

This skill leverages document templates and structured data to automatically generate documents like contracts, reports, or letters. It populates the templates with the provided data, ensuring consistency and minimizing errors. Simply provide the template and the necessary data fields, and the skill will create the completed document.

## When to use

When you need to create multiple similar documents, or when document creation is repetitive and prone to errors.

## How to use

Provide a document template (e.g., .docx, .pdf) and a data source (e.g., CSV, JSON, database connection) containing the values to populate the template. Specify the mapping between data fields and template placeholders.

Inputs:
- `quote_symbol` (string, required): 'symbol' for market.quote

Steps:
1. **To get the latest price and change for Apple stock.** - `market.quote`

## Safety & limits

- The skill cannot modify existing documents; it only generates new ones from templates.
- Complex formatting or logic within the template may not be fully supported.
- Large document sizes or complex data sources may impact performance.
- Ensure the template is properly structured with clear placeholders for data insertion.
- Only runs the listed steps with the values you give it.
- Every risky step (sending, deleting, posting, pushing, power actions) asks for your approval first.
- Runs at most 1 step(s), 600 s, 30 times per hour.

## Examples

- “What's the current price of Apple stock?” → Runs market.quote and reports what happened
