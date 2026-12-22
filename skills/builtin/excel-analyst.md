---json
{
  "schema_version": "1.0",
  "name": "excel-analyst",
  "version": "1.1.1",
  "title": "Excel analyst",
  "summary": "Analyses spreadsheets and charts found in image files: builds charts, explains what the data is about and gives summaries and suggestions you can question further.",
  "description": "The Excel analyst opens a spreadsheet (xlsx or csv) from your workspace, works out what the data describes, builds proper charts for the important patterns and writes a summary with practical suggestions about the data or the topic it references. It can also detect charts inside image files (screenshots, photos of reports) and extract their data into a visualization. Every chart gets a question box: the questions you ask are stored with the visualization until you delete it.",
  "category": "data",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "analyze",
      "analyse",
      "excel",
      "spreadsheet",
      "chart",
      "graph",
      "csv",
      "data",
      "trend",
      "insights"
    ],
    "patterns": [
      "\\banaly[sz]e\\b.{0,40}\\b(?:sheet|spreadsheet|excel|csv|data|chart)\\b"
    ],
    "intents": [
      "data",
      "sheet"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "sheet",
        "about": "spreadsheets: making and reading them",
        "rank": 120,
        "patterns": ["\\b(?:spreadsheets?|sheets?|excel|xlsx|csv|workbook)\\b"],
        "examples": ["build a spreadsheet of monthly costs"],
        "tools": ["office.create_sheet", "data.analyze_sheet", "files.search"],
        "request_when": ["attachment"]
      },
      {
        "intent": "data",
        "about": "analysing data and drawing charts",
        "rank": 140,
        "patterns": ["\\b(?:analy[sz]e|analysis|charts?|graphs?|plot|visuali[sz]\\w*|trends?|statistics|dashboard)\\b"],
        "examples": ["analyze the sales numbers"],
        "tools": ["data.analyze_sheet", "data.chart_from_image", "viz.create", "files.search"],
        "must_run": "making",
        "direct": {"with": [], "unless": ["\\b(?:and|then)\\s+(?:also\\s+)?(?:save|send|add|make|tell|explain|write|create|put|analy[sz]e|compare)\\b"]},
        "request_if": [
          "\\b(?:make|create|draw|plot|build|generate|chart|graph|visuali[sz]e)\\b[^.?!\\n]{0,40}\\b(?:chart|graph|plot|diagram)s?\\b",
          "\\b(?:bar|line|pie)\\s+(?:chart|graph)\\b"
        ],
        "request_when": ["attachment"]
      }
    ],
    "steps": [
      {"intent": "data", "when": ["no_attachments"], "plan": "chart_from_text", "rank": 255},
      {
        "intent": ["data", "sheet"],
        "when": ["pictures"],
        "find": ["\\b(?:charts?|graphs?|plots?|diagrams?|bars?|axis|axes|trend\\s*lines?)\\b"],
        "tool": "data.chart_from_image",
        "args": {"file_id": "{{pictures.0}}"},
        "why": "read the chart in the attached picture",
        "rank": 260
      },
      {
        "intent": ["data", "sheet"],
        "when": ["documents"],
        "tool": "data.analyze_sheet",
        "args": {"file_id": "{{documents.0}}"},
        "why": "analyse the attached sheet",
        "rank": 270
      }
    ],
    "labels": {"data.analyze_sheet": "Analysing the spreadsheet…", "data.chart_from_image": "Detecting charts in the image…"}
  },
  "inputs": {
    "type": "object",
    "properties": {
      "file_id": {
        "type": "integer",
        "description": "Spreadsheet or image file id",
        "minimum": 1
      },
      "source": {
        "type": "string",
        "description": "sheet or image",
        "enum": [
          "sheet",
          "image"
        ]
      },
      "question": {
        "type": "string",
        "description": "Optional question about the data",
        "minLength": 3,
        "maxLength": 1000
      }
    },
    "required": [
      "file_id",
      "source"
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
    "data.analyze_sheet",
    "data.chart_from_image",
    "answer.compose"
  ],
  "procedure": [
    {
      "id": "sheet",
      "title": "Analyse the spreadsheet and build charts",
      "tool": "data.analyze_sheet",
      "args": {
        "file_id": "{{input.file_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.source",
        "op": "eq",
        "value": "sheet"
      }
    },
    {
      "id": "image",
      "title": "Detect and extract the chart from the image",
      "tool": "data.chart_from_image",
      "args": {
        "file_id": "{{input.file_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.source",
        "op": "eq",
        "value": "image"
      }
    },
    {
      "id": "explain",
      "title": "Explain the data and give suggestions",
      "tool": "answer.compose",
      "args": {
        "instruction": "Explain what this data is about, the three most important patterns and three practical suggestions. Answer this question if present: {{input.question|default:\"(none)\"}}",
        "data": {
          "sheet": "{{steps.sheet}}",
          "image": "{{steps.image}}"
        },
        "style": "detailed",
        "max_words": 350
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "handler": "builtin:excel-analyst",
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Reads only the file you named or attached; it never edits the original data.",
      "Charts and questions are stored with the visualization until you delete it.",
      "Suggestions are clearly marked as suggestions, never as facts."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 3,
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
      "prompt": "Analyse my sales.xlsx and tell me the trends",
      "expected": "Builds charts and explains trends",
      "inputs": {
        "file_id": 7,
        "source": "sheet",
        "question": "Which month grew fastest?"
      }
    },
    {
      "prompt": "There is a chart in this screenshot - extract the data",
      "expected": "Extracts the chart data",
      "inputs": {
        "file_id": 9,
        "source": "image"
      }
    }
  ],
  "disclaimer": "Automatic analysis can misread data or miss context; verify important figures before acting on them."
}
---
# Excel analyst

## What it is

A data analyst for spreadsheets and chart images that produces real charts, a plain-language explanation of the data, and suggestions.

## When to use

Use it when you ask to analyse, chart or summarise a spreadsheet or CSV, or to read a chart that is inside an image.

## How to use

Attach or name the file and say whether it is a sheet or an image. Ask a question if you have one. Open the chart to ask follow-up questions; they are kept with the chart.

## Safety & limits

- Read-only on your data.
- Suggestions are labelled as such.
- Large sheets are sampled and the summary says so.

## Examples

- "Analyse my sales.xlsx and tell me the trends"
- "Extract the data from the chart in this screenshot"
