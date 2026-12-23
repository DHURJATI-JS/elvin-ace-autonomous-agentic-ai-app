---json
{
  "schema_version": "1.0",
  "name": "social-guard",
  "version": "1.1.2",
  "title": "Social guard",
  "summary": "Sends social messages only after confirmation and shields you from ads, scams, manipulation and lies on e-mail, WhatsApp and Telegram, with wellbeing-aware quarantine.",
  "description": "The social guard scans your e-mail inbox and your chats on WhatsApp Web and Telegram Web (in the built-in browser or on a paired device, where you log in yourself) and checks messages against the knowledge base of scam, phishing, manipulation, lying and spam techniques. Advertising, promotions, scams and manipulation are flagged; if your profile lists sensitivities such as PTSD or OCD, harmful content is hidden immediately into a reversible quarantine and one batched approval asks whether to block or delete. Sending messages and blocking senders always need your confirmation.",
  "category": "social",
  "builtin": false,
  "permanent": false,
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
