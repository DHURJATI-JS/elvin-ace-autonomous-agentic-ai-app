---json
{
  "schema_version": "1.0",
  "name": "media-generator",
  "version": "1.2.1",
  "title": "Media generator",
  "summary": "Decides whether you want an image, music or both, then generates them with FLUX and ACE-Step (one GPU hand-over) and shows the results in the chat.",
  "description": "The media generator understands what kind of media a request needs. Words like picture, logo, poster or illustration mean an image (FLUX); song, beat, melody or soundtrack mean music (ACE-Step 1.5); requests such as 'a calm lofi track with cover art' need both - the music first, then its cover, in one GPU hand-over. Clear cases are decided by rules and ambiguous ones by the AI, while explicit choices (mode, count, aspect, duration, instrumental, lyrics, title, purpose) always win. Results are saved to the media library and shown as playable audio and images. Playing existing music belongs to the mood companion.",
  "category": "media",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "intents": [
      {
        "intent": "media_delete",
        "about": "deleting songs, pictures and videos of the media library",
        "rank": 5,
        "patterns": [
          "\\b<<del>>\\b(?:(?!\\b(?:from|in|of|on|with|notes?|reminders?|to-?dos?|tasks?|contacts?|memor(?:y|ies)|files?|documents?|folders?|tables?|rows?|charts?|chats?|e-?mails?|messages?|backgrounds?|text|words?|lyrics|people|person|objects?|watermarks?|noise|vocals?|silence)\\b)[^.?!\\n]){0,90}?\\b(?:<<song>>|<<picture>>|<<video>>)\\b(?!\\s+(?:files?|tabs?|backgrounds?|links?|apps?|player))"
        ],
        "unless": [
          "^\\W*<<question>>\\b",
          "\\bremind\\s+me\\b",
          "\\b(?:add|create|make|write|note|jot\\s+down|save|put|set(?:\\s+up)?|new)\\b[^.?!\\n]{0,40}\\b(?:to-?do|task|reminder|note|contact)\\b",
          "\\b(?:on|from|off)\\s+(?:my|the|this|your|our)\\s+(?:\\w+\\s+)?(?:phone|laptop|pc|computer|desktop|tablet|ipad|iphone|android|camera|sd\\s+card|usb(?:\\s+stick)?|hard\\s+drive|drive|disk|server|website|icloud|instagram|facebook|whatsapp|telegram|youtube)\\b",
          "\\w\\.(?:docx?|xlsx?|pptx?|pdf|txt|md|csv|json|html?|zip|png|jpe?g|webp|gif|mp3|wav|flac|ogg|mp4|webm|mov|py|js)\\b"
        ],
        "examples": ["delete the song Calm Piano", "delete all pictures from yesterday"],
        "tools": ["media.delete", "media.library"],
        "request": "always",
        "never_adds": true,
        "instead_of": ["music_gen", "image_gen", "media_both", "media_play", "video_search", "files", "document"],
        "direct": {"with": [], "unless": ["\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b", "[.!?;]\\s+\\w+\\s+\\w"], "alone": true}
      },
      {
        "intent": "music_gen",
        "about": "making music: songs, beats, melodies and jingles",
        "rank": 10,
        "patterns": [
          "\\b(?:make|create|generate|compose|produce|write)\\b[^.?!\\n]{0,60}\\b(?:music|song|track|melody|beat|tune|soundtrack|jingle|instrumental|lo-?fi|lullaby|ballad|anthem|symphony|sonata|serenade|ringtone)\\b",
          "\\b(?:song|track|melody|jingle|soundtrack)\\s+(?:about|for|with\\s+lyrics)\\b"
        ],
        "examples": ["make a lofi beat for studying", "compose a lullaby for my baby"],
        "must_run": "making",
        "tools": ["music.generate"],
        "request": "always"
      },
      {
        "intent": "image_gen",
        "about": "making pictures: illustrations, logos, posters and covers",
        "rank": 20,
        "patterns": [
          "\\b(?:make|create|generate|draw|paint|design|render|produce|imagine)\\b[^.?!\\n]{0,60}\\b(?:image|picture|photo|illustration|drawing|art(?:work)?|logo|wallpaper|poster|portrait|icon|cover\\s+art|album\\s+cover|thumbnail|banner|sticker)s?\\b",
          "(?<!\\bhow\\s+(?:do|can|should|would|to)\\s+(?:i\\s+|you\\s+|we\\s+|one\\s+)?)\\b(?:draw|paint|sketch|illustrate)\\s+(?:me\\s+|us\\s+)?(?:a|an|the|some|my|two|three)\\s+(?!(?:conclusion|line|blank|comparison|distinction|parallel|breath|card|lot|veil|bath)s?\\b)\\w"
        ],
        "examples": ["draw me a cat", "design a poster for a school fair"],
        "must_run": "making",
        "tools": ["image.generate"],
        "request": "always"
      },
      {
        "intent": "media_both",
        "about": "making music together with its picture",
        "rank": 30,
        "patterns": [
          "\\bmusic\\s+video\\b",
          "\\b(?:song|track|music)\\b[^.?!\\n]{0,40}\\b(?:and|with|plus)\\b[^.?!\\n]{0,30}\\b(?:cover|image|picture|artwork|art)\\b",
          "\\b(?:cover|image|picture|artwork)\\b[^.?!\\n]{0,40}\\b(?:and|with|plus)\\b[^.?!\\n]{0,30}\\b(?:song|track|music)\\b"
        ],
        "examples": ["a song about rain with cover art"],
        "must_run": "making",
        "tools": ["image.generate", "music.generate"],
        "request": "always",
        "covers": ["image_gen", "music_gen"]
      }
    ],
    "words": {
      "del": ["delete", "remove", "erase", "clear(?:\\s+(?:out|up))?", "wipe(?:\\s+out)?", "trash", "discard", "purge", "empty", "get\\s+rid\\s+of", "throw\\s+(?:away|out)"],
      "polite": ["(?:(?:hey|hi|ok(?:ay)?|yes)\\s*,?\\s+(?:elvin|ace)[\\s,!.]+)?(?:(?:ok(?:ay)?|yes|no)\\s*,\\s*)?(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+)?(?:please\\s+)?(?:(?:just|also|now|then)\\s+)?"],
      "question": ["how", "where", "why", "what", "when", "who", "which", "did", "does", "do", "is", "are", "was", "were", "have", "has", "should", "(?:can|could|may|shall)\\s+(?:i|we|one|elvin)"],
      "song": ["songs?", "music", "tracks?", "tunes?", "melod(?:y|ies)", "beats?", "soundtracks?", "jingles?", "lullab(?:y|ies)"],
      "picture": ["pictures?", "images?", "photos?", "pics?", "drawings?", "paintings?", "illustrations?", "artworks?", "wallpapers?", "posters?", "logos?", "cover\\sart"],
      "video": ["videos?", "clips?", "movies?"]
    },
    "answers": ["media.delete"],
    "steps": [
      {
        "intent": "media_delete",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:<<picture>>|<<video>>)\\b)[^\\n]){0,120}?\\b<<song>>\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "media.delete",
        "args": {"which": "{{found.which|trim|cut:300}}", "kind": "music"},
        "why": "find what should be deleted",
        "rank": 5
      },
      {
        "intent": "media_delete",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:<<song>>|<<video>>)\\b)[^\\n]){0,120}?\\b<<picture>>\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "media.delete",
        "args": {"which": "{{found.which|trim|cut:300}}", "kind": "image"},
        "why": "find what should be deleted",
        "rank": 6
      },
      {
        "intent": "media_delete",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:<<song>>|<<picture>>)\\b)[^\\n]){0,120}?\\b<<video>>\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "media.delete",
        "args": {"which": "{{found.which|trim|cut:300}}", "kind": "video"},
        "why": "find what should be deleted",
        "rank": 7
      },
      {
        "intent": "media_both",
        "tool": "image.generate",
        "args": {"prompt": "{{request|cut:500}}"},
        "why": "the request asks for artwork",
        "rank": 10
      },
      {
        "intent": "image_gen",
        "tool": "image.generate",
        "args": {"prompt": "{{request|cut:500}}"},
        "why": "the request asks for an image",
        "rank": 11
      },
      {
        "intent": ["music_gen", "media_both"],
        "tool": "music.generate",
        "args": {"prompt": "{{request|cut:500}}"},
        "why": "the request asks for music",
        "rank": 20
      }
    ],
    "labels": {"media.delete": "Looking for what should be deleted…", "image.generate": "Generating image(s) with FLUX…", "music.generate": "Composing music with ACE-Step…"}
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
  "handler": "builtin:media-generator",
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
