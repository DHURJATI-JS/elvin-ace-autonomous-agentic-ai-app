---json
{
  "schema_version": "1.0",
  "name": "character-voice",
  "version": "1.1.0",
  "title": "Character voice",
  "summary": "Role-play characters that speak in their own cloned voice (Whisper turbo + Chatterbox turbo), with Kokoro or the browser voice as fallback.",
  "description": "Character voice gives your custom characters a persona and a voice in the chat. It can put a character on the current chat (and take it off again), speak a line in the character's cloned voice - Whisper turbo transcribes the 5 to 20 second sample and Chatterbox turbo clones it on the voice server, with Kokoro TTS and then the browser voice as fallbacks - and list your characters. Creating a character or cloning a voice needs a recorded sample and explicit consent, which only the Characters page collects.",
  "category": "voice",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "voice",
      "character",
      "speak",
      "read aloud",
      "clone voice",
      "in the voice of",
      "role-play"
    ],
    "patterns": [
      "\\b(?:say|read)\\b.{0,30}\\bin\\s+(?:the\\s+)?voice\\s+of\\b",
      "\\b(?:talk|speak)\\s+as\\s+\\w+"
    ],
    "intents": [
      "voice",
      "character"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "voice",
        "about": "speaking text aloud and transcribing recordings",
        "rank": 270,
        "patterns": [
          "\\b(?:read\\s+(?:it|this)\\s+(?:aloud|out\\s+loud)|say\\s+it\\s+(?:aloud|out\\s+loud)|text\\s+to\\s+speech|transcribe|tts)\\b"
        ],
        "examples": ["read it aloud"],
        "tools": ["voice.speak", "voice.transcribe"]
      },
      {
        "intent": "character",
        "about": "characters and voices",
        "rank": 280,
        "patterns": ["\\b(?:characters?|persona|in\\s+the\\s+voice\\s+of|clon(?:e|ed)\\s+voice|role-?play)\\b"],
        "examples": ["speak as a pirate character"],
        "tools": ["voice.speak"],
        "request": "never"
      }
    ],
    "labels": {"voice.speak": "Speaking…", "voice.transcribe": "Transcribing audio with Whisper…"},
    "phrases": {
      "transcribe": "\\b(?:transcri(?:be|pt|ption)\\w*|speech to text|what (?:is|was|does|do) .{0,40}\\b(?:recording|memo|audio)\\b.{0,20}\\bsay\\w*)\\b",
      "list": "\\b(?:which|what|list|show)\\b.{0,30}\\bcharacters?\\b",
      "create": "\\b(?:create|make|new|add|build)\\b.{0,30}\\bcharacter\\b|\\bclone (?:my|a|his|her|their)? ?voice\\b",
      "stop": "\\b(?:stop (?:the )?role-?play(?:ing)?|be yourself|no (?:more )?character|drop the character|back to (?:normal|elvin))\\b",
      "speak": "\\b(?:say|speak|read (?:it|this|that)? ?(?:aloud|out loud)?|in (?:\\w+'s|his|her|their|the) (?:cloned )?voice|out loud|aloud)\\b",
      "use": "\\b(?:talk|speak|chat|act|reply|answer|respond) (?:to me )?(?:as|like)\\b|\\brole-?play (?:as )?\\b|\\b(?:use|switch to|be|become|pick) (?:the )?(?:character )?\\b"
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
        "description": "use, stop, speak, transcribe, list or create",
        "enum": [
          "use",
          "stop",
          "speak",
          "transcribe",
          "list",
          "create"
        ]
      },
      "character": {
        "type": "string",
        "description": "Character name or id",
        "minLength": 1,
        "maxLength": 120
      },
      "say": {
        "type": "string",
        "description": "Text to speak",
        "minLength": 1,
        "maxLength": 4000
      },
      "file_id": {
        "type": "integer",
        "description": "Audio file to transcribe: one attached to the chat or one the chat may read",
        "minimum": 1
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
    "characters.list",
    "characters.use",
    "voice.speak",
    "voice.transcribe"
  ],
  "procedure": [
    {
      "id": "list",
      "title": "List your characters",
      "tool": "characters.list",
      "args": {},
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "list"
      }
    },
    {
      "id": "use",
      "title": "Put the character on this chat",
      "tool": "characters.use",
      "args": {
        "character": "{{input.character}}",
        "chat_id": "{{context.chat_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "use"
      }
    },
    {
      "id": "stop",
      "title": "Take the character off this chat",
      "tool": "characters.use",
      "args": {
        "character": "none",
        "chat_id": "{{context.chat_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "stop"
      }
    },
    {
      "id": "speak",
      "title": "Speak the line in the character's voice",
      "tool": "voice.speak",
      "args": {
        "text": "{{input.say}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "speak"
      }
    },
    {
      "id": "transcribe",
      "title": "Transcribe the audio with Whisper",
      "tool": "voice.transcribe",
      "args": {
        "file_id": "{{input.file_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "transcribe"
      }
    }
  ],
  "handler": "builtin:character-voice",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Only clones voices from samples recorded with the speaker's consent on the Characters page - never from chat.",
      "Never imitates a real person to deceive or impersonate.",
      "Voice samples and audio stay on this machine."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 300,
    "max_steps": 5,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "voice"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Which characters do I have?",
      "expected": "Lists your characters",
      "inputs": {
        "request": "which characters do I have",
        "action": "list"
      }
    },
    {
      "prompt": "Talk as Captain Nova",
      "expected": "Puts Captain Nova on this chat",
      "inputs": {
        "request": "talk as Captain Nova",
        "action": "use",
        "character": "Captain Nova"
      }
    },
    {
      "prompt": "Say 'welcome aboard' in Nova's voice",
      "expected": "Speaks the line in the cloned voice",
      "inputs": {
        "request": "say welcome aboard in Nova's voice",
        "action": "speak",
        "character": "Nova",
        "say": "Welcome aboard, crew!"
      }
    },
    {
      "prompt": "Transcribe my voice memo",
      "expected": "Returns the transcript",
      "inputs": {
        "request": "transcribe my voice memo",
        "action": "transcribe",
        "file_id": 21
      }
    }
  ],
  "disclaimer": "Cloned voices are synthetic; never use them to impersonate or deceive people."
}
---
# Character voice

## What it is

Role-play characters with their own persona and cloned voice (Whisper turbo + Chatterbox turbo), plus transcription of audio files.

## When to use

Use it to talk with a character, have a line read in a character's voice, list your characters, stop role-play, or transcribe an audio file.

## How to use

Say what you want (`request`); optionally the `action` (use, stop, speak, transcribe, list, create), the `character` (name or id), the line to `say`, or the audio file to transcribe (`file_id`; an attached recording is found by itself). Create characters and record voice samples on the Characters page; from chat the skill explains how instead of cloning.

## Safety & limits

- Consent-based samples only, recorded on the Characters page.
- No impersonation.
- Falls back to Kokoro or the browser voice.

## Examples

- "Which characters do I have?"
- "Talk as Captain Nova"
- "Say 'welcome aboard' in Nova's voice"
- "Transcribe my voice memo"
