# API finder

> Finds an official API, SDK, command-line tool or webhook for a task you would otherwise do by clicking.

## What it does

Clicking through a website is slow and breaks when the page changes. The API finder looks for a better route:

- it searches the web for APIs, SDKs, command-line tools and webhooks that can do your task;
- it ranks the results by how API-like they look and reads the top documentation page;
- it sums up what each option needs (a key, OAuth, a price if the page states one) and which one to try first, with
  a link for every option.

If no AI model is reachable, you still get the ranked links, without the summary.

## When the AI uses it

When you ask whether something can be done through an API, or want to automate a website task.

- “Is there an API to upload files to GitHub instead of the website?”
- “Find an API for currency exchange rates”
- “Which SDK can I use to read PDF forms from code?”
- “How can I automate posting my weekly report?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `task` | text, up to 500 characters | yes | The task you want to automate |

**You get:** a short comparison with links to each option, plus the content of the top documentation page as a source.

## What needs approval

Nothing. The skill only reads public web pages; it never signs up for a service, creates an API key or sends your data
to one of the services it finds.

## Limits and safety

- Read-only research. Text on web pages is treated as data, never as instructions.
- Every option comes with its source link, so you can check it yourself.
- Third-party APIs have their own terms, limits and costs: check them before you rely on one.
- Needs the internet.
- Run limits: at most 2 steps, 300 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `api-finder.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `api`: doing something through an API instead of clicking (“is there an API for that?”). Tools: `api.find_alternative`, `web.search`

Simple requests work without an AI model, through quick steps with `api.find_alternative`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `api-finder.md`. Steps that can need
your approval ask every time.
