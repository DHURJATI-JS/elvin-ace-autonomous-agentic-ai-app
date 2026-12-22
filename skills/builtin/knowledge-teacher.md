---json
{
  "schema_version": "1.0",
  "name": "knowledge-teacher",
  "version": "1.1.0",
  "title": "Knowledge teacher",
  "summary": "Teaches Elvin Ace new scam, manipulation and other techniques from you or trusted sources; what you teach becomes active after you confirm it.",
  "description": "The knowledge teacher grows the shared knowledge base that every guard uses. When you describe a new scam, a manipulation tactic or any recurring pattern, it checks whether the technique is already known, then stores it with its warning phrases and provenance. Techniques you teach become active after you confirm them in a dialog; techniques the AI infers stay pending until you review them on the Knowledge page; advice from trusted organisations is activated automatically.",
  "category": "knowledge",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "new scam",
      "teach you",
      "learn this",
      "manipulation technique",
      "remember this trick",
      "scam technique"
    ],
    "patterns": [
      "\\b(?:new|another)\\s+(?:scam|trick|manipulation)\\b"
    ],
    "intents": [
      "knowledge",
      "scam"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "knowledge",
        "about": "teaching the app a new scam or manipulation trick",
        "rank": 330,
        "patterns": [
          "\\b(?:new\\s+(?:scam|trick|technique|manipulation)|learn\\s+(?:this|that)\\s+(?:scam|trick|technique)|teach\\s+you|remember\\s+this\\s+(?:scam|trick|technique))\\b"
        ],
        "examples": ["I want to teach you a new trick"],
        "tools": ["knowledge.learn", "knowledge.search", "knowledge.match"],
        "request": "always",
        "web": "join",
        "knowledge": "plans"
      }
    ],
    "steps": [
      {
        "intent": "knowledge",
        "tool": "knowledge.search",
        "args": {"query": "{{request|cut:500}}"},
        "why": "check what is already known",
        "rank": 290
      }
    ],
    "labels": {
      "knowledge.search": "Checking the knowledge base…",
      "knowledge.learn": "Learning a new {domain} technique…",
      "knowledge.match": "Matching against known scam and manipulation techniques…"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "domain": {
        "type": "string",
        "description": "Area, e.g. scam, manipulation, phishing, spam",
        "pattern": "^[a-z][a-z0-9-]{1,31}$"
      },
      "title": {
        "type": "string",
        "description": "Short name of the technique",
        "minLength": 3,
        "maxLength": 200
      },
      "description": {
        "type": "string",
        "description": "How it works and how to recognise it",
        "minLength": 10,
        "maxLength": 4000
      },
      "phrases": {
        "type": "array",
        "description": "Typical phrases",
        "items": {
          "type": "string"
        },
        "maxItems": 50
      },
      "source_ref": {
        "type": "string",
        "description": "Where you learned it (optional link)",
        "minLength": 3,
        "maxLength": 500
      }
    },
    "required": [
      "domain",
      "title",
      "description"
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
    "knowledge.search",
    "knowledge.learn"
  ],
  "procedure": [
    {
      "id": "known",
      "title": "Check whether it is already known",
      "tool": "knowledge.search",
      "args": {
        "query": "{{input.title}}",
        "domain": "{{input.domain}}"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "learn",
      "title": "Store it (active after your confirmation)",
      "tool": "knowledge.learn",
      "args": {
        "domain": "{{input.domain}}",
        "title": "{{input.title}}",
        "description": "{{input.description}}",
        "indicators": {
          "phrases": "{{input.phrases|default:[]}}"
        },
        "source_kind": "user",
        "source_ref": "{{input.source_ref}}"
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
      "Techniques you teach become active only after you confirm them in the dialog.",
      "AI-inferred techniques stay pending until you review them on the Knowledge page.",
      "Only trusted organisations' advice (for example FTC, NCSC, Action Fraud) is activated automatically."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 120,
    "max_steps": 2,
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
      "prompt": "New scam: people call pretending to be from my energy company asking for a refund code",
      "expected": "Checks existing techniques, then stores the new one pending your confirmation",
      "inputs": {
        "domain": "scam",
        "title": "Fake energy refund call",
        "description": "Callers pretend to be the energy company and ask for a refund verification code.",
        "phrases": [
          "energy refund",
          "verification code"
        ]
      }
    }
  ],
  "disclaimer": "Detection rules are heuristics; they can flag innocent messages or miss new tricks."
}
---
# Knowledge teacher

## What it is

The way you teach the app new techniques (scams, manipulation, phishing, spam, site flows) with provenance and trust.

## When to use

Use it when you notice a new scam or manipulation trick, or want the guards to watch for a specific pattern.

## How to use

Describe the technique and typical phrases. Confirm it in the dialog to activate it. Review AI-suggested techniques on the Knowledge page.

## Safety & limits

- Confirmation before activation.
- Pending review for AI-inferred items.
- Max 5000 knowledge items.

## Examples

- "New scam: fake energy refund calls asking for a code"
