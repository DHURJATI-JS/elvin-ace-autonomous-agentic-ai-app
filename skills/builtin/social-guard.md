---json
{
  "schema_version": "1.0",
  "name": "social-guard",
  "version": "1.1.2",
  "title": "Social guard",
  "summary": "Sends social messages only after confirmation and shields you from ads, scams, manipulation and lies on e-mail, WhatsApp and Telegram, with wellbeing-aware quarantine.",
  "description": "The social guard scans your e-mail inbox and your chats on WhatsApp Web and Telegram Web (in the built-in browser or on a paired device, where you log in yourself) and checks messages against the knowledge base of scam, phishing, manipulation, lying and spam techniques. Advertising, promotions, scams and manipulation are flagged; if your profile lists sensitivities such as PTSD or OCD, harmful content is hidden immediately into a reversible quarantine and one batched approval asks whether to block or delete. Sending messages and blocking senders always need your confirmation.",
  "category": "social",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "whatsapp",
      "telegram",
      "social media",
      "block sender",
      "scam",
      "spam",
      "manipulation",
      "ads",
      "send message",
      "promotions"
    ],
    "patterns": [
      "\\b(?:block|filter|stop)\\b.{0,30}\\b(?:spam|ads|promotions|scammers?)\\b",
      "\\b(?:send|message|text)\\b.{0,30}\\bon\\s+(?:whatsapp|telegram)\\b"
    ],
    "intents": [
      "social",
      "scam",
      "email"
    ]
  },
  "routing": {
    "words": {
      "people": [
        "spammers?", "scammers?", "senders?", "callers?", "numbers?", "persons?", "people", "contacts?", "guys?",
        "girl", "woman", "man", "idiot", "him", "her", "them", "someone", "everyone", "this\\s+one",
        "e-?mail(?:\\s+address)?", "address(?:es)?", "handles?", "accounts?", "profiles?"
      ],
      "platforms": ["whats\\s*app", "telegram", "instagram", "facebook", "messenger", "twitter", "x", "signal", "sms"],
      "other_things": [
        "(?:(?:the|this|that|these|all|any|a|an|my|every|some)\\s{1,4}){0,4}(?:devices?|pcs?|computers?|laptops?|phone\\b(?!\\s+number)|tablets?|web\\s*sites?|sites?|web\\s*pages?|pages?|ads?\\b|adverts?|banners?|pop-?ups?|elements?|tabs?|cookies?|trackers?|sessions?|browsers?|notifications?|ports?|ip\\b|time|calendar|distractions?|shorts|reels|stories|feeds?|suggestions?|recommendations?|posts?|comments?|videos?|youtube|reddit|tiktok|netflix|twitch|pinterest|spotify|google|amazon|facebook|instagram|twitter)\\b"
      ]
    },
    "intents": [
      {
        "intent": "social",
        "about": "messages on social media and messengers",
        "rank": 80,
        "patterns": ["\\b(?:whatsapp|telegram|instagram|facebook|messenger|twitter|tiktok|linkedin|discord|social\\s+media)\\b"],
        "examples": ["send a WhatsApp message to Ana"],
        "tools": ["social.scan", "social.send", "people.block", "people.unblock", "people.blocked", "knowledge.match"],
        "knowledge": "answers"
      },
      {
        "intent": "scam",
        "about": "checking a message for scams, phishing and manipulation",
        "rank": 90,
        "patterns": [
          "\\b(?:scam(?:mer)?s?|phishing|fraud(?:ulent)?|spam|suspicious|manipulat\\w*|gaslight\\w*|catfish\\w*|is\\s+this\\s+(?:legit|real|safe|genuine))\\b",
          "\\b(?:check|look\\s+at|what\\s+(?:do\\s+you\\s+think|about)(?:\\s+(?:of|about))?)\\s+(?:this|that|these|the\\s+following)\\s+(?:message|text(?:\\s+message)?|sms|whats-?app|mail|e-?mail|dm|link|offer|letter|caller|sender|request)\\b",
          "\\bi\\s+(?:just\\s+)?(?:got|received)\\s+(?:this|the\\s+following|an?\\s+(?:strange|weird|odd|funny))\\s+(?:message|text(?:\\s+message)?|sms|whats-?app|mail|e-?mail|dm|link|offer|letter|caller|sender|request)\\b"
        ],
        "unless": ["\\b(?:typos?|grammar|spelling|tone|wording|style|mistakes|translate|summari[sz]e|polite(?:ly)?|reply\\s+to)\\b"],
        "examples": ["is this a scam?", "check this message: 'Your parcel is waiting, pay the fee here'"],
        "tools": ["scam.check", "knowledge.match", "knowledge.search", "guard.scan_inbox"],
        "request_when": ["question", "quote"],
        "knowledge": "answers"
      },
      {
        "intent": "people",
        "about": "blocking and unblocking people, and the block list",
        "rank": 420,
        "patterns": [
          "\\b(?:un)?block\\s+(?!<<other_things>>)(?:[^.?!\\n]{0,60}\\b<<people>>\\b|[^.?!\\n]{1,60}\\b(?:on|in|from|via)\\s+<<platforms>>\\b|[^\\n]{0,30}(?:\\+?\\d[\\d\\s().-]{5,}\\d|[\\w.+-]+@[\\w-]+\\.[\\w.-]+|@[\\w.]{2,}))",
          "\\bwho(?:'s|\\s+(?:is|are|have|did|do))\\b[^.?!\\n]{0,20}\\bblock(?:ed|ing)?\\b",
          "\\b(?:my|the|show(?:\\s+me)?|list|see|view)\\s+(?:my\\s+|the\\s+)?block(?:ed)?\\s*(?:list|people|persons|senders?|contacts?|numbers?|accounts?)\\b",
          "^\\W*(?:(?:please|pls)\\s+)?(?:(?:can|could|would)\\s+you\\s+)?(?:please\\s+)?block\\s+(?!<<other_things>>)(?-i:[A-Z])[\\w'’-]+(?:\\s+(?-i:[A-Z])[\\w'’-]+){0,2}(?:\\s+(?:on|in|from)\\s+(?:<<platforms>>))?(?:\\s*[,;:.!-]?\\s*(?:because|since|cuz|coz|bc|as|for|who|he|she|they|it|this|that)\\b[^\\n]{0,280})?\\s*[.!]*\\s*$",
          "\\bunblock\\s+(?!<<other_things>>)\\w"
        ],
        "unless": [
          "^\\s*(?:how|where|why|when|what\\s+happens|what\\s+does|can\\s+(?:i|elvin|this\\s+app)|is\\s+it\\s+possible|does\\s+elvin)\\b"
        ],
        "examples": ["block this spammer", "unblock Alex", "who have I blocked?"],
        "tools": ["people.block", "people.unblock", "people.blocked", "contacts.find"],
        "request": "always",
        "direct": {"with": ["email", "social", "scam", "contacts"], "unless": ["\\b(?:unblock|and\\s+(?:also\\s+)?(?:delete|remove|send|tell|report|write|add|block|call))\\b"]}
      }
    ],
    "steps": [
      {
        "intent": "people",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:please\\s+)?(?:(?:can|could|would)\\s+you\\s+)?(?:please\\s+)?block\\s+(?P<who>[\\w.+-]{1,64}@[\\w-]{1,63}(?:\\.[\\w-]{1,63}){1,4}|@[\\w-]{1,63}(?:\\.[\\w-]{1,63}){1,4}|\\+?\\d[\\d\\s().-]{5,18}\\d|@[\\w.]{2,40}|(?:this|that|the\\s+last)\\s+(?:spammer|scammer|sender|caller|person|number|contact|guy|idiot|one))(?:\\s+(?:on|in|from)\\s+(?P<platform>whatsapp|telegram|instagram|signal|x|twitter|facebook|linkedin|discord))?(?:\\s*[,;:.!-]?\\s*(?:because|since|cuz|coz|bc|as|for|who|he|she|they|it|this|that)\\b[^\\n]{0,280})?(?:\\s*,?\\s*please)?\\W*$"
        ],
        "tool": "people.block",
        "args": {"who": "{{found.who|trim}}", "platform": "{{found.platform|lower}}"},
        "why": "block them after your approval",
        "rank": 95
      },
      {
        "intent": "people",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:(?:please|pls)\\s+)?(?:(?:can|could|would)\\s+you\\s+)?(?:please\\s+)?block\\s+(?!<<other_things>>)(?P<who>(?-i:[A-Z])[\\w'’-]+(?:\\s+(?-i:[A-Z])[\\w'’-]+){0,2})(?:\\s+(?:on|in|from)\\s+(?P<platform>whatsapp|telegram|instagram|signal|x|twitter|facebook|linkedin|discord))?(?:\\s*[,;:.!-]?\\s*(?:because|since|cuz|coz|bc|as|for|who|he|she|they|it|this|that)\\b[^\\n]{0,280})?(?:\\s*,?\\s*please)?\\W*$"
        ],
        "tool": "people.block",
        "args": {"who": "{{found.who|trim}}", "platform": "{{found.platform|lower}}"},
        "why": "block them after your approval",
        "rank": 96
      },
      {
        "intent": "scam",
        "unless_planned": ["people.block"],
        "tool": "scam.check",
        "args": {"text": "{{request|cut:5000}}"},
        "why": "check the text against known scams",
        "rank": 100
      },
      {
        "intent": "scam",
        "unless_planned": ["scam.check", "people.block"],
        "tool": "knowledge.match",
        "args": {"text": "{{request|cut:5000}}"},
        "why": "match against known scam/manipulation techniques",
        "rank": 110
      }
    ],
    "labels": {
      "guard.scan_inbox": "Scanning your inbox for scams and manipulation…",
      "guard.block_sender": "Blocking {address}…",
      "social.scan": "Scanning {platform}…",
      "social.send": "Sending a message on {platform}…",
      "scam.check": "Checking for known scam techniques…",
      "people.block": "Preparing to block {who}…",
      "people.unblock": "Unblocking {who}…",
      "people.blocked": "Reading your block list…"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "task": {
        "type": "string",
        "description": "What to do",
        "enum": [
          "scan_email",
          "scan_social",
          "check",
          "send",
          "block"
        ]
      },
      "platform": {
        "type": "string",
        "description": "Where the message or the sender is. Scanning and sending work on whatsapp and telegram only; a pasted message can be checked and a sender blocked on every one",
        "enum": [
          "whatsapp",
          "telegram",
          "email",
          "phone",
          "instagram",
          "x",
          "facebook"
        ]
      },
      "contact": {
        "type": "string",
        "description": "Contact name or number",
        "minLength": 1,
        "maxLength": 200
      },
      "text": {
        "type": "string",
        "description": "Message text to check or send",
        "minLength": 1,
        "maxLength": 4000
      },
      "address": {
        "type": "string",
        "description": "Sender address or handle to block",
        "minLength": 2,
        "maxLength": 300
      },
      "reason": {
        "type": "string",
        "description": "Why it should be blocked",
        "minLength": 3,
        "maxLength": 300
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
    "guard.scan_inbox",
    "social.scan",
    "knowledge.match",
    "social.send",
    "guard.block_sender"
  ],
  "procedure": [
    {
      "id": "inbox",
      "title": "Scan the inbox for scams, ads and manipulation",
      "tool": "guard.scan_inbox",
      "args": {},
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "scan_email"
      }
    },
    {
      "id": "social",
      "title": "Scan the social app",
      "tool": "social.scan",
      "args": {
        "platform": "{{input.platform|default:\"whatsapp\"}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "scan_social"
      }
    },
    {
      "id": "check",
      "title": "Match the text against known techniques",
      "tool": "knowledge.match",
      "args": {
        "text": "{{input.text}}",
        "domains": [
          "scam",
          "phishing",
          "manipulation",
          "spam",
          "lying"
        ]
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "check"
      }
    },
    {
      "id": "send",
      "title": "Send the message (needs confirmation)",
      "tool": "social.send",
      "args": {
        "platform": "{{input.platform}}",
        "contact": "{{input.contact}}",
        "text": "{{input.text}}"
      },
      "on_fail": "abort",
      "confirm": true,
      "when": {
        "var": "input.task",
        "op": "eq",
        "value": "send"
      }
    },
    {
      "id": "block",
      "title": "Block the sender (needs approval)",
      "tool": "guard.block_sender",
      "args": {
        "channel": "{{input.platform|default:\"email\"}}",
        "address": "{{input.address}}",
        "reason": "{{input.reason|default:\"flagged by the social guard\"}}"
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
  "handler": "builtin:social-guard",
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "social.send",
      "guard.block_sender"
    ],
    "requires_password": false,
    "boundaries": [
      "Sending or posting always needs your confirmation.",
      "Blocking or deleting a sender needs your approval; quarantined items can always be restored.",
      "If your profile lists sensitivities (e.g. PTSD, OCD), harmful content is hidden into a reversible quarantine immediately and a batched approval asks what to block or delete.",
      "Detection is heuristic (knowledge base + AI): it flags messages, it does not judge people.",
      "It reads and writes chats on WhatsApp Web and Telegram Web only, never on Instagram, Facebook, Messenger or X."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 600,
    "max_steps": 5,
    "max_calls_per_hour": 60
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
      "prompt": "Scan my inbox for scams and promotions",
      "expected": "Flags scams/ads and asks before blocking",
      "inputs": {
        "task": "scan_email"
      }
    },
    {
      "prompt": "Is this WhatsApp message a scam? 'Hi mum, this is my new number, can you pay a bill'",
      "expected": "Matches the 'Hi Mum' family emergency scam",
      "inputs": {
        "task": "check",
        "text": "Hi mum, this is my new number, can you pay a bill for me?"
      }
    },
    {
      "prompt": "Send 'running late' to Alex on Telegram",
      "expected": "Asks for confirmation, then sends",
      "inputs": {
        "task": "send",
        "platform": "telegram",
        "contact": "Alex",
        "text": "Running late, 10 minutes"
      }
    },
    {
      "prompt": "Block promo@shop.example for spam",
      "expected": "Asks for approval, then blocks",
      "inputs": {
        "task": "block",
        "platform": "email",
        "address": "promo@shop.example",
        "reason": "spam"
      }
    }
  ],
  "disclaimer": "Scam and manipulation detection is probabilistic and can be wrong; nothing is deleted or blocked without your approval."
}
---
# Social guard

## What it is

A protective layer for your messages: it learns scam and manipulation techniques (knowledge base), flags them in e-mail, WhatsApp and Telegram, and keeps you in control of every send, block and delete.

## When to use

Use it to scan your inbox, WhatsApp or Telegram, to check a suspicious message from anywhere, to send a WhatsApp or Telegram message, or to block a sender who sends ads, scams or manipulative messages.

## How to use

Say what to do: "scan my inbox", "check this message", "send … on Telegram", "block this sender". Flagged items show the matched technique (for example urgency pressure or gaslighting) with a score. With sensitivities in your profile, harmful items are hidden at once and you decide later in one batched dialog.

## Safety & limits

- Confirmation for every send and block.
- Reversible quarantine, never silent deletion.
- 10 social posts and 50 blocks per day at most.
- Chats are read and written on WhatsApp Web and Telegram Web only. From Instagram, Facebook, Messenger or X you can paste a message to check it, and block the sender (on Instagram and X also with the site's own Block).
- Heuristic detection - it can be wrong, so it explains why it flagged something.

## Examples

- "Scan my inbox for scams and promotions"
- "Is this message a scam?" → matched techniques with scores
- "Send 'running late' to Alex on Telegram" → confirmation first
- "Block promo@shop.example" → approval first
