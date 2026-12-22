/*! Elvin Ace - explain.js: what the short words on badges mean, in one place. core/tooltips.js shows the text when the
    pointer is on a .badge without a title of its own. A badge whose word is not listed explains its colour. */
const WORDS = {
  // tasks and jobs
  queued: "Waits for a free worker", running: "Working on it right now", waiting: "Waits for your decision or for another task",
  succeeded: "Finished without an error", done: "Finished", failed: "It did not work - open it to see why", dead: "Failed after every retry",
  cancelled: "Stopped before it finished", stopped: "Stopped before it finished", scheduled: "Will run at its time", timeout: "It took too long and was stopped",
  missed: "Not run: Elvin Ace was not running, or the device was offline, at that time", refused: "Not done, because a safety rule forbids it",
  ok: "It worked", error: "It did not work - open it to see why", ready: "Finished, nothing is missing", questions: "Needs your answers first",
  // approvals, skills, knowledge
  pending: "Waits for your decision", active: "In use", rejected: "You rejected it: it is not used", loaded: "Checked and in use",
  unloaded: "Switched off: Elvin does not use it", invalid: "The file has a mistake, so it is not used", tampered: "The file was changed after it was checked, so it is blocked",
  "not used yet": "Elvin has not needed it so far", "built-in · permanent": "Comes with Elvin Ace and cannot be deleted", custom: "Added by you",
  "risk low": "It only reads, or changes little", "risk medium": "It can change things: Elvin asks where that matters", "risk high": "It can change or send things: Elvin asks before it acts",
  low: "Severity low: little harm", medium: "Severity medium: can cause harm", high: "Severity high: causes real harm", critical: "Severity critical: act on it now",
  // mail guard
  normal: "The guard found nothing unusual", urgent: "Needs your attention soon", important: "From someone you know, or about something that matters", promotion: "Advertising",
  spam: "Unwanted mass mail", scam: "Tries to get your money with a lie", phishing: "Tries to get your passwords or card data", manipulation: "Puts pressure on you to make you do something",
  flagged: "You marked this message", "content warning": "Hidden because the text could hurt. You decide whether to read it", contact: "This person is in your contacts",
  // devices
  online: "Connected right now", offline: "Not connected at the moment", blocked: "Blocked: it cannot reach you or the app any more", agent: "The Elvin agent program runs on this computer",
  extension: "A browser with the Elvin extension", "this device": "The browser you are using now", "you are here": "The browser you are using now", "This PC": "The computer Elvin Ace itself runs on",
  // files and code
  scanned: "Checked for viruses: nothing found", quarantined: "A virus was found, so the file is locked away", unscanned: "Not checked for viruses yet", current: "The version you see now",
  searchable: "The search knows what is in this file", verified: "Nothing was changed since this version was saved", TAMPERED: "This version was changed after it was saved",
  private: "Only you and people you invite can see it", public: "Everyone can see it", fork: "A copy of someone else's repository", archived: "Read-only: nothing new is added",
  vulnerable: "This version has a known security hole", malicious: "Known to be harmful: remove it", unpinned: "No exact version is given, so it can change by itself",
  // to-dos and reminders
  High: "High priority: it comes first", Low: "Low priority: it comes last", upcoming: "Still to come", "due now": "It is time", delivered: "You were already reminded", snoozed: "You get it again later",
  // stress test
  covered: "The run tested this feature", skipped: "The run did not test this feature - the reason is below",
};
const PATTERNS = [
  [/^sha256 /, "Fingerprint of the skill file: a changed file has another one"],
  [/^\d+ checks? ok$/, "Safety checks this skill passed"],
  [/^\d+ warning/, "Not dangerous, but worth a look - open “View”"],
  [/^risk:? ?\d+%$/, "How sure the guard is that this is dangerous"],
  [/^risk: (low|medium|high|critical)$/, "How much this action can change or break"],
  [/% fail$/, "Share of requests that failed. Green: none, amber: some, red: 5 % or more"],
  [/^overdue/, "It should have been done by then"],
  [/^due /, "When it should be done"],
  [/^repeats? /, "It comes back by itself"],
  [/^over your /, "The plan costs more than the budget you gave"],
  [/^v?\d+(\.\d+)+$/, "Version"],
];
const COLOURS = [["badge-ok", "Green: everything is fine"], ["badge-warn", "Amber: needs your attention"], ["badge-bad", "Red: it failed, is blocked or is dangerous"]];

const DOTS = { idle: "Green: ready", busy: "Violet: working right now", full: "Amber: everything is busy, new work waits", down: "Red: not connected" };

/** The explanation of a badge or a status dot, or "" when there is nothing useful to say. */
export function explain(badge) {
  if (badge.classList.contains("pulse-dot")) return DOTS[badge.dataset.state] || "";
  const text = badge.textContent.trim().replace(/\s+/g, " ").replace(/^[●○•✓✕⚠]\s*/, "");
  if (Object.hasOwn(WORDS, text)) return WORDS[text];
  const found = PATTERNS.find(([pattern]) => pattern.test(text));
  if (found) return found[1];
  return COLOURS.find(([cls]) => badge.classList.contains(cls))?.[1] || "";
}
