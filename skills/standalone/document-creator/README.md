# Document creator

> Writes documents, spreadsheets and slide decks from a short brief and saves them as files you can edit.

## What it does

- Writes a formatted document (report, letter, CV), a spreadsheet with structured rows and formulas, or a slide deck
  with a theme. With `auto` it decides from your brief.
- Can add pictures made with FLUX to documents and FLUX backgrounds to slides.
- Can change an existing office file you already confirmed in this chat, as a new version.
- Can also export the result as docx, xlsx, pptx, csv or md.

Files go to the documents, spreadsheets or presentations folder with version history. Open them in the office view to
edit them by hand, or to present slides and documents as a slideshow.

## When the AI uses it

When you ask it to write, make or build a document, spreadsheet or presentation.

- “Write a one-page report about our Q3 sales”
- “Make a budget spreadsheet for a wedding”
- “Build a 6-slide pitch deck with FLUX backgrounds”
- “Write a letter to my landlord about the heating”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `kind` | text: document, sheet, slides or auto | no | What to make; auto decides from the brief |
| `title` | text, up to 200 characters | no | File title; made from the brief when missing |
| `brief` | text, up to 4,000 characters | yes | What the file should contain |
| `theme` | text: arch-dark, aurora, classic, corporate, elegant, forest, midnight, minimal, modern, mono, neon, ocean, paper, rose, sunset or vivid | no | Look of the document or deck |
| `flux_backgrounds` | yes/no | no | Generate slide backgrounds with FLUX |
| `images` | yes/no | no | Add FLUX pictures to the document |
| `rows` | list of rows, up to 1,000 | no | Spreadsheet rows to start from |
| `file_id` | whole number | no | An existing office file to change |
| `instruction` | text, up to 4,000 characters | no | What to change in that file; the first 2,000 characters are used |
| `export` | text: docx, xlsx, pptx, csv or md | no | Also export the new file in this format |

**You get:** the new file with a link to open it in the office view, and a download link when you asked for an export.

## What needs approval

Nothing: creating a new file does not touch your existing files. Changing an existing file works only after you
attached it or confirmed it in the preview dialog, and it is saved as a new version you can restore.

## Limits and safety

- AI-written text can contain mistakes: check facts and numbers before you share a file.
- FLUX pictures and backgrounds are added only when FLUX is available.
- An AI edit is applied completely or not at all.
- Run limits: at most 3 steps, 900 seconds per run and 30 runs per hour.

## Version

Version **1.1.2** · built-in skill, file `document-creator.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `document`: writing documents: reports, letters, essays and CVs (“write a report about solar energy”). Tools: `office.create_document`, `office.edit`, `office.export`, `image.generate`
- `slides`: making presentations (“make a slide deck about penguins”). Tools: `office.create_slides`, `office.export`, `image.generate`

Simple requests work without an AI model, through quick steps with `office.create_document`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `document-creator.md`. The version
inside the app also has program code, so some of the behaviour described above is simpler here. Steps that can need
your approval ask every time.
