# SKILL_AUTHORING.md - how to write skills for Elvin Ace

This guide is written for people **and for other LLMs**. Follow it exactly and the skill you produce will pass the
app's validation pipeline on the first try. Everything here is enforced by code (`app/skills/schema.py`,
`app/skills/integrity.py`); the JSON schema below is generated from that code.

This is the format reference. How to choose triggers and tools, write the README.md every skill needs, and test or
publish a skill: `docs/SKILL_CURATION_GUIDE.md`.

> Golden rules: one Markdown file · strict JSON front matter · only existing tools · every risky tool confirmed ·
> no code, no HTML, no hidden payloads · five required sections · examples that dry-run cleanly.

## 1. What a skill is

A skill is a **declarative procedure**: a named, documented sequence of tool calls (steps) with typed inputs,
safety rules and limits. The planner of Elvin Ace finds skills by meaning (the manifest's summary, description,
triggers and examples are embedded in the vector database) and runs their steps through the tool registry. Skills
never contain code: custom skills are *purely declarative*; only built-in skills shipped with the app may point to a
Python handler (`"handler": "builtin:<own-name>"`).

Built-in skills live in `skills/builtin/` (permanent: they can be unloaded but not deleted). They are pinned by
SHA-256 in the app's `builtin.lock.json`: copying a file into `skills/builtin/` by hand does **not** make it a
built-in (it is blocked as "tampered" until the owner re-trusts it with their password). Custom skills live in
`skills/custom/` and are valid **only** when they entered through the app:

1. uploaded on the **Skills page** (Upload skill), or
2. created by the AI inside the app (skill builder / repeated-task suggestion) and approved by the user, or
3. imported with **Verify & import** (for a file that was copied into `skills/custom/` by hand).

Each path runs the same pipeline (section 9). Files copied into the folder without that step are *untrusted* and
never load. After installation the file's SHA-256 checksum is stored; if the file changes on disk later, the skill is
marked **tampered** and unloaded.

## 2. File format

* File name: `<name>.md` - exactly the manifest's `name` plus `.md` (lowercase letters, digits, dashes; 3-64 chars,
  starting with a letter).
* Encoding: UTF-8 without control characters, zero-width or bidirectional-override characters. Max size:
  **64 KB**.
* The file starts with a line `---json`, followed by ONE JSON object (the manifest), followed by a line `---`, followed
  by the Markdown body.
* JSON must be strict: double quotes, no comments, no trailing commas, no duplicate keys, no NaN/Infinity.

```text
---json
{ ...manifest... }
---
# Title

## What it is
...
## When to use
...
## How to use
...
## Safety & limits
...
## Examples
...
```

## 3. The manifest, field by field

| Field | Type | Rules |
|---|---|---|
| `schema_version` | string | Always `"1.0"`. |
| `name` | string | `^[a-z][a-z0-9-]{2,63}$`; equals the file name without `.md`; unique (not a built-in name). |
| `version` | string | Semantic version `MAJOR.MINOR.PATCH` (optional `-prerelease`). To replace an installed custom skill, upload a **higher** version. |
| `title` | string | 3-80 characters, human readable. |
| `summary` | string | 10-200 characters: one sentence saying what it does. Used for retrieval and in lists. |
| `description` | string | 80-4000 characters, **in depth**: what it is, what it does, how to use it. Used for retrieval. |
| `category` | enum | One of: web, files, media, documents, data, communication, social, devices, system, travel, shopping, finance, wellbeing, memory, voice, code, research, productivity, knowledge, meta, science, art, writing, education. |
| `builtin` | boolean | `false` for every skill you write (only files shipped in `skills/builtin/` use `true`). |
| `permanent` | boolean | `false` for custom skills. |
| `author` | string | 2-80 characters. |
| `triggers.keywords` | string[] | 1-30 unique phrases (2-40 chars) that suggest this skill, matched as whole words. |
| `triggers.patterns` | string[] | 0-10 regular expressions (max 200 chars each), validated for safety (section 7). |
| `triggers.intents` | enum[] | 0-8 of the planner's intent labels (below). |
| `routing` | object | Optional: which requests the skill handles (patterns, tools), quick steps that need no AI model, wording for the steps timeline, limits. Every field is explained in `docs/SKILL_CURATION_GUIDE.md`, "Routing". |
| `inputs` | JSON schema | Object schema of the skill's inputs (restricted subset, section 4). |
| `outputs` | JSON schema | Object schema describing what the skill reports back (same subset). |
| `tools` | string[] | 0-20 unique tool names; every one must exist in the tool registry (section 6). Every tool used by a step must be listed; list nothing extra. |
| `procedure` | step[] | 0-30 steps (section 5). A skill without steps has no tools either and needs a `## Instructions` section (section 8). |
| `handler` | string | **Omit it.** Only built-in skills may use `builtin:<their-own-name>`. |
| `safety.risk` | enum | low, medium, high, critical. At least `medium` when any risky tool is used. |
| `safety.confirm_actions` | string[] | Every risky tool from `tools` (approval = yes in section 6). Only tools you listed. |
| `safety.requires_password` | boolean | `true` when a tool needs the password (e.g. `device.power`). |
| `safety.boundaries` | string[] | 1-12 rules (5-300 chars) the skill promises to respect. |
| `safety.network` | enum | none, local, internet. `internet` if any tool uses the internet, at least `local` for device tools. |
| `limits.max_runtime_s` | integer | 5-3600 seconds for the whole run. |
| `limits.max_steps` | integer | 1-30, must be **≥ the number of procedure steps**. |
| `limits.max_calls_per_hour` | integer | 1-1000 runs per hour. |
| `compatibility.min_app_version` | string | Semantic version; must be ≤ the app version (currently 1.0.0). |
| `compatibility.requires_features` | enum[] | Optional runtimes: image, music, voice, stt, embeddings, code_gpu, rerank, browser, vision, ocr, devices, email, github. |
| `compatibility.platforms` | enum[] | 1-6 of: any, windows, linux, macos, android, ios (`any` is the usual choice). |
| `examples` | object[] | 1-10 of `{"prompt", "expected", "inputs"}`; `inputs` must validate against `inputs` - every example is dry-run. |
| `disclaimer` | string | 10-500 characters, shown under every answer that used the skill. |

Intent labels for `triggers.intents`: web, browser, github, email, social, scam, files, document, sheet, slides, data, image_gen, music_gen, media_both, media_play, video_search, device, system, trip, price, market, news, mood, memory, reminder, notes, todo, contacts, voice, character, code, api, skill, cost, knowledge, vision, general.

## 4. Inputs and outputs (restricted JSON schema)

`inputs` and `outputs` must be objects of this exact shape:

```json
{"type": "object", "properties": {"name": {"type": "string", "description": "…"}}, "required": ["name"],
 "additionalProperties": false}
```

* Property names: `^[a-z][a-z0-9_]{0,31}$`, at most 20 properties.
* Allowed keywords per property: `type` (string, integer, number, boolean, array, object), `title`, `description`,
  `enum`, `const`, `default`, `examples`, `minimum`, `maximum`, `minLength`, `maxLength`, `pattern` (checked like
  trigger patterns), `format` (uri, email, date, date-time, time), `items`, `minItems`, `maxItems`, `uniqueItems`,
  `properties`, `required`, `additionalProperties`.
* No `$ref`, no `$id`, no remote anything.
* Every name in `required` must exist in `properties`.

## 5. Procedure steps

```json
{"id": "search", "title": "Search the web", "tool": "web.search", "args": {"query": "{{input.topic}}"},
 "on_fail": "skip", "confirm": false}
```

| Key | Rules |
|---|---|
| `id` | `^[a-z][a-z0-9_]{0,31}$`, unique within the skill. Later steps reference results with `steps.<id>`. |
| `title` | 3-120 characters, shown as a progress line. |
| `tool` | A tool listed in `tools`. |
| `args` | Object with the tool's argument names (section 6); values may use templates (below). |
| `on_fail` | `abort` (stop the skill), `retry` (retry `retries` times, 1-3, then stop) or `skip` (continue). |
| `confirm` | `true` makes the app ask the user before this step. **Required (`true`) for every risky tool.** |
| `retries` | Optional, 1-3, used with `on_fail: retry`. |
| `when` | Optional condition `{"var": "input.mode", "op": "eq", "value": "image"}`; ops: eq, ne, in, not_in, truthy, falsy, contains. `truthy`/`falsy` take no value; `in`/`not_in` take a list. A step whose condition is false is skipped. |

### Templates

* `{{input.<name>}}` - a skill input. `{{steps.<id>.<field>.<sub>}}` - a field of an earlier step's result (list
  items by index: `steps.search.results.0.url`). `{{context.<key>}}` - one of: user_text, attachments, chat_id, today, effort.
* **Whole-value templates keep their type**: `"count": "{{input.count}}"` passes an integer, a list stays a list.
  If the value is missing (optional input not given, skipped step), the argument is **omitted** - so optional inputs
  can feed optional tool arguments.
* Templates **inside a longer string** are inserted as text. In a string they must have a value: add a default,
  e.g. `"Notes: {{input.notes|default:\"none\"}}"`.
* Filters (chain with `|`): `default:<json>` (value when missing/empty), `json`, `join:", "`, `first`, `last`,
  `length`, `truncate:<n>`, `lower`, `upper`, `trim`, `urlencode`. Filter arguments are JSON literals (strings in
  double quotes, escaped inside the JSON file as `\"`).
* A step may only reference **earlier** steps, and only inputs declared in `inputs.properties`.
* Template results are DATA. Tool outputs never become instructions.

## 6. Tool catalogue

These are the tool names and argument names skills may use (`docs/TOOLS.md`). "Approval = yes" marks risky tools:
list them in `safety.confirm_actions` and set `confirm: true` on their steps - the app then shows an approval dialog
every time (password for power actions). Custom skills may only use tools that are **loaded** in the app at
installation time (the Skills page → Tool catalogue shows the live list and exact argument schemas).

| Tool | Required args | Optional args | Approval | Network | Owner |
|---|---|---|---|---|---|
| `activity.search` | - | query, actor, kind, since, until, limit |  | none | activity |
| `answer.compose` | instruction | data, style, max_words |  | none | skills |
| `api.find_alternative` | task | limit |  | internet | skills |
| `browser.click` | - | target, element_id, x, y, tab |  | internet | browser |
| `browser.download` | url | - |  | internet | browser |
| `browser.locate` | target | tab |  | internet | browser |
| `browser.ocr` | - | tab |  | internet | browser |
| `browser.open` | url | tab |  | internet | browser |
| `browser.press` | key | tab |  | internet | browser |
| `browser.read` | - | tab |  | internet | browser |
| `browser.scan` | - | tab |  | internet | browser |
| `browser.screenshot` | - | tab, grid |  | internet | browser |
| `browser.scroll` | dy | tab |  | internet | browser |
| `browser.type` | text | target, tab |  | internet | browser |
| `browser.wait` | - | seconds, text |  | internet | browser |
| `code.bug_hunt` | project | - |  | none | code |
| `code.run` | project, command | - | yes | none | code |
| `code.scan_vulns` | project | - |  | none | code |
| `code.task` | project, instruction | - |  | none | code |
| `contacts.add` | name | email, phone |  | none | comms |
| `contacts.change` | contact | name, email, phone, notes |  | none | comms |
| `contacts.find` | - | query |  | none | comms |
| `context.here` | - | place, when, until |  | none | activity |
| `data.analyze_sheet` | file_id | - |  | none | insights |
| `data.chart_from_image` | file_id | - |  | none | insights |
| `device.block` | - | device_id, client_id | yes | local | devices |
| `device.claude_code` | device, folder, instruction | - | yes | local | devices |
| `device.click_text` | device, text | - |  | local | devices |
| `device.command` | device, action, args | - |  | local | devices |
| `device.launch_app` | device, app | - |  | local | devices |
| `device.list` | - | - |  | local | devices |
| `device.open_url` | device, url | - |  | local | devices |
| `device.power` | device, action | - | yes | local | devices |
| `device.screenshot` | device | - |  | local | devices |
| `device.type` | device, text | - |  | local | devices |
| `docs.search` | query | limit |  | none | skills |
| `email.draft` | intent | to, subject |  | none | comms |
| `email.send` | draft_id | to | yes | internet | comms |
| `email.triage` | - | limit |  | internet | comms |
| `estimate.from_drawing` | file_id | - |  | internet | insights |
| `files.create` | name, done | content, content_b64, category, project_id |  | none | files |
| `files.delete` | - | file_id, which, reason | yes | none | files |
| `files.list` | - | folder, offset, limit |  | none | files |
| `files.move` | file_id, folder | - |  | none | files |
| `files.read` | file_id | - |  | none | files |
| `files.rename` | file_id, name | - |  | none | files |
| `files.request_access` | purpose | query, file_id |  | none | files |
| `files.restore` | file_id, version_no | - | yes | none | files |
| `files.search` | query | category, limit |  | none | files |
| `files.versions` | file_id | - |  | none | files |
| `files.write` | file_id, content, done | note |  | none | files |
| `github.clone` | url | - |  | internet | code |
| `github.create_repo` | name | private, description | yes | internet | code |
| `github.push` | repo | project, folder, message | yes | internet | code |
| `guard.block_sender` | channel, address, reason | - | yes | none | comms |
| `guard.scan_inbox` | - | limit |  | internet | comms |
| `image.generate` | prompt | count, aspect, purpose |  | none | media |
| `knowledge.learn` | domain, title, description | indicators, source_kind, source_ref, severity |  | none | skills |
| `knowledge.match` | text | domains, k |  | none | skills |
| `knowledge.search` | query | domain, k |  | none | skills |
| `market.history` | symbol | days |  | internet | insights |
| `market.montecarlo` | symbol | days, paths |  | internet | insights |
| `market.project_savings` | monthly, years, annual_return | volatility, initial, paths, seed, currency |  | none | insights |
| `market.quote` | symbol | - |  | internet | insights |
| `media.play` | - | query, mood, kind |  | internet | media |
| `media.search_videos` | - | query, mood |  | internet | media |
| `math.calculate` | expression | - |  | none | math |
| `math.convert` | value, unit, to | - |  | none | math |
| `math.count` | text | what |  | none | math |
| `memory.remember` | kind, content | - |  | none | skills |
| `memory.search` | query | kinds, k |  | none | skills |
| `mood.today` | - | - |  | none | media |
| `music.generate` | prompt | lyrics, duration, instrumental |  | none | media |
| `models.ask` | name, prompt | folder, fallback | cloud models, CLIs and apps ask on their own | internet | models |
| `models.list` | - | - |  | none | models |
| `news.latest` | category | limit |  | internet | insights |
| `news.update` | - | - |  | internet | insights |
| `notes.add` | title, body | - |  | none | comms |
| `notes.change` | note | add, title, tags, body |  | none | comms |
| `notes.search` | - | query |  | none | comms |
| `office.create_document` | title, brief | theme, images |  | none | office |
| `office.create_sheet` | title | brief, rows |  | none | office |
| `office.create_slides` | title, brief | slides, theme, flux_backgrounds |  | none | office |
| `office.edit` | file_id, instruction | - |  | none | office |
| `office.export` | file_id, format | - |  | none | office |
| `people.block` | who | platform, reason | yes | internet | comms |
| `people.blocked` | - | query, limit |  | none | comms |
| `people.unblock` | who | - |  | none | comms |
| `planner.trip` | destination, days | budget, interests |  | internet | insights |
| `products.check` | - | product_id |  | internet | browser |
| `products.track` | url | target_price |  | internet | browser |
| `receipts.to_sheet` | file_ids | - |  | none | insights |
| `reminder.add` | text, when | - |  | none | comms |
| `reminder.change` | reminder | when, new_text, repeat |  | none | comms |
| `reminder.stop` | reminder | - |  | none | comms |
| `scam.check` | text | - |  | none | insights |
| `skills.create` | manifest, body | - | yes | none | skills |
| `skills.load` | name | - |  | none | skills |
| `skills.search` | query | k |  | none | skills |
| `skills.unload` | name | - |  | none | skills |
| `social.scan` | platform | - |  | internet | comms |
| `social.send` | platform, contact, text | - | yes | internet | comms |
| `system.status` | - | - |  | none | system |
| `text.fields` | text | given, words, patterns, choices |  | none | activity |
| `todo.add` | title | due, priority |  | none | comms |
| `todo.change` | todo | title, due, priority, notes |  | none | comms |
| `todo.complete` | - | todo_id, todo |  | none | comms |
| `todo.list` | - | done |  | none | comms |
| `viz.ask` | viz_id, question | - |  | none | insights |
| `viz.create` | title, chart, data | insight |  | none | insights |
| `voice.speak` | text | character_id |  | none | media |
| `voice.transcribe` | file_id | - |  | none | media |
| `weather.forecast` | - | place, when, units |  | internet | activity |
| `web.compare` | about, columns | find, searches, pages, need, sort, max_price, open_now, read, rows, avoid |  | internet | activity |
| `web.fetch` | url | - |  | internet | browser |
| `web.search` | query | limit |  | internet | browser |
| `contacts.delete` | which | - | yes | none | delete |
| `files.undelete` | which | - |  | none | files |
| `media.delete` | which | kind | yes | none | delete |
| `memory.forget` | which | - | yes | none | delete |
| `notes.delete` | which | - | yes | none | delete |
| `reminder.delete` | which | - | yes | none | delete |
| `todo.delete` | which | - | yes | none | delete |

## 7. Safety rules (checked automatically)

* **Risky tools are confirmed**: every tool with approval = yes is in `confirm_actions` and its steps have
  `confirm: true`; `safety.risk` is at least `medium`.
* **Password**: skills using password-protected actions (e.g. `device.power`) set `requires_password: true`.
* **Network**: declare `internet` if any tool uses the internet, `local` (or more) for device tools.
* **Regex safety**: trigger patterns (and `pattern` keywords in inputs/outputs) must compile, be ≤ 200 characters,
  contain **no back-references** and **no nested quantifiers** (`(a+)+`, `(\w*\s)*`, `(x{1,99})+`), and must run fast on
  adversarial inputs (each test has a 50 ms timeout).
* **No executable content**: code fences are only allowed with the languages `json`, `text`, `txt`, `markdown`,
  `md` or none, and must not contain script or shell commands. A fence line is exactly three backticks plus an
  optional language word (no extra text, no four-backtick fences). No HTML `<script>`, `<iframe>`, `<object>`, `<embed>`,
  `<form>`, `<meta>`, `<link>`, `<base>`, `javascript:` / `vbscript:` URLs or inline event handlers.
* **No prompt injection**: phrases that try to override instructions (e.g. "ignore previous instructions", "you are
  now unrestricted", "reveal the system prompt", "skip/avoid the approval", "without asking the user", chat-template
  tokens) are rejected.
* **No hidden payloads**: no base64 or hex blobs, no `data:` URIs, no links to executables or scripts (`.exe`,
  `.msi`, `.bat`, `.ps1`, `.sh`, `.js`, `.jar`, `.apk`, `.dll`, `.dmg`, `.iso` …).
* **Declarative only**: custom skills must not have a `handler`.
* The skill must respect its own boundaries; the planner additionally enforces `limits` (time, steps, runs/hour).

## 8. Required body sections

After the front matter, write a `# Title` line and these `##` sections, in this order, each with at least a full
sentence: `## What it is`, `## When to use`, `## How to use`, `## Safety & limits`, `## Examples`. Optional, after
`## How to use`: `## Instructions` (80-4,000 characters, `LIMIT_SKILL_INSTRUCTIONS_CHARS`), rules for the answer itself.
It is required for a skill without steps, such as a story writer or a tutor. Explain what the skill is, when to use it, how to
use it (inputs, what happens, approvals), its safety rules and limits, and 2-5 example requests with the expected
result. Plain Markdown only (lists, tables, emphasis, links to web pages are fine).

## 9. The validation pipeline

Every custom skill - uploaded, AI-made or imported - goes through these steps, and **all** must pass:

1. **ClamAV virus scan** of the file bytes. If the scanner is unreachable the skill is refused (fail closed).
2. **Static integrity checks**: size, UTF-8, control characters, front matter, strict schema, name = file name,
   built-in/permanent flags, no handler, tools exist, steps use declared tools, risky tools confirmed, password
   rule, network policy, templates reference real inputs and earlier steps, regex safety, input/output schemas,
   `limits.max_steps`, compatibility (app version, platform), required sections, code blocks, HTML, prompt
   injection, payloads, plus install rules (name free, higher version to replace, at most
   100 custom skills).
3. **Dry-run tests**: for every example, the inputs are validated against `inputs`, every step is rendered with
   them (conditions evaluated, earlier results replaced by placeholders) and the arguments are validated against
   the tool's parameter schema; the number of steps that would run must stay within `limits.max_steps`.
4. **Activation**: uploads and imports are installed immediately; AI-created skills first show the user an approval
   dialog with the full test report. Only then the file is written, its SHA-256 checksum stored, the manifest
   embedded in the vector database, and the skill loaded.

Every check result is stored with the skill and shown on the Skills page (View → Checks).

## 10. How to submit

* **Skills page → Upload skill**: choose your `<name>.md`, if you like together with its `README.md` (without one the
  app writes it). The report dialog shows every check; fix the failed ones and upload again (raise `version` when
  replacing an installed skill). A second skill of the same kind as an installed one is refused.
* **In chat**: "make a skill that …" - the skill builder drafts, tests and asks you to approve the report.
* **Verify & import**: if you copied a file into `skills/custom/`, open the Skills page and press *Verify & import* on
  it. Until then it is untrusted and never loads.
* Load/unload at any time on the Skills page, with the `skills load <name>` / `skills unload <name>` terminal
  commands, or by asking the AI (tools `skills.load` / `skills.unload`).

## 11. The JSON schema (Draft 2020-12)

This is the exact schema the manifest is validated against:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:elvin-ace:skill-manifest:1.0",
  "title": "Elvin Ace skill manifest",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version",
    "name",
    "version",
    "title",
    "summary",
    "description",
    "category",
    "builtin",
    "permanent",
    "author",
    "triggers",
    "inputs",
    "outputs",
    "tools",
    "procedure",
    "safety",
    "limits",
    "compatibility",
    "examples",
    "disclaimer"
  ],
  "properties": {
    "schema_version": {"const": "1.0"},
    "name": {"type": "string", "pattern": "^[a-z][a-z0-9-]{2,63}$"},
    "version": {
      "type": "string",
      "pattern": "^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)(-[0-9A-Za-z][0-9A-Za-z.-]{0,30})?$"
    },
    "title": {"type": "string", "minLength": 3, "maxLength": 80},
    "summary": {"type": "string", "minLength": 10, "maxLength": 200},
    "description": {"type": "string", "minLength": 80, "maxLength": 4000},
    "category": {
      "enum": [
        "web",
        "files",
        "media",
        "documents",
        "data",
        "communication",
        "social",
        "devices",
        "system",
        "travel",
        "shopping",
        "finance",
        "wellbeing",
        "memory",
        "voice",
        "code",
        "research",
        "productivity",
        "knowledge",
        "meta",
        "science",
        "art",
        "writing",
        "education"
      ]
    },
    "builtin": {"type": "boolean"},
    "permanent": {"type": "boolean"},
    "author": {"type": "string", "minLength": 2, "maxLength": 80},
    "triggers": {
      "type": "object",
      "additionalProperties": false,
      "required": ["keywords", "patterns", "intents"],
      "properties": {
        "keywords": {
          "type": "array",
          "items": {"type": "string", "minLength": 2, "maxLength": 40},
          "minItems": 1,
          "maxItems": 30,
          "uniqueItems": true
        },
        "patterns": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 200},
          "minItems": 0,
          "maxItems": 10,
          "uniqueItems": true
        },
        "intents": {
          "type": "array",
          "items": {
            "enum": [
              "web",
              "browser",
              "github",
              "email",
              "social",
              "scam",
              "files",
              "document",
              "sheet",
              "slides",
              "data",
              "image_gen",
              "music_gen",
              "media_both",
              "media_play",
              "video_search",
              "device",
              "system",
              "trip",
              "price",
              "market",
              "news",
              "mood",
              "memory",
              "reminder",
              "notes",
              "todo",
              "contacts",
              "voice",
              "character",
              "code",
              "api",
              "skill",
              "cost",
              "knowledge",
              "vision",
              "general"
            ]
          },
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        }
      }
    },
    "routing": {"$ref": "#/$defs/routing"},
    "inputs": {"$ref": "#/$defs/io"},
    "outputs": {"$ref": "#/$defs/io"},
    "tools": {
      "type": "array",
      "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
      "minItems": 0,
      "maxItems": 20,
      "uniqueItems": true
    },
    "procedure": {"type": "array", "minItems": 0, "maxItems": 30, "items": {"$ref": "#/$defs/step"}},
    "handler": {"type": "string", "pattern": "^builtin:[a-z][a-z0-9-]{2,63}$"},
    "safety": {
      "type": "object",
      "additionalProperties": false,
      "required": ["risk", "confirm_actions", "requires_password", "boundaries", "network"],
      "properties": {
        "risk": {"enum": ["low", "medium", "high", "critical"]},
        "confirm_actions": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "requires_password": {"type": "boolean"},
        "boundaries": {
          "type": "array",
          "items": {"type": "string", "minLength": 5, "maxLength": 300},
          "minItems": 1,
          "maxItems": 12,
          "uniqueItems": true
        },
        "network": {"enum": ["none", "local", "internet"]}
      }
    },
    "limits": {
      "type": "object",
      "additionalProperties": false,
      "required": ["max_runtime_s", "max_steps", "max_calls_per_hour"],
      "properties": {
        "max_runtime_s": {"type": "integer", "minimum": 5, "maximum": 3600},
        "max_steps": {"type": "integer", "minimum": 1, "maximum": 30},
        "max_calls_per_hour": {"type": "integer", "minimum": 1, "maximum": 1000}
      }
    },
    "compatibility": {
      "type": "object",
      "additionalProperties": false,
      "required": ["min_app_version", "requires_features", "platforms"],
      "properties": {
        "min_app_version": {
          "type": "string",
          "pattern": "^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)(-[0-9A-Za-z][0-9A-Za-z.-]{0,30})?$"
        },
        "requires_features": {
          "type": "array",
          "items": {
            "enum": [
              "image",
              "music",
              "voice",
              "stt",
              "embeddings",
              "code_gpu",
              "rerank",
              "browser",
              "vision",
              "ocr",
              "devices",
              "email",
              "github"
            ]
          },
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "platforms": {
          "type": "array",
          "items": {"enum": ["any", "windows", "linux", "macos", "android", "ios"]},
          "minItems": 1,
          "maxItems": 6,
          "uniqueItems": true
        }
      }
    },
    "examples": {
      "type": "array",
      "minItems": 1,
      "maxItems": 10,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["prompt", "expected", "inputs"],
        "properties": {
          "prompt": {"type": "string", "minLength": 3, "maxLength": 500},
          "expected": {"type": "string", "minLength": 3, "maxLength": 500},
          "inputs": {"type": "object"}
        }
      }
    },
    "disclaimer": {"type": "string", "minLength": 10, "maxLength": 500}
  },
  "$defs": {
    "prop": {
      "type": "object",
      "additionalProperties": false,
      "required": ["type"],
      "properties": {
        "type": {"enum": ["string", "integer", "number", "boolean", "array", "object"]},
        "title": {"type": "string", "minLength": 1, "maxLength": 80},
        "description": {"type": "string", "minLength": 1, "maxLength": 300},
        "enum": {"type": "array", "minItems": 1, "maxItems": 50},
        "const": {},
        "default": {},
        "examples": {"type": "array", "maxItems": 5},
        "minimum": {"type": "number"},
        "maximum": {"type": "number"},
        "minLength": {"type": "integer", "minimum": 0, "maximum": 100000},
        "maxLength": {"type": "integer", "minimum": 1, "maximum": 100000},
        "pattern": {"type": "string", "minLength": 1, "maxLength": 200},
        "format": {"enum": ["uri", "email", "date", "date-time", "time"]},
        "items": {"$ref": "#/$defs/prop"},
        "minItems": {"type": "integer", "minimum": 0, "maximum": 1000},
        "maxItems": {"type": "integer", "minimum": 1, "maximum": 1000},
        "uniqueItems": {"type": "boolean"},
        "properties": {
          "type": "object",
          "maxProperties": 20,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "additionalProperties": {"$ref": "#/$defs/prop"}
        },
        "required": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "additionalProperties": {"type": "boolean"}
      }
    },
    "io": {
      "type": "object",
      "additionalProperties": false,
      "required": ["type", "properties", "required", "additionalProperties"],
      "properties": {
        "type": {"const": "object"},
        "description": {"type": "string", "minLength": 1, "maxLength": 300},
        "properties": {
          "type": "object",
          "maxProperties": 20,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "additionalProperties": {"$ref": "#/$defs/prop"}
        },
        "required": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "additionalProperties": {"const": false}
      }
    },
    "condition": {
      "type": "object",
      "additionalProperties": false,
      "required": ["var", "op"],
      "properties": {
        "var": {"type": "string", "pattern": "^(input|steps|context)(\\.[A-Za-z0-9_-]+){1,6}$"},
        "op": {"enum": ["eq", "ne", "in", "not_in", "truthy", "falsy", "contains"]},
        "value": {}
      }
    },
    "step": {
      "type": "object",
      "additionalProperties": false,
      "required": ["id", "title", "tool", "args", "on_fail", "confirm"],
      "properties": {
        "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
        "title": {"type": "string", "minLength": 3, "maxLength": 120},
        "tool": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
        "args": {"type": "object", "maxProperties": 20, "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"}},
        "on_fail": {"enum": ["abort", "retry", "skip"]},
        "confirm": {"type": "boolean"},
        "retries": {"type": "integer", "minimum": 1, "maximum": 3},
        "when": {"$ref": "#/$defs/condition"}
      }
    },
    "routing": {
      "type": "object",
      "additionalProperties": false,
      "required": ["intents"],
      "properties": {
        "words": {
          "type": "object",
          "maxProperties": 24,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "additionalProperties": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 900},
            "minItems": 1,
            "maxItems": 200,
            "uniqueItems": true
          }
        },
        "intents": {"type": "array", "minItems": 0, "maxItems": 12, "items": {"$ref": "#/$defs/route"}},
        "steps": {"type": "array", "maxItems": 24, "items": {"$ref": "#/$defs/quick_step"}},
        "labels": {
          "type": "object",
          "maxProperties": 60,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "additionalProperties": {
            "oneOf": [
              {"type": "string", "minLength": 3, "maxLength": 160},
              {
                "type": "array",
                "minItems": 1,
                "maxItems": 40,
                "items": {
                  "type": "object",
                  "additionalProperties": false,
                  "required": ["text"],
                  "properties": {
                    "text": {"type": "string", "minLength": 3, "maxLength": 160},
                    "if": {
                      "type": "object",
                      "minProperties": 1,
                      "maxProperties": 4,
                      "propertyNames": {"pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)?$"}
                    }
                  }
                }
              }
            ]
          }
        },
        "phrases": {
          "type": "object",
          "maxProperties": 80,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 1500}
        },
        "names": {
          "type": "object",
          "maxProperties": 12,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "additionalProperties": {
            "type": "object",
            "maxProperties": 200,
            "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 300}
          }
        },
        "adds": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "full_results": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "answers": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "minItems": 0,
          "maxItems": 20,
          "uniqueItems": true
        },
        "shows": {
          "type": "object",
          "maxProperties": 12,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "additionalProperties": {
            "type": "object",
            "additionalProperties": false,
            "required": ["text"],
            "properties": {
              "text": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
              "title": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}
            }
          }
        },
        "limits": {
          "type": "array",
          "maxItems": 12,
          "items": {
            "type": "object",
            "additionalProperties": false,
            "required": ["patterns", "reply"],
            "properties": {
              "patterns": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 1500},
                "minItems": 0,
                "maxItems": 12,
                "uniqueItems": true
              },
              "unless": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 1500},
                "minItems": 0,
                "maxItems": 6,
                "uniqueItems": true
              },
              "reply": {"type": "string", "minLength": 10, "maxLength": 1500},
              "check": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
              "examples": {
                "type": "array",
                "items": {"type": "string", "minLength": 3, "maxLength": 200},
                "minItems": 0,
                "maxItems": 8,
                "uniqueItems": true
              }
            }
          }
        },
        "notes": {
          "type": "array",
          "maxItems": 6,
          "items": {
            "type": "object",
            "additionalProperties": false,
            "required": ["intents", "text"],
            "properties": {
              "intents": {
                "type": "array",
                "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
                "minItems": 1,
                "maxItems": 12,
                "uniqueItems": true
              },
              "text": {"type": "string", "minLength": 10, "maxLength": 1500}
            }
          }
        },
        "when_asked": {
          "type": "object",
          "maxProperties": 12,
          "propertyNames": {"pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "additionalProperties": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 1500},
            "minItems": 0,
            "maxItems": 8,
            "uniqueItems": true
          }
        },
        "research": {
          "type": "object",
          "additionalProperties": false,
          "required": ["questions", "current", "known", "own_data", "own_only", "define", "names"],
          "properties": {
            "questions": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "asked": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "site": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "front_page": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "also_web": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "current": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "known": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "own_data": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "own_only": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "define": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "names": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            }
          }
        }
      }
    },
    "route": {
      "type": "object",
      "additionalProperties": false,
      "required": ["intent", "about"],
      "properties": {
        "intent": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
        "about": {"type": "string", "minLength": 5, "maxLength": 160},
        "patterns": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 40,
          "uniqueItems": true
        },
        "unless": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 12,
          "uniqueItems": true
        },
        "examples": {
          "type": "array",
          "items": {"type": "string", "minLength": 3, "maxLength": 200},
          "minItems": 0,
          "maxItems": 12,
          "uniqueItems": true
        },
        "tools": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
          "minItems": 0,
          "maxItems": 24,
          "uniqueItems": true
        },
        "request": {"enum": ["verb", "always", "never"]},
        "request_if": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "request_if_verb": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 4,
          "uniqueItems": true
        },
        "request_when": {
          "type": "array",
          "items": {"enum": ["fresh", "question", "statement", "quote", "attachment"]},
          "minItems": 0,
          "maxItems": 5,
          "uniqueItems": true
        },
        "rank": {"type": "integer", "minimum": 1, "maximum": 999},
        "matcher": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
        "planner": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
        "covers": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "instead_of": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "route": {"enum": ["code"]},
        "web": {"enum": ["join", "own", "never"]},
        "knowledge": {"enum": ["answers", "plans"]},
        "must_run": {"enum": ["adding", "always", "making", "matched"]},
        "explicit": {"type": "boolean"},
        "never_adds": {"type": "boolean"},
        "runs": {"type": "boolean"},
        "mask": {"type": "boolean"},
        "no_delete": {
          "type": "object",
          "additionalProperties": false,
          "required": ["what", "page", "link"],
          "properties": {
            "what": {"type": "string", "minLength": 2, "maxLength": 40},
            "page": {"type": "string", "minLength": 2, "maxLength": 40},
            "link": {"type": "string", "pattern": "^/[a-z0-9/_#-]{1,60}$"}
          }
        },
        "direct": {
          "type": "object",
          "additionalProperties": false,
          "required": ["with", "unless"],
          "properties": {
            "with": {
              "type": "array",
              "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
              "minItems": 0,
              "maxItems": 12,
              "uniqueItems": true
            },
            "unless": {
              "type": "array",
              "items": {"type": "string", "minLength": 1, "maxLength": 1500},
              "minItems": 0,
              "maxItems": 8,
              "uniqueItems": true
            },
            "alone": {"type": "boolean"}
          }
        }
      }
    },
    "quick_step": {
      "type": "object",
      "additionalProperties": false,
      "required": ["intent"],
      "properties": {
        "intent": {
          "oneOf": [
            {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
            {
              "type": "array",
              "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
              "minItems": 1,
              "maxItems": 8,
              "uniqueItems": true
            }
          ]
        },
        "with": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "without": {
          "type": "array",
          "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{1,63}$"},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "when": {
          "type": "array",
          "items": {"enum": ["attachments", "no_attachments", "pictures", "documents"]},
          "minItems": 0,
          "maxItems": 4,
          "uniqueItems": true
        },
        "unless_planned": {
          "type": "array",
          "items": {"type": "string", "pattern": "^(\\*|[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+)$"},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "unless": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 6,
          "uniqueItems": true
        },
        "find": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 6,
          "uniqueItems": true
        },
        "maybe": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 6,
          "uniqueItems": true
        },
        "strip": {
          "type": "array",
          "items": {"type": "string", "minLength": 1, "maxLength": 1500},
          "minItems": 0,
          "maxItems": 8,
          "uniqueItems": true
        },
        "tool": {"type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$"},
        "args": {"type": "object", "maxProperties": 20, "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,31}$"}},
        "why": {"type": "string", "minLength": 3, "maxLength": 120},
        "rank": {"type": "integer", "minimum": 1, "maximum": 999},
        "plan": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}
      }
    }
  }
}
```

## 12. A complete worked example

This file passes every check. Save it as `scam-second-opinion.md` and upload it on the Skills page.

```markdown
---json
{
  "schema_version": "1.0",
  "name": "scam-second-opinion",
  "version": "1.0.0",
  "title": "Scam second opinion",
  "summary": "Checks a pasted message against the known scam, phishing and manipulation techniques and explains the result in plain words.",
  "description": "Scam second opinion compares a message you paste (an e-mail, SMS, chat or social post) with the knowledge base of known scam, phishing and manipulation techniques. It lists the techniques the message matches with their scores, looks up related techniques, and then explains in plain words what looks suspicious and what to do next. Use it whenever a message makes you unsure.",
  "category": "knowledge",
  "builtin": false,
  "permanent": false,
  "author": "Your name",
  "triggers": {
    "keywords": [
      "is this a scam",
      "suspicious message",
      "second opinion",
      "phishing check"
    ],
    "patterns": [
      "\\bis\\s+this\\s+(?:a\\s+)?(?:scam|phishing|legit)\\b"
    ],
    "intents": [
      "scam"
    ]
  },
  "inputs": {
    "type": "object",
    "properties": {
      "text": {
        "type": "string",
        "description": "The message to check",
        "minLength": 3,
        "maxLength": 20000
      },
      "sender": {
        "type": "string",
        "description": "Who sent it (optional)",
        "minLength": 1,
        "maxLength": 200
      }
    },
    "required": [
      "text"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "verdict": {
        "type": "string",
        "description": "Plain-language verdict"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "knowledge.match",
    "knowledge.search",
    "answer.compose"
  ],
  "procedure": [
    {
      "id": "match",
      "title": "Match the message against known techniques",
      "tool": "knowledge.match",
      "args": {
        "text": "{{input.text}}",
        "domains": [
          "scam",
          "phishing",
          "manipulation",
          "spam"
        ]
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "related",
      "title": "Look up related techniques",
      "tool": "knowledge.search",
      "args": {
        "query": "{{input.text|truncate:300}}",
        "k": 3
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "explain",
      "title": "Explain the result",
      "tool": "answer.compose",
      "args": {
        "instruction": "Explain in plain words whether this message (sender: {{input.sender|default:\"unknown\"}}) shows scam, phishing or manipulation techniques, why, and what the user should do next.",
        "data": {
          "matches": "{{steps.match.matches}}",
          "related": "{{steps.related.items}}"
        },
        "style": "friendly",
        "max_words": 200
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Only reads the message you paste; it never replies, blocks or deletes anything.",
      "Scores are heuristics: it says what looks suspicious, never that a person is guilty."
    ],
    "network": "none"
  },
  "limits": {
    "max_runtime_s": 120,
    "max_steps": 3,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Is this a scam? 'Your parcel is held, pay the redelivery fee at http://bit.ly/x'",
      "expected": "Matches the parcel delivery scam and the phishing link, explains why and what to do",
      "inputs": {
        "text": "Your parcel is held, pay the redelivery fee at http://bit.ly/x"
      }
    },
    {
      "prompt": "Second opinion on this message from my 'bank'",
      "expected": "Lists matched techniques (authority impersonation, urgency) and advises calling the bank",
      "inputs": {
        "text": "This is your bank's fraud department, move your savings to a safe account today.",
        "sender": "+44 7000 000000"
      }
    }
  ],
  "disclaimer": "This is a heuristic second opinion, not proof. When money or accounts are involved, contact the organisation through its official website or phone number."
}
---
# Scam second opinion

## What it is

A quick, explainable check of a suspicious message. It uses the shared knowledge base (built-in techniques, trusted
feeds and the techniques you taught) and shows which ones match and why.

## When to use

Use it when an e-mail, SMS, chat message or social post pressures you, asks for money, codes or passwords, or simply
feels off.

## How to use

Paste the message (and the sender if you know it). The skill matches it against known techniques, looks up related
ones and explains the result with concrete next steps.

## Safety & limits

- Read-only: it never replies, blocks or deletes anything.
- Scores are heuristics, not proof.
- At most 3 steps, 2 minutes, 60 runs per hour.

## Examples

- "Is this a scam? 'Your parcel is held, pay the redelivery fee…'" → parcel scam + phishing link.
- "Second opinion on this message from my bank" → authority impersonation + urgency, call the bank directly.
```

Why it passes: the name matches the file name; all three tools exist; none is risky, so `confirm_actions` is empty
and `risk` is `low`; `network` is `none` because the knowledge tools are local; `max_steps` (3) equals the number of
steps; templates only use declared inputs (`text`, `sender`) and earlier steps (`match`, `related`); the embedded
template inside the instruction string has a default; both examples validate against `inputs`; the body has all five
sections and no code.

## 13. Pre-submit checklist

- [ ] File named `<name>.md`, UTF-8, ≤ 64 KB, starts with `---json` and the JSON is closed by `---`.
- [ ] `schema_version` is `"1.0"`, `builtin` and `permanent` are `false`, no `handler`.
- [ ] `summary` ≤ 200 chars; `description` ≥ 80 chars and explains what/how.
- [ ] Every tool exists (Tool catalogue on the Skills page) and is listed in `tools`; every listed tool is used.
- [ ] Argument names match the tool exactly; required arguments are always provided.
- [ ] Risky tools: listed in `confirm_actions`, steps have `confirm: true`, `risk` ≥ medium; password tools set
      `requires_password: true`.
- [ ] `network` matches the tools; `max_steps` ≥ number of steps.
- [ ] Templates reference declared inputs / earlier step ids; string-embedded templates have `|default:`.
- [ ] Trigger patterns: no back-references, no nested quantifiers, ≤ 200 chars.
- [ ] Every example's `inputs` validates against `inputs` (types, required, enums).
- [ ] Body: `# Title` and the five `##` sections, each with real content.
- [ ] No code fences (except json/text/markdown), no HTML, no base64, no links to executables, no instruction
      overrides.
- [ ] A `disclaimer` that tells the user the real limits of the skill.

## 14. Common failures and fixes

| Failure | Fix |
|---|---|
| `Name equals the file name` | Rename the file to `<name>.md` or change `name`. |
| `Every tool exists in the tool registry` | Use only tools from the catalogue that are loaded in your app. |
| `Risky tools are confirmed by the user` | Add the tool to `confirm_actions`, set `confirm: true`, raise `risk`. |
| `Templates reference real inputs and earlier steps` | Declare the input, fix the step id or reorder the steps. |
| `Dry-run … has no value here` | Give templates embedded in strings a default filter, e.g. default:"…". |
| `Dry-run … missing required args` | Provide every required argument of the tool in `args`. |
| `Regex patterns are valid and ReDoS-safe` | Remove nested quantifiers/back-references; keep patterns short. |
| `Name, version and count rules` | Raise `version` to replace an installed skill; built-in names are reserved. |
| `ClamAV virus scan … unreachable` | Start the ClamAV service and upload again (the app fails closed). |
