---json
{
  "schema_version": "1.0",
  "name": "memory-keeper",
  "version": "1.2.1",
  "title": "Memory keeper",
  "summary": "Remembers what matters to you - preferences, people, goals, routines - and recalls it across chats with semantic search.",
  "description": "The memory keeper stores facts about you that you want the assistant to keep (likes, dislikes, preferences, relationships, goals, routines, health notes, life events) and finds them again with semantic search across all chats. Memories are encrypted at rest, organised by category on the Memory page and never shared.",
  "category": "memory",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "remember",
      "do you remember",
      "what do you know about me",
      "my preferences",
      "recall",
      "memory",
      "forget that",
      "forget about"
    ],
    "patterns": [
      "\\bforget\\s+(?:that|what|everything|about|my)\\b",
      "\\bremember\\s+(?:that|this)\\b"
    ],
    "intents": [
      "memory"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "task": {
        "type": "string",
        "description": "remember, recall or forget",
        "enum": [
          "remember",
          "recall",
          "forget"
        ]
      },
      "content": {
        "type": "string",
        "description": "What to remember",
        "minLength": 3,
        "maxLength": 2000
      },
      "kind": {
        "type": "string",
        "description": "Memory category",
        "enum": [
          "like",
          "dislike",
          "emotion",
          "health",
          "goal",
          "relationship",
          "routine",
          "preference",
          "fact",
          "event"
        ]
      },
      "query": {
        "type": "string",
        "description": "What to look for, or what to forget ('all' = everything about the user)",
        "minLength": 2,
        "maxLength": 500
      }
    },
    "required": [
      "task"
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
    "memory.remember",
    "memory.search",
    "memory.forget"
  ],
  "procedure": [
    {
      "id": "save",
      "title": "Save the memory",
      "tool": "memory.remember",
      "args": {
        "kind": "{{input.kind|default:\"fact\"}}",
        "content": "{{input.content}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "remember"
      }
    },
    {
      "id": "find",
      "title": "Search memories",
      "tool": "memory.search",
      "args": {
        "query": "{{input.query}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "recall"
      }
    },
    {
      "id": "forget",
      "title": "Forget something (asks for approval)",
      "tool": "memory.forget",
      "args": {
        "which": "{{input.query}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "forget"
      }
    }
  ],
  "safety": {
    "risk": "medium",
    "confirm_actions": [
      "memory.forget"
    ],
    "requires_password": false,
    "boundaries": [
      "Memories are encrypted at rest and stay on this machine.",
      "Forgetting always asks first and shows exactly which memories would go; it cannot be undone.",
      "You can also review, edit or delete any memory on the Memory page.",
      "Moods are scope memories that expire after about 6 hours."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 60,
    "max_steps": 3,
    "max_calls_per_hour": 200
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
      "prompt": "Remember that I'm vegetarian",
      "expected": "Saves a preference memory",
      "inputs": {
        "task": "remember",
        "kind": "preference",
        "content": "I'm vegetarian"
      }
    },
    {
      "prompt": "What do you remember about my sister?",
      "expected": "Recalls relationship memories",
      "inputs": {
        "task": "recall",
        "query": "my sister"
      }
    },
    {
      "prompt": "Forget that I like green tea",
      "expected": "Shows the memories that would go and deletes them after approval",
      "inputs": {
        "task": "forget",
        "query": "I like green tea"
      }
    }
  ],
  "disclaimer": "Memories are stored encrypted on this machine; review or delete them anytime on the Memory page."
}
---
# Memory keeper

## What it is

Long-term personal memory with categories and semantic search across chats.

## When to use

Use it to tell the assistant something to keep, or to ask what it knows or remembers about a topic.

## How to use

Say "remember that …" or ask "what do you remember about …". Say "forget that …", "forget everything about …" or "delete everything you know about me" to delete memories: a dialog lists exactly which ones would go, and you untick what should stay. The Memory page shows everything by category (likes, health, goals, people, routines, moods, lessons).

## Safety & limits

- Encrypted at rest.
- Forgetting asks first, lists every memory that would go, and cannot be undone; more than 10 at once need your password.
- The chats in which you said something stay until you delete them.
- Mood memories expire (6-hour scope).

## Examples

- "Remember that I'm vegetarian"
- "What do you remember about my sister?"
- "Forget that I like green tea" → shows what would go, deletes it after approval
