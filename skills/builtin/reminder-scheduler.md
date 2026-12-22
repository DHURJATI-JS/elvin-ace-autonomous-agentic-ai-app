---json
{
  "schema_version": "1.0",
  "name": "reminder-scheduler",
  "version": "1.3.1",
  "title": "Reminder scheduler",
  "summary": "Creates reminders and to-dos from natural language ('remind me tomorrow at 9'), lists open tasks and marks them done.",
  "description": "The reminder scheduler turns everyday phrases into reminders and to-dos. It understands times like 'tomorrow at 9', 'in 20 minutes' or 'every Monday', notifies every device when a reminder is due, lists your open to-dos and marks them complete. The assistant also uses upcoming reminders when it plans your day.",
  "category": "productivity",
  "builtin": true,
  "permanent": true,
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
  "routing": {
    "intents": [
      {
        "intent": "delete_item",
        "about": "deleting notes, to-dos, reminders and contacts",
        "rank": 222,
        "patterns": [
          "\\b<<del>>\\b(?:(?!\\b(?:files?|documents?|folders?|songs?|music|pictures?|images?|photos?|videos?|tables?|rows?|columns?|charts?|chats?|e-?mails?|messages?|memor(?:y|ies))\\b)[^?!\\n]){0,140}?\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b(?!\\s+(?:manager|bar|app))"
        ],
        "unless": [
          "^\\W*<<question>>\\b",
          "\\bremind\\s+me\\b",
          "\\bscheduled\\s+(?:task|action)s?\\b",
          "\\b(?:on|from|off)\\s+(?:my|the|this|your|our)\\s+(?:\\w+\\s+)?(?:phone|laptop|pc|computer|desktop|tablet|ipad|iphone|android|camera|sd\\s+card|usb(?:\\s+stick)?|hard\\s+drive|drive|disk|server|website|icloud|instagram|facebook|whatsapp|telegram|youtube)\\b",
          "\\b(?:add|create|make|write|note|jot\\s+down|save|put|set(?:\\s+up)?|new)\\b[^.?!\\n]{0,40}\\b(?:to-?do|task|reminder|note|contact)\\b"
        ],
        "examples": ["delete my note about the boiler", "delete all finished to-dos", "remove Riley from my contacts"],
        "tools": ["notes.delete", "todo.delete", "reminder.delete", "contacts.delete", "notes.search", "todo.list", "reminder.upcoming", "contacts.find"],
        "request": "always",
        "never_adds": true,
        "instead_of": ["change_item", "reminder", "todo", "notes", "contacts"],
        "direct": {"with": [], "unless": ["\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b", "[.!?;]\\s+\\w+\\s+\\w"], "alone": true}
      },
      {
        "intent": "change_item",
        "about": "changing, moving or stopping a reminder, to-do, note or contact that exists",
        "rank": 225,
        "patterns": [
          "\\b(?:change|move|reschedule|postpone|push|shift|delay|bring\\s+forward|edit|rename|correct|update)\\b[^.?!\\n]{0,90}\\b(?:reminders?|alarms?|to-?dos?|notes?|contacts?)\\b",
          "\\b(?:cancel|stop|dismiss|turn\\s+off|switch\\s+off)\\b[^.?!\\n]{0,60}\\b(?:reminders?|alarms?)\\b",
          "(?:(?-i:\\bmark\\b)|^\\W*mark\\b|\\b(?:tick|cross|check)\\s+off\\b)[^.?!\\n]{0,120}\\b(?:to-?dos?|done|complete[d]?|finished)\\b",
          "\\b(?:reminders?|alarms?|to-?dos?)\\b[^.?!\\n]{0,60}\\b(?:change|move|reschedule|postpone|push|shift|delay|cancel|instead)\\b",
          "\\b(?:add|append|put|write)\\b[^.?!\\n]{1,200}\\b(?:to|in|into|on)\\s+(?:my|the|that|this)\\s+(?:[\\w'-]+\\s+){0,3}note\\b(?!\\s*[:,])",
          "\\b(?:change|update|correct)\\b[^.?!\\n]{0,60}['’]s\\s+(?:(?:mobile|phone|work|home)\\s+)?(?:number|phone|e-?mail|address|name)\\b"
        ],
        "unless": [
          "\\bremind\\s+me\\b",
          "\\b(?:add|create|make|take|write|set(?:\\s+up)?|jot\\s+down)\\s+(?:me\\s+)?(?:an?|another|new|one\\s+more)\\s+(?:\\w+\\s+){0,2}(?:reminder|alarm|to-?do|task|note|contact)\\b",
          "\\bscheduled\\s+(?:task|action)s?\\b|\\ball\\s+(?:of\\s+)?(?:my\\s+|the\\s+)?(?:reminders|to-?dos|notes|contacts)\\b"
        ],
        "examples": [
          "move my dentist reminder to 5 pm",
          "cancel the reminder about the parcel",
          "mark the to-do pay the rent as done",
          "add oat milk to my shopping note",
          "change Priya's phone number to 555 0100"
        ],
        "tools": [
          "reminder.change",
          "reminder.stop",
          "todo.change",
          "todo.complete",
          "notes.change",
          "contacts.change",
          "reminder.upcoming",
          "todo.list",
          "notes.search",
          "contacts.find"
        ],
        "request": "always",
        "never_adds": true,
        "instead_of": ["reminder", "todo", "notes", "contacts"],
        "direct": {"with": [], "unless": ["\\b(?:and|then)\\s+(?:also\\s+)?(?:add|remind|send|tell|email|call|open|make|create|move|change|cancel)\\b"]}
      },
      {
        "intent": "reminder",
        "about": "reminders and alarms",
        "rank": 230,
        "patterns": ["\\b(?:remind\\s+me|reminders?|alarm)\\b"],
        "examples": ["remind me in 2 hours to check the oven"],
        "tools": ["reminder.add", "todo.add", "reminder.change", "reminder.stop", "reminder.upcoming"],
        "request": "always",
        "direct": {"with": [], "unless": ["\\b(?:change|move|reschedule|postpone|push|shift|delay|cancel|stop|update|edit|rename|instead|already|done)\\b", "\\b(?:notes?|reminders?|to-?dos?|tasks?)\\s*(?:,\\s*)?(?:and|then)\\s", "\\b(?:and|then|also)\\s+(?:also\\s+|then\\s+|please\\s+)?(?:add|remind|send|tell|e-?mail|text|call\\s+(?:me|him|her)|open|make|create|write|move|change|cancel|delete|show|list|play|note)\\b", "^\\W*(?!<<show_reminders>>[\\s.?!]*$)(?:what|which|who|when|where|why|how|do|does|did|is|are|show|list|read|tell\\s+me\\s+(?:my|what))\\b"]},
        "must_run": "adding"
      },
      {
        "intent": "todo",
        "about": "the to-do list",
        "rank": 240,
        "patterns": ["\\b(?:to-?dos?|task\\s+list|add\\s+(?:a\\s+)?task)\\b"],
        "unless": ["\\bto-?do\\s+(?:list\\s+)?(?:apps?|applications?|web\\s*(?:site|app)|api|programs?|projects?|tutorial|example)\\b"],
        "examples": ["add a to-do: buy milk"],
        "tools": ["todo.add", "todo.list", "todo.complete", "todo.change"],
        "request": "always",
        "direct": {"with": [], "unless": ["\\b(?:change|move|reschedule|postpone|push|shift|delay|cancel|stop|update|edit|rename|instead|already|done)\\b", "\\b(?:notes?|reminders?|to-?dos?|tasks?)\\s*(?:,\\s*)?(?:and|then)\\s", "[^,\\n]{2,60},[^,\\n]{2,60}(?:,|\\band\\b)", "\\b(?:and|then|also)\\s+(?:also\\s+|then\\s+|please\\s+)?(?:add|remind|send|tell|e-?mail|text|call\\s+(?:me|him|her)|open|make|create|write|move|change|cancel|delete|show|list|play|note)\\b", "^\\W*(?!<<show_todos>>[\\s.?!]*$)(?:what|which|who|when|where|why|how|do|does|did|is|are|show|list|read|tell\\s+me\\s+(?:my|what))\\b"]},
        "must_run": "adding"
      },
      {
        "intent": "notes",
        "about": "saving and finding notes",
        "rank": 250,
        "patterns": [
          "\\b(?:(?:take|make|add|create|write|jot\\s+down|new)\\s+(?:a\\s+|an?\\s+new\\s+)?note|note\\s+(?:that|this|down)|my\\s+(?:\\w+\\s+)?notes?|save\\s+(?:a|this\\s+as\\s+a)\\s+note|(?:find|search\\s+for|look\\s+for|show|open|read|get)\\s+(?:me\\s+)?(?:the|that)\\s+notes?|(?:did|have)\\s+i\\s+(?:write|written|note|noted|jot(?:ted)?)\\s+(?:down\\s+)?(?:about|on|for|regarding)|(?:save|keep|store|put|turn|write)\\b[^.?!\\n]{0,160}\\b(?:as|into|in)\\s+an?\\s+(?:new\\s+)?note)\\b"
        ],
        "examples": ["make a note: herb garden ideas"],
        "tools": ["notes.add", "notes.search", "notes.change"],
        "request": "always",
        "direct": {"with": [], "unless": ["\\b(?:change|move|reschedule|postpone|push|shift|delay|cancel|stop|update|edit|rename|instead|already|done)\\b", "\\b(?:notes?|reminders?|to-?dos?|tasks?)\\s*(?:,\\s*)?(?:and|then)\\s", "\\b(?:and|then|also)\\s+(?:also\\s+|then\\s+|please\\s+)?(?:add|remind|send|tell|e-?mail|text|call\\s+(?:me|him|her)|open|make|create|write|move|change|cancel|delete|show|list|play|note)\\b", "^\\W*(?!<<show_notes>>[\\s.?!]*$)(?:what|which|who|when|where|why|how|do|does|did|is|are|show|list|read|tell\\s+me\\s+(?:my|what))\\b"]},
        "must_run": "adding"
      }
    ],
    "words": {
      "del": ["delete", "remove", "erase", "clear(?:\\s+(?:out|up))?", "wipe(?:\\s+out)?", "trash", "discard", "purge", "empty", "get\\s+rid\\s+of", "throw\\s+(?:away|out)"],
      "polite": ["(?:(?:hey|hi|ok(?:ay)?|yes)\\s*,?\\s+(?:elvin|ace)[\\s,!.]+)?(?:(?:ok(?:ay)?|yes|no)\\s*,\\s*)?(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+)?(?:please\\s+)?(?:(?:just|also|now|then)\\s+)?"],
      "question": ["how", "where", "why", "what", "when", "who", "which", "did", "does", "do", "is", "are", "was", "were", "have", "has", "should", "(?:can|could|may|shall)\\s+(?:i|we|one|elvin)"],
      "show_todos": ["(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:please\\s+)?(?!what(?:'s|\\s+is|\\s+are)\\s+an?\\b)(?:show|list|read|display|view|open|see|check|give|tell|what(?:'s|\\s+is|\\s+are)?|which|do\\s+i\\s+have|how\\s+many|any)\\b[^.?!\\n]{0,60}\\b(?:to-?dos?(?:\\s+list)?|tasks?(?:\\s+list)?)\\b[^.?!\\n]{0,40}"],
      "show_reminders": ["(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:please\\s+)?(?!what(?:'s|\\s+is|\\s+are)\\s+an?\\b)(?:show|list|read|display|view|open|see|check|give|tell|what(?:'s|\\s+is|\\s+are)?|which|do\\s+i\\s+have|how\\s+many|any)\\b[^.?!\\n]{0,60}\\b(?:reminders?|alarms?)\\b[^.?!\\n]{0,40}"],
      "show_notes": ["(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:please\\s+)?(?!what(?:'s|\\s+is|\\s+are)\\s+an?\\b)(?:show|list|read|display|view|open|see|check|give|tell|find|search|look\\s+(?:for|up|through)|get|where(?:['’]?s|\\s+is|\\s+are)|what(?:'s|\\s+is|\\s+are)?|which|do\\s+i\\s+have|how\\s+many|any)\\b[^.?!\\n]{0,40}\\b(?:my|the|that)\\s+(?:\\w+\\s+)?notes?\\b[^.?!\\n]{0,80}", "what\\s+(?:did|have)\\s+i\\s+(?:write|written|note|noted|jot(?:ted)?)\\s+(?:down\\s+)?(?:about|on|for|regarding)\\b[^.?!\\n]{2,80}"],
      "when": ["(?:at\\s+)?\\d{1,2}(?::\\d{2})?\\s*(?:am|pm|o'?clock)?", "noon", "midnight", "(?:today|tonight|tomorrow|(?:the\\s+)?day\\s+after\\s+tomorrow|(?:on\\s+|this\\s+|next\\s+)?(?:mon|tues|wednes|thurs|fri|satur|sun)day|this\\s+(?:morning|afternoon|evening)|next\\s+(?:week|month))(?:\\s+(?:morning|afternoon|evening|night))?(?:,?\\s+(?:at\\s+)?(?:\\d{1,2}(?::\\d{2})?\\s*(?:am|pm)?|noon|midnight))?", "(?:on\\s+)?(?:the\\s+)?\\d{1,2}(?:st|nd|rd|th)?\\s+(?:of\\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}(?:\\s+at\\s+\\d{1,2}(?::\\d{2})?\\s*(?:am|pm)?)?", "every\\s+[\\w ]{2,30}"],
      "much": ["(?:an?|half\\s+an?|one|two|three|four|five|ten|fifteen|twenty|thirty|\\d{1,3})\\s+(?:minutes?|mins?|hours?|hrs?|days?|weeks?)"]
    },
    "answers": ["notes.delete", "todo.delete", "reminder.delete", "contacts.delete"],
    "steps": [
      {
        "intent": "delete_item",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b",
          "\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\s*(?:,|and|&)\\s*(?:(?:my|the|all)\\s+){0,2}(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b)[^\\n]){0,200}?\\bnotes?\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "notes.delete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be deleted",
        "rank": 21
      },
      {
        "intent": "delete_item",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b",
          "\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\s*(?:,|and|&)\\s*(?:(?:my|the|all)\\s+){0,2}(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:notes?|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b)[^\\n]){0,200}?\\b(?:to-?\\s?dos?|todos?|tasks?)\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "todo.delete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be deleted",
        "rank": 22
      },
      {
        "intent": "delete_item",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b",
          "\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\s*(?:,|and|&)\\s*(?:(?:my|the|all)\\s+){0,2}(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:contacts?|address\\sbook))\\b)[^\\n]){0,200}?\\b(?:reminders?|alarms?)\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "reminder.delete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be deleted",
        "rank": 23
      },
      {
        "intent": "delete_item",
        "unless_planned": ["*"],
        "unless": [
          "\\b(?:and|then)\\s+(?:also\\s+|then\\s+)?(?:add|remind|send|tell|e-?mail|call|open|make|create|move|change|cancel|delete|remove|save|write|play|show|generate|search)\\b",
          "\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\s*(?:,|and|&)\\s*(?:(?:my|the|all)\\s+){0,2}(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?)|(?:contacts?|address\\sbook))\\b"
        ],
        "find": [
          "^\\W*<<polite>><<del>>\\s+(?P<which>(?:(?!\\b(?:notes?|(?:to-?\\s?dos?|todos?|tasks?)|(?:reminders?|alarms?))\\b)[^\\n]){0,200}?\\b(?:contacts?|address\\sbook)\\b[^\\n]{0,200}?)\\W*$"
        ],
        "tool": "contacts.delete",
        "args": {"which": "{{found.which|trim|cut:300}}"},
        "why": "find what should be deleted",
        "rank": 24
      },
      {
        "intent": "todo",
        "find": ["^\\W*<<show_todos>>[\\s.?!]*$"],
        "maybe": ["\\b(?P<due>today|overdue)\\b", "\\bthis\\s+(?P<due>week)\\b", "\\b(?P<done>done|completed|finished)\\b"],
        "unless": ["\\b(?:add|create|make|put|new|mark|tick|cross|complete|finish|delete|remove|change|move|rename|off|and\\s+(?:add|remind|send|then))\\b"],
        "tool": "todo.list",
        "args": {"due": "{{found.due|lower}}", "done": "{{found.done|const:true}}"},
        "why": "look at your to-do list",
        "rank": 30
      },
      {
        "intent": "reminder",
        "find": ["^\\W*<<show_reminders>>[\\s.?!]*$"],
        "unless": ["\\b(?:add|create|make|put|new|mark|tick|cross|complete|finish|delete|remove|change|move|rename|off|and\\s+(?:add|remind|send|then))\\b"],
        "tool": "reminder.upcoming",
        "args": {"hours": 744},
        "why": "look at your reminders",
        "rank": 31
      },
      {
        "intent": "notes",
        "find": ["^\\W*<<show_notes>>[\\s.?!]*$"],
        "maybe": ["\\b(?:notes?|write|written|note|noted|jot(?:ted)?)\\s+(?:down\\s+)?(?:about|on|for|with|mentioning|regarding)\\s+(?P<about>[^.?!\\n]{2,80})"],
        "unless": ["\\b(?:add|create|make|put|new|mark|tick|cross|complete|finish|delete|remove|change|move|rename|off|and\\s+(?:add|remind|send|then))\\b"],
        "tool": "notes.search",
        "args": {"query": "{{found.about|trim}}"},
        "why": "look at your notes",
        "rank": 32
      },
      {
        "intent": "change_item",
        "find": [
          "^\\W*(?:please\\s+)?(?:change|move|reschedule|postpone|push|shift|delay|set|update)\\s+(?:(?:my|the|that|this)\\s+)?(?:reminder|alarm)\\s+(?:(?:to|about|for)\\s+)?(?P<which>[^\\n]{1,200}?)\\s+(?:back\\s+)?by\\s+(?P<much><<much>>)\\W*$"
        ],
        "tool": "reminder.change",
        "args": {"reminder": "{{found.which|trim}}", "when": "{{found.much|trim}} later"},
        "why": "move the reminder",
        "rank": 40
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:change|move|reschedule|postpone|push|shift|delay|set|update)\\s+(?:(?:my|the|that|this)\\s+)?(?:reminder|alarm)\\s+(?:(?:to|about|for)\\s+)?(?P<which>[^\\n]{1,200}?)\\s+(?:back\\s+)?(?:to|until|for)\\s+(?P<when><<when>>)\\W*$"
        ],
        "tool": "reminder.change",
        "args": {"reminder": "{{found.which|trim}}", "when": "{{found.when|trim}}"},
        "why": "move the reminder",
        "rank": 41
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:change|move|reschedule|postpone|push|shift|delay|set|update)\\s+(?:my|the|that)\\s+(?P<which>[^\\n]{1,120}?)\\s+(?:reminder|alarm)\\s+(?:back\\s+)?(?:to|until|for)\\s+(?P<when><<when>>)\\W*$"
        ],
        "tool": "reminder.change",
        "args": {"reminder": "{{found.which|trim}}", "when": "{{found.when|trim}}"},
        "why": "move the reminder",
        "rank": 42
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:cancel|stop|dismiss|turn\\s+off|switch\\s+off)\\s+(?:(?:my|the|that|this)\\s+)?(?:reminder|alarm)\\s+(?:(?:to|about|for)\\s+)?(?P<which>[^\\n(]{1,200}?)\\s*(?:\\([^)\\n]{0,80}\\))?\\W*$"
        ],
        "tool": "reminder.stop",
        "args": {"reminder": "{{found.which|trim}}"},
        "why": "stop the reminder",
        "rank": 43
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:cancel|stop|dismiss|turn\\s+off|switch\\s+off)\\s+(?:my|the|that)\\s+(?P<which>[^\\n]{1,120}?)\\s+(?:reminder|alarm)\\W*$"
        ],
        "tool": "reminder.stop",
        "args": {"reminder": "{{found.which|trim}}"},
        "why": "stop the reminder",
        "rank": 44
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:mark|tick\\s+off|cross\\s+off|check\\s+off|finish|complete)\\s+(?:(?:my|the|that|this)\\s+)?(?:to-?do|task)\\s+(?P<which>[^\\n]{1,200}?)(?:\\s+(?:as\\s+|is\\s+)?(?:done|complete[d]?|finished|off))?\\W*$"
        ],
        "tool": "todo.complete",
        "args": {"todo": "{{found.which|trim}}"},
        "why": "mark the to-do as done",
        "rank": 45
      },
      {
        "intent": "change_item",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:change|move|reschedule|postpone|push|shift|delay|set|update)\\s+(?:(?:my|the|that|this)\\s+)?(?:to-?do|task)\\s+(?P<which>[^\\n]{1,200}?)\\s+(?:back\\s+)?(?:to|until|for)\\s+(?P<when><<when>>)\\W*$"
        ],
        "tool": "todo.change",
        "args": {"todo": "{{found.which|trim}}", "due": "{{found.when|trim}}"},
        "why": "move the to-do",
        "rank": 46
      },
      {
        "intent": "reminder",
        "find": [
          "(?P<when>\\b(?:at\\s+\\d{1,2}(?::\\d{2})?\\s*(?:am|pm)?|tomorrow(?:\\s+(?:morning|afternoon|evening|at\\s+\\d{1,2}(?::\\d{2})?\\s*(?:am|pm)?))?|tonight|in\\s+\\d+\\s+(?:minutes?|mins?|hours?|days?|weeks?)|on\\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|next\\s+(?:week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|every\\s+\\w+)\\b(?:(?!(?:\\s|(?<=\\s))(?:to|that|about|for)\\s)[^.!?\\n]){0,30})"
        ],
        "strip": [
          "^(?:please\\s+)?(?:set\\s+(?:a\\s+)?reminder\\s+|remind\\s+me\\s+)", "{{found.when|trim}}",
          "^(?:to|about|that)\\s+", "^[\\s,.]+", "[\\s,.]+$"
        ],
        "tool": "reminder.add",
        "args": {"text": "{{rest}}", "when": "{{found.when|trim}}"},
        "why": "the user asked for a reminder",
        "rank": 60
      },
      {
        "intent": "todo",
        "find": ["\\b(?:add|create|make|put|new|set\\s+up|save|write\\s+down|note\\s+down)\\b|^\\W*(?:a\\s+)?(?:to-?do|task)\\b"],
        "strip": [
          "^(?:please\\s+)?(?:add|create|put|make|new)\\s+(?:a\\s+|an?\\s+)?(?:to-?do|task)(?:\\s+(?:item|to\\s+my\\s+(?:list|to-?dos?)))?(?:\\s+(?:to|that\\s+says|saying|for))?\\s*[:,-]?\\s*",
          "^[\\s:-]+", "[\\s:-]+$"
        ],
        "unless_planned": ["todo.list"],
        "tool": "todo.add",
        "args": {"title": "{{rest|sentence|cut:200}}"},
        "why": "the user asked for a to-do",
        "rank": 70
      },
      {
        "intent": "notes",
        "find": ["\\b(?:make|add|take|create|write|save|jot|new|put|keep|store|turn)\\b|\\bnote\\s+(?:that|down|this|to\\s+self)\\b|^\\W*(?:a\\s+)?note\\b"],
        "unless": ["^\\W*(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:look|find|search|go\\s+through|read|open|show|list|where|which|what|when|who|did|do|does|have|is|are)\\b"],
        "strip": [
          "^(?:please\\s+)?(?:(?:make|add|take|create|write|save|jot\\s+down)\\s+(?:a\\s+|an?\\s+new\\s+)?note(?:\\s+(?:that|about|saying|of|to\\s+say))?|note(?:\\s+(?:that|down|this))?)\\s*[:,-]?\\s*",
          "^[\\s:-]+", "[\\s:-]+$"
        ],
        "unless_planned": ["notes.search"],
        "tool": "notes.add",
        "args": {"title": "{{rest|sentence|cut:60}}", "body": "{{rest|sentence}}"},
        "why": "the user asked for a note",
        "rank": 80
      }
    ],
    "labels": {
      "notes.delete": "Looking for what should be deleted…",
      "todo.delete": "Looking for what should be deleted…",
      "reminder.delete": "Looking for what should be deleted…",
      "contacts.delete": "Looking for what should be deleted…",
      "reminder.add": "Setting a reminder…", "todo.add": "Adding a to-do…", "notes.add": "Saving a note…",
      "reminder.change": "Changing the reminder…", "reminder.stop": "Stopping the reminder…",
      "todo.change": "Changing the to-do…", "todo.complete": "Marking the to-do as done…",
      "notes.change": "Changing the note…", "contacts.change": "Changing the contact…"
    },
    "adds": ["reminder.add", "todo.add", "notes.add"]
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
  "handler": "builtin:reminder-scheduler",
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
