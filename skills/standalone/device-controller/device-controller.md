---json
{
  "schema_version": "1.0",
  "name": "device-controller",
  "version": "1.9.0",
  "title": "Device controller",
  "summary": "Controls your computers (\"this device\" = the one you chat from): apps, websites, documents, ipconfig, clicks (by name or by looking at the screen with a grid), typing, Claude Code in VS Code, power.",
  "description": "The device controller works across up to 10 paired devices running different operating systems. It can launch apps and bring their window to the front, open links, play music on YouTube, show the network configuration (ipconfig, read-only), find text on a device screen with OCR and click or type there - only into the window you meant: if another app has the focus, nothing is typed - run tested step-by-step procedures (send a message to Claude Code in VS Code: it opens Claude Code's input box, types only your message, checks it and presses Enter after your approval), operate an app adaptively (it finds buttons and boxes by name with Windows UI Automation and OCR wherever they are; an icon without a name it finds by looking: a grid over a screenshot of the window shows it where to look, then it moves the cursor there, clicks and checks that something happened; it starts the app if needed, stays inside what you approved, and asks you to show the steps once when it cannot find something - it remembers them), open an existing document by its name, and instruct Claude Code on another machine (for example, from your phone to your PC). \"This device\", \"my pc\", \"here\" or \"localhost\" mean the device you are chatting from; for the PC that runs Elvin Ace it offers to pair this PC first, which needs your approval. Browser sessions and tabs are not devices. Shutting down, restarting, instructing Claude Code and blocking a device from the app are powerful actions: each one asks for your approval, and power actions also need your password.",
  "category": "devices",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "device",
      "laptop",
      "pc",
      "phone",
      "launch app",
      "shut down",
      "restart",
      "claude code",
      "play on",
      "youtube",
      "ipconfig",
      "this device",
      "vs code",
      "focus window",
      "open website",
      "open document",
      "click on",
      "mouse"
    ],
    "patterns": [
      "\\b(?:shut\\s*down|restart|reboot|launch|open)\\b.{0,30}\\b(?:my\\s+)?(?:pc|laptop|computer|phone|tablet)\\b"
    ],
    "intents": [
      "device",
      "media_play"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "task": {
        "type": "string",
        "description": "What to do",
        "enum": [
          "list",
          "launch",
          "open_url",
          "play_youtube",
          "click_text",
          "type",
          "claude_code",
          "recipe",
          "focus",
          "power",
          "block"
        ]
      },
      "device": {
        "type": "string",
        "description": "Device name or id",
        "minLength": 1,
        "maxLength": 120
      },
      "app": {
        "type": "string",
        "description": "App to launch",
        "minLength": 1,
        "maxLength": 200
      },
      "url": {
        "type": "string",
        "description": "Link to open",
        "minLength": 8,
        "maxLength": 2000
      },
      "text": {
        "type": "string",
        "description": "Text to find, type or search for",
        "minLength": 1,
        "maxLength": 2000
      },
      "recipe": {
        "type": "string",
        "description": "Tested procedure id (training/recipes), e.g. vscode-claude-code-send",
        "minLength": 3,
        "maxLength": 64
      },
      "folder": {
        "type": "string",
        "description": "Project folder for Claude Code",
        "minLength": 1,
        "maxLength": 400
      },
      "instruction": {
        "type": "string",
        "description": "Instruction for Claude Code",
        "minLength": 3,
        "maxLength": 4000
      },
      "power_action": {
        "type": "string",
        "description": "Power action",
        "enum": [
          "shutdown",
          "restart",
          "sleep",
          "lock"
        ]
      },
      "device_id": {
        "type": "integer",
        "description": "Device id to block",
        "minimum": 1
      }
    },
    "required": [
      "task"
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
    "device.list",
    "device.launch_app",
    "device.open_url",
    "device.click_text",
    "device.type",
    "device.focus_window",
    "device.run_recipe",
    "device.operate",
    "device.open_document",
    "device.click_on",
    "device.claude_code",
    "device.power",
    "device.block"
  ],
  "procedure": [
    {
      "id": "devices",
      "title": "Find the device",
      "tool": "device.list",
      "args": {},
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "launch",
      "title": "Launch the app",
      "tool": "device.launch_app",
      "args": {
        "device": "{{input.device}}",
        "app": "{{input.app}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "launch"
      }
    },
    {
      "id": "open",
      "title": "Open the link on the device",
      "tool": "device.open_url",
      "args": {
        "device": "{{input.device}}",
        "url": "{{input.url}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "open_url"
      }
    },
    {
      "id": "youtube",
      "title": "Play the music on YouTube",
      "tool": "device.open_url",
      "args": {
        "device": "{{input.device}}",
        "url": "https://www.youtube.com/results?search_query={{input.text|default:\"relaxing music\"|urlencode}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "play_youtube"
      }
    },
    {
      "id": "click",
      "title": "Find the text on screen (OCR) and click it",
      "tool": "device.click_text",
      "args": {
        "device": "{{input.device}}",
        "text": "{{input.text}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "click_text"
      }
    },
    {
      "id": "type",
      "title": "Type the text on the device",
      "tool": "device.type",
      "args": {
        "device": "{{input.device}}",
        "text": "{{input.text}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "type"
      }
    },
    {
      "id": "focus",
      "title": "Bring the app's window to the front",
      "tool": "device.focus_window",
      "args": {
        "device": "{{input.device}}",
        "app": "{{input.app}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "focus"
      }
    },
    {
      "id": "recipe",
      "title": "Run a tested procedure step by step (asks first when it sends something)",
      "tool": "device.run_recipe",
      "args": {
        "recipe": "{{input.recipe}}",
        "inputs": {
          "message": "{{input.text}}"
        },
        "device": "{{input.device}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "recipe"
      }
    },
    {
      "id": "claude",
      "title": "Instruct Claude Code on the device (needs approval)",
      "tool": "device.claude_code",
      "args": {
        "device": "{{input.device}}",
        "folder": "{{input.folder}}",
        "instruction": "{{input.instruction}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "claude_code"
      }
    },
    {
      "id": "power",
      "title": "Power action (needs approval + password)",
      "tool": "device.power",
      "args": {
        "device": "{{input.device}}",
        "action": "{{input.power_action}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "power"
      }
    },
    {
      "id": "block",
      "title": "Block the device from the app (needs approval)",
      "tool": "device.block",
      "args": {
        "device_id": "{{input.device_id}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "block"
      }
    }
  ],
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "device.claude_code",
      "device.power",
      "device.block",
      "device.run_recipe",
      "device.operate",
      "device.click_on"
    ],
    "requires_password": true,
    "boundaries": [
      "Shutdown, restart, Claude Code instructions and blocking a device always ask for approval; power actions also need your password.",
      "Only devices you paired (max 10) can be controlled, and only allow-listed commands run.",
      "Typing and clicking happen only where OCR found the requested text on the screen.",
      "Typing, keys and clicks name the window they are meant for: when another app has the focus the device refuses and nothing is typed.",
      "A tested procedure that sends something or instructs an AI agent (Claude Code) shows the exact text and asks before it starts.",
      "Adaptive app control asks first and stays in scope: that app's window only, exactly the approved text, Enter only when approved, at most a few steps; steps you teach it are stored encrypted and shown in every approval.",
      "A click by position (found by looking at a screenshot) always asks first; it lands only inside that app's window, never on a Delete / Send / OK you did not name, and the marked screenshot shows where it clicked.",
      "It says directly what it cannot do: play games or react in real time, get past logins, CAPTCHAs or paywalls, control devices without the Elvin agent (phones, TVs, consoles), delete files or drives on a computer."
    ],
    "network": "local"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 12,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "devices"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Open Spotify on my laptop",
      "expected": "Finds the laptop and launches Spotify",
      "inputs": {
        "task": "launch",
        "device": "laptop",
        "app": "Spotify"
      }
    },
    {
      "prompt": "Play lo-fi music on YouTube on my PC",
      "expected": "Opens a YouTube search on the PC",
      "inputs": {
        "task": "play_youtube",
        "device": "pc",
        "text": "lofi hip hop"
      }
    },
    {
      "prompt": "Tell Claude Code on my desktop to add tests to the api project",
      "expected": "Asks for approval, then sends the instruction",
      "inputs": {
        "task": "claude_code",
        "device": "desktop",
        "folder": "projects/api",
        "instruction": "Add unit tests for the auth module"
      }
    },
    {
      "prompt": "Say hi to Claude Code in VS Code on this PC",
      "expected": "Asks for approval showing the message \"hi\", then focuses VS Code, opens Claude Code's input box, types hi, checks it and presses Enter",
      "inputs": {
        "task": "recipe",
        "device": "this device",
        "recipe": "vscode-claude-code-send",
        "text": "hi"
      }
    },
    {
      "prompt": "Open ipconfig on this device",
      "expected": "Shows the network configuration of the device you chat from (read-only); this PC is paired first, after your approval",
      "inputs": {
        "task": "launch",
        "device": "this device",
        "app": "ipconfig"
      }
    },
    {
      "prompt": "Shut down the gaming PC",
      "expected": "Asks for approval and your password, then shuts it down",
      "inputs": {
        "task": "power",
        "device": "gaming-pc",
        "power_action": "shutdown"
      }
    },
    {
      "prompt": "Open YouTube",
      "expected": "Opens youtube.com in the default browser of the PC you chat from and says so",
      "inputs": {
        "task": "open_url",
        "device": "this device",
        "url": "https://www.youtube.com/"
      }
    },
    {
      "prompt": "Play Elden Ring for me",
      "expected": "Says directly that it cannot play games (they need fast reactions), and offers to open the game or Steam",
      "inputs": {
        "task": "launch",
        "device": "this device",
        "app": "Steam"
      }
    }
  ],
  "disclaimer": "Remote control acts on real devices. Power actions, Claude Code instructions and blocking always ask first; power actions also need your password."
}
---
# Device controller

## What it is

A remote control for your paired computers (Windows, macOS, Linux). It finds where to click and type by the names of things (Windows UI Automation), by reading the screen (OCR) and, for an icon without a name, by looking at a screenshot of the window with a grid over it.

## When to use

Use it to launch an app, open a website or a document, write a document in Word, play music on YouTube, click or type something on its screen, open or instruct Claude Code in VS Code, power it off or restart it, or block a device from using the app.

## What it can do

| You say | What happens |
|---|---|
| "Open Claude Code" | VS Code comes to the front (started if needed) and the Claude Code panel opens; nothing is typed |
| "Say hi to Claude Code", "tell Claude Code to …" | approval with the exact message, then it is typed, checked and sent |
| "Open YouTube", "open github.com in my browser", "open the … website" | opens in the default browser of the PC |
| "Open Notepad", "open Steam" | starts the app and brings it to the front |
| "Open the document Budget 2026" | one of this app's documents, else a file in Documents, Desktop or Downloads |
| "Create a document about tea" | written in this app's Office; "… in Word on my PC" types it into a new Word page after your approval (it is not saved until you save it) |
| "Click the gear icon in Spotify" | approval, then the cursor goes there and clicks; a picture shows where. Not found: say the grid cell ("it is in D3") |

## When an app changes

Procedures and the steps you teach say **what** is needed ("the box where a message to Claude is typed"), not where it is. Every run looks for it again: by its known names, then - if it was renamed or moved - the control that clearly does that job now (never a Delete, Send or OK), and last by looking at the window. What worked is remembered for that computer, and the reply tells you what changed. Keyboard shortcuts are only tried first; one that stopped working is skipped. If it is not clear which control is meant, nothing is clicked and you are asked to show the steps.

## Later: scheduled remote control

Everything above also works with a time, on every paired computer: "at 5 pm open Notepad on my laptop and type hello", "in 10 minutes tell Claude Code to run the tests".

- The approval comes **when you schedule it** and names the computer, the app, the exact text and whether Enter is pressed. At its time it runs exactly that without asking again; if anything differs, it is refused.
- The computer must be on, connected and **unlocked** then. Offline: it is tried again a few times.
- A time inside quotation marks is part of the text.

## What it cannot do

It says so directly, with the reason and what it can do instead:

- **Play games** or anything that needs fast reactions (aiming, driving, quick clicking): each step is a picture, a decision and one click, several seconds apart. It can open the game or Steam and look up a guide.
- **Get past logins, CAPTCHAs or paywalls**, or guess passwords. You sign in or solve it; it carries on afterwards.
- **Control devices without the Elvin agent**: phones, tablets, TVs, consoles, smart-home devices.
- **Delete files, format drives, edit the registry or switch off protection** on a computer: the agent has no such commands.
- **Anything the computer's own policy blocks** (`policy.json`): terminals, power actions and headless Claude Code are off until its owner allows them.

## How to use

Name the device and the task ("open Spotify on the gaming PC", "shut down the gaming PC", "say hi to Claude Code in VS Code on this PC"). "This device", "my pc", "this computer", "here" and "localhost" mean the device you are chatting from: the PC Elvin Ace runs on when your browser runs there (Elvin offers "Pair this PC so Elvin can control it" first - nothing is paired without your approval), else the paired computer at your browser's address, else the only online one. Phones and browser tabs are not devices. "ipconfig", "my ip" or "network adapters" show the network configuration read-only. Progress shows in the terminal ("Connecting to device …"). Risky tasks show an approval dialog on every device.

## Safety & limits

- Approval for Claude Code, power and blocking; password for power.
- Typing only into the window it was meant for (the device names the window that really has the focus otherwise).
- A click by position always asks first, stays inside that app's window and is checked on a second picture.
- Tested procedures (training/recipes) check every step; one that messages Claude Code asks first, showing the exact message.
- Pairing this PC always asks first; its own policy keeps power, Claude Code and stopping processes off.
- Network info is read-only (a fixed ipconfig / ip addr command); a visible console window needs your approval.
- Allow-listed commands only.
- 20 device commands per minute at most.
- Max 10 paired devices.

## Examples

- "Open Spotify on my laptop"
- "Open ipconfig on this device" → network info (pairs this PC first, after your approval)
- "Play lo-fi on YouTube on my PC"
- "Tell Claude Code on my desktop to add tests" → approval
- "Say hi to Claude Code in VS Code on this PC" → approval showing "hi", then the tested procedure
- "Shut down the gaming PC" → approval + password
