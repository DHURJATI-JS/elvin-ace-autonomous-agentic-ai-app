---json
{
  "schema_version": "1.0",
  "version": "1.2.1",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "name": "quick-math",
  "title": "Quick math",
  "summary": "Exact answers to sums, percentages, roots, rounding, unit conversions, counting, and questions about whole numbers and weekdays. Worked out, never guessed.",
  "description": "Quick math works out what a language model only guesses: sums with brackets, percentages, powers and roots, rounding, conversions between units of length, weight, volume, area, time, speed, data, energy and temperature, how often a letter or word is in a text, whether a number is prime, even or divisible by another, its factors, and which weekday it is some days from another. The result comes at once, also while the AI model is busy or away.",
  "category": "education",
  "triggers": {
    "keywords": [
      "calculate",
      "percent of",
      "square root",
      "convert units"
    ],
    "patterns": [
      "\\b(?:calculate|work\\s+out)\\s+\\d",
      "\\d\\s*(?:%|percent)\\s+of\\s+\\d",
      "\\b(?:square|cube)\\s+root\\s+of\\s+\\d",
      "\\d\\s*(?:[*×÷]|x|times|plus|minus|divided\\s+by|multiplied\\s+by)\\s*\\d",
      "\\bround(?:ed)?\\s+\\d[\\d.,]*\\s+to\\b",
      "\\bhow\\s+many\\s+\\w{1,12}\\s+(?:are|is|in)\\s+\\d",
      "\\bcount\\s+the\\s+\\w{1,12}['’]?s?\\s+in\\b",
      "\\b(?:is|if)\\s+\\d[\\d,]*\\s+(?:is\\s+)?(?:an?\\s+)?(?:prime|composite|even|odd|divisible|multiple|perfect)\\b"
    ],
    "intents": []
  },
  "inputs": {
    "type": "object",
    "properties": {
      "expression": {
        "type": "string",
        "description": "The sum, e.g. 15% of 240 or (3 + 4) * 5",
        "minLength": 1,
        "maxLength": 300
      }
    },
    "required": [
      "expression"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "message": {
        "type": "string",
        "description": "The sum with its result"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "math.calculate",
    "math.convert",
    "math.count",
    "math.facts"
  ],
  "procedure": [
    {
      "id": "work",
      "title": "Work it out",
      "tool": "math.calculate",
      "args": {
        "expression": "{{input.expression}}"
      },
      "on_fail": "abort",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "network": "none",
    "boundaries": [
      "Only reads the numbers and the text in your message.",
      "Says so when something is not a plain sum, instead of guessing.",
      "Does not convert currencies: their rates change every day."
    ]
  },
  "limits": {
    "max_runtime_s": 10,
    "max_steps": 1,
    "max_calls_per_hour": 600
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
      "prompt": "What is 17 times 23?",
      "expected": "17 × 23 = 391",
      "inputs": {
        "expression": "17 times 23"
      }
    },
    {
      "prompt": "What is 15% of 240?",
      "expected": "15% of 240 = 36",
      "inputs": {
        "expression": "15% of 240"
      }
    }
  ],
  "disclaimer": "Results are exact up to the digits shown; check figures for tax, medicine or building plans with a second source."
}
---
# Quick math

## What it is

Sums, percentages, unit conversions, counting, and questions about whole numbers and weekdays, worked out exactly and
answered at once.

## When to use

For any plain calculation or conversion, and for counting letters or words. Not for word problems that need thinking first,
statistics of a file (Excel analyst) or share prices (Market analyst).

## How to use

Just ask: "17 times 23", "15% of 240", "240 + 19%", "square root of 144", "round 3.14159 to two decimals", "5 miles in km",
"how many r's are in strawberry", "is 97 a prime number", "factors of 84", "25% off $40", "if today is Wednesday, what day is it in 10
days". The answer is the sum with its result.

## Safety & limits

- Nothing leaves the PC and nothing is saved.
- When a sum cannot be read, it says so and does not guess.
- No currencies: their rates change every day.

## Examples

- "What is 17 times 23?" → 17 × 23 = 391
- "How many km are 5 miles?" → 5 mi ≈ 8.0467 km
- "Count the r's in 'strawberry'" → The letter “r” appears 3 times in “strawberry”.
- "Is 91 a prime number?" → No, 91 is not a prime number: 91 = 7 × 13.
