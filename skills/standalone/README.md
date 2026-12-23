# Elvin Ace skills, each on its own

Every built-in skill of Elvin Ace as a folder that works by itself. Publish one as its own GitHub repository, or install
it in another Elvin Ace: zip the folder (or use GitHub's **Code → Download ZIP**) and choose **Upload skill** on the
Skills page. These folders are written by `scripts/lock_builtin_skills.py`: change the skill in `skills/builtin/`,
never here. How a skill states which Elvin Ace it needs: `docs/SKILL_CURATION_GUIDE.md`, "Versions".

| Skill | Version | Needs Elvin Ace | What it does |
|---|---|---|---|
| [Activity recall](activity-recall/) | 1.0.0 | 1.0.0 | Answers what Elvin did, when and why: people it blocked, mail it moved, scheduled runs, repairs, and whether you approved it. |
| [API finder](api-finder/) | 1.1.0 | 1.0.0 | Searches the web for API-based alternatives - official APIs, SDKs, CLIs, webhooks - to complex manual tasks and summarises the options with sources. |
| [App guide](app-guide/) | 1.1.1 | 1.0.0 | Answers questions about Elvin Ace itself - how do I..., what can it do, where is... - from the in-app documentation, with links to the sections. |
| [Character voice](character-voice/) | 1.1.0 | 1.0.0 | Role-play characters that speak in their own cloned voice (Whisper turbo + Chatterbox turbo), with Kokoro or the browser voice as fallback. |
| [Code agent](code-agent/) | 1.1.0 | 1.0.0 | Runs the Elvin coding agent on your projects: plans, edits, tests and reviews code with Qwen3-Coder; running commands needs approval. |
| [Cost estimator](cost-estimator/) | 1.1.0 | 1.0.0 | Estimates the cost of a build from drawings: extracts the component list, finds web prices and gives a low/likely/high range with sources, asking when unsure. |
| [Device controller](device-controller/) | 1.9.0 | 1.0.0 | Controls your computers ("this device" = the one you chat from): apps, websites, documents, ipconfig, clicks (by name or by looking at the screen with a grid), typing, Claude Code in VS Code, power. |
| [Document creator](document-creator/) | 1.1.2 | 1.0.0 | Creates documents, spreadsheets and slide decks from a brief, optionally with FLUX images and backgrounds; slides open in slideshow mode. |
| [E-mail assistant](email-assistant/) | 1.3.8 | 1.0.0 | Writes e-mails from a short instruction, shows the full text in the chat, finds the recipient in your contacts and sends only after you accept. |
| [Excel analyst](excel-analyst/) | 1.1.1 | 1.0.0 | Analyses spreadsheets and charts found in image files: builds charts, explains what the data is about and gives summaries and suggestions you can question further. |
| [File manager](file-manager/) | 1.2.1 | 1.0.0 | Simple, safe file functions inside the workspace: find, list, open, read, create, edit, move, rename, delete, versions and restore - the AI reads a file only after you confirm its preview. |
| [GitHub repository upload](github-repo-upload/) | 1.2.0 | 1.0.0 | Uploads the folder attached in chat (or a workspace folder or files) as a GitHub repository - API with a token, guided browser upload otherwise; approval first. |
| [Knowledge teacher](knowledge-teacher/) | 1.1.0 | 1.0.0 | Teaches Elvin Ace new scam, manipulation and other techniques from you or trusted sources; what you teach becomes active after you confirm it. |
| [Market analyst](market-analyst/) | 1.1.3 | 1.0.0 | Looks at a stock or crypto symbol: quote, price history, Monte Carlo simulation, cautious suggestions, and the latest market headlines and scam alerts. |
| [Media generator](media-generator/) | 1.2.1 | 1.0.0 | Decides whether you want an image, music or both, then generates them with FLUX and ACE-Step (one GPU hand-over) and shows the results in the chat. |
| [Memory keeper](memory-keeper/) | 1.2.1 | 1.0.0 | Remembers what matters to you - preferences, people, goals, routines - and recalls it across chats with semantic search. |
| [Delegate to other AI models](model-delegation/) | 1.1.0 | 1.0.0 | Hands a task to another AI model or agent you registered (Codex, Gemini, a local llama, Claude Code...) and brings its answer back into the chat. |
| [Mood companion](mood-companion/) | 1.1.0 | 1.0.0 | Suggests mood-based music, videos and a 'what to do today' plan from 6-hour scope memories that expire or are invalidated when your mood improves. |
| [Price tracker](price-tracker/) | 1.1.0 | 1.0.0 | Tracks product prices from product pages - reading details with OCR when needed - keeps a price history chart and alerts you when a target price is reached. |
| [Quick math](quick-math/) | 1.2.1 | 1.0.0 | Exact answers to sums, percentages, roots, rounding, unit conversions, counting, and questions about whole numbers and weekdays. Worked out, never guessed. |
| [Reminder scheduler](reminder-scheduler/) | 1.3.1 | 1.0.0 | Creates reminders and to-dos from natural language ('remind me tomorrow at 9'), lists open tasks and marks them done. |
| [Science tutor](science-tutor/) | 1.0.1 | 1.0.0 | Explains biology, physics and chemistry at your level, with worked examples, and cites sources it looked up. |
| [Skill builder](skill-builder/) | 1.1.0 | 1.0.0 | Turns a request or a task you repeat into a new skill: drafts the Markdown, runs the virus scan, integrity checks and dry-run tests, then asks you to approve the report. |
| [Social guard](social-guard/) | 1.1.2 | 1.0.0 | Sends social messages only after confirmation and shields you from ads, scams, manipulation and lies on e-mail, WhatsApp and Telegram, with wellbeing-aware quarantine. |
| [Story writer](story-writer/) | 1.0.0 | 1.0.0 | Writes stories, poems and scripts in the length, tone and style you ask for, for the audience you name. |
| [System debugger](system-debugger/) | 1.1.0 | 1.0.0 | Debugs Elvin Ace and your projects - system status, past error lessons, vulnerability scans and bug hunts - with critical boundaries: deletes and posts always need confirmation. |
| [Travel scout](travel-scout/) | 1.0.1 | 1.0.0 | Finds restaurants, hotels and flight, train and bus prices on several websites and compares them in one table with sources. |
| [Trip planner](trip-planner/) | 1.1.1 | 1.0.0 | Plans trips from researched websites into a visual day-by-day plan with map-style itinerary and budget split that you can refine. |
| [Weather report](weather-report/) | 1.0.1 | 1.0.0 | The weather right now and the forecast for the coming days, for your city or any other place, from a weather service. |
| [Web navigator](web-navigator/) | 1.3.4 | 1.0.0 | Finds its way around any website: recognises the menu, search, sign-in, settings and cookie notice on the page itself and clicks, types or reads the right thing. |
