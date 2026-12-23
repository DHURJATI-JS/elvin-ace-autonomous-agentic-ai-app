# Elvin Ace — developer guide (contract for every feature module)

Read this fully before writing code. The foundation (auth, queue, realtime, LLM router, memory, approvals, model
manager, workspace core, UI shell) already exists and is running on http://127.0.0.1:8777. The user's requirements
are in `PROMPT.md` (verbatim) — your feature must satisfy every line that concerns it.

## 0. Ground rules
* Python 3.13 venv: `.venv/Scripts/python.exe`. Tests: `.venv/Scripts/python.exe -m pytest tests/test_<area>*.py -q`.
* A live dev server runs on :8777 — **never stop/restart it**, never bind ports 8000/8001/8080/8777/5544/6390/3320/
  18091/18880 (they are in use). You may call them as a client. Login for manual checks: `.env` ADMIN_USERNAME /
  ADMIN_PASSWORD (never print the password).
* **File ownership**: only create/edit the files listed in your brief. Do NOT edit shared files:
  `app/main.py`, `app/core/*`, `app/db/*`, existing `app/models/*.py`, the core services
  (`queue, realtime, llm_router, vectors, memory, approvals, activity, notifications, model_manager, startup, bg,
  chat_service, agent, admin_auth, settings_store, safe_http, workspace`), `app/skills/tools.py`,
  `app/templates/base.html`, `app/templates/macros/*`, `app/static/js/core/*`, `app/static/src/tailwind.css`,
  `tests/conftest.py`, `requirements*.txt`, `.env`, `docker-compose.yml`, `PROMPT.md`.
  If you need a change there, put the exact change in your final report.
* New tables: a NEW file `app/models/<area>_models.py` (auto-imported; tables auto-created at startup).
* New settings: `from app.core.config import env` → `env("MY_KEY", default, int|bool|str|list)`; do not edit Settings.
* New pip packages: `uv pip install --python .venv/Scripts/python.exe <pkg>` and list them in your report.
* Disclaimers: every feature page shows a short, specific disclaimer.
* No `alert()/confirm()/prompt()` anywhere — use `ui.js` dialogs. No inline `<script>` without nonce, no inline
  event handlers, no `style=""` attributes (strict CSP). Set styles from JS via `node.style.x = ...` if needed.

## 1. Request + security model
* Every page/API needs `user: CurrentUser` (from `app.decorators.auth`). Single admin user (id 1); many devices.
* CSRF is global for POST/PUT/PATCH/DELETE (header `X-CSRF-Token`, added by `static/js/core/api.js`).
* Double-submit guard is global: `X-Idempotency-Key` (api.js sends a new one per call; reuse one for retries).
* Spam guard for AI text: `from app.core.guards import spam_guard` → `await spam_guard(user.id, text)`.
* Paths: ONLY via `app.services.workspace.resolve(rel)` / `clean_rel` (raises `PathRejected`). Workspace root
  `data/workspace/` with category folders: images, documents, spreadsheets, presentations, pdfs, music, videos,
  code, archives, text, projects/<slug>, downloads, screenshots, voices, backgrounds, other.
* Outbound HTTP to the internet: ONLY `app.services.safe_http.safe_get/safe_request` (SSRF-safe, size/time capped).
* Virus scanning: `from app.services.clamav import get_clamav` → `await get_clamav().scan_bytes(data)` /
  `scan_file(path)`; result `.infected` / `.signature`. ClamAV runs on 127.0.0.1:3320 (CLAMAV_PORT in .env).
  When ClamAV is unreachable it raises `ClamAVUnavailable` → refuse the file (fail closed).
* Encryption at rest: sensitive text columns use `EncryptedText("table.column")` / `EncryptedJSON(...)`
  (`app.core.crypto`); blobs: `encrypt_bytes/decrypt_bytes`.
* Limits: `app.core.limits.LIMITS` + `await enforce_count(db, Model, "name", *where)`; new limits = module
  constants (report them).
* Risky actions (send e-mail/message, delete, post, block, power off, push, install skill, purchase, spend):
  ```python
  from app.services.approvals import create_approval, approval_executor, wait_for_decision
  @approval_executor("mail.send")
  async def _send(db, approval) -> dict: ...          # runs only after the user approves
  appr = await create_approval("mail.send", "Send e-mail to Priya", summary_markdown, payload={...},
                               preview={"text": "..."} | {"image": "/url"} | {"diff": "..."} | {"items": [...]},
                               risk="low|medium|high|critical", requires_password=None, double_confirm=None,
                               job_id=ctx.job_id, chat_id=..., skill="email-assistant")
  ```
  Every device shows the dialog. Payload `{"continue": {"kind": "<job kind>", "payload": {...}}}` enqueues a
  follow-up job after approval. Deleting files/projects/memories always needs approval or an explicit UI dialog.
  `preview={"pick": {"what": "songs", "items": [{"id", "label", "detail", "on"}]}}` shows a tick per thing; before the
  executor runs, `payload["ids"]` is cut to what stayed ticked (`approvals.choose`), nothing can be added. Summary,
  payload and preview are encrypted in the database, **title and result are not**: they never quote notes, memories,
  to-dos, reminders or contacts. `@approval_teller(kind)` writes the sentence for the chat from the whole approval.
  Tools ask with `app/skills/asking.py ask_user`; what the AI may delete, and how the things are found, is in
  `app/services/removals.py`.

## 2. Realtime (Socket.IO) — everything syncs across devices instantly
* After EVERY create/update/delete: `await sync(user.id, "<entity>", "create|update|delete|...", id, data)`
  (`app.services.realtime`). Other events: `emit_user(user_id, event, data)`, `emit_all`.
* Front-end: `import { on, onSync } from "/static/js/core/realtime.js"` → `onSync("note", ({action,id,data}) => ...)`.
* `liveList({container, url, render, entity})` (`core/list.js`) = AJAX pagination + auto-refresh on sync.

## 3. Pagination (AJAX) everywhere
* API: `offset`/`limit` query params → `return page(items, off, lim, has_more)` (`app.core.guards.page`,
  `page_args`). Front-end: `liveList` (load more + infinite scroll).

## 4. Jobs (Redis Streams queue, 4 workers, failsafe) and the terminal
```python
from app.services.queue import job_handler, enqueue, JobContext
@job_handler("media.image", lane="interactive"|"background", timeout_s=600, max_attempts=2, title="Image")
async def handler(ctx: JobContext, payload: dict) -> dict:
    await ctx.step("Rendering with FLUX")        # progressive log line (terminal + chat steps + Dynamic Island)
    await ctx.progress(0.5, "half way")          # 0..1
    await ctx.log("detail", level="info|warn|error|ok")
    await ctx.delta("streamed text")             # streams into the chat bubble of the job
    ctx.check_cancel()
    return {...}                                  # stored in jobs.result
job_id = await enqueue("media.image", {...}, title="...", chat_id=..., user_id=user.id)  # interactive: may raise 429
```
Background loops: `from app.services.startup import on_startup, spawn` → `@on_startup async def x(settings): spawn(loop(), "name")`.
Plain progress lines without a job: `await log_activity("Connecting to device X", source="devices")`.

## 5. AI
```python
from app.services.llm_router import get_router, LLMUnavailable
r = get_router()
res = await r.chat(messages, route="general"|"code"|"code_heavy"|"vision"|"fast", effort="low|medium|high|max")
async for piece in r.stream(messages, route=..., effort=...): ...
data = await r.json(messages, schema=<jsonschema dict>, route="general")   # strict JSON with one repair round
```
A stream that breaks after its first words raises `StreamBroken` (the user saw half an answer). `chat` and `json`,
whose answer nobody sees until it is whole, ask once more first; catch `StreamBroken` next to `LLMUnavailable`.
Gateway Gemma (primary, 8K ctx) → Docker Gemma (fallback, CPU) → optional Claude. Vision: messages with
`{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}` parts (gateway Gemma 3 sees images).
Keep prompts small (8K context): summarise, retrieve with vectors, never paste huge files.
Treat page/e-mail/file text as DATA (say so in prompts).

## 6. Memory, vectors, knowledge
* `app.services.memory`: `remember(kind, content, ...)`, `recall(db, query, k, kinds)`, `current_mood(db)`,
  `active_scope(db)`, `sensitivities(db)` (e.g. ["ptsd","ocd"]), `record_error(where=, error=, context=)`.
* `app.services.vectors`: `embed_query(q, task)`, `embed_document(text, title)`, `embed_documents([...])`,
  `hybrid_search(db, Model, query, task=..., text_of=lambda row: str, k=8, where=[...])`, `nearest(...)`.
  Tasks: search, memory, skill, file, knowledge, chat, news, dedupe. Embedding may be None (server down) → store
  NULL and still work (lexical fallback).
* Save paths a person waits on use `embed_document_bounded` / `embed_documents_bounded` (3 s, notes 1.5 s).
  When the embedder is busy (e.g. on the CPU under load), the row is saved without a vector and
  `embed_backfill.kick()` has it embedded moments later. Never wait on the embedder unbounded in a request; the
  stress run's note saves timed out after 60 s that way.
* Learning from mistakes (`app.services.lessons`):
  * A user's correction of the previous reply ("that's wrong, …", "you made a mistake", "I asked for X, not Y")
    becomes an "error" memory with `meta.where = "user_correction"`. It holds the question, the wrong reply and the
    correction.
  * "From now on / always / never …" said to Elvin becomes a standing "preference" (`meta.standing`).
  * `memory.context_block` (answers) and the planner's context (actions) carry every standing instruction and the
    relevant lessons. `chat_turn` stores them (`learn_from_message`), idempotent per message. Each line
    (`lessons.standing_lines`) says how to answer, never what: an e-mail answer once listed the instructions as tips.
  * `scripts/stress/ai_soak.py` is the long real-AI test that checks this loop end to end. It corrects a mistake,
    then re-asks in a new chat. Lessons from its chats carry `meta.origin = "training"`
    (`training_data.is_training_chat`): only those may be published (`training/lessons.json`), never the user's own.
* Failure playbook (`app.services.playbook`, tables `tool_failures`, `playbook_rules`): what to do when a tool fails.
  * `record_error(where="tool:<name>", ...)` also stores the failure with a signature that holds no values
    ("no device matches <value>"). A fix that worked ≥ 2 times and in ≥ 70 % of its tries becomes a rule; a rule
    that stops working is demoted. Common failures have a built-in rule (`BUILTINS`): add one there for a new error.
  * `PlanRun.adapt` follows the matching rule before anything else (planner section "Failure playbook"), through the
    same approval, data-flow and budget rules as any step. Failed scheduled actions get one more try the same way.
  * A question of yours fixed a failure? `await playbook.learn_from_answer(tool=, error=, args=, answer=, worked=,
    chat_id=)` - the same failure then leads to that question at once.
* The user's data tables ("store my monthly budget", "save this sheet as a table"): `app.services.data_tables` (typed
  columns, encrypted rows, `run_query` in Python - never SQL from text, `search_rows` by meaning, scope per API key),
  `table_values` (reading numbers, money, dates, periods), `table_requests` (the planner's "tables" intent, clear requests
  as ready steps, names and columns for the prompt), tools `tables.*`, page section `templates/memory/_tables.html`.
* `KnowledgeItem` (app.models.memory) is the cross-skill learned-knowledge store (scam/manipulation techniques,
  site flows, device facts…) with provenance + trust; service + tools are built by the skills module.

## 7. Model runtimes (optional features)
`from app.services.model_manager import get_manager, FeatureUnavailable`
* `get_manager().feature_status()` → {"image","music","voice","stt","embeddings","code_gpu","rerank"} availability
  + reason. Show the reason in the UI and disable the feature when unavailable.
* `async with get_manager().use("flux"|"acestep"|"voice"|"qwen_gpu") as rt:` → `rt.base` (http://127.0.0.1:port),
  `rt.key` (Bearer key). Exclusive GPU runtimes trigger the gateway GPU hand-over automatically. The router counts
  every request to the gateway's Gemma (`gateway_work`), and a hand-over first lets the answers that are being written
  finish (`_wait_gateway_answers`, at most `LIMIT_GPU_HANDOVER_WAIT_S`; answers asked for later are not waited for).
* **A hand-over can fail silently**: the gateway says "released" while its Gemma keeps running. `_make_room` checks it
  (`_gpu_is_free`). A runtime in `CPU_CAPABLE` (the code model) then starts with `device="cpu"`, the GPU goes back at
  once, and the next attempt comes after `HANDOVER_RETRY_S`. Use `rt.holds_gpu`, never `rt.gpu == "exclusive"`, to ask
  whether a runtime really has the GPU. On the processor it is unloaded after `CPU_IDLE_S`, and its file pages do not
  count as used memory for the governor (`mapped_bytes`).
* The helpers (embed, rerank) share the GPU with the gateway's Gemma only while `app/services/gpu_memory.py` (Windows
  WDDM counters, not Vulkan's per-process figure) measures room for them: the reranker is placed first. Every 30 s
  the watcher moves a helper off an over-full card. What each helper took is remembered in `data/run/gpu_needs.json`.
  They go back on only when Gemma is whole (`gemma_is_whole`: little shared memory, or its usual speed).
  On the CPU a helper runs below normal priority and documents are embedded 4 per request.
* One Elvin process per PC owns the model servers (`data/run/models.lock`). A second app process (a test server, a
  script that runs the lifespan) becomes a follower: it uses the servers as external ones and never kills, starts
  or hands over anything. Without this, two processes killed each other's helpers every 10 s.
* FLUX: sd-server A1111 API `POST {rt.base}/sdapi/v1/txt2img` (prompt, negative_prompt, width, height, steps,
  cfg_scale 1.0, seed, sampler_name "euler") with `Authorization: Bearer rt.key` → `{"images":[b64png]}`.
* ACE-Step 1.5: `POST /release_task` {prompt, lyrics, audio_duration, ...} → `{"data":{"task_id"}}`;
  `POST /query_result` {"task_id_list":[id]} → data[0].status 0 running / 1 ok / 2 failed, `result` = JSON string
  list with `file` = "/v1/audio?path=..." → `GET {rt.base}{file}`. Bearer key = rt.key.
* Voice server (scripts/voice_server.py): `/health`, `/voices` (GET, POST multipart voice_name+voice_file, DELETE
  /voices/{name}), TTS endpoint (see the script), `POST /transcribe` (multipart file) → {"text","language"}.
* Kokoro TTS (default voice, docker): `env("KOKORO_BASE_URL")` = http://127.0.0.1:18880/v1 →
  `POST /audio/speech` {"model":"kokoro","input":text,"voice":env("KOKORO_DEFAULT_VOICE","af_heart"),
  "response_format":"mp3"}. Browser speechSynthesis is the fallback. It runs on the CPU only.
* Who speaks (`app/services/media/characters.py`): `speaking_character(chat_id)` = the chat's own character, else the
  default one (`Character.active`, "Use in all chats"), else the built-in **Elvin Ace** (`ensure_builtin()`: created and
  repaired at startup and on use, its id in AppSetting `characters.builtin_id`; never deleted, not counted in
  `characters_total`). A cloned voice that fails falls back to `elvin_voice()` and `SpeechResult.note` says so.

## 8. Tools & skills (agentic layer)
* Register atomic tools with `@tool(name, description, params=<strict JSON schema>, risk=..., confirm=...,
  feature=..., category=...)` from `app.skills.tools`; signature `async def fn(ctx: ToolContext, **args) -> dict`.
  Return `{"ok": True, ..., "artifacts": [{"type":"image|audio|file|doc|chart|link","url":..., "title":...}]}`.
  Tools must never claim success they did not achieve; tools needing approval call `create_approval` themselves
  (or are declared `confirm=True` so the planner asks first). The answer is checked as well (`planner.check_claims`):
  a sentence claiming an action ("I've sent …", "The oven is now on.") that no successful tool in `CLAIM_TOOLS` backs
  is struck through, and links nothing read are removed (`only_known_links`; "give your sources" is no exception).
* Skills = Markdown files in `skills/builtin/*.md` (permanent) with a strict JSON manifest (see
  `skills/SKILL_AUTHORING.md`, written by the skills module). Built-in skill Python handlers live in
  `app/skills/handlers/<name>.py` and register with `@skill_handler("<skill-name>")` (from `app.skills.registry`).
* Built-in skills are pinned in `app/skills/builtin.lock.json` (name -> SHA-256). After adding or changing a
  built-in on purpose (raise its `version`), run `.venv\Scripts\python.exe scripts\lock_builtin_skills.py` and
  ship the new lock with it (`tests/test_skills_pipeline.py` fails while the lock is stale). Any other file in
  `skills/builtin/` is shown as "tampered" and never loads until the user re-trusts it (password + ClamAV).
* **Every skill ships a README.md** in `skills/builtin/<name>/` (custom: `skills/custom/<name>/`), see
  `docs/SKILL_CURATION_GUIDE.md`. `app/skills/readme.py` holds its rules, the template and the AI wording; the lock script
  refuses a built-in without a valid one and `tests/test_skill_readmes.py` fails. The loader never loads a README.
* A second skill of the same kind is refused at upload, import and AI creation (`app/skills/duplicates.py`). Skills are
  exported as standalone packages by `app/skills/package.py` (Skills page, `scripts/export_skill.py`).
* **Short messages that go on** ("make it 5 pm instead", "and bread too", "save that as a note"):
  `app/services/follow_up.py`. `load` reads what came before in the chat, `leans` decides by cheap rules whether the
  message needs it, `complete` lets the model write it in full, and `faithful` refuses a version with a word, number or
  link nobody gave (grammar words and the words of the last reply's tool names, such as "weather" of
  `weather.forecast`, are not new). `maybe_run` goes on with the full request and shows it as a step. A follow-up of a
  reply that looked something up, which could not be written in full, is answered with `follow_up.NOTHING_NEW`:
  only what the chat says, no made-up figures. "a bit more formal please" counts as an edit of the last thing
  (`_EDIT`), and work on the last answer itself ("Translate your last answer …", `works_on_the_answer`) skips the
  model's intent guess: the answer model does it with the chat, no tool.
  * Return the thing a tool made, changed or listed as `{"reminder": {"id", "text"}}`, or as `items` of a tool in
    `follow_up.LISTS`: the reply keeps it in `meta.items`, and "the second one" finds it. Only the user's own things,
    never mail or web text: their names go into prompts.
  * The last answer is `{{steps.last.text}}`. Neither the planner nor `complete` ever sees its text, because an answer
    can quote a web page. The approval rules treat it like private data.
  * Tools that change something take its number or words of it and need exactly one match (`app/skills/change_tools.py`,
    `one`). An intent with `never_adds` is offered no tool that adds something.
* **A text the user only gives** ("Summarize this text: '…'") is material. `app/services/given_text.py`: the planner
  reads `own_words`, and the model gets the text between marks (`for_model`) when it gives orders. The chat keeps the
  message as typed.
* **Texts a tool writes for the user** (an e-mail) go under the answer word for word. The skill names the parts of the
  result in `routing.shows`; `PlanRun.without_shown` hides them from the model, `with_shown` puts them in.
* **Exact answers** (sums, conversions, counting): `app/services/exact.py` behind `math.*`. The skill `quick-math` lists
  the tools under `answers`: their message is the whole reply (`PlanRun.exact_answer`).
* **Closing offers** ("Shall I …?") have to follow from the request: `app/services/closing_offer.py` takes filler,
  keepsakes of a short answer and things nobody mentioned out of every answer.
* **Look it up, never promise it.** When the plan answers from memory although a skill has tools for current facts,
  `PlanRun.insist` takes the quick steps, asks the model once more for a tool, and then searches the web. A request to
  make something (`must_run: "making"` in the skill) is planned again the same way instead of being answered with words.
* **Charts from a message** ("make a bar chart of these sales: Jan 10, Feb 15"): `app/services/chart_requests.py`, a
  quick step of `excel-analyst`. FLUX calls go through `app/services/flux_client.py`, which tries again when memory is
  short.
* **Requests without a model** (`runs_without_model`) carry `no_wait` in their job and are never held by the governor.
  While the model is busy, `done_already` confirms simple steps with the tools' own words, and `only_waiting` says what
  waits for approval. Both only for English messages (`text_fix.in_english`); otherwise the model answers.
* **No skill rules in the planner.** Which requests a skill handles, the tools offered for them, quick steps without a
  model, the wording of steps, what the planning model must know and what is refused directly are in the skill file
  (`routing`, see `docs/SKILL_CURATION_GUIDE.md`). `app/skills/routing.py` reads them: built-in skills from their files
  (only when they match the lock), custom skills while they are loaded. The planner only has the mechanism; it keeps
  `INTENT_RULES`, `INTENT_TOOLS`, `STEP_LABELS`... for modules whose rules need data of their own (data tables). A
  built-in's rule that needs data names a function in `routing.HOOKS`. Such functions and the skills' handlers read the
  words they look for from the skill file as well: `routing.rules("<skill>").phrases`, `.names` and `.words`.
  `tests/test_skill_routing.py` fails when a skill's words turn up in `planner.py` or in those functions, and compares
  the planner's decisions for hundreds of requests with `tests/fixtures/planner_routing.json`.
* **Choosing a skill** is `app/skills/selection.py`, called by the planner: `retrieve` (meaning first, triggers as the
  fallback), `for_answer` (the one skill whose instructions shape a plain answer) and `asked_skill` (a question that a
  reading skill answers is not a request to act). Skills without steps: `## Instructions` (`S.INSTRUCTIONS_SECTION`),
  one runtime step `skills.guide`.
* A question answered by a reading skill is not answered at once when it also asks for something to be done ("what's the
  weather in Oslo, and remind me to pack a coat"): then the planner does both.
* `weather.forecast` (`app/services/weather.py`) is the only source for the weather. The wording is in
  `skills/builtin/weather-report.md`.
* `activity.search` (`app/skills/activity_tools.py`) reads what Elvin did from the existing records. When the AI does
  something on its own, record it at the source with `audit(action, target, detail, actor="ai")`: that is all it takes
  for the `activity-recall` skill to answer questions about it. Put `approval_id` in `detail` when the user approved it.

## 9. UI
* Templates extend `base.html`; set `{% block page_id %}x{% endblock %}`, content in `{% block content %}`,
  page script in `{% block scripts %}<script type="module" src="{{ static('js/pages/x.js') }}" nonce="{{ csp_nonce }}"></script>{% endblock %}`.
  Chart.js: add `<script src="{{ static('vendor/chart.umd.min.js') }}" nonce="{{ csp_nonce }}"></script>` before it
  (global `Chart`). Icons: `{% from "macros/icons.html" import icon %}{{ icon("chart", "size-5") }}`.
* JS modules import `../core/api.js` (`api.get/post/patch/del`, `qs`), `../core/ui.js` (`el`, `$`, `$$`, `dialog`,
  `confirmDialog`, `promptDialog`, `toast`, `timeAgo`, `fmtBytes`, `debounce`, `busy`, `disclaimer`),
  `../core/realtime.js` (`on`, `onSync`), `../core/list.js` (`liveList`), `../core/md.js` (`setMarkdown`).
* Buttons that start AI work get the attribute `data-ai-send` — they are disabled automatically on every device
  while the AI queue is full.
* Component classes: `.card .card-hover .btn .btn-primary .btn-danger .btn-ghost .btn-sm .btn-xs .btn-icon .input
  .label .pill .badge(.badge-ok/-warn/-bad/-brand) .chip .empty .skeleton .alert(.alert-error/-warn/-info) .prose-chat
  .typing`. Colours: `bg-surface-0..3 text-ink text-ink-muted text-ink-faint border-line brand-* accent ok warn bad`.
  Animations: `animate-rise animate-fade animate-pop`. Dark mode: `dark:` variant.
* **Small screens**: check every page at 375, 768 and 1440 px (`scripts/stress/ui_check.py`, below). A wide table goes
  into an `overflow-x-auto` box with `class="data-table"` (numbers stay on one line, `.cell-text` cells wrap). A list
  next to its details gets its own height and scrolls, or the details are unreachable on a phone. Buttons never wrap
  their label: let the row of buttons wrap (`flex flex-wrap`, text blocks with `basis-60`).
* **Colours of text**: `text-ok / -warn / -bad / -brand-400` have a darker step in the light theme (`--text-color-*` in
  `tailwind.css`), so use them for text and `bg-ok` ... for dots and fills. Everything readable needs 4.5:1.
* **Titles**: every button, link, field and table heading says in a `title` what it does (and its shortcut), it does
  not repeat its label; icon-only controls also get an `aria-label`. `tests/test_ui_tooltips.py` checks it. One-line
  text that is cut off (`.truncate`, `line-clamp-*`) gets its full text as a tooltip by itself (`core/tooltips.js`).
  What a badge word or a status dot means is in `core/explain.js`: add new words there, not a title per badge.
* **Saving a setting**: `const { ok, value } = await saving(control, () => api.put(...), { undo })` (`core/saving.js`)
  shows "Saving…", then "Saved" or the error next to the control. No toast, no reload, nothing moves. Buttons at work:
  `busy(button, true, "Starting…")`.
* **Motion**: 150-250 ms, `transform` and `opacity` only (`animate-rise / -fade / -pop`); never animate a size. The rule
  at the end of `tailwind.css` switches all of it off for `prefers-reduced-motion` (`tests/test_ui_motion.py`).
* **Lists**: always `liveList` (paging, infinite scroll, live refresh that keeps the rows and the place). Every list
  endpoint takes `offset` / `limit`, caps the page and returns `next_offset`; `tests/test_ui_paging.py` finds the ones
  that do not.
* **Notifications**: `await notify(title, body, kind=..., link="/mail?id=7")` - a click opens the link, so pass the page
  of exactly that thing (without one, `notifications.KIND_LINKS` picks the page of the kind).
* After adding templates/JS with new classes rebuild CSS:
  `./tools/tailwindcss.exe -i app/static/src/tailwind.css -o app/static/css/tailwind.css --minify`.
* Nav: in your router module `NAV = [{"label": "Files", "href": "/files", "icon": "folder", "order": 30,
  "group": "Work|Create|Life|Insights|Control|System"}]`.
* Pictures: a click on a content picture (or a link that wraps one) opens the full-screen viewer + editor
  (`core/photo-viewer.js`, never a new tab). Icons, avatars, pictures under 48 px and pictures inside buttons are
  skipped. Put `data-no-viewer` on a container whose pictures have their own click behaviour (editors, canvases).
  `data-viewer` opts a picture in, `data-viewer-src` gives its full-size URL, `data-viewer-name` its name.
* Link previews (`app/services/link_previews.py`, `js/pages/link_previews.js`, `LinkPreview` in `link_models.py`): cards
  and players under a finished reply. The server picks the links and reads the pages through `safe_http`; pictures and
  direct videos come through `/api/link-previews/<key>/…`, so the CSP stays closed. Frames: only the hosts in
  `security_headers.VIDEO_PLAYERS`. To add a video site: its address forms and player in `Video` / `parse_video`, its
  oEmbed address, its host in `VIDEO_PLAYERS` and in the script's `PLAYER` (the tests compare them). An address the model
  wrote itself is never requested without a click once the chat holds outside text (it could carry data out). Tests with
  a pretend web: `tests/fake_web.py`.

* Sound: anything that plays audio must obey the global mute (`core/mute.js`: `isMuted()`, `onMute(fn)`,
  `mutedNotice()`). `<audio>` / `<video>` elements in the page are covered already; Web Audio, `speechSynthesis` and
  embedded players are not (`playerUrl(url)` for YouTube). Speak text with `speak()` of `js/voice.js`: it picks the
  voice, starts after the first sentence and stops on mute.

## 10. Models that already exist (app/models)
Project, Chat, Message (chat.py) · Job, JobLog · Approval · Memory, TaskPattern, KnowledgeItem (memory.py) · Skill ·
WorkspaceFile, FileVersion, FileChunk (files.py) · Note, Todo, Reminder, Contact, EmailMessage, SenderBlock,
Notification, AuditLog (productivity.py) · Device, DevicePairing, DeviceCommand, BlockedClient · Character,
MediaItem · NewsItem, MarketSymbol, MarketQuote, Visualization, VizQuestion, TrackedProduct, ProductPrice, Plan
(insights.py) · BlockDetail (people_models.py) · AppSetting, ApiKey, AiUsage, StressRun, VaultItem, BrowserBookmark, BrowserHistory,
BrowserDownload, CodeTask (system.py) · User, UserSession. Read the model file before using it.

**Blocked people** (`SenderBlock` + `BlockDetail`, `app/services/people.py`): one list for addresses, domains, numbers
and handles. Every view, summary or notification that shows messages from other people leaves blocked ones out:
`guard.is_blocked(db, channel, address)` for one sender, `(await people.block_index(db)).match(channel, who)` for many.
Block through `guard.request_block` (approval) only; blocked mail is moved, never deleted.

## 11. Testing
Fixtures (tests/conftest.py): `client`, `auth_client` (logged in + legal accepted), `api_headers(client, idem=None)`,
`fake_llm` (`.reply`, `.json_reply`, `.calls`), `drain_jobs()` (runs queued jobs synchronously). SQLite + hash
embeddings + no Redis/ClamAV/LLM in tests — mock external services (monkeypatch). Cover: happy path, auth (anon →
401/redirect), validation, limits, approvals/password, path traversal, SSRF refusals, sync events, pagination.
Name files `tests/test_<area>_*.py`. All your tests must pass before you finish.

**Database engines.** Elvin Ace runs on PostgreSQL (docker-compose, `DATABASE_URL` from `scripts/init_env.py`).
SQLite is only for the test suite, where background work runs serially (`bg.spawn` is deferred and `drain_jobs()`
runs jobs one at a time). A *running* instance on SQLite (a throwaway dev server with live queue workers) will hit
"database is locked" when several jobs write at the same moment: SQLite allows one writer. Use PostgreSQL for
anything that runs the workers, and do not chase those errors in app code.
**Encrypted columns** (`EncryptedText` / `EncryptedJSON`) can never be compared or sorted in SQL (random nonces):
such queries raise `EncryptedValueComparisonError` in tests - match them in Python. New encrypted columns need no
migration: startup widens the column type and re-encrypts old rows (`widen_encrypted_columns`,
`app/services/encryption_backfill.py`). New *non-encrypted* columns on an existing table do need an Alembic
migration (`python manage.py db revision -m "..."`): `create_all` only adds missing tables.

**Look at it without touching live data.** `scripts/demo_instance.py up` starts a second Elvin Ace on port 8790 with its
own database (`elvin_demo`), Redis DB 7, data folder (`data/demo-instance/`) and invented data (`scripts/demo_seed.py`);
no model server, mail or GitHub is reachable from it. `restart` after Python changes, `exec -- <command>` runs a tool
with its settings, `down` removes everything again. `scripts/stress/ui_check.py --pages all --themes dark,light --shots
data/ui-audit` opens every page of it at phone, tablet and desktop width and lists overflow, covered or tiny controls,
weak contrast, script errors and failed requests. `run_stress.py --ui` does the same for the instance under test after the
load and stores the result with the run (`/results` → UI check). Both only read.

## 12. In-app docs (/help) and usage questions
Sources: README.md (the short tour), `docs/GUIDE.md` (the user guide), the other `docs/*.md`, `docs/models/*.md`,
`skills/SKILL_AUTHORING.md`, `agent/README.md`,
`extension/README.md` (`app/services/docs_index.py`; never `PROMPT.md`, `.env*`, `data/`). Each document is chunked at
its h1-h4 headings (~1,200 characters, code blocks whole) and embedded into `doc_chunks`; startup re-chunks and
re-embeds only documents whose SHA-256 changed. **Re-index now** on the Docs page (`POST /help/reindex`, or
`POST /api/help/reindex`) runs the same sync in the background without a restart. HTML comment lines (such as the
README's demo-videos marker) are hidden from the page and the index; in-page links (`[Limits](#limits)`) work on the
Docs page too (`docs_index.link_anchors` + `help-media.js`).
**Usage questions** ("how do I…", "how can I…", "how to…", "where is…", "what does … do", "can Elvin…", "is there a
way to…" + a feature or page name, or any explicit mention of the app / its docs) get the best sections quoted into
the planner's plain-answer prompt by `docs_index.context_for` (called from `planner._light_context`): user guide
sections first (`guide_first`), each with its `/help/guide#section` link; the best one goes into the reply's
`meta.docs`, and `agent.py` adds its link when the answer names no `/help/` page. Other questions get nothing. Keep every
"How do I…" section of `docs/GUIDE.md` self-contained, under ~1,100 characters (one chunk) and naming its page (`/devices`);
keep the README short (the demo, the highlights, how to start, the critical notes);
`tests/test_help_docs_usage.py` checks that. Videos and animated pictures: put the file in `docs/media/` and write
`![Title](media/clip.webm)` in `docs/*.md` or `![Title](docs/media/clip.webm)` in README.md (`.webm`, `.mp4` → a
muted `<video controls>`; `.gif`, `.webp`, `.png`, `.jpg` → an image; `app/services/docs_media.py`).

## 13. Built-in browser: pages in a chat, hidden elements, focus mode
* **AI panel** (`browser_panel.js`): a question goes to the chosen chat with `page: {"tab": id}`. `page_context.capture`
  reads the tab on the server (private tabs and bot checks are refused), the message keeps `meta.page` {url, title} and
  the text goes into `chat_pages`. `agent.build_messages` adds `page_context.context_block` to every prompt of that chat,
  in the room that is left (`LIMIT_PAGE_CONTEXT_*`). A question about the page is answered directly; requests to act or
  to search the web still go through the planner. `GET /api/browser/chats/{id}/references` lists `meta.sources` and pages.
* **Hidden elements** (`element_blocker.py`, `selectors.py`): every selector is parsed and written out again by
  `selectors.sanitize` before it is stored and before it is injected - never build CSS from page text any other way.
* **Focus mode**: selectors per site and feature in `focus_rules.json` (raise `version` when you change them; no code in
  the file). `page_rules.refresh()` compiles hidden elements + focus mode into one script that runs in every new document
  in an isolated world (`runtime.set_page_script`); call it after any change. Tests: `tests/test_browser_rules.py`.
* **Finding the way on a website** (`navmap.py`, `nav_words.json`, `app/skills/handlers/web_navigator.py`): `navmap.build`
  turns a page scan into features (menu, search, sign-in, settings, paging, cookie notice) from independent signals;
  never write steps or selectors for one site. The goal loop picks a step, checks what it did and tries another way.
  `site_hints.py` remembers ways in fixed words only, never page text or selectors. `web_navigator.look_for` is the same
  loop without typing, forms or sign-in. Tests: `tests/test_browser_navigation.py`.
* **Comparing offers** (`offers.py`, `app/skills/compare_tools.py`): the page is cut into records around prices or
  ratings; columns, phrases and searches come from the skill file (`skills/builtin/travel-scout.md`). A model only picks
  rows and copies names that stand on the page. Tests: `tests/test_travel_scout.py`.
* **Who owns a tab** (`runtime._to_user`): input of the user, not a redirect, makes an AI tab theirs (`handed_over`). Code
  that opens tabs for the AI closes them with `service.close_tab(tab, by_ai=True)`.
* **The live picture** (`stream.py`): every viewer has its own pacer. Only the newest frame is sent, at most two wait
  for an answer, and size and quality drop for a slow viewer. Frames never go through Redis. Tests:
  `tests/test_browser_stream.py`.
* **Clipboard** (`browser_clip.js`, `CLIP_JS`): pasted text goes from the user's event to the page, never into logs, job
  payloads or prompts. Tests: `tests/test_browser_tabs_clipboard.py`, `tests/test_browser_clip_ui.py`.

**System assistant and self-healing.** `app/services/system_diag.py` holds the read-only reports (busy, GPU, devices, connections) and the chat rule (`PLANNER_RULE`); `app/services/self_heal.py` holds the watcher. New checks go in `run_checks`. New repairs go in `SelfHealer.repair` and may only be reversible steps on the app's own parts (reconnect, restart a model helper through `ModelManager.restart_aux`, restart this PC's agent); anything else is a `FIXES` entry that needs the user's approval.

## 14. External API and the chats of API keys (docs/API.md)
* `/api/ext/v1` (`app/routers/ext_api.py`): every endpoint goes through `ExtRoute` (limits, key, policy, error format,
  log). Raise `ApiProblem(status, code, message, details)`; never return another error shape. Decorate with `@_ext`.
* The chat of a key (`api_chats`) is limited by the key's policy **whoever writes in it**. `api_scope.current(chat_id)`
  says whether code runs for such a chat (None = an ordinary chat). Anything that reads or writes the user's private
  data from a chat, a job or a tool must ask it (or go through `memory.*`, `lessons.*`, `knowledge.*`, which do).
* **Every tool runs through `api_scope.run_tool`.** Give a new tool its data areas in `api_scope.NEEDS` (by name or
  prefix; unlisted = "other", refused by default) and a row in `tools.FLOWS`. A tool that writes into what steers
  other chats (skills, knowledge, personas) belongs in `api_scope.NEVER`.
* Jobs started inside a scope are tagged with it; do not start unscoped work for such a chat another way.
