/*! Elvin Ace - palette.js (loaded on every page from core/boot.js):
    * Ctrl+K (⌘K) command palette: jump to any page, chat or action; ">" runs a terminal command; on a chat page
      "Export this chat" (Markdown / text / JSON).
    * "?" keyboard-shortcut sheet; "/" focuses the page's search (or opens the palette); "g" + letter switches pages;
      Alt+1…9 the NEURONYX workspaces (1 dashboard · 2 chat · 3 live · 4 VR · 5 terminal · 6 office · 7 media ·
      8 mail · 9 files); Ctrl+Shift+P / Alt+Shift+P opens the password vault; "t t" cycles light -> dark -> system.
    * Right-click (or Shift+F10) menus for the app chrome: sidebar pages, the bell, the queue pill, the theme and
      terminal buttons, notifications (menus.js; list rows get theirs there).
    * Cross-device preferences: the theme follows Settings changes made on any device; optional sound / voice for
      urgent notifications; every device reloads after a global reset (Socket.IO "system.reset"). */
import { api, qs } from "./core/api.js";
import { $, $$, debounce, el, toast } from "./core/ui.js";
import { on, onSync } from "./core/realtime.js";
import { isMuted, toggleMute } from "./core/mute.js";
import { currentTheme, cycleTheme, setTheme, THEMES } from "./core/shell.js";
import { addMenu, copyText } from "./menus.js";
import { chatIdFromPath, chooseExport } from "./chat-export.js";

const signedIn = !!document.body.dataset.user;
const prefs = { notifications: { sound: false, speak: false } };
const isTyping = (t) => !!t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));

/* ------------------------------------------------------------------ actions */
function click(sel) { const n = $(sel); if (n) { n.click(); return true; } return false; }
async function newChat() {
  try { const c = await api.post("/api/chats", {}); location.href = `/chat/${c.id}`; } catch (e) { toast(e.message, { level: "error" }); }
}
function runInTerminal(cmd) {
  const term = $("#terminal");
  if (term && term.dataset.open !== "true") click('[data-action="toggle-terminal"]');
  const input = $("#terminal-cmd");
  if (!input) return;
  input.value = cmd;
  $("#terminal-form")?.requestSubmit();
}
const ACTIONS = [
  { id: "new-chat", label: "New chat", hint: "start a conversation", run: newChat },
  { id: "terminal", label: "Toggle terminal", hint: "live logs + commands", keys: ["Ctrl", "`"], run: () => click('[data-action="toggle-terminal"]') },
  { id: "theme", label: "Switch theme (light → dark → system)", hint: "appearance", keys: ["t", "t"], run: () => cycleTheme() },
  { id: "mute", label: "Mute / unmute all sound", hint: "spoken replies, live talk, notifications, music and video on this device", keys: ["Alt", "M"], run: () => toggleMute({ announce: true }) },
  { id: "export-chat", label: "Export this chat…", hint: "Markdown · text · JSON", when: () => !!chatIdFromPath(), run: () => chooseExport() },
  { id: "notifications", label: "Show notifications", hint: "the bell", run: () => click('[data-action="toggle-notifications"]') },
  { id: "vault", label: "Open the password manager", hint: "zero-knowledge vault", keys: ["Ctrl", "Shift", "P"], run: () => { location.href = "/vault"; } },
  { id: "status", label: "System status", hint: "runs `status` in the terminal", run: () => runInTerminal("status") },
  { id: "shortcuts", label: "Keyboard shortcuts", hint: "every shortcut", keys: ["?"], run: () => showShortcuts() },
  { id: "memory", label: "Search memories…", hint: "type a query after it", run: (q) => { location.href = `/memory${q ? `?q=${encodeURIComponent(q)}` : ""}`; } },
];

/* ------------------------------------------------------------------ pages from the sidebar (every module's NAV) */
function pages() {
  return $$("#sidebar nav a[href]").map((a) => ({ id: `page:${a.getAttribute("href")}`, label: a.textContent.trim(), hint: a.getAttribute("href"),
    group: a.closest("div")?.querySelector("div")?.textContent.trim() || "Pages", href: a.getAttribute("href") }));
}
const G_KEYS = new Map();
function assignGoKeys() {
  G_KEYS.clear();
  for (const p of pages()) {
    for (const ch of p.label.toLowerCase().replace(/[^a-z]/g, "")) {
      if (ch !== "g" && !G_KEYS.has(ch)) { G_KEYS.set(ch, p); break; }
    }
  }
}

/* ------------------------------------------------------------------ Alt+1…9: the NEURONYX workspaces */
// NEURONYX numbers its nine workspaces 1 dash · 2 chat · 3 live · 4 xr · 5 term · 6 office · 7 media · 8 mail ·
// 9 files; the same digits open the same places here. A slot whose page Elvin Ace does not have (yet) says so.
const ALT_SLOTS = [
  { key: "1", name: "Dashboard (System)", hrefs: ["/dashboard", "/system"] },
  { key: "2", name: "Chat", hrefs: ["/chat"] },
  { key: "3", name: "Live talk", hrefs: ["/live", "/talk"] },
  { key: "4", name: "Immersive (VR)", hrefs: ["/live/immersive", "/immersive", "/xr", "/vr"] },
  { key: "5", name: "Terminal", terminal: true },
  { key: "6", name: "Office", hrefs: ["/office"] },
  { key: "7", name: "Media", hrefs: ["/media", "/library"] },
  { key: "8", name: "Mail", hrefs: ["/mail"] },
  { key: "9", name: "Files", hrefs: ["/files"] },
];
function slotHref(slot) {
  if (!slot.hrefs) return null;
  const nav = new Set(pages().map((p) => p.href));
  return slot.hrefs.find((h) => nav.has(h)) || null;
}
async function probePage(hrefs) {
  // A page that exists without a sidebar entry (e.g. one reached from another page) still counts.
  for (const href of hrefs || []) {
    try {
      const res = await api.get(href, { raw: true, headers: { Accept: "text/html" } });
      if (res.ok && !res.redirected) return href;
    } catch { /* offline */ }
  }
  return null;
}
async function goSlot(slot) {
  if (slot.terminal) { click('[data-action="toggle-terminal"]'); return; }
  const href = slotHref(slot) || await probePage(slot.hrefs);
  if (href) { if (location.pathname !== href) location.href = href; return; }
  toast(`Alt+${slot.key} opens ${slot.name} in NEURONYX - Elvin Ace has no such page yet.`, { level: "info" });
}
function altHint(href) {
  const slot = ALT_SLOTS.find((s) => slotHref(s) === href);
  return slot ? `Alt+${slot.key}` : "";
}

/* ------------------------------------------------------------------ "/": the page's search, else the palette */
function focusSearch() {
  const main = $("#main");
  const fields = main ? $$("[data-page-search], input[type=search], input[aria-label^='Search' i], input[placeholder^='Search' i]", main) : [];
  const field = fields.find((f) => !f.disabled && (f.offsetWidth || f.offsetHeight || f.getClientRects().length));
  if (field) { field.focus(); field.select?.(); return; }
  openPalette();
}

/* ------------------------------------------------------------------ fuzzy matching */
function score(text, query) {
  if (!query) return 1;
  const t = text.toLowerCase();
  const q = query.toLowerCase();
  const idx = t.indexOf(q);
  if (idx >= 0) return 100 - idx + (idx === 0 || t[idx - 1] === " " ? 20 : 0);
  let ti = 0; let s = 0; let streak = 0;
  for (const ch of q) {
    const found = t.indexOf(ch, ti);
    if (found < 0) return 0;
    streak = found === ti ? streak + 1 : 0;
    s += 1 + streak;
    ti = found + 1;
  }
  return s;
}

/* ------------------------------------------------------------------ the palette */
let overlay = null;
let items = [];
let active = 0;
let chatCache = [];
let chatReq = 0;

function closePalette() {
  overlay?.remove();
  overlay = null;
}

function renderItems(list, query) {
  const box = $("#palette-list");
  if (!box) return;
  items = list;
  active = Math.min(active, Math.max(0, items.length - 1));
  if (!items.length) {
    box.replaceChildren(el("div", { class: "px-4 py-8 text-center text-sm text-ink-muted", text: query.startsWith(">") ? "Press Enter to run it in the terminal." : "No match - Enter searches your memories." }));
    return;
  }
  let lastGroup = "";
  const nodes = [];
  items.forEach((it, i) => {
    if (it.group !== lastGroup) {
      lastGroup = it.group;
      nodes.push(el("div", { class: "px-3 pt-2.5 pb-1 text-[10.5px] font-semibold uppercase tracking-[.12em] text-ink-faint", text: it.group }));
    }
    const row = el("div", { id: `palette-opt-${i}`, role: "option", "aria-selected": String(i === active),
      class: "mx-1.5 flex items-center gap-3 rounded-lg px-3 py-2 cursor-pointer text-sm aria-selected:bg-brand-500/15 hover:bg-surface-2" },
    el("span", { class: "truncate text-ink", text: it.label }),
    it.hint ? el("span", { class: "truncate text-xs text-ink-faint", text: it.hint }) : null,
    it.keys ? el("span", { class: "ml-auto flex gap-1" }, ...it.keys.map((k) => el("kbd", { class: "rounded border border-line bg-surface-2 px-1.5 text-[10.5px] text-ink-muted", text: k }))) : null);
    row.addEventListener("mousemove", () => { if (active !== i) { active = i; highlight(); } });
    row.addEventListener("click", () => choose(i));
    nodes.push(row);
  });
  box.replaceChildren(...nodes);
  highlight();
}

function highlight() {
  $$("#palette-list [role=option]").forEach((n, i) => n.setAttribute("aria-selected", String(i === active)));
  const cur = $(`#palette-opt-${active}`);
  cur?.scrollIntoView({ block: "nearest" });
  $("#palette-input")?.setAttribute("aria-activedescendant", cur ? cur.id : "");
}

function candidates(query) {
  const q = query.trim();
  const list = [];
  const add = (group, entries) => {
    entries.map((e) => ({ ...e, group, s: Math.max(score(e.label, q), score(e.hint || "", q) * 0.6) }))
      .filter((e) => e.s > 0).sort((a, b) => b.s - a.s).slice(0, group === "Chats" ? 8 : 12).forEach((e) => list.push(e));
  };
  add("Actions", ACTIONS.filter((a) => !a.when || a.when()).map((a) => ({ ...a, hint: a.hint })));
  add("Pages", pages().map((p) => ({ ...p, keys: [...G_KEYS.entries()].filter(([, v]) => v.href === p.href).map(([k]) => `g ${k}`) })));
  add("Chats", chatCache.map((c) => ({ id: `chat:${c.id}`, label: c.title, hint: c.message_count ? `${c.message_count} messages` : "chat", href: `/chat/${c.id}` })));
  return list;
}

function refresh() {
  const query = $("#palette-input")?.value || "";
  if (query.startsWith(">")) {
    const cmd = query.slice(1).trim();
    renderItems(cmd ? [{ id: "cmd", group: "Terminal", label: `Run: ${cmd}`, hint: "in the terminal (no operating-system shell)", run: () => runInTerminal(cmd) }] : [], query);
    return;
  }
  renderItems(candidates(query), query);
}

const loadChats = debounce(async (query) => {
  const req = ++chatReq;
  try {
    const page = await api.get(`/api/chats${qs({ all: true, limit: 8, q: query.trim().slice(0, 100) })}`);
    if (req !== chatReq || !overlay) return;
    chatCache = page.items || [];
    refresh();
  } catch { /* offline: pages and actions still work */ }
}, 180);

function choose(i) {
  const it = items[i];
  const query = ($("#palette-input")?.value || "").trim();
  if (!it) {
    if (query.startsWith(">")) runInTerminal(query.slice(1).trim());
    else if (query) location.href = `/memory?q=${encodeURIComponent(query)}`;
    closePalette();
    return;
  }
  closePalette();
  if (it.run) it.run(it.id === "memory" ? query.replace(/^(search\s+)?(memories|memory|mem)\b\s*/i, "").trim() : undefined);
  else if (it.href) location.href = it.href;
}

export function openPalette(initial = "") {
  if (!signedIn) return;
  if (overlay) { $("#palette-input")?.focus(); return; }
  assignGoKeys();
  active = 0;
  const input = el("input", { title: "Type a page, a chat or an action. Start with > for a terminal command", id: "palette-input", class: "w-full bg-transparent px-4 h-12 text-[15px] outline-none placeholder:text-ink-faint",
    placeholder: "Jump to a page, chat or action…  (> runs a terminal command)", role: "combobox", "aria-expanded": "true",
    "aria-controls": "palette-list", "aria-autocomplete": "list", autocomplete: "off", spellcheck: "false" });
  input.value = initial;
  const panel = el("div", { class: "dialog max-w-xl self-start mt-[12vh]", role: "dialog", "aria-modal": "true", "aria-label": "Command palette" },
    el("div", { class: "border-b border-line" }, input),
    el("div", { id: "palette-list", role: "listbox", class: "max-h-[55vh] overflow-y-auto py-1.5 scrollbar-thin" }),
    el("div", { class: "flex flex-wrap gap-3 px-4 py-2 border-t border-line text-[11px] text-ink-faint" },
      el("span", { text: "↑↓ move · Enter open · Esc close" }), el("span", { text: "> command" }), el("span", { class: "ml-auto", text: "? all shortcuts" })));
  overlay = el("div", { class: "dialog-backdrop items-start" }, panel);
  overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) closePalette(); });
  input.addEventListener("input", () => { active = 0; refresh(); if (!input.value.startsWith(">")) loadChats(input.value); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(items.length - 1, active + 1); highlight(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(0, active - 1); highlight(); }
    else if (e.key === "Enter") { e.preventDefault(); choose(active); }
    else if (e.key === "Escape") { e.preventDefault(); closePalette(); }
  });
  ($("#dialog-root") || document.body).append(overlay);
  refresh();
  loadChats(initial);
  input.focus();
}

/* ------------------------------------------------------------------ shortcut sheet */
function showShortcuts() {
  closePalette();
  if ($("#shortcut-sheet")) return;
  assignGoKeys();
  const rows = [
    ["Ctrl K", "command palette - pages, chats, actions"], ["?", "this sheet"], ["/", "search on this page (or the palette)"],
    ["g then a letter", "go to a page (see below)"], ["Alt 1 … Alt 9", "the NEURONYX workspaces (see below)"],
    ["Ctrl `", "toggle the terminal"], ["Ctrl Shift P · Alt Shift P", "password manager"],
    ["t t", "switch theme: light → dark → system"], ["Alt M", "mute / unmute all sound on this device (also while typing)"],
    ["Esc", "close a dialog or menu"],
    ["Enter / Shift Enter", "send a message / new line (chat)"],
  ];
  const menuRows = [
    ["Right-click", "the menu of a page, chat, file, list row, notification, terminal line…"],
    ["Shift F10 · Menu key", "open the menu of the focused item"], ["↑ ↓ · Home · End", "move inside a menu (or type a letter)"],
    ["Enter", "run the menu item"], ["Shift + right-click", "the browser's own menu"],
  ];
  const page = document.body.dataset.page;
  const pageRows = {
    chat: [["Enter", "send"], ["Shift Enter", "new line"], ["Ctrl K → Export this chat", "download it as Markdown, text or JSON"]],
    vault: [["Ctrl K → lock", "lock the vault from anywhere on the page"], ["Right-click a login", "copy user / password, open, edit, delete"],
      ["Import · Backup · Export CSV", "CSV from Chrome, Edge, Firefox, Bitwarden, 1Password - encrypted in this browser"]],
    live: [["S", "start / stop talking"], ["M", "mute the microphone"], ["Space (hold)", "push-to-talk"],
      ["P", "push-to-talk ↔ open mic"], ["D", "what the mic does while Elvin speaks (talk over, ignore, headphones)"],
      ["V", "voice replies on / off"], ["C", "camera photo"], ["Alt Shift S", "screenshot to annotate / pixelate"],
      ["Alt A", "attach a picture"], ["/", "type instead of speaking"], ["Esc", "stop Elvin talking"]],
  }[page] || [];
  const alt = ALT_SLOTS.map((slot) => [`Alt ${slot.key}`, slot.terminal ? "Terminal (opens / closes the drawer)"
    : slotHref(slot) ? `${slot.name} (${slotHref(slot)})` : `${slot.name} (${slot.hrefs[0]}, when Elvin Ace has it)`]);
  const table = (list) => el("div", { class: "grid grid-cols-[minmax(9rem,auto)_1fr] gap-x-4 gap-y-1.5 text-sm" },
    ...list.flatMap(([k, d]) => [el("span", {}, ...k.split(" · ").map((x, i) => el("span", {}, i ? " · " : "", el("kbd", { class: "rounded border border-line bg-surface-2 px-1.5 text-xs", text: x })))),
      el("span", { class: "text-ink-muted", text: d })]));
  const go = [...G_KEYS.entries()].map(([k, p]) => [`g ${k}`, p.label]);
  const sheet = el("div", { id: "shortcut-sheet", class: "dialog-backdrop" },
    el("div", { class: "dialog max-w-2xl", role: "dialog", "aria-modal": "true", "aria-label": "Keyboard shortcuts" },
      el("div", { class: "dialog-head" }, el("h2", { class: "text-base font-semibold text-ink", text: "Keyboard shortcuts" })),
      el("div", { class: "dialog-body space-y-4" }, table(rows), pageRows.length ? el("div", {}, el("div", { class: "label mb-1", text: "On this page" }), table(pageRows)) : null,
        el("div", {}, el("div", { class: "label mb-1", text: "Menus" }), table(menuRows)),
        el("div", {}, el("div", { class: "label mb-1", text: "Workspaces (Alt + number, as in NEURONYX)" }), table(alt)),
        el("div", {}, el("div", { class: "label mb-1", text: "Go to (g + letter)" }), table(go)),
        el("p", { class: "text-xs text-ink-faint", text: "Shortcuts pause while you type in a field." })),
      el("div", { class: "dialog-foot" }, el("button", { title: "Close (Esc)", class: "btn btn-primary", type: "button", text: "Close" }))));
  const close = () => { sheet.remove(); document.removeEventListener("keydown", esc, true); };
  const esc = (e) => { if (e.key === "Escape" || e.key === "?") { e.preventDefault(); e.stopPropagation(); close(); } };
  sheet.addEventListener("mousedown", (e) => { if (e.target === sheet) close(); });
  sheet.querySelector(".dialog-foot button").addEventListener("click", close);
  document.addEventListener("keydown", esc, true);
  ($("#dialog-root") || document.body).append(sheet);
  sheet.querySelector(".dialog-foot button").focus();
}

/* ------------------------------------------------------------------ global keys */
let pending = null;
let pendingAt = 0;
function onKey(e) {
  if (!signedIn) return;
  const key = e.key;
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && key.toLowerCase() === "k") { e.preventDefault(); overlay ? closePalette() : openPalette(); return; }
  if (((e.ctrlKey || e.metaKey) && e.shiftKey && key.toLowerCase() === "p") || (e.altKey && e.shiftKey && key.toLowerCase() === "p")) {
    e.preventDefault();
    if (location.pathname !== "/vault") location.href = "/vault";
    return;
  }
  if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && /^Digit[1-9]$/.test(e.code || "") && !isTyping(e.target)
    && !overlay && !$(".dialog-backdrop")) {
    const slot = ALT_SLOTS.find((s) => s.key === e.code.slice(5));
    if (slot) { e.preventDefault(); goSlot(slot); }
    return;
  }
  if (e.ctrlKey || e.metaKey || e.altKey || isTyping(e.target) || overlay || $(".dialog-backdrop")) return;
  if (key === "?") { e.preventDefault(); showShortcuts(); return; }
  if (key === "/") { e.preventDefault(); pending = null; focusSearch(); return; }
  const now = Date.now();
  if (pending && now - pendingAt < 1200) {
    const was = pending;
    pending = null;
    if (was === "g") { const p = G_KEYS.get(key.toLowerCase()); if (p) { e.preventDefault(); location.href = p.href; } return; }
    if (was === "t" && key === "t") { e.preventDefault(); cycleTheme(); return; }
  }
  if (key === "g" || key === "t") { pending = key; pendingAt = now; }
}

/* ------------------------------------------------------------------ right-click menus of the app chrome (menus.js) */
function navItems(a) {
  const href = a.getAttribute("href");
  const url = new URL(href, location.href).href;
  const here = location.pathname === href;
  const gKey = [...G_KEYS.entries()].find(([, p]) => p.href === href)?.[0];
  return [
    { label: here ? "Reload this page" : "Open", hint: altHint(href) || (gKey ? `g ${gKey}` : ""), action: () => { location.href = href; } },
    { label: "Open in new tab", href: url, newTab: true },
    { label: "Copy link", action: () => copyText(url, "Link") },
  ];
}
function themeItems() {
  const now = currentTheme();
  const names = { light: "Light", dark: "Dark", system: "System (follow the OS)" };
  return [...THEMES.map((t) => ({ label: names[t], checked: now === t, action: () => setTheme(t, { announce: true }) })),
    "-", { label: "Next theme", hint: "t t", action: () => cycleTheme() }];
}
function installMenus() {
  addMenu("#sidebar nav a[href]", (a) => { assignGoKeys(); return navItems(a); }, { title: (a) => a.textContent.trim() });
  addMenu("#notif-button", () => [
    { label: "Show notifications", action: () => click('[data-action="toggle-notifications"]') },
    { label: "Mark all as read", action: () => click('[data-action="notif-read-all"]') },
  ], { title: "Notifications" });
  addMenu("#notif-list a", (a) => {
    const text = (a.innerText || "").trim();
    const href = a.getAttribute("href");
    const real = href && href !== "#";
    return [real ? { label: "Open", action: () => { location.href = href; } } : null,
      real ? { label: "Open in new tab", href: new URL(href, location.href).href, newTab: true } : null,
      { label: "Copy text", action: () => copyText(text, "Text") }];
  }, { title: "Notification" });
  addMenu("#queue-pill", () => [
    { label: "Open the terminal", hint: "Ctrl+`", action: () => click('[data-action="toggle-terminal"]') },
    { label: "Show active jobs", action: () => runInTerminal("jobs") },
    { label: "Run the worker self-test", action: () => runInTerminal("selftest") },
    { label: "Queue statistics", action: () => runInTerminal("queue") },
  ], { title: "AI work queue" });
  addMenu('[data-action="toggle-theme"]', themeItems, { title: "Theme" });
  addMenu('button[data-action="toggle-terminal"]', () => [
    { label: "Open / close the terminal", hint: "Ctrl+`", action: () => click('[data-action="toggle-terminal"]') },
    { label: "System status", action: () => runInTerminal("status") },
    { label: "Every command (help)", action: () => runInTerminal("help") },
  ], { title: "Terminal" });
  addMenu("#gpu-pill, #devices-pill", (pill) => {
    const gpu = pill.id === "gpu-pill";
    return [{ label: gpu ? "Open System" : "Open Devices", action: () => { location.href = gpu ? "/system" : "/devices"; } },
      { label: gpu ? "GPU details (terminal)" : "Devices online (terminal)", action: () => runInTerminal(gpu ? "gpu" : "devices") }];
  });
  // Alt+N hints on the sidebar links (NEURONYX shows "M-N" next to its workspaces).
  for (const a of $$("#sidebar nav a[href]")) {
    const hint = altHint(a.getAttribute("href"));
    if (hint && !a.title) a.title = `${a.textContent.trim()} (${hint})`;
  }
}

/* ------------------------------------------------------------------ cross-device preferences */
function applyTheme(theme) {
  if (!THEMES.includes(theme) || document.documentElement.dataset.theme === theme) return;
  setTheme(theme); // core/shell.js: cookie + this browser's copy + the top-bar button
}
function beep() {
  if (isMuted()) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.value = 880;
    gain.gain.setValueAtTime(0.0001, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.45);
    osc.connect(gain).connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.5);
    osc.onended = () => ctx.close();
  } catch { /* audio blocked until the user interacts with the page */ }
}
function speak(text) {
  if (!("speechSynthesis" in window) || !text || isMuted()) return;
  window.speechSynthesis.speak(new SpeechSynthesisUtterance(text.slice(0, 300)));
}
async function loadPrefs() {
  // Notification preferences only: the theme of this device stays what its own toggle/cookie says until the
  // account theme is changed in Settings (then every device follows, live).
  try { Object.assign(prefs, (await api.get("/api/settings/prefs")).prefs); } catch { /* settings module unavailable */ }
}

if (signedIn) {
  document.addEventListener("keydown", onKey);
  installMenus();
  onSync("settings", (msg) => {
    const p = msg.data?.prefs;
    if (!p) return;
    Object.assign(prefs, p);
    applyTheme(p.theme);
  });
  on("notify", (n) => {
    if (n.level !== "urgent") return;
    if (prefs.notifications?.sound) beep();
    if (prefs.notifications?.speak) speak(`${n.title}. ${n.body || ""}`);
  });
  on("system.reset", () => {
    toast("Elvin Ace was reset - reloading this page.", { level: "warn", title: "Global reset", timeout: 0 });
    // Everything was wiped on the server: unsaved edits have nothing left to save into, so "Leave site?" guards
    // (notes, office, code editor) must not keep this device on the old page.
    setTimeout(() => { window.__elvinForceReload = true; location.reload(); }, 1500);
  });
  loadPrefs();
}
