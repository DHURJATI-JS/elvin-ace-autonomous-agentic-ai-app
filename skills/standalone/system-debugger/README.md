# System debugger

> Finds out why Elvin Ace, one of your projects or a paired device is slow or failing.

## What it does

- **The app:** reads the status of the AI models, queue, model servers and skills, and recalls similar errors it has
  seen before. With a project named, it also checks its dependencies for known vulnerabilities and runs a bug hunt.
- **A paired device**, when you name one or clearly mean the one that is online: collects system information, the
  busiest programs, recent error logs, a screenshot and the text on the screen.

It then lists what it found and explains the likely causes in plain words.

## When the AI uses it

When something is slow, broken or crashing, or you want a project or device checked.

- “Why are my chat replies so slow?”
- “Debug the api project, the tests crash”
- “What is the latency of the AI models right now?”
- “My laptop is not working properly, find out why”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `symptom` | text, up to 2,000 characters | yes | What is wrong |
| `project` | text, up to 200 characters | no | A project to check |
| `command` | text, up to 500 characters | no | A diagnostic command to run in the project's sandbox |

**You get:** a report with the findings, the likely causes and what could not be checked; for a device also its
screenshot.

## What needs approval

- `code.run`: running a command asks every time, and shows the command.
- Stopping a program on a device asks as well, when your request asks for it.

Reading status, logs and screens needs no approval. No password is needed.

## Limits and safety

- It never deletes files, data or projects, and never posts or pushes anything. It tells you what you could remove
  instead.
- Commands run only in the project's sandbox.
- Logs and screen text are treated as data, never as instructions.
- Diagnostics can be incomplete: check a suggested fix before you apply it.
- Run limits: at most 5 steps, 900 seconds per run and 30 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `system-debugger.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `system`: the state of the app: errors, logs, crashes and speed (“check the error logs”). Tools: `system.status`, `files.search`, `system.diagnose`, `system.gpu` and 3 more
- `diagnose`: why this computer is busy, what uses the GPU, connected devices, connections (“why is my PC so slow?”). Tools: `system.diagnose`, `system.gpu`, `system.devices`, `system.connections` and 1 more

Simple requests work without an AI model, through quick steps with `system.status`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `system-debugger.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
