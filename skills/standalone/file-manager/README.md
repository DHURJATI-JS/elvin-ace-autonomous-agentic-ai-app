# File manager

> Finds, opens, creates, edits, moves, renames, deletes and restores files in your workspace, safely.

## What it does

- Finds files by meaning or name, and lists folders.
- Opens a file: a dialog shows the match with a preview picture and asks whether it is the right one. Only after you say
  yes may the AI read or change that file in this chat.
- Creates new files, and edits, moves or renames files you attached or confirmed.
- Shows the version history and restores an earlier version.
- Deletes files by name, number or time (“delete all PDFs from last week”): they go to the recycle bin. “Bring it back” or
  “restore the song I deleted” gets them out again.

Saves are all-or-nothing: a new version is written only when the whole change is finished.

## When the AI uses it

When you ask it to find, open, read, create, change, move, rename, delete or restore a file.

- “Find my file with the March invoice”
- “Open my CV document so you can improve it”
- “List the files in my documents folder”
- “Rename file 12 to final-report.pdf”
- “Delete the file budget.xlsx”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `action` | text: find, list, open, read, create, edit, move, rename, delete, versions or restore | yes | What to do |
| `query` | text, up to 500 characters | no | Words that describe the file |
| `category` | text: images, documents, spreadsheets, presentations, pdfs, music, videos, code, archives, text or other | no | Kind of file |
| `folder` | text, up to 400 characters | no | Folder, for example `documents` or `projects/site` |
| `file_id` | whole number | no | The file |
| `purpose` | text, up to 300 characters | no | Why the AI needs the file; shown in the preview dialog |
| `name` | text, up to 200 characters | no | File name, to create or rename |
| `content` | text, up to 100,000 characters | no | The complete text, to create or edit |
| `done` | yes/no | no | Must be yes to create or edit: it says the content is complete |
| `note` | text, up to 300 characters | no | Note stored with the version |
| `reason` | text, up to 300 characters | no | Why a file should be deleted |
| `version_no` | whole number | no | Version to restore |
| `offset` | whole number, 0 or more | no | Where to start in a list or a text |
| `limit` | whole number, 1 to 25 | no | How many results |
| `max_chars` | whole number, 200 to 20,000 | no | How much text to read |

**You get:** the matching files, the text of the file you opened, or a confirmation of what was saved, moved, renamed,
deleted or restored.

## What needs approval

- `files.delete`: asks before files go to the recycle bin, where you can still get them back. The dialog lists each file
  with a tick; only what stays ticked goes.
- `files.restore`: asks before an older version becomes the current one.
- **Reading a file** (not an approval, but you decide): the preview dialog asks whether it is the right file. Files you
  attach to the chat count as confirmed.

No password is needed.

## Limits and safety

- Works only inside the workspace folder; nothing outside it can be reached.
- Deleted files go to the recycle bin, not away for good.
- An edit replaces the whole text of a file as a new version, so the old version stays available.
- Run limits: at most 11 steps, 300 seconds per run and 200 runs per hour.

## Version

Version **1.2.1** · built-in skill, file `file-manager.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `file_delete`: deleting files: they go to the recycle bin (“delete the file budget.xlsx”). Tools: `files.delete`, `files.search`, `files.list`
- `file_back`: getting deleted files back from the recycle bin (“restore the song I deleted”). Tools: `files.undelete`, `files.search`
- `files`: files and folders in the workspace (“find the pdf about taxes”). Tools: `files.search`, `files.list`, `files.request_access`, `files.read` and 7 more

Simple requests work without an AI model, through quick steps with `files.delete`, `files.undelete`, `files.search`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `file-manager.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.
