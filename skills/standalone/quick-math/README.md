# Quick math

> Exact answers to sums, percentages, unit conversions, counting, and questions about numbers and weekdays. Worked out,
> never guessed.

## What it does

AI models guess at numbers and are often wrong. This skill works them out:

- sums with brackets, powers, roots and factorials, percentages (“15% of 240”, “240 + 19%”) and rounding;
- conversions between units of length, weight, volume, area, time, speed, data, energy and temperature;
- how often a letter or a word is in a text, and how many words, letters and characters a text has;
- whole numbers: is it prime, even, odd, divisible by another or a perfect square, its factors, the greatest common
  divisor and the least common multiple, and the prime numbers up to 1,000;
- weekdays: “if today is Wednesday, what day will it be in 10 days?”;
- discounts and tips: “a shirt costs $40 and is 25% off, what is the final price?”, “a 20% tip on $45”.

The answer comes at once, also while the AI model is busy or away.

## When the AI uses it

When a message is a calculation, a conversion or a counting question.

- “What is 17 times 23?”
- “What is 15% of 240?”
- “How many km are 5 miles?”
- “Is 97 a prime number?”
- “Count the r's in 'strawberry'”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `expression` | text, up to 300 characters | yes | The sum, for example `(3 + 4) * 5 / 2` or `15% of 240` |

You do not fill this in: the AI takes it from your question.

**You get:** the sum with its result, for example “17 × 23 = 391”.

## What needs approval

Nothing: it only works with the numbers and the text in your message.

## Limits and safety

- A sum can have up to 300 characters, and a result up to 60 digits. Numbers are taken apart up to one trillion. Long results are rounded for reading and marked “≈”.
- Angles for sin, cos and tan are in degrees.
- Currencies are not converted: their rates change every day. Ask for them, and the AI looks the rate up.
- Other word problems (“three friends share a bill of $80”) are read by the AI first, which then works out the steps.
- Nothing is saved or sent anywhere.
- Run limits: at most 1 step, 10 seconds per run and 600 runs per hour.

## Version

Version **1.2.1** · built-in skill, file `quick-math.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `math`: sums, percentages, discounts, unit conversions, counting, whole numbers and weekdays (“what is 17 times 23?”). Tools: `math.calculate`, `math.convert`, `math.count`, `math.facts`

Simple requests work without an AI model, through quick steps with `math.convert`, `math.calculate`, `math.count`, `math.facts`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `quick-math.md`. Steps that can need
your approval ask every time.
