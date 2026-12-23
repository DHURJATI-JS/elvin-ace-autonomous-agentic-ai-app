---json
{
  "schema_version": "1.0",
  "name": "reminder-scheduler",
  "version": "1.3.1",
  "title": "Reminder scheduler",
  "summary": "Creates reminders and to-dos from natural language ('remind me tomorrow at 9'), lists open tasks and marks them done.",
  "description": "The reminder scheduler turns everyday phrases into reminders and to-dos. It understands times like 'tomorrow at 9', 'in 20 minutes' or 'every Monday', notifies every device when a reminder is due, lists your open to-dos and marks them complete. The assistant also uses upcoming reminders when it plans your day.",
  "category": "productivity",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "remind me",
      "reminder",
      "todo",
      "to-do",
      "task",
      "deadline",
      "schedule"
    ],
    "patterns": [
      "\\bremind\\s+me\\b",
      "\\b(?:delete|remove|clear|erase)\\b.{0,60}\\b(?:note|to-?do|reminder|contact)s?\\b"
    ],
    "intents": [
      "reminder",
      "todo"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "action": {
        "type": "string",
        "description": "What to do: remind, todo, list or complete. What it is about goes into text",
        "enum": [
          "remind",
          "todo",
          "list",
          "complete"
        ]
      },
      "text": {
        "type": "string",
        "description": "What it is about",
        "minLength": 1,
        "maxLength": 500
      },
      "when": {
        "type": "string",
        "description": "When, in plain words (tomorrow at 9, in 2 hours)",
        "minLength": 2,
        "maxLength": 120
      },
      "due": {
        "type": "string",
        "description": "Due date for a to-do",
        "minLength": 2,
        "maxLength": 120
      },
      "todo_id": {
        "type": "integer",
        "description": "To-do to complete",
        "minimum": 1
      }
    },
    "required": [
      "action"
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
    "reminder.add",
    "todo.add",
    "todo.list",
    "todo.complete"
  ],
  "procedure": [
    {
      "id": "remind",
      "title": "Set the reminder",
      "tool": "reminder.add",
      "args": {
        "text": "{{input.text}}",
        "when": "{{input.when}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "remind"
      }
    },
    {
      "id": "todo",
      "title": "Add the to-do",
      "tool": "todo.add",
      "args": {
        "title": "{{input.text}}",
        "due": "{{input.due}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "todo"
      }
    },
    {
      "id": "list",
      "title": "List open to-dos",
      "tool": "todo.list",
      "args": {
        "done": false
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "list"
      }
    },
    {
      "id": "complete",
      "title": "Mark the to-do done",
      "tool": "todo.complete",
      "args": {
        "todo_id": "{{input.todo_id}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "complete"
      }
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "At most 1000 reminders and 5000 to-dos.",
      "Reminders notify every logged-in device.",
      "Deleting reminders or to-dos asks first."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 60,
    "max_steps": 4,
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
      "prompt": "Remind me tomorrow at 9 to call the dentist",
      "expected": "Sets a reminder for tomorrow 9:00",
      "inputs": {
        "action": "remind",
        "text": "call the dentist",
        "when": "tomorrow at 9"
      }
    },
    {
      "prompt": "Add 'renew passport' to my to-dos for next month",
      "expected": "Adds a to-do with a due date",
      "inputs": {
        "action": "todo",
        "text": "renew passport",
        "due": "next month"
      }
    },
    {
      "prompt": "What's on my to-do list?",
      "expected": "Lists open to-dos",
      "inputs": {
        "action": "list"
      }
    },
    {
      "prompt": "Mark to-do 4 as done",
      "expected": "Completes the to-do",
      "inputs": {
        "action": "complete",
        "todo_id": 4
      }
    }
  ],
  "disclaimer": "Reminders fire while Elvin Ace is running; for critical deadlines also keep a phone alarm."
}
---
# Reminder scheduler

## What it is

Natural-language reminders and to-dos, synced to every device.

## When to use

Use it to be reminded of something, to add or list to-dos, or to tick one off.

## How to use

Say it naturally: "remind me tomorrow at 9 to call the dentist", "add renew passport to my to-dos", "what's on my list?".
Change things the same way: "make it 5 pm instead", "move my dentist reminder to friday", "cancel that reminder", "the second
one is done", "add oat milk to my shopping note". Delete notes, to-dos, reminders and contacts in the same way: "delete my note
about the boiler", "delete all finished to-dos", "remove Riley from my contacts".

## Safety & limits

- Limits: 1000 reminders, 5000 to-dos.
- A cancelled reminder stays in the list under Done. Replacing the whole text of a note asks first.
- Deleting always asks first, with a list of what would go, and cannot be undone.
- Notifications on all devices.

## Examples

- "Remind me tomorrow at 9 to call the dentist"
- "What's on my to-do list?"
