# Activity recall

> Answers what Elvin did, when and why, and whether you approved it.

## What it does

Reads the records the app keeps of its own actions and answers from them:

- people and senders that were blocked, with the reason;
- mail that was moved to spam, quarantine or the blocked folder;
- messages, files, devices, skills and repairs of Elvin's own connections;
- scheduled actions and how they ended;
- approvals, and whether you agreed, declined or did not answer.

It says for each action whether it was automatic or you approved it, and how to undo it. If nothing is recorded, it says
so and does not guess.

## When the AI uses it

When you ask in any chat about something Elvin did.

- “Did you block Priya?”
- “What did you do on your own today?”
- “Why did you move that mail from the bank?”
- “What did the scheduled task do last night?”
- “Did I approve that?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | Your question |
| `actor` | text: any, ai or user | no | `ai` shows only what was automatic |
| `kind` | text: block, mail, message, file, device, schedule, repair, skill, memory, code or other | no | Only this kind of action |
| `since` | text, for example today, last night, 7d or a date | no | From when; 90 days back when missing |

You do not fill these in: the AI takes them from your question.

**You get:** what was done, when, why, who decided, and how to undo it.

## What needs approval

Nothing: it only reads. It never blocks, unblocks, restores or deletes anything; ask for that separately.

## Limits and safety

- It knows only what Elvin recorded. What you did outside Elvin is not in it.
- It looks back 90 days unless you name a time (`ACTIVITY_SEARCH_DAYS`).
- What it reads is private and stays in the app.
- Sent messages, finished commands and repairs cannot be undone.
- Run limits: at most 2 steps, 60 seconds per run and 120 runs per hour.

## Version

Version **1.0.0** · built-in skill, file `activity-recall.md` · needs Elvin Ace 1.0.0 or newer

## Routing

The skill file has no `routing`: its trigger phrases and its description choose it.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `activity-recall.md`. Steps that can
need your approval ask every time.
