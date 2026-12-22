---json
{
  "schema_version": "1.0",
  "name": "github-repo-upload",
  "version": "1.2.0",
  "title": "GitHub repository upload",
  "summary": "Uploads the folder attached in chat (or a workspace folder or files) as a GitHub repository - API with a token, guided browser upload otherwise; approval first.",
  "description": "This skill publishes a folder as a GitHub repository with its folder tree intact. Attach the folder in the chat and say \"upload this folder as a GitHub repo\": the repository name comes from your message or the folder's name. It always searches up the current upload steps first - a short site flow (at most 120 words) it reuses next time - so the context stays small. With a GitHub token it creates the repository through the GitHub API and pushes the folder. Without a token it opens github.com in the built-in browser, takes a gridded screenshot, finds every button by scanning the page source and comparing it with OCR, and asks you when it is not sure where to click. Creating the repository and committing always wait for your approval; secrets are never uploaded.",
  "category": "code",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "github",
      "repository",
      "repo",
      "upload folder",
      "push to github",
      "git",
      "publish code"
    ],
    "patterns": [
      "\\bupload\\b.{0,40}\\b(?:as|to)\\s+(?:a\\s+)?(?:github\\s+)?repo(?:sitory)?\\b",
      "\\bpush\\b.{0,30}\\bgithub\\b"
    ],
    "intents": [
      "github",
      "files"
    ]
  },
  "routing": {
    "intents": [
      {
        "intent": "github",
        "about": "GitHub: creating a repository, pushing and cloning",
        "rank": 60,
        "patterns": ["\\b(?:github|git\\s+(?:push|repo)|repo(?:sitory)?|repos)\\b"],
        "examples": ["push this folder to GitHub"],
        "tools": ["github.create_repo", "github.push", "github.clone", "files.list", "web.search"],
        "request_when": ["attachment"]
      }
    ],
    "labels": {"github.create_repo": "Creating the GitHub repository {name}…", "github.push": "Pushing to GitHub ({repo})…"}
  },
  "inputs": {
    "type": "object",
    "properties": {
      "goal": {
        "type": "string",
        "description": "The request in your own words, e.g. 'upload this folder as a public repo called demo-site'",
        "minLength": 1,
        "maxLength": 2000
      },
      "repo": {
        "type": "string",
        "description": "Repository name on GitHub (default: a name in your message, else the folder's name)",
        "pattern": "^[A-Za-z0-9._-]{1,100}$"
      },
      "folder": {
        "type": "string",
        "description": "Workspace folder to upload, e.g. projects/my-app (default: the folder attached in the chat)",
        "minLength": 1,
        "maxLength": 400
      },
      "file_ids": {
        "type": "array",
        "description": "Workspace file ids to upload (default: the folder or files attached in the chat)",
        "items": {
          "type": "integer",
          "minimum": 1
        },
        "minItems": 1,
        "maxItems": 1000
      },
      "description": {
        "type": "string",
        "description": "Short repository description",
        "minLength": 1,
        "maxLength": 300
      },
      "private": {
        "type": "boolean",
        "description": "Create a private repository (default true unless your message says public)"
      },
      "message": {
        "type": "string",
        "description": "Commit message",
        "minLength": 1,
        "maxLength": 200
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "summary": {
        "type": "string",
        "description": "What was done and the result"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "knowledge.search",
    "web.search",
    "answer.compose",
    "knowledge.learn",
    "github.create_repo",
    "github.push"
  ],
  "procedure": [
    {
      "id": "flow",
      "title": "Look for the GitHub upload steps learned before",
      "tool": "knowledge.search",
      "args": {
        "query": "GitHub upload a folder as a new repository",
        "domain": "site-flow",
        "k": 1
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "guide",
      "title": "Search up the current GitHub upload steps",
      "tool": "web.search",
      "args": {
        "query": "GitHub website upload an existing folder to a new repository steps uploading an existing file"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "steps",
      "title": "Summarise the steps (at most 120 words)",
      "tool": "answer.compose",
      "args": {
        "instruction": "Summarise these search results into at most 6 short numbered steps (at most 120 words) for uploading an existing folder to a new GitHub repository on github.com. Name the exact buttons and links.",
        "data": "{{steps.guide|json|truncate:3000}}",
        "style": "bullets",
        "max_words": 120
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "learn",
      "title": "Remember the steps as a site flow for next time",
      "tool": "knowledge.learn",
      "args": {
        "domain": "site-flow",
        "title": "GitHub: upload a folder as a new repository (website)",
        "description": "{{steps.steps.text}}",
        "source_kind": "ai",
        "severity": "low"
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "repo",
      "title": "Create the repository (asks for approval)",
      "tool": "github.create_repo",
      "args": {
        "name": "{{input.repo|default:\"my-project\"}}",
        "private": "{{input.private|default:true}}",
        "description": "{{input.description|default:\"Uploaded with Elvin Ace\"}}"
      },
      "on_fail": "abort",
      "confirm": true
    },
    {
      "id": "push",
      "title": "Push the folder (asks for approval)",
      "tool": "github.push",
      "args": {
        "repo": "{{input.repo|default:\"my-project\"}}",
        "folder": "{{input.folder}}",
        "message": "{{input.message|default:\"Initial commit from Elvin Ace\"}}"
      },
      "on_fail": "abort",
      "confirm": true
    }
  ],
  "handler": "builtin:github-repo-upload",
  "safety": {
    "risk": "high",
    "confirm_actions": [
      "github.create_repo",
      "github.push"
    ],
    "requires_password": false,
    "boundaries": [
      "Creating the repository and every commit or push ask for your approval first.",
      "Only workspace files are uploaded: the attached folder (with its tree), named files or a workspace folder; secrets (.env, keys, tokens) and junk folders are never uploaded.",
      "In the browser you sign in to GitHub yourself; the AI never sees your password and asks you whenever it is not sure where to click.",
      "The searched-up steps are short (at most 120 words) and are kept as a site flow you can review on the Knowledge page."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 1500,
    "max_steps": 6,
    "max_calls_per_hour": 20
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "github"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Upload this folder as a GitHub repo (with a folder attached in the chat)",
      "expected": "Searches up the steps, uploads the attached folder with its tree as a private repository named after the folder, asking before it creates and commits",
      "inputs": {
        "goal": "upload this folder as a github repo"
      }
    },
    {
      "prompt": "Upload my projects/weather-app folder as a GitHub repo called weather-app",
      "expected": "Asks to create the private repo weather-app, then asks to push the folder",
      "inputs": {
        "repo": "weather-app",
        "folder": "projects/weather-app"
      }
    },
    {
      "prompt": "Publish the attached folder as a public repo named demo-site with the message 'first version'",
      "expected": "Asks to create the public repository demo-site and to commit the attached folder with the given message",
      "inputs": {
        "repo": "demo-site",
        "private": false,
        "message": "first version"
      }
    }
  ],
  "disclaimer": "Public repositories are visible to everyone. Check the files for secrets before approving the upload."
}
---
# GitHub repository upload

## What it is

A guided publisher for a folder of code or documents. Attach the folder in the chat (folder button or drag and drop) and it is uploaded as one unit with its folder tree, then published as a GitHub repository with the same tree. It always searches up the current upload steps first and keeps them as a short site flow, so the context stays small and the next upload reuses them.

## When to use

Use it when you say things like "upload this folder as a GitHub repo", "push my project to GitHub" or "publish these files as a repository". After you did this a few times, the app learns the pattern and runs it faster.

## How to use

Attach the folder and say what you want - "upload this folder as a GitHub repo called demo-site, public". The name comes from your message or the folder's name; the repository is private unless you say public. You can also name a workspace folder. With a GitHub token (System page) it uses the API; otherwise it works in the built-in browser: you sign in yourself, it takes a gridded screenshot, finds every button by scanning the page source and comparing it with OCR, and asks you whenever it is not sure where to click.

## Safety & limits

- Creating the repository and committing always need your approval in a dialog.
- Secrets (.env, private keys, tokens) and junk folders (node_modules, .git, caches) are never uploaded.
- Only workspace files are uploaded; every attached file was virus-scanned.
- Up to 25 minutes (15 of them for signing in), 300 files through the website, 20 runs per hour.

## Examples

- "Upload this folder as a GitHub repo" (folder attached) → steps searched up, private repository named after the folder, approval to create, approval to commit.
- "Push the attached folder to a public repo demo-site" → same flow with a public repository.
