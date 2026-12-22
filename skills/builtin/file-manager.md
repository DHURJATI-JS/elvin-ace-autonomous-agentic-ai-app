---json
{
  "schema_version": "1.0",
  "name": "file-manager",
  "version": "1.2.1",
  "title": "File manager",
  "summary": "Simple, safe file functions inside the workspace: find, list, open, read, create, edit, move, rename, delete, versions and restore - the AI reads a file only after you confirm its preview.",
  "description": "The file manager gives the AI simple, safe file functions inside the workspace folder boundary: find files semantically, list folders, open a file (a dialog shows the matched file with a preview picture and asks whether it is the right one; only then may the AI read or edit it in this chat), read granted files, create new files, edit them, move or rename them, show the version history, and delete or restore versions. Saving is all-or-nothing: a new version is written only when an edit is complete (done=true). Deleting and restoring always ask for your approval; deleted files go to the recycle bin.",
  "category": "files",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "file",
      "folder",
      "find my file",
      "open file",
      "list files",
      "rename file",
      "move file",
      "delete file",
      "file versions",
      "restore version",
      "workspace"
    ],
    "patterns": [
      "\\b(?:find|open|show|list|rename|move|delete|restore)\\b.{0,30}\\b(?:file|folder|document|pdf)s?\\b"
    ],
    "intents": [
      "files"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "file_delete",
        "about": "deleting files: they go to the recycle bin",
        "rank": 95,
        "patterns": [
          "\\b<<del>>\\b(?:(?!\\b(?:from|in|of|notes?|reminders?|to-?dos?|tasks?|contacts?|memor(?:y|ies)|tables?|rows?|columns?|lines?|paragraphs?|pages?|slides?|sentences?|words?|cells?|charts?|chats?|e-?mails?|messages?|songs?|music|tracks?|pictures?|images?|photos?|videos?)\\b)[^?!\\n]){0,120}?\\b<<files>>\\b(?!\\s+(?:manager|explorer|tab|menu))",
          "\\b<<del>>\\b[^?!\\n]{0,120}?[\\w)]\\.(?:docx?|xlsx?|pptx?|pdf|txt|md|csv|json|html?|zip|png|jpe?g|webp|gif|mp3|wav|flac|ogg|mp4|webm|mov|py|js)\\b"
        ],
        "unless": [
          "^\\W*<<question>>\\b",
          "\\bremind\\s+me\\b",
          "\\b(?:add|create|make|write|note|jot\\s+down|save|put|set(?:\\s+up)?|new)\\b[^.?!\\n]{0,40}\\b(?:to-?do|task|reminder|note|contact)\\b",
          "\\b(?:on|from|off)\\s+(?:my|the|this|your|our)\\s+(?:\\w+\\s+)?(?:phone|laptop|pc|computer|desktop|tablet|ipad|iphone|android|camera|sd\\s+card|usb(?:\\s+stick)?|hard\\s+drive|drive|disk|server|website|icloud|instagram|facebook|whatsapp|telegram|youtube)\\b",
          "\\b(?:row|column|line|paragraph|page|slide|sentence|word|cell|duplicate)s?\\b"
        ],
        "examples": ["delete the file budget.xlsx", "delete the report about ferns"],
        "tools": ["files.delete", "files.search", "files.list"],
        "request": "always",
        "never_adds": true,
        "instead_of": ["document", "sheet", "slides", "data"],
        "direct": {"with": ["files"], "unless": ["\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b", "[.!?;]\\s+\\w+\\s+\\w"], "alone": true}
      },
      {
        "intent": "file_back",
        "about": "getting deleted files back from the recycle bin",
        "rank": 96,
        "patterns": [
          "\\b(?:restore|undelete|recover|bring\\s+back|get\\s+back|put\\s+back)\\b[^.?!\\n]{0,120}\\b(?:deleted|recycle\\s+bin|trash)\\b",
          "\\b(?:restore|undelete|recover|bring\\s+back)\\s+(?:the|my|all|that|those|this)\\b[^.?!\\n]{0,80}\\b(?:<<files>>|songs?|music|tracks?|pictures?|images?|photos?|videos?)\\b"
        ],
        "unless": ["^\\W*<<question>>\\b", "\\bversions?\\b|\\bbackups?\\b"],
        "examples": ["restore the song I deleted", "bring back the file budget.xlsx from the recycle bin"],
        "tools": ["files.undelete", "files.search"],
        "request": "always",
        "instead_of": ["document", "sheet", "slides", "data", "media_play", "image_gen", "music_gen"],
        "direct": {"with": ["files"], "unless": ["\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b", "[.!?;]\\s+\\w+\\s+\\w"], "alone": true}
      },
      {
        "intent": "files",
        "about": "files and folders in the workspace",
        "rank": 100,
        "patterns": ["\\b(?:files?|folders?|attachments?|my\\s+documents|pdfs?|workspace)\\b"],
        "examples": ["find the pdf about taxes"],
        "tools": [
          "files.search", "files.list", "files.request_access", "files.read", "files.create", "files.write",
          "files.move", "files.rename", "files.delete", "files.versions", "files.restore"
        ],
        "request_when": ["attachment"]
      }
    ],
    "words": {
      "del": ["delete", "remove", "erase", "clear(?:\\s+(?:out|up))?", "wipe(?:\\s+out)?", "trash", "discard", "purge", "empty", "get\\s+rid\\s+of", "throw\\s+(?:away|out)"],
      "polite": ["(?:(?:hey|hi|ok(?:ay)?|yes)\\s*,?\\s+(?:elvin|ace)[\\s,!.]+)?(?:(?:ok(?:ay)?|yes|no)\\s*,\\s*)?(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+)?(?:please\\s+)?(?:(?:just|also|now|then)\\s+)?"],
      "question": ["how", "where", "why", "what", "when", "who", "which", "did", "does", "do", "is", "are", "was", "were", "have", "has", "should", "(?:can|could|may|shall)\\s+(?:i|we|one|elvin)"],
      "files": ["files?", "documents?", "docs?", "pdfs?", "spreadsheets?", "presentations?", "slide\\s?decks?", "reports?", "letters?", "invoices?", "cvs?", "resumes?", "essays?"]
    },
    "answers": ["files.delete", "files.undelete"],
    "steps": [
      {
        "intent": "file_delete",
        "when": ["no_attachments"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b"
        ],
        "find": ["^\\W*<<polite>><<del>>\\s+(?P<which>[^\\n]{1,300}?)\\W*$"],
        "tool": "files.delete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be deleted",
        "rank": 270
      },
      {
        "intent": "file_back",
        "find": [
          "\\b(?:restore|undelete|recover|bring\\s+back|get\\s+back|put\\s+back)\\s+(?P<which>[^\\n]{1,300}?)\\W*$"
        ],
        "tool": "files.undelete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "look in the recycle bin",
        "rank": 271
      },
      {
        "intent": "files",
        "when": ["no_attachments"],
        "unless_planned": ["files.delete", "files.undelete"],
        "tool": "files.search",
        "args": {"query": "{{request|cut:500}}"},
        "why": "find the file",
        "rank": 280
      }
    ],
    "labels": {
      "files.undelete": "Looking in the recycle bin…",
      "files.search": "Searching your files for “{query}”…",
      "files.list": "Listing your files…",
      "files.request_access": "Asking you to confirm the file (preview dialog)…",
      "files.read": "Reading the file…",
      "files.create": "Saving “{name}”…",
      "files.write": "Saving the new version…",
      "files.delete": "Looking for what should be deleted…",
      "files.move": "Moving the file to {folder}…",
      "files.rename": "Renaming the file to “{name}”…",
      "files.versions": "Reading the version history…",
      "files.restore": "Restoring version {version_no}…"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "action": {
        "type": "string",
        "description": "What to do",
        "enum": [
          "find",
          "list",
          "open",
          "read",
          "create",
          "edit",
          "move",
          "rename",
          "delete",
          "versions",
          "restore"
        ]
      },
      "query": {
        "type": "string",
        "description": "Words that describe the file",
        "minLength": 1,
        "maxLength": 500
      },
      "category": {
        "type": "string",
        "description": "File category",
        "enum": [
          "images",
          "documents",
          "spreadsheets",
          "presentations",
          "pdfs",
          "music",
          "videos",
          "code",
          "archives",
          "text",
          "other"
        ]
      },
      "folder": {
        "type": "string",
        "description": "Folder, e.g. documents or projects/site",
        "minLength": 1,
        "maxLength": 400
      },
      "file_id": {
        "type": "integer",
        "description": "File id",
        "minimum": 1
      },
      "purpose": {
        "type": "string",
        "description": "Why the AI needs the file (shown in the preview dialog)",
        "minLength": 3,
        "maxLength": 300
      },
      "name": {
        "type": "string",
        "description": "File name (create / rename)",
        "minLength": 1,
        "maxLength": 200
      },
      "content": {
        "type": "string",
        "description": "Full text content (create / edit)",
        "maxLength": 100000
      },
      "done": {
        "type": "boolean",
        "description": "true only when the content is complete (all-or-nothing save)"
      },
      "note": {
        "type": "string",
        "description": "Version note",
        "minLength": 1,
        "maxLength": 300
      },
      "reason": {
        "type": "string",
        "description": "Why the file should be deleted",
        "minLength": 1,
        "maxLength": 300
      },
      "version_no": {
        "type": "integer",
        "description": "Version to restore",
        "minimum": 1
      },
      "offset": {
        "type": "integer",
        "description": "Start offset",
        "minimum": 0
      },
      "limit": {
        "type": "integer",
        "description": "How many results",
        "minimum": 1,
        "maximum": 25
      },
      "max_chars": {
        "type": "integer",
        "description": "Characters to read",
        "minimum": 200,
        "maximum": 20000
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
    "files.search",
    "files.list",
    "files.request_access",
    "files.read",
    "files.create",
    "files.write",
    "files.move",
    "files.rename",
    "files.delete",
    "files.versions",
    "files.restore"
  ],
  "procedure": [
    {
      "id": "find",
      "title": "Search the workspace for the file",
      "tool": "files.search",
      "args": {
        "query": "{{input.query}}",
        "category": "{{input.category}}",
        "limit": "{{input.limit}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "find"
      }
    },
    {
      "id": "list",
      "title": "List the folder",
      "tool": "files.list",
      "args": {
        "folder": "{{input.folder}}",
        "offset": "{{input.offset}}",
        "limit": "{{input.limit}}"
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
      "id": "open",
      "title": "Show the preview dialog and ask to confirm the file",
      "tool": "files.request_access",
      "args": {
        "query": "{{input.query}}",
        "file_id": "{{input.file_id}}",
        "purpose": "{{input.purpose|default:\"read the file you asked about\"}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "open"
      }
    },
    {
      "id": "read",
      "title": "Read the granted file",
      "tool": "files.read",
      "args": {
        "file_id": "{{input.file_id}}",
        "offset": "{{input.offset}}",
        "max_chars": "{{input.max_chars}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "read"
      }
    },
    {
      "id": "create",
      "title": "Create the file (only when complete)",
      "tool": "files.create",
      "args": {
        "name": "{{input.name}}",
        "content": "{{input.content}}",
        "done": "{{input.done|default:false}}",
        "folder": "{{input.folder}}",
        "category": "{{input.category}}",
        "note": "{{input.note}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "create"
      }
    },
    {
      "id": "edit",
      "title": "Save the new version (only when complete)",
      "tool": "files.write",
      "args": {
        "file_id": "{{input.file_id}}",
        "content": "{{input.content}}",
        "done": "{{input.done|default:false}}",
        "note": "{{input.note}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "edit"
      }
    },
    {
      "id": "move",
      "title": "Move the file",
      "tool": "files.move",
      "args": {
        "file_id": "{{input.file_id}}",
        "folder": "{{input.folder}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "move"
      }
    },
    {
      "id": "rename",
      "title": "Rename the file",
      "tool": "files.rename",
      "args": {
        "file_id": "{{input.file_id}}",
        "name": "{{input.name}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "rename"
      }
    },
    {
      "id": "delete",
      "title": "Move the file to the recycle bin (asks for approval)",
      "tool": "files.delete",
      "args": {
        "file_id": "{{input.file_id}}",
        "reason": "{{input.reason}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "delete"
      }
    },
    {
      "id": "versions",
      "title": "Show the version history",
      "tool": "files.versions",
      "args": {
        "file_id": "{{input.file_id}}",
        "limit": "{{input.limit}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "versions"
      }
    },
    {
      "id": "restore",
      "title": "Restore the version (asks for approval)",
      "tool": "files.restore",
      "args": {
        "file_id": "{{input.file_id}}",
        "version_no": "{{input.version_no}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.action",
        "op": "eq",
        "value": "restore"
      }
    }
  ],
  "handler": "builtin:file-manager",
  "safety": {
    "risk": "medium",
    "confirm_actions": [
      "files.delete",
      "files.restore"
    ],
    "requires_password": false,
    "boundaries": [
      "The AI reads or edits a file only after you confirm the right file in the preview dialog (files attached to the chat count as confirmed).",
      "Saves are all-or-nothing: a new version is written only when the content is complete (done=true).",
      "Deleting (to the recycle bin) and restoring a version always ask for your approval.",
      "Nothing leaves the workspace folder boundary."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 300,
    "max_steps": 11,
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
      "prompt": "Find the invoice from March",
      "expected": "Searches the workspace and shows the matches",
      "inputs": {
        "action": "find",
        "query": "invoice March",
        "category": "pdfs"
      }
    },
    {
      "prompt": "List my documents folder",
      "expected": "Lists the files in documents",
      "inputs": {
        "action": "list",
        "folder": "documents"
      }
    },
    {
      "prompt": "Open my CV so you can improve it",
      "expected": "Asks you to confirm the CV in the preview dialog",
      "inputs": {
        "action": "open",
        "query": "CV",
        "purpose": "improve the wording"
      }
    },
    {
      "prompt": "Create a shopping list note",
      "expected": "Creates the file in one complete save",
      "inputs": {
        "action": "create",
        "name": "shopping-list.txt",
        "content": "milk, eggs, bread",
        "done": true
      }
    },
    {
      "prompt": "Rename file 12 to final-report.pdf",
      "expected": "Renames the file",
      "inputs": {
        "action": "rename",
        "file_id": 12,
        "name": "final-report.pdf"
      }
    },
    {
      "prompt": "Delete file 12",
      "expected": "Asks for approval, then moves it to the recycle bin",
      "inputs": {
        "action": "delete",
        "file_id": 12,
        "reason": "duplicate"
      }
    },
    {
      "prompt": "Restore version 2 of file 12",
      "expected": "Asks for approval, then restores it",
      "inputs": {
        "action": "restore",
        "file_id": 12,
        "version_no": 2
      }
    }
  ],
  "disclaimer": "File operations stay inside the workspace folder. Deletions go to the recycle bin and always ask first."
}
---
# File manager

## What it is

Simple file functions for the AI and for you: find, list, open (with a preview confirmation), read, create, edit, move, rename, version history, delete and restore. Files live in category folders (images, documents, spreadsheets…) and every save keeps a timestamped version.

## When to use

Use it whenever you ask to find, list, open, read, write, move, rename, delete or restore a file, or when the AI needs one of your files to answer.

## How to use

Say what you need: "find the March invoice", "open my CV", "rename file 12", "delete the file budget.xlsx", "delete all PDFs from last week". Opening shows a dialog with a preview - choose Yes to let the AI read and edit it in this chat. Edits are saved as a new version only when they are complete. Deleting and restoring an older version show an approval dialog first: it lists every file that would go, with a tick each. "Bring it back" gets deleted files out of the recycle bin again, also songs, pictures and videos.

## Safety & limits

- Preview confirmation before any AI access.
- All-or-nothing saves (done=true).
- Delete and restore always need approval; deletes go to the recycle bin.
- Workspace folder boundary is enforced for every path.

## Examples

- "Find the invoice from March"
- "List my documents folder"
- "Open my CV so you can improve it" → preview dialog first
- "Create a shopping list note"
- "Rename file 12"
- "Delete file 12" → approval
- "Restore the file I deleted" → back from the recycle bin
- "Restore version 2 of file 12" → approval
