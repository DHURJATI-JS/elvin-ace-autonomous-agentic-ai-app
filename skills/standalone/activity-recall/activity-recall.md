---json
{
  "schema_version": "1.0",
  "name": "activity-recall",
  "version": "1.0.0",
  "title": "Activity recall",
  "summary": "Answers what Elvin did, when and why: people it blocked, mail it moved, scheduled runs, repairs, and whether you approved it.",
  "description": "Activity recall answers questions about Elvin's own actions from its records: did you block this person, what did you do on your own today, why did you move that mail, what did the scheduled task do last night, who approved that. It says what was done, when, why, whether it was automatic or you approved it, and how to undo it. When nothing is recorded it says so and does not guess.",
  "category": "system",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "did you block",
      "have you blocked",
      "on your own",
      "what did you do",
      "what have you done",
      "your activity",
      "activity log",
      "who approved",
      "did i approve",
      "why did you block",
      "why did you move"
    ],
    "patterns": [
      "\\b(?:did|have|has)\\s+(?:you|elvin|the\\s+ai|it)\\b.{0,40}\\b(?:block|unblock|delet|remov|mov|send|sent|hid|clean|restart|repair|shut|archiv|mut|pair|unload|cancel|run|ran|creat|draft|open)\\w*\\b",
      "\\bwhat\\s+(?:did|have|has)\\s+(?:you|elvin|the\\s+ai|it)\\b.{0,40}\\b(?:do|done|chang\\w*|repair\\w*|fix\\w*|block\\w*|send|sent|delet\\w*|mov\\w*)\\b",
      "\\bwhy\\s+(?:did|have|has)\\s+(?:you|elvin|the\\s+ai|it)\\b.{0,40}\\b(?:block|unblock|delet|remov|mov|send|sent|hid|clean|restart|repair|shut|archiv|mut|pair|unload|cancel)\\w*\\b",
      "\\bwhy\\s+(?:is|was|are|were)\\b.{0,60}\\b(?:blocked|moved|hidden|deleted|in\\s+(?:the\\s+)?(?:spam|quarantine))\\b",
      "\\b(?:scheduled|automatic)\\s+(?:task|action|job|run)s?\\b.{0,30}\\b(?:do|did|done|ran|finish\\w*|work\\w*|fail\\w*)\\b",
      "\\bwhat\\s+did\\s+(?:the|my|that)\\s+(?:scheduled|automatic)\\b",
      "\\bwho\\s+(?:blocked|deleted|moved|sent|approved|changed|removed)\\b",
      "\\b(?:was|were)\\s+(?:that|this|it|they)\\s+(?:approved|automatic|done\\s+automatically)\\b",
      "\\bdid\\s+i\\s+(?:approve|allow|decline|agree)\\b"
    ],
    "intents": []
  },
  "inputs": {
    "type": "object",
    "properties": {
      "request": {
        "type": "string",
        "description": "The question in your own words",
        "minLength": 1,
        "maxLength": 2000
      },
      "actor": {
        "type": "string",
        "description": "ai: only what was automatic",
        "enum": [
          "any",
          "ai",
          "user"
        ]
      },
      "kind": {
        "type": "string",
        "description": "Only this kind of action",
        "enum": [
          "block",
          "mail",
          "message",
          "file",
          "device",
          "schedule",
          "repair",
          "skill",
          "memory",
          "code",
          "other"
        ]
      },
      "since": {
        "type": "string",
        "description": "From when, e.g. today, last night, 7d or a date",
        "maxLength": 40
      }
    },
    "required": [
      "request"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "answer": {
        "type": "string",
        "description": "What was done, when, why, who decided and how to undo it"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "activity.search"
  ],
  "procedure": [
    {
      "id": "find",
      "title": "Look through Elvin's own records",
      "tool": "activity.search",
      "args": {
        "query": "{{input.request}}",
        "actor": "{{input.actor}}",
        "kind": "{{input.kind}}",
        "since": "{{input.since}}",
        "limit": 10
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "automatic",
      "title": "Look for what was automatic",
      "tool": "activity.search",
      "args": {
        "query": "{{input.request}}",
        "actor": "ai",
        "since": "{{input.since}}",
        "limit": 8
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "network": "none",
    "boundaries": [
      "Only reads: it never blocks, unblocks, restores or deletes anything.",
      "Says only what is recorded. Without a record it says so and does not guess.",
      "What it reads is private and stays in this app."
    ]
  },
  "limits": {
    "max_runtime_s": 60,
    "max_steps": 2,
    "max_calls_per_hour": 120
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
      "prompt": "Did you block Priya?",
      "expected": "Yes or no, when, why and who decided, and how to unblock",
      "inputs": {
        "request": "Did you block Priya?",
        "kind": "block"
      }
    },
    {
      "prompt": "What did you do on your own today?",
      "expected": "A list of today's automatic actions",
      "inputs": {
        "request": "What did you do on your own today?",
        "actor": "ai",
        "since": "today"
      }
    },
    {
      "prompt": "Why did you move that mail from the bank?",
      "expected": "The folder, the reason and how to move it back",
      "inputs": {
        "request": "Why did you move that mail from the bank?",
        "kind": "mail"
      }
    },
    {
      "prompt": "What did the scheduled task do last night?",
      "expected": "The task, its outcome and any error",
      "inputs": {
        "request": "What did the scheduled task do last night?",
        "kind": "schedule"
      }
    }
  ],
  "disclaimer": "From Elvin's own records; things you did outside Elvin are not in them."
}
---
# Activity recall

## What it is

Elvin's memory of its own actions. It reads the records the app keeps anyway: blocked people, mail it sorted, messages and
files, scheduled runs, repairs, and approvals with your decision.

## When to use

Use it in any chat when you want to know whether Elvin did something, what it did on its own, why, or who decided.

## How to use

Ask in your own words. Name the person, file or device if you can, and a time if it matters ("today", "last night").

## Instructions

- If the question is about this conversation itself (a text you wrote, an answer, a suggestion), answer it from the chat and leave the records out.
- Otherwise answer only from what the skill found. Never guess, and never say something was done that is not in the list.
- Answer the question first, with yes or no when it is a yes/no question. Then say what was done, when, why, and who decided.
- Who decided: "automatic" means Elvin did it on its own without asking. "You approved it" means the user agreed in a dialog. Say this plainly for every action you name.
- A word under "not_found" appears in no record. If it is a person, file or device from the question, the answer is that nothing is recorded about it. Say how far back you looked ("looked_back_to"). Do not offer records about somebody else as if they were the answer; you may mention one in a separate sentence.
- "Declined", "did not answer in time" and "waits for your approval" mean that it was not done.
- If "could_not_read" is there, say which records could not be read, so the answer may be incomplete.
- For "what did you do on your own", use the list "automatic": newest first, at most eight, and say if there are more. If there are none, say that nothing was done automatically.
- End with how to undo it, if it can be undone:
  - a blocked person: say "unblock" and the name in the chat, or open the Mail page, Blocked people. A block on the site itself must also be lifted there.
  - mail that was moved: open the Mail page, choose the folder (spam, quarantine or blocked) and move it back to the inbox.
  - a file: Files page, recycle bin, Restore. An older version is under the file's versions.
  - a scheduled action: the Scheduled page shows its log; a later run can be cancelled there.
  - a device or browser that was blocked: Devices page, Unblock.
  - a skill that was unloaded: Skills page, Load.
  - sent messages, finished commands and repairs cannot be undone: say so.
- Do not undo anything yourself. Offer it in one short question.

## Safety & limits

- Read-only and private: nothing it reads leaves the app.
- It looks back 90 days unless you name a time.
- At most 120 questions per hour.

## Examples

- "Did you block Priya?": yes or no, when and why, and how to unblock.
- "What did you do on your own today?": the automatic actions of today.
- "Why did you move that mail from the bank?": the folder and the reason.
- "What did the scheduled task do last night?": its outcome.
