---json
{
  "schema_version": "1.0",
  "name": "system-debugger",
  "version": "1.1.0",
  "title": "System debugger",
  "summary": "Debugs Elvin Ace and your projects - system status, past error lessons, vulnerability scans and bug hunts - with critical boundaries: deletes and posts always need confirmation.",
  "description": "The system debugger investigates problems: it reads the live system status (queue, models, GPU owner, latency), recalls lessons from past AI mistakes stored in memory, scans a project for vulnerable dependencies and runs a bug hunt. It can run a diagnostic command in a project only after you approve it. Its critical boundaries are strict: it never deletes anything and never posts anywhere on its own; any delete or social/GitHub post needs your explicit confirmation.",
  "category": "system",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "debug",
      "error",
      "logs",
      "crash",
      "status",
      "latency",
      "not working",
      "bug",
      "slow"
    ],
    "patterns": [
      "\\b(?:why|what)\\b.{0,30}\\b(?:not working|broken|failing|crash(?:ed|ing)?|slow)\\b"
    ],
    "intents": [
      "system",
      "code"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "symptom": {
        "type": "string",
        "description": "What is wrong",
        "minLength": 3,
        "maxLength": 2000
      },
      "project": {
        "type": "string",
        "description": "Project to check (optional)",
        "minLength": 1,
        "maxLength": 200
      },
      "command": {
        "type": "string",
        "description": "Diagnostic command to run (needs approval)",
        "minLength": 1,
        "maxLength": 500
      }
    },
    "required": [
      "symptom"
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
    "system.status",
    "memory.search",
    "code.scan_vulns",
    "code.bug_hunt",
    "code.run"
  ],
  "procedure": [
    {
      "id": "status",
      "title": "Read the system status",
      "tool": "system.status",
      "args": {},
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "lessons",
      "title": "Recall lessons from past errors",
      "tool": "memory.search",
      "args": {
        "query": "{{input.symptom}}",
        "kinds": [
          "error"
        ],
        "k": 5
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "vulns",
      "title": "Scan the project for vulnerable dependencies",
      "tool": "code.scan_vulns",
      "args": {
        "project": "{{input.project}}"
      },
      "on_fail": "skip",
      "confirm": false,
      "when": {
        "var": "input.project",
        "op": "truthy"
      }
    },
    {
      "id": "bugs",
      "title": "Hunt for bugs in the project",
      "tool": "code.bug_hunt",
      "args": {
        "project": "{{input.project}}"
      },
      "on_fail": "skip",
      "confirm": false,
      "when": {
        "var": "input.project",
        "op": "truthy"
      }
    },
    {
      "id": "run",
      "title": "Run the diagnostic command (needs approval)",
      "tool": "code.run",
      "args": {
        "project": "{{input.project|default:\"elvin-ace\"}}",
        "command": "{{input.command}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.command",
        "op": "truthy"
      }
    }
  ],
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "code.run"
    ],
    "requires_password": false,
    "boundaries": [
      "Never deletes files, data or projects on its own: every delete needs your explicit confirmation.",
      "Never posts to social media or pushes to GitHub on its own: posting needs your explicit confirmation.",
      "Commands run only after approval and only inside the project folder."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 900,
    "max_steps": 5,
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
      "prompt": "Why are my chat replies so slow?",
      "expected": "Reads status and latency, recalls past lessons",
      "inputs": {
        "symptom": "chat replies are slow"
      }
    },
    {
      "prompt": "Debug the api project, the tests crash",
      "expected": "Scans and bug-hunts the project",
      "inputs": {
        "symptom": "tests crash on startup",
        "project": "api"
      }
    },
    {
      "prompt": "Run pytest in the api project",
      "expected": "Asks for approval, then runs the command",
      "inputs": {
        "symptom": "check the tests",
        "project": "api",
        "command": "pytest -q"
      }
    }
  ],
  "disclaimer": "Diagnostics can be incomplete; review suggested fixes before applying them. Nothing is deleted or posted without your confirmation."
}
---
# System debugger

## What it is

A diagnostic assistant for the app and your code projects with hard safety boundaries.

## When to use

Use it when something is slow, failing or crashing, when you want a project checked for vulnerabilities or bugs, or to run a diagnostic command.

## How to use

Describe the symptom and, if relevant, the project. The debugger reports the status, related past errors, scan and bug-hunt findings, and proposed fixes. Running a command shows an approval dialog first.

## Safety & limits

- Critical boundary: deletes need confirmation.
- Critical boundary: posting (social media, GitHub) needs confirmation.
- Commands only with approval, inside the project.
- Every AI error is stored as a lesson in memory.

## Examples

- "Why are replies slow?"
- "Debug the api project"
- "Run pytest in the api project" → approval first
