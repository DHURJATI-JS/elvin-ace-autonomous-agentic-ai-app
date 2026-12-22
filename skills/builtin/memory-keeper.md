---json
{
  "schema_version": "1.0",
  "name": "memory-keeper",
  "version": "1.2.1",
  "title": "Memory keeper",
  "summary": "Remembers what matters to you - preferences, people, goals, routines - and recalls it across chats with semantic search.",
  "description": "The memory keeper stores facts about you that you want the assistant to keep (likes, dislikes, preferences, relationships, goals, routines, health notes, life events) and finds them again with semantic search across all chats. Memories are encrypted at rest, organised by category on the Memory page and never shared.",
  "category": "memory",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "intents": [
      {
        "intent": "forget",
        "about": "deleting something from the memory",
        "rank": 895,
        "patterns": [
          "^\\W*<<polite>>forget\\s+(?!(?:about\\s+)?(?:it|this|that|them|to)\\W*$)(?:that|what|everything|anything|all|about|my|the|which|where|who|how|when|i|i['’]?m)\\b",
          "\\b<<del>>\\b[^.?!\\n]{0,100}\\bmemor(?:y|ies)\\b(?!\\s+(?:card|stick|usage|leak|dump|foam))",
          "\\b<<del>>\\b[^.?!\\n]{0,60}\\b(?:what|everything|all|things?|anything)\\s+(?:that\\s+)?you\\s+(?:know|remember|(?:have\\s+)?(?:stored|saved|learned|noted))\\b"
        ],
        "unless": [
          "\\b(?:don['’]?t|do\\s+not|never|won['’]?t|can['’]?t|didn['’]?t)\\s+(?:you\\s+)?(?:ever\\s+)?forget\\b",
          "^\\W*<<question>>\\b",
          "\\b(?:ram|disk|flash|virtual|browser|gpu|video|graphics)\\s+memory\\b"
        ],
        "examples": ["forget that I like green tea", "delete everything you know about my old job"],
        "tools": ["memory.forget", "memory.search"],
        "request": "always",
        "never_adds": true,
        "instead_of": ["memory"],
        "direct": {"with": [], "unless": ["\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b", "[.!?;]\\s+\\w+\\s+\\w"], "alone": true}
      },
      {
        "intent": "memory",
        "about": "remembering something the user says",
        "rank": 900,
        "patterns": [
          "\\b(?:remember\\s+(?:that|this)|save\\s+(?:this|that)\\s+(?:to|in)\\s+(?:your\\s+|my\\s+)?memory|don'?t\\s+forget\\s+that|note\\s+that\\s+i)\\b"
        ],
        "unless": ["^\\s*(?:do|did|does|what|which|who|when|where|how|why)\\b"],
        "examples": ["please remember this: I like short summaries"],
        "tools": ["memory.remember", "memory.search"],
        "request": "always",
        "explicit": true,
        "must_run": "always"
      }
    ],
    "words": {
      "del": ["delete", "remove", "erase", "clear(?:\\s+(?:out|up))?", "wipe(?:\\s+out)?", "trash", "discard", "purge", "empty", "get\\s+rid\\s+of", "throw\\s+(?:away|out)"],
      "polite": ["(?:(?:hey|hi|ok(?:ay)?|yes)\\s*,?\\s+(?:elvin|ace)[\\s,!.]+)?(?:(?:ok(?:ay)?|yes|no)\\s*,\\s*)?(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+)?(?:please\\s+)?(?:(?:just|also|now|then)\\s+)?"],
      "question": ["how", "where", "why", "what", "when", "who", "which", "did", "does", "do", "is", "are", "was", "were", "have", "has", "should", "(?:can|could|may|shall)\\s+(?:i|we|one|elvin)"]
    },
    "answers": ["memory.forget"],
    "steps": [
      {
        "intent": "forget",
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": [
          "^\\W*<<polite>>forget\\s+(?:(?:that|about|the\\s+fact\\s+that)\\s+)?(?:(?:everything|anything|all|what)\\s+(?:that\\s+)?(?:i\\s+(?:said|told\\s+you|mentioned)\\s+|you\\s+(?:know|remember|have(?:\\s+(?:saved|stored))?)\\s+)?(?:about|on|regarding)\\s+)?(?P<which>[^\\n]{1,300}?)\\W*$"
        ],
        "tool": "memory.forget",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be forgotten",
        "rank": 85
      },
      {
        "intent": "forget",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?:(?:everything|anything|all|what)\\s+(?:that\\s+)?(?:i\\s+(?:said|told\\s+you|mentioned)\\s+|you\\s+(?:know|remember|have(?:\\s+(?:saved|stored))?)\\s+)?(?:about|on|regarding)\\s+|(?:(?:the|all|my|your|any)\\s+){0,3}memor(?:y|ies)\\s+(?:that|about|of|on)\\s+)?(?P<which>[^\\n]{1,300}?)\\W*$"
        ],
        "tool": "memory.forget",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be forgotten",
        "rank": 86
      },
      {
        "intent": "memory",
        "unless": ["\\b(?:delete|remove|erase|clear|wipe|get\\s+rid\\s+of|purge)\\b"],
        "find": ["\\b(?:remember|don'?t\\s+forget)\\s+(?:that|this)\\s*[:,-]?\\s*(?P<fact>[^\\n]{3,2000}?)\\s*[.!]?\\s*$"],
        "tool": "memory.remember",
        "args": {"kind": "{{request|memory_kind}}", "content": "{{found.fact|sentence|cut:2000}}"},
        "why": "the user asked me to remember this",
        "rank": 90
      },
      {
        "intent": "memory",
        "unless": ["\\b(?:delete|remove|erase|clear|wipe|get\\s+rid\\s+of|purge)\\b"],
        "unless_planned": ["memory.remember"],
        "strip": [
          "^(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+(?:please\\s+)?)?(?:remember|don'?t\\s+forget|save\\s+(?:this|that)\\s+(?:to|in)\\s+(?:your\\s+|my\\s+)?memory)(?:\\s+(?:that|this))?\\s*[:,-]?\\s*",
          "^[\\s:-]+", "[\\s:-]+$"
        ],
        "tool": "memory.remember",
        "args": {"kind": "{{request|memory_kind}}", "content": "{{rest|sentence|cut:2000}}"},
        "why": "the user asked me to remember this",
        "rank": 91
      }
    ],
    "labels": {"memory.forget": "Looking for what should be forgotten…", "memory.search": "Recalling memories about “{query}”…", "memory.remember": "Remembering “{content}”…"}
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
