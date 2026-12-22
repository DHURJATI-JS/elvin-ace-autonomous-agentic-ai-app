/*! Elvin Ace - shell.js: app chrome shared by every page.
    * queue pill + banner; disables every [data-ai-send] button while the AI queue is full (all devices)
    * notifications (bell, panel, toasts, desktop notifications for urgent ones)
    * approvals: a dialog on every device for each pending risky action (password / CONFIRM when required)
    * Dynamic Island: live activity of running jobs; clicking it opens the full view with every step (./island-panel.js)
    * presence (devices online), GPU owner, theme (light -> dark -> system), sidebar
    * "finished while you were away" summary (../away.js)
    * the devices chip opens "Your devices" (../devices-panel.js) */
import { api } from "./api.js";
import { $, $$, dialog, el, timeAgo, toast } from "./ui.js";
import { connect, on, onSync } from "./realtime.js";
import { liveList } from "./list.js";
import { setMarkdown } from "./md.js";
import { initMute, toggleMute } from "./mute.js";
import { closeTray, initAway } from "../away.js";
import { initDevicesPanel } from "../devices-panel.js";
import { initIslandPanel, jobFinished, jobStarted, recordJobLine, refreshIslandPanel, toggleIslandPanel } from "./island-panel.js";

export const state = { queue: { accepting: true, inflight: 0, limit: 4, running: 0, queued: 0 }, jobs: new Map() };

/* ---------------------------------------------------------------- queue guard */
export function applyQueue(q) {
  state.queue = q;
  const pill = $("#queue-count");
  if (pill) pill.textContent = `${q.running}${q.queued ? "+" + q.queued : ""}/${q.workers ?? 4}`;
  const dot = $("#queue-pill .pulse-dot");
  if (dot) dot.dataset.state = !q.accepting ? "full" : q.running ? "busy" : "idle";
  $("#queue-banner")?.classList.toggle("hidden", q.accepting);
  $$("[data-ai-send]").forEach((b) => {
    b.disabled = !q.accepting || b.dataset.localBusy === "1";
    b.title = q.accepting ? (b.dataset.title || "") : `AI queue full (${q.inflight}/${q.limit}) - waiting for a free worker`;
  });
  applyResources(q);
  document.dispatchEvent(new CustomEvent("elvin:queue", { detail: q }));
}

/* Resource governor (app/services/resource_governor.py): while the PC or the GPU is busy / overloaded the queue chip
   says so (why and what it does, in its title); the GPU chip's title shows the GPU's memory. */
function applyResources(q) {
  const r = q.resources;
  const qp = $("#queue-pill");
  if (!r || !qp) return;
  let tag = qp.querySelector(".res-tag");
  if (!tag) { tag = el("span", { class: "res-tag badge hidden" }); qp.append(tag); } // a word from sm up, on phones the dot's colour
  const hot = r.level !== "normal" || q.held > 0;
  tag.className = `res-tag badge ${r.level === "overloaded" ? "badge-bad" : "badge-warn"} ${hot ? "max-sm:hidden" : "hidden"}`;
  tag.textContent = q.held ? `${q.held} waiting` : r.level;
  qp.dataset.resources = r.level;
  const held = q.held ? `, ${q.held} waiting for resources` : "";
  qp.title = `AI work queue: ${q.running} running, ${q.queued} queued${held} (${q.workers ?? 4} workers)\n${r.title}`;
  const dot = qp.querySelector(".pulse-dot");
  if (dot && q.accepting && r.level === "overloaded") dot.dataset.state = "full";
  const gp = $("#gpu-pill");
  if (gp && r.gpu_title) gp.title = `Who has the GPU\n${r.gpu_title}`;
}

/* ---------------------------------------------------------------- dynamic island */
// The pill is a button: click / Enter / Space opens the full view of every running, queued and finished job with its
// live step log (core/island-panel.js). Finished jobs stay in state.jobs until dismissed there; the pill shows running ones.
let islandEl = null;
function island() {
  if (!islandEl) {
    islandEl = el("button", { title: "What Elvin is doing now - click to see every step", type: "button", class: "island hidden", "aria-haspopup": "dialog", "aria-expanded": "false", "aria-controls": "island-panel" });
    islandEl.addEventListener("click", () => toggleIslandPanel(islandEl));
    ($("#topbar-main") || $(".topbar"))?.append(islandEl);
  }
  refreshIslandPanel();
  const running = [...state.jobs.values()].filter((j) => j.status === "running");
  if (!running.length) { islandEl.classList.add("hidden"); return; }
  const j = running[running.length - 1];
  islandEl.replaceChildren(...[
    el("span", { class: "pulse-dot", dataset: { state: "busy" } }),
    el("span", { class: "truncate max-w-[22vw]", text: j.message || j.title || "Working…" }),
    el("span", { class: "bar" }, el("i", {})),
    running.length > 1 ? el("span", { class: "text-white/60", text: `+${running.length - 1}` }) : null,
  ].filter(Boolean));
  const bar = islandEl.querySelector(".bar > i");
  if (bar) bar.style.width = `${Math.round((j.progress || 0.08) * 100)}%`;
  const tasks = running.length === 1 ? "1 task" : running.length + " tasks"; // no nested template: minifier-safe
  const label = `${tasks} running - now: ${j.message || j.title || "working"}`;
  islandEl.title = `${label}. Click for the full view: every task, its progress and each step it takes.`;
  islandEl.setAttribute("aria-label", `${label}. Show every task and its steps`);
  islandEl.classList.remove("hidden");
}

/* ---------------------------------------------------------------- notifications */
let unread = 0;
let waiting = 0; // requests that wait for the user's decision: counted on the bell too
const BELL_TITLE = "Notifications - alerts, finished work and messages from Elvin";
function setUnread(n, forDecision = waiting) {
  unread = Math.max(0, n);
  waiting = Math.max(0, forDecision);
  const badge = $("#notif-count");
  if (!badge) return;
  const total = unread + waiting;
  badge.textContent = total > 99 ? "99+" : String(total);
  badge.classList.toggle("hidden", total === 0);
  const asks = waiting === 1 ? "1 request waits" : `${waiting} requests wait`;
  $("#notif-button")?.setAttribute("title", waiting ? `${BELL_TITLE}\n${asks} for your decision` : BELL_TITLE);
}

/* The bell panel: unread first, 20 at a time and more while scrolling (core/list.js), all or only the unread ones. */
let notifs = null;
let requests = null;
const notifPanelOpen = () => $("#notif-panel")?.classList.contains("hidden") === false;

function loadNotifications() {
  const box = $("#notif-list");
  if (!box) return;
  loadWaiting();
  if (notifs) { notifs.reload(); return; }
  notifs = liveList({ container: box, url: "/api/notifications", limit: 20, render: notifRow,
    empty: (p) => (p.unread ? "Nothing unread - you have seen everything." : "No notifications yet."),
    onLoaded: (page) => setUnread(page.unread || 0, page.waiting || 0) });
}

/** Above the notifications: every request that waits for a decision, also the ones put off with "Later". */
function loadWaiting() {
  const box = $("#notif-waiting");
  if (!box) return;
  if (requests) { requests.reload(); return; }
  requests = liveList({ container: $("#notif-waiting-list"), url: "/api/approvals", params: { status: "pending" }, limit: 10,
    render: waitingRow, empty: "", onLoaded: (page, items) => box.classList.toggle("hidden", items.size === 0) });
}

function waitingRow(a) {
  const until = a.expires_at ? `waits until ${shortTime(a.expires_at)}` : "waits for you";
  const row = el("button", { type: "button", class: "block w-full px-4 py-2 text-left transition hover:bg-surface-2", dataset: { waiting: a.id },
    title: "Open this request: see the details, then approve or decline it" },
    el("span", { class: "block break-words text-sm font-medium text-ink", text: a.title }),
    el("span", { class: "block text-[11px] text-ink-faint", text: `risk: ${a.risk} · ${until}` }));
  row.addEventListener("click", () => { $("#notif-panel")?.classList.add("hidden"); showApproval(a); });
  return row;
}

function shortTime(iso) {
  const t = new Date(iso);
  const sameDay = t.toDateString() === new Date().toDateString();
  return t.toLocaleString([], sameDay ? { timeStyle: "short" } : { dateStyle: "medium", timeStyle: "short" });
}

/** Something changed (another device read one, a new one came in): the open panel refreshes, a closed one its number. */
function notificationsChanged() {
  if (notifPanelOpen()) loadNotifications();
  else api.get("/api/notifications?limit=1").then((p) => setUnread(p.unread || 0, p.waiting || 0)).catch(() => {});
}

function notifRow(n) {
  const tone = { urgent: "text-bad", warn: "text-warn", success: "text-ok" }[n.level] || "text-brand-400";
  const row = el("a", { class: "block border-b border-line px-4 py-3 transition hover:bg-surface-2", href: n.link || "/chat",
    "aria-label": `${n.read ? "" : "Unread: "}${n.title}`, dataset: { notification: n.id } },
    el("div", { class: "flex items-start gap-2" },
      el("span", { class: `mt-1.5 size-2 shrink-0 rounded-full ${n.read ? "bg-surface-3" : "bg-brand-500"}`, title: n.read ? "Read" : "Not read yet" }),
      el("span", { class: `min-w-0 flex-1 break-words text-sm ${n.read ? "text-ink-muted" : `font-medium ${tone}`}`, text: n.title }),
      el("span", { class: "shrink-0 whitespace-nowrap text-[11px] text-ink-faint", text: timeAgo(n.created_at), title: n.created_at ? new Date(n.created_at).toLocaleString() : "" })),
    n.body ? el("div", { class: "mt-1 break-words pl-4 text-[13px] text-ink-muted line-clamp-3", text: n.body }) : null);
  row.addEventListener("click", (e) => openNotification(n, e));
  row.addEventListener("auxclick", (e) => { if (e.button === 1) readNotification(n); }); // middle click: a new tab
  return row;
}

function readNotification(n) {
  if (n.read || !n.id) return Promise.resolve();
  n.read = true;
  setUnread(unread - 1);
  return api.post("/api/notifications/read", { ids: [n.id] }).catch(() => { /* offline: it stays unread */ });
}

/** A click on a notification (or "Open" on its toast): marks it read on every device and opens what it is about. */
export async function openNotification(n, event = null) {
  const url = new URL(n.link || "/chat", location.href);
  const saved = readNotification(n);
  if (event && (event.ctrlKey || event.metaKey || event.shiftKey)) return; // the browser opens its own tab or window
  event?.preventDefault();
  if (url.origin !== location.origin) { window.open(url.href, "_blank", "noopener"); return; }
  await Promise.race([saved, new Promise((done) => setTimeout(done, 800))]); // a slow server never holds the page back
  $("#notif-panel")?.classList.add("hidden");
  if (url.pathname !== location.pathname || url.search !== location.search) location.assign(url.href);
  else if (url.hash !== location.hash) location.hash = url.hash; // this page, another part: pages follow hashchange
  else location.reload();
}

function desktopNotify(title, body) {
  if (!("Notification" in window) || document.visibilityState === "visible") return;
  if (Notification.permission === "granted") new Notification(title, { body, icon: "/static/img/favicon.svg" });
}

/* ---------------------------------------------------------------- approvals */
const shownApprovals = new Set(); // open on this page, or decided here
const openApprovals = new Map(); // approval id -> open dialog (closable when another device decides)
const DECIDED_ELSEWHERE = "__decided_elsewhere__";
const MAX_APPROVAL_TRIES = 3;

// "Later" (or Esc) decides nothing: the request goes on waiting under the bell and in its chat, and does not open by
// itself again in this browser.
const PUT_OFF_KEY = "elvin.approvals.later";
const putOff = new Set();
try { for (const id of JSON.parse(localStorage.getItem(PUT_OFF_KEY) || "[]")) putOff.add(id); } catch { /* storage blocked */ }
function savePutOff() {
  try { localStorage.setItem(PUT_OFF_KEY, JSON.stringify([...putOff].slice(-200))); } catch { /* storage blocked */ }
}

function decideLater(a) {
  shownApprovals.delete(a.id); // the bell and the chat's button open it again
  putOff.add(a.id);
  savePutOff();
  toast(`It waits under the bell${a.expires_at ? ` until ${shortTime(a.expires_at)}` : ""}.`, { level: "info", title: "Nothing was decided" });
  waitingChanged();
}

let waitingTimer = null;
function waitingChanged() { // a burst of events (this device's answer, the server's message about it) asks once
  clearTimeout(waitingTimer);
  waitingTimer = setTimeout(notificationsChanged, 250);
}

/** The list of a request that names its things one by one ("delete these songs"): a tick each, and only what stays
    ticked is done (app/services/approvals.py choose). Returns the node, the ticked ids and a way to follow changes. */
function pickList(pick) {
  const boxes = pick.items.map((i) => el("input", { type: "checkbox", class: "size-4 shrink-0 accent-brand-500", checked: !!i.on, dataset: { id: i.id }, "aria-label": i.label }));
  const count = el("span", { class: "text-xs text-ink-muted", "aria-live": "polite" });
  const ids = () => boxes.filter((b) => b.checked).map((b) => Number(b.dataset.id));
  let changed = () => {};
  const refresh = () => { count.textContent = `${ids().length} of ${boxes.length} ${pick.what || "things"} ticked`; changed(ids().length); };
  const all = (on) => () => { boxes.forEach((b) => { b.checked = on; }); refresh(); };
  const rows = pick.items.map((i, n) => el("label", { class: "flex items-start gap-3 rounded-lg px-2 py-1.5 hover:bg-surface-2 cursor-pointer", title: "Only what is ticked is deleted" },
    el("span", { class: "pt-0.5" }, boxes[n]),
    el("span", { class: "min-w-0" }, el("span", { class: "block text-sm text-ink break-words", text: i.label }),
      i.detail ? el("span", { class: "block text-xs text-ink-muted break-words", text: i.detail }) : null)));
  boxes.forEach((b) => b.addEventListener("change", refresh));
  const node = el("div", { class: "space-y-2", dataset: { pick: "1" } },
    el("div", { class: "max-h-64 overflow-auto rounded-xl border border-line p-1" }, rows),
    el("div", { class: "flex flex-wrap items-center gap-2" }, count, boxes.length > 1 ? [
      el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Tick all", title: "Tick everything in the list", onclick: all(true) }),
      el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Tick none", title: "Take every tick away", onclick: all(false) })] : null));
  return { node, ids, follow: (fn) => { changed = fn; refresh(); } };
}

export async function showApproval(a) {
  if (!a || a.status !== "pending" || shownApprovals.has(a.id)) return;
  shownApprovals.add(a.id);
  const body = el("div", { class: "space-y-3" });
  if (a.summary) {
    const s = el("div", { class: "prose-chat text-ink" });
    setMarkdown(s, a.summary);
    body.append(s);
  }
  const pv = a.preview || {};
  if (pv.image) body.append(el("img", { src: pv.image, alt: "Preview", class: "rounded-xl border border-line max-h-64 mx-auto" }));
  if (pv.text) body.append(el("pre", { class: "rounded-xl bg-surface-2 p-3 text-xs whitespace-pre-wrap max-h-56 overflow-auto", text: pv.text }));
  if (pv.diff) body.append(el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-xs whitespace-pre overflow-auto max-h-72", text: pv.diff }));
  const pick = pv.pick?.items?.length ? pickList(pv.pick) : null;
  if (pick) body.append(pick.node);
  if (pv.items) body.append(el("ul", { class: "list-disc pl-5 text-sm" }, pv.items.map((i) => el("li", { text: i }))));
  body.append(el("div", { class: "flex flex-wrap gap-2 text-[11px]" },
    el("span", { class: `badge ${a.risk === "critical" || a.risk === "high" ? "badge-bad" : a.risk === "medium" ? "badge-warn" : "badge-ok"}`, text: `risk: ${a.risk}` }),
    a.skill ? el("span", { class: "badge badge-brand", text: `skill: ${a.skill}` }) : null,
    el("span", { class: "badge", text: a.kind })));
  let problem = null;
  for (let attempt = 1; attempt <= MAX_APPROVAL_TRIES; attempt++) {
    const content = problem ? el("div", { class: "space-y-3" }, el("div", { class: "alert alert-error text-sm", text: problem }), body) : body;
    const shown = dialog({
      title: a.title, body: content, tone: a.risk === "critical" || a.risk === "high" ? "warn" : "info", wide: !!(pv.diff || pv.image),
      input: a.requires_password ? { label: "Your password (required for this action)", type: "password", required: true } : null,
      confirmText: a.double_confirm ? "CONFIRM" : null, dismissable: "escape", returnConfirm: true,
      actions: [{ label: "Later", value: null, kind: "ghost", aside: true, title: "Decide later (Esc): nothing happens until then, the request waits under the bell" },
        { label: "Decline", value: false, kind: "ghost", title: "Refuse it: nothing is done" },
        { label: "Approve", value: true, kind: a.risk === "low" ? "primary" : "danger", title: "Allow exactly this action, once" }],
    });
    openApprovals.set(a.id, shown);
    pick?.follow((n) => shown.enable?.(true, n > 0));
    const result = await shown;
    openApprovals.delete(a.id);
    if (result === DECIDED_ELSEWHERE) return; // another device decided it: that device runs it
    if (result === null) { decideLater(a); return; }
    const approve = result === true || (result && typeof result === "object");
    try {
      // The server checks the password and the typed CONFIRM itself: send exactly what was typed.
      await api.post(`/api/approvals/${a.id}`, { approve, password: result?.value || "", confirm_text: result?.confirm || "",
        ...(pick ? { picked: pick.ids() } : {}) });
      toast(approve ? "Approved - running it now." : "Declined - nothing was done.", { level: approve ? "success" : "info" });
      if (putOff.delete(a.id)) savePutOff();
      waitingChanged();
      return;
    } catch (e) {
      if (e.status === 409 || e.status === 404) { toast(e.message, { level: "info" }); waitingChanged(); return; }
      if (approve && (e.status === 403 || e.status === 400) && attempt < MAX_APPROVAL_TRIES) {
        problem = `${e.message} Try again (${MAX_APPROVAL_TRIES - attempt} left), or decline.`;
        continue; // same approval, same dialog again - never a second request
      }
      shownApprovals.delete(a.id);
      toast(`${e.message} The request is still waiting - open it again from the bell.`, { level: "error", title: "Approval failed" });
      return;
    }
  }
}

/** A page may take a new approval first (live talk's 5-second voice window): fn(approval) returns true to keep
    the shell's dialog closed for now - that page then calls showApproval() itself, or the decision arrives.
    Returns a function that removes the hook. */
const deferrers = new Set();
export function deferApproval(fn) {
  deferrers.add(fn);
  return () => deferrers.delete(fn);
}

function deferredByPage(a) {
  for (const fn of deferrers) {
    try { if (fn(a)) return true; } catch (e) { console.error(e); }
  }
  return false;
}

/** Another device approved/declined (or it expired): close this device's open dialog for it. */
function approvalDecided(a) {
  if (putOff.delete(a.id)) savePutOff();
  waitingChanged();
  const shown = openApprovals.get(a.id);
  if (!shown) return;
  openApprovals.delete(a.id);
  shown.close(DECIDED_ELSEWHERE);
  const verb = { executed: "approved", failed: "approved (it failed)" }[a.status] || a.status;
  toast(a.status === "expired" ? `“${a.title}” expired.` : `“${a.title}” was ${verb} on another device.`, { level: "info" });
}

/** Opens what waits for a decision, one after the other. ``again``: also what was put off (the user asked to see all). */
async function loadPendingApprovals({ again = false } = {}) {
  const asked = new Set(); // put off again just now: not a second time in this round
  try {
    for (let offset = 0; offset !== null;) { // every one that waits, not only the first page
      const page = await api.get(`/api/approvals?status=pending&limit=20&offset=${offset}`);
      const fresh = page.items.filter((a) => !shownApprovals.has(a.id) && !asked.has(a.id) && (again || !putOff.has(a.id))).reverse();
      for (const a of fresh) { asked.add(a.id); await showApproval(a); }
      offset = fresh.length ? 0 : page.next_offset; // decided ones left the list: read it from the start again
    }
  } catch { /* ignore */ }
}

/* ---------------------------------------------------------------- theme / sidebar */
// The top-bar button cycles light -> dark -> system (follows the OS), NEURONYX style. The choice is this browser's:
// a cookie the server renders <html> from (no flash on reload) plus localStorage; Settings -> Appearance sets the
// account theme that every device follows (palette.js applies it through setTheme too).
export const THEMES = ["light", "dark", "system"];
const THEME_LABELS = { light: "light", dark: "dark", system: "system (follows your OS)" };
const darkQuery = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : null;

export function currentTheme() {
  const t = document.documentElement.dataset.theme;
  if (THEMES.includes(t)) return t;
  return document.documentElement.classList.contains("dark") ? "dark" : "light";
}

function syncThemeButtons() {
  const theme = currentTheme();
  const next = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
  $$('[data-action="toggle-theme"]').forEach((b) => {
    b.title = `Theme: ${THEME_LABELS[theme]} - click for ${next} (t t)`;
    b.setAttribute("aria-label", `Theme: ${theme}. Switch to ${next}`);
    b.dataset.themeMode = theme;
    b.classList.add("relative");
    let badge = b.querySelector(".theme-auto");
    if (!badge) {
      badge = el("span", { class: "theme-auto absolute bottom-0.5 right-0.5 hidden rounded-full bg-brand-500 px-1 text-[9px] font-semibold leading-[13px] text-white", "aria-hidden": "true", text: "A" });
      b.append(badge);
    }
    badge.classList.toggle("hidden", theme !== "system");
  });
}

export function setTheme(next, { announce = false } = {}) {
  if (!THEMES.includes(next)) return;
  const root = document.documentElement;
  root.dataset.theme = next;
  root.classList.toggle("dark", next === "dark" || (next === "system" && !!darkQuery?.matches));
  document.cookie = `theme=${next}; path=/; max-age=${3600 * 24 * 365}; samesite=lax`;
  try { localStorage.setItem("elvin.theme", next); } catch { /* storage blocked */ }
  syncThemeButtons();
  document.dispatchEvent(new CustomEvent("elvin:theme", { detail: { theme: next } }));
  if (announce) toast(`Theme: ${THEME_LABELS[next]}`, { level: "info", timeout: 1800 });
}

export function cycleTheme() {
  setTheme(THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length], { announce: true });
}

function initTheme() {
  let stored = null;
  try { stored = localStorage.getItem("elvin.theme"); } catch { /* storage blocked */ }
  // The cookie is what the server renders from; if it is gone (cleared), the browser's own copy restores it.
  if (!/(^|;\s*)theme=/.test(document.cookie) && THEMES.includes(stored)) setTheme(stored);
  syncThemeButtons();
  const follow = () => { if (currentTheme() === "system") document.documentElement.classList.toggle("dark", !!darkQuery?.matches); };
  darkQuery?.addEventListener?.("change", follow);
}

function wireChrome() {
  document.addEventListener("click", (e) => {
    const t = e.target.closest("[data-action]");
    if (!t) return;
    const action = t.dataset.action;
    if (action === "toggle-theme") cycleTheme();
    if (action === "toggle-mute") toggleMute({ announce: true });
    if (action === "open-sidebar") $("#sidebar")?.classList.add("is-open");
    if (action === "close-sidebar") $("#sidebar")?.classList.remove("is-open");
    if (action === "toggle-notifications") {
      const p = $("#notif-panel");
      p?.classList.toggle("hidden");
      if (p && !p.classList.contains("hidden")) { closeTray(); loadNotifications(); } // the summary would cover the panel
      if ("Notification" in window && Notification.permission === "default") Notification.requestPermission();
    }
    if (action === "notif-read-all") api.post("/api/notifications/read", {}).then(() => { setUnread(0); loadNotifications(); }).catch((err) => toast(err.message, { level: "error" }));
    if (action === "notif-filter") {
      $$('[data-action="notif-filter"]').forEach((b) => b.setAttribute("aria-pressed", String(b === t)));
      notifs?.setParams({ unread: t.dataset.filter ? "true" : "" });
    }
  });
  document.addEventListener("mousedown", (e) => {
    const p = $("#notif-panel");
    if (p && !p.classList.contains("hidden") && !p.contains(e.target) && !e.target.closest("#notif-button")) p.classList.add("hidden");
  });
}

/* ---------------------------------------------------------------- init */
export function initShell() {
  if (!document.body.dataset.user) return;
  connect();
  wireChrome();
  initTheme();
  initMute();
  // "Finished while you were away": one tray when this browser comes back after 10+ minutes (js/away.js).
  initAway({ reviewApprovals: () => loadPendingApprovals({ again: true }) });
  // The top bar's devices chip: this browser, every signed-in browser, the paired computers and what "this device"
  // means to Elvin from here (js/devices-panel.js).
  initDevicesPanel();
  // The activity pill's full view; jobs already running when this page loaded go into the pill (core/island-panel.js).
  initIslandPanel({ state, render: island });
  on("queue", applyQueue);
  on("connection", ({ connected }) => {
    const dot = $("#queue-pill .pulse-dot");
    if (dot && !connected) dot.dataset.state = "down";
    if (connected) { api.get("/api/queue").then(applyQueue).catch(() => {}); loadPendingApprovals(); }
  });
  on("notify", (n) => {
    setUnread(unread + 1);
    toast(n.body || "", { title: n.title, level: n.level === "urgent" ? "urgent" : n.level || "info",
      timeout: n.level === "urgent" ? 0 : 6000, action: n.link ? { label: "Open", run: () => openNotification(n) } : null });
    if (n.level === "urgent" || n.level === "warn") desktopNotify(n.title, n.body || "");
    if (notifPanelOpen()) loadNotifications();
  });
  on("approval", (a) => {
    if (a.status !== "pending") { approvalDecided(a); return; }
    waitingChanged();
    if (deferredByPage(a)) return;
    showApproval(a);
    desktopNotify("Approval needed", a.title);
  });
  onSync("approval", (msg) => { if (msg.data && msg.data.status !== "pending") approvalDecided(msg.data); });
  on("presence", (list) => {
    const n = list?.length || 1;
    const c = $("#devices-count");
    if (c) c.textContent = String(n);
    const txt = $("#presence-text");
    if (txt) txt.textContent = n > 1 ? `${n} devices online` : "this device";
  });
  on("job.start", (j) => { jobStarted(j); island(); });
  on("job.progress", (j) => { const x = state.jobs.get(j.job_id); if (x) { x.progress = j.progress; if (j.message) x.message = j.message; island(); } });
  on("terminal", (line) => {
    const job = line.job_id ? state.jobs.get(line.job_id) : null;
    if (job && line.level !== "debug") { // every line goes into the job's step log (the full view shows it)
      recordJobLine(job, line);
      if (line.level === "step" || line.level === "warn") job.message = line.message;
      island();
    }
    if (line.source === "models") {
      const owner = $("#gpu-owner");
      if (owner && /handed over to (\w+)/.test(line.message)) owner.textContent = `GPU: ${RegExp.$1}`;
      if (owner && /given back/.test(line.message)) owner.textContent = "GPU: Gemma";
    }
  });
  on("job.done", (j) => { jobFinished(j); island(); }); // kept (finished) until dismissed in the full view
  onSync("notification", notificationsChanged);
  api.get("/api/queue").then(applyQueue).catch(() => {});
  api.get("/api/notifications?limit=1").then((p) => setUnread(p.unread || 0, p.waiting || 0)).catch(() => {});
  api.get("/api/gpu").then((g) => { const o = $("#gpu-owner"); if (o) o.textContent = `GPU: ${g.owner}`; }).catch(() => {});
  api.get("/api/presence").then((l) => { const c = $("#devices-count"); if (c) c.textContent = String(l.length || 1); }).catch(() => {});
}
