---json
{
  "schema_version": "1.0",
  "name": "auto-show-to-do",
  "version": "1.0.0",
  "title": "Document Automation",
  "summary": "Automates document creation and population using templates and data. Reduces manual effort, improves accuracy, and accelerates document workflows.",
  "description": "This skill leverages templates and structured data to automatically generate documents like contracts, reports, or proposals. It populates the templates with the provided data, minimizing manual typing and potential errors. To use it, provide a template document and the corresponding data source (e.g., a spreadsheet, database, or JSON). The skill then merges the data into the template, producing a finalized document.",
  "category": "productivity",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace skill builder (AI)",
  "triggers": {
    "keywords": [
      "document",
      "template",
      "automation",
      "generate",
      "populate",
      "merge",
      "workflow"
    ],
    "patterns": [],
    "intents": [
      "todo"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "summary": {
        "type": "string",
        "description": "What was done"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "todo.list"
  ],
  "procedure": [
    {
      "id": "s1",
      "title": "The user asked to see their to-dos, so I need to list them. I'm listing all open to-dos by default.",
      "tool": "todo.list",
      "args": {
        "done": false
      },
      "on_fail": "abort",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "The skill supports common document formats like .docx and .pdf (limited editing).",
      "Complex formatting or advanced scripting within the template may not be fully supported.",
      "Large document sizes or data sources may impact processing time.",
      "The skill is not responsible for the legal validity or accuracy of the content in the generated document.",
      "Only runs the listed steps with the values you give it.",
      "Every risky step (sending, deleting, posting, pushing, power actions) asks for your approval first."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 1,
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
      "prompt": "Show me my to-dos.",
      "expected": "Runs todo.list and reports what happened",
      "inputs": {}
    }
  ],
  "disclaimer": "The accuracy of the generated document depends on the quality of the template and the correctness of the provided data."
}
---
# Document Automation

## What it is

This skill leverages templates and structured data to automatically generate documents like contracts, reports, or proposals. It populates the templates with the provided data, minimizing manual typing and potential errors. To use it, provide a template document and the corresponding data source (e.g., a spreadsheet, database, or JSON). The skill then merges the data into the template, producing a finalized document.

## When to use

When you need to create multiple documents with similar structures and repetitive data entry.

## How to use

1. Upload a document template (e.g., .docx, .pdf). 2. Provide the data source containing the information to populate the template. 3. Specify the mapping between template fields and data source fields. 4. Generate the finalized document.

Inputs:
- (no inputs)

Steps:
1. **The user asked to see their to-dos, so I need to list them. I'm listing all open to-dos by default.** - `todo.list`

## Safety & limits

- The skill supports common document formats like .docx and .pdf (limited editing).
- Complex formatting or advanced scripting within the template may not be fully supported.
- Large document sizes or data sources may impact processing time.
- The skill is not responsible for the legal validity or accuracy of the content in the generated document.
- Only runs the listed steps with the values you give it.
- Every risky step (sending, deleting, posting, pushing, power actions) asks for your approval first.
- Runs at most 1 step(s), 600 s, 30 times per hour.

## Examples

- “Show me my to-dos.” → Runs todo.list and reports what happened
