# Skill builder

> Makes a new skill from your description, tests it and asks you to approve it before it is installed.

## What it does

- Looks for installed skills that are close first, and names them in the answer.
- Writes the skill file from your description, using only tools that already exist. Skills never contain program code.
- Writes a README.md for the new skill, shown on the Skills page.
- Runs the same checks as for an uploaded skill: a virus scan, every integrity check and a dry run of each example. If
  the first draft fails, it fixes it once with the errors.
- Shows you the test report. The skill is installed only after you approve it.
- Never adds a second skill of the same kind: it offers to update your own one instead, or names the built-in skill that
  already does the job.

It also helps when you keep asking for the same kind of task: after three times and one successful run, the app offers
to turn it into a skill.

## When the AI uses it

When you ask for a new skill, or want to turn a task into one.

- “Make a skill that searches the web for a topic and saves the summary as a note”
- “Create a skill that turns meeting notes into to-dos”
- “Turn this into a skill”
- “I want a new skill for my weekly report”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | What the new skill should do |

**You get:** a dialog with the full test report and the skill file. Once you approve, the skill is loaded and appears on
the Skills page with its checksum; if the checks fail, you get the list of problems instead.

## What needs approval

Installing a new skill always asks you first, with the test report in the dialog. Risky steps inside the new skill, such
as sending or deleting, still ask every time the skill runs.

## Limits and safety

- New skills are declarative: they can only use the app's existing tools, with your inputs.
- If the virus scanner cannot be reached, the skill is refused.
- At most 100 custom skills (`LIMIT_CUSTOM_SKILLS`).
- Drafting needs a reachable AI model.
- Run limits: at most 2 steps, 600 seconds per run and 10 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `skill-builder.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `skill`: finding, loading and making skills (“load the trip skill”). Tools: `skills.search`, `skills.load`, `skills.unload`, `skills.create`

Simple requests work without an AI model, through quick steps with `skills.search`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `skill-builder.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
