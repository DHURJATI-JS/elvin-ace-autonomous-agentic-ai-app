# Cost estimator

> Turns a drawing or floor plan into a rough cost range, with a source for every price.

## What it does

- Reads an architectural or technical drawing (a picture or PDF) and lists the components, quantities and materials.
- Searches the web for prices and works out a low, likely and high total, with a chart of the range per component.
- Asks you short questions when a dimension, material or quantity is unclear, and waits for your answers instead of
  guessing. The plan page also offers “Estimate anyway”.
- When your request is about receipts or expenses, it reads the attached receipt photos or PDFs into a spreadsheet
  instead. Nothing is saved unless every receipt could be read.

## When the AI uses it

When you ask what something in a drawing would cost, or want a cost estimate.

- “How much would it cost to build this floor plan?”
- “Estimate the cost of the parts in this drawing”
- “Make a bill of materials with prices from this blueprint”
- “Estimate my expenses from these receipts and put them in a spreadsheet”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `file_id` | whole number | yes | The drawing (picture or PDF). Without it, the newest drawing attached to the chat is used |
| `notes` | text, up to 1,000 characters | no | Extra context: region, quality level, quantities |

**You get:** an estimate page with the component list, the low / likely / high range, the assumptions, the sources and a
chart; or the questions it needs answered first; or a spreadsheet of your receipts.

## What needs approval

Nothing: it reads the file you attached (or confirmed in the preview dialog) and public web pages. It never orders
materials or contacts suppliers.

## Limits and safety

- A range, not a quote: prices come from the web and can be out of date. Get real quotes before you commit.
- Every price shows its source.
- Needs the internet for prices.
- Run limits: at most 2 steps, 900 seconds per run and 20 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `cost-estimator.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `cost`: estimating what something costs to build, from a drawing (“how much would it cost to build this?”). Tools: `estimate.from_drawing`, `web.search`, `files.search`

Simple requests work without an AI model, through quick steps with `estimate.from_drawing`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `cost-estimator.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
