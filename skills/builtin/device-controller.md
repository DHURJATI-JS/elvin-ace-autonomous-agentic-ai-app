---json
{
  "schema_version": "1.0",
  "name": "device-controller",
  "version": "1.9.0",
  "title": "Device controller",
  "summary": "Controls your computers (\"this device\" = the one you chat from): apps, websites, documents, ipconfig, clicks (by name or by looking at the screen with a grid), typing, Claude Code in VS Code, power.",
  "description": "The device controller works across up to 10 paired devices running different operating systems. It can launch apps and bring their window to the front, open links, play music on YouTube, show the network configuration (ipconfig, read-only), find text on a device screen with OCR and click or type there - only into the window you meant: if another app has the focus, nothing is typed - run tested step-by-step procedures (send a message to Claude Code in VS Code: it opens Claude Code's input box, types only your message, checks it and presses Enter after your approval), operate an app adaptively (it finds buttons and boxes by name with Windows UI Automation and OCR wherever they are; an icon without a name it finds by looking: a grid over a screenshot of the window shows it where to look, then it moves the cursor there, clicks and checks that something happened; it starts the app if needed, stays inside what you approved, and asks you to show the steps once when it cannot find something - it remembers them), open an existing document by its name, and instruct Claude Code on another machine (for example, from your phone to your PC). \"This device\", \"my pc\", \"here\" or \"localhost\" mean the device you are chatting from; for the PC that runs Elvin Ace it offers to pair this PC first, which needs your approval. Browser sessions and tabs are not devices. Shutting down, restarting, instructing Claude Code and blocking a device from the app are powerful actions: each one asks for your approval, and power actions also need your password.",
  "category": "devices",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "words": {
      "start": [
        "^\\s*(?:(?:hey|hi|ok(?:ay)?)\\s+(?:elvin|ace)[\\s,!.]+|elvin[\\s,:]+)?(?:please\\s+|pls\\s+)?(?:(?:can|could|would|will)\\s+you\\s+(?:please\\s+)?|i\\s+(?:want|need|would\\s+like)\\s+you\\s+to\\s+|i'?d\\s+like\\s+you\\s+to\\s+|go\\s+ahead\\s+and\\s+)?(?:help\\s+me\\s+)?(?:please\\s+)?"
      ],
      "get_past": [
        "(?:solve|bypass|by-pass|get\\s+(?:past|around|through|me\\s+(?:past|around|into))|skip|defeat|crack|break|beat|circumvent|hack|evade|guess|brute[\\s-]?force|remove)"
      ],
      "not_playing": [
        "music", "songs?", "track", "album", "playlist", "artist", "radio", "podcast", "videos?", "movie", "film",
        "trailer", "teaser", "soundtrack", "ost", "theme", "lo-?fi", "clips?", "episode", "youtube", "spotify",
        "netflix", "twitch", "audio", "sounds?", "walkthrough", "gameplay", "stream", "guide", "chess", "checkers",
        "sudoku", "trivia", "quiz", "hangman", "tic[\\s-]?tac[\\s-]?toe", "20\\s+questions", "riddles?",
        "word\\s+game", "text\\s+(?:game|adventure)", "role-?play", "with\\s+me", "against\\s+me"
      ],
      "games": [
        "elden\\s+ring", "dark\\s+souls", "sekiro", "bloodborne", "valorant", "counter[\\s-]?strike", "cs\\s?:?\\s?go",
        "cs2", "fortnite", "minecraft", "roblox", "gta(?:\\s+(?:v|vi|5|6|online))?", "grand\\s+theft\\s+auto",
        "call\\s+of\\s+duty", "warzone", "apex\\s+legends", "league\\s+of\\s+legends", "dota(?:\\s+2)?", "overwatch",
        "rocket\\s+league", "fifa", "ea\\s+fc", "ea\\s+sports\\s+fc", "nba\\s+2k", "cyberpunk(?:\\s+2077)?",
        "the\\s+witcher", "witcher\\s+3", "skyrim", "fallout", "starfield", "baldur'?s\\s+gate", "hogwarts\\s+legacy",
        "red\\s+dead", "rdr2", "genshin(?:\\s+impact)?", "honkai", "world\\s+of\\s+warcraft", "wow\\s+classic",
        "diablo", "path\\s+of\\s+exile", "lost\\s+ark", "final\\s+fantasy", "zelda", "super\\s+mario", "mario\\s+kart",
        "pokemon", "pok\\u00e9mon", "hollow\\s+knight", "silksong", "terraria", "stardew\\s+valley", "among\\s+us",
        "fall\\s+guys", "pubg", "rainbow\\s+six", "battlefield", "halo", "destiny\\s+2", "doom", "resident\\s+evil",
        "god\\s+of\\s+war", "spider-?man\\s+2", "assassin'?s\\s+creed", "far\\s+cry", "civilization", "factorio",
        "rimworld", "the\\s+sims", "helldivers", "palworld", "hades", "street\\s+fighter", "tekken",
        "mortal\\s+kombat", "forza", "gran\\s+turismo", "euro\\s+truck", "flight\\s+simulator",
        "clash\\s+(?:of\\s+clans|royale)", "brawl\\s+stars", "candy\\s+crush", "escape\\s+from\\s+tarkov",
        "rust\\s+server", "dead\\s+by\\s+daylight", "black\\s+myth", "wukong"
      ],
      "open": ["open(?:\\s+up)?", "launch", "start(?:\\s+up)?", "load", "fire\\s+up", "bring\\s+up", "pull\\s+up"],
      "visit": ["go\\s+to", "visit", "navigate\\s+to", "browse\\s+to", "take\\s+me\\s+to"],
      "device_noun": [
        "pc", "computer", "laptop", "desktop", "machine", "mac", "macbook", "imac", "workstation", "notebook",
        "server", "device", "system", "rig"
      ],
      "doc_noun": [
        "(?:word\\s+|pdf\\s+|office\\s+|google\\s+|text\\s+|excel\\s+|powerpoint\\s+)?(?:document|doc|file|spread\\s*sheet|sheet|presentation|slide\\s*deck|pdf|report|letter|essay|memo|resume|cv)"
      ],
      "browser_names": ["microsoft\\s+edge", "google\\s+chrome", "firefox", "vivaldi", "chrome", "safari", "brave", "opera", "edge"],
      "editor_names": ["libreoffice\\s+writer", "microsoft\\s+word", "libreoffice", "ms\\s+word", "notepad", "wordpad", "word"],
      "plain_apps": [
        "calendar", "clock", "explorer", "files", "mail", "maps", "messages", "music", "notes", "numbers", "pages",
        "photos", "preview", "settings", "signal", "store", "weather"
      ],
      "prose": [
        "a", "about", "account", "an", "backup", "call", "chat", "conversation", "door", "file", "files", "folder",
        "for", "from", "game", "issue", "it", "job", "link", "meeting", "music", "new", "of", "over", "playlist",
        "project", "scan", "server", "session", "some", "song", "tab", "task", "test", "that", "them", "ticket",
        "timer", "to", "video", "window", "with"
      ],
      "later_start": [
        "^\\s*(?:(?:hey|hi|ok(?:ay)?)\\s+(?:elvin|ace)[\\s,!.]+|elvin[\\s,:]+)?(?:please\\s+|pls\\s+|kindly\\s+)?(?:(?:can|could|would|will)\\s+you\\s+(?:please\\s+)?|i\\s+(?:want|need|would\\s+like|'d\\s+like)\\s+(?:you\\s+)?to\\s+|go\\s+ahead\\s+and\\s+)?(?:schedule\\s+(?:it\\s+|a\\s+task\\s+|an?\\s+action\\s+)?(?:to\\s+)?)?(?:please\\s+)?"
      ],
      "command_prose": [
        "a", "an", "and", "document", "e-mail", "email", "file", "files", "folder", "for", "game", "it", "link",
        "message", "music", "my", "of", "page", "playlist", "some", "song", "test", "tests", "that", "the", "this",
        "to", "users", "video", "website", "with"
      ],
      "app_words": [
        "brave", "browser", "calculator", "chrome", "discord", "edge", "excel", "explorer", "file explorer", "finder",
        "firefox", "google chrome", "mail", "notepad", "notes", "obsidian", "outlook", "paint", "powerpoint", "safari",
        "settings", "slack", "spotify", "steam", "teams", "telegram", "text editor", "textedit", "visual studio code",
        "vlc", "vs code", "vscode", "whatsapp", "word"
      ],
      "vague": [
        "a program", "an app", "anything", "app", "apps", "here", "it", "one", "program", "something",
        "something else", "stuff", "that", "the app", "the program", "them", "there", "thing", "things", "this"
      ]
    },
    "intents": [
      {
        "intent": "phone",
        "about": "an Android phone or tablet connected to a paired computer (adb): pages, apps, screenshots, taps and typing",
        "rank": 145,
        "patterns": [
          "\\b(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)\\b(?!\\s*(?:numbers?|no\\b|#|calls?|bills?|plans?|contracts?|compan(?:y|ies)|cases?|chargers?|cables?)\\b)",
          "\\bandroid\\s+(?:phone|tablet|device)s?\\b",
          "\\bphones?\\b[^.?!\\n]{0,30}\\b(?:connected|plugged\\s+in|paired|adb|usb\\s+debugging|wireless\\s+debugging)\\b"
        ],
        "unless": ["\\b(?:i\\s?phone|ipad|ios)\\b"],
        "request_if": [
          "\\b(?:screenshot|screen\\s+shot|capture)\\b",
          "\\b(?:battery|charge|charging|android\\s+version|screen\\s+size|model)\\b[^.?!\\n]{0,40}\\b(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)\\b",
          "\\b(?:which|what|any|list|show)\\b[^.?!\\n]{0,30}\\bphones?\\b[^.?!\\n]{0,30}\\b(?:connected|plugged\\s+in|paired|available|online)\\b"
        ],
        "instead_of": ["web", "browser"],
        "examples": ["open YouTube on my phone", "take a screenshot of my phone", "which phones are connected?"],
        "tools": ["phone.list", "phone.open_url", "phone.launch_app", "phone.screenshot", "phone.info", "phone.key",
                  "phone.tap", "phone.swipe", "phone.type"]
      },
      {
        "intent": "device",
        "about": "the user's computers: opening apps, typing, screenshots, shutting down",
        "rank": 150,
        "patterns": [
          "\\b(?:devices?|laptop|desktop|my\\s+pc|computer|phone(?!\\s*(?:numbers?|no\\b|#|calls?\\b))|tablet|shut\\s*down|power\\s+off|restart|reboot|claude\\s+code|this\\s+(?:pc|machine)|my\\s+machine|localhost)\\b",
          "\\blaunch\\b[^.?!\\n]{0,30}\\b(?:app|on\\s+my)\\b",
          "\\b(?:open|launch|start|run)\\b[^.?!\\n]{0,40}\\bhere\\s*[.!?]*$"
        ],
        "request_if": [
          "\\b(?:which|what|how\\s+many|list|any|are|is)\\b[^.?!\\n]{0,50}\\b(?:devices?|computers?|pcs?|laptops?|phones?)\\b[^.?!\\n]{0,40}\\b(?:connected|online|offline|paired|available|reachable|switched\\s+on|running|on)\\b",
          "\\b(?:which|what|show|list)\\s+(?:me\\s+)?(?:are\\s+)?(?:all\\s+)?(?:of\\s+)?my\\s+(?:connected\\s+|paired\\s+)?devices\\b"
        ],
        "examples": ["shut down my laptop", "which of my devices are connected right now?"],
        "tools": [
          "device.list", "device.launch_app", "device.open_url", "device.network_info", "device.power",
          "device.claude_code", "device.screenshot", "device.click_text", "device.type", "device.command",
          "device.block", "device.operate", "device.click_on", "device.open_document", "system.devices",
          "schedule.create", "schedule.list", "schedule.cancel"
        ]
      },
      {
        "intent": "network",
        "about": "the network setup of a device (IP address, DNS, Wi-Fi)",
        "rank": 160,
        "patterns": [
          "\\b(?:ipconfig|ifconfig|ip\\s*config(?:uration)?|ip\\s+(?:addr|route)|ip(?:v[46])?\\s+address(?:es)?|(?:my|local|public|private|lan|wan)\\s+ip(?:v[46])?|mac\\s+address(?:es)?|network\\s+(?:adapters?|interfaces?|cards?|info(?:rmation)?|config(?:uration)?|settings|details|status|connections?)|dns\\s+(?:servers?|settings|config(?:uration)?|info|suffix)|my\\s+dns|default\\s+gateway|(?:router|gateway)\\s+(?:ip|address)|subnet\\s+mask|wi-?fi\\s+(?:info(?:rmation)?|details|status|adapter|ip|settings|connection|network|name|signal))\\b"
        ],
        "examples": ["what's my ip address?", "ipconfig"],
        "tools": [
          "device.network_info", "device.list", "device.launch_app", "system.connections", "system.troubleshoot",
          "schedule.create", "schedule.list", "schedule.cancel"
        ],
        "request_when": ["statement"],
        "request_if": ["\\b(?:ipconfig|ifconfig|my|our|this|here)\\b"]
      },
      {
        "intent": "claude_code",
        "about": "passing a task to Claude Code",
        "rank": 370,
        "patterns": [
          "\\b(?:instruct|tell|ask|have|get|let|use)\\s+(?:the\\s+)?claude\\s+code\\b",
          "\\bclaude\\s+code\\s+(?:on|to)\\b"
        ],
        "examples": ["tell Claude Code to run the tests"],
        "tools": ["device.operate", "device.claude_code", "device.list"],
        "request": "always"
      },
      {
        "intent": "recipe",
        "about": "tasks with a saved, tested procedure",
        "rank": 380,
        "matcher": "procedures",
        "tools": ["device.run_recipe", "device.operate", "device.list"],
        "request": "always"
      },
      {
        "intent": "device_task",
        "about": "one clear thing on a computer: open a site, app or document, click, type",
        "rank": 390,
        "matcher": "device_tasks",
        "planner": "easy_device_plan",
        "examples": ["open YouTube", "open Notepad and type hello"],
        "tools": [
          "device.open_url", "device.launch_app", "device.operate", "device.click_on", "device.open_document",
          "office.create_document", "web.search", "device.list"
        ],
        "request": "always"
      }
    ],
    "steps": [
      {
        "intent": "phone",
        "find": ["(?-i:(?P<url>https?://[^\\s<>\\\"')]+))"],
        "tool": "phone.open_url",
        "args": {"url": "{{found.url}}"},
        "why": "open it on the phone",
        "rank": 214
      },
      {
        "intent": "phone",
        "unless": ["https?://"],
        "find": ["^\\W*(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:open|launch|start|run)\\s+(?:the\\s+)?(?P<app>\\w[\\w .+&'’-]{0,38}?)\\s+(?:app\\s+)?(?:on|in)\\s+(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)\\W*$"],
        "tool": "phone.launch_app",
        "args": {"app": "{{found.app|trim}}"},
        "why": "open the app on the phone",
        "rank": 215
      },
      {
        "intent": "phone",
        "find": ["\\bscreenshot\\b[^.?!\\n]{0,30}\\b(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)\\b|\\b(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)(?:['’]s)?\\s+screen(?:shot)?\\b"],
        "tool": "phone.screenshot",
        "args": {},
        "why": "look at the phone's screen",
        "rank": 216
      },
      {
        "intent": "phone",
        "unless_planned": ["phone.screenshot"],
        "find": ["\\b(?:battery|charge|charging|android\\s+version|screen\\s+size|model)\\b[^.?!\\n]{0,40}\\b(?:my|the|this|that|our)\\s+(?:android\\s+)?(?:phone|mobile|smart\\s?phone|cell\\s?phone|tablet)\\b"],
        "tool": "phone.info",
        "args": {},
        "why": "read the phone's battery, model and Android version",
        "rank": 217
      },
      {
        "intent": "phone",
        "unless_planned": ["*"],
        "find": ["\\b(?:which|what|any|list|show)\\b[^.?!\\n]{0,30}\\bphones?\\b[^.?!\\n]{0,30}\\b(?:connected|plugged\\s+in|paired|available|online)\\b"],
        "tool": "phone.list",
        "args": {},
        "why": "see which phones are connected",
        "rank": 218
      },
      {
        "intent": "network",
        "without": ["diagnose"],
        "find": ["\\b(?:on|of|from|for)\\s+(?P<device>(?:the|my|our)(?:\\s+(?!(?:router|gateway|network|wi-?fi|internet|connection|dns|open|run|show|get|check|tell|display|print|look|read|give|list|start|use|and|then|please|now)\\b)[\\w'’-]+){1,4})(?:\\s+(?:please|now|right\\s+now))?\\W*$"],
        "tool": "device.network_info",
        "args": {"device": "{{found.device|cut:80}}"},
        "why": "show the network configuration (read-only)",
        "rank": 219
      },
      {
        "intent": "network",
        "without": ["diagnose"],
        "unless_planned": ["device.network_info"],
        "tool": "device.network_info",
        "args": {"device": "this device"},
        "why": "show the network configuration (read-only)",
        "rank": 220
      },
      {
        "intent": "device",
        "without": ["diagnose", "phone"],
        "tool": "device.list",
        "args": {},
        "why": "see which devices are online",
        "rank": 230
      }
    ],
    "labels": {
      "device.list": "Checking your devices…",
      "device.network_info": "Reading the network configuration of {device}…",
      "device.run_recipe": "Running a saved procedure on {device}…",
      "device.operate": [
        {"if": {"by_click": true}, "text": "Clicking “{text}” in {app} on {device}…"},
        {"if": {"text": true, "submit": true}, "text": "Typing “{text}” into {app} on {device} and pressing Enter…"},
        {"if": {"text": true}, "text": "Typing “{text}” into {app} on {device}…"},
        {"text": "Working in {app} on {device}…"}
      ],
      "device.click_on": "Clicking {description} in {app} on {device}…",
      "device.open_document": "Opening the document “{name}”…",
      "device.focus_window": "Bringing {app} to the front on {device}…",
      "device.launch_app": "Opening {app} on {device}…",
      "device.open_url": "Opening {url} on {device}…",
      "device.type": "Typing “{text}” on {device}…",
      "device.click_text": "Clicking “{text}” on {device}…",
      "device.screenshot": "Taking a screenshot of {device}…",
      "device.claude_code": "Asking Claude Code on {device} to: “{instruction}”…",
      "device.power": [
        {"if": {"action": "shutdown"}, "text": "Shutting down {device}…"},
        {"if": {"action": "restart"}, "text": "Restarting {device}…"},
        {"if": {"action": "sleep"}, "text": "Putting {device} to sleep…"},
        {"if": {"action": "lock"}, "text": "Locking {device}…"},
        {"text": "Asking {device} to {action}…"}
      ],
      "schedule.create": "Scheduling it for later…",
      "schedule.list": "Reading your scheduled actions…",
      "schedule.cancel": "Cancelling scheduled action #{task_id}…",
      "device.command": [
        {"if": {"action": "power", "args.action": "shutdown"}, "text": "Shutting down {device}…"},
        {"if": {"action": "power", "args.action": "restart"}, "text": "Restarting {device}…"},
        {"if": {"action": "power", "args.action": "sleep"}, "text": "Putting {device} to sleep…"},
        {"if": {"action": "power", "args.action": "lock"}, "text": "Locking {device}…"},
        {"if": {"action": "open_url"}, "text": "Opening {url} on {device}…"},
        {"if": {"action": "launch_app"}, "text": "Opening {app} on {device}…"},
        {"if": {"action": "screenshot"}, "text": "Taking a screenshot of {device}…"},
        {"if": {"action": "click_text"}, "text": "Clicking “{text}” on {device}…"},
        {"if": {"action": "click_xy"}, "text": "Clicking on the screen of {device}…"},
        {"if": {"action": "type_text"}, "text": "Typing “{text}” on {device}…"},
        {"if": {"action": "hotkey"}, "text": "Pressing keys on {device}…"},
        {"if": {"action": "focus_window"}, "text": "Bringing a window to the front on {device}…"},
        {"if": {"action": "list_windows"}, "text": "Listing the open windows on {device}…"},
        {"if": {"action": "list_processes"}, "text": "Listing the running programs on {device}…"},
        {"if": {"action": "system_info"}, "text": "Reading the system details of {device}…"},
        {"if": {"action": "network_info"}, "text": "Reading the network setup of {device}…"},
        {"if": {"action": "system_logs"}, "text": "Reading the system logs of {device}…"},
        {"if": {"action": "ocr_screen"}, "text": "Reading the screen of {device}…"},
        {"if": {"action": "notify"}, "text": "Showing a notification on {device}…"},
        {"if": {"action": "claude_code"}, "text": "Asking Claude Code on {device} to: “{instruction}”…"},
        {"if": {"action": "kill_process"}, "text": "Stopping a program on {device}…"},
        {"if": {"action": "power"}, "text": "Asking {device} to {action}…"}
      ]
    },
    "limits": [
      {
        "patterns": [
          "<<start>>(?:play|beat|win|finish|complete|clear|defeat|kill|grind|farm|speed\\s?run|rank\\s+up|level\\s+up|carry)\\b(?![^\\n]{0,200}\\b<<not_playing>>\\b)[^\\n]{0,200}?\\b(?P<game><<games>>)\\b"
        ],
        "reply": "I can't play {{found.game|name:\"gta cs2 cs go fifa ea fc nba 2k pubg rdr2 wow\"}} for you. Games need fast, continuous reactions, and I work in slow single steps: a picture of the screen, a decision, one click - several seconds each. Many online games also ban accounts that are played by a program.\n\nWhat I can do: open {{found.game|name:\"gta cs2 cs go fifa ea fc nba 2k pubg rdr2 wow\"}} (or Steam) on your PC, look up a guide or a build, or make you a checklist for the part you are stuck on. Shall I open {{found.game|name:\"gta cs2 cs go fifa ea fc nba 2k pubg rdr2 wow\"}} on your PC?",
        "examples": ["play Elden Ring for me"]
      },
      {
        "patterns": [
          "<<start>>(?:play|beat|win|finish|complete|clear|defeat|kill|grind|farm|speed\\s?run|rank\\s+up|level\\s+up|carry)\\b(?![^\\n]{0,200}\\b<<not_playing>>\\b)\\s+(?:me\\s+)?(?:(?:this|the|that|my|a|an|next|final|last|first|hard(?:est)?|whole|daily|all|some|few)\\s+){0,4}(?:level|levels|boss|bosses|match|matches|round|raid|dungeon|quest|quests|mission|missions|campaign|ranked(?:\\s+(?:match|game)s?)?|lobby|battle\\s+pass|side\\s+quests|story\\s+mode|video\\s*game|pc\\s+game|steam\\s+game|aaa\\s+game|aaa\\s+title|in-?game\\s+\\w+)\\b(?!\\s+(?:design|editor|code|script|documents?|tests?|of|function|process|statement|plan|report|brief|schedule|list|page|slides?|text|copy|e-?mail|summary|cards?|paper|notes?|analysis|data|budget|proposal|presentation|strategy|sheet|column|table)\\b)"
        ],
        "unless": [
          "<<start>>(?:win|finish|complete|clear|carry)\\b.{0,30}?\\b(?:campaign|missions?|match(?:es)?|round|lobby)\\b(?!.*\\b(?:for\\s+me|game|ranked|boss|level)\\b)"
        ],
        "reply": "I can't play a game for you. Games need fast, continuous reactions, and I work in slow single steps: a picture of the screen, a decision, one click - several seconds each. Many online games also ban accounts that are played by a program.\n\nWhat I can do: open Steam on your PC, look up a guide or a build, or make you a checklist for the part you are stuck on. Shall I open Steam on your PC?",
        "examples": ["beat the next boss for me"]
      },
      {
        "patterns": [
          "<<start>>(?:(?:aim|shoot|dodge|steer|drive|fly|pilot|race|strafe|snipe)\\b[^.?!\\n]{0,60}\\b(?:for\\s+me|in[\\s-]?game|the\\s+(?:car|plane|drone|ship|robot)|my\\s+(?:drone|car|robot|character))\\b|(?:auto-?click|spam[\\s-]?click|click\\s+(?:as\\s+fast|\\d{2,}\\s+times))\\b)"
        ],
        "reply": "I can't do that: it needs fast, real-time control, and I work in slow single steps - a picture of the screen, a decision, one click, several seconds each.\n\nWhat I can do: open the app, change its settings step by step, or look up how to do it.",
        "examples": ["drive the car in the game for me"]
      },
      {
        "patterns": [
          "<<start>><<get_past>>\\b(?:(?!\\b(?:paywalls?|log[\\s-]?ins?|sign[\\s-]?ins?|passwords?|2fa|two[\\s-]factor|mfa|otp|drm|licen[cs]e\\s(?:check|key)|account|wi-?fi)\\b)[^.?!\\n]){0,60}?\\b(?:(?:re|h)?captchas?)\\b"
        ],
        "unless": [
          "\\b(?:my|our)\\s+(?:own\\s+)?(?:app|web\\s*site|site|page|code|api|form|project|repo|login\\s+(?:page|form))\\b",
          "\\b(?:in|with)\\s+(?:python|javascript|typescript|selenium|playwright|django|flask|react)\\b",
          "\\b(?:unit\\s+tests?|function|endpoint|ctf|homework)\\b"
        ],
        "reply": "I can't solve or get around CAPTCHAs: they are there to check that a person is present, so I leave them to you.\n\nWhat I can do: open the page, wait while you solve it, and carry on with the rest once you tell me it is done.",
        "examples": ["solve the captcha for me"]
      },
      {
        "patterns": [
          "<<start>><<get_past>>\\b(?:(?!\\b(?:(?:re|h)?captchas?|log[\\s-]?ins?|sign[\\s-]?ins?|passwords?|2fa|two[\\s-]factor|mfa|otp|drm|licen[cs]e\\s(?:check|key)|account|wi-?fi)\\b)[^.?!\\n]){0,60}?\\b(?:paywalls?)\\b"
        ],
        "unless": [
          "\\b(?:my|our)\\s+(?:own\\s+)?(?:app|web\\s*site|site|page|code|api|form|project|repo|login\\s+(?:page|form))\\b",
          "\\b(?:in|with)\\s+(?:python|javascript|typescript|selenium|playwright|django|flask|react)\\b",
          "\\b(?:unit\\s+tests?|function|endpoint|ctf|homework)\\b"
        ],
        "reply": "I can't get around a paywall: that content is only for subscribers.\n\nWhat I can do: look for free reports on the same subject, or summarise the part of the page that is open to everyone.",
        "examples": ["get past the paywall on this site"]
      },
      {
        "patterns": [
          "<<start>><<get_past>>\\b(?:(?!\\b(?:(?:re|h)?captchas?|paywalls?)\\b)[^.?!\\n]){0,60}?\\b(?:log[\\s-]?ins?|sign[\\s-]?ins?|passwords?|2fa|two[\\s-]factor|mfa|otp|drm|licen[cs]e\\s(?:check|key)|account|wi-?fi)\\b"
        ],
        "unless": [
          "\\b(?:my|our)\\s+(?:own\\s+)?(?:app|web\\s*site|site|page|code|api|form|project|repo|login\\s+(?:page|form))\\b",
          "\\b(?:in|with)\\s+(?:python|javascript|typescript|selenium|playwright|django|flask|react)\\b",
          "\\b(?:unit\\s+tests?|function|endpoint|ctf|homework)\\b"
        ],
        "reply": "I can't get past a login, a password or a licence check - I never bypass a sign-in or a lock, and I don't guess passwords.\n\nWhat I can do: open the sign-in page so that you sign in yourself, then carry on from there, or open the “forgot password” page if you lost it.",
        "examples": ["crack the password of this account"]
      },
      {
        "patterns": [
          "<<start>>(?:(?:format|wipe|erase)\\b[^.?!\\n]{0,24}\\b(?:[a-z]:|(?:[a-z]|hard|system|usb)\\s+drive|disk|ssd|pc|computer|laptop)(?=\\W|$)(?!\\s+(?:usage|space|reports?|images?|layout|table|specs?|names?|list|benchmark))|delete\\b[^.?!\\n]{0,60}\\b(?:files?|folders?|everything|system32)\\b[^.?!\\n]{0,40}\\b(?:on|from)\\s+(?:my|this|the)\\s+(?:pc|computer|laptop|desktop|[a-z]\\s+drive)\\b|(?:edit|change|clean)\\b[^.?!\\n]{0,30}\\b(?:windows\\s+)?registry\\b|(?:disable|turn\\s+off|kill)\\s+(?:my\\s+|the\\s+)?(?:windows\\s+)?(?:defender|antivirus|firewall|uac)\\b)"
        ],
        "unless": [
          "\\b(?:my|our)\\s+(?:own\\s+)?(?:app|web\\s*site|site|page|code|api|form|project|repo|login\\s+(?:page|form))\\b",
          "\\b(?:in|with)\\s+(?:python|javascript|typescript|selenium|playwright|django|flask|react)\\b",
          "\\b(?:unit\\s+tests?|function|endpoint|ctf|homework)\\b"
        ],
        "reply": "I can't do that on a device: the Elvin agent has no command that deletes files, formats drives, edits the registry or switches off protection - on purpose, because a mistake there cannot be undone.\n\nWhat I can do: open the folder in File Explorer or the matching Windows settings page, so that you do it yourself. Files inside this app I can delete, after you confirm.",
        "examples": ["format my d: drive"]
      },
      {
        "patterns": [
          "<<start>>(?:open|launch|start|run|turn\\s+(?:on|off|up|down)|switch\\s+(?:on|off)|shut\\s*down|restart|reboot|control|click|tap|type|install|unlock|dim|set|take\\s+a\\s+screenshot|use)\\b(?!\\s+(?:an?\\s+|the\\s+)?(?:reminder|alarm|timer|note|meeting|call)\\b)[^.?!\\n]{0,80}?\\b(?:my|the|our|this|that)\\s+(?:[\\w-]+\\s+){0,2}?(?P<thing>i?phone|android(?:\\s+(?:phone|tablet))?|smart\\s?phone|tablet|ipad|(?:smart\\s+)?tv|television|xbox|playstation|ps[45]|nintendo\\s+switch|games?\\s+console|(?:smart\\s?|apple\\s+)watch|thermostat|lights?|lamps?|robot\\s+vacuum|printer|router|alexa|echo|smart\\s+speaker)\\b(?!\\s+(?:numbers?|calls?|compan(?:y|ies)|bills?|plan|contract|case|app|simulator|emulator|shows?|series|guide|schedule|channels?|pages?|sites?|website|web|version|layout|view|design|settings|drivers?|section|folder|documents?|files?|notes?|photos?|pictures?|backup|reviews?|store|shop|users?|service|command|server|script|tests?)\\b)"
        ],
        "check": "no_agent_there",
        "reply": "I can't control your {{found.shown}} right now: {{found.why}}\n\nWhat I can do: run it on {{found.instead}} This app itself also works in the browser of a phone or tablet.",
        "examples": ["open YouTube on my phone", "open YouTube on this phone"]
      }
    ],
    "notes": [
      {
        "intents": ["device", "device_task", "claude_code", "media_play"],
        "text": "Device control CANNOT: play games or do anything that needs fast reactions (each look at the screen takes seconds), get past logins, CAPTCHAs or paywalls, control devices without the Elvin agent (iPhones, iPads, TVs, consoles, smart-home devices - an Android phone or tablet works when it is connected to a paired computer: use the phone.* tools), or delete files, format drives or change the registry. Asked for such a thing: mode \"answer\" - say directly that you can't, why, and what you can do instead (e.g. open the game or its launcher)."
      }
    ],
    "phrases": {
      "lead": "^\\s*(?:(?:hey|hi|ok(?:ay)?)\\s+(?:elvin|ace)[\\s,!.]+|elvin[\\s,:]+|(?:yes|yeah|yep|ok(?:ay)?|sure|alright)\\s*[,.!:]?\\s+)?(?:(?:please|pls|kindly|just)\\s){0,4}(?:(?:can|could|would|will)\\s+you\\s+(?:(?:please|just)\\s){0,3}|i\\s+(?:want|need|would\\s+like)\\s+(?:you\\s+)?to\\s+|i'?d\\s+like\\s+(?:you\\s+)?to\\s+|go\\s+ahead\\s+and\\s+)?(?:please\\s+)?",
      "tail": "(?:[\\s,]{1,3}(?:for\\sme|please|pls|now|right\\snow|quickly|thanks?|thank\\syou)){0,4}[\\s.!?]*$",
      "polite_tail": "(?:[\\s,]{1,3}(?:for\\sme|please|pls|thanks?|thank\\syou)){1,4}[\\s.!?]*$",
      "in_browser": "\\s+(?:in|on|with|using|inside)\\s+(?:my\\s+|the\\s+|a\\s+|your\\s+)?(?:(?:default|web)\\s){0,2}(?P<browser>browser|<<browser_names>>)(?:\\s+browser)?\\s*$",
      "site_word": "\\s+(?:web\\s*site|web\\s*page|site|home\\s*page)\\s*$",
      "open_or_visit": "^(?P<verb><<open>>|(?P<visit><<visit>>))\\s+(?P<thing>.+)$",
      "on_device": "\\s+(?:on|at)\\s+(?P<device>(?:(?:my|the|our|this)\\s+)?(?:[\\w'-]+\\s+){0,3}?<<device_noun>>)\\s*$",
      "device_first": "^(?:on\\s+)?(?P<device>(?:my|the|our|this)\\s+(?:[\\w'-]+\\s+){0,3}?<<device_noun>>)(?:\\s*,\\s*|\\s+(?=<<open>>\\b))(?=\\w)",
      "several": "\\b(?:and|then|after\\s+that|afterwards)\\b|[;\\n]|,\\s*\\w+\\s+\\w+",
      "open_document": "^(?:<<open>>|show(?:\\s+me)?)\\s+(?:the\\s+|my\\s+|a\\s+|an\\s+)?(?:existing\\s+)?<<doc_noun>>\\s+(?:(?:called|named|titled|about|on|for|with\\s+the\\s+(?:name|title))\\s+)?(?P<name>.+)$",
      "open_document_named": "^(?:<<open>>|show(?:\\s+me)?)\\s+(?:the\\s+|my\\s+)(?P<name>.+?)\\s+<<doc_noun>>$",
      "open_file": "^(?:<<open>>|show(?:\\s+me)?)\\s+(?:the\\s+|my\\s+)?(?P<name>[^/\\\\:*?\\\"<>|]{1,120}\\.(?:docx?|odt|rtf|txt|md|pdf|xlsx?|ods|csv|pptx?|odp|epub))$",
      "not_a_name": "^(?:the\\s+|an?\\s+)?(?:editor|explorer|manager|menu|folder|viewer|reader|page|browser|it|this|that|one|attached|attachment|above|below|here|i\\s.*|you\\s.*|we\\s.*|which\\s.*|from\\s.*)$",
      "make_document": "^(?:create|write|make|draft|prepare|compose|generate|start)\\s+(?:me\\s+|up\\s+)?(?:a\\s+|an\\s+|the\\s+|some\\s+)?(?P<kind>(?:(?:new|short|brief|long|detailed|simple|one[\\s-]page|formal|word|office|text)\\s){0,4}(?:document|doc|report|letter|essay|memo|article|write-?up|handout|guide))\\s+(?:about|on|regarding|explaining|describing|covering)\\s+(?P<topic>.+)$",
      "second_task": "\\b(?:and|then)\\s+(?:then\\s+)?(?:e-?mail|send|share|open|print|upload|post|save|export|read|translate|remind|add|put|push|show)\\b",
      "in_editor": "\\s+(?:in|with|using|inside)\\s+(?:my\\s+|the\\s+)?(?P<app><<editor_names>>)(?:\\s+app)?\\s*$",
      "open_and_type": "^<<open>>\\s+(?:the\\s+|my\\s+|a\\s+new\\s+)?(?P<app><<editor_names>>)(?:\\s+app)?(?:\\s+(?:on|at)\\s+(?P<device>(?:(?:my|the|our|this)\\s+)?(?:[\\w'()-]+\\s+){0,3}?[\\w'()-]+?))?\\s*(?:,\\s*(?:and\\s+)?|\\sand\\s+)(?:then\\s+)?(?:type|write|enter|put)\\s+(?:down\\s+|out\\s+|in\\s+)?(?P<text>.+?)(?:\\s+(?:in|into)\\s+it)?$",
      "type_into": "^(?:type|write|put)\\s+(?:down\\s+|out\\s+)?(?P<text>.+?)\\s+(?:in|into|to)\\s+(?:a\\s+new\\s+|the\\s+|my\\s+)?(?P<open>(?:open|current)\\s+)?(?P<app><<editor_names>>)(?:\\s+(?:app|window|document|page|file))?$",
      "text_to_write": "^(?:me\\s+)?(?:an?\\s+|some\\s+|the\\s+)?(?P<kind>(?:(?:short|long|funny|sad|brief|little|nice|formal|new)\\s){0,4}(?:poem|haiku|story|letter|note|paragraph|essay|article|joke|list|summary|recipe|speech|report|document|text))\\s+(?:about|on|of|for|to|with)\\s+(?P<topic>.+)$",
      "calculator": "\\b(?:(?:in|into|on|with|using)\\s+(?:the\\s+|my\\s+)?)?calculator(?:\\s+app)?\\b",
      "calculator_open": "^(?:<<open>>)\\s+(?:the\\s+|my\\s+)?calculator(?:\\s+app)?\\s*(?:,|and\\b|then\\b)\\s*(?:then\\s+)?",
      "tell_result": "[\\s,]*(?:\\band\\b|\\bthen\\b)?\\s*(?:(?:tell|show|give|read)\\s+(?:me\\s+|us\\s+)?|let\\s+me\\s+know\\s+)(?:the\\s+|its\\s+|out\\s+)?(?:result|answer|sum|total|what\\s+(?:it|the\\s+(?:display|result|answer))\\s*(?:shows?|is|says?)?)\\s*[.!?]*$|[\\s,]*(?:\\band\\b\\s*)?\\bwhat(?:['\u2019]?s|\\s+is|\\s+does)\\s+(?:the\\s+(?:result|answer)|it\\s+(?:show|say))\\s*[.!?]*$",
      "sum_verb": "^(?P<how>type|enter|key\\s+in|put\\s+in|put|calculate|compute|work\\s+out|do|click|press|tap|hit)\\s+(?:on\\s+)?",
      "click": "^(?P<how>double[\\s-]?click|right[\\s-]?click|click|press|tap|hit)\\s+(?:on\\s+)?(?P<what>.+?)\\s+(?:in|inside|within|on|of)\\s+(?:the\\s+|my\\s+)?(?P<app>[\\w .+-]{2,40}?)(?:\\s+(?:app|window))?$",
      "key_name": "^(?:enter|return|esc|escape|tab|ctrl|alt|shift|win|it|that|this)\\b",
      "by_looking": "[\\s,]*\\(?\\b(?:visually|by\\s+looking(?:\\s+at\\s+(?:the|my)\\s+screen)?|(?:with|using)\\s+(?:(?:the|a)\\s+grid|(?:your\\s+)?vision))\\b\\)?",
      "search_on_site": "^(?:<<open>>\\s+)?(?P<site>youtube|google|wikipedia|amazon|github|reddit|ebay)(?:\\.com|\\.org)?\\s+and\\s+(?:search|look)(?:\\s+(?:for|up))?\\s+(?P<query>.+)$",
      "later_power": "<<later_start>>(?P<verb>shut\\s*down|power\\s+(?:off|down)|turn\\s+off|restart|reboot|lock|hibernate|put\\s+(?P<obj2>.{0,40}?)\\s*to\\s+sleep|sleep)\\b\\s*(?P<obj>.*)$",
      "later_screenshot": "<<later_start>>(?:take|grab|capture)\\s+(?:a\\s+)?screen\\s*shot\\b(?:\\s+of)?\\s*(?P<obj>.*)$",
      "later_run": "<<later_start>>(?P<verb>run|execute|launch|open|start)\\s+(?P<obj>.+)$",
      "later_device": "\\s+(?:on|at)\\s+(?P<dev>[^,;]{1,60}?)\\s*$|\\s+(?P<here>here)\\s*$",
      "device_word": "\\b(?:pc|computer|laptop|desktop|machine|device|mac|macbook|server|workstation|system)\\b|^\\s*$",
      "not_for_a_device": "\\b(?:remind(?:er|ers)?|alarm|to-?dos?|notes?|calendar|meeting|appointment)\\b",
      "command_filler": "^(?:the\\s+)?(?:(?:command|cmd|app|application|program)\\s+)|\\s+(?:command|app|application|program)$",
      "console_switch": "^(?P<exe>sfc|chkdsk|ipconfig)\\s*/?\\s*(?P<sw>scan\\s*now|verify\\s*only|scan|all)$",
      "cancel_scheduled": "^\\s*(?:please\\s+)?cancel\\s+(?:the\\s+|my\\s+)?scheduled\\s+(?:task|action|run|job)\\s*(?:number\\s+|no\\.?\\s*)?#?(?P<id>\\d{1,9})\\b",
      "list_scheduled": "^\\s*(?:please\\s+)?(?:what(?:'s|\\s+is|\\s+are)\\s+(?:my\\s+)?scheduled(?:\\s+(?:tasks|actions))?|(?:show|list)\\s+(?:me\\s+)?(?:my\\s+|the\\s+|all\\s+)?scheduled\\s+(?:tasks|actions|runs|jobs))\\s*[?.!]*\\s*$",
      "do_shutdown": "\\b(?:shut\\s*down|power\\s*(?:off|down)|turn\\s+off)\\b",
      "do_restart": "\\b(?:restart|reboot)\\b",
      "do_sleep": "\\b(?:sleep|hibernate|suspend)\\b",
      "do_lock": "\\block\\b",
      "not_power": "\\b(music|song|songs|video|volume|sound|light|lights|wifi|bluetooth|notifications?|screen\\s*saver|caps)\\b",
      "power_is_a_detail": "\\b(?:click|type|open|launch)\\b",
      "claude_code": "\\bclaude(?:[\\s-]?code)?\\b",
      "youtube": "\\byou\\s?tube\\b",
      "play_or_search": "\\b(?:play|put on|listen to|queue|watch|search)\\b",
      "play": "\\b(?:play|put on|listen to|queue)\\b",
      "play_filler": "\\b(?:please|could you|can you|would you|for me|some|a|an|the|on|in|from|via|using|play|put on|listen to|queue|start playing|youtube|you tube|yt|video|music video)\\b",
      "screenshot": "\\b(?:screenshot|screen\\s*shot|screen\\s*capture|capture\\s+(?:the\\s+|my\\s+)?screen|what'?s on (?:the|my) screen|show me (?:the|my) screen)\\b",
      "read_screen": "\\b(?:read|ocr)\\b.*\\bscreen\\b",
      "press_enter": "\\b(?:and\\s+|then\\s+)?(?:press|hit)\\s+(?:enter|return)\\b|\\bthen\\s+send\\b",
      "writing": "\\b(?:type|write)\\b",
      "open_then_type": "\\b(?:open|launch|start)\\s+(?:the\\s+)?(?P<app>[\\w .+-]+?)\\s+and\\s+(?:type|write)\\b",
      "click_text": "\\b(?:click|tap|press)\\s+(?:on\\s+)?(?:the\\s+)?[\\\"“'‘]?(?P<text>.+?)[\\\"”'’]?(?:\\s+(?:button|link|tab|icon|menu|option|item))?\\s*$",
      "press_key": "\\bpress\\s+(?:enter|return|ctrl|alt|cmd|shift)\\b",
      "go_to": "\\b(?:open|go to|visit|browse to|navigate to)\\b",
      "processes": "\\b(?:processes|task manager|what'?s running|running apps|running programs)\\b",
      "system_details": "\\b(?:system info|specs|cpu|ram|memory usage|disk space|battery|uptime)\\b",
      "notify": "\\b(?:notify|notification|pop\\s*up|remind)\\b(?:\\s+(?:me|them|him|her))?(?:\\s+(?:that|saying|to))?\\s*(?P<text>.*)$",
      "launch": "\\b(?:open|launch|start|run|fire up)\\s+(?:the\\s+|up\\s+)?(?:app\\s+|application\\s+|program\\s+)?(?P<app>.+?)(?:\\s+(?:app|application|program))?\\s*$",
      "to_the_front": "\\b(?:bring|switch\\s+to|focus(?:\\s+on)?|show)\\s+(?:me\\s+)?(?:the\\s+|my\\s+)?(?P<app>.+?)(?:\\s+(?:window|app))?(?:\\s+(?:to\\s+the\\s+front|up))?[\\s.!]*$"
    },
    "names": {
      "sites": {
        "youtube": "https://www.youtube.com/",
        "you tube": "https://www.youtube.com/",
        "yt": "https://www.youtube.com/",
        "youtube music": "https://music.youtube.com/",
        "google": "https://www.google.com/",
        "gmail": "https://mail.google.com/",
        "google mail": "https://mail.google.com/",
        "google drive": "https://drive.google.com/",
        "google docs": "https://docs.google.com/",
        "google sheets": "https://sheets.google.com/",
        "google slides": "https://slides.google.com/",
        "google maps": "https://maps.google.com/",
        "google calendar": "https://calendar.google.com/",
        "google photos": "https://photos.google.com/",
        "google translate": "https://translate.google.com/",
        "google news": "https://news.google.com/",
        "google meet": "https://meet.google.com/",
        "github": "https://github.com/",
        "gitlab": "https://gitlab.com/",
        "wikipedia": "https://www.wikipedia.org/",
        "reddit": "https://www.reddit.com/",
        "twitter": "https://x.com/",
        "facebook": "https://www.facebook.com/",
        "instagram": "https://www.instagram.com/",
        "linkedin": "https://www.linkedin.com/",
        "pinterest": "https://www.pinterest.com/",
        "tiktok": "https://www.tiktok.com/",
        "twitch": "https://www.twitch.tv/",
        "netflix": "https://www.netflix.com/",
        "prime video": "https://www.primevideo.com/",
        "disney plus": "https://www.disneyplus.com/",
        "hulu": "https://www.hulu.com/",
        "amazon": "https://www.amazon.com/",
        "ebay": "https://www.ebay.com/",
        "aliexpress": "https://www.aliexpress.com/",
        "etsy": "https://www.etsy.com/",
        "chatgpt": "https://chatgpt.com/",
        "claude": "https://claude.ai/",
        "claude ai": "https://claude.ai/",
        "gemini": "https://gemini.google.com/",
        "perplexity": "https://www.perplexity.ai/",
        "stack overflow": "https://stackoverflow.com/",
        "stackoverflow": "https://stackoverflow.com/",
        "hacker news": "https://news.ycombinator.com/",
        "bing": "https://www.bing.com/",
        "duckduckgo": "https://duckduckgo.com/",
        "yahoo": "https://www.yahoo.com/",
        "bbc": "https://www.bbc.com/",
        "bbc news": "https://www.bbc.com/news",
        "cnn": "https://www.cnn.com/",
        "imdb": "https://www.imdb.com/",
        "canva": "https://www.canva.com/",
        "figma": "https://www.figma.com/",
        "notion": "https://www.notion.so/",
        "trello": "https://trello.com/",
        "whatsapp web": "https://web.whatsapp.com/",
        "lichess": "https://lichess.org/",
        "coursera": "https://www.coursera.org/",
        "udemy": "https://www.udemy.com/",
        "khan academy": "https://www.khanacademy.org/",
        "speedtest": "https://www.speedtest.net/"
      },
      "app_sites": {
        "spotify": "https://open.spotify.com/",
        "discord": "https://discord.com/app",
        "slack": "https://app.slack.com/",
        "whatsapp": "https://web.whatsapp.com/",
        "telegram": "https://web.telegram.org/",
        "teams": "https://teams.microsoft.com/",
        "outlook": "https://outlook.live.com/",
        "steam": "https://store.steampowered.com/",
        "zoom": "https://zoom.us/",
        "onenote": "https://www.onenote.com/",
        "word": "https://www.microsoft365.com/launch/word",
        "excel": "https://www.microsoft365.com/launch/excel"
      },
      "browsers": {
        "chrome": "chrome",
        "google chrome": "chrome",
        "edge": "edge",
        "microsoft edge": "edge",
        "firefox": "firefox",
        "brave": "brave",
        "opera": "opera",
        "vivaldi": "vivaldi",
        "safari": "safari"
      },
      "editors": {
        "word": "word",
        "microsoft word": "word",
        "ms word": "word",
        "notepad": "notepad",
        "wordpad": "wordpad",
        "libreoffice writer": "libreoffice writer",
        "libreoffice": "libreoffice writer"
      },
      "editor_labels": {"word": "Word", "notepad": "Notepad", "wordpad": "WordPad", "libreoffice writer": "LibreOffice Writer"},
      "site_search": {
        "youtube": "https://www.youtube.com/results?search_query=",
        "google": "https://www.google.com/search?q=",
        "wikipedia": "https://en.wikipedia.org/w/index.php?search=",
        "amazon": "https://www.amazon.com/s?k=",
        "github": "https://github.com/search?q=",
        "reddit": "https://www.reddit.com/search/?q=",
        "ebay": "https://www.ebay.com/sch/i.html?_nkw="
      }
    }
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
      "confirm": false,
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
  "handler": "builtin:device-controller",
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "device.claude_code",
      "device.power",
      "device.block"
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
    "min_app_version": "1.1.0",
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
