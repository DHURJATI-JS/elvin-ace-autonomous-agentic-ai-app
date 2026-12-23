# GitHub repository upload

> Publishes a folder from the chat or the workspace as a GitHub repository, keeping its folder structure.

## What it does

- Takes the folder you attached to the chat, the files you name or a workspace folder, and uploads it with the same
  folder tree.
- Looks up the current upload steps first and keeps them as a short site flow for next time.
- With a GitHub token it creates the repository and pushes through the GitHub API (a whole folder without secret
  files). Otherwise it works on github.com in the built-in browser: you sign in yourself, and it finds each button from
  the page source, a gridded screenshot and OCR.
- The repository name comes from your message or the folder name. It is private unless you say public.

## When the AI uses it

When you ask it to publish or upload a folder or project to GitHub.

- “Upload this folder as a GitHub repo”
- “Push my projects/weather-app folder to GitHub”
- “Publish the attached folder as a public repo named demo-site”
- “Put these files in a new private git repository”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `goal` | text, up to 2,000 characters | no | Your request in your own words |
| `repo` | text | no | Repository name; taken from your message or the folder name when missing |
| `folder` | text, up to 400 characters | no | Workspace folder, for example `projects/my-app`; default: the folder attached in the chat |
| `file_ids` | list of whole numbers, up to 1,000 | no | Files to upload instead of a folder |
| `description` | text, up to 300 characters | no | Short repository description |
| `private` | yes/no | no | Private repository; yes unless your message says public |
| `message` | text, up to 200 characters | no | Commit message; the first 120 characters are used |

**You get:** the link to the repository, how many files were uploaded, which files were skipped and why, and the
steps it followed.

## What needs approval

- `github.create_repo`: creating the repository asks first and shows its name and whether it is private.
- `github.push`: committing the files asks first. With a token, one dialog covers creating and pushing.
- In the browser it also asks you whenever it is not sure where to click.

No password of yours is needed: you sign in to GitHub yourself, and the AI never sees your password.

## Limits and safety

- Secret files (`.env`, private keys, tokens, credentials) and junk folders (`node_modules`, `.git`, caches) are never
  uploaded.
- Through the website: at most 300 files, 25 MB each, and up to 15 minutes to sign in. With a token: up to 5,000
  files.
- A public repository is visible to everyone: check the files before you approve.
- Needs the internet and a GitHub account.
- Run limits: at most 6 steps, 1,500 seconds per run and 20 runs per hour.

## Version

Version **1.2.0** · built-in skill, file `github-repo-upload.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `github`: GitHub: creating a repository, pushing and cloning (“push this folder to GitHub”). Tools: `github.create_repo`, `github.push`, `github.clone`, `files.list` and 1 more

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `github-repo-upload.md`. The version
inside the app also has program code, so some of the behaviour described above is simpler here. Steps that can need
your approval ask every time.
