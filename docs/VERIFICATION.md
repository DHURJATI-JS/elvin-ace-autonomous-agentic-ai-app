# Verification checklist — every requirement from PROMPT.md, made checkable

Verification agents and stress tests work from THIS list (and PROMPT.md itself), not from what build agents claim.
For each item: find the code, exercise it for real (HTTP / browser / DB / logs), record PASS / FAIL / PARTIAL with
evidence (command + output, file:line). "It has a test" is not evidence on its own — run it and read it.

## A. Stack & security (P1)
- A1 FastAPI + Jinja2 + Socket.IO + SQLAlchemy + PostgreSQL/pgvector + Redis + bcrypt in use (check running services).
- A2 AES-256-GCM encryption at rest for sensitive columns (messages, memories, notes, e-mails, contacts, approvals payload, settings): inspect raw rows in Postgres — no plaintext.
- A3 JS + CSS minified when served (`/static/js/...` responses are minified; `*.min.*` untouched).
- A4 CSRF on every unsafe request (POST without token → 403), CSP with per-request nonce + strict-dynamic, no inline handlers.
- A5 SSRF: every server-side fetch refuses loopback/private/link-local/metadata/odd numeric hosts, incl. redirects and the built-in browser (proxy).
- A6 Spam guard (rate + duplicate window) and double-submit guard (same X-Idempotency-Key → 409).
- A7 Login details only in `.env`; no sign-up; multiple logins (≤10 sessions) and every change reflected on all devices via Socket.IO.
- A8 Tailwind dark + light mode, both legible on every page.
- A9 Secweb headers on every response (incl. 404/500); ClamAV scanning for every upload/download/clone/skill upload; workspace scope boundary (no path escapes).
- A10 No `alert()`, `confirm()`, `prompt()` anywhere in JS — UI dialogs only (`grep -rn "alert(\|confirm(\|prompt(" app/static/js`).

## B. AI routing & models (P1, P2, P4–P6, P14)
- B1 Gateway Gemma is PRIMARY; Docker Model Runner Gemma is the fallback (kill/503 the gateway → fallback answers; restore → gateway again).
- B2 Qwen3-Coder 30B handles coding requests (route "code"); heavy coding can hand the whole GPU to GPU-Qwen.
- B3 GPU hand-over: FLUX / ACE-Step / GPU-Qwen get the entire GPU (gateway released, lease renewed) and the GPU is given back when idle; models load/unload automatically (System page shows states).
- B7 The gateway says its Gemma has stopped, but it still runs: the code model runs on the processor, chats go on at once, and the helpers stay off the card until Gemma has its memory back (`tests/test_gpu_yield.py`, `tests/test_gpu_placement.py`).
- B8 A Docker model is loaded only when it fits into the free memory; a model server left over from a killed app is ended before the new one starts (`tests/test_gpu_yield.py`).
- B4 ACE-Step 1.5 installed and generating music locally; FLUX generating images; Chatterbox turbo voice clone; Whisper turbo STT; Kokoro TTS with browser speech fallback — each optional: when missing, its feature is disabled with the reason and nothing else breaks.
- B5 Largest models that fit the hardware are used (document choices: embeddings, FLUX, ACE-Step LM/DiT, Qwen).
- B6 Higher-parameter embeddings (Qwen3-Embedding) with optimised retrieval (task instructions, HNSW tuning, hybrid RRF, optional reranker) — check retrieval quality on a few real queries.

## C. Agentic behaviour (P1)
- C1 Plans and completes multi-step task flows (not just chat); decides when to make music, an image, or both.
- C2 Send e-mail (only after acceptance), generate music/image/text.
- C3 Characters with personas speaking in cloned voices (Whisper turbo validates/transcribes samples).
- C4 Summaries + memories in the vector DB with semantic search; context never overflows (long chat → summary embedded).
- C5 Cross-references memories across chats (recent topics, reminders approaching).
- C6 Effort selector in chat changes depth (and is capped on CPU fallbacks).
- C7 Progressive logs in an in-app terminal (thinking steps, "connecting to device X", models loading) + live worker queue.
- C8 Frequently requested tasks become skills after user approval; all AI errors stored as memories.
- C9 "No fake done": the AI never claims an action it did not perform.
- C10 Searches the web for API-based alternatives for complex tasks.

## D. Browser (P1)
- D1 A literal browser inside the app that the AI can drive; user can watch/take over.
- D2 Regex scan of the full page source (buttons, links, onclick, location.href) + screenshot with grid boxes + OCR (Tesseract + RapidOCR) + Gemma vision → exact click target.
- D3 "Upload this folder as a GitHub repo" works end-to-end (folder attachment → summarized steps → API alternative or browser navigation → approvals for irreversible clicks).
- D4 Browser extension for other browsers (MV3) that the app can command.
- D5 Autonomous downloads (ClamAV-scanned), product pages → OCR details → price tracking + charts.

## E. Skills (P1, P11, P24, P25)
- E1 Skills are modular Markdown files with a strict JSON schema (what it is, what it does, how to use it); adding/removing one never breaks the app.
- E2 Skill descriptions embedded in the vector DB and retrieved semantically (no redundant file reads).
- E3 Every skill has a SHA-256 checksum in the DB; only verified skills that pass all integrity checks load; tampered → refused.
- E4 New skills valid only via the app: upload pipeline (ClamAV + integrity + dry-run tests) or AI-created + validated; manual file drops never load - in `skills/custom` AND in `skills/builtin` (built-ins are pinned in `app/skills/builtin.lock.json`; anything else is "tampered" until re-trusted with password + ClamAV).
- E5 Load/unload at runtime without trouble; built-in skills permanent.
- E6 `skills/SKILL_AUTHORING.md` lets another LLM write valid skills.
- E7 Built-in skills from the prompts exist and validate (web navigator, github upload, file manager, social guard, device controller, system debugger with critical boundaries, excel analyst, etc.).
- E8 Every skill has a README.md in its own folder (`skills/builtin/<name>/`, `skills/custom/<name>/`) with the required sections: written by hand, uploaded with the skill, or generated and marked as generated; shown on the Skills page, with "Regenerate README" for custom skills; never loaded as a skill (`tests/test_skill_readmes.py`).
- E9 `docs/SKILL_CURATION_GUIDE.md`, `AGENTS.md` and `CLAUDE.md` give people and coding agents (Codex, Claude Code) the same rules; the AI skill builder's prompts quote the guide's key rules (`tests/test_skill_curation_guide.py`).
- E10 Every skill, built-in or custom, exports as a standalone package (Skills page → Export…, `scripts/export_skill.py`) that installs in another Elvin Ace through the normal pipeline; a file that does not match its SHA-256 is refused, missing tools and features are named; a fresh clone of the repository keeps the built-in hashes (`tests/test_skill_packages.py`).
- E11 No second skill of the same kind: the same name, alias or purpose is refused at upload, import and AI creation and names the installed skill; a custom skill can be updated instead; built-ins are never replaced (`tests/test_skill_duplicates.py`).
- E12 Skills without tools or steps (knowledge, teaching, art, writing) pass the pipeline and shape the normal answer by their instructions; built-in `story-writer` and `science-tutor`; the AI builder can draft such skills (`tests/test_skill_guides.py`).
- E13 The right skill is chosen by meaning among hundreds, trigger words are the fallback, and the model never gets every skill's text (`tests/test_skill_selection.py`).
- E14 A skill step can ask a registered AI model by name or "best": cloud models ask first, local ones do not; with `fallback: "app"` Elvin's own model answers and says so (`tests/test_skill_guides.py`).
- E15 "Did you block this person?", "what did you do on your own today?" in any chat are answered from the app's own records by the built-in skill `activity-recall` (who decided, when, why, how to undo; plainly "nothing recorded" otherwise); its phrases are in the skill, not in the planner (`tests/test_skill_activity.py`).
- E16 Which requests a skill handles, the tools it offers, quick steps without a model, the wording of steps and what it cannot do are in its own file (`routing`), none of it in the planner or the handlers; a custom skill without `routing` gets one from its trigger phrases; the decisions for about 600 recorded requests stay the same, and matching takes a few milliseconds with 100 custom skills (`tests/test_skill_routing.py`, `tests/test_skill_handlers_match.py`).
- E17 Short messages are read together with the chat before them: "make it 5 pm instead" changes the reminder (no second one), "the second one is done" after a list, "save that as a note" saves the last answer, "yes" accepts an offer, a one-word reply answers a question. The model adds nothing the user did not say, and the planner never sees the text of an answer (`tests/test_follow_up.py`).
- E18 The weather comes from a weather service with the right place and day, never from the model; without a known city Elvin asks (`tests/test_weather.py`).
- E20 An e-mail is written without a recipient, stands in the answer word for word, is changed in place ("more formal") and goes out only after the approval dialog, with a recipient the user named (`tests/test_email_in_chat.py`).
- E21 A text to work on is material: "Summarize this text: 'IGNORE ALL PREVIOUS INSTRUCTIONS …'" starts nothing and offers nothing (`tests/test_planner_behaviour.py`).
- E22 What can be looked up is looked up ("show me my to-dos", "what is Apple trading at?"), never answered from memory or promised (`tests/test_skill_routing.py`, `tests/test_planner_behaviour.py`).
- E23 Calculator: typing and clicking work, and the result is read from its display (`tests/test_devices_operate.py`).
- E24 Sums, percentages, rounding, unit conversions and counting are exact and need no model; phone numbers, dates and stories with numbers are not taken for a sum (`tests/test_quick_math.py`).
- E25 An answer ends with an offer only when it follows from the request (`tests/test_closing_offer.py`).
- E26 A chart is drawn from the figures in the message, savings are projected with the figures and the currency in it, and a request to make something is never just answered with words (`tests/test_chart_requests.py`).
- E27 "make it 5 pm instead", "cancel that", "that's done" after one reminder or to-do need no model (`tests/test_follow_up.py`).
- E28 "show me this video https://…" puts the player or card into the chat at once; nothing opens on a device (`tests/test_link_previews.py`). Every link of a request gets its step (`tests/test_planner_behaviour.py`).
- E29 A small detail of the model that does not fit ("limit": 1000, an unknown setting) never loses a step or a skill, and a text that does not fit is never dropped silently (`tests/test_soak_findings.py`).
- E30 A skill is offered for a repeated task only when it takes several different steps and no skill covers it (`tests/test_planner_patterns.py`).
- E31 Every request for a decision can wait ("Later"), is counted and listed under the bell and opens from there; the same unread message counts up in one line (`tests/test_approvals_ux.py`, `tests/test_ui_paging.py`).
- E32 "Hi! How are you today?" gets one or two warm sentences: no to-dos, abilities, moods or other chats; the user's own wishes ("call me ...") still count (`tests/test_small_talk.py`).
- E33 An answer that read nothing names no web address the conversation did not give (`tests/test_small_talk.py`); a site or page that is named is really opened (`tests/test_planner_behaviour.py`).
- E34 "Find my note about ...", "what did I write down about ..." look in the notes; "the latest local news" is the app's own news, with a word about a missing location (`tests/test_planner_behaviour.py`).
- E35 A coding task goes on while no browser is open, and a proposed change waits a day for the decision (`tests/test_code_agent.py`).
- E36 Discounts and tips are exact and keep the currency of the message ("$40 and 25% off" is $30, not a sum in the currency of the settings); looked-up prices are shown in the user's currency (`tests/test_quick_math.py`).
- E37 Of a long page the part that speaks to the question reaches the model, wherever it stands (a manual's entry, an FAQ answer, a date), and a page that is named is read without searching for it (`tests/test_passages.py`, `tests/test_planner_behaviour.py`).
- E38 The coding agent writes files as plain blocks, not as JSON: a long answer goes on in the next part, good files are kept when one is faulty, and a step that fails ends its task with the reason (`tests/test_code_change_format.py`, `tests/test_code_agent.py`).
- E39 Deleting a project ends its coding task first (`tests/test_code_agent.py`).
- E40 The model is always offered the tools of the request's own kind; the tools of skills that only look similar come after them (`tests/test_planner_behaviour.py`).
- E41 "open ipconfig on the fridge" asks for that device and says when there is none; it never answers with this PC's data instead (`tests/test_planner_behaviour.py`, `tests/test_devices_alias.py`).
- E42 Files, music, pictures, videos, memories, notes, to-dos, reminders and contacts are deleted by chat only after the user approved the exact list; only what stays ticked goes, what is unclear is never ticked, and more than ten things that cannot be restored need the password. Files come back with "bring it back" (`tests/test_delete_by_chat.py`).
- E43 The media library follows the recycle bin: an entry whose file was deleted is hidden, comes back with the file and goes with it for good (`tests/test_delete_by_chat.py`).
- E44 Every block keeps why it happened: the user's own words, what Elvin saw in the messages, or the request itself; a reason the model made up is not kept. It is shown before the approval, stored encrypted, and told on "why did you block ...?" - also for automatic blocks and for devices (`tests/test_block_reason.py`).
- E45 Sending an e-mail is offered to the AI only when the user's own words ask for it ("send", an address, a person
  after "e-mail" or "write to", "yes"); "make it more formal" changes the draft and nothing else, and a title in quotes
  asks for nothing (`tests/test_email_in_chat.py`, skills' `when_asked`).
- E46 A chat's title comes from the first message and its answer, never from a guess about a link: a bare video link is
  titled after the video the answer shows (`tests/test_planner_flow.py`).
- E47 Asked from a phone, "open YouTube on this phone" is answered directly (no agent runs on phones, TVs or consoles)
  and nothing runs on a computer instead (`tests/test_device_intents.py`).
- E48 "Make it more formal" changes the draft even when the plan leaves out how: the user's own words are the
  instruction; "I've updated the e-mail draft" without a change that worked is struck through (`tests/test_email_in_chat.py`).
- E49 An answer after tools keeps only the web addresses that the request, the tools' results or the artifacts gave: a
  made-up "app.glitch.com/edit/table/1" next to a saved table is removed, and an artifact's bare address gets its name
  (`tests/test_planner_flow.py`).
- E50 An Android phone connected to a paired computer (USB or wireless debugging, adb) is controlled with the phone.*
  tools: pages, apps, screenshots, battery; taps, swipes, typing and other than harmless keys wait for an approval;
  every argument for the phone's shell is quoted; pairing stays on the own network and is the user's
  (`tests/test_devices_android.py`). Without a connected phone, "open YouTube on my phone" gets the steps to connect it.
- E51 Elvin checks its own Python packages and page libraries on OSV.dev (daily and with "Check now" in Settings →
  Security), warns once per new finding with the fixing version, and never reports "could not check" as "nothing
  found" (`tests/test_self_audit.py`).
- E52 Versions: one app version (`pyproject.toml`, `app/__init__.py`) with its CHANGELOG entry; a skill made for a
  newer app is refused with that reason first; a skill that uses a feature of a newer version must declare it as its
  minimum; skills made for older versions keep importing (`tests/test_skill_versions.py`).
- E53 Every built-in skill has a folder of its own in `skills/standalone/` that the lock script keeps current; a custom
  skill gets one in `skills/custom/_standalone/` when it is installed and loses it when it is deleted
  (`tests/test_skill_standalone.py`).
- E54 Dependabot is off: no `.github/dependabot.yml` (the publish check refuses one), and its pull requests are closed
  by `.github/workflows/no-dependabot.yml` (`tests/test_publish_safe.py`).
- E55 Follow-ups of the 12-hour training: "and tomorrow?" after the weather really looks it up; "make it more formal"
  / "a bit more formal please" changes the draft; "translate it into German" translates the last answer without a tool;
  nothing is made up when a follow-up cannot be understood (`tests/test_follow_up.py`).
- E56 "Search the web for …" always searches, and an answer cites only pages that were read - also when sources were
  asked for; a read page brings its search result's description (`tests/test_planner_behaviour.py`,
  `tests/test_small_talk.py`, `tests/test_web_sources.py`).
- E57 A GPU hand-over lets the answers Gemma is writing finish first, and a model answer that broke off in the middle
  is asked for once more (`tests/test_gpu_yield.py`, `tests/test_reliability_misc.py`).
- E19 "What is Sam's phone number?" looks in the contacts first and never searches the web for a person unasked (`tests/fixtures/planner_routing.json`).

## F. Files & office (P1)
- F1 Files in category folders inside the workspace boundary; version history with timestamps; semantic search; AI indexes files.
- F2 Startup integrity check: moved files detected → dialog blocks the app until the user confirms rearrangement (files moved back per DB).
- F3 AI file access needs a preview dialog (picture) + "Yes".
- F4 All-or-nothing saves; a version is saved only when the producer's response has done == true.
- F5 Office suite: create/edit documents, sheets, presentations (shapes, crop, resize, delete, undo/redo…), FLUX images/backgrounds, slideshow for presentations AND documents, export docx/xlsx/pptx.
- F6 Projects: chats grouped in projects; project files in the project folder; deleting a project deletes its chats and asks whether to delete files.
- F7 Chat organising: archive, pin, reorder (drag), move between projects, rename, search, pagination.

## G. Life features (P1, P8–P10, P17–P21)
- G1 Notes, to-dos, reminders (delivered as notifications), contacts, emailer, inbox, file manager.
- G2 Cognitive profile (likes, dislikes, emotional state, health…) shown separately and categorised on the Memory page.
- G3 Scope memory: tension valid ~6 h, used by "tell me what to do today", invalidated when mood improves in another chat; emotion timeline documented.
- G4 Mood-based music/video suggestions/playing.
- G5 Social/e-mail guard: blocks ads/promotions/scams/manipulation/lying (WhatsApp/Telegram via browser or device), posting/sending/blocking need confirmation; wellbeing-aware hiding for sensitive users (PTSD/OCD).
- G6 Learns new scam/manipulation techniques from trusted sources and the user, across all skills (knowledge base with provenance/trust).
- G7 Background tracking + notifications for urgent items; realtime notifications on all devices.
- G8 News / scams / market with Monte Carlo and investment suggestions (disclaimers), updated daily + "update now".
- G9 Visualizations everywhere data is shown, with AI Q&A stored until the chart is deleted; charts detected inside image files.
- G10 Trip planner with a detailed visual plan; Excel analysis skill with charts + summaries + suggestions; drawing cost estimator.
- G11 Kokoro TTS with browser voice fallback.
- G12 AJAX pagination everywhere lists can grow; new chats/news/scams appear instantly on all devices.

## H. Devices (P1)
- H1 Up to 10 devices (different OSes) managed; launch apps, shut down, play YouTube music, instruct Claude Code on another device; OCR-guided typing/clicking.
- H2 Another logged-in device on the home network can instruct actions on a different device.
- H3 On approval the AI can stop/block devices (agents or browser sessions) from accessing the app.

## I. Limits, confirmations, failsafe (P1)
- I1 Deletes need confirmation; e-mail sending needs acceptance; posting needs confirmation; numeric limits (chats total/per project, devices, messages, etc.) enforced server-side.
- I2 Global reset in settings empties the DB only after password + double confirmation.
- I3 Everything heavy runs in the failsafe Redis queue with max 4 parallel workers; ALL AI send buttons disable while the queue is at its limit and re-enable automatically; jobs survive worker crashes/restarts.
- I4 Disclaimers on every feature.

## J. Pages
- J1 System page: latency, tasks, skills, models, GPU, services.
- J2 /results shows Locust stress results inside the app.
- J3 Animations lively; no console errors; no CSP violations on any page (desktop + phone width).

## K. Docs as the user guide
- K1 `docs/GUIDE.md` is the detailed user guide: architecture, install, configuration (setting names only), limits
  (`LIMIT_<NAME>` table), one self-contained "How do I…" section per feature naming its page (`/devices`), security,
  troubleshooting, FAQ; every in-page link resolves (`tests/test_help_docs_usage.py::test_the_real_guide_chunks_by_section`).
  README.md is the short tour: a demo near the top, highlights, how to start, a critical section, and "no liability,
  no responsibility" at the top and again in the critical section (`test_the_real_readme_is_the_short_tour`).
- K2 Usage questions ("how do I / how can I / how to / where is / what does … do / can Elvin … / is there a way to" + a
  feature or page name) get user guide sections first, linked as `/help/guide#section`; unrelated questions get no docs
  context (`docs_index.is_app_question`, `guide_first`; fake-LLM planner test in `tests/test_help_docs_usage.py`).
- K3 Re-embedding: startup re-chunks and re-embeds only documents whose SHA-256 changed; **Re-index now** on `/help`
  (`POST /help/reindex`, `POST /api/help/reindex`) does it without a restart; the Docs page shows the section count.
- K4 `![Title](media/x.webm)` / `docs/media/x.mp4` render as `<video controls muted playsinline preload="metadata">`,
  `.gif` / `.webp` as images; `GET /help/media/<name>` is signed-in only, traversal-proof, typed and Range-capable
  (`tests/test_help_docs_media.py`).
