---json
{
  "schema_version": "1.0",
  "name": "code-agent",
  "version": "1.1.0",
  "title": "Code agent",
  "summary": "Runs the Elvin coding agent on your projects: plans, edits, tests and reviews code with Qwen3-Coder; running commands needs approval.",
  "description": "The code agent follows the Elvin coding flow: it reads the project, plans the change, edits files in small verified steps, runs the tests and reviews the diff, using Qwen3-Coder (on the GPU when it is free). It also scans dependencies for known vulnerabilities. Executing shell commands is a risky action and always waits for your approval.",
  "category": "code",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "code",
      "bug",
      "refactor",
      "write a script",
      "fix",
      "feature",
      "tests",
      "project"
    ],
    "patterns": [
      "\\b(?:fix|refactor|implement|add)\\b.{0,40}\\b(?:bug|feature|tests?|endpoint|function)\\b"
    ],
    "intents": [
      "code",
      "github"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "code",
        "about": "programming: writing, fixing and explaining code",
        "rank": 290,
        "patterns": [
          "\\b(?:code|coding|script|function|bug|refactor|compile|program|python|javascript|typescript|unit\\s+tests?|stack\\s+trace|traceback|endpoint)\\b"
        ],
        "examples": ["fix the bug in my python script"],
        "tools": ["code.task", "code.run", "code.scan_vulns", "code.bug_hunt"],
        "request": "never",
        "route": "code",
        "web": "join"
      },
      {
        "intent": "load_test",
        "about": "load tests of the user's own app",
        "rank": 360,
        "patterns": ["\\b(?:load|stress)[\\s-]?test(?:s|ing)?\\b"],
        "examples": ["stress test my api with 200 users"],
        "tools": ["code.load_test"],
        "request_if": [
          "\\b(?:users?|requests?|rps|concurren\\w*)\\b",
          "\\b(?:my|our)\\s+(?:app|site|website|api|server|service|endpoint)\\b"
        ],
        "mask": true
      }
    ],
    "labels": {"code.task": "Starting the Elvin coding agent on {project}…", "code.run": "Running a command in {project}…"},
    "phrases": {
      "scan": "\\b(vulnerab|cve|osv|dependenc(y|ies) (scan|check|audit)|audit (the )?dependencies)\\b",
      "hunt": "\\b(bug ?hunt|security review|find (the )?(bugs|vulnerabilities) in)\\b",
      "only_run": "^\\s*(?:run|execute)\\b"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "project": {
        "type": "string",
        "description": "Project name or folder",
        "minLength": 1,
        "maxLength": 200
      },
      "instruction": {
        "type": "string",
        "description": "What to change or build",
        "minLength": 3,
        "maxLength": 4000
      },
      "run_command": {
        "type": "string",
        "description": "Command to run after the change (needs approval)",
        "minLength": 1,
        "maxLength": 500
      }
    },
    "required": [
      "project",
      "instruction"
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
    "code.task",
    "code.scan_vulns",
    "code.run"
  ],
  "procedure": [
    {
      "id": "task",
      "title": "Start the coding agent on the project",
      "tool": "code.task",
      "args": {
        "project": "{{input.project}}",
        "instruction": "{{input.instruction}}"
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "vulns",
      "title": "Scan dependencies for vulnerabilities",
      "tool": "code.scan_vulns",
      "args": {
        "project": "{{input.project}}"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "run",
      "title": "Run the command (needs approval)",
      "tool": "code.run",
      "args": {
        "project": "{{input.project}}",
        "command": "{{input.run_command}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.run_command",
        "op": "truthy"
      }
    }
  ],
  "handler": "builtin:code-agent",
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "code.run"
    ],
    "requires_password": false,
    "boundaries": [
      "Commands run only after your approval and only inside the project folder.",
      "Edits are saved as file versions you can restore.",
      "Pushing to GitHub is a separate action that needs approval (GitHub upload skill)."
    ],
    "network": "local"
  },
  "limits": {
    "max_runtime_s": 1800,
    "max_steps": 3,
    "max_calls_per_hour": 20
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
      "prompt": "Add input validation to the signup endpoint in the api project",
      "expected": "Starts the coding agent with that instruction",
      "inputs": {
        "project": "api",
        "instruction": "Add input validation to the signup endpoint"
      }
    },
    {
      "prompt": "Fix the failing date parser in tools and run the tests",
      "expected": "Fixes, then asks to run tests",
      "inputs": {
        "project": "tools",
        "instruction": "Fix the failing date parser",
        "run_command": "pytest -q"
      }
    }
  ],
  "disclaimer": "AI-written code can contain bugs or security issues; review diffs and run the tests before deploying."
}
---
# Code agent

## What it is

The Elvin autonomous coding flow inside the app: plan, edit, test, review, with vulnerability scans.

## When to use

Use it to build features, fix bugs, refactor, write scripts or add tests in a workspace project.

## How to use

Name the project and describe the change. Follow the progress in the terminal. Add a command to run afterwards (for example the tests); it asks for approval first.

## Safety & limits

- Approval for every command.
- Project folder boundary.
- Versioned edits.
- 30 minutes per task at most.

## Examples

- "Add input validation to the signup endpoint"
- "Fix the date parser and run the tests" → approval for the command
