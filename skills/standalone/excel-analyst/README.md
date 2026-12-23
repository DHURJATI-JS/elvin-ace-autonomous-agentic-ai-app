# Excel analyst

> Turns a spreadsheet, or a picture of a chart, into charts with a plain-language explanation.

## What it does

- Opens an Excel or CSV file, finds the column types, missing data, trends, categories and outliers, and builds charts
  for the patterns that matter.
- Explains in plain words what the data is about and gives suggestions, clearly marked as suggestions.
- Reads a chart inside a picture or PDF, extracts its numbers and draws it again as an interactive chart.
- Draws a bar, line, area, pie or doughnut chart from figures you write in the message ("bar chart of sales: Jan 10,
  Feb 15, Mar 20"), at once, without a file and with exactly these figures.
- Keeps a question box with every chart: your questions and the answers are stored with it until you delete it.

## When the AI uses it

When you ask it to analyse, chart or summarise a spreadsheet, to draw a chart from figures you give, or to read a chart
from an image.

- “Analyse my sales.xlsx and tell me the trends”
- “Make a chart from this spreadsheet”
- “There is a chart in this screenshot, extract the data”
- “What does this CSV say about my spending?”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `file_id` | whole number | yes | The spreadsheet (xlsx, csv or tsv) or the picture of a chart |
| `source` | text: sheet or image | yes | Which of the two it is |
| `question` | text, up to 1,000 characters | no | A question to answer from the data |

**You get:** a page with the charts, the explanation and the suggestions, and the answer to your question if you asked
one.

## What needs approval

Nothing: it only reads a file you attached or confirmed in the preview dialog, and never changes it.

## Limits and safety

- Your original file is never edited.
- It reads at most 200,000 rows of a sheet.
- Automatic analysis can misread data or miss context: check important figures before you act on them.
- Run limits: at most 3 steps, 600 seconds per run and 60 runs per hour.

## Version

Version **1.1.1** · built-in skill, file `excel-analyst.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `sheet`: spreadsheets: making and reading them (“build a spreadsheet of monthly costs”). Tools: `office.create_sheet`, `data.analyze_sheet`, `files.search`
- `data`: analysing data and drawing charts (“analyze the sales numbers”). Tools: `data.analyze_sheet`, `data.chart_from_image`, `viz.create`, `files.search`

Simple requests work without an AI model, through quick steps with `data.chart_from_image`, `data.analyze_sheet`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `excel-analyst.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
