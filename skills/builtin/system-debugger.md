---json
{
  "schema_version": "1.0",
  "name": "system-debugger",
  "version": "1.1.0",
  "title": "System debugger",
  "summary": "Debugs Elvin Ace and your projects - system status, past error lessons, vulnerability scans and bug hunts - with critical boundaries: deletes and posts always need confirmation.",
  "description": "The system debugger investigates problems: it reads the live system status (queue, models, GPU owner, latency), recalls lessons from past AI mistakes stored in memory, scans a project for vulnerable dependencies and runs a bug hunt. It can run a diagnostic command in a project only after you approve it. Its critical boundaries are strict: it never deletes anything and never posts anywhere on its own; any delete or social/GitHub post needs your explicit confirmation.",
  "category": "system",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "intents": [
      {
        "intent": "system",
        "about": "the state of the app: errors, logs, crashes and speed",
        "rank": 170,
        "patterns": [
          "\\b(?:system\\s+status|debug|error\\s+logs?|logs|crash(?:ed|es)?|latency|health\\s+check|gpu|cpu\\s+usage)\\b"
        ],
        "examples": ["check the error logs"],
        "tools": [
          "system.status", "files.search", "system.diagnose", "system.gpu", "system.devices", "system.connections",
          "system.troubleshoot"
        ]
      },
      {
        "intent": "diagnose",
        "about": "why this computer is busy, what uses the GPU, connected devices, connections",
        "rank": 400,
        "patterns": [
          "\\b(?:why|what|is|how)\\b[^.?!\\n]{0,30}\\b(?:my|this|the|our)\\s+(?:pc|computer|machine|system|cpu|processor|server|laptop|desktop)\\b[^.?!\\n]{0,30}\\b(?:busy|slow\\w*|sluggish|lag\\w*|overloaded|hot|loud|stuck|freez\\w*|frozen|hang\\w*)\\b",
          "\\bwhat(?:'s|\\s+is)\\s+(?:my|this|the|our)\\s+(?:pc|computer|machine|system|cpu|processor|server|laptop|desktop)\\s+doing\\b",
          "\\bwhy\\s+(?:is|are)\\s+(?:my|this|the|our)\\s+(?:pc|computer|machine|system|cpu|processor|server|laptop|desktop)\\b[^.?!\\n]{0,20}\\b(?:busy|slow\\w*|at\\s+100)",
          "^\\s*(?:hey\\s+elvin[\\s,]+)?why\\s+(?:is|are)\\s+(?:it|elvin|you|everything|the\\s+app)\\s+(?:so\\s+|this\\s+|still\\s+)?(?:busy|slow|sluggish|laggy|overloaded)(?:\\s+(?:right\\s+now|today|now))?\\s*[?.!]*\\s*$",
          "\\b(?:who|what|which\\s+\\w+)(?:'s|\\s+is|\\s+are|\\s+apps?|\\s+programs?|\\s+process(?:es)?)?\\s+(?:is\\s+|are\\s+)?(?:us(?:es|ing)|hogging|eating|taking|occupying|on)\\s+(?:up\\s+)?(?:all\\s+)?(?:of\\s+)?(?:my|the|this|our)\\s+(?:gpu|v-?ram|graphics\\s+card|video\\s+memory|cpu|processor|ram|memory|disk)\\b",
          "\\b(?:gpu|v-?ram|cpu|ram)\\s+(?:usage|utili[sz]ation|load)\\b",
          "\\b(?:is|how)\\b[^.?!\\n]{0,12}\\b(?:my|the)\\s+gpu\\s+(?:busy|full|free|in\\s+use|doing)\\b",
          "\\b(?:which|what|top)\\s+(?:processes|programs|apps)\\s+(?:are\\s+)?(?:running|us(?:e|ing)|eat\\w*|hog\\w*)\\b",
          "\\bhow\\s+many\\s+(?:[\\w-]+\\s+){0,2}(?:devices?|browsers?|agents?|computers?|phones?)\\b[^.?!\\n]{0,30}\\b(?:connected|online|paired|(?:signed|logged)\\s+in|active|linked)\\b",
          "^\\s*how\\s+many\\s+devices(?:\\s+(?:are\\s+there|do\\s+i\\s+have))?\\s*[?.!]*\\s*$",
          "\\b(?:which|what)\\s+(?:devices?|browsers?)\\s+(?:is|are)\\s+(?:connected|online|paired|(?:signed|logged)\\s+in)\\b",
          "\\b(?:can'?t|cannot|can\\s+not|unable\\s+to|doesn'?t|won'?t|not)\\s+(?:(?:i|we|you|elvin|it)\\s+)?(?:reach\\w*|connect\\w*)\\s+(?:to\\s+)?(?:(?:my|the|our)\\s+)?(?:connections?|connectivity|internet|network|wi-?fi|dns|(?:ai\\s+)?gateway|ai\\s+server|database|postgres\\w*|redis|clamav|virus\\s+scanner|docker|model\\s+(?:runner|servers?)|embeddings?|reranker|gemma|device\\s+agents?|elvin'?s?\\s+agent|agent)(?![-\\s]+(?:compose|schemas?|tables?|quer(?:y|ies)|code|files?|design|diagram|scripts?|class(?:es)?|functions?|strings?|between|layers?|in\\s+(?:my|the|this)\\s+(?!house|home|office))\\b)\\b",
          "\\b(?:connections?|connectivity|internet|network|wi-?fi|dns|(?:ai\\s+)?gateway|ai\\s+server|database|postgres\\w*|redis|clamav|virus\\s+scanner|docker|model\\s+(?:runner|servers?)|embeddings?|reranker|gemma|device\\s+agents?|elvin'?s?\\s+agent|agent)(?![-\\s]+(?:compose|schemas?|tables?|quer(?:y|ies)|code|files?|design|diagram|scripts?|class(?:es)?|functions?|strings?|between|layers?|in\\s+(?:my|the|this)\\s+(?!house|home|office))\\b)\\s+(?:is\\s+|are\\s+|seems?\\s+)?(?:down|offline|unreachable|not\\s+(?:answering|responding|working|reachable|connected)|broken|disconnected)\\b",
          "\\b(?:fix|repair|troubleshoot|diagnose|check|test|reconnect)\\s+(?:(?:my|the|our|all|elvin'?s?|your)\\s+)?(?:[\\w-]+\\s+){0,2}(?:connections?|connectivity|internet|network|wi-?fi|dns|(?:ai\\s+)?gateway|ai\\s+server|database|postgres\\w*|redis|clamav|virus\\s+scanner|docker|model\\s+(?:runner|servers?)|embeddings?|reranker|gemma|device\\s+agents?|elvin'?s?\\s+agent|agent)(?![-\\s]+(?:compose|schemas?|tables?|quer(?:y|ies)|code|files?|design|diagram|scripts?|class(?:es)?|functions?|strings?|between|layers?|in\\s+(?:my|the|this)\\s+(?!house|home|office))\\b)\\b",
          "\\btroubleshoot\\b", "\\bsystem\\s+(?:status|diagnos\\w+|report|health)\\b",
          "^\\s*(?:elvin\\s+)?--system\\b"
        ],
        "examples": ["why is my PC so slow?", "who is using my GPU?", "fix my internet connection"],
        "tools": ["system.diagnose", "system.gpu", "system.devices", "system.connections", "system.troubleshoot"],
        "request": "always",
        "direct": {
          "with": ["system", "device", "network", "web"],
          "unless": [
            "\\b(?:laptop|notebook|macbook|phone|tablet|ipad|iphone|android|other|remote|work)\\b",
            "\\b(?:search|google|look\\s+up|browse|web\\s*(?:sites?|pages?))\\b|https?://"
          ]
        }
      }
    ],
    "steps": [
      {"intent": "diagnose", "plan": "system_reports", "rank": 210},
      {
        "intent": "system",
        "without": ["diagnose"],
        "tool": "system.status",
        "args": {},
        "why": "check the system status",
        "rank": 240
      }
    ],
    "labels": {
      "system.status": "Checking the system status…",
      "system.diagnose": "Looking at what keeps this PC busy…",
      "system.gpu": "Checking who uses the GPU…",
      "system.devices": "Counting your devices…",
      "system.connections": "Checking every connection…",
      "system.troubleshoot": "Troubleshooting the connections…"
    },
    "full_results": ["system.diagnose", "system.gpu", "system.devices", "system.connections", "system.troubleshoot"],
    "phrases": {
      "gpu": "\\b(?:gpus?|v-?ram|graphics?(?:\\s+card)?|video\\s+(?:card|memory)|cuda|vulkan)\\b(?:\\s+memory)?",
      "devices": "\\b(?:devices?|browsers?|agents?|phones?|tablets?|logins?|(?:signed|logged)\\s+in|sessions?)\\b",
      "connections": "\\b(?:connections?|connectivity|connect(?:ing)?|disconnect\\w*|internet|offline|dns|wi-?fi|network|gateway|ai\\s+server|redis|postgres\\w*|database|clamav|virus\\s+scanner|docker|model\\s+runner|model\\s+servers?|reranker|embeddings?|reach\\w*|unreachable|services?|not\\s+(?:answering|responding|working)|(?:is|are|went|keeps?\\s+going)\\s+down)\\b",
      "connected": "\\b(?:is|are|am|was|were|get|got|stay)\\s+(?:\\w+\\s+){0,2}connected\\b",
      "busy": "\\b(?:busy|slow\\w*|sluggish|lag\\w*|overload\\w*|cpu|processors?|load|ram|memory|disks?|drives?|process(?:es)?|programs?|hot|fans?|loud|freez\\w*|frozen|stuck|hang\\w*|performance|page\\s*file|swap|threads?|uptime|kernel|interrupts?|jobs?|tasks?)\\b",
      "busy_besides_gpu": "\\b(?:cpu|processor|ram|memory|disks?|slow\\w*|pc|computer)\\b",
      "repair": "\\b(?:fix|repair|trouble\\s*-?shoot\\w*|reconnect\\w*|heal|try\\s+(?:it\\s+)?again|retry|restore)\\b",
      "everything": "\\b(?:status|overview|health|everything|summary|report|diagnos\\w*|check)\\b",
      "terminal_prefix": "^\\s*(?:elvin\\s+)?--system\\b",
      "deleting": "\\b(delete|remove|erase|wipe|clean\\s*up|clear|purge|uninstall|format)\\b",
      "posting": "\\b(post|tweet|publish|share|upload|send)\\b.*\\b(twitter|x\\.com|facebook|instagram|linkedin|reddit|tiktok|whatsapp|telegram|discord|social)\\b",
      "stop_process": "\\b(?:kill|terminate|force[\\s-]?quit|force[\\s-]?close|end\\s+task(?:\\s+for)?)\\s+(?:the\\s+)?(?:process\\s+)?(?P<process>[\\w.+-][\\w .+-]{1,59}?)(?:\\s+process)?\\s*$",
      "about_a_device": "\\b(pc|computer|laptop|desktop|mac|macbook|device|screen|monitor|browser|window|fan|battery|wifi|bluetooth|keyboard|mouse|printer)\\b",
      "look_at_everything": "\\b(?:general|health|check|everything|debug|diagnos)",
      "look_at_logs": "\\b(?:log|logs|error|crash|crashed|freeze|frozen|slow|lag|bsod|blue screen|event)\\b",
      "look_at_screen": "\\b(?:screen|window|dialog|popup|pop-up|browser|page|tab|ui|display|message|shows?|showing|stuck|appears?|says?)\\b"
    }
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
  "handler": "builtin:system-debugger",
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
