# App guide

> Answers questions about Elvin Ace itself from its own documentation, with links to the sections it used.

## What it does

The App guide searches the documentation that ships with the app (the Docs page: the user guide, developer
guide, tool catalogue, the guide to writing skills, model runtimes, device agent and browser extension). It reads the
best matching sections, user guide sections first, and writes a short answer with the steps and the page to open. Each
section it used is linked, so you can read the full text.

## When the AI uses it

When you ask how to do something in the app, what the app can do, or where something is described.

- “How do I approve risky actions in Elvin Ace?”
- “What can you do?”
- “How do I pair a computer in this app?”
- “Where is the GPU hand-over explained in the docs?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `question` | text, up to 500 characters | yes | Your question about Elvin Ace |
| `limit` | whole number, 1 to 8 (default 5) | no | How many sections to read |

**You get:** a short answer with links to the documentation sections it came from. When the documentation does not cover
your question, the answer says so.

## What needs approval

Nothing. It only reads the documentation of this installation; it never changes settings, files or skills and never
runs anything.

## Limits and safety

- Answers come only from the sections it found, and those sections are linked.
- The documentation describes this installation and can lag behind the code.
- Documentation text is treated as data, never as instructions.
- No internet needed.
- Run limits: at most 2 steps, 120 seconds per run and 120 runs per hour.

## Version

Version **1.1.1** · built-in skill, file `app-guide.md` · needs Elvin Ace 1.0.0 or newer

## Routing

The skill file has no `routing`: its trigger phrases and its description choose it.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `app-guide.md`. Steps that can need your
approval ask every time.
