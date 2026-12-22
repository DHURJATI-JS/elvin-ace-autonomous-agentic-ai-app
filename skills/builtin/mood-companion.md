---json
{
  "schema_version": "1.0",
  "name": "mood-companion",
  "version": "1.1.0",
  "title": "Mood companion",
  "summary": "Suggests mood-based music, videos and a 'what to do today' plan from 6-hour scope memories that expire or are invalidated when your mood improves.",
  "description": "The mood companion reads your current emotional state from scope memories. A negative state such as tense or stressed is valid for about six hours and is invalidated as soon as you say you feel better in any chat, so advice never relies on an outdated mood. From that state, your open to-dos, reminders, recent chats and preferences it builds a gentle plan for today; it can also play calming or uplifting music (library first, then YouTube, optionally on another device) and find suitable videos, or simply suggest what might help right now.",
  "category": "wellbeing",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "what should i do today",
      "cheer me up",
      "relax",
      "stressed",
      "tense",
      "mood",
      "calming music",
      "plan my day"
    ],
    "patterns": [
      "\\bwhat\\s+(?:should|can)\\s+i\\s+do\\s+today\\b"
    ],
    "intents": [
      "mood",
      "media_play",
      "video_search"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "media_play",
        "about": "playing music, videos, radio or podcasts",
        "rank": 40,
        "patterns": [
          "\\b(?:play|put\\s+on|listen\\s+to|queue\\s+up)\\b[^.?!\\n]{0,50}\\b(?:music|songs?|playlist|track|album|youtube|video|something|radio|lo-?fi|podcast)\\b"
        ],
        "examples": ["play some relaxing music"],
        "tools": ["media.play", "media.search_videos"],
        "request": "always"
      },
      {
        "intent": "video_search",
        "about": "finding videos to watch",
        "rank": 50,
        "patterns": ["\\b(?:find|search|show|recommend|suggest|watch)\\b[^.?!\\n]{0,40}\\b(?:videos?|youtube|clips?)\\b"],
        "examples": ["recommend some youtube clips about chess"],
        "tools": ["media.search_videos", "media.play"],
        "request": "always"
      },
      {
        "intent": "mood",
        "about": "what to do today and how to feel better",
        "rank": 220,
        "patterns": [
          "\\b(?:what\\s+(?:should|can|could)\\s+i\\s+do\\s+today|tell\\s+me\\s+what\\s+to\\s+do|cheer\\s+me\\s+up|plan\\s+my\\s+day|something\\s+to\\s+(?:relax|calm|lift))\\b"
        ],
        "examples": ["what should I do today?", "cheer me up"],
        "tools": ["mood.today", "media.play", "media.search_videos", "memory.search"],
        "request": "always",
        "web": "never"
      }
    ],
    "steps": [
      {
        "intent": "media_play",
        "tool": "media.play",
        "args": {"query": "{{request|cut:500}}"},
        "why": "play what the user asked for",
        "rank": 30
      },
      {
        "intent": "video_search",
        "tool": "media.search_videos",
        "args": {"query": "{{request|cut:500}}"},
        "why": "find matching videos",
        "rank": 40
      },
      {
        "intent": "mood",
        "tool": "mood.today",
        "args": {},
        "why": "plan the day from current mood, todos and reminders",
        "rank": 50
      }
    ],
    "labels": {
      "media.play": "Finding something to play…",
      "media.search_videos": "Searching videos…",
      "mood.today": "Planning your day from recent moods…"
    },
    "phrases": {
      "today": "\\b(?:what (?:should|could|can|do) i do today|plan (?:my|the|out my) day|tell me what to do|day plan|plan for today|what(?:'s| is) on (?:my plate|today)|how should i spend (?:my )?(?:day|today))\\b",
      "play": "\\b(?:play|put on|start|listen|queue)\\b",
      "videos": "\\b(?:videos?|watch|youtube|clips?)\\b",
      "better_mood": "\\b(?:mind[- ]altering|mood[- ]lifting|lift my mood|cheer me up|change my mood)\\b",
      "on_device": "\\bon (?:my|the) (?P<device>[\\w][\\w '-]{1,40}?)\\s*[.!?]*$",
      "no_device": "\\b(?:mind|own|mood|day|desk|side|way)\\b",
      "filler": "\\b(?:please|can you|could you|would you|play|put on|start|listen to|queue|find|search|show|me|some|something|a|an|the|music|songs?|tracks?|videos?|clips?|watch|on youtube|youtube|for|to|i'?m|i am|feeling|feel|so|very|really|that|is|are|kind of|kinda|mood|vibes?)\\b"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "request": {
        "type": "string",
        "description": "The request in your own words",
        "minLength": 2,
        "maxLength": 2000
      },
      "action": {
        "type": "string",
        "description": "today, play, videos or suggest",
        "enum": [
          "today",
          "play",
          "videos",
          "suggest"
        ]
      },
      "mood": {
        "type": "string",
        "description": "Mood to aim for, e.g. calm, uplifting, focused",
        "minLength": 2,
        "maxLength": 60
      },
      "query": {
        "type": "string",
        "description": "What to play or search for",
        "minLength": 1,
        "maxLength": 300
      },
      "kind": {
        "type": "string",
        "description": "music or video",
        "enum": [
          "music",
          "video"
        ]
      },
      "device": {
        "type": "string",
        "description": "Play it on this device (name or id)",
        "minLength": 1,
        "maxLength": 120
      }
    },
    "required": [
      "request"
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
    "mood.today",
    "media.play",
    "media.search_videos"
  ],
  "procedure": [
    {
      "id": "today",
      "title": "Plan the day from mood, to-dos and reminders",
      "tool": "mood.today",
      "args": {},
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "today"
      }
    },
    {
      "id": "play",
      "title": "Play music or a video for the mood",
      "tool": "media.play",
      "args": {
        "query": "{{input.query}}",
        "mood": "{{input.mood|default:\"calm\"}}",
        "kind": "{{input.kind}}",
        "device": "{{input.device}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "play"
      }
    },
    {
      "id": "videos",
      "title": "Find videos for the mood",
      "tool": "media.search_videos",
      "args": {
        "query": "{{input.query}}",
        "mood": "{{input.mood|default:\"uplifting\"}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "videos"
      }
    },
    {
      "id": "suggest",
      "title": "Suggest what could help right now",
      "tool": "mood.today",
      "args": {},
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "not_in",
        "value": [
          "today",
          "play",
          "videos"
        ]
      }
    }
  ],
  "handler": "builtin:mood-companion",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Uses only mood memories that are still valid (6-hour scope; a better mood invalidates older tense or sad states).",
      "Never diagnoses; in a crisis it points to professional help.",
      "Health and emotional details stay private on this machine."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 300,
    "max_steps": 4,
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
      "prompt": "Tell me what to do today",
      "expected": "A gentle plan based on mood, to-dos and reminders",
      "inputs": {
        "request": "tell me what to do today",
        "action": "today"
      }
    },
    {
      "prompt": "I'm stressed, play something calming on my laptop",
      "expected": "Plays calm music on the laptop",
      "inputs": {
        "request": "I'm stressed, play something calming",
        "action": "play",
        "mood": "calm",
        "kind": "music",
        "device": "laptop"
      }
    },
    {
      "prompt": "Show me some uplifting videos",
      "expected": "Finds uplifting videos",
      "inputs": {
        "request": "show me some uplifting videos",
        "action": "videos",
        "mood": "uplifting"
      }
    },
    {
      "prompt": "I feel flat today",
      "expected": "Suggestions for the current mood",
      "inputs": {
        "request": "I feel flat today",
        "action": "suggest"
      }
    }
  ],
  "disclaimer": "Not a medical or mental-health service. If you feel unsafe, contact local emergency services or a crisis line."
}
---
# Mood companion

## What it is

A wellbeing helper built on scope memories: moods are time-limited and invalidated when they improve.

## When to use

Use it when you ask what to do today, need cheering up, want calming or uplifting music or videos, or just want a suggestion for how you feel.

## How to use

Just ask (`request`). Optionally say the `action` (today, play, videos, suggest), the `mood` to aim for, a `query`, the `kind` (music or video) and a `device` to play on. The companion checks your still-valid mood, to-dos and reminders, then plans, plays or suggests. Tell it when you feel better - older negative moods are then invalidated.

## Safety & limits

- Only valid scope memories are used.
- No diagnoses.
- Crisis situations get a pointer to professional help.

## Examples

- "Tell me what to do today"
- "I'm stressed, play something calming on my laptop"
- "Show me uplifting videos"
- "I feel flat today" → suggestions
