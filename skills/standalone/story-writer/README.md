# Story writer

> Writes stories, poems and scripts in the length, tone and style you ask for.

## What it does

- Makes up stories, fairy tales, poems (haiku, sonnets, limericks or free verse) and film or stage scripts.
- Follows the length, tone, audience and characters you name, and chooses the rest itself.
- Continues, finishes or rewrites a piece from the same chat and keeps its characters and facts.

It has no steps and uses no tools: its instructions guide how the AI writes the answer.

## When the AI uses it

When you ask for something made up, or want to go on with a piece from the chat.

- “Write a bedtime story about a dragon who is afraid of fire, for a 5 year old”
- “Write a sad haiku about the last day of summer”
- “Write a funny film script about two thieves who are stuck in a lift”
- “Continue the story with a surprise ending”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 4,000 characters | yes | What to write about |
| `form` | text: story, poem or script | no | What kind of text |
| `length` | text: short, medium or long | no | About 300, 800 or 1,500 words; short when missing |
| `tone` | text, up to 120 characters | no | For example funny, dark or like a fairy tale |
| `audience` | text, up to 120 characters | no | Who it is for, for example a 5 year old |
| `characters` | text, up to 500 characters | no | Characters that must appear |

You do not fill these in: the AI takes them from your request.

**You get:** the piece with a title, and one line that says what was chosen for you.

## What needs approval

Nothing: it only writes in the chat. It saves, sends and publishes nothing.

## Limits and safety

- A very long piece comes in parts: ask it to continue.
- Pieces for children stay gentle, with no cruelty or frightening detail.
- It writes new text and does not copy passages from existing books, songs or films.
- It does not invent scandals about real people.
- The text is written by AI: read it through before you publish it.
- Run limits: it guides at most 60 answers per hour.

## Version

Version **1.0.0** · built-in skill, file `story-writer.md` · needs Elvin Ace 1.0.0 or newer

## Routing

The skill file has no `routing`: its trigger phrases and its description choose it.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `story-writer.md`. Steps that can need
your approval ask every time.
