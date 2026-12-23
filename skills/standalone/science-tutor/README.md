# Science tutor

> Explains biology, physics and chemistry at your level, with worked examples.

## What it does

- Explains how something works, step by step, for a child, a school student or a university student.
- Shows worked examples: what is given, the formula, the numbers with units, the result and a check.
- Balances chemical equations, points out common misunderstandings and helps with homework.
- Looks something up when you ask: it searches the web, reads the best page and cites it.

Without a look-up it uses no tools: its instructions guide how the AI explains.

## When the AI uses it

When you ask about biology, physics or chemistry, or want help with a science problem.

- “Explain photosynthesis to a 10 year old”
- “Physics: how far does a stone fall in 3 seconds? Show the calculation”
- “Balance the equation H2 + O2 -> H2O and explain why”
- “Explain entropy at university level and look up a good source”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `question` | text, up to 4,000 characters | yes | What to explain or calculate |
| `level` | text: child, school or university | no | How deep; school when nothing shows it |
| `subject` | text: biology, physics, chemistry or other | no | The subject |
| `look_up` | yes/no | no | Look it up on the web first and cite the page |

You do not fill these in: the AI takes them from your question.

**You get:** an explanation that starts with the short answer, a worked example where numbers are involved, a question to
test yourself, and the sources if it looked something up.

## What needs approval

Nothing: it only writes in the chat and, when you ask for a source, reads public web pages.

## Limits and safety

- AI explanations can contain mistakes: check important facts and calculations in a textbook or with your teacher.
- It cites only pages it really read. Without a look-up it names no sources.
- It gives no instructions for explosives, poisons, drugs or dangerous organisms.
- It explains science, not your health: ask a doctor about that.
- Looking something up needs the internet.
- Run limits: at most 2 steps, 300 seconds per run and 60 runs per hour.

## Version

Version **1.0.1** · built-in skill, file `science-tutor.md` · needs Elvin Ace 1.0.0 or newer

## Routing

The skill file has no `routing`: its trigger phrases and its description choose it.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `science-tutor.md`. Steps that can need
your approval ask every time.
