---json
{
  "schema_version": "1.0",
  "name": "document-creator",
  "version": "1.1.2",
  "title": "Document creator",
  "summary": "Creates documents, spreadsheets and slide decks from a brief, optionally with FLUX images and backgrounds; slides open in slideshow mode.",
  "description": "The document creator turns a short brief into a finished office file: a formatted document (report, letter, CV), a spreadsheet with structured rows, or a slide deck with a theme. Slides can use FLUX-generated backgrounds and images, and both documents and decks can be presented in slideshow mode from the office view. Files are saved in the documents, spreadsheets or presentations folder with version history and can be edited manually afterwards.",
  "category": "documents",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "document",
      "report",
      "letter",
      "spreadsheet",
      "presentation",
      "slides",
      "deck",
      "slideshow"
    ],
    "patterns": [
      "\\b(?:create|make|write|build)\\b.{0,40}\\b(?:document|report|presentation|slides|deck|spreadsheet)\\b"
    ],
    "intents": [
      "document",
      "sheet",
      "slides"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "document",
        "about": "writing documents: reports, letters, essays and CVs",
        "rank": 110,
        "patterns": ["\\b(?:documents?|docx|report|letter|essay|resume|cv|word\\s+file|memo|proposal)\\b"],
        "examples": ["write a report about solar energy"],
        "tools": ["office.create_document", "office.edit", "office.export", "image.generate"],
        "request_when": ["attachment"],
        "must_run": "making"
      },
      {
        "intent": "slides",
        "about": "making presentations",
        "rank": 130,
        "patterns": ["\\b(?:slides?|slideshow|presentation|deck|pptx|powerpoint)\\b"],
        "examples": ["make a slide deck about penguins"],
        "must_run": "making",
        "tools": ["office.create_slides", "office.export", "image.generate"]
      }
    ],
    "steps": [
      {
        "intent": "document",
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+)?(?:e-?mail|mail|send|share|post|upload|save|print|remind|add|open|show)\\b",
          "\\b(?:in|into)\\s+(?:microsoft\\s+|ms\\s+)?word\\b|\\bon\\s+(?:my|the|this|our)\\s+(?:pc|computer|laptop|desktop|mac|device)\\b"
        ],
        "find": ["^\\W*(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:create|make|write|draft|prepare|produce)\\s+(?:me\\s+)?(?:an?\\s+|the\\s+)?(?:[\\w-]{1,20}\\s){0,3}?(?:document|doc|report|memo|letter|handout|essay|article|guide)\\b[^\\n]{0,40}?\\b(?:titled|called|named)\\s+[\"'“‘](?P<title>[^\"'”’\\n]{1,120})[\"'”’]"],
        "tool": "office.create_document",
        "args": {"title": "{{found.title|trim}}", "brief": "{{request|cut:2000}}"},
        "why": "write the document",
        "rank": 111
      },
      {
        "intent": "document",
        "unless_planned": ["office.create_document"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+)?(?:e-?mail|mail|send|share|post|upload|save|print|remind|add|open|show)\\b",
          "\\b(?:in|into)\\s+(?:microsoft\\s+|ms\\s+)?word\\b|\\bon\\s+(?:my|the|this|our)\\s+(?:pc|computer|laptop|desktop|mac|device)\\b"
        ],
        "find": ["^\\W*(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:create|make|write|draft|prepare|produce)\\s+(?:me\\s+)?(?:an?\\s+|the\\s+)?(?:[\\w-]{1,20}\\s){0,3}?(?:document|doc|report|memo|letter|handout|essay|article|guide)\\b\\s+(?:about|on|for|explaining|describing)\\s+(?P<topic>[^\\n]{3,200})"],
        "tool": "office.create_document",
        "args": {"title": "{{found.topic|cut:80}}", "brief": "{{request|cut:2000}}"},
        "why": "write the document",
        "rank": 112
      }
    ],
    "labels": {
      "office.create_document": "Writing the document “{title}”…",
      "office.create_sheet": "Building the sheet “{title}”…",
      "office.create_slides": "Designing the slides “{title}”…"
    },
    "phrases": {
      "slides": "\\b(slides?|deck|presentation|pptx|powerpoint|slideshow|keynote|pitch)\\b",
      "sheet": "\\b(spreadsheet|sheet|excel|xlsx|csv|budget|tracker|ledger|expenses?|workbook|price list|inventory)\\b"
    },
    "names": {
      "kinds": {
        "document": "doc",
        "doc": "doc",
        "docx": "doc",
        "report": "doc",
        "letter": "doc",
        "word": "doc",
        "cv": "doc",
        "sheet": "sheet",
        "spreadsheet": "sheet",
        "excel": "sheet",
        "xlsx": "sheet",
        "workbook": "sheet",
        "csv": "sheet",
        "slides": "slides",
        "slide": "slides",
        "presentation": "slides",
        "deck": "slides",
        "pptx": "slides",
        "slideshow": "slides",
        "powerpoint": "slides"
      }
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "kind": {
        "type": "string",
        "description": "document, sheet, slides, or auto (decide from the brief)",
        "enum": [
          "document",
          "sheet",
          "slides",
          "auto"
        ]
      },
      "title": {
        "type": "string",
        "description": "File title",
        "minLength": 1,
        "maxLength": 200
      },
      "brief": {
        "type": "string",
        "description": "What the file should contain",
        "minLength": 3,
        "maxLength": 4000
      },
      "theme": {
        "type": "string",
        "description": "Visual theme: arch-dark, aurora, classic, corporate, elegant, forest, midnight, minimal, modern, mono, neon, ocean, paper, rose, sunset, vivid",
        "minLength": 1,
        "maxLength": 60
      },
      "flux_backgrounds": {
        "type": "boolean",
        "description": "Generate slide backgrounds with FLUX"
      },
      "images": {
        "type": "boolean",
        "description": "Add FLUX pictures to the document or deck"
      },
      "rows": {
        "type": "array",
        "description": "Spreadsheet rows to start from (list of lists)",
        "maxItems": 1000,
        "items": {
          "type": "array",
          "maxItems": 104
        }
      },
      "file_id": {
        "type": "integer",
        "description": "Existing office file to edit or export",
        "minimum": 1
      },
      "instruction": {
        "type": "string",
        "description": "What to change in an existing file",
        "minLength": 3,
        "maxLength": 4000
      },
      "export": {
        "type": "string",
        "description": "Also export as docx, xlsx, pptx, csv or md",
        "enum": [
          "docx",
          "xlsx",
          "pptx",
          "csv",
          "md"
        ]
      }
    },
    "required": [
      "brief"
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
    "office.create_document",
    "office.create_sheet",
    "office.create_slides",
    "office.edit",
    "office.export"
  ],
  "procedure": [
    {
      "id": "doc",
      "title": "Write the document",
      "tool": "office.create_document",
      "args": {
        "title": "{{input.title}}",
        "brief": "{{input.brief}}",
        "theme": "{{input.theme}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.kind",
        "op": "eq",
        "value": "document"
      }
    },
    {
      "id": "sheet",
      "title": "Build the spreadsheet",
      "tool": "office.create_sheet",
      "args": {
        "title": "{{input.title}}",
        "brief": "{{input.brief}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.kind",
        "op": "eq",
        "value": "sheet"
      }
    },
    {
      "id": "slides",
      "title": "Design the slide deck",
      "tool": "office.create_slides",
      "args": {
        "title": "{{input.title}}",
        "brief": "{{input.brief}}",
        "theme": "{{input.theme}}",
        "flux_backgrounds": "{{input.flux_backgrounds}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.kind",
        "op": "eq",
        "value": "slides"
      }
    }
  ],
  "handler": "builtin:document-creator",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Creates new files only; editing existing files goes through the preview confirmation of the file manager.",
      "Every save keeps a timestamped version you can restore.",
      "FLUX backgrounds are optional and skipped when FLUX is unavailable."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 900,
    "max_steps": 3,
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
      "prompt": "Write a one-page report about our Q3 sales",
      "expected": "Creates a formatted document",
      "inputs": {
        "kind": "document",
        "title": "Q3 sales report",
        "brief": "One-page summary of Q3 sales results"
      }
    },
    {
      "prompt": "Make a budget spreadsheet for a wedding",
      "expected": "Creates a spreadsheet with categories",
      "inputs": {
        "kind": "sheet",
        "title": "Wedding budget",
        "brief": "Budget categories with planned and actual"
      }
    },
    {
      "prompt": "Build a 6-slide pitch deck with FLUX backgrounds",
      "expected": "Creates a themed deck",
      "inputs": {
        "kind": "slides",
        "title": "Pitch deck",
        "brief": "Six slides pitching a recipe app",
        "theme": "bold",
        "flux_backgrounds": true
      }
    }
  ],
  "disclaimer": "AI-written documents can contain errors; review facts and numbers before sharing them."
}
---
# Document creator

## What it is

An office generator for documents, sheets and slide decks, with optional FLUX imagery and a slideshow mode for presenting.

## When to use

Use it when you ask to write, make or build a report, letter, CV, budget sheet, table, presentation or slideshow.

## How to use

Say the kind of file, a title and a brief. Add a theme and ask for FLUX backgrounds for slides if you like. Open the file in the office view to edit it manually (shapes, tables, crop, resize, undo/redo, FLUX pictures with up to 4 candidates to pick from) or to start the slideshow; later AI edits can add pictures and background pictures too.

## Safety & limits

- Only creates new files; edits of existing files need the preview confirmation.
- Version history on every save.
- FLUX imagery only when FLUX is available.

## Examples

- "Write a one-page report about Q3 sales"
- "Make a wedding budget spreadsheet"
- "Build a 6-slide pitch deck with FLUX backgrounds"
