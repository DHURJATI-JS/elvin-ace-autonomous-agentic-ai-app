# Changelog

Every release raises the version by one step (`pyproject.toml`, `app/__init__.py`): the minor number for new features
(1.1.0 → 1.2.0), the patch number for fixes only (1.1.0 → 1.1.1). A skill states the oldest Elvin Ace it runs on in
`compatibility.min_app_version`; skills made for older versions always import, and a skill made for a newer version is
refused with that reason (see `docs/SKILL_CURATION_GUIDE.md`, "Versions").

## 1.1.0 (2026-12-23)

- **Android phones** can be controlled through ADB (USB or wireless debugging) from a paired computer.
- **Elvin checks its own packages** for known vulnerabilities (daily, and from Settings → Security) and warns you.
- **Versions**: this changelog; skills declare the first app version that has everything they use.
- **Standalone skill folders**: every built-in skill is ready to publish on its own under `skills/standalone/`;
  custom skills get theirs under `skills/custom/_standalone/`.
- **Dependabot is switched off** for this project (no config; its pull requests are closed).
- **README**: shorter, with the demo up front; no-liability disclaimers in the README and in its critical section.
- **User guide**: the full user guide moved to `docs/GUIDE.md` (the Docs page and the app guide use it).
- Fixes from the 12-hour training: a page that redirects while it is checked for a sign-in no longer crashes a price
  comparison; "Create a document titled …" always makes the document (it was sometimes written into the chat); a
  person's name finds that person only ("Sam Nobody" was answered with Sam Riley's number); "make it more formal"
  after a draft always changes the draft, and "I've revised the e-mail" without a change is struck through;
  "and tomorrow?" after a weather answer is understood (the rewritten request was refused for the word "will"), as is
  "make it more formal" when the AI writes it as "Modify draft 74 …" (e-mail assistant 1.3.8), and
  a follow-up that is not understood is answered without made-up figures; an answer the AI model breaks off in the
  middle is asked for once more, and a skill reports it instead of crashing; web answers write versions and prices
  as exactly as their sources do, and see what the search result said about each page they read (it was "v26"
  instead of the whole version number); the weather answer names the place in
  its first sentence (weather report 1.0.1); the GPU goes to the image, music or
  GPU code model only after the answers Gemma is writing at that moment are finished (a trip plan broke off in the
  middle; at most `LIMIT_GPU_HANDOVER_WAIT_S`); "search the web for …" always really searches (web navigator 1.3.4),
  and sources nobody read are taken out of an answer even when you asked for sources; "a bit more formal please"
  changes the last draft; your standing instructions shape answers but are never listed in one; an answer about using
  Elvin always links the user guide section it is based on; "translate it into German" after an answer translates
  that answer (it was planned as a web search and a voice output); "The oven is now on." without any action is struck
  through like every other claim of something that was not done.
- Standalone copies of built-in skills need only what their own steps use, so older versions take them too.
- **Training data** (`training/`): the lessons and tool rules of the 12-hour training run and the current test
  catalogue; the two skills the AI skill builder had made from repeated test prompts (both titled "Document
  Automation") are gone, and so is a lesson that paired a question with the wrong correction. The training script now
  reuses its project and removes its own empty ones (49 had filled the limit of 50 projects).

## 1.0.0 (2026-12-22)

First release on GitHub.
