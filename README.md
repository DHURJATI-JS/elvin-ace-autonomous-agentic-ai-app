# Elvin Ace

**A local-first agentic AI workspace that plans and completes multi-step work across all your devices.**
Gemma on your own LLM gateway thinks, Qwen3-Coder codes, FLUX.2 paints, ACE-Step 1.5 composes, Chatterbox + Whisper
turbo speak in cloned voices, Qwen3-Embedding remembers — and everything syncs live between every signed-in device.

> [!CAUTION]
> **No warranty, no liability, no responsibility.** Elvin Ace is provided "as is". AI output can be wrong; nothing it
> produces is medical, mental-health, legal or financial advice. Risky actions (sending, deleting, posting, blocking,
> power actions, GitHub pushes, new skills) always wait for your explicit approval — and you are responsible for what
> you approve. Only automate accounts and devices you own; only clone voices you have permission to use. Full text in
> the app at `/legal` (accepted on first sign-in).

This README is also the app's **user guide**: the in-app Docs page (`/help`) shows it, searches it by meaning, and the
assistant quotes its "How do I…" sections (with links such as `/help/readme#how-do-i-pair-a-computer`) when you ask
how to use something.

## Contents

* [What it is](#what-it-is) · [What it does](#what-it-does) (feature tour) · [Pages at a glance](#pages-at-a-glance)
* [Architecture](#architecture): queue and workers, model routing, code models and the GPU hand-over, embeddings and
  the reranker, GPU memory placement
* [Install](#install) · [Configuration](#configuration) · [Limits](#limits) · [First run](#first-run)
* [How do I…](#how-do-i) — one self-contained section per feature
* [Security model](#security-model) · [Training data and publishing](#training-data-and-publishing) ·
  [Troubleshooting](#troubleshooting) · [FAQ](#faq) · [Demo videos](#demo-videos)

## What it is

Elvin Ace is a web app you run on your own Windows PC (FastAPI, Jinja2, Socket.IO, SQLAlchemy, PostgreSQL 17 +
pgvector, Redis, ClamAV). You open it in a browser on that PC, on your phone or on any other computer on your home
network, sign in with the single owner account, and talk to it like a chat assistant. Behind the chat a **planner**
turns a request into steps that use **skills** (Markdown files with a strict JSON manifest) and **tools** (about 110:
files, office documents, mail, devices, the built-in browser, media generation, code, insights…). Every step is shown
live; every step that sends, deletes, posts or acts on a device first asks for your **approval**.

The language models run locally: Gemma on your own LLM gateway is the primary model, Gemma in Docker Model Runner is
the fallback, Qwen3-Coder 30B writes code. Optional local runtimes add images (FLUX.2), music (ACE-Step 1.5), voice
cloning and speech recognition (Chatterbox + Whisper), text-to-speech (Kokoro) and semantic memory (Qwen3-Embedding +
Qwen3-Reranker). A missing runtime only disables its own feature; the System page says why.

## What it does

A feature tour by area; the [How do I…](#how-do-i) sections explain each one step by step.

| Area | Highlights |
|---|---|
| **Agentic chat** | Plans multi-step work with skills and ~110 tools (the skills' own trigger patterns + a fast model fallback); effort selector (Low → Max, capped on CPU fallbacks); live step timeline that survives reloads and other devices; inline approval cards that update on every device; "no fake done" correction; a **suggested reply** in the empty chat box (Tab accepts it); learns from corrections ("that's wrong…" becomes a lesson, "from now on…" a standing instruction); **Regenerate** and **Edit & resend**; pictures (camera, annotated + pixelated screenshots, uploads — virus-scanned, re-encoded, stored encrypted); whole folders as one attachment; **videos and long audio** read as a timeline (limits in minutes from formulas in `.env`); **link previews and video players** (YouTube, Vimeo, Dailymotion) under a reply; export as Markdown / text / JSON; projects, pin / archive / move; delegation to **other AI models** you register. |
| **Live talk** | Voice conversation with voice-activity detection, push-to-talk or open mic, barge-in, sentence-by-sentence speech while the reply streams, a 5-second Accept / Decline window for proposed actions, Whisper with browser fallback, Kokoro with browser-voice fallback, and an immersive 3D / WebXR view. |
| **Models & GPU** | Gateway Gemma **primary**, Docker Model Runner Gemma **fallback**, Qwen3-Coder 30B for code with a **GPU hand-over**, FLUX.2 klein 9B, ACE-Step 1.5, Chatterbox turbo + Whisper large-v3-turbo, Kokoro TTS, Qwen3-Embedding + Qwen3-Reranker placed on the GPU only while measured free VRAM allows it. |
| **Memory** | Semantic memory (pgvector, BM25 + RRF fusion, reranker) of chats, summaries, files, notes and news; a profile page (likes, dislikes, health, goals, people…); emotional states as short-lived memories; every AI error stored as a lesson; long chats folded into summaries. |
| **Skills** | Markdown skills with a JSON schema, SHA-256 checksums and integrity checks; each file says itself which requests it handles, which tools it offers and what it cannot do; permanent built-ins pinned in a lock file; new skills only through the app (ClamAV + integrity + dry-run tests + approval) or drafted by the AI from repeated tasks; load / unload at runtime; a README for every skill; export as a standalone package. |
| **Devices** | Up to 10 paired device agents (Windows / macOS / Linux): open web pages and YouTube, launch apps, OCR-guided click and type, screenshots, notifications, power actions and Claude Code instructions (approval + local policy); **This PC** can run its own agent after a password approval; taught **recipes** for multi-step app tasks; buttons found by name with UI Automation, then OCR, and steps you show once (**teach mode**) remembered; **scheduled actions** ("run ipconfig on my PC in 5 minutes") approved before they are saved, results posted to the chat. |
| **Knowledge** | Learns scam, manipulation and site-flow techniques from trusted feeds and from you, with provenance and trust, shared by every skill; the scam check scores messages against them. |
| **Browser** | A real Chromium inside the app (live view, the AI or you driving), SSRF-safe, OCR + DOM boxes + Gemma vision for click targets, reader mode, summarize / translate, bookmarks, history, scanned downloads, ad blocking; an MV3 extension for your other browsers. |
| **Files** | Workspace with category and project folders, a full-screen **image viewer and editor** for every picture (save as a new version or a copy, download), versions with timestamps and diffs, all-or-nothing saves, semantic search, ClamAV on every file, an integrity gate that blocks the app until moved files are rearranged, preview-confirmed AI file access, recycle bin with password + CONFIRM purge; right-click / long-press menus with a folder-aware "New ▸". |
| **Office** | Documents, spreadsheets (formula engine with cross-sheet references and VLOOKUP / HLOOKUP / INDEX / MATCH, charts, shapes, pictures) and slide decks: themes, FLUX pictures and backgrounds, undo / redo, presenter mode, DOCX / XLSX / PPTX import and export, AI create / edit with validated all-or-nothing batches. |
| **Life** | Notes, to-dos, natural-language reminders, contacts, mail (sending only after approval, IMAP triage), a wellbeing-aware social / e-mail guard, media library, the built-in Elvin Ace voice and your own characters with cloned voices, mood companion. |
| **Insights** | News, scams and market updated daily or on demand, Monte Carlo simulations, savings projections, charts with stored AI Q&A, spreadsheet analysis, trip planner, cost estimates from drawings, receipts → spreadsheet, product price tracking. |
| **Code** | The Elvin coding agent: plan → library gate → write (Qwen) → diff approval → journaled apply → hash-chained versions → network-less Docker sandbox → fix; editor with inline completions, bug hunt, dependency vulnerability scan, Locust load tests, GitHub push / clone. |
| **System** | Live System page (latency per model, queue, GPU owner, services), in-app terminal with the nyxsh shell, Dynamic-Island activity pill with a full view of every task's live steps, notifications on every device, "finished while you were away" summary, command palette and shortcuts, a zero-knowledge password vault, light / dark / system theme, an OpenAI-compatible `/v1` API, an external API for other apps with their own limited chats, stress-test results, this Docs page, global reset. |

## Pages at a glance

The sidebar groups the pages; the command palette (Ctrl+K) and `g` + a letter (the `?` sheet lists them) also open them.

| Group | Page (link) | What it is for |
|---|---|---|
| Work | Chat (`/chat`), Live talk (`/live`), Projects (`/projects`), Files (`/files`), Browser (`/browser`) | talking to Elvin, voice, chat projects, your workspace, the built-in browser |
| Create | Code (`/code`), Media (`/media`), Characters (`/characters`), Office (`/office`) | the coding agent, images / music / library, voice characters, documents |
| Life | Notes (`/notes`), Memory (`/memory`), To-dos (`/todos`), Planner (`/planner`), Reminders (`/reminders`), Contacts (`/contacts`), Mail (`/mail`), Knowledge (`/knowledge`) | your personal data and what Elvin has learned |
| Insights | News (`/insights/news`), Scams (`/insights/scams`), Market (`/insights/market`), Charts (`/charts`), Products (`/products`), Cost estimator (`/estimator`) | daily updates, analysis and tracking |
| Control | Devices (`/devices`), Scheduled (`/scheduled`) | paired computers, This PC, browser sessions; actions scheduled for later |
| System | System (`/system`), Results (`/results`), Passwords (`/vault`), Skills (`/skills`), Docs (`/help`), Settings (`/settings`; AI models: `/settings/models`) | health, tests, vault, skills, these docs, preferences and the other AI models Elvin may command |

Public pages (no sign-in): the sign-in page with a showcase, `/legal` and the `/stress` summary. The media page is
`/library` instead of `/media` when a public static folder already uses `/media` (`EXTRA_STATIC_DIRS`). `/docs` is
FastAPI's API reference for the signed-in owner (`DOCS_ENABLED`); it is not this guide.

## Architecture

```mermaid
flowchart LR
  subgraph Devices["Your devices"]
    B["Browser UI · Tailwind dark/light<br/>strict CSP nonce · CSRF"]
    A["Device agents"]
    X["Browser extension"]
  end
  subgraph App["Elvin Ace · FastAPI :8777"]
    SIO["Socket.IO live sync"]
    Q["Failsafe queue<br/>PostgreSQL + Redis Streams · 4 workers"]
    P["Planner · skills · tools"]
    MM["Model manager · GPU hand-over"]
  end
  B <--> SIO
  A <--> SIO
  X <--> SIO
  B --> Q --> P --> R{"LLM router"}
  R -- primary --> G["Gemma · LAN gateway"]
  R -- fallback --> D["Gemma · Docker Model Runner"]
  R -- code --> QW["Qwen3-Coder 30B"]
  MM --> F["FLUX.2 9B"] & M["ACE-Step 1.5"] & V["Chatterbox + Whisper"] & E["Qwen3-Embedding + reranker"]
  App --- PG[("PostgreSQL 17 + pgvector<br/>AES-256-GCM columns")] & RD[("Redis")] & AV["ClamAV"] & K["Kokoro TTS"]
```

### Request flow

1. You send a message (or speak, or a device / the extension sends an event). The browser talks to the server over
   HTTP or HTTPS (every unsafe request is CSRF-checked) and receives live updates over Socket.IO.
2. The message becomes a **job** in the queue. A worker runs the **planner**: it detects intents, picks a skill or
   plain tools for the request, and writes a plan whose steps are shown in the chat's step timeline.
3. Each step calls a tool. Tools that send, delete, post or act on a device create an **approval** first and wait
   for your decision (every signed-in device shows the same card).
4. The answer is composed by the routed model and streamed back; results, files and links are attached to the reply.
   Everything that happened is stored (encrypted where it is personal) and synced to every device.

### Queue and workers

* **Durable:** every job is a row in PostgreSQL before it is dispatched; Redis Streams only carry its id. If Redis is
  down, the queue keeps working in-process (degraded mode).
* **Workers:** up to 4 run in parallel (`QUEUE_WORKERS`). Two lanes: **interactive** (chat, your actions) goes first;
  **background** (indexing, feeds, mail polling) is limited to `QUEUE_BACKGROUND_MAX` workers so it never starves you.
* **Crash recovery:** workers heartbeat every 10 seconds; a sweeper re-queues jobs whose worker died, and every
  queued job is dispatched again at startup. Chat turns are never retried automatically (they run tools, a retry
  would repeat their actions); other jobs retry with back-off.
* **Back-pressure:** while `QUEUE_SEND_LIMIT` interactive jobs are in flight, new ones are refused (HTTP 429) and every
  device disables its AI send buttons; each user may start at most `LIMIT_JOBS_PER_MINUTE` jobs a minute.
* **Resource governor:** before an AI job starts, the governor may hold it while the GPU or the PC is overloaded
  (the step reads "Waiting for resources: …"); see [Troubleshooting](#replies-are-slow-or-wait-for-resources). Simple
  requests that need no model ("open YouTube", "add a to-do: buy milk") and actions you have just approved never wait.
* **Timeouts:** `QUEUE_JOB_TIMEOUT_S`; a stopped or failed job always leaves the chat with a clear reason.

### Model routing

The LLM router picks the first healthy provider of a chain; failover happens before the first token.

| Request | Chain (first healthy wins) |
|---|---|
| General chat, planning | gateway Gemma → Docker Model Runner Gemma → Claude (only when `ANTHROPIC_API_KEY` is set) |
| Code questions in a chat | Docker Qwen3-Coder (when it fits into the free memory and is not busy) → gateway Gemma → Docker Gemma → Claude |
| The coding agent | Elvin's own Qwen3-Coder 30B (managed; on the GPU after a hand-over, else on the processor) → Docker Qwen → gateway → Docker Gemma → Claude; Low effort uses the chain of code questions |
| Pictures (vision) | gateway Gemma 3 vision → Claude |

* Each provider has a **circuit breaker** (2 failures open it, with an exponential cool-down), its own concurrency
  slots and latency / usage records that the System page charts.
* The **effort** you pick (Low / Medium / High / Max) sets the token budget; CPU-only models are capped at Medium and
  the reply says so.
* A reply shows a model badge: "Gemma · gateway" normally, **"Gemma · Docker fallback"** in amber when the gateway
  could not answer (see [Troubleshooting](#the-reply-says-gemma--docker-fallback)).
* Settings (names only): `GATEWAY_BASE_URL`, `GATEWAY_API_KEY`, `GATEWAY_MODEL`, `GATEWAY_CONTEXT_TOKENS`,
  `GATEWAY_SLOTS`, `GATEWAY_VISION`, `DMR_BASE_URL`, `DMR_GEMMA_MODEL`, `DMR_QWEN_MODEL`, `DMR_CONTEXT_TOKENS`,
  `DMR_IDLE_UNLOAD_S`, `DMR_QWEN_FREE_GB`, `DMR_GEMMA_FREE_GB`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`. The System page can pin the Gemma source to
  "Auto (gateway first)" or "Docker only".

### Code models and the GPU hand-over

Some runtimes need the **whole GPU**: FLUX.2 (images), ACE-Step (music) and the GPU build of Qwen3-Coder 30B (heavy
coding). Before one starts, the model manager asks your LLM gateway to hand its GPU over (`GATEWAY_CONTROL_URL` +
`GATEWAY_CONTROL_KEY`; the lease is renewed every 30 seconds). Only one exclusive runtime runs at a time; a request
for another waits for the current one. When no exclusive runtime has been used for its idle time (`FLUX_IDLE_S`,
`ACESTEP_IDLE_S`, `QWEN_GPU_IDLE_S`, plus `GPU_HOLD_S`), it is stopped and the gateway gets the GPU back, so Gemma
answers at full speed again. Replies wait for the GPU instead of loading a second copy of a model next to Gemma. A model
that is in the middle of an answer, a picture or a song is never stopped for a chat message: the message waits for it.
Docker Model Runner models are unloaded after `DMR_IDLE_UNLOAD_S` without use. One that is not loaded yet is used only
when enough memory is free for it (`DMR_QWEN_FREE_GB` 28, `DMR_GEMMA_FREE_GB` 6; 0 = never check): a model that does not
fit slows the whole PC down, so the next model of the chain answers instead.

After each hand-over the app checks that the gateway's own model server has really stopped. If it still runs, two large
models would share the card and both would crawl. Qwen3-Coder then runs on the processor instead (the steps say so), and
the gateway gets its GPU back at once, so chats go on at full speed. This needs about 19 GB of free memory; with less,
the next model of the chain answers. The System page shows the notice "GPU hand-over incomplete"; restart the gateway's
model server to get the full speed back.

### Embeddings, reranker and search

* **Embeddings:** a managed `llama-server` runs Qwen3-Embedding (`EMBEDDINGS_BACKEND`, `EMBED_MANAGED`,
  `EMBED_SERVER_EXE`, `EMBED_MODEL_PATH`, `EMBEDDING_DIM`, `LLM_BASE_URL`). Vectors live in pgvector (HNSW index).
  Without an embedding server the app still works; search falls back to keywords and missing vectors are filled
  later by a backfill loop.
* **Reranker:** optional Qwen3-Reranker (`RERANK_MODEL_PATH`, `RERANK_PORT`) re-orders the best candidates.
* **Hybrid search** everywhere (memory, files, knowledge, these docs): vector candidates + BM25 keywords fused with
  reciprocal-rank fusion, then the reranker. Queries are task-instructed (a memory search and a file search embed
  the same words differently).
* Changing the embedding model or dimension: set `EMBEDDING_DIM`, then run `scripts/reembed.py --rebuild`.

### GPU memory placement

The embedding and reranker helpers may use the GPU (`EMBED_GPU`, `RERANK_GPU` *allow* it) but only while the
**measured** free VRAM — read from the Windows GPU counters, the numbers Task Manager shows — leaves `GPU_HEADROOM_MB`
spare (`GPU_VRAM_MB`, `GPU_GATEWAY_RESERVE_MB`). Every 30 seconds a watcher moves a helper back to the CPU when the
card is over-full, because then Windows pushes the gateway's Gemma into system RAM and replies get about ten times
slower. After a hand-over the helpers stay on the CPU until Gemma has all its memory on the card again. Only one Elvin
process per PC runs these helper servers (`data/run/models.lock`).

### Data and storage

* PostgreSQL holds everything; personal columns (messages, titles, memories, notes, mail, contacts, approvals, job
  payloads and logs, device commands, notifications, browser history, settings…) are encrypted with AES-256-GCM
  (`DATA_ENCRYPTION_KEY` — never change it once data exists).
* Files live in the workspace under `DATA_DIR`; uploads are scanned by ClamAV and kept in a private folder.
* Redis holds the cache, rate-limit counters and the queue's dispatch stream.

## Install

### Requirements

* Windows 10 / 11 with Docker Desktop (PostgreSQL + pgvector, Redis, ClamAV and Kokoro run as containers).
* Python 3.11 or newer.
* An OpenAI-compatible LLM gateway serving Gemma (primary) and/or Docker Model Runner with Gemma (fallback) and
  Qwen3-Coder. A GPU is strongly recommended for the optional runtimes.

### Quick start (Windows)

```powershell
install.bat            # once: venv, packages, Chromium, .env with fresh secrets, Docker services, CSS
Start-ElvinAce.bat     # Docker services + the app, opens http://127.0.0.1:8777
Stop-ElvinAce.bat      # stops the app (add -Docker to stop the containers too; data is kept)
```

`install.bat` is safe to run again. `run.bat` runs the server in the current window instead; `scripts/elvin.ps1`
offers `install`, `start`, `stop`, `status` and `restart`.

### Other devices on your network

Phones and other PCs open `http://<this-PC-LAN-IP>:8777`. Allow inbound TCP 8777 on *Private* networks in Windows
Firewall. Up to 10 browsers can be signed in at once.

### HTTPS on your network (recommended)

`python scripts\make_local_cert.py` creates a private CA and a certificate in `data/tls/`. Trust `ca.crt` once on each
device, set `SSL_CERTFILE` and `SSL_KEYFILE` in `.env`, restart, then use `https://<this-PC-LAN-IP>:8777`. Cookies
become `Secure`, and the camera, screenshot and vault features work on phones (browsers allow them only over HTTPS
or on localhost). `--renew` renews the certificate.

### Optional model runtimes

Each runtime is optional and only disables its own feature when missing: FLUX.2 (`FLUX_*`), ACE-Step
(`scripts/setup_acestep.ps1`, `ACESTEP_*`), voice (`VOICE_*`), GPU Qwen (`QWEN_GPU_*`), embeddings and reranker
(`EMBED_*`, `RERANK_*`). Install notes and measurements: `docs/models/RUNTIMES.md` and `docs/models/ACESTEP.md`.

## Configuration

### How .env is read

`.env` (written by the installer with fresh secrets) is loaded into the environment at startup — real environment
variables win — and validated into the settings object (`app/core/config.py`). Empty values mean "use the default";
lists are comma-separated. `.env.example` documents every setting. Change one setting from the command line with
`python manage.py env-set KEY [VALUE]`; most settings take effect after a restart.

### Main settings by area (names only)

| Area | Settings |
|---|---|
| Account | `ADMIN_USERNAME`, `ADMIN_PASSWORD` (one account, no sign-up), `SECRET_KEY`, `DATA_ENCRYPTION_KEY` |
| Server | `HOST`, `PORT`, `WORKERS`, `ALLOWED_HOSTS`, `SSL_CERTFILE`, `SSL_KEYFILE`, `DOCS_ENABLED` |
| Database / Redis | `DATABASE_URL`, `DB_AUTO_CREATE`, `REDIS_ENABLED`, `REDIS_URL` |
| Security | `SESSION_*`, `CSRF_*`, `CSP_*`, `HSTS_*`, `RATE_LIMIT_*` |
| Uploads / ClamAV | `MAX_REQUEST_SIZE_MB`, `MAX_UPLOAD_SIZE_MB`, `ALLOWED_UPLOAD_EXTENSIONS`, `CLAMAV_*` |
| Models | `GATEWAY_*`, `DMR_*`, `ANTHROPIC_*`, `OPENAI_*` (optional cloud reviewer for Bug Hunt) |
| Embeddings / GPU | `EMBEDDINGS_BACKEND`, `EMBED_*`, `RERANK_*`, `EMBEDDING_DIM`, `GPU_VRAM_MB`, `GPU_HEADROOM_MB`, `GPU_GATEWAY_RESERVE_MB` |
| Runtimes | `FLUX_*`, `ACESTEP_*`, `VOICE_*`, `QWEN_GPU_*`, `GPU_HOLD_S`, `KOKORO_*` |
| Queue | `QUEUE_WORKERS`, `QUEUE_SEND_LIMIT`, `QUEUE_BACKGROUND_MAX`, `QUEUE_JOB_TIMEOUT_S` |
| Browser / OCR | `BROWSER_ENABLED`, `BROWSER_ALLOW_PRIVATE`, `TESSERACT_CMD`, `BROWSER_STREAM_FPS`, `BROWSER_EXTRA_BLOCK_HOSTS` |
| Mail | `SMTP_*`, `IMAP_*`, `MAIL_FROM`, `MAIL_POLL_S`, `SOCIAL_POLL_S`, `LIMIT_BLOCK_CARDS_PER_DAY` |
| Insights | `DAILY_UPDATE_HOUR`, `NEWS_FEEDS`, `SCAM_FEEDS`, `MARKET_FEEDS`, `MARKET_WATCHLIST`, `INSIGHTS_SCHEDULER` |
| Devices | `MAX_DEVICES`, `DEVICES_LAN_ONLY`, `DEVICES_LAN_NETS`, `DEVICES_SERVER_URL` |
| Productivity | `TIMEZONE`, `DATE_ORDER`, `AWAY_SUMMARY_AFTER_MIN` |
| Code | `CODE_SANDBOX_*`, `CODE_ABSENCE_STOP_S` (0 = a coding task goes on while no browser is open), `CODE_CHANGE_WAIT_S`, `LOADTEST_ALLOW_PUBLIC`, `CODE_CLONE_ANY_HOST`, `GITHUB_TOKEN` |
| API | `OPENAI_API_RATE` (per key, for the `/v1` API); `LIMIT_API_*` for the external API ([docs/API.md](docs/API.md)) |
| Training data | `TRAINING_IMPORT`, `TRAINING_DIR` |

## Limits

**Every limit is editable in `.env` as `LIMIT_<NAME>`.** `app/core/limits.py` defines every limit with its built-in
default and loads the overrides through one shared settings instance; a value that is not a whole number ≥ 0 is
ignored with a warning in the log. `.env.example` lists every limit (commented out). The server enforces them (a
capped insert answers "Limit reached: … (max N)") and the Settings page shows "Limits enforced by the app".

```ini
# .env - examples
LIMIT_CHATS_TOTAL=800
LIMIT_SCHEDULED_TASKS_TOTAL=50
```

| Limit (`.env` name) | What it caps | Default |
|---|---|---|
| `LIMIT_PROJECTS_TOTAL`, `LIMIT_CHATS_TOTAL`, `LIMIT_CHATS_PER_PROJECT` | projects and chats | 50, 500, 100 |
| `LIMIT_MESSAGES_PER_CHAT`, `LIMIT_MESSAGE_CHARS` | messages per chat, characters per message | 2000, 8000 |
| `LIMIT_ATTACHMENTS_PER_MESSAGE`, `LIMIT_FOLDER_UPLOAD_FILES` | attachments, files in one folder upload | 20, 2000 |
| `LIMIT_CHAT_PICTURES_PER_MESSAGE`, `LIMIT_CHAT_PICTURE_MB`, `LIMIT_CHAT_PICTURE_MAX_PX` | pictures in a message | 6, 8, 2560 |
| `LIMIT_ATTACHED_FOLDERS_PER_MESSAGE`, `LIMIT_ATTACHED_FOLDER_FILES`, `LIMIT_ATTACHED_FOLDER_MB` | attached folders | 5, 1000, 500 |
| `LIMIT_FILE_MB`, `LIMIT_VERSIONS_PER_FILE`, `LIMIT_WORKSPACE_FILES`, `LIMIT_RECYCLE_DAYS` | files, versions, recycle bin | 100, 50, 20000, 30 |
| `LIMIT_NOTES_TOTAL`, `LIMIT_TODOS_TOTAL`, `LIMIT_REMINDERS_TOTAL`, `LIMIT_CONTACTS_TOTAL` | personal items | 5000, 5000, 1000, 5000 |
| `LIMIT_EMAILS_PER_HOUR`, `LIMIT_SOCIAL_POSTS_PER_DAY`, `LIMIT_BLOCKS_PER_DAY` | outgoing actions | 20, 10, 50 |
| `LIMIT_MESSAGES_PER_MINUTE`, `LIMIT_MESSAGES_PER_HOUR`, `LIMIT_JOBS_PER_MINUTE` | chat and job rates | 12, 240, 30 |
| `LIMIT_PLAN_STEPS_LOW` … `LIMIT_PLAN_STEPS_MAX` | plan steps per effort | 3, 6, 10, 16 |
| `LIMIT_LINK_PREVIEWS_PER_MESSAGE`, `LIMIT_LINK_PREVIEW_IMAGE_MB`, `LIMIT_LINK_PREVIEW_VIDEO_MB`, `LIMIT_LINK_PREVIEWS_CACHED` | previews of links under one reply (0 = none), largest picture and direct video, previews kept | 3, 5 MB, 500 MB, 500 |
| `LIMIT_CLARIFY_QUESTIONS_PER_REQUEST`, `LIMIT_CLARIFY_CONFIDENCE_PCT` | questions per request, plan confidence below which the AI asks first | 1, 50 |
| `LIMIT_CUSTOM_SKILLS`, `LIMIT_SKILL_FILE_KB`, `LIMIT_SKILL_README_KB`, `LIMIT_SKILL_INSTRUCTIONS_CHARS`, `LIMIT_MEMORIES_TOTAL` | skills and memory | 100, 64, 16, 4000, 20000 |
| `LIMIT_DATA_TABLES_TOTAL`, `LIMIT_DATA_TABLE_ROWS`, `LIMIT_DATA_TABLE_COLUMNS` | your data tables, rows and columns of one table | 100, 5000, 40 |
| `LIMIT_DEVICES_TOTAL`, `LIMIT_SESSIONS_TOTAL`, `LIMIT_DEVICE_COMMANDS_PER_MINUTE` | devices and sign-ins | 10, 10, 20 |
| `LIMIT_BROWSER_TABS`, `LIMIT_DOWNLOADS_MB` | the built-in browser | 6, 200 |
| `LIMIT_PAGE_CONTEXT_CHARS`, `LIMIT_ELEMENT_RULES_TOTAL`, `LIMIT_ELEMENT_RULES_PER_SITE` | page text kept with a question about it, hidden elements (total, per site) | 12000, 1000, 100 |
| `LIMIT_WEB_COMPARE_PAGES`, `LIMIT_SITE_HINTS_TOTAL`, `LIMIT_BROWSER_PASTE_CHARS` | websites read for one comparison, remembered ways through websites, characters of one paste | 4, 300, 100000 |
| `LIMIT_IMAGES_PER_REQUEST`, `LIMIT_MUSIC_SECONDS_MAX` | media generation | 4, 240 |
| `LIMIT_PHOTO_EDIT_MB`, `LIMIT_PHOTO_EDIT_MAX_SIDE_PX`, `LIMIT_PHOTO_EDIT_MAX_MEGAPIXELS` | pictures saved from the image editor | 20, 12000, 50 |
| `LIMIT_TRACKED_PRODUCTS`, `LIMIT_WATCHLIST_SYMBOLS`, `LIMIT_MONTE_CARLO_PATHS`, `LIMIT_MONTE_CARLO_DAYS` | insights | 100, 50, 5000, 1260 |
| `LIMIT_SCHEDULED_TASKS_TOTAL`, `LIMIT_SCHEDULED_TASK_STEPS` | scheduled actions, steps in one action | 50, 5 |

`LIMIT_GOVERNOR_*` values tune the resource governor (when new AI jobs wait for the GPU / PC; `LIMIT_GOVERNOR_ENABLED=0`
never holds a job). Video and audio lengths are not fixed numbers but per-device formulas (`MEDIA_VIDEO_MAX_MINUTES`,
`MEDIA_AUDIO_MAX_MINUTES`; see [Can Elvin understand videos and audio?](#can-elvin-understand-videos-and-audio)).
`app/core/limits.py` has the full list.

## First run

1. Run `install.bat`, then `Start-ElvinAce.bat`; the browser opens the sign-in page.
2. Sign in with `ADMIN_USERNAME` and `ADMIN_PASSWORD` from `.env`.
3. Read and accept the legal notice (`/legal`, "I understand and accept"); nothing can be changed before that.
4. If the workspace changed while the app was off, the **integrity gate** (`/integrity`) asks you to rearrange or
   accept the changes first.
5. Open **System** (`/system`) to see which models and runtimes are up, then say hello in **Chat** (`/chat`).
6. Optional: pair your other computers on **Devices** (`/devices`), set up HTTPS, mail (`SMTP_*`, `IMAP_*`) and the
   optional runtimes.

## How do I…

Each section below stands on its own. Ask Elvin "how do I …" in the chat and it answers from these sections with a
link to the one it used.

### How do I chat with Elvin?

Open **Chat** (`/chat`) and click **New chat** (or Ctrl+K → "New chat"). Type and press Enter (**Send**); Shift+Enter
adds a line. Pick the **effort** next to the box — Low, Medium (default), High or Max: more effort = more plan steps
and a bigger answer budget (CPU fallback models are capped at Medium). While a reply runs, its steps appear in the
step timeline and **Stop** cancels it. When an answer ends with an offer, the empty box shows a **suggested reply**:
press Tab or → to take it (touch screens show a "Use this reply (Tab)" chip). Chats sync live to every signed-in
device. Limits: `LIMIT_MESSAGE_CHARS`, `LIMIT_MESSAGES_PER_MINUTE`, `LIMIT_MESSAGES_PER_HOUR`.

### How do I attach files, pictures, a folder or a screenshot?

In **Chat** (`/chat`) use the buttons under the box: **Attach files or pictures**, **Attach a folder** (kept as one
folder, e.g. "upload this folder as a GitHub repo"), **Take a photo with the camera**, **Screenshot** (mark it up or
pixelate private parts before sending) and **Speak** (Whisper). You can also drag and drop files. Every file and
picture is virus-scanned by ClamAV; pictures are re-encoded and stored encrypted. Camera and screenshot need HTTPS
on phones (see [HTTPS on your network](#https-on-your-network-recommended)). Limits: `LIMIT_ATTACHMENTS_PER_MESSAGE`,
`LIMIT_CHAT_PICTURES_PER_MESSAGE`, `LIMIT_CHAT_PICTURE_MB`, `LIMIT_ATTACHED_FOLDER_FILES`, `LIMIT_ATTACHED_FOLDER_MB`.

### How do I regenerate, edit, copy or export a reply?

In **Chat** (`/chat`) hover a reply: **Copy**, **Speak** and **Regenerate** (write this reply again; when newer
messages follow, they are removed only after you confirm). A failed reply shows **Retry**. Your last message has
**Edit & resend**. To export a whole chat, open the chat's **⋯** menu → **Export…** and pick Markdown, Plain text or
JSON (also in the command palette: "Export this chat…", and the terminal command `export`). The same **⋯** menu has
**Rename**, **Pin** / **Unpin**, **Archive**, **Move to project** and **Delete**.

### How do I go on with my last request, or change it?

Just say it the short way in the same chat (`/chat`). Elvin reads a short message together with the ones before it:

- "make it 5 pm instead", "push it back by an hour", "cancel that" after a reminder: the reminder is changed or stopped,
  no second one is added;
- "and bread too" after a to-do, "the second one is done" or "move the last one to friday" after a list;
- "add water 450 and tell me the total", "show it as a pie chart" after a table;
- "what about Rome?", "and by train?", "same for the 2nd of January" after a search;
- "save that as a note", "turn it into a Word document", "send it to Priya" for the last answer;
- "make it shorter", "more formal", "send it to anna@example.com" for an e-mail Elvin has just written;
- "yes" after an offer, or a one-word answer such as "Graz" when Elvin asked which city.

The steps above the reply show how it was understood: *I read this as "Change reminder 12 …"*. Your message itself stays
as you typed it. Sending, deleting and the like still ask for your approval, and so does saving an answer to the memory.

### How do I preview links and play videos in the chat?

Ask for them in **Chat** (`/chat`): "show me a video about volcanoes", "send me a page that explains DNS". Or give a link
of your own: "show me this video https://…", "preview https://… in the chat" puts its player or card into the chat at once,
without an AI model and without opening anything on the PC ("open it on my PC" does that). Under the
finished reply each link becomes a card (title, site, description, picture; up to 3, not the pages its **Sources** row
lists) and each video a player: YouTube with Shorts, Vimeo, Dailymotion (a card where it refuses its player) and direct
`.mp4` / `.webm` links. Press the poster to play (a start time is kept), **✕** closes the player; nothing is loaded from
a video site before that. Elvin's server reads a page once, without cookies or anything about you. Files, addresses on
your network and sites that refuse automated access stay plain links. A link the AI wrote itself waits for **Show
preview** when it carries parameters or the chat holds text from mail, files or web pages: an address can carry data
out. Switch: **Settings** (`/settings`) → **Links & videos**; limit: `LIMIT_LINK_PREVIEWS_PER_MESSAGE`.

### How do I organise chats into projects?

Open **Projects** (`/projects`) and click **New project**. A project's menu offers **Open chats**, **New chat in this
project**, **Show files**, **Open in Code**, **Rename…**, **Copy link** and **Delete…**. Deleting asks whether to
**Keep files** or **Delete files too** — the second needs your password. Move an existing chat with its **⋯** menu →
**Move to project**; the chat list filters by project and can show archived chats. Limits: `LIMIT_PROJECTS_TOTAL`,
`LIMIT_CHATS_PER_PROJECT`, `LIMIT_PINNED_CHATS`.

### How do I approve or decline a risky action?

Anything that sends, submits, posts, uploads, deletes or acts on a device or the browser stops at an **approval
card** in the chat (`/chat`, **Review & approve**) and a dialog on every signed-in device, showing the exact
arguments. Click **Approve** or **Decline**, or **Later** (Esc): then nothing happens, the dialog does not come back by
itself in this browser, and the request waits under the bell (**Waiting for your decision**) and in its chat.

Some actions also ask for **your password** (power actions, This PC control, deleting project files, purging the recycle
bin, deleting a skill, resetting the vault, the global reset) or for typing **CONFIRM** (recycle-bin purge, deleting
project files, global reset); you get 3 tries. When another device decides first, the dialog closes everywhere.
Unanswered approvals expire, and the step is reported as not done.

### How do I answer a question Elvin asks me?

When a wrong guess would matter and no tool can settle it, Elvin stops and asks one short question on a card in the
chat (`/chat`): two devices or contacts fit what you said, a message has no text, a reminder has no time. The card
says why it asks. Pick an answer, or **Other** and write your own, then **Send answer**. Typing it in the chat box
works too ("the office one"), and "never mind" drops the task. The task then goes on from where it stopped, with the
steps it already did. Say it for good ("always use my office PC for that") and you are not asked again; change or
delete that on the Memory page (`/memory`). `LIMIT_CLARIFY_QUESTIONS_PER_REQUEST=0` turns questions off and
`LIMIT_CLARIFY_CONFIDENCE_PCT` sets how sure the AI must be of its own plan.

### How do I talk to Elvin by voice?

Open **Live talk** (`/live`) and press Start (or `S`). Speak naturally: voice-activity detection hears when you stop.
Hold Space for push-to-talk, or choose **Open mic (hands-free)**; "Mic while Elvin speaks" (`D`) lets you talk over
it (barge-in). `M` mutes, `C` takes a camera snapshot, Esc stops speech, and "…or type to talk" types instead. When
Elvin proposes an action, a 5-second **Accept** / **Decline** window appears (voice can only decline). **Immersive**
(`/live/immersive`) adds a 3D / WebXR view ("Enter VR", "Enter passthrough (MR)"). Needs the voice runtime
(`VOICE_*`) for Whisper; the browser's speech recognition and voices are the fallback.

### How do I pair a computer?

Open **Devices** (`/devices`) → **Add device** → "Computer (device agent: Windows / macOS / Linux)", enter a **Name
shown in the app**, then **Create pairing code**. Copy the command shown (**Copy command**) and run it on that
computer: `python elvin_agent.py --server <app address> --pair <CODE> --name "<name>"` (the agent is in the
`agent/` folder; see `agent/README.md`). The code works once and for 10 minutes. Later starts need no arguments;
`--unpair` forgets the token on that computer and **Remove** on the device card revokes it in the app. Up to 10
devices (`MAX_DEVICES`, `LIMIT_DEVICES_TOTAL`); `DEVICES_LAN_ONLY` keeps pairing on your home network.

### How do I let Elvin control this PC?

The PC that runs Elvin Ace needs no install: **Devices** (`/devices`) → **This PC** → **Pair this PC** and enter your
account password, or ask in the chat ("open ipconfig on this device") and approve the password card. Elvin never
pairs it without that approval. Afterwards **Start**, **Stop** and **Unpair** are on the same card; the agent starts
and stops with the server. In the chat, "this device", "my PC", "this computer" or "here" mean the device you are
chatting from; "my laptop" names your laptop. Power actions and Claude Code stay off unless the device's
`policy.json` allows them.

### How do I control a device?

Ask in the chat ("open YouTube and play lofi on my laptop", "show my IP config") or use the device's **Control**
card on **Devices** (`/devices`): **Open a web page**, **Play on YouTube**, **Launch an app**, **Click text on the
screen (OCR)**, **Type text**, **Press keys**, **Show a notification**, **Instruct Claude Code on this device**,
**Diagnose with AI**, **New screenshot**. Input is refused when the wrong window has the focus; typing with Enter or
control characters, clicks on OK / Run / Install buttons and lock keys need approval; power actions need approval
and your password. The **Command history** on the page lists what ran. Rate limit: `LIMIT_DEVICE_COMMANDS_PER_MINUTE`.

The **Calculator** works like a person would use it: "type 12*3= in Calculator" types it, "click 7 + 5 = in Calculator"
clicks the buttons, and the answer is what its display shows, never a number worked out by the AI. What Elvin cannot do,
such as playing a fast game for you, it says directly and offers what it can do instead.

### Can Elvin control a Mac, a Linux PC or a phone?

A Mac or a Linux PC, yes: the device agent (`agent/elvin_agent.py`) is one program for **Windows, macOS and Linux** -
pair it on **Devices** (`/devices`). It launches apps, focuses windows, types, clicks, takes screenshots and reads the
screen (OCR) on each of them. Finding a button by its name (UI Automation) and the sfc / DISM / chkdsk maintenance
commands are Windows only; elsewhere buttons are found by OCR. **Phones and tablets** (Android, iPhone, iPad) work as
the remote control - the app runs in their browser - but they cannot be controlled: no agent runs on them, so "open
YouTube on this phone" is answered directly.

### How do I see my devices and sessions?

Click the **devices chip** in the top bar: the "Your devices" panel lists every signed-in browser, every paired
computer and **how Elvin reads "this device"** from where you are. The full page is **Devices** (`/devices`): device
cards, **Browser sessions** (**Sign out**, **Block**), **Open pairing codes**, **Blocked** and **Command history**.
Up to `LIMIT_SESSIONS_TOTAL` browsers can be signed in at once.

### How do I block a device or a browser session?

On **Devices** (`/devices`), a paired computer's card has **Block device** (with an optional reason) and **Remove**;
a browser under **Browser sessions** has **Sign out** and **Block**. Blocking the browser you are using asks you to
type BLOCK. Blocking cuts the device's live connection at once and also covers that browser's LAN address; the
**Blocked** list has **Unblock**. Elvin can propose a block in the chat, but it only happens after your approval.

### How do I teach Elvin the steps for an app?

When Elvin operates an app on a paired device (**Devices**, `/devices`), it finds buttons and fields by their name,
placeholder or visible text, not a fixed position — Windows UI Automation first (it also sees inside Electron apps such
as VS Code), then OCR — one action at a time inside the scope you approved, never typing into the wrong window. When it
cannot find something, the reply shows a **Show me the steps** card: type one plain step per line — `click <text>`,
`press <keys>`, `type <text>` (`type the message` types the approved text), `wait [seconds]`, `focus` or `open` the
app — and save it (optionally run it now, after your approval). Steps are checked (no command runners, lock or delete
keys; nothing is guessed), saved encrypted for that app and goal and used automatically next time. **Learned
procedures** on the Devices page lists them to view, edit or delete. Tested **recipes** (`training/recipes/*.json`)
run the same way.

### How do I schedule an action for later?

Ask in the chat (`/chat`): "run ipconfig on my PC in 5 minutes", "after 5 mins run sfc /scannow on this PC", "at 3 pm
open Notepad". Elvin reads the time in your time zone and fixes "this device" to the device you mean now. Safe
read-only steps (ipconfig) are scheduled at once. A risky step (sfc /scannow, power, stopping a process…) shows
**one approval card now — before anything is saved** — with the exact steps, the device and the time (password where
needed); declined or expired means nothing is saved. At the set time it runs without asking
again, only the exact steps you approved, and the output with its step log is posted to **the chat it was started
from**, plus a notification. **Scheduled** (`/scheduled`) lists every action by status (Waiting for approval,
Scheduled, Running, Done, Failed, Cancelled, Missed) with **Run now**, **Cancel** and **Open chat**. An offline
device gets a few retries; an action missed while the app was off is reported as Missed.

Cap: `LIMIT_SCHEDULED_TASKS_TOTAL` (default 50); timing: `SCHEDULED_TICK_S`, `SCHEDULED_OFFLINE_RETRIES`,
`SCHEDULED_RETRY_DELAY_S`, `SCHEDULED_GRACE_S`, `SCHEDULED_MAX_DAYS`.

### How do I repeat a task, or schedule remote control?

On **Scheduled** (`/scheduled`) or in any chat:
**Repeating:** "run sfc /scannow on my PC every day at 4 am", "every monday at 8 run ipconfig on my
laptop", "every 2 hours …". Each run posts its result and the next time; you approve a risky one once, and it keeps
running exactly those steps until you say "cancel scheduled task N" (or use **Cancel**). Small typos are understood
("everydat", "tommorow", "sfc scannow").

**Remote-control tasks can be scheduled as well**, on this PC or any paired device: "at 5 pm open Notepad on my
laptop", "in 10 minutes tell Claude Code to run the tests". The approval at scheduling time shows the device, the app,
the exact text and whether Enter is pressed; the device must be online when the task runs.

Repeats run at most every `SCHEDULED_MIN_REPEAT_MINUTES` (default 15).

### How do I ask what my PC is doing?

Ask in the chat (`/chat`): "why is my PC busy?", "who is using my GPU?", "how many devices are connected?" or "fix my
connection". The same measured answers are on **System** (`/system`, **Ask about this PC**), in the in-app terminal
(`system why is it busy?`) and in a Windows terminal in the project folder (`elvin --system "why is it busy?"`; in
PowerShell `.\elvin --system ...`). When the database, Redis, a model helper or this PC's agent fails, Elvin tries
again up to five times, repairs only its own parts and tells you. Anything else, such as clearing the DNS cache,
waits for your approval. `SELF_HEAL_ENABLED=false` turns this off.

### How do I use the built-in browser?

Open **Browser** (`/browser`): a real Chromium on the server, streamed live into the page. Type in the address bar
(Ctrl+L); **New tab** (Alt+T), **New private tab** (Alt+N), Back / Forward (Alt+←/→), **Reload** (Alt+R),
**Bookmark** (Alt+B), **Reader mode** (Alt+M), AI vision overlay (Alt+V), annotated screenshot (Alt+S) and the **Side
panel** (Alt+P: AI, Reader, Elements, Hidden, Focus, Bookmarks, History, Downloads). **Summarize** (Alt+A) sums up any
page. The star is filled while the page is bookmarked; click it again to remove the bookmark. The bar at the bottom shows
the link under the pointer and the ad-blocking switch. Downloads are scanned by ClamAV. Limits: `LIMIT_BROWSER_TABS`,
`LIMIT_DOWNLOADS_MB`.

### How do I take a browser tab over from the AI?

In **Browser** (`/browser`), **Take over** stops the AI and gives you the tab; **Let AI continue** hands it back. Clicks
the AI proposes on forms need your approval. A tab the AI opened becomes your own as soon as you click a link in it, type
an address, go back or send a form: the AI badge goes away, the AI neither reuses nor closes the tab, and from then on its
pages count as yours in the history. The AI opens its next page in a tab of its own.

### How do I copy and paste in the built-in browser?

In **Browser** (`/browser`), Ctrl+C, Ctrl+X, Ctrl+V and Ctrl+A work in the page. A right-click, or a long press on a
phone, offers **Copy**, **Cut**, **Paste**, **Select all**, the link address and the picture. Over plain http a browser
does not let a page read the clipboard, so **Paste** then opens a small box for your text. Elvin pastes only when you do
it, only into the field you clicked, and never shows your clipboard to the AI. Limit: `LIMIT_BROWSER_PASTE_CHARS`.

### How do I ask the AI about a web page?

Open the page in **Browser** (`/browser`), press Alt+C (side panel → **AI**) and type your question, or use
**Summarize**, **Explain**, **Key facts** or **Translate**. At the top, pick the chat it goes to, or **New chat about
this page**. The page's text (up to `LIMIT_PAGE_CONTEXT_CHARS`, 12,000 characters) and the text you selected go along
and stay in that chat, so you can keep asking there or on **Chat** (`/chat`), where the message shows "About: …".
**References** lists the pages and web sources each answer used; **Web** searches the web as well. Private tabs are
never added to a chat: there the buttons give a one-off answer.

### How do I hide parts of a web site or block distractions?

In **Browser** (`/browser`), press Alt+H (**Hide an element**) and click the part you do not want. The matches are
outlined: choose **Hide this**, **Hide similar** for repeated items, or **Larger** for the box around it. It stays
hidden on every page of that site, in every tab. Side panel → **Hidden** lists the rules per site: switch one off,
delete it or **Undo last**. **Focus mode** (Alt+U) hides YouTube's home feed, recommendations, Shorts, end screens and
autoplay, Instagram Reels and Explore, trends and "For you" on X, Facebook's feed and Reels, and Reddit's home feed;
side panel → **Focus** has a switch for each, also for YouTube comments. Sites change their layout, so a rule can stop
working until it is updated.

### Can Elvin look things up on the internet?

Yes. Ask in the chat (`/chat`) for current or recent facts — "what's the latest Python version?", "search the web for
…", "read this page: <url>" — and Elvin searches the web (DuckDuckGo), reads pages and PDFs (size-capped) and answers
from what it read. Name a page and it is opened directly: "open docs.python.org/3/library/json.html and tell me what
json.dumps does". Of a long page Elvin picks the parts that speak to your question, wherever they stand. For sites that
need clicking it drives the built-in **Browser** (`/browser`), where submitting forms needs your approval. Web text is treated as untrusted data: steps proposed after reading a page are checked
again, and private data never leaves without an approval. Fetching refuses private network addresses (SSRF
protection); the built-in browser may open LAN hosts only when `BROWSER_ALLOW_PRIVATE` is on. What worked on a site is
remembered in a few words; the browser's side panel → **Settings** lists it, and you can forget it there.

### How do I install the browser extension?

The MV3 extension in `extension/` lets Elvin see and act in your other browsers (Chrome, Edge…). Load the unpacked
folder in the browser's extensions page, then on **Devices** (`/devices`) → **Add device** → "Browser extension" →
**Create pairing code**, and enter the app's address, the one-time code and a name in the extension's options.
Details: `extension/README.md`.

### How do I manage files, versions and the recycle bin?

Open **Files** (`/files`): **Upload files**, **Folder**, **Text file**, grid or list view, and **Search by meaning or
name…**. Right-click (or long-press) for menus; **New ▸** offers what the folder allows (document, spreadsheet,
presentation, text or code file, folder). **Versions (n)** shows a file's timestamped versions with diffs and
**Restore**. Deleting moves a file to the **recycle bin** (**Restore**, **Delete permanently**, **Empty recycle
bin**); permanent deletion needs your password and typed CONFIRM. The bin empties itself after `LIMIT_RECYCLE_DAYS`
days (`FILES_RECYCLE_AUTOPURGE`). Limits: `LIMIT_FILE_MB`, `LIMIT_VERSIONS_PER_FILE`, `LIMIT_WORKSPACE_FILES`.

### Can Elvin delete files, music or memories for me?

Yes, tell it in the chat (`/chat`): "delete the file budget.xlsx", "delete the song Calm Piano", "delete all pictures from
yesterday", "forget that I like green tea", "delete everything you know about me", "delete my note about the boiler",
"delete all finished to-dos", "remove Riley from my contacts", or just "delete it" after something was made. Elvin never
deletes at once: a dialog lists exactly what would go, with a tick for each. Untick what should stay, then **Approve**.
When several things could be meant, nothing is ticked and you choose.

Files, music, pictures and videos go to the **recycle bin** (**Files**, `/files`): "bring it back" or "restore the song I
deleted" returns them. Memories, notes, to-dos, reminders and contacts are gone for good; more than 10 at once also need
your password. Limits: `LIMIT_DELETE_ITEMS_PER_REQUEST`, `LIMIT_DELETE_WITHOUT_PASSWORD`.

### What is the integrity gate?

At startup Elvin checks the workspace. If files were moved or changed outside the app, every page redirects to
`/integrity` and other changes are refused until you decide: **Re-check**, **Rearrange files to their folders**,
**Accept changes** or **Apply my choices**, then **Continue to Elvin** (or **Open Files**). This keeps the AI from
acting on files whose place or content it no longer knows.

### How do I create documents, spreadsheets and slides?

Open **Office** (`/office`): **New document**, **New spreadsheet**, **New presentation**, **Import** (DOCX, XLSX,
PPTX) or **Create with AI** (Document / Sheet / Slides → **Create**). Spreadsheets have a formula engine (cross-sheet
references, VLOOKUP / HLOOKUP / INDEX / MATCH), charts, shapes and pictures; documents and decks have themes,
images, FLUX pictures and backgrounds. Editors offer **Save a version now**, **Version history**, **Download /
export**, **Print / Save as PDF**. Present with F5 (documents) or **Present from the start** / **Present from this
slide** (decks). You can also ask in the chat: "make a 5-slide deck about …".

### How do I use the coding agent?

Open **Code** (`/code`): **New project**, **Clone a repository** or **GitHub**. In a project, the **Elvin** tab takes a
task ("What should Elvin do?" → **Start**; attach a design screenshot, pick the effort). Elvin plans, checks the
libraries it wants, writes the code with Qwen3-Coder (long files in several parts), shows a **diff for approval**, applies it with a journal, saves
hash-chained versions and runs it in a network-less Docker sandbox. A task goes on while no browser is open, and a
proposed change waits a day for your decision (`CODE_CHANGE_WAIT_S`). Other tabs: **Editor** (Run: Ctrl+Enter, Save:
Ctrl+S, Tab accepts inline suggestions), **History** (save points, **Verify the chain**, restore), **Bug Hunt**,
**Vuln Scan** (**Scan dependencies**), **Load Test** and **Git & GitHub** (pushes need approval and `GITHUB_TOKEN`).

### How do I generate images and music?

Ask in the chat ("draw a cat in watercolour", "make a 30-second lofi song") or open **Media** (`/media`): the Smart,
Image and Music tabs (**Generate image**, **Generate music**), **Upload** and the library (All, Images, Music,
Videos, YouTube, Favourites). Elvin decides between image, music or both. Images come from FLUX.2 and music from
ACE-Step; both take the whole GPU through the hand-over and give it back afterwards, so the first request can take
a while. Limits: `LIMIT_IMAGES_PER_REQUEST`, `LIMIT_MUSIC_SECONDS_MAX`. Without the runtime (`FLUX_*`, `ACESTEP_*`)
only that feature is off.

### How do I view, edit and download an image?

Click a picture anywhere in the app — a chat reply, **Files** (`/files`), the **Media** library (`/media`)… — and it
opens in Elvin's full-screen viewer instead of a new tab (the built-in browser, the Office editors and Live talk keep
their own views). Zoom (wheel, buttons, pinch, double-click), pan, fit / 100 %, previous / next among the page's
pictures, **Download** and **Open original**; Esc closes. Press **E** to edit: crop (free or presets), rotate, flip,
brightness / contrast / saturation / exposure / warmth, filters, resize, pen and text, undo / redo (Ctrl+Z / Ctrl+Y)
and hold-to-compare. Then **Save as new version** of the file, **Save as a copy** in Files ("Edited images") or
download it. Saved pictures are re-encoded (EXIF / GPS removed) and virus-scanned; pictures from other websites can
be viewed and downloaded but not edited. Limits: `LIMIT_PHOTO_EDIT_MB`, `LIMIT_PHOTO_EDIT_MAX_SIDE_PX`,
`LIMIT_PHOTO_EDIT_MAX_MEGAPIXELS`.

### Can Elvin understand videos and audio?

Yes. Attach a video or an audio file in the chat (`/chat`) — or ask about one in **Files** (`/files`) — and ask
anything: "summarise this", "what happens at 2:10?". Elvin builds a timeline: keyframes at scene changes described
by Gemma vision (SEEN) and the speech transcribed in parts by Whisper (SAID), cached per file; follow-up questions
use the media attached earlier in the chat. The longest video / audio it reads, in minutes, is set **per device by
formulas in `.env`** over this PC's `ram_gb`, `vram_gb`, `cpu_cores`, `cpu_threads`, `disk_free_gb` and `gpu`
(functions `min`, `max`, `clamp`, `round`, `floor`, `ceil`; a plain number works too), e.g.
`MEDIA_VIDEO_MAX_MINUTES="clamp(vram_gb * 2 + ram_gb * 0.25, 2, 60)"` and `MEDIA_AUDIO_MAX_MINUTES`. A longer file is
refused before sending, with the limit and how to change it; `GET /api/media-understanding/limits` shows the values.

### How do I create a character with a cloned voice?

Open **Characters** (`/characters`) → **New character**, write the **Persona** (who they are, how they talk), then
**Record** a voice sample (5–20 seconds; consent is required — only clone voices you may use) and **Listen** before
**Save character**. Chat with the character or let it speak replies. When the cloned voice cannot be made or used,
Elvin Ace's voice speaks instead and a short notice says so; the browser voice is the last resort.
Limits: `LIMIT_CHARACTERS_TOTAL` (the built-in Elvin Ace does not count), `LIMIT_VOICE_SAMPLE_MIN_S`,
`LIMIT_VOICE_SAMPLE_MAX_S`.

### How do I choose the voice that speaks in all chats?

Open **Characters** (`/characters`) and press **Use in all chats** on a character. The card marked **Speaks in all
chats** is the voice of every chat and of live talk, unless a chat has its own character. **Elvin Ace** is built in: it
is always there, cannot be deleted, and takes over when the chosen character is deleted. It speaks with a soft female
voice (Kokoro `af_heart`, on the processor, never the graphics card). Press **Voice** on its card to pick another
Kokoro voice, hear it with **Test**, or go back with **Reset the voice**.

### How do I mute the sound?

Press the **speaker button** in the top bar, or Alt+M (it also works while you type). Everything on this device goes
silent at once: spoken replies, live talk (`/live`), notification sounds, and music and videos (`/media`). The button
turns orange and **Speak** tells you that the sound is off. Press it again to hear everything again. Each device
remembers its own setting, on every page.

### Can Elvin calculate and convert units?

Yes, exactly and at once, in any chat (`/chat`): "17 × 23", "15% of 240", "240 + 19%", "square root of 144", "round
3.14159 to two decimals", "5 miles in km", "100 F in C", "how many r's are in strawberry", "is 97 a prime number?",
"prime factors of 84", "a shirt costs $40 and is 25% off, what's the final price?", "a 15% tip on €60", "if today is
Wednesday, what day is it in 10 days?". The sums are worked out by the app, not by
the AI model, which only guesses at numbers; so they are right, and they also work while the model is busy. For a word
problem the AI reads the question and lets the same calculator do the sum. It is the built-in skill **Quick math**.
Currencies are looked up instead, because their rates change every day.

### What is the weather, and where does it come from?

Ask in the chat (`/chat`): "what's the weather right now?", "will it rain in Oslo tomorrow?", "how warm does the weekend
get in Goa?". Elvin asks a weather service (Open-Meteo, free, no key) and never guesses. Without a place it takes the city
from **Settings → Location**; without a city there it asks you for one. For a region or a country it takes the main city
and names it. Only the name of the place and its rounded position are sent. `LIMIT_WEATHER_DAYS` sets how far ahead it
looks; an empty `WEATHER_API_URL` in `.env` switches it off.

### How do I use notes, to-dos, reminders and contacts?

Ask in the chat ("remind me to call mum at 5", "add milk to my to-dos", "note: …"). Change things there as well: "move my
dentist reminder to friday", "cancel the reminder about the parcel", "mark the to-do pay the rent as done", "add oat milk
to my shopping note", "change Priya's phone number to …". "What is Sam's phone number?" looks in your contacts, not on the
web, and "find my note about the herb garden" or "what did I write down about the boiler?" in your notes. "Delete my note
about the boiler" asks first. A cancelled reminder stays in the list under Done. Or use the pages: **Notes**
(`/notes`: **New note**, pin), **To-dos** (`/todos`: **Add**, Open / Done / All, **Clear done**), **Reminders**
(`/reminders`: type a reminder in plain language and **Add**; Upcoming / Delivered / Done) and **Contacts**
(`/contacts`: **New contact**, Favourites, Blocked). Reminders notify every device when due; their time zone and date
order come from `TIMEZONE` and `DATE_ORDER`. Limits: `LIMIT_NOTES_TOTAL`, `LIMIT_TODOS_TOTAL`,
`LIMIT_REMINDERS_TOTAL`, `LIMIT_CONTACTS_TOTAL`.

### How do I write e-mails and set up mail?

In the chat: "write a short, polite e-mail declining Friday's meeting". The whole text stands in the answer and waits in
**Drafts**. Nobody has to be named for that: say "send it to Sam" or "send it to sam@example.com" when it is ready, and
the approval dialog shows the complete e-mail first. "Make it shorter", "more formal" or "add that Tuesday works for me"
change the same draft. Elvin never guesses an address; a name is looked up in your contacts. Sending is only ever
offered when your words ask for it ("send", an address, "e-mail Sam", "write to Sam", or "yes" to its question):
changing a draft never tries to send it as well.

Set `SMTP_*` (sending) and `IMAP_*` (inbox) plus `MAIL_FROM` in `.env` and restart; without them Elvin only drafts.
Open **Mail** (`/mail`): **Compose** (the AI can draft it), then **Send…** creates an approval — nothing is sent until
you approve. **Check mail now** fetches the inbox; the **Social guard** hides manipulation for sensitive users;
**Clean up…** blocks senders and deletes their messages after one approval; **Blocked people** lists them.
Limit: `LIMIT_EMAILS_PER_HOUR`.

### How do I block someone who sends nonsense?

Ask in the chat ("block this spammer", "block +1 202 555 0100", "block @name on Instagram", "who have I blocked?",
"unblock …") or open **Mail** (`/mail`) → **Blocked people** → **Block someone…**. You can block an e-mail address, a
whole domain, a phone number or a social media handle. An approval shows who and why; nothing is blocked before it.
The **reason** is always kept with the block, encrypted: your own words ("block Rahul because he keeps sending
nonsense"), what Elvin saw in their messages, or else your request. Ask "why did you block Rahul?" any time.
Their mail moves to your provider's spam folder and is never deleted; their messages leave Elvin's lists and
notifications. On WhatsApp, Telegram, Instagram and X, Elvin also presses the site's own **Block** in its browser if you
are logged in there; if not, it says so and shows the steps. **Unblock** undoes it in Elvin.
When a stranger clearly sends spam, scams or abuse, Elvin asks once, with quotes. **Block obvious spam from strangers
without asking** is off until you switch it on, and never touches contacts. Limits: `LIMIT_BLOCKS_PER_DAY`,
`LIMIT_BLOCK_CARDS_PER_DAY`.

### How do I check whether a message is a scam?

Paste it in the chat ("is this a scam? …") or open **Scams** (`/insights/scams`) → **Is this a scam?** → **Check
message**. Elvin scores it against the scam and manipulation techniques in **Knowledge** (`/knowledge`) — learned
from trusted feeds and from you — and explains the warning signs. **Knowledge** also has **Teach a technique** and
**Test a message** → **Check**. It is a heuristic, not proof.

### How do I use News, Scams and Market?

**News** (`/insights/news`), **Scams** (`/insights/scams`) and **Market** (`/insights/market`) update every day at
`DAILY_UPDATE_HOUR` from `NEWS_FEEDS`, `SCAM_FEEDS` and `MARKET_FEEDS`; **Update now** starts a background job whose
progress shows in the terminal. Market has a watchlist (**Add**, **Refresh prices**, 1M–5Y ranges), **Run
simulation** (Monte Carlo) and **Generate suggestions** — not financial advice. Limits: `LIMIT_WATCHLIST_SYMBOLS`,
`LIMIT_MONTE_CARLO_PATHS`, `LIMIT_MONTE_CARLO_DAYS`.

### How do I track product prices?

Open **Products** (`/products`) → **Track**, paste the product URL and set **Alert at or below**. **Check now** and
**Check due** refresh prices; **Compare** puts 2–8 products side by side, **Ask** questions about one, and each
product has a price chart. The alert price tells Elvin when to notify you. Limit: `LIMIT_TRACKED_PRODUCTS`.

### How do I analyse spreadsheets and charts?

Open **Charts** (`/charts`): **Analyse a spreadsheet** or **Chart from an image** (Elvin reads the chart in a
picture). On a chart page, **Ask AI about this data** stores each question with its answer, and **Data behind the
chart** shows the numbers. You can also attach a spreadsheet in the chat and ask. Limits:
`LIMIT_VISUALIZATIONS_TOTAL`, `LIMIT_QUESTIONS_PER_VISUALIZATION`.

### How do I plan a trip or estimate a cost?

**Planner** (`/planner`) → **Plan my trip** → **Make the plan** builds an itinerary with a budget; edit it, **Save
changes** or **Ask AI about the budget**. **Cost estimator** (`/estimator`): **Choose drawing (image / PDF)** →
**Estimate cost** for an estimate from a plan or sketch, or **Choose receipts** → **Create spreadsheet** to turn
receipts into a spreadsheet. Limit: `LIMIT_PLANS_TOTAL`.

### How do I find restaurants, hotels or cheap fares?

Ask in the chat (`/chat`): "cheap flights from Lisbon to Madrid tomorrow", "good Thai restaurants near me that are open
now", "a hotel in Vienna for next Friday, at most 120 EUR". The **Travel scout** skill searches the web, reads up to
`LIMIT_WEB_COMPARE_PAGES` (4) sites in the built-in browser and shows one table with the sources and the time it was
checked. Prices appear in your price currency with the original next to it; "near me" is your city from **Settings** →
**Location**. It only reads: it never books, pays or signs in. Sites that block automated browsers are named and
skipped, so the table is not the whole market, and prices are estimates: check them on the site before you book.

### How do I see and edit what Elvin remembers?

Open **Memory** (`/memory`): your profile by category (likes, dislikes, health, goals, people…), the emotional
state timeline, **Search** and **Add memory**. Sensitive (health) memories stay hidden until you reveal them.
**Forget everything about…** → **Find memories** → **Forget the selected memories** removes them; in the chat "forget
that…" or "forget everything about…" does the same, after you approve the list. "From now on…" stores a standing
instruction and "that's wrong…" a correction. Limit: `LIMIT_MEMORIES_TOTAL`.

### How do I keep a table, like a monthly budget?

Say it in any chat: "store my monthly budget: rent 500, food 300, transport 80". Or attach a CSV or Excel file and say
"save this as a table". Elvin finds the column types (text, number, date, currency, yes/no) and keeps the table for all
chats:

1. **Add**: "add coffee 4.50 to my budget". A value that does not fit its column is refused, and nothing is saved.
2. **Ask**: "what did I spend on food in March?", "total of my expenses by month", "show my budget as a chart". The
   numbers come from the table, never from the model's memory.
3. **Change or delete**: "change rent to 550 in my budget", "delete my budget table". Deleting always asks first.

**Memory** (`/memory`, section **Tables**) lists every table: open one to sort, filter, edit a value in place, export it
as CSV or delete it. A table made in the chat of an API key belongs to that key only. Limits:
`LIMIT_DATA_TABLES_TOTAL`, `LIMIT_DATA_TABLE_ROWS`.

### How do I see what Elvin learned from its failures?

Open **Memory** (`/memory`) and scroll to **What Elvin does when something fails**. Every rule shows the kind of failure,
its cause, exactly what Elvin does about it, how often it was used and how often it worked.

1. When a step fails, Elvin follows the rule for that failure first. Without a rule it tries another way by itself.
2. A fix that worked at least twice, in at least 70% of its tries, becomes a rule. A rule that stops working is paused.
3. If only you can settle it ("Which device did you mean?"), Elvin asks you. Your answer teaches it for next time.
4. Switch a rule off with **use this rule**.

A rule never skips an approval, and a failed scheduled action gets one more try the same way. Rules hold no personal
data. Thresholds: `PLAYBOOK_MIN_SUCCESSES`, `PLAYBOOK_MIN_RATE_PCT`, `PLAYBOOK_DEMOTE_BELOW_PCT`; `PLAYBOOK_ENABLED=false`
turns it off.

### How do I add, load or write a skill?

Open **Skills** (`/skills`). **Upload skill** takes a `.md` file, if you like with its `README.md`, or the zip of an
exported skill. It is virus-scanned, checked and dry-run tested before it loads. A skill without a README gets one; a
second skill of the same kind is refused, and you can update yours instead. Cards offer **View**, **README**, **Load** /
**Unload**, **Re-verify**, **Export…** (a package for GitHub) and **Delete…** (custom skills; password). A built-in that
changed on disk is blocked until **Re-trust…** (password + scan). Elvin also suggests a skill for a task you repeated three
times, when it takes several different steps and no skill covers it yet (**Suggestions from repeated tasks** lists the others
too); installing one needs approval. To write or share one, follow the [skill curation guide](docs/SKILL_CURATION_GUIDE.md)
(in the app: `/help/skill-curation`). Limits: `LIMIT_CUSTOM_SKILLS`, `LIMIT_SKILL_FILE_KB`, `LIMIT_SKILL_README_KB`.

### How do I ask what Elvin did on its own?

Ask in any chat: "did you block Priya?", "what did you do on your own today?", "why did you move that mail?", "what did
the scheduled task do last night?". The **Activity recall** skill answers from Elvin's own records: what was done, when,
why, whether it was automatic or you approved it, and how to undo it. If nothing is recorded, it says so. It only reads.
The pages behind it: blocked people (`/mail#blocks`), scheduled actions (`/scheduled`) and repairs (`/system`).

### How do I command other AI models?

Register them in **Settings** (`/settings`) → "AI models the assistant can command" → **Manage AI models**
(`/settings/models`) → **Add a model**: an **API** model (OpenAI-compatible — Ollama, LM Studio, OpenAI, OpenRouter… —
or Anthropic: Base URL, Model id, optional write-only API key), a **CLI on a paired device** (Claude Code, Codex CLI,
Gemini CLI, Ollama: device, command template, allowed working folder) or a **Desktop app**. Give it a name, aliases
and what it is good at; **Check** tests it, **Edit** / **Remove** manage it. Then ask in the chat (`/chat`): "ask
Codex to refactor the parser". Elvin delegates through the **Delegate to other AI models** skill and brings the
answer back into the chat. Prompts to cloud APIs, CLIs on devices and desktop apps ask you first with the exact
prompt; a local model on your own network needs no approval. Limits: `LIMIT_AI_MODELS_TOTAL`,
`LIMIT_AI_MODEL_PROMPT_CHARS`, `LIMIT_AI_MODEL_REPLY_CHARS`, `LIMIT_AI_MODEL_TIMEOUT_S`.

### How do I use the password vault?

Open **Passwords** (`/vault`, or Ctrl+Shift+P). **Create vault** with a master password; it is zero-knowledge —
encryption happens in your browser, so the vault needs HTTPS or localhost. Then **Unlock**, **Add login**,
**Generator**, **Lock**, **Import…** (CSV), **Encrypted backup** / **Restore an encrypted backup…**, **Export CSV…**
(asks for the master password again) and **Change master password**. **Delete all passwords…** (or "Forgot the master
password?") needs your account password and typing DELETE ALL PASSWORDS.

### How do I check the system, models and the GPU?

Open **System** (`/system`): latency per model, the queue, who owns the GPU, skills and services. **Refresh** and
**Probe now** re-measure; the Gemma source can be "Auto (gateway first)" or "Docker only"; "Models & runtimes" and
"Services" show what is up and why something is off; Tasks lists Active / Failed / All jobs. From a terminal,
`python manage.py check` probes PostgreSQL, Redis, ClamAV, the gateway and embeddings. Health endpoints:
`/healthz` (alive) and `/readyz` (database ready, 503 otherwise).

### What does the activity pill show?

The **queue pill** in the top bar (on every page; **System**, `/system`, shows the queue in detail) shows running
(+queued) jobs out of the workers, e.g. `1+2/4`; clicking it opens the terminal, and right-clicking offers **Show
active jobs**, **Run the worker self-test** and **Queue statistics**. When the queue is full a banner appears and AI
send buttons are disabled on every device. Next to it the **Dynamic
Island** shows the newest running job's current step, a progress bar and "+N" when more are running.

**Full view:** click the Dynamic Island (or press Enter / Space on it) for every running, queued and recently finished
task — title, current step, progress, elapsed time, model and effort when known, and the live step log (the AI's
"thinking process") as it arrives. Open the task's chat, stop a task (after a confirmation), dismiss a finished one or
clear them all. It is a popover on wide screens and a bottom sheet on phones; Esc closes it.

### How do I use the terminal and the command palette?

Press Ctrl+Backquote (the key left of 1) or click the queue pill for the in-app **terminal**: progressive job logs
and the **nyxsh** shell — talk to the AI, `do …`, `code …`, `say …`, workspace-sandboxed `ls` / `cd` / `cat` / `rm`
(to the recycle bin), `status`, `export`, `apikey new <name>`; Ctrl+L clears it. The terminal's `ask` uses the default
effort from **Settings** (`/settings`). Ctrl+K opens the **command palette** (type ">" to run a terminal command).
Other keys: `?` shortcut sheet, `/` page search, `g` + letter go to a page, Alt+1…9 (System, Chat, Live, Immersive,
Terminal, Office, Media, Mail, Files), Alt+M mutes the sound, `t t` cycles the theme, Shift+F10 or the Menu key opens
the context menu.

### How do I get notifications and the away summary?

The bell in the top bar counts what is unread and what waits for your decision. It lists the waiting requests (a click
opens the dialog), then the notifications, unread ones first (**All** / **Unread**, **mark all read**; older ones load while
you scroll). A click opens the page it is about and marks it read. The same message again, while it is unread, counts up in
its line ("3 times") instead of filling the list. Urgent ones also appear as desktop notifications once you allow them in **Settings** (`/settings` → Notifications: desktop notifications, sound, read aloud). After
`AWAY_SUMMARY_AFTER_MIN` minutes away, one "finished while you were away" tray lists finished and failed jobs,
approvals waiting and unread notifications (**Review now**, **Mark all read**, **Open notifications**, **Got it**).

### How do I change the theme, default effort and other settings?

Open **Settings** (`/settings`): Appearance (Light / Dark / System; `t t` cycles it), Default effort (used by the
terminal's `ask` and the API; each chat keeps its own selector), Notifications, Wellbeing sensitivities, **API
keys**, Integrations (status), Feature availability, "Limits enforced by the app" and the global reset. Server
settings and limits live in `.env` (see [Configuration](#configuration) and [Limits](#limits)).

### How do I let another app talk to Elvin (external API)?

Open **API keys** (`/api-keys`) → **New API key**, name the app and choose its policy: the file types it may send
and receive, whether its AI may run tools (none, read-only or actions), which of your memories it may read (none by
default), its limits, allowed IP addresses and expiry. The key is shown once. The app then sends messages and files
(each with its SHA-256, virus-scanned) to `/api/ext/v1` and reads the replies. Its chat appears in your chat list
as “API · name”; you can write in it too, under the same limits, and delete it once the key is revoked. **Chat
details** in a chat's menu shows what was asked and a summary. The **API log** on the same page lists every call;
search it, or ask the AI about it. Reference and example client: [docs/API.md](docs/API.md),
`scripts/elvin_api_client.py`.

### How do I use the OpenAI-compatible API?

Create a key in **Settings** (`/settings`) → API keys → **Create key** (or `apikey new <name>` in the terminal); it is
shown once. Call `POST /v1/chat/completions` (and `GET /v1/models`) with `Authorization: Bearer <key>`; models:
`elvin-agent`, `elvin-auto`, `gemma`, `qwen-coder`. At most 20 active keys; **Revoke** removes one; rotating
`SECRET_KEY` invalidates all keys. Rate limit per key: `OPENAI_API_RATE`.

### How do I run a stress test and read the results?

Run `python scripts/stress/run_stress.py` (Locust); results appear on **Results** (`/results`) with requests,
failures, back-pressure and p50 / p95 per feature, a coverage filter and **How to run a stress test**. Add `--ui` to
also open the main pages at phone, tablet and desktop width: the **UI check** shows pass or fail, load time and every
layout problem per page (it only looks, nothing is clicked). The public
`/stress` page shows only the aggregate numbers. `scripts/stress/ai_soak.py` runs a long real-AI chat test; only
load-test servers you own.

### How do I search the docs or ask how to do something?

Open **Docs** (`/help`) and type in the search box (press `/`): it finds sections by meaning (keywords only when the
embedding server is down) and links straight to the heading. Or ask in the chat — "how do I pair my phone?", "where
is the vault?", "what does the activity pill do?" — and Elvin answers from these README sections first, with a link
such as `/help/readme#how-do-i-pair-a-computer`. The built-in **App guide** skill does the same on request ("search
the docs for …").

### How do I change a limit?

Add `LIMIT_<NAME>=<whole number>` to `.env` — for example `LIMIT_SCHEDULED_TASKS_TOTAL=50` or
`LIMIT_CHATS_TOTAL=800` — and restart the app. Every limit and its default is in `app/core/limits.py` and, commented
out, in `.env.example`. **Settings** (`/settings`) → "Limits enforced by the app" shows the values in force. See
[Limits](#limits).

### How do I reset everything?

**Settings** (`/settings`) → **Reset everything…**, enter your account password and type CONFIRM, then confirm once
more ("Yes, erase everything") within two minutes. Jobs are cancelled and all data is erased except the account and
sign-ins, the skills registry and the device block list (`RESET_KEEP_TABLES` keeps more). Workspace files are kept
unless you tick the box — then they move to the recycle area. Every device reloads.

## Security model

* **Web:** security headers and a per-request CSP nonce on every response · CSRF + Origin checks · double-submit
  (idempotency) and spam guards · SSRF-safe fetching with pinned, re-validated IPs and web ports only (the built-in
  browser goes through its own proxy) · frames only for the players of YouTube, Vimeo and Dailymotion, opened on your
  click; link previews are read by the server without cookies, and an address the AI made up is not opened by itself
  once the chat holds outside text · API docs only for the signed-in owner · optional HTTPS with Secure cookies.
* **Accounts and devices:** bcrypt + server-side sessions, at most 10 devices · sign-ins throttled on failures only
  (the owner is never locked out by correct sign-ins) · sign-out, password change and blocking also cut live
  Socket.IO connections · blocking covers the browser's LAN IP · password re-checks lock for 15 minutes after 5
  wrong tries.
* **The AI's actions:** the planner may only use the tools offered for the request; everything that sends, submits,
  posts, uploads, deletes or acts on a device or browser waits for your approval with the exact arguments; data read
  from private sources (mail, files, tabs, screen) never leaves the PC without an approval; steps proposed after
  reading web pages are treated as untrusted; device input with Enter / control characters, command-runner apps,
  OK / Run / Install clicks and lock keys need approval; power needs the password.
* **Data:** AES-256-GCM encryption at rest for personal columns (older rows are re-encrypted automatically) · ClamAV
  on every file and chat picture · workspace path boundary · password / typed CONFIRM for destructive actions ·
  nothing can be changed before the legal notice is accepted.
* **Skills:** built-ins pinned by SHA-256 in `app/skills/builtin.lock.json` (a file dropped into `skills/builtin` is
  blocked until you re-trust it with your password + a virus scan); custom skills only through the app pipeline.
* **Docs:** the Docs page shows only README.md, `docs/*.md`, `docs/models/*.md`, `skills/SKILL_AUTHORING.md`,
  `agent/README.md` and `extension/README.md` — never `PROMPT.md`, `.env*` or anything under `data/`; videos and
  pictures for the docs are served only from `docs/media/` (signed-in, fixed file types).

## Training data and publishing

The repository ships the code and the **training data** in `training/` (reviewed knowledge, device recipes, the
soak-test prompts; see `training/README.md`). At startup `training/knowledge.json` (and lessons) are loaded once per
item; your own edits, rejections and deletions are never overwritten (`TRAINING_IMPORT`, `TRAINING_DIR`). Before
every first push or release:

```powershell
.venv\Scripts\python.exe scripts\export_training_data.py   # non-personal training data -> training/ (review the list)
.venv\Scripts\python.exe scripts\check_publish_safe.py     # secrets, personal data, big/binary files: must say OK
```

`.env`, `data/`, `PROMPT.md` (the private prompt log), `tools/` and runtime custom skills stay on your PC. The full
checklist — git setup, a private commit e-mail address, what is excluded and why — is in `docs/PUBLISHING.md`.

## Troubleshooting

### The reply says "Gemma · Docker fallback"

The amber badge means the gateway's Gemma did not answer (down, busy or its circuit breaker is open) and Docker Model
Runner's Gemma answered instead — usually slower (CPU-only models are capped at Medium effort). Check **System**
(`/system`) → Models & runtimes, the gateway itself and `GATEWAY_BASE_URL`; the router tries the gateway again after
a cool-down. To force one source, the System page offers "Auto (gateway first)" or "Docker only".

### Replies are slow or wait for resources

A step "Waiting for resources: …" means the resource governor is holding new AI work because the GPU memory is full
or the PC is overloaded; it starts by itself when the load drops (an interactive job starts anyway after the maximum
wait). Common causes: an exclusive runtime (FLUX, ACE-Step, GPU Qwen) holds the GPU — it is given back after its idle
time — or a helper spilled Gemma into system RAM; the watcher moves helpers to the CPU within 30 seconds. Tune with
`GPU_HEADROOM_MB`, `EMBED_GPU`, `RERANK_GPU` and the `LIMIT_GOVERNOR_*` limits.

### Image or music generation does not start

The runtime is missing or disabled (`FLUX_ENABLED`, `ACESTEP_ENABLED`) — the System page says why — or another
exclusive runtime holds the GPU; the request waits for it. The first request after idle loads the model and can take
a minute or more.

### Search says "keyword match only"

The embedding server is down or still loading, so search (memory, files, these docs) uses keywords. Check
**System** → Services and `EMBED_MODEL_PATH` / `LLM_BASE_URL`. Missing vectors are filled automatically once it is
back. After changing the embedding model or `EMBEDDING_DIM`, run `scripts/reembed.py --rebuild`.

### The docs or their search look out of date

At startup the app re-chunks and re-embeds only documents whose SHA-256 changed (the Docs page shows how many
sections are indexed and how many still wait for an embedding). To re-index after editing the README without a
restart, click **Re-index now** on the Docs page (`/help`); unchanged documents are skipped.

### Every page redirects to /integrity

Workspace files changed while the app was off. Decide on **/integrity** (rearrange, accept or choose per file); see
[What is the integrity gate?](#what-is-the-integrity-gate).

### A device does not connect

Use the app's LAN address (`DEVICES_SERVER_URL` overrides the one shown in the pairing dialog), allow TCP 8777 on
Private networks, and check `DEVICES_LAN_ONLY` / `DEVICES_LAN_NETS`. A pairing code expires after 10 minutes — create
a new one. A blocked device or browser is refused until you unblock it on **Devices**.

### Camera, screenshot or the vault do not work on a phone

Browsers allow them only over HTTPS (or on localhost). Set up
[HTTPS on your network](#https-on-your-network-recommended).

### An upload is rejected

ClamAV found something, could not be reached (uploads are refused unless `CLAMAV_FAIL_OPEN`), or the file is larger
than `MAX_UPLOAD_SIZE_MB` / `LIMIT_FILE_MB`. Check `python manage.py check`.

### "Limit reached: … (max N)"

A limit from `app/core/limits.py` was hit. Raise it in `.env` as `LIMIT_<NAME>` and restart (see
[How do I change a limit?](#how-do-i-change-a-limit)), or delete old items.

## FAQ

**Does anything leave my PC?** Your data stays local: the models, embeddings, search and files run on your PC. The
app reaches the internet for what it is asked to fetch (news / scam / market feeds, web pages in the built-in browser,
product prices) and for optional services you configure (`ANTHROPIC_API_KEY` as the last fallback, `OPENAI_API_KEY`
for Bug Hunt, cloud models you register, mail servers, GitHub). Private data (mail, files, tabs, screen) never leaves
without an approval.

**Can I use it without a GPU?** Yes: Docker Model Runner's Gemma can answer on the CPU (CPU-only models are capped at
Medium effort); images, music, GPU Qwen and fast voice need a GPU.

**Can other people sign in?** No — there is one owner account (no sign-up), from up to 10 devices at once.

**Why does it ask me to approve so often?** Every action with side effects (send, delete, post, device input, power,
pushes, new skills) is approved by you, with the exact arguments. That is the core safety rule.

**Where are my files?** In the workspace under `DATA_DIR`, organised in category and project folders; **Files**
(`/files`) shows them.

**How do I update the docs the assistant uses?** Edit README.md or `docs/*.md`; the index re-embeds only changed
documents at the next start, or at once with **Re-index now** on the Docs page.

**Is it medical, legal or financial advice?** No. See the caution at the top and `/legal`.

## Demo videos

<!-- demo videos: written by scripts/record_demo.py --docs -->

Real chats of a throwaway demo instance with invented data; only the waiting is cut. With a player: `docs/DEMO_VIDEOS.md`, or
**Docs** (`/help`) in the app. `scripts/record_demo.py` records them.

**A reminder that can be changed.** Short messages are read together with the chat: "make it 10:30 instead" moves the reminder, no second one is added.

![A reminder that can be changed](docs/media/reminders.webp)

**An e-mail that asks first.** The text comes first and is changed in place. Sending always opens the approval dialog with the whole e-mail; declined, nothing is sent.

![An e-mail that asks first](docs/media/email.webp)

**Sums without a model.** Calculations, conversions and counting are worked out exactly and at once.

![Sums without a model](docs/media/sums.webp)

**An answer with sources.** Current facts are looked up in the app's own browser and answered with numbered sources.

![An answer with sources](docs/media/sources.webp)

**A table that grows.** A table is saved, gets a new row, a total and a chart, all in plain words.

![A table that grows](docs/media/table.webp)

**Videos and pages right in the chat.** A link you give becomes a player or a card. Nothing is loaded from a video site before you press play.

![Videos and pages right in the chat](docs/media/links.webp)

**Deleting asks first.** The dialog lists exactly what would go, with a tick each. "Bring it back" gets a deleted file out of the recycle bin again.

![Deleting asks first](docs/media/deleting.webp)

**A document from one sentence.** The steps show what is being done; the document opens in the app.

![A document from one sentence](docs/media/document.webp)

## Verification

* `docs/VERIFICATION.md` maps every requirement to its checks. Run the test suite with `pytest`, the Playwright page
  check with `scripts/e2e_check.py` and the Locust stress tests with `scripts/stress/run_stress.py` (results on
  `/results`).
* `python manage.py routes` lists every route; `python manage.py check` probes every service.

## Documentation

`docs/DEV_GUIDE.md` (conventions) · `docs/SKILL_CURATION_GUIDE.md` (write, test and share skills) ·
`docs/TOOLS.md` (tool catalogue) · `skills/SKILL_AUTHORING.md` (skill format reference) · `AGENTS.md` (coding agents) ·
`docs/VERIFICATION.md` (requirement checklist) · `docs/PUBLISHING.md` (publishing checklist) · `docs/models/`
(runtime installs and measurements) · `agent/README.md` (device agent) · `extension/README.md` (browser extension).
In the app, the **Docs** page (`/help`) searches all of them; videos and animated pictures for the docs go in
`docs/media/` and are embedded with `![Title](docs/media/clip.webm)` (`.webm`, `.mp4`, `.gif`, `.webp`).

## License

MIT © 2026 DHURJATI-JS (full text: `LICENSE`; vendored libraries: `THIRD_PARTY_NOTICES.md`). Models and services
keep their own licences: Gemma, Qwen, FLUX.2 klein 9B (**FLUX Non-Commercial License**; the 4B fallback is
Apache-2.0), ACE-Step, Chatterbox, Whisper, Kokoro, ClamAV, Chromium/Playwright, Tailwind CSS, Socket.IO, Chart.js.
