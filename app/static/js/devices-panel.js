/*! Elvin Ace - devices-panel.js: "Your devices", opened by the devices chip in the top bar (core/shell.js starts it
    on every page). It shows this browser, the paired computers and every signed-in browser, and how the AI
    recognises them: what "this device" / "my device" / "my PC" / "here" mean when you chat from this browser (and
    from each other browser), and which phrases pick each computer. The server answers with the planner's own
    resolver (GET /api/devices/recognition, app/services/device_recognition.py), so the panel always matches what
    Elvin will do. It only reads: managing (sign out, block, pair, This PC) stays on the Devices page.
    * a popover anchored to the chip on wider screens, a bottom sheet on phones (under 640 px);
    * keyboard: Esc closes, Tab stays inside while it is open, focus returns to the chip;
    * live while open: presence, device status and the device / session / block / This PC syncs refresh it;
    * the browser list is paged like every list (core/list.js liveList on /api/devices/recognition/sessions). */
import { api } from "./core/api.js";
import { $, debounce, el, svgIcon, timeAgo } from "./core/ui.js";
import { on, onSync } from "./core/realtime.js";
import { liveList } from "./core/list.js";

const PHONE = window.matchMedia ? window.matchMedia("(max-width: 639.98px)") : null;
const FOCUSABLE = "a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex='-1'])";
const ICONS = {
  devices: "M4 4h10a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM6 18h6M18 8h3a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-3a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z",
  close: "M6 6l12 12M18 6 6 18",
  arrow: "M5 12h14M13 6l6 6-6 6",
  info: "M12 8h.01M11 12h1v4h1M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
};
const BASE = "fixed z-50 flex flex-col overflow-hidden border-line bg-surface-1/95 text-sm text-ink shadow-2xl backdrop-blur-xl outline-none";
const POPOVER = BASE + " w-[min(440px,calc(100vw-24px))] rounded-2xl border animate-pop";
const SHEET = BASE + " inset-x-0 bottom-0 max-h-[88dvh] rounded-t-2xl border-t pb-[env(safe-area-inset-bottom)] animate-rise";
const PAIR_TITLES = { pair: "Nothing to control here yet", start: "This PC's agent is not running" };
const ASK_TITLES = { ask: "Elvin asks which device you mean", none: "No device matches" };

const S = {
  chip: null, panel: null, scrim: null, handle: null, closeBtn: null, summary: null, thisBox: null, agentsBox: null,
  note: null, sessions: null, open: false, mode: "popover", data: null, seq: 0, list: null, offs: [],
};

/* ------------------------------------------------------------------ small pieces */
/** replaceChildren() turns null into the text "null": drop empty slots first. */
function fill(node, ...kids) { node.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false)); }
const quote = (text) => "“" + text + "”";
const plural = (n, one, many) => n + " " + (n === 1 ? one : many);

function heading(id, text, extra = null) {
  return el("div", { class: "flex items-center gap-2" },
    el("h3", { id, class: "text-[11px] font-semibold uppercase tracking-[.12em] text-ink-faint", text }), extra);
}
function dot(online, blocked = false) {
  return el("span", { class: "size-2 shrink-0 rounded-full " + (blocked ? "bg-bad" : online ? "bg-ok" : "bg-surface-3"), "aria-hidden": "true" });
}
function stateBadge(d) {
  if (d.blocked) return el("span", { class: "badge badge-bad shrink-0", text: "blocked" });
  return el("span", { class: "badge shrink-0 " + (d.online ? "badge-ok" : ""), text: d.online ? "online" : "offline" });
}
function phraseChip(phrase) {
  return el("span", { class: "inline-flex max-w-full items-center rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[11.5px] leading-5 text-ink break-all", text: quote(phrase) });
}
function arrow() {
  return el("span", { class: "shrink-0 text-ink-faint", "aria-hidden": "true" }, svgIcon(ICONS.arrow, "size-3.5"));
}
function skeleton(height) { return el("div", { class: "skeleton " + height }); }
function warnLine(text) {
  return el("p", { class: "rounded-lg bg-warn/10 px-2 py-1 text-xs text-ink break-words", text });
}

/* ------------------------------------------------------------------ what the resolver answered */
/** The approval card the device tools would show (pairing / starting This PC) - described, never created here. */
function offerView(offer) {
  if (!offer) return null;
  if (!offer.title) return el("p", { class: "text-xs text-ink-muted break-words", text: offer.text });
  return el("div", { class: "space-y-1 rounded-lg border border-brand-500/25 bg-brand-500/10 px-2.5 py-2 text-xs" },
    el("p", { class: "text-ink" }, "Elvin asks first, with an approval card: ", el("strong", { class: "font-semibold", text: quote(offer.title) })),
    el("p", { class: "text-ink-muted break-words", text: offer.text }));
}

/** One answer in full: the device it picks (and whether it can run anything now), "Which device?", or the offer. */
function outcomeView(o) {
  if (o.outcome === "device") {
    const d = o.device;
    return el("div", { class: "space-y-1.5" },
      el("div", { class: "flex flex-wrap items-center gap-1.5" }, arrow(),
        el("span", { class: "font-medium text-ink break-words", text: d.name }),
        d.this_pc ? el("span", { class: "badge badge-brand", text: "This PC" }) : null, stateBadge(d)),
      o.ready ? el("p", { class: "text-xs text-ink-muted", text: "Requests like “open Notepad on this device” run there." }) : null,
      o.message ? warnLine(o.message) : null,
      offerView(o.offer));
  }
  const title = o.outcome === "pair" ? PAIR_TITLES[o.offer && o.offer.kind] || PAIR_TITLES.pair : ASK_TITLES[o.outcome] || o.outcome;
  return el("div", { class: "space-y-1.5" },
    el("div", { class: "flex items-center gap-1.5" }, arrow(), el("span", { class: "font-medium text-ink", text: title })),
    o.message ? el(o.outcome === "ask" ? "blockquote" : "p", {
      class: "text-xs text-ink-muted break-words" + (o.outcome === "ask" ? " border-l-2 border-brand-500/60 pl-2.5" : ""), text: o.message }) : null,
    offerView(o.offer));
}

/** One line for a browser row: "this device" from there -> the answer; the resolver's words behind "details". */
function compactOutcome(o, current) {
  const lead = el("span", { class: "text-ink-muted", text: quote("this device") + (current ? " from here" : " from there") });
  let target;
  if (!o) target = "unknown";
  else if (o.outcome === "device") target = o.device.name + (o.ready ? "" : o.device.blocked ? " (blocked)" : " (offline)");
  else if (o.outcome === "pair") target = o.offer && o.offer.title ? "asks to " + (o.offer.kind === "start" ? "start" : "pair") + " This PC first" : "nothing to control";
  else if (o.outcome === "ask") target = "asks " + quote("Which device?");
  else target = "no match";
  const parts = [lead, arrow(), el("span", { class: "font-medium text-ink break-words", text: target })];
  const why = o && o.message && !(o.outcome === "device" && o.ready);
  if (!why) return el("div", { class: "flex flex-wrap items-center gap-1 text-xs" }, parts);
  return el("details", { class: "text-xs" },
    el("summary", { title: "Show how Elvin understands “this device” from here", class: "flex cursor-pointer flex-wrap items-center gap-1 rounded py-1" }, parts,
      el("span", { class: "text-brand-400 underline underline-offset-2", text: "details" })),
    el("p", { class: "mt-1 border-l-2 border-line pl-2.5 text-ink-muted break-words", text: o.message }),
    o.offer && o.offer.title ? el("p", { class: "mt-1 pl-3 text-ink-muted", text: "Approval card: " + quote(o.offer.title) }) : null);
}

/* ------------------------------------------------------------------ sections */
function renderThis(d) {
  const b = d.this_browser || {};
  const o = d.origin || {};
  const groups = [];
  for (const p of d.this_device.phrases) { // phrases the resolver answered alike share one answer
    const key = [p.outcome, p.device ? p.device.id : "", p.offer ? p.offer.kind : ""].join("|");
    let group = groups.find((g) => g.key === key);
    if (!group) { group = { key, phrases: [], answer: p }; groups.push(group); }
    group.phrases.push(p.phrase);
  }
  const facts = [o.ip || b.ip, b.created_at ? "signed in " + timeAgo(b.created_at) : "",
    b.tabs ? plural(b.tabs, "tab", "tabs") + " open" : ""].filter(Boolean).join(" · ");
  const also = d.this_device.also || [];
  fill(S.thisBox, heading("dp-this", "This browser"),
    el("div", { class: "space-y-2.5 rounded-xl border border-brand-500/30 bg-brand-500/5 p-3" },
      el("div", { class: "space-y-0.5" },
        el("div", { class: "flex flex-wrap items-center gap-1.5" }, dot(true, b.blocked),
          el("span", { class: "font-medium text-ink break-words", text: b.label || o.label || "This browser" }),
          el("span", { class: "badge badge-brand", text: "you are here" }),
          o.this_pc ? el("span", { class: "badge", text: "on the PC Elvin runs on" }) : null),
        facts ? el("div", { class: "text-xs text-ink-faint break-all", text: facts }) : null),
      el("div", { class: "space-y-2 border-t border-line pt-2.5" },
        el("p", { class: "text-xs font-medium text-ink-muted", text: "How Elvin reads you when you chat from here" }),
        groups.map((g) => el("div", { class: "space-y-1.5" },
          el("div", { class: "flex flex-wrap gap-1" }, g.phrases.map(phraseChip)),
          outcomeView(g.answer))),
        also.length ? el("p", { class: "text-[11px] text-ink-faint", text: "Same for " + also.map(quote).join(", ") + "." }) : null)));
}

function agentCard(a) {
  const where = [a.os, a.hostname && a.hostname !== a.name ? a.hostname : "", a.last_ip].filter(Boolean).join(" · ");
  const seen = a.online ? "" : a.last_seen_at ? "last seen " + timeAgo(a.last_seen_at) : "never connected";
  const reports = (a.addresses || []).filter((x) => x !== a.last_ip);
  return el("li", { class: "space-y-1.5 rounded-xl border p-3 " + (a.this_device_here ? "border-brand-500/40 bg-brand-500/5" : "border-line") },
    el("div", { class: "flex min-w-0 items-center gap-2" }, dot(a.online, a.blocked),
      el("span", { class: "min-w-0 truncate font-medium text-ink", text: a.name, title: a.name }),
      a.this_pc ? el("span", { class: "badge badge-brand shrink-0", text: "This PC" }) : null,
      el("span", { class: "ml-auto flex shrink-0" }, stateBadge(a))),
    where || seen ? el("div", { class: "text-xs text-ink-faint break-all", text: [where, seen].filter(Boolean).join(" · ") }) : null,
    reports.length ? el("div", { class: "text-xs text-ink-faint break-all", text: "Reports " + reports.join(", ") }) : null,
    a.message ? warnLine(a.message) : null,
    el("div", { class: "flex flex-wrap items-center gap-1" },
      el("span", { class: "mr-0.5 text-xs text-ink-muted", text: a.phrases.length ? "Elvin picks it for" : "No phrase picks it from here: its name is not unique - rename it on the Devices page." }),
      a.phrases.map(phraseChip)));
}

function renderAgents(d) {
  const c = d.counts;
  const exts = d.extensions || [];
  fill(S.agentsBox,
    heading("dp-agents", "Computers Elvin can control",
      c.agents ? el("span", { class: "ml-auto text-[11px] text-ink-faint", text: c.agents_online + " of " + c.agents + " online" }) : null),
    d.agents.length ? el("p", { class: "text-[11px] text-ink-faint", text: "Phrases as Elvin reads them when you chat from this browser: “this device” and similar phrases depend on where you chat from, names never do." }) : null,
    d.agents.length ? el("ul", { class: "space-y-2" }, d.agents.map(agentCard))
      : el("p", { class: "rounded-xl border border-dashed border-line p-3 text-xs text-ink-muted", text: "No computer is paired yet, so Elvin cannot control any device. Pair one (or this PC) on the Devices page." }),
    exts.length ? el("div", { class: "space-y-1.5 rounded-xl border border-line p-3" },
      el("div", { class: "text-xs font-medium text-ink-muted", text: "Browser extensions" }),
      el("ul", { class: "flex flex-wrap gap-x-3 gap-y-1" }, exts.map((x) => el("li", { class: "inline-flex min-w-0 items-center gap-1.5 text-xs text-ink" },
        dot(x.online, x.blocked), el("span", { class: "break-all", text: x.name })))),
      el("p", { class: "text-[11px] text-ink-faint", text: d.notes.extensions })) : null);
}

function renderNote(d) {
  S.note.hidden = false;
  fill(S.note, el("span", { class: "mt-0.5 shrink-0 text-brand-400", "aria-hidden": "true" }, svgIcon(ICONS.info, "size-4")),
    el("p", { class: "min-w-0" }, d.notes.browsers + " ",
      el("a", { title: "Open the Devices page and connect a computer", class: "font-medium text-brand-400 underline underline-offset-2", href: "/devices", text: "Pair a computer" })));
}

function sessionRow(s) {
  const state = s.online ? "online (" + plural(s.tabs, "tab", "tabs") + ")" : "seen " + timeAgo(s.last_seen_at);
  return el("div", { class: "mb-2 space-y-1 rounded-xl border p-3 last:mb-0 " + (s.current ? "border-brand-500/30 bg-brand-500/5" : "border-line") },
    el("div", { class: "flex min-w-0 items-center gap-2" }, dot(s.online, s.blocked),
      el("span", { class: "min-w-0 truncate font-medium text-ink", text: s.label, title: s.label }),
      s.current ? el("span", { class: "badge badge-brand shrink-0", text: "this browser" }) : null,
      s.blocked ? el("span", { class: "badge badge-bad shrink-0", text: "blocked" }) : null),
    el("div", { class: "text-xs text-ink-faint break-all", text: [s.live_ip || s.ip || "?", state, "signed in " + timeAgo(s.created_at)].join(" · ") }),
    compactOutcome(s.this_device, s.current));
}

function render(d) {
  const c = d.counts;
  S.summary.textContent = [plural(c.browsers_online, "browser", "browsers") + " online", c.sessions + " signed in",
    c.agents ? c.agents_online + " of " + plural(c.agents, "computer", "computers") + " online" : "no computer paired"].join(" · ");
  renderThis(d);
  renderAgents(d);
  renderNote(d);
}

function renderError(e) {
  S.summary.textContent = "Could not load your devices.";
  const retry = el("button", { title: "Load the devices again", type: "button", class: "btn btn-sm", text: "Try again" });
  retry.addEventListener("click", () => { refresh(); S.list?.reload(); });
  fill(S.thisBox, heading("dp-this", "This browser"),
    el("div", { class: "alert alert-error space-y-2 text-xs", role: "alert" }, el("p", { text: (e && e.message) || "Network error" }), retry));
}

async function refresh() {
  const seq = ++S.seq;
  try {
    const data = await api.get("/api/devices/recognition");
    if (seq !== S.seq || !S.open) return; // closed, or a newer answer is on its way
    S.data = data;
    render(data);
  } catch (e) {
    if (seq === S.seq && S.open) renderError(e);
  }
}

/* ------------------------------------------------------------------ the panel */
function build() {
  S.closeBtn = el("button", { type: "button", class: "btn-icon size-8 shrink-0", "aria-label": "Close", title: "Close (Esc)" }, svgIcon(ICONS.close, "size-4"));
  S.closeBtn.addEventListener("click", () => closePanel());
  S.summary = el("p", { class: "mt-0.5 text-xs text-ink-faint", "aria-live": "polite", text: "Loading…" });
  S.handle = el("div", { class: "mx-auto mt-2 h-1.5 w-10 shrink-0 rounded-full bg-surface-3", "aria-hidden": "true" });
  S.thisBox = el("section", { class: "space-y-2", "aria-labelledby": "dp-this" });
  S.agentsBox = el("section", { class: "space-y-2", "aria-labelledby": "dp-agents" });
  S.note = el("div", { class: "flex gap-2 rounded-xl border border-line bg-surface-2/60 p-2.5 text-xs text-ink-muted", hidden: true });
  S.sessions = el("div", {});
  const browsers = el("section", { class: "space-y-2", "aria-labelledby": "dp-browsers" },
    heading("dp-browsers", "Signed-in browsers"), S.note, S.sessions);
  S.panel = el("div", { id: "devices-panel", role: "dialog", "aria-modal": "true", "aria-labelledby": "devices-panel-title", tabindex: "-1", hidden: true },
    S.handle,
    el("div", { class: "flex shrink-0 items-start gap-3 border-b border-line px-4 py-3" },
      el("span", { class: "grid size-9 shrink-0 place-items-center rounded-xl bg-brand-500/12 text-brand-400", "aria-hidden": "true" }, svgIcon(ICONS.devices, "size-5")),
      el("div", { class: "min-w-0 flex-1" },
        el("h2", { id: "devices-panel-title", class: "text-[15px] font-semibold leading-tight text-ink", text: "Your devices" }), S.summary),
      S.closeBtn),
    el("div", { class: "min-h-0 flex-1 space-y-5 overflow-y-auto overscroll-contain px-4 py-3 scrollbar-thin" }, S.thisBox, S.agentsBox, browsers),
    el("div", { class: "flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-t border-line bg-surface-2/50 px-4 py-3" },
      el("p", { class: "min-w-0 flex-1 basis-40 text-[11.5px] leading-snug text-ink-faint", text: "Sign out or block a browser, pair a computer, start or stop This PC." }),
      el("a", { title: "Open the Devices page", class: "btn btn-primary btn-sm shrink-0", href: "/devices" }, "Manage devices", svgIcon(ICONS.arrow, "size-4"))));
  S.scrim = el("div", { class: "fixed inset-0 z-50 bg-black/45 animate-fade", hidden: true, "aria-hidden": "true" });
  S.scrim.addEventListener("click", () => closePanel());
  document.body.append(S.scrim, S.panel);
}

/** Sheet on phones, popover under the chip elsewhere (its right edge lines up with the chip's). */
function layout() {
  S.mode = PHONE && PHONE.matches ? "sheet" : "popover";
  S.panel.className = S.mode === "sheet" ? SHEET : POPOVER;
  S.handle.hidden = S.mode !== "sheet";
  S.scrim.hidden = !S.open || S.mode !== "sheet";
  const p = S.panel;
  if (S.mode === "sheet") { p.style.top = ""; p.style.right = ""; p.style.maxHeight = ""; return; }
  const r = S.chip.getBoundingClientRect();
  const vw = document.documentElement.clientWidth;
  const width = Math.min(440, vw - 24);
  const right = Math.max(12, Math.min(vw - r.right - 6, vw - width - 12));
  p.style.top = Math.round(r.bottom + 8) + "px";
  p.style.right = Math.round(right) + "px";
  p.style.maxHeight = Math.min(760, Math.max(260, Math.round(window.innerHeight - r.bottom - 20))) + "px";
}

function subscribe() {
  const soon = debounce(() => { refresh(); S.list?.reload(); }, 400);
  const changed = (s) => { // heartbeats repeat the same state every few seconds: refresh only on a real change
    const a = S.data && S.data.agents.find((x) => x.id === s.id);
    if (!a || a.online !== s.online || a.blocked !== s.blocked) soon();
  };
  S.offs.push(on("presence", soon), on("device.status", changed), onSync("device", soon), onSync("device_block", soon),
    onSync("local_agent", soon), onSync("device_session", debounce(refresh, 400)), // the list reloads itself
    on("connection", ({ connected }) => { if (connected) soon(); }));
}

function onKey(e) {
  if (!S.open) return;
  if (document.querySelector("#dialog-root .dialog-backdrop")) return; // a dialog above the panel owns the keys
  if (e.key === "Escape") {
    if (document.querySelector('[role="menu"]')) return; // a right-click menu closes first
    e.preventDefault();
    e.stopPropagation();
    closePanel();
    return;
  }
  if (e.key !== "Tab") return;
  const items = [...S.panel.querySelectorAll(FOCUSABLE)].filter((n) => n.getClientRects().length);
  if (!items.length) { e.preventDefault(); S.panel.focus(); return; }
  const at = items.indexOf(document.activeElement);
  if (at === -1 || (e.shiftKey && at === 0) || (!e.shiftKey && at === items.length - 1)) {
    e.preventDefault();
    (e.shiftKey ? (at === -1 || at === 0 ? items[items.length - 1] : items[at - 1]) : items[0]).focus();
  }
}

function onOutside(e) {
  if (!S.open || S.mode !== "popover") return;
  const t = e.target;
  if (S.panel.contains(t) || S.chip.contains(t) || (t.closest && t.closest("#dialog-root, #toasts, [role='menu']"))) return;
  closePanel({ returnFocus: false });
}

export function openDevicesPanel() {
  if (S.open || !S.chip) return;
  S.open = true;
  layout();
  S.panel.hidden = false;
  S.chip.setAttribute("aria-expanded", "true");
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("pointerdown", onOutside, true);
  window.addEventListener("resize", layout);
  PHONE?.addEventListener?.("change", layout);
  if (!S.data) fill(S.thisBox, heading("dp-this", "This browser"), skeleton("h-28"));
  if (!S.data) fill(S.agentsBox, heading("dp-agents", "Computers Elvin can control"), skeleton("h-20"));
  subscribe();
  refresh();
  S.list = liveList({ container: S.sessions, url: "/api/devices/recognition/sessions", render: sessionRow,
    entity: "device_session", limit: 10, empty: "No signed-in browsers." });
  requestAnimationFrame(() => S.panel.focus());
}

export function closeDevicesPanel({ returnFocus = true } = {}) {
  if (!S.open) return;
  S.open = false;
  S.seq += 1; // answers still on their way are dropped
  S.panel.hidden = true;
  S.scrim.hidden = true;
  S.chip.setAttribute("aria-expanded", "false");
  document.removeEventListener("keydown", onKey, true);
  document.removeEventListener("pointerdown", onOutside, true);
  window.removeEventListener("resize", layout);
  PHONE?.removeEventListener?.("change", layout);
  S.offs.splice(0).forEach((off) => off());
  S.list?.destroy();
  S.list = null;
  if (returnFocus) S.chip.focus();
}
const closePanel = closeDevicesPanel;

/** Wire the top bar's devices chip (once per page). */
export function initDevicesPanel() {
  const chip = $("#devices-pill");
  if (!chip || S.chip) return;
  S.chip = chip;
  build();
  chip.setAttribute("aria-expanded", "false");
  chip.addEventListener("click", () => (S.open ? closeDevicesPanel() : openDevicesPanel()));
}
