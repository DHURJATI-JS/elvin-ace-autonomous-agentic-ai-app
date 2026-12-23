# Knowledge teacher

> Teaches Elvin Ace to recognise a new scam, manipulation trick or other technique that you describe.

## What it does

- Checks whether the technique is already in the shared knowledge base.
- If it is new, stores how it works, its typical phrases and where you learned it.
- Asks you to confirm it. From then on the guards that check your mail, messages and posts use it.

The knowledge base is shared by every skill. Techniques the AI works out on its own stay “pending” until you review them
on the Knowledge page; advice from trusted organisations is activated automatically.

## When the AI uses it

When you describe a new scam or trick, or ask it to learn a technique.

- “New scam: people call pretending to be my energy company and ask for a refund code”
- “Learn this: a message that says act within 10 minutes is a pressure trick”
- “I want to teach you a manipulation technique called love bombing”
- “Remember this trick: fake parcel texts with a tracking link”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `domain` | text, 2 to 32 lowercase letters, digits or dashes | yes | The area, for example scam, manipulation, phishing or spam |
| `title` | text, up to 200 characters | yes | Short name of the technique |
| `description` | text, 10 to 4,000 characters | yes | How it works and how to recognise it |
| `phrases` | list of text, up to 50 | no | Typical phrases |
| `source_ref` | text, up to 500 characters | no | Where you learned it, for example a link |

**You get:** a note that the technique was saved and waits for your confirmation, or that it was already known.

## What needs approval

No tool in this skill needs approval before it runs, but what you teach becomes active only after you confirm it in a
dialog that shows the technique and its phrases. No password is needed.

## Limits and safety

- Detection rules are heuristics: they can flag an innocent message or miss a new trick.
- At most 5,000 knowledge items (`LIMIT_KNOWLEDGE_ITEMS`).
- Nothing leaves your PC.
- Run limits: at most 2 steps, 120 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `knowledge-teacher.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `knowledge`: teaching the app a new scam or manipulation trick (“I want to teach you a new trick”). Tools: `knowledge.learn`, `knowledge.search`, `knowledge.match`

Simple requests work without an AI model, through quick steps with `knowledge.search`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `knowledge-teacher.md`. Steps that can
need your approval ask every time.
