---json
{
  "schema_version": "1.0",
  "name": "skill-builder",
  "version": "1.1.0",
  "title": "Skill builder",
  "summary": "Turns a request or a task you repeat into a new skill: drafts the Markdown, runs the virus scan, integrity checks and dry-run tests, then asks you to approve the report.",
  "description": "The skill builder lets Elvin Ace extend itself safely. From your description (or from a task you asked for several times) it first looks for installed skills that are close, then drafts a skill file with a strict JSON manifest, using only tools that exist. The draft then goes through the same pipeline as an uploaded skill: ClamAV virus scan, every integrity check and dry-run tests of each example. Only if everything passes do you see an approval dialog with the full test report; the skill is installed and its checksum stored only after you approve.",
  "category": "meta",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "create a skill",
      "make a skill",
      "new skill",
      "turn this into a skill",
      "automate this",
      "skill"
    ],
    "patterns": [
      "\\b(?:create|make|build|turn)\\b.{0,30}\\bskill\\b"
    ],
    "intents": [
      "skill"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "skill",
        "about": "finding, loading and making skills",
        "rank": 310,
        "patterns": ["\\bskills?\\b"],
        "examples": ["load the trip skill"],
        "tools": ["skills.search", "skills.load", "skills.unload", "skills.create"],
        "request": "never",
        "request_if_verb": ["\\b(?:load|unload|create|make|build|turn)\\b"]
      }
    ],
    "steps": [
      {
        "intent": "skill",
        "tool": "skills.search",
        "args": {"query": "{{request|cut:500}}"},
        "why": "find a matching skill",
        "rank": 200
      }
    ],
    "labels": {"skills.search": "Looking for a matching skill…", "skills.create": "Validating the new skill…"}
  },
  "inputs": {
    "type": "object",
    "properties": {
      "request": {
        "type": "string",
        "description": "What the new skill should do",
        "minLength": 8,
        "maxLength": 2000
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
    "skills.search",
    "answer.compose"
  ],
  "procedure": [
    {
      "id": "existing",
      "title": "Check whether an installed skill already covers it",
      "tool": "skills.search",
      "args": {
        "query": "{{input.request}}"
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "outline",
      "title": "Outline the skill or point to the existing one",
      "tool": "answer.compose",
      "args": {
        "instruction": "Say which installed skills already cover this request, or outline the steps and tools a new skill would need: {{input.request}}",
        "data": "{{steps.existing}}",
        "style": "bullets",
        "max_words": 200
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "handler": "builtin:skill-builder",
  "safety": {
    "risk": "medium",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "New skills are installed only after the virus scan, all integrity checks and dry-run tests pass AND you approve the test report.",
      "AI-made skills are purely declarative: no code, only existing tools.",
      "Risky tools inside a new skill still ask for approval every time they run."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 2,
    "max_calls_per_hour": 10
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
      "prompt": "Make a skill that searches the web for a topic and saves the summary as a note",
      "expected": "Drafts, tests and proposes a web-search-to-note skill for approval",
      "inputs": {
        "request": "search the web for a topic and save the summary as a note"
      }
    }
  ],
  "disclaimer": "New skills only become active after they pass every check and you approve their test report."
}
---
# Skill builder

## What it is

The self-extension mechanism of Elvin Ace, with program-integrity, autonomy and compatibility checks before anything is installed.

## When to use

Use it when you ask for a new skill, or accept the suggestion that appears after you repeated a task three times.

## How to use

Describe the skill. The builder names installed skills that are close, drafts the new one, runs the scan and tests, and shows you the report in a dialog. Approve to install it; it then appears on the Skills page with its checksum.

## Safety & limits

- Full validation pipeline before approval.
- Declarative only (no code).
- At most 100 custom skills.

## Examples

- "Make a skill that searches the web and saves a note"
- "Turn my GitHub upload routine into a skill"
