# Reminder scheduler

> Sets reminders and to-dos from everyday sentences, lists them and ticks them off.

## What it does

- Understands times like “tomorrow at 9”, “in 20 minutes” or “every Monday at 8:00”, in your time zone.
- Sends a notification to every logged-in device when a reminder is due.
- Adds to-dos with an optional due date, shows your open to-dos with the reminders of the next three days, and marks a
  to-do done.

- Deletes notes, to-dos, reminders and contacts when you say so: one by its words, “the finished ones”, or all of them.

The AI also looks at your reminders when it plans your day.

## When the AI uses it

When you ask to be reminded of something, or talk about your to-do list.

- “Remind me tomorrow at 9 to call the dentist”
- “Set a reminder every Monday at 8:00 to water the plants”
- “Add renew passport to my to-do list for next month”
- “What's on my to-do list?”
- “Delete all finished to-dos”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `action` | text: remind, todo, list or complete | yes | What to do; what it is about goes into `text` |
| `text` | text, up to 500 characters | no | What it is about |
| `when` | text, up to 120 characters | no | When, in plain words; a time inside your sentence works too |
| `due` | text, up to 120 characters | no | Due date of a to-do |
| `todo_id` | whole number | no | The to-do to mark done |

**You get:** the new reminder or to-do with its exact time and a link to it, or the list of what is open.

## What needs approval

- `notes.delete`, `todo.delete`, `reminder.delete`, `contacts.delete`: every time. The dialog lists each thing with a tick;
  only what stays ticked is deleted, and it cannot be undone. More than 10 at once also need your password
  (`LIMIT_DELETE_WITHOUT_PASSWORD`).

Adding, changing and ticking off need no approval.

## Limits and safety

- Reminders fire only while Elvin Ace is running: set a phone alarm as well for anything critical.
- At most 1,000 reminders and 5,000 to-dos (`LIMIT_REMINDERS_TOTAL`, `LIMIT_TODOS_TOTAL`).
- No internet needed.
- Run limits: at most 4 steps, 60 seconds per run and 200 runs per hour.

## Version

Version **1.3.1** · built-in skill, file `reminder-scheduler.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `delete_item`: deleting notes, to-dos, reminders and contacts (“delete my note about the boiler”). Tools: `notes.delete`, `todo.delete`, `reminder.delete`, `contacts.delete` and 4 more
- `change_item`: changing, moving or stopping a reminder, to-do, note or contact that exists (“move my dentist reminder to 5 pm”). Tools: `reminder.change`, `reminder.stop`, `todo.change`, `todo.complete` and 6 more
- `reminder`: reminders and alarms (“remind me in 2 hours to check the oven”). Tools: `reminder.add`, `todo.add`, `reminder.change`, `reminder.stop` and 1 more
- `todo`: the to-do list (“add a to-do: buy milk”). Tools: `todo.add`, `todo.list`, `todo.complete`, `todo.change`
- `notes`: saving and finding notes (“make a note: herb garden ideas”). Tools: `notes.add`, `notes.search`, `notes.change`

Simple requests work without an AI model, through quick steps with `notes.delete`, `todo.delete`, `reminder.delete`, `contacts.delete`, `todo.list`, `reminder.upcoming`, `notes.search`, `reminder.change`, `reminder.stop`, `todo.complete`, `todo.change`, `reminder.add`, `todo.add`, `notes.add`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `reminder-scheduler.md`. The version
inside the app also has program code, so some of the behaviour described above is simpler here. Steps that can need
your approval ask every time.
