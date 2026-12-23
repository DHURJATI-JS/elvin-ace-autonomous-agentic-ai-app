---json
{
  "schema_version": "1.0",
  "name": "media-generator",
  "version": "1.2.1",
  "title": "Media generator",
  "summary": "Decides whether you want an image, music or both, then generates them with FLUX and ACE-Step (one GPU hand-over) and shows the results in the chat.",
  "description": "The media generator understands what kind of media a request needs. Words like picture, logo, poster or illustration mean an image (FLUX); song, beat, melody or soundtrack mean music (ACE-Step 1.5); requests such as 'a calm lofi track with cover art' need both - the music first, then its cover, in one GPU hand-over. Clear cases are decided by rules and ambiguous ones by the AI, while explicit choices (mode, count, aspect, duration, instrumental, lyrics, title, purpose) always win. Results are saved to the media library and shown as playable audio and images. Playing existing music belongs to the mood companion.",
  "category": "media",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "image",
      "picture",
      "music",
      "song",
      "album cover",
      "artwork",
      "beat",
      "illustration",
      "logo"
    ],
    "patterns": [
      "\\b(?:delete|remove|erase)\\b.{0,60}\\b(?:song|track|music|picture|image|photo|video)s?\\b",
      "\\b(?:song|track|music)\\b.{0,40}\\b(?:cover|artwork|image)\\b"
    ],
    "intents": [
      "image_gen",
      "music_gen",
      "media_both"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "request": {
        "type": "string",
        "description": "What to create, in your own words",
        "minLength": 3,
        "maxLength": 2000
      },
      "mode": {
        "type": "string",
        "description": "image, music, both or auto (let the skill decide)",
        "enum": [
          "image",
          "music",
          "both",
          "auto"
        ]
      },
      "count": {
        "type": "integer",
        "description": "Number of images",
        "minimum": 1,
        "maximum": 4
      },
      "aspect": {
        "type": "string",
        "description": "Image shape",
        "enum": [
          "square",
          "landscape",
          "portrait",
          "slide"
        ]
      },
      "duration": {
        "type": "integer",
        "description": "Song length in seconds",
        "minimum": 10,
        "maximum": 240
      },
      "instrumental": {
        "type": "boolean",
        "description": "Music without vocals"
      },
      "lyrics": {
        "type": "string",
        "description": "Optional lyrics for the song",
        "minLength": 1,
        "maxLength": 4000
      },
      "title": {
        "type": "string",
        "description": "Title for the result",
        "minLength": 1,
        "maxLength": 120
      },
      "purpose": {
        "type": "string",
        "description": "What the image is for (poster, slide background…)",
        "minLength": 1,
        "maxLength": 200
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
    "image.generate",
    "music.generate",
    "media.library"
  ],
  "procedure": [
    {
      "id": "image",
      "title": "Generate the image with FLUX",
      "tool": "image.generate",
      "args": {
        "prompt": "{{input.request}}",
        "count": "{{input.count}}",
        "aspect": "{{input.aspect}}",
        "purpose": "{{input.purpose}}",
        "title": "{{input.title}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.mode",
        "op": "not_in",
        "value": [
          "music",
          "both"
        ]
      }
    },
    {
      "id": "music",
      "title": "Generate the music with ACE-Step",
      "tool": "music.generate",
      "args": {
        "prompt": "{{input.request}}",
        "lyrics": "{{input.lyrics}}",
        "duration": "{{input.duration}}",
        "instrumental": "{{input.instrumental}}",
        "title": "{{input.title}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.mode",
        "op": "eq",
        "value": "music"
      }
    },
    {
      "id": "song",
      "title": "Generate the song and then its cover (one GPU hand-over)",
      "tool": "music.generate",
      "args": {
        "prompt": "{{input.request}}",
        "lyrics": "{{input.lyrics}}",
        "duration": "{{input.duration}}",
        "instrumental": "{{input.instrumental}}",
        "title": "{{input.title}}",
        "with_cover": true
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.mode",
        "op": "eq",
        "value": "both"
      }
    },
    {
      "id": "library",
      "title": "Show the result in the media library",
      "tool": "media.library",
      "args": {
        "query": "{{input.request|truncate:200}}",
        "limit": 3
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "At most 4 images and 240 seconds of music per request.",
      "The GPU is handed to one model at a time; other AI work waits briefly.",
      "No real person's likeness or voice is imitated on purpose.",
      "When FLUX or ACE-Step is not installed, that medium reports itself unavailable and the other one still runs."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 900,
    "max_steps": 4,
    "max_calls_per_hour": 30
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "image",
      "music"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Make a portrait poster of a neon city at night",
      "expected": "Generates one FLUX image",
      "inputs": {
        "request": "neon city at night, poster style",
        "mode": "image",
        "aspect": "portrait"
      }
    },
    {
      "prompt": "Compose a calm lo-fi beat for studying",
      "expected": "Generates an instrumental lo-fi track",
      "inputs": {
        "request": "calm lo-fi beat for studying",
        "mode": "music",
        "duration": 60,
        "instrumental": true
      }
    },
    {
      "prompt": "Make a calm lofi track with cover art",
      "expected": "Generates the track, then its cover",
      "inputs": {
        "request": "calm lofi track with cover art",
        "mode": "both"
      }
    },
    {
      "prompt": "Draw a cat astronaut",
      "expected": "Lets the skill decide: an image",
      "inputs": {
        "request": "draw a cat astronaut",
        "mode": "auto"
      }
    }
  ],
  "disclaimer": "Generated media can contain mistakes or resemble existing works; check rights before commercial use."
}
---
# Media generator

## What it is

A router for creative requests: it decides image vs music vs both, writes one shared prompt and calls FLUX (images) and ACE-Step 1.5 (music, optionally with a matching cover) with GPU hand-over between them.

## When to use

Use it for posters, logos, illustrations, wallpapers, slide backgrounds, songs, beats, jingles, or combinations such as a song with cover art.

## How to use

Describe what you want (`request`). Optionally choose `mode` (image, music, both or auto), the number of images, an aspect (square, landscape, portrait, slide), a song duration, instrumental, lyrics, a title or the purpose. Explicit choices always win over the automatic decision. Results appear in the chat and in the media library.

Delete what you no longer want by saying so: "delete the song Calm Piano", "delete the last three pictures", "remove all videos from last week", or "delete it" right after something was made. A dialog lists what would go; it lands in the recycle bin, and "bring it back" restores it.

## Safety & limits

- Max 4 images, 240 s of music per request.
- One GPU model at a time.
- No deliberate imitation of real people.
- Unavailable runtimes are reported, never faked.
- Deleting asks first, and goes to the recycle bin.

## Examples

- "Make a portrait poster of a neon city" → image.
- "Compose a calm lo-fi beat" → music.
- "Calm lofi track with cover art" → song + cover.
- "Draw a cat astronaut" → auto → image.
