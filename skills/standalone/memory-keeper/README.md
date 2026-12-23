# Memory keeper

> Remembers things about you that you want the assistant to keep, and finds them again in any chat.

## What it does

- Saves likes, dislikes, preferences, people, goals, routines, health notes, events and facts you tell it.
- Finds them again by meaning, across all your chats.
- Forgets what you tell it to forget: one fact, everything about a topic, or everything about you. A dialog lists exactly
  which memories would go, and you untick what should stay.
- Shows everything by category on the Memory page, where you can edit or delete it.

Moods are kept only for about six hours, so advice never relies on how you felt yesterday.

## When the AI uses it

When you ask it to remember or forget something, or ask what it knows about you or a topic.

- “Remember that I'm vegetarian”
- “What do you know about me?”
- “Do you remember my sister's birthday?”
- “Forget that I like green tea”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `task` | text: remember, recall or forget | yes | Save something, look something up, or delete it |
| `content` | text, up to 2,000 characters | no | What to remember; needed to save |
| `kind` | text: like, dislike, emotion, health, goal, relationship, routine, preference, fact or event | no | Category; default fact |
| `query` | text, up to 500 characters | no | What to look for or what to forget (“all” = everything about you); needed to recall and to forget |

**You get:** a confirmation of what was saved, or the memories that match your question.

## What needs approval

- `memory.forget`: every time. The dialog lists each memory that would go; nothing is deleted before you approve. More than
  10 at once also need your password (`LIMIT_DELETE_WITHOUT_PASSWORD`).

Saving and searching need no approval.

## Limits and safety

- Memories are encrypted on this PC and are never shared.
- At most 20,000 memories (`LIMIT_MEMORIES_TOTAL`).
- Forgetting cannot be undone. The chats in which you said something stay until you delete them.
- No internet needed.
- Run limits: at most 3 steps, 60 seconds per run and 200 runs per hour.

## Version

Version **1.2.1** · built-in skill, file `memory-keeper.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `forget`: deleting something from the memory (“forget that I like green tea”). Tools: `memory.forget`, `memory.search`
- `memory`: remembering something the user says (“please remember this: I like short summaries”). Tools: `memory.remember`, `memory.search`

Simple requests work without an AI model, through quick steps with `memory.forget`, `memory.remember`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `memory-keeper.md`. Steps that can need
your approval ask every time.
