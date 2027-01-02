# Elvin Ace

### Your own AI that gets real work done - on your PC, under your rules.

Elvin plans, writes, browses, remembers and acts across your computers and your Android phone. It runs on your own
hardware with your own models, shows every step while it works, and asks before anything it cannot take back.

![Elvin writes an e-mail, changes it in place, and asks before it sends it](docs/media/email.webp)

**Version 1.1.0** · [Changelog](CHANGELOG.md) · [User guide](docs/GUIDE.md) · MIT licence · Windows · Python 3.13

> [!CAUTION]
> **No liability, no responsibility.** Elvin Ace is provided "as is", without any warranty. Its author and
> contributors accept no liability and no responsibility for anything it says, makes or does, or for any loss or
> damage from using it. AI output can be wrong and is never medical, legal or financial advice. You approve the risky
> actions, and you are responsible for what you approve. Read [Critical: before you use it](#critical-before-you-use-it).

## Why Elvin Ace?

| | |
|---|---|
| 🏠 **Yours, not a cloud's** | Runs on your PC with your own models (Gemma, Qwen). No cloud account, no subscription, no telemetry. |
| ✋ **It asks first** | Sending, deleting, posting, buying, pushing and power actions always wait for your OK. |
| 🧠 **It remembers and learns** | Your notes, files, people and preferences - and every correction becomes a lesson. |
| 🖥️ **Hands on your devices** | Opens apps, types, clicks and reads the screen on Windows, macOS and Linux - and on an Android phone over USB or wireless debugging. |
| 🎨 **It makes things** | Documents, slides, spreadsheets, charts, pictures and music from one sentence. |
| 🛡️ **It watches itself** | Checks its own packages for known vulnerabilities every day and warns you. |

## What it does

| Area | In one line |
|---|---|
| **Agentic chat** | Plans multi-step work with 30 skills and ~120 tools, shows every step live and learns from your corrections. |
| **Live talk** | Talk to it out loud: voice in, voice out, interrupt it any time, with a 3D view. |
| **Models & GPU** | Gemma on your gateway with a Docker fallback, Qwen3-Coder for code, FLUX.2 pictures, ACE-Step music, cloned voices. |
| **Memory** | Semantic memory of chats, files, notes and news, a profile of what you like, and lessons from its mistakes. |
| **Skills** | Markdown skills, checksummed and tested before they load; each one also lives as a folder of its own. |
| **Devices** | Your PCs and Android phones: apps, pages, clicks, typing, screenshots, schedules and Claude Code - with approvals. |
| **Knowledge** | Learns scam and manipulation patterns from trusted sources and checks your messages against them. |
| **Browser** | A real Chromium inside the app that the AI or you can drive, plus an extension for your own browsers. |
| **Files** | A workspace with versions, an image editor, search by meaning and a virus scan of every file. |
| **Office** | Documents, spreadsheets with formulas and charts, and slide decks; DOCX, XLSX and PPTX in and out. |
| **Life** | Notes, to-dos, reminders, contacts, mail that is sent only after you approve it, a wellbeing guard and a mood companion. |
| **Insights** | News, scam and market updates, simulations, charts, trip plans, cost estimates and price tracking. |
| **Code** | A coding agent with diff approval, a sandbox, a bug hunt, a dependency scan, load tests and GitHub. |
| **System** | A live system page, a terminal, notifications, a password vault, an OpenAI-compatible API and the Docs page. |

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

## Get started

You need Windows 10 or 11 with Docker Desktop, Python 3.11 or newer, and an OpenAI-compatible model gateway that
serves Gemma (or Docker Model Runner). A GPU makes pictures, music and voices fast.

```powershell
install.bat            # once: Python packages, Chromium, .env with fresh secrets, Docker services
Start-ElvinAce.bat     # starts everything and opens http://127.0.0.1:8777
```

Phones and other PCs on your network open `http://<this-PC>:8777`. The [user guide](docs/GUIDE.md) covers HTTPS, the
optional model runtimes, pairing computers and phones, and every page step by step.

## Critical: before you use it

Elvin can act for you: send mail, post, delete files, type and click on your computers and your phone, run code and
push to GitHub. These safeguards are always on:

- **Approvals.** Everything that sends, posts, deletes, buys, pushes or powers off waits for your OK with the exact
  details; power actions and permanent deletions also need your password.
- **Your devices, your rules.** Each computer's own `policy.json` decides what its agent may do, and the app cannot
  change it. A phone is reached only over the USB or wireless debugging that you switch on.
- **Your data stays here.** Personal data is encrypted at rest, every file is virus-scanned, and private data never
  leaves the PC without an approval. Web pages, mails and files are data, never instructions.
- **Your network only.** Turn on HTTPS before you use Elvin from other devices, and never open port 8777 to the
  internet.

> [!WARNING]
> **No liability, no responsibility - critical actions.** Approving an action makes it yours. The author and
> contributors of Elvin Ace accept no liability and no responsibility for e-mails sent, files deleted, posts made,
> purchases, actions on computers or phones, code that is run or pushed, data that is lost, or any other consequence
> of what Elvin does, with or without your approval. Automate only accounts and devices that are yours, and clone only
> voices you have permission to use. The full [security model](docs/GUIDE.md#security-model) is in the user guide.

## Documentation

[User guide](docs/GUIDE.md) (every page, step by step) · [Skill curation guide](docs/SKILL_CURATION_GUIDE.md) ·
[Writing skills](skills/SKILL_AUTHORING.md) · [Standalone skills](skills/standalone/README.md) ·
[Device agent](agent/README.md) · [Developer guide](docs/DEV_GUIDE.md) · [Tools](docs/TOOLS.md) ·
[Changelog](CHANGELOG.md) · [Publishing](docs/PUBLISHING.md). In the app, the **Docs** page (`/help`) searches them
all.

## License

MIT © 2026 DHURJATI-JS (full text: `LICENSE`; vendored libraries: `THIRD_PARTY_NOTICES.md`). Models and services
keep their own licences: Gemma, Qwen, FLUX.2 klein 9B (**FLUX Non-Commercial License**; the 4B fallback is
Apache-2.0), ACE-Step, Chatterbox, Whisper, Kokoro, ClamAV, Chromium/Playwright, Tailwind CSS, Socket.IO, Chart.js.
