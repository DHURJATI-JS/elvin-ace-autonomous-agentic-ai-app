/*! Elvin Ace - island-panel.js: the full view of the activity pill ("Dynamic Island" in the top bar, core/shell.js).
    Clicking the pill (or Enter / Space on it) opens a panel with every running, queued and recently finished task:
    its title, current step, progress, elapsed time, the model / effort when known, and the live step log - the
    "thinking process" - with times and levels, following new lines as they arrive.
    * state: core/shell.js keeps the tasks in state.jobs (fed by job.start / job.progress / terminal / job.done) and
      calls jobStarted(), recordJobLine() and jobFinished() here. Finished tasks stay until dismissed in the panel
      (dismissals are remembered in this browser, so they do not come back on the next page); the pill itself only
      shows running ones;
    * history: when the panel opens, each task's earlier steps are loaded (GET /api/jobs/{id}/steps,
      app/routers/jobs_steps.py) and so are the running / queued / recently finished tasks this page did not see
      start (GET /api/jobs). Tasks already running when a page loads are put in the pill at once;
    * actions: open the task's chat, stop a running or queued task (POST /api/jobs/{id}/cancel, after a
      confirmation), dismiss a finished one, clear every finished one;
    * a popover under the pill on wider screens, a bottom sheet on phones; Esc closes, Tab stays inside, focus returns
      to the pill. Styles: "island panel (Part 2)" in static/src/tailwind.css. */
import { api } from "./api.js";
import { $, confirmDialog, el, svgIcon, toast } from "./ui.js";
import { on } from "./realtime.js";

const LOG_MAX = 300; // log lines kept per task (in memory and in the panel)
const FINISHED_KEEP = 12; // finished tasks kept until dismissed (older ones drop off on their own)
const RECENT_MS = 30 * 60 * 1000; // finished tasks loaded from the server when the panel opens: the last 30 minutes
const HISTORY_PAGES = 4; // pages of GET .../steps (300 lines each) read per task at most
const HISTORY_PARALLEL = 4;
const DISMISSED_KEY = "elvin.island.dismissed";
const DISMISSED_MAX = 200;
const ACTIVE = new Set(["running", "queued", "waiting"]);
const FINAL = new Set(["succeeded", "failed", "cancelled", "dead"]);
const LEVELS = new Set(["info", "step", "warn", "error", "ok"]);
const PHONE = window.matchMedia ? window.matchMedia("(max-width: 639.98px)") : null;
const FOCUSABLE = "a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex='-1'])";
const ICONS = {
  activity: "M22 12h-4l-3 9L9 3l-3 9H2",
  close: "M6 6l12 12M18 6 6 18",
  chat: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z",
  stop: "M7 7h10v10H7z",
  terminal: "m4 17 6-6-6-6M12 19h8",
};
const STATUS = {
  running: { label: "running", badge: "badge-brand" },
  queued: { label: "queued", badge: "" },
  waiting: { label: "waiting for approval", badge: "badge-warn" },
  succeeded: { label: "done", badge: "badge-ok" },
  failed: { label: "failed", badge: "badge-bad" },
  dead: { label: "failed", badge: "badge-bad" },
  cancelled: { label: "stopped", badge: "" },
};
const GROUPS = [["running", "Running"], ["queued", "Queued"], ["finished", "Finished"]];

const S = {
  state: null, render: null, pill: null, panel: null, scrim: null, body: null, summary: null, clearBtn: null,
  open: false, mode: "popover", cards: new Map(), loaded: new Set(), layoutKey: "", frame: 0, timer: 0, offs: [],
  seq: 0, returnFocus: null, pending: [], inflight: 0, retryAt: new Map(),
};

/* ------------------------------------------------------------------ task records (called by core/shell.js) */
/** Start: shell.js passes its state ({ jobs: Map }) and its island() renderer (which calls refreshIslandPanel). */
export function initIslandPanel({ state, render }) {
  S.state = state;
  S.render = render;
  seed();
}

/** job.start: a new task, or a queued / retried one that now runs (its log and first start time are kept). */
export function jobStarted(j) {
  if (!S.state || !j || !j.job_id) return;
  const prev = S.state.jobs.get(j.job_id);
  const keepStart = prev && prev.startedAt && !FINAL.has(prev.status);
  S.state.jobs.set(j.job_id, {
    ...prev, ...j, status: "running", title: j.title || prev?.title || "", startedAt: keepStart ? prev.startedAt : Date.now(),
    seenStart: keepStart ? !!prev.seenStart : true, finishedAt: null, error: null,
    log: prev?.log || [], logSeq: prev?.logSeq || 0, logEpoch: prev?.logEpoch || 0,
  });
}

/** One log line of a task (a `terminal` event or a history row): the newest LOG_MAX are kept; seq counts them all. */
export function recordJobLine(job, line) {
  if (!job || !line) return;
  const log = job.log || (job.log = []);
  job.logSeq = (job.logSeq || 0) + 1;
  log.push(normalLine(line, job.logSeq));
  if (log.length > LOG_MAX) log.splice(0, log.length - LOG_MAX);
}

/** job.done: the task stays (status set) until it is dismissed; the oldest finished ones drop off. */
export function jobFinished(done) {
  const job = done && S.state ? S.state.jobs.get(done.job_id) : null;
  if (!job) return;
  job.status = FINAL.has(done.status) ? done.status : done.error ? "failed" : "succeeded";
  job.finishedAt = Date.now();
  if (job.status === "succeeded") job.progress = 1;
  const problem = done.error || (job.status !== "succeeded" ? done.message : "");
  if (problem) job.error = String(problem).slice(0, 400);
  pruneFinished();
}

/** Re-render on the next frame (a no-op while the panel is closed). */
export function refreshIslandPanel() {
  if (S.open && !S.frame) S.frame = requestAnimationFrame(renderNow);
}

export function toggleIslandPanel(pill) {
  if (pill) S.pill = pill;
  if (S.open) closeIslandPanel(); else openIslandPanel();
}

function normalLine(line, seq) {
  const t = Number(line.t);
  return {
    seq, id: line.id || null, t: Number.isFinite(t) && t > 0 ? t : Date.now() / 1000,
    level: LEVELS.has(line.level) ? line.level : "info", source: String(line.source || "").slice(0, 40),
    message: String(line.message ?? "").slice(0, 2000),
  };
}

function fromServer(j) {
  const time = (iso) => (iso ? Date.parse(iso) || null : null);
  return {
    job_id: j.id, title: j.title || "", kind: j.kind || "", lane: j.lane || "", status: j.status || "queued",
    progress: Number(j.progress) || 0, chat_id: j.chat_id ?? null, attempts: j.attempts || 0,
    startedAt: time(j.started_at), createdAt: time(j.created_at), finishedAt: time(j.finished_at),
    error: j.error || null, log: [], logSeq: 0, logEpoch: 0,
  };
}

function pruneFinished() {
  if (!S.state) return;
  // newest first; the same finish time keeps the later-added job (stable sort over the reversed insertion order)
  const finished = [...S.state.jobs.values()].reverse().filter((j) => FINAL.has(j.status))
    .sort((a, b) => (b.finishedAt || 0) - (a.finishedAt || 0));
  for (const j of finished.slice(FINISHED_KEEP)) forget(j.job_id);
}

function forget(id) {
  S.state.jobs.delete(id);
  S.loaded.delete(id);
}

/** Tasks already running or queued when this page loaded go into the pill at once. */
async function seed() {
  try {
    const res = await api.get("/api/jobs?status=running,queued,waiting&limit=20");
    let added = false;
    for (const j of [...(res.items || [])].reverse()) { // oldest first: the pill shows the newest running one
      if (!S.state.jobs.has(j.id)) { S.state.jobs.set(j.id, fromServer(j)); added = true; }
    }
    if (added) S.render?.();
  } catch { /* offline: the live events still fill the pill */ }
}

/* ------------------------------------------------------------------ dismissed (this browser) */
function readDismissed() {
  try {
    const v = JSON.parse(localStorage.getItem(DISMISSED_KEY) || "[]");
    return new Set(Array.isArray(v) ? v.slice(-DISMISSED_MAX) : []);
  } catch { return new Set(); }
}

function writeDismissed(set) {
  try { localStorage.setItem(DISMISSED_KEY, JSON.stringify([...set].slice(-DISMISSED_MAX))); } catch { /* storage blocked */ }
}

function dismiss(ids) {
  if (!ids.length) return;
  const seen = readDismissed();
  for (const id of ids) { seen.delete(id); seen.add(id); forget(id); }
  writeDismissed(seen);
  S.render?.();
}

/* ------------------------------------------------------------------ server state */
/** Running / queued tasks this page did not see start, finished ones of the last 30 minutes, and the real state
    of tasks this page still thinks are running (a job.done missed while offline). */
async function syncFromServer() {
  const seq = ++S.seq;
  try {
    const [active, recent] = await Promise.all([
      api.get("/api/jobs?status=running,queued,waiting&limit=20"),
      api.get("/api/jobs?status=succeeded,failed,cancelled,dead&limit=10"),
    ]);
    if (seq !== S.seq || !S.state) return;
    const dismissed = readDismissed();
    const activeIds = new Set();
    for (const j of [...(active.items || [])].reverse()) { activeIds.add(j.id); upsert(j); }
    for (const j of [...(recent.items || [])].reverse()) {
      const finished = Date.parse(j.finished_at || "") || 0;
      if (dismissed.has(j.id) || Date.now() - finished > RECENT_MS) continue;
      upsert(j);
    }
    for (const job of S.state.jobs.values()) { // no longer active on the server: its steps call brings the end state
      if (ACTIVE.has(job.status) && !activeIds.has(job.job_id)) S.loaded.delete(job.job_id);
    }
    pruneFinished();
    S.render?.();
  } catch { /* offline: the live view still works */ }
}

function upsert(j) {
  const have = S.state.jobs.get(j.id);
  if (!have) { S.state.jobs.set(j.id, fromServer(j)); return; }
  applySummary(have, j);
}

/** Server facts about a task (GET /api/jobs item or the steps call's "job"): the live copy wins while it runs. */
function applySummary(job, s) {
  if (!s) return;
  const time = (iso) => (iso ? Date.parse(iso) || null : null);
  if (FINAL.has(s.status) && !FINAL.has(job.status)) {
    job.status = s.status;
    job.finishedAt = time(s.finished_at) || Date.now();
  } else if (s.status === "running" && (job.status === "queued" || job.status === "waiting")) {
    job.status = "running";
  } else if (s.status === "waiting" && job.status === "queued") {
    job.status = "waiting";
  }
  if (s.error && !job.error && FINAL.has(job.status)) job.error = String(s.error).slice(0, 400);
  if (!job.title && s.title) job.title = s.title;
  if (!job.kind && s.kind) job.kind = s.kind;
  if (s.lane) job.lane = s.lane;
  if (s.model) job.model = s.model;
  if (s.engine && !s.model) job.model = s.engine;
  if (s.effort) job.effort = s.effort;
  if (s.attempts) job.attempts = s.attempts;
  if (job.chat_id == null && s.chat_id != null) job.chat_id = s.chat_id;
  const started = time(s.started_at);
  // A start seen live here stays (this device's clock, no skew); tasks first met on the server use its start time.
  if (started && !(job.startedAt && job.seenStart)) job.startedAt = started;
  if (!job.createdAt) job.createdAt = time(s.created_at);
  if (FINAL.has(job.status) && !job.finishedAt) job.finishedAt = time(s.finished_at);
  if (!(Number(job.progress) > 0) && Number(s.progress) > 0) job.progress = Number(s.progress);
}

/* ------------------------------------------------------------------ step history */
function queueHistory(id) {
  if (S.loaded.has(id) || (S.retryAt.get(id) || 0) > Date.now()) return;
  S.loaded.add(id);
  S.pending.push(id);
  pump();
}

function pump() {
  while (S.inflight < HISTORY_PARALLEL && S.pending.length) {
    const id = S.pending.shift();
    S.inflight += 1;
    loadHistory(id).finally(() => { S.inflight -= 1; pump(); });
  }
}

async function loadHistory(id) {
  try {
    let items = [];
    let summary = null;
    let offset = 0;
    for (let n = 0; n < HISTORY_PAGES; n++) {
      const res = await api.get(`/api/jobs/${encodeURIComponent(id)}/steps?offset=${offset}&limit=300`);
      summary = res.job || summary;
      items = items.concat(res.items || []);
      if (res.next_offset === null || res.next_offset === undefined) break;
      offset = res.next_offset;
    }
    const job = S.state.jobs.get(id);
    if (!job) return;
    applySummary(job, summary);
    mergeHistory(job, items);
    S.render?.();
  } catch (e) {
    if (!e || e.status !== 404) { S.loaded.delete(id); S.retryAt.set(id, Date.now() + 15000); } // offline: later
    else { const job = S.state.jobs.get(id); if (job) job.noHistory = true; refreshIslandPanel(); }
  }
}

/** The saved log plus the live lines it does not hold yet (same level + text within 10 s = the same line). */
export function mergeHistory(job, items) {
  const key = (l) => `${l.level}|${l.message}`;
  const saved = items.map((item) => normalLine(item, 0));
  const pool = new Map();
  for (const l of saved) { if (!pool.has(key(l))) pool.set(key(l), []); pool.get(key(l)).push(l.t); }
  const extra = (job.log || []).filter((l) => {
    if (l.id) return false; // from an earlier history load: the new one has it
    const times = pool.get(key(l));
    const at = times ? times.findIndex((t) => Math.abs(t - l.t) < 10) : -1;
    if (at === -1) return true;
    times.splice(at, 1);
    return false;
  });
  const merged = [...saved, ...extra].sort((a, b) => a.t - b.t || (a.id ?? Infinity) - (b.id ?? Infinity)).slice(-LOG_MAX);
  let seq = job.logSeq || 0;
  for (const l of merged) l.seq = ++seq;
  job.log = merged;
  job.logSeq = seq;
  job.logEpoch = (job.logEpoch || 0) + 1; // the panel rebuilds this task's log once
}

/* ------------------------------------------------------------------ formatting */
function setText(node, text) { if (node.textContent !== text) node.textContent = text; }

function duration(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s} s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

function clock(t) {
  return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function elapsed(job) {
  if (job.status === "queued" || job.status === "waiting") {
    return job.createdAt ? { text: duration(Date.now() - job.createdAt), title: `Waiting since ${clock(job.createdAt / 1000)}` } : { text: "", title: "" };
  }
  const start = job.startedAt || job.createdAt;
  if (!start) return { text: "", title: "" };
  const done = FINAL.has(job.status);
  const end = done ? job.finishedAt || Date.now() : Date.now();
  return {
    text: duration(end - start),
    title: done ? `Took ${duration(end - start)} (started ${clock(start / 1000)})` : `Running for ${duration(end - start)} (started ${clock(start / 1000)})`,
  };
}

function lastStep(job) {
  const log = job.log || [];
  for (let i = log.length - 1; i >= 0; i--) if (log[i].level === "step" || log[i].level === "warn") return log[i].message;
  return "";
}

function currentStep(job) {
  if (job.status === "running") return job.message || lastStep(job) || "Starting…";
  if (job.status === "queued") return "Waiting for a free worker.";
  if (job.status === "waiting") return "Waiting for your approval - answer the dialog (or open the bell).";
  if (job.status === "cancelled") return "Stopped.";
  return "";
}

function summaryText(groups) {
  const parts = [];
  if (groups.running.length) parts.push(`${groups.running.length} running`);
  if (groups.queued.length) parts.push(`${groups.queued.length} queued`);
  if (groups.finished.length) parts.push(`${groups.finished.length} finished`);
  return parts.length ? parts.join(" · ") : "Nothing is running right now.";
}

/* ------------------------------------------------------------------ panel */
function build() {
  S.summary = el("p", { id: "island-panel-sub", class: "ip-sub", "aria-live": "polite" });
  S.clearBtn = el("button", { type: "button", class: "btn-ghost btn-xs shrink-0", title: "Remove every finished task from this list", hidden: true }, "Clear finished");
  S.clearBtn.addEventListener("click", () => dismiss([...S.state.jobs.values()].filter((j) => FINAL.has(j.status)).map((j) => j.job_id)));
  const close = el("button", { type: "button", class: "btn-icon size-8 shrink-0", "aria-label": "Close", title: "Close (Esc)" }, svgIcon(ICONS.close, "size-4"));
  close.addEventListener("click", () => closeIslandPanel());
  const terminal = el("button", { type: "button", class: "btn-ghost btn-xs shrink-0", "data-action": "toggle-terminal", title: "Open the terminal: every log line of every task and device (Ctrl+`)" },
    svgIcon(ICONS.terminal, "size-3.5"), "Terminal");
  terminal.addEventListener("click", () => closeIslandPanel({ returnFocus: false }));
  S.body = el("div", { class: "ip-body" });
  S.panel = el("div", { id: "island-panel", class: "island-panel", role: "dialog", "aria-modal": "true", "aria-labelledby": "island-panel-title", "aria-describedby": "island-panel-sub", tabindex: "-1", hidden: true },
    el("div", { class: "ip-handle", "aria-hidden": "true" }),
    el("div", { class: "ip-head" },
      el("span", { class: "ip-icon", "aria-hidden": "true" }, svgIcon(ICONS.activity, "size-5")),
      el("div", { class: "min-w-0 flex-1" },
        el("h2", { id: "island-panel-title", class: "text-[15px] font-semibold leading-tight text-ink", text: "Activity" }), S.summary),
      S.clearBtn, close),
    S.body,
    el("div", { class: "ip-foot" },
      el("p", { class: "min-w-0 flex-1", text: "Steps are Elvin's own progress log - what it is doing - not a hidden chain of thought. Stopping a task keeps what it already finished." }),
      terminal));
  S.scrim = el("div", { class: "island-scrim", hidden: true, "aria-hidden": "true" });
  S.scrim.addEventListener("click", () => closeIslandPanel());
  document.body.append(S.scrim, S.panel);
}

function cardFor(job) {
  let c = S.cards.get(job.job_id);
  if (c) return c;
  const id = job.job_id;
  const dom = `ip-${String(id).replace(/[^A-Za-z0-9_-]/g, "")}`;
  c = { id, epoch: -1, lastSeq: 0, stick: true, metaKey: null };
  c.dot = el("span", { class: "ip-dot", "aria-hidden": "true" });
  c.title = el("h4", { id: `${dom}-t`, class: "ip-job-title" });
  c.badge = el("span", { class: "badge shrink-0" });
  c.elapsed = el("span", { class: "ip-elapsed" });
  c.meta = el("div", { class: "ip-meta" });
  c.now = el("p", { class: "ip-now" });
  c.error = el("p", { class: "ip-error", role: "status", hidden: true });
  c.fill = el("i", {});
  c.bar = el("div", { class: "ip-bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100", "aria-label": "Progress" }, c.fill);
  c.count = el("span", { text: "Thinking process" });
  c.log = el("ol", { class: "ip-log", role: "log", "aria-live": "off", "aria-label": "Steps, oldest first" });
  c.log.addEventListener("scroll", () => { c.stick = c.log.scrollTop + c.log.clientHeight >= c.log.scrollHeight - 24; }, { passive: true });
  c.details = el("details", { class: "ip-steps" }, el("summary", { title: "Show or hide every step this task logged" }, c.count), c.log);
  c.details.open = ACTIVE.has(job.status);
  c.details.addEventListener("toggle", () => { if (c.details.open) { c.stick = true; c.log.scrollTop = c.log.scrollHeight; } });
  c.chat = el("a", { class: "btn btn-sm", title: "Open the chat this task belongs to" }, svgIcon(ICONS.chat, "size-4"), "Open chat");
  c.stop = el("button", { type: "button", class: "btn btn-sm ip-stop", title: "Stop this task (you are asked first)" }, svgIcon(ICONS.stop, "size-4"), "Stop");
  c.stop.addEventListener("click", () => stopJob(id, c.stop));
  c.dismiss = el("button", { type: "button", class: "btn-ghost btn-xs", title: "Remove this finished task from the list" }, "Dismiss");
  c.dismiss.addEventListener("click", () => dismiss([id]));
  c.node = el("article", { class: "ip-job", "aria-labelledby": `${dom}-t` },
    el("div", { class: "ip-job-head" }, c.dot, c.title, c.badge, c.elapsed),
    c.meta, c.now, c.error, c.bar, c.details,
    el("div", { class: "ip-actions" }, c.chat, c.stop, c.dismiss));
  S.cards.set(id, c);
  return c;
}

function lineNode(l) {
  const when = new Date(l.t * 1000);
  return el("li", { class: "ip-line", dataset: { level: l.level } },
    el("time", { datetime: Number.isNaN(when.getTime()) ? null : when.toISOString(), text: clock(l.t) }),
    el("span", { class: "ip-lvl", text: l.level }),
    el("span", { class: "ip-msg", text: l.message }));
}

function renderLog(c, job) {
  const log = job.log || [];
  const n = log.length;
  const label = n ? `Thinking process · ${n} step${n === 1 ? "" : "s"}`
    : job.noHistory || S.loaded.has(job.job_id) ? "Thinking process · no steps logged yet" : "Thinking process · loading…";
  setText(c.count, label);
  c.log.hidden = !n;
  const follow = c.stick;
  if (c.epoch !== (job.logEpoch || 0)) {
    c.epoch = job.logEpoch || 0;
    c.log.replaceChildren(...log.map(lineNode));
    c.lastSeq = n ? log[n - 1].seq : 0;
  } else if (n && log[n - 1].seq > c.lastSeq) {
    c.log.append(...log.filter((l) => l.seq > c.lastSeq).map(lineNode));
    c.lastSeq = log[n - 1].seq;
    while (c.log.childElementCount > LOG_MAX) c.log.firstElementChild.remove();
  }
  if (follow && c.details.open) c.log.scrollTop = c.log.scrollHeight;
}

function updateCard(c, job) {
  const st = STATUS[job.status] || STATUS.running;
  c.node.dataset.status = job.status;
  c.dot.dataset.status = job.status;
  setText(c.title, job.title || job.kind || "Task");
  c.badge.className = `badge shrink-0 ${st.badge}`;
  setText(c.badge, st.label);
  const time = elapsed(job);
  setText(c.elapsed, time.text);
  c.elapsed.title = time.title;
  const tags = [job.kind, job.model && `model ${job.model}`, job.effort && `effort ${job.effort}`,
    job.lane === "background" && "background", job.attempts > 1 && `attempt ${job.attempts}`].filter(Boolean);
  const metaKey = tags.join("|");
  if (c.metaKey !== metaKey) {
    c.metaKey = metaKey;
    c.meta.replaceChildren(...tags.map((t) => el("span", { class: "ip-tag", text: t })));
    c.meta.hidden = !tags.length;
  }
  const step = currentStep(job);
  setText(c.now, step);
  c.now.hidden = !step;
  const problem = FINAL.has(job.status) && job.status !== "succeeded" && job.status !== "cancelled" ? job.error || "It failed." : "";
  setText(c.error, problem);
  c.error.hidden = !problem;
  const running = job.status === "running";
  c.bar.hidden = !running;
  if (running) {
    const pct = Math.round(Math.max(0, Math.min(1, Number(job.progress) || 0)) * 100);
    c.bar.classList.toggle("is-indeterminate", pct <= 0);
    if (pct > 0) { c.bar.setAttribute("aria-valuenow", String(pct)); c.bar.setAttribute("aria-valuetext", `${pct}%`); c.fill.style.width = `${pct}%`; }
    else { c.bar.removeAttribute("aria-valuenow"); c.bar.setAttribute("aria-valuetext", "working"); c.fill.style.width = ""; }
  }
  c.chat.hidden = job.chat_id === null || job.chat_id === undefined;
  if (!c.chat.hidden) c.chat.href = `/chat/${encodeURIComponent(job.chat_id)}`;
  c.stop.hidden = !ACTIVE.has(job.status);
  c.dismiss.hidden = !FINAL.has(job.status);
  renderLog(c, job);
}

function groupOf(job) {
  if (FINAL.has(job.status)) return "finished";
  if (job.status === "queued" || job.status === "waiting") return "queued";
  return "running";
}

function renderNow() {
  S.frame = 0;
  if (!S.open || !S.state) return;
  const groups = { running: [], queued: [], finished: [] };
  for (const job of S.state.jobs.values()) groups[groupOf(job)].push(job);
  groups.running.sort((a, b) => (b.startedAt || 0) - (a.startedAt || 0));
  groups.queued.sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
  groups.finished.sort((a, b) => (b.finishedAt || 0) - (a.finishedAt || 0));
  const key = GROUPS.map(([g]) => `${g}:${groups[g].map((j) => j.job_id).join(",")}`).join("|");
  if (key !== S.layoutKey) {
    S.layoutKey = key;
    // Cards are kept and only moved: remember focus and scroll positions (a moved node loses both).
    const focused = S.panel.contains(document.activeElement) ? document.activeElement : null;
    const top = S.body.scrollTop;
    const scrolls = [...S.cards.values()].map((c) => [c, c.log.scrollTop]);
    const seen = new Set();
    const sections = [];
    for (const [g, title] of GROUPS) {
      if (!groups[g].length) continue;
      sections.push(el("section", { class: "ip-section", "aria-label": title },
        el("h3", { class: "ip-section-title", text: `${title} · ${groups[g].length}` }),
        groups[g].map((job) => { seen.add(job.job_id); return cardFor(job).node; })));
    }
    for (const id of [...S.cards.keys()]) if (!seen.has(id)) S.cards.delete(id);
    S.body.replaceChildren(...(sections.length ? sections : [el("div", { class: "empty py-10" },
      el("p", { class: "text-sm", text: "Nothing is running right now." }),
      el("p", { class: "max-w-xs text-xs text-ink-faint", text: "Tasks you start - chat replies, pictures, checks, device actions - show up here with every step they take." }))]));
    S.body.scrollTop = top;
    for (const [c, y] of scrolls) if (seen.has(c.id)) c.log.scrollTop = y;
    if (focused && focused.isConnected) focused.focus({ preventScroll: true });
    else if (focused) S.panel.focus({ preventScroll: true });
  }
  for (const g of Object.keys(groups)) for (const job of groups[g]) updateCard(S.cards.get(job.job_id), job);
  S.clearBtn.hidden = !groups.finished.length;
  setText(S.summary, summaryText(groups));
  for (const job of S.state.jobs.values()) queueHistory(job.job_id);
}

function tick() {
  if (!S.open) return;
  for (const [id, c] of S.cards) {
    const job = S.state.jobs.get(id);
    if (!job || !(ACTIVE.has(job.status))) continue;
    const time = elapsed(job);
    setText(c.elapsed, time.text);
    c.elapsed.title = time.title;
  }
}

async function stopJob(id, button) {
  const job = S.state.jobs.get(id);
  if (!job || !ACTIVE.has(job.status)) return;
  const what = job.title ? `“${job.title}”` : "This task";
  const ok = await confirmDialog("Stop this task?", `${what} stops now. What it already finished stays done; nothing after this step is done.`,
    { danger: true, okLabel: "Stop task", cancelLabel: "Keep running" });
  if (!ok) return;
  button.disabled = true;
  try {
    const res = await api.post(`/api/jobs/${encodeURIComponent(id)}/cancel`, {});
    toast(res && res.ok ? "Stopping - it ends in a moment." : "It had already finished.", { level: "info" });
  } catch (e) {
    button.disabled = false;
    toast((e && e.message) || "Network error", { level: "error", title: "Could not stop it" });
  }
}

/** A popover centred under the pill on wider screens, a bottom sheet on phones. */
function layout() {
  if (!S.panel) return;
  S.mode = PHONE && PHONE.matches ? "sheet" : "popover";
  S.panel.dataset.mode = S.mode;
  S.scrim.hidden = !S.open || S.mode !== "sheet";
  const p = S.panel;
  if (S.mode === "sheet") { p.style.top = ""; p.style.left = ""; p.style.width = ""; p.style.maxHeight = ""; return; }
  const pillShown = S.pill && S.pill.isConnected && S.pill.getClientRects().length;
  const anchor = pillShown ? S.pill : $(".topbar");
  const vw = document.documentElement.clientWidth;
  const width = Math.min(560, vw - 24);
  const r = anchor ? anchor.getBoundingClientRect() : { left: 0, width: vw, bottom: 56 };
  const center = pillShown ? r.left + r.width / 2 : vw / 2;
  const top = Math.round(r.bottom + 8);
  p.style.width = `${width}px`;
  p.style.left = `${Math.round(Math.max(12, Math.min(center - width / 2, vw - width - 12)))}px`;
  p.style.top = `${top}px`;
  p.style.maxHeight = `${Math.max(280, Math.round(window.innerHeight - top - 16))}px`;
}

function onKey(e) {
  if (!S.open) return;
  if (document.querySelector("#dialog-root .dialog-backdrop")) return; // a dialog above the panel owns the keys
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    closeIslandPanel();
    return;
  }
  if (e.key !== "Tab") return;
  const items = [...S.panel.querySelectorAll(FOCUSABLE)].filter((n) => n.getClientRects().length);
  if (!items.length) { e.preventDefault(); S.panel.focus(); return; }
  const at = items.indexOf(document.activeElement);
  if (at === -1 || (e.shiftKey && at === 0) || (!e.shiftKey && at === items.length - 1)) {
    e.preventDefault();
    (e.shiftKey ? (at <= 0 ? items[items.length - 1] : items[at - 1]) : items[0]).focus();
  }
}

function onOutside(e) {
  if (!S.open || S.mode !== "popover") return;
  const t = e.target;
  if (S.panel.contains(t) || (S.pill && S.pill.contains(t)) || (t.closest && t.closest("#dialog-root, #toasts"))) return;
  closeIslandPanel({ returnFocus: false });
}

export function openIslandPanel() {
  if (S.open || !S.state) return;
  if (!S.panel) build();
  S.open = true;
  S.returnFocus = document.activeElement;
  layout();
  S.panel.hidden = false;
  S.pill?.setAttribute("aria-expanded", "true");
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("pointerdown", onOutside, true);
  window.addEventListener("resize", layout);
  PHONE?.addEventListener?.("change", layout);
  S.offs.push(on("connection", ({ connected }) => { if (connected) syncFromServer(); }));
  S.layoutKey = "";
  renderNow();
  syncFromServer();
  S.timer = setInterval(tick, 1000);
  requestAnimationFrame(() => S.panel.focus());
}

export function closeIslandPanel({ returnFocus = true } = {}) {
  if (!S.open) return;
  S.open = false;
  S.seq += 1; // answers still on their way are dropped
  S.panel.hidden = true;
  S.scrim.hidden = true;
  S.pill?.setAttribute("aria-expanded", "false");
  document.removeEventListener("keydown", onKey, true);
  document.removeEventListener("pointerdown", onOutside, true);
  window.removeEventListener("resize", layout);
  PHONE?.removeEventListener?.("change", layout);
  S.offs.splice(0).forEach((off) => off());
  clearInterval(S.timer);
  if (S.frame) cancelAnimationFrame(S.frame);
  S.frame = 0;
  if (!returnFocus) return;
  const pillShown = S.pill && S.pill.isConnected && S.pill.getClientRects().length;
  const back = pillShown ? S.pill : S.returnFocus && S.returnFocus.isConnected && S.returnFocus.getClientRects().length ? S.returnFocus : null;
  back?.focus?.();
}
