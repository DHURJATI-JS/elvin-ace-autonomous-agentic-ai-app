# Publishing Elvin Ace on GitHub

This is the checklist for putting the project - code **and** training data - into a public GitHub repository
without leaking secrets or personal data. Run every command from the project folder in PowerShell. Nothing here
changes the running app or its database.

## 1. Export the training data

```powershell
.venv\Scripts\python.exe scripts\export_training_data.py
```

It reads the database named in `.env` (read-only) and writes `training/knowledge.json`, `training/skills.json` (+
`training/skills/*.md`) and `training/soak_cases.json`, plus what the AI training runs (`scripts/stress/ai_soak.py`)
taught: `training/lessons.json` and `training/playbook.json`. Only non-personal material is exported; see
`training/README.md` for every file and for what is never exported.

**Training data stays apart from yours.** Lessons and failure rules are only exported when they come from the training
runs alone. What your own chats taught is counted in the report, never written.

**Everything is checked before it is written.** An item that holds a secret, the name of one of your contacts or
devices, an e-mail address, a phone number, an IP address, a host name, a local path or profanity is dropped. The
report says how many items were dropped from which file and why, without showing them.

* **Review** the list it prints (also saved to `data\training-export-report.md`): every exported item, with a note
  when personal data was removed or an article text was replaced. Delete or reword anything you do not want to
  publish (on the Knowledge page), then export again.
* **Your own corrections** of wrong answers are left out by default. To publish them too, add
  `--include-corrections`: they go, scrubbed, to a file of their own (`training/corrections.json`). Read every one in
  the report - a correction can mention private things that no scrubber recognises.
* Another database: `--database-url postgresql+asyncpg://user:password@127.0.0.1:5544/other`.

## 2. Run the safety check

```powershell
.venv\Scripts\python.exe scripts\check_publish_safe.py
.venv\Scripts\python.exe scripts\check_publish_safe.py --personal "Your Real Name" --personal "Your Street"
```

It looks at exactly the files git would commit (it applies `.gitignore` like git does) and must end with
`OK: nothing to fix`. It reports, with `file:line` and a masked excerpt:

* **secrets** - private keys, API keys and tokens, passwords in URLs or assignments, and any secret value from
  `.env` (compared by SHA-256 only; the values are never printed);
* **personal data** - your Windows user name and home folder, this PC's host name and IP addresses, e-mail
  addresses, phone numbers, LAN addresses outside the tests, and every `--personal` term;
* **files that must stay out** - anything over 50 MB, executables and other binaries, databases, logs, model files,
  archives, `data/`, `.env` files and keys, `PROMPT.md`. Pictures, fonts and the `.webm` demo videos may stay; their
  bytes are still searched for this PC's identity, and each demo video has a contact sheet you look at first;
* **training data** that is not UTF-8, not LF, not valid JSON or contains absolute paths, any IP address or host
  name, profanity, or the name of one of your contacts or devices - also when JSON escapes hide it. So an edit made
  after the export cannot slip past. Names are recognised by digests that the export leaves in
  `data/private-names.json`; run the export once on this PC first (without that file, e.g. in CI, the report says that
  names were not checked). Profanity is recognised by `scripts/profanity_digests.txt`: digests, so the repository holds
  no such words itself.

Fix a finding by editing the file (use placeholders such as `<you>`, `<this-PC-LAN-IP>`, `someone@example.com`,
`555-0100`) or by adding the file to `.gitignore`. Only a legitimate test fixture may go into the allow-list
`scripts/publish_allowlist.json` - one narrow rule with a `reason`. A `.env` secret can never be allow-listed.
`--list` shows the files that would be committed, `--show-allowed` what the allow-list let through, `--json` gives a
machine-readable report.

## 3. Create the repository and the first commit

Create an **empty** repository on github.com (no README, licence or .gitignore - the project has its own). Then:

```powershell
git init -b main
git config user.name "Your Name or handle"
git config user.email "<id>+<your-handle>@users.noreply.github.com"   # GitHub's private no-reply address
git add -A
git status --short | Measure-Object -Line          # the same number of files as the check reported
git status --short --ignored                       # .env, data/, PROMPT.md, tools/ ... must show as ignored (!!)
.venv\Scripts\python.exe scripts\check_publish_safe.py
git commit -m "Elvin Ace: initial public release"
```

The e-mail address in `git config user.email` is published in every commit. GitHub shows your no-reply address
under *Settings → Emails* ("Keep my email addresses private").

## 4. Push

```powershell
git remote add origin https://github.com/<your-handle>/<repository>.git
git push -u origin main
```

Then, on GitHub: *Settings → Code security* → enable **secret scanning** and **push protection**. CI
(`.github/workflows/ci.yml`: ruff + the test suite on Windows) runs on every push.

**Dependabot is switched off for this project.** There is no `.github/dependabot.yml` (the publish check refuses one),
and `.github/workflows/no-dependabot.yml` closes any pull request Dependabot still opens. On GitHub, also turn off
**Dependabot alerts** and **Dependabot security updates** under *Settings → Code security*: only the repository
settings can stop them. Elvin Ace checks its own packages for known vulnerabilities itself (*Settings → Security*).

**If a secret was ever committed or pushed**, removing the file is not enough: rotate it first (new `SECRET_KEY` /
`DATA_ENCRYPTION_KEY` via `scripts/init_env.py`, new gateway / API keys, new passwords), then rewrite the history.

## What stays out of the repository, and why

| Path / pattern | Why it is excluded |
|---|---|
| `.env`, `.env.*` (except `.env.example`) | `SECRET_KEY`, `DATA_ENCRYPTION_KEY`, passwords and API keys. A fresh install makes its own (`install.bat` → `scripts/init_env.py`). |
| `data/` | The running install: database dumps, uploads, the workspace, logs, test results, device and browser data. |
| `PROMPT.md` | The owner's private prompt log (the requirements in their own words). README and docs refer to it; it stays local. |
| `tools/`, `*.exe`, `*.dll`, `*.msi`, `*.pyd` | Binaries. `tools/tailwindcss.exe` is ~106 MB (GitHub refuses files over 100 MB); `install.bat` downloads it. |
| `skills/custom/*` (except `.gitkeep`) | Custom skills belong to one install's database (checksums, approvals). Reviewed ones ship as `training/skills/`. |
| `*.db`, `*.sqlite*`, `*-wal`, `*-shm`, `*.log` | Databases and logs hold personal data. |
| `*.gguf`, `*.safetensors`, `*.onnx`, `*.pt`, `*.bin` ... | Model weights: gigabytes, downloaded separately (see `docs/models/`). |
| `*.pem`, `*.key`, `*.crt`, `*.p12`, `*.pfx` | Keys and certificates (`scripts/make_local_cert.py` writes them into `data/tls/`). |
| `.venv/`, `__pycache__/`, `.cache/`, `storage/`, `results/`, caches, editor folders | Generated or machine-specific. |

## On a fresh clone

`install.bat` creates the virtual environment, a new `.env` with fresh secrets, the Docker services and the CSS
(it downloads the Tailwind compiler). Machine-specific paths are not part of the code: set them in `.env` (the
commented examples in `.env.example` show the reference PC's layout, e.g. `EMBED_MODEL_PATH`, `FLUX_*`,
`ACESTEP_*`, `VOICE_*`); a missing optional runtime only switches its own feature off. At the first start the
training data in `training/` is loaded into the new database.

Line endings: `.gitattributes` stores text files with LF in the repository (`.bat` / `.cmd` / `.ps1` with CRLF);
`training/` stays LF in every checkout so a re-export never rewrites unchanged files.
