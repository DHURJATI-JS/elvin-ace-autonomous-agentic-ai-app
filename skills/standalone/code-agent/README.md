# Code agent

> Starts the Elvin coding agent on one of your projects: it plans, writes, tests and reviews code changes.

## What it does

The coding agent reads the project, plans the change, checks every library it wants to use, writes the code and shows
you a permission dialog with the exact diff. After you approve, the change is saved as a new version you can restore,
the tests run in a sandbox, and the agent fixes what fails.

It can also, when your request asks for it:

- check the project's dependencies for known vulnerabilities;
- run a bug hunt (a security review of the code);
- save a fact with “remember: …” in the project's own memory;
- run one command in the project's sandbox (no network, limited CPU and memory, a throw-away copy of the project).

## When the AI uses it

When you ask for a code change, a fix, tests or a script in one of your projects.

- “Add input validation to the signup endpoint in the api project”
- “Fix the failing date parser in tools and run the tests”
- “Refactor the login module of my shop project”
- “Run a bug hunt on the api project”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `project` | text, up to 200 characters | yes | Project name or folder |
| `instruction` | text, up to 4,000 characters | yes | What to change or build |
| `run_command` | text, up to 500 characters | no | A command to run, for example the tests. Together with a change it is used to test the change |

**You get:** a link to the coding task, where you follow its progress. The summary is posted in the chat when the task
finishes.

## What needs approval

- **Writing code:** the agent shows the exact diff first; nothing is written before you approve.
- `code.run`: running a command asks every time, and shows the command.

No password is needed. Pushing to GitHub is a separate skill that asks on its own.

## Limits and safety

- Work stays inside the project folder, and commands run only in the sandbox.
- Every change is a version you can restore.
- AI-written code can contain bugs: read the diff and run the tests before you use it.
- Run limits: at most 3 steps, 1,800 seconds per run and 20 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `code-agent.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `code`: programming: writing, fixing and explaining code (“fix the bug in my python script”). Tools: `code.task`, `code.run`, `code.scan_vulns`, `code.bug_hunt`
- `load_test`: load tests of the user's own app (“stress test my api with 200 users”). Tools: `code.load_test`

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `code-agent.md`. The version inside the
app also has program code, so some of the behaviour described above is simpler here. Steps that can need your approval
ask every time.
