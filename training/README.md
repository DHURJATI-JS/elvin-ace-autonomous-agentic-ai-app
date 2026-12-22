# Training data

What Elvin Ace has learned or been taught that ships with the code: reviewed knowledge, tested device recipes, the
soak-test prompt catalogue, the lessons and failure rules of the AI training runs and, if the owner opts in, the
owner's corrections of wrong answers. Everything here is plain
UTF-8 JSON or Markdown with LF line endings and no absolute paths, so it diffs well in git and loads on any machine.

Nothing in this folder is personal. Memories about the user, chats, mail, contacts, notes, the vault, files and
device data never leave the database (see [What is never exported](#what-is-never-exported)).

## Files

| File | What it is | Written by | Loaded by |
|---|---|---|---|
| `knowledge.json` | Scam / manipulation / phishing / site-flow techniques that were learned and reviewed | `scripts/export_training_data.py` | the startup importer (`app/services/training_data.py`) |
| `lessons.json` | Corrections of wrong answers made in the AI training runs | the export, when there are any | the startup importer, as "error" memories (lessons) |
| `playbook.json` | Failure rules the training runs concluded: what to do when a tool fails | the export, when there are any | the startup importer, into the failure playbook |
| `corrections.json` | *Optional.* The **owner's** corrections of wrong answers, personal data removed | the export, only with `--include-corrections` | the startup importer, as "error" memories (lessons) |
| `skills.json` + `skills/<name>.md` | Custom skills that passed the validation pipeline | the export | not automatic: install one with *Verify & import* (see below) |
| `soak_cases.json` | The prompts of the real-AI soak test with the checks of each answer | the export, from `scripts/stress/soak_cases.py` | documentation / other test harnesses (the soak test itself reads the Python file) |
| `recipes/*.json` | Tested step-by-step procedures for apps and sites (`"schema": "elvin.recipe/1"`) | by hand | `app/services/recipes.py`, read from the files whenever a recipe is used |

The built-in knowledge seeds and the built-in skills are not duplicated here: they live in
`app/services/knowledge.py` (`SEEDS`) and `skills/builtin/` (pinned by `app/skills/builtin.lock.json`).

## Common envelope

`knowledge.json`, `lessons.json`, `playbook.json`, `corrections.json` and `skills.json` share one envelope:

```json
{
  "format": "elvin-ace-training/knowledge",
  "version": 1,
  "about": "what the file holds",
  "license": "MIT, like the code (see LICENSE) ...",
  "generated_by": "scripts/export_training_data.py",
  "items": []
}
```

Items are sorted and carry stable ids, and the files contain no timestamps: exporting the same database twice gives
byte-identical files, and an unchanged file is not rewritten. Keys are sorted, the indent is 2 spaces.

## knowledge.json

One item per technique:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | `kn-` + 12 hex characters of SHA-256 over the domain and the normalised title: the same on every install |
| `domain` | string | `scam`, `manipulation`, `phishing`, `spam`, `site-flow` ... (`^[a-z][a-z0-9-]{1,31}$`) |
| `title` | string | 3-200 characters |
| `description` | string | how the technique works, in our own words (10-4000 characters) |
| `indicators` | object | `phrases` (lower-case, matched as words), `patterns` (regular expressions that passed the ReDoS checks), `signals`, `examples`, `steps` (ordered, for site flows): lists of strings |
| `severity` | string | `low`, `medium`, `high` or `critical` |
| `skill` | string or null | the skill that learned it, e.g. `scam-guard`, `github-repo-upload` |
| `provenance.origin` | string | `trusted_feed` (from a trusted security source) or `curated` (taught by the owner, or AI-inferred and then approved) |
| `provenance.sources` | list | the source URLs (http/https only; credentials, query strings and fragments removed) |
| `provenance.trust` | number | 0-1, as in the source install |

**Provenance and third-party text.** A technique learned from a feed article keeps only the article's URL. When the
stored description may repeat the article - a rule-extracted item, a near-copy of the stored article summary, or
(once the article was pruned after `NEWS_RETENTION_DAYS`) an item with the rule extractor's low trust below 0.7 -
the export replaces it with a description written from our own indicators and drops the quoted phrases. No article
text is ever included.

**Which items are exported:** status `active` only (pending and rejected items are not reviewed), never the built-in
seeds (they ship in code), never knowledge about the user's own devices or data (`devices`, `personal` ... domains).

**How they are loaded.** At every start the importer adds items a fresh install does not have yet. Trusted-feed
items keep `source_kind = "trusted_feed"` and their URLs; curated items become `source_kind = "builtin"` (shown as
*built-in*, cannot be deleted - only rejected) with their URLs or "Elvin Ace training data" as `source_ref`. A ledger
in the database (`app_settings`, key `training.ledger.knowledge`) remembers each imported item and the fingerprint
of its row:

* an item is inserted once; an item whose domain + title the user already has is skipped (the user's version wins);
* a newer `knowledge.json` (e.g. after `git pull`) updates an item only while its row is still exactly as imported;
* a row the user edited, rejected or deleted is never touched again - a deleted item is not brought back.

The install that exported the data skips its own items (`data/training-origin.json`, ids only, never committed).
Every imported file is validated like user input: unknown fields are ignored, unsafe regular expressions are
dropped, invalid items are skipped. Set `TRAINING_IMPORT=false` in `.env` to switch the importer off.

## Training data is kept apart from the owner's

The long AI test (`scripts/stress/ai_soak.py`) trains the app: it asks, corrects wrong answers and makes tools fail. What
is learned in its chats is marked as training data the moment it is stored (`meta.origin = "training"` on a lesson,
`origin = "training"` on a failure and its rule). `lessons.json` and `playbook.json` hold only that. A rule that needed
even one of the owner's own runs to reach its threshold counts as the owner's and is never exported.

**The content filter.** Before an item is written it is checked for:

* secrets: keys, tokens, passwords, private keys (the patterns of `scripts/check_publish_safe.py`);
* personal data: names of the owner's contacts and devices, e-mail addresses, phone numbers, IP addresses, host names,
  local paths, this PC's user name;
* profanity: `scripts/profanity_digests.txt`, a list of SHA-256 digests (source and licence: `THIRD_PARTY_NOTICES.md`).
  Look-alike spellings count too.

Lessons and rules must be clean as they are. Knowledge, skills and the owner's corrections are scrubbed first and dropped
when something is left or when they held a secret. The export report counts what was dropped, per file and reason,
without showing it. `scripts/check_publish_safe.py` applies the same checks to this folder, so a later edit cannot slip
past them.

## lessons.json

Each item is a correction of a wrong answer from a training run:

| Field | Meaning |
|---|---|
| `id` | `ls-` + 12 hex characters of SHA-256 over the question and the correction |
| `kind` | `training` |
| `question` | what was asked (up to 400 characters) |
| `wrong_reply` | always empty: the wrong answer was written with the owner's memories in the prompt, so it stays private |
| `correction` | the correction (up to 1200 characters) |

## playbook.json

Each item is a rule of the failure playbook (`app/services/playbook.py`): what to do when a tool fails in a known way.

| Field | Meaning |
|---|---|
| `id` | `pb-` + 12 hex characters of SHA-256 over tool, signature and action |
| `tool` | the tool that failed, e.g. `web.fetch` |
| `signature` | the error without its values, e.g. `no device matches <value>`: only words of a fixed vocabulary and placeholders |
| `action` | what to do: `{"do": "use", "steps": [{"tool", "args"}]}`, `{"do": "ask", "arg"}` (ask the user for that argument) or `{"do": "hint", "tools"}` (these tools helped; the model finds the arguments). `$url` = the failed call's `url`, `$*` = all its arguments, `$tool` = the same tool, `{{alt1.tab}}` = field `tab` of the first step's result |
| `cause`, `instruction` | the rule in words, for the reviewer |
| `evidence` | `tries` and `successes` it was concluded from |

The importer takes only the action, and only references, switches and the tools' own choices in it - no free text. It
writes cause and instruction anew, skips invalid rules and never touches a rule the install already has, so a rule the
owner switched off stays off. A rule never skips an approval.

## corrections.json (optional)

Only written with `python scripts/export_training_data.py --include-corrections`: the owner's own corrections, with the
fields of `lessons.json` (`kind` is `user_correction`, and `wrong_reply` holds the wrong answer, up to 800 characters).

Before it is written, every text is scrubbed: e-mail addresses become `[email]`, phone numbers `[phone]`, IP
addresses `[ip]`, file paths `[path]`, names from the contacts `[name]`, this PC's user and host name `[user]` /
`[host]`, tokens and passwords `[secret]` (placeholder addresses such as `someone@example.com` and 555 numbers are
kept). The importer stores each lesson once as an "error" memory with `source = "import"`; the user can edit or delete
it on the Memory page (a deleted lesson is not imported again). **Read every lesson in the export report before you
commit it** - a correction can mention private things the scrubber cannot recognise.

## skills.json and skills/

Custom skills (`skills/custom/` in a running install, created on the Skills page or by the AI skill builder) that
passed the validation pipeline (status `loaded` or `unloaded`; pending, invalid and tampered skills are left out).
Each `skills/<name>.md` is the skill file with personal data scrubbed; `skills.json` lists `name`, `file`, `version`,
`title`, `category`, `tools` and the `sha256` of the exported file. They are **not** installed automatically:
custom skills only become active through the app's pipeline. To use one, copy it into `skills/custom/` and click
*Verify & import* on the Skills page (virus scan, integrity checks, dry-run tests, your approval).

## soak_cases.json

Generated from `scripts/stress/soak_cases.py` (edit the Python file, then re-run the export). `cases` keeps the
catalogue order; each case has `id`, `category`, `turns` (each with `prompts` - paraphrases asked in turn -
`checks`, `new_chat`, `effort`), `correction`, `reprobe`, `reprobe_checks`, `teach`, `keep_lesson`, `heavy`,
`cleanup`, `min_cycle`, `approval_expected` and any field the catalogue adds later. A check is described as data:
`{"check": "has", "regex": [{"regex": "canberra", "flags": "is"}], "why": null}` - the helper that built it and its
arguments (`flags`: i = ignore case, s = dot matches newline, m = multiline; Python `re` syntax). Hand-written checks
appear as `{"check": "custom", "function": ..., "strings": [...]}` with the texts and patterns they use.
`markers` names the test marker and test contact (`soak-test`, `Soaktest Riley`); phone numbers in the cases are
fictional (555) and e-mail addresses use `example.com`.

## recipes/

Written by hand and validated by `app/services/recipes.py` (JSON schema `elvin.recipe/1`, see that module's
docstring for every field and step action). The service refuses unknown actions, dangerous keys or text, and
anything personal (drive or home paths, IP addresses, e-mail addresses), so a recipe stays portable.

## What is never exported

| In the database | Exported? | Why |
|---|---|---|
| Knowledge items: active, learned from trusted feeds or curated | yes | non-personal techniques, with provenance |
| Knowledge items: pending, rejected, built-in seeds, device facts | no | unreviewed / switched off / already in code / personal |
| Custom skills that passed the pipeline | yes | reviewed procedures (scrubbed) |
| Lessons from the AI training runs | yes | made by the test, checked by the content filter |
| Lessons from the user's own corrections | only with `--include-corrections`, in `corrections.json` | the user's own words: opt-in, scrubbed, listed for review |
| Failure rules the training runs alone support | yes | signatures and actions hold no values |
| Failure rules that needed the user's own runs, and every recorded failure | no | personal: the failures quote requests and tool arguments |
| Lessons from system / tool errors | no | runtime diagnostics of one install; they quote requests and tool arguments |
| Task patterns | no | the user's own repeated requests and their arguments |
| Memories: likes, dislikes, health, emotions, people, goals, routines, preferences and standing instructions, facts, chat summaries, skill usage | no | personal |
| Chats, messages, mail, contacts, notes, to-dos, reminders, the vault, files, media, devices, browser history | no | personal (never read by the export) |

The export reads the database in a read-only transaction and prints a review list (every exported item, plus counts
of what was left out) that is also saved to `data/training-export-report.md`.

## Licence

The training data is released under the MIT licence, like the code (see `LICENSE`). Descriptions and indicators
are the project's own text (written by the maintainer or generated locally by the app's models and then reviewed);
the source URLs in `provenance.sources` point to third-party pages that keep their own terms, and no third-party
text is copied into this folder.

## Refreshing it

```powershell
.venv\Scripts\python.exe scripts\export_training_data.py              # knowledge, skills, soak cases, training lessons + rules
.venv\Scripts\python.exe scripts\export_training_data.py --include-corrections   # + your own corrections (review them!)
.venv\Scripts\python.exe scripts\check_publish_safe.py                # must report OK before you commit
```

See `docs/PUBLISHING.md` for the whole publishing checklist.
