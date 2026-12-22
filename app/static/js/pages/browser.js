/*! Elvin Ace - browser.js: the built-in browser's live view.
    Frames: Socket.IO "browser.frame" (JPEG bytes) drawn on a canvas; mouse / wheel / touch / keys / paste are relayed
    back ("browser.input", CSS-pixel coordinates scaled from the canvas; the server replays them in order). Keys go
    through a hidden textarea (#bv-keys) so IME input and phone keyboards work; Ctrl+C copies the page's selection
    (mirrored by "browser.selection"). Tabs (+ private tabs), AI-driving banner + take over, the "this site blocks
    automated browsers" banner (open in my browser / search with another engine), reader mode, AI panel (a chat about
    the page: browser_panel.js), "Hide element" + focus mode (browser_tools.js), AI-vision overlay, locate, bookmarks, history, downloads, extension devices, settings
    (search engine), the status bar (link under the pointer, ad blocking), copy and paste (browser_clip.js) and keyboard
    shortcuts. Input is sent at once; only runs of pointer moves and wheel steps are put together.
    No alert()/confirm(): ui.js dialogs only. */
import { api, qs } from "../core/api.js";
import { $, $$, el, dialog, confirmDialog, promptDialog, toast, timeAgo, fmtBytes, debounce, svgIcon } from "../core/ui.js";
import { on, onSync, send, sendFast } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { setMarkdown } from "../core/md.js";
import { chatPanel } from "./browser_panel.js";
import { pageTools } from "./browser_tools.js";
import { pageClipboard } from "./browser_clip.js";

const app = $("#bv-app");
const canvas = $("#bv-canvas");
const ctx2d = canvas.getContext("2d", { alpha: false, desynchronized: true }); // drawn without waiting for the page
const keys = $("#bv-keys");
const overlay = $("#bv-overlay");
const viewportBox = $("#bv-viewport");
const stage = $("#bv-stage");
const addr = $("#bv-address");
const TAB_LIMIT = Number(app.dataset.tabLimit || 6);
const COARSE = window.matchMedia("(pointer: coarse)").matches;
const ICON = {
  globe: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18",
  spark: "M12 3l1.8 4.7L18 9.5l-4.2 1.8L12 16l-1.8-4.7L6 9.5l4.2-1.8z",
  x: "M6 6l12 12M18 6 6 18",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  open: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
  file: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5",
  link: "M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7",
  alert: "M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  mask: "M3 11h18M6 11l1.6-5.2A1.5 1.5 0 0 1 9 4.8h6a1.5 1.5 0 0 1 1.4 1L18 11M5 16a2.6 2.6 0 1 0 5.2 0 2.6 2.6 0 1 0-5.2 0M13.8 16a2.6 2.6 0 1 0 5.2 0 2.6 2.6 0 1 0-5.2 0M10.1 16h3.8",
};
const KIND_COLOR = { link: "#22d3ee", button: "#7c5cff", submit: "#7c5cff", field: "#22c55e", select: "#22c55e", file: "#22c55e", checkbox: "#22c55e", radio: "#22c55e" };
let ENGINES = [];
try { ENGINES = JSON.parse(app.dataset.engines || "[]"); } catch { ENGINES = []; }
const state = {
  tabs: [], active: null, aiTab: null, vision: false, scan: null, drawing: false, pending: null,
  down: false, lastDown: { t: 0, x: 0, y: 0, n: 0 }, wheel: { dx: 0, dy: 0, x: 0, y: 0, timer: null },
  panel: null, hover: "", status: "Ready", aiJob: null, aiText: "", lists: {}, lastUrl: "", enabled: app.dataset.enabled === "1",
  engine: app.dataset.engine || "bing", selection: {}, dismissed: new Set(), ext: null, touch: null,
  fit: localStorage.getItem("bv-fit") === null ? COARSE && window.innerWidth < 700 : localStorage.getItem("bv-fit") === "1",
};

let panel = null; // the AI panel and the page tools, made below once the page's functions exist
let tools = null;
let clip = null;

/* ------------------------------------------------------------------ helpers */
const activeTab = () => state.tabs.find((t) => t.id === state.active) || null;
const hostOf = (url) => { try { return new URL(url).hostname; } catch { return ""; } };
const canInput = () => { const t = activeTab(); return !!t && (!t.ai_driving || t.user_override); };
const engineName = (key) => (ENGINES.find((e) => e.key === key) || {}).name || key;
/* Status bar, left: the link under the pointer, else what the page is doing. Long text is shortened in the middle (the
   end of an address says most); the tooltip shows all of it. */
function renderStatus() {
  const t = activeTab();
  const text = state.hover || state.status || "Ready";
  const room = Math.max(14, Math.floor(($("#bv-status").clientWidth - 24) / 6.6)); // about how many characters fit
  const split = text.length > room ? text.length - Math.min(24, Math.round(room * 0.4)) : text.length;
  $("#bv-status-start").textContent = text.slice(0, split);
  $("#bv-status-end").textContent = text.slice(split);
  $("#bv-status").title = state.hover ? `Link: ${state.hover}` : t && t.url !== "about:blank" && t.url !== text ? `${text}\n${t.url}` : text;
  const icon = $("#bv-status-icon");
  icon.classList.toggle("is-link", !!state.hover);
  if (!state.hover && t?.loading) icon.replaceChildren(spinner());
  else icon.replaceChildren(svgIcon(state.hover ? ICON.link : t?.error ? ICON.alert : t?.ai_driving ? ICON.spark : ICON.globe, "size-3.5"));
}
function setStatus(text) { state.status = text || "Ready"; renderStatus(); }
function setHover(url) {
  let shown = url || "";
  try { // readable (/café instead of /caf%C3%A9), unless that would put invisible or direction-changing characters on screen
    const plain = decodeURI(shown);
    if (!/[\u0000-\u0020\u007f-\u00a0\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff]/.test(plain)) shown = plain;
  } catch { /* not valid UTF-8: shown as it is */ }
  if (shown !== state.hover) { state.hover = shown; renderStatus(); }
}
function renderBlocked(t) {
  const n = t?.blocked || 0;
  const enabled = $("#bv-adblock").checked;
  const badge = $("#bv-blocked-n");
  badge.textContent = n > 999 ? "999+" : String(n);
  badge.classList.toggle("hidden", !n);
  $("#bv-adblock-box").title = `Ad and tracker blocking is ${enabled ? "on" : "off"}${n ? ` - ${n} request${n === 1 ? "" : "s"} blocked in this tab` : ""}`;
}
function spinner() { return el("span", { class: "inline-block size-3.5 shrink-0 animate-spin rounded-full border-2 border-brand-400 border-t-transparent" }); }

async function call(fn, okMsg) {
  try {
    const res = await fn();
    if (okMsg) toast(okMsg, { level: "success" });
    return res;
  } catch (e) {
    toast(e.message, { level: "error", title: "Browser" });
    return null;
  }
}

/* ------------------------------------------------------------------ tabs */
const renderedTabs = new Set();
function tabNode(t) {
  const active = t.id === state.active;
  const close = el("button", { class: "ml-0.5 grid size-5 shrink-0 place-items-center rounded-md pointer-coarse:size-7 text-ink-faint opacity-60 hover:bg-surface-3 hover:text-ink group-hover:opacity-100", type: "button", "aria-label": "Close tab", title: "Close tab (Alt+W)" }, svgIcon(ICON.x, "size-3"));
  close.addEventListener("click", (e) => { e.stopPropagation(); closeTab(t.id); });
  const glyph = t.private ? ICON.mask : t.owner === "ai" ? ICON.spark : ICON.globe;
  const icon = t.loading ? spinner() : el("span", { class: t.private ? "bv-private-ink" : t.owner === "ai" ? "text-brand-400" : "text-ink-faint" }, svgIcon(glyph, "size-3.5"));
  const fresh = !renderedTabs.has(t.id);
  renderedTabs.add(t.id);
  const node = el("div", {
    class: `bv-tab group relative flex h-9 shrink-0 cursor-pointer items-center gap-2 rounded-t-xl border border-b-0 border-transparent px-3 text-[12.5px] text-ink-muted transition hover:bg-surface-2/70 ${t.private ? "bv-private" : ""} ${fresh ? "animate-fade" : ""}`,
    role: "tab", "aria-selected": active ? "true" : "false", tabindex: "0",
    title: `${t.title || t.url}${t.owner === "ai" ? " - AI tab" : ""}${t.private ? " - private tab (nothing is kept)" : ""}`,
  }, icon, el("span", { class: "min-w-0 flex-1 truncate", text: t.title || hostOf(t.url) || (t.private ? "Private tab" : "New tab") }),
  t.ai_driving ? el("span", { class: "pulse-dot", dataset: { state: "busy" }, title: "AI is driving" }) : null,
  t.owner === "ai" ? el("span", { class: "badge badge-brand px-1.5 py-0 text-[10px]", text: "AI" }) : null,
  t.bot_block ? el("span", { class: "text-warn", title: "This site blocks automated browsers" }, svgIcon("M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z", "size-3.5")) : null,
  close);
  node.addEventListener("click", () => activate(t.id));
  node.addEventListener("auxclick", (e) => { if (e.button === 1) closeTab(t.id); });
  node.addEventListener("keydown", (e) => { if (e.key === "Enter") activate(t.id); });
  return node;
}

function renderTabs() {
  $("#bv-tabs").replaceChildren(...state.tabs.map(tabNode));
  $("#bv-tabcount").textContent = `${state.tabs.length}/${TAB_LIMIT}`;
  const full = state.tabs.length >= TAB_LIMIT;
  $("#bv-newtab").disabled = full;
  $("#bv-newprivate").disabled = full;
  const has = state.tabs.length > 0;
  $("#bv-empty").classList.toggle("hidden", has || !state.enabled);
  viewportBox.classList.toggle("hidden", !has);
}

/* No tab: nothing of the last page stays in the toolbar or the status bar. */
function clearChrome() {
  if (document.activeElement !== addr) addr.value = "";
  for (const id of ["#bv-secure", "#bv-private-badge", "#bv-error"]) { $(id).classList.add("hidden"); $(id).classList.remove("flex"); }
  for (const id of ["#bv-back", "#bv-forward"]) $(id).disabled = true;
  state.lastUrl = "";
  setHover("");
  tools?.onTab();
}
function updateChrome() {
  const t = activeTab();
  const banner = $("#bv-ai-banner");
  const over = $("#bv-override-banner");
  panel?.onPage();
  if (!t) { banner.classList.add("hidden"); over.classList.add("hidden"); renderBlock(null); renderBlocked(null); renderStar(); clearChrome(); setStatus("No tab"); return; }
  if (document.activeElement !== addr) addr.value = t.url === "about:blank" ? "" : t.url;
  const secure = t.url.startsWith("https://");
  $("#bv-secure").classList.toggle("hidden", !secure);
  $("#bv-secure").classList.toggle("flex", secure);
  $("#bv-back").disabled = t.can_back === false;
  $("#bv-forward").disabled = t.can_forward === false;
  const priv = $("#bv-private-badge");
  priv.classList.toggle("hidden", !t.private);
  priv.classList.toggle("flex", !!t.private);
  banner.classList.toggle("hidden", !t.ai_driving);
  banner.classList.toggle("flex", !!t.ai_driving);
  $("#bv-ai-label").textContent = t.ai_label || "";
  over.classList.toggle("hidden", !t.user_override);
  over.classList.toggle("flex", !!t.user_override);
  $("#bv-loading").classList.toggle("hidden", !t.loading);
  const err = $("#bv-error");
  err.classList.toggle("hidden", !t.error);
  err.classList.toggle("flex", !!t.error);
  $("#bv-error-text").textContent = t.error || "";
  renderBlocked(t);
  canvas.classList.toggle("cursor-not-allowed", !canInput());
  renderBlock(t);
  setStatus(t.loading ? `Loading ${hostOf(t.url)}…` : t.ai_driving ? `AI: ${t.ai_label || "working"}` : (t.title || t.url));
  if (t.url !== state.lastUrl) {
    state.lastUrl = t.url;
    setHover("");
    panel?.onTab();
    tools?.onTab();
    renderStar();
    clearOverlay();
    if (state.vision) rescanSoon(1200);
    if (state.panel === "reader") loadReader();
  }
}

function upsertTab(tab) {
  const i = state.tabs.findIndex((t) => t.id === tab.id);
  if (i === -1) state.tabs.push(tab); else state.tabs[i] = tab;
}

async function loadTabs() {
  const res = await call(() => api.get("/api/browser/tabs"));
  if (!res) return;
  state.tabs = res.tabs;
  state.aiTab = res.ai_tab;
  renderTabs();
}

async function activate(id) {
  if (!id) return;
  if (state.active && state.active !== id) send("browser.detach", { tab: state.active });
  state.active = id;
  sessionStorage.setItem("bv-active", id);
  state.scan = null;
  state.lastUrl = "";
  clearOverlay();
  renderTabs();
  updateChrome();
  const res = await send("browser.attach", { tab: id });
  if (res && res.ok) { upsertTab(res.tab); renderTabs(); updateChrome(); applyFit(); }
  else if (res && res.error) toast(res.error, { level: "warn", title: "Live view" });
}

function ensureActive() {
  if (state.active && state.tabs.some((t) => t.id === state.active)) return;
  const remembered = sessionStorage.getItem("bv-active");
  const pick = state.tabs.find((t) => t.id === remembered) || state.tabs.find((t) => !t.background) || state.tabs[0];
  state.active = null;
  if (pick) activate(pick.id); else updateChrome();
}

async function newTab(url = "", { privateTab = false } = {}) {
  if (!state.enabled) return;
  if (state.tabs.length >= TAB_LIMIT) { toast(`At most ${TAB_LIMIT} tabs - close one first.`, { level: "warn" }); return; }
  setStatus(privateTab ? "Opening a private tab…" : "Starting the browser…");
  const tab = await call(() => api.post("/api/browser/tabs", { url: url || null, private: privateTab }));
  if (!tab) { setStatus("Ready"); return; }
  upsertTab(tab);
  renderTabs();
  await activate(tab.id);
  if (!url) addr.focus();
}

async function closeTab(id) {
  const t = state.tabs.find((x) => x.id === id);
  if (t && t.ai_driving && !(await confirmDialog("Close the AI's tab?", "The AI is working in this tab. Closing it stops what it is doing.", { danger: true, okLabel: "Close tab" }))) return;
  await call(() => api.del(`/api/browser/tabs/${id}`));
  state.tabs = state.tabs.filter((x) => x.id !== id);
  if (state.active === id) { state.active = null; ensureActive(); }
  renderTabs();
}

async function navigate(text, { engine = null, search = false } = {}) {
  const value = (text || "").trim();
  if (!value) return;
  if (!state.active) { await newTab(value); return; }
  setStatus(`Opening ${value.slice(0, 80)}…`);
  const body = { url: value };
  if (engine) body.engine = engine;
  if (search) body.search = true;
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/navigate`, body));
  if (res) { upsertTab(res); renderTabs(); updateChrome(); focusPage(); }
}

const tabAction = (action) => state.active && call(() => api.post(`/api/browser/tabs/${state.active}/action`, { action }));

/* ------------------------------------------------------------------ "this site blocks automated browsers" */
const blockKey = (t) => `${t.id}|${t.bot_block?.url || ""}`;
async function extensionOnline() {
  if (state.ext && Date.now() - state.ext.t < 15000) return state.ext.online;
  const res = await api.get("/api/browser/extensions").catch(() => null);
  const online = !!res && (res.items || []).some((d) => d.online && !d.blocked);
  state.ext = { t: Date.now(), online };
  return online;
}

function renderBlock(t) {
  const box = $("#bv-botblock");
  const block = t && t.bot_block;
  const show = !!block && !state.dismissed.has(blockKey(t));
  box.classList.toggle("hidden", !show);
  box.classList.toggle("flex", show);
  if (!show) return;
  box.style.top = t.ai_driving || t.user_override ? "3.4rem" : ""; // keep "Take over" / "Let AI continue" visible
  const target = block.intended_url || block.url || t.url;
  const what = block.reason ? `${block.host || "The site"} answered with ${block.reason} instead of the page.` : "";
  $("#bv-botblock-detail").textContent = `${what} Open it in your own browser${block.is_search ? " or search with another engine" : ""}.`;
  const open = $("#bv-botblock-open");
  open.href = target;
  open.dataset.url = target;
  const link = $("#bv-botblock-link");
  link.href = target;
  extensionOnline().then((online) => {
    open.dataset.ext = online ? "1" : "";
    open.title = online ? "Opens a new tab in your browser through the Elvin Ace extension" : "Opens a new tab of this browser (no Elvin Ace extension is online)";
    link.classList.toggle("hidden", !online);
  });
  const menu = $("#bv-botblock-engines");
  menu.replaceChildren(...ENGINES.filter((e) => e.key !== block.engine).map((e) => {
    const item = el("button", { class: "rounded-lg px-3 py-1.5 text-left text-[12.5px] hover:bg-surface-2", type: "button", role: "menuitem", text: e.name });
    item.addEventListener("click", () => { hideEngines(); navigate(block.query || target, { engine: e.key, search: true }); });
    return item;
  }));
}
function hideEngines() {
  $("#bv-botblock-engines").classList.add("hidden");
  $("#bv-botblock-engines").classList.remove("flex");
  $("#bv-botblock-search").setAttribute("aria-expanded", "false");
}
$("#bv-botblock-search").addEventListener("click", (e) => {
  e.stopPropagation();
  const menu = $("#bv-botblock-engines");
  const open = menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !open);
  menu.classList.toggle("flex", open);
  $("#bv-botblock-search").setAttribute("aria-expanded", open ? "true" : "false");
});
document.addEventListener("click", (e) => { if (!e.target.closest?.("#bv-botblock-engines")) hideEngines(); });
$("#bv-botblock-close").addEventListener("click", () => { const t = activeTab(); if (t) state.dismissed.add(blockKey(t)); renderBlock(t); });
$("#bv-botblock-open").addEventListener("click", async (e) => {
  const a = e.currentTarget;
  if (a.dataset.ext !== "1") return; // a normal link: a new tab of this browser
  e.preventDefault();
  const url = a.dataset.url;
  const res = await call(() => api.post("/api/browser/open-external", { url }));
  if (res && res.ok) toast(`Opened in your browser${res.device ? ` (${res.device})` : ""}.`, { level: "success" });
  else toast(res?.error || "The extension did not answer.", { level: "warn", title: "Open in my browser", timeout: 9000, action: { label: "Open here instead", run: () => window.open(url, "_blank", "noopener,noreferrer") } });
});

/* ------------------------------------------------------------------ live frames */
function stageInner() {
  const box = stage.getBoundingClientRect();
  const cs = getComputedStyle(stage);
  const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) + 2;
  const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0) + 2;
  return { width: Math.max(0, box.width - padX), height: Math.max(0, box.height - padY) };
}
function layout() {
  const box = stageInner();
  const maxW = Math.max(200, box.width);
  const maxH = Math.max(150, box.height);
  const ratio = canvas.width / canvas.height;
  let w = maxW;
  let h = w / ratio;
  if (h > maxH) { h = maxH; w = h * ratio; }
  canvas.style.width = `${Math.floor(w)}px`;
  canvas.style.height = `${Math.floor(h)}px`;
  if (state.vision && state.scan) drawScan();
}
new ResizeObserver(() => { layout(); fitSoon(); renderStatus(); }).observe(stage);

function b64(buf) {
  const bytes = new Uint8Array(buf);
  let out = "";
  for (let i = 0; i < bytes.length; i += 0x8000) out += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(out);
}

async function decode(data) {
  if (typeof data === "string") data = Uint8Array.from(atob(data), (c) => c.charCodeAt(0)).buffer;
  if (window.createImageBitmap) return createImageBitmap(new Blob([data], { type: "image/jpeg" }));
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = `data:image/jpeg;base64,${b64(data)}`;
  });
}

async function drawFrame(f) {
  state.drawing = true;
  try {
    const bmp = await decode(f.data);
    if (canvas.width !== f.w || canvas.height !== f.h) { canvas.width = f.w; canvas.height = f.h; layout(); }
    ctx2d.drawImage(bmp, 0, 0, canvas.width, canvas.height);
    if (bmp.close) bmp.close();
  } catch { /* a broken frame is skipped */ } finally {
    state.drawing = false;
    sendFast("browser.ack", { tab: f.tab, seq: f.seq });
    if (state.pending) { const next = state.pending; state.pending = null; drawFrame(next); }
  }
}

on("browser.frame", (f) => {
  if (!f || f.tab !== state.active) return;
  if (state.drawing) { state.pending = f; return; }
  drawFrame(f);
});

/* ------------------------------------------------------------------ fit the page to this screen (phones) */
function applyFit() {
  const t = activeTab();
  $("#bv-fit").setAttribute("aria-pressed", state.fit ? "true" : "false");
  $("#bv-fit").classList.toggle("text-brand-400", state.fit);
  if (!t || !canInput()) return;
  const box = stageInner();
  const want = state.fit
    ? { width: Math.max(320, Math.min(1920, Math.round(box.width))), height: Math.max(320, Math.min(1200, Math.round(box.height))) }
    : { width: 1280, height: 800 };
  const vp = t.viewport || {};
  if (Math.abs((vp.width || 0) - want.width) < 24 && Math.abs((vp.height || 0) - want.height) < 24) return;
  api.post(`/api/browser/tabs/${t.id}/viewport`, want).then((res) => { if (res) { upsertTab(res); updateChrome(); } }).catch(() => {});
}
const fitSoon = debounce(() => { if (state.fit) applyFit(); }, 600);
$("#bv-fit").addEventListener("click", () => {
  state.fit = !state.fit;
  localStorage.setItem("bv-fit", state.fit ? "1" : "0");
  applyFit();
  toast(state.fit ? "The page now fits this screen." : "Desktop size (1280×800).", { level: "info", timeout: 2500 });
});

/* ------------------------------------------------------------------ input relay */
function point(e) {
  const r = canvas.getBoundingClientRect();
  return { x: Math.round((e.clientX - r.left) * (canvas.width / r.width)), y: Math.round((e.clientY - r.top) * (canvas.height / r.height)) };
}
let refusedAt = 0;
function refused(message) {
  if (Date.now() - refusedAt > 2500) { refusedAt = Date.now(); toast(message, { level: "warn" }); }
}
function input(event) {
  if (!state.active || tools?.event(event)) return; // "Hide element" is on: the click picks an element instead
  if (!canInput()) { refused("The AI is driving this tab - press “Take over” to use it yourself."); return; }
  send("browser.input", { tab: state.active, ...event }).then((res) => {
    if (res && res.ok === false && res.error) refused(res.error);
  });
  if (state.vision) rescanSoon(900);
}
function focusPage() {
  if (COARSE && !keys.dataset.open) return; // phones: the keyboard opens only on request (⌨ button)
  keys.focus({ preventScroll: true });
}
keys.addEventListener("focus", () => viewportBox.classList.add("bv-focused"));
keys.addEventListener("blur", () => { viewportBox.classList.remove("bv-focused"); if (COARSE) { delete keys.dataset.open; $("#bv-kbd").setAttribute("aria-pressed", "false"); } });
canvas.addEventListener("focus", () => keys.focus({ preventScroll: true }));
const buttonOf = (e) => (e.button === 2 ? "right" : e.button === 1 ? "middle" : "left");

/* mouse / pen */
canvas.addEventListener("pointerdown", (e) => {
  if (e.pointerType === "touch") { touchStart(e); return; }
  focusPage();
  const p = point(e);
  const now = Date.now();
  const near = Math.abs(p.x - state.lastDown.x) < 6 && Math.abs(p.y - state.lastDown.y) < 6;
  move.next = null; // the press carries its own position
  state.lastDown = { t: now, ...p, n: now - state.lastDown.t < 400 && near ? Math.min(3, state.lastDown.n + 1) : 1 };
  state.down = true;
  try { canvas.setPointerCapture(e.pointerId); } catch { /* ignore */ }
  input({ kind: "down", ...p, button: buttonOf(e), clicks: state.lastDown.n });
  e.preventDefault();
});
/* Moves: the first one goes at once, then the newest position every few ms; the last one is never lost. */
const move = { at: 0, next: null, timer: 0 };
function sendMove() {
  move.timer = 0;
  if (!move.next || !state.active) return;
  move.at = performance.now();
  sendFast("browser.input", { tab: state.active, kind: "move", ...move.next });
  move.next = null;
}
canvas.addEventListener("pointermove", (e) => {
  if (e.pointerType === "touch") { touchMove(e); return; }
  if (!canInput() || tools?.picking()) return;
  move.next = point(e);
  if (move.timer) return;
  const wait = move.at + (state.down ? 8 : 24) - performance.now();
  if (wait <= 0) sendMove(); else move.timer = setTimeout(sendMove, wait);
});
canvas.addEventListener("pointerup", (e) => {
  if (e.pointerType === "touch") { touchEnd(e); return; }
  if (!state.down) return;
  state.down = false;
  move.next = null;
  input({ kind: "up", ...point(e), button: buttonOf(e), clicks: state.lastDown.n });
});
canvas.addEventListener("pointerleave", () => setHover(""));
canvas.addEventListener("pointercancel", (e) => { if (e.pointerType === "touch") state.touch = null; });
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const w = state.wheel;
  const scale = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 800 : 1;
  const r = canvas.getBoundingClientRect();
  w.dx += e.deltaX * scale * (canvas.width / r.width);
  w.dy += e.deltaY * scale * (canvas.height / r.height);
  Object.assign(w, point(e));
  if (!w.timer) scrollNow(); // the first step at once, the ones that follow within a frame together
}, { passive: false });
function scrollNow() {
  const w = state.wheel;
  w.timer = null;
  if (Math.abs(w.dx) < 0.5 && Math.abs(w.dy) < 0.5) return;
  input({ kind: "wheel", x: w.x, y: w.y, dx: Math.round(w.dx), dy: Math.round(w.dy) });
  w.dx = 0; w.dy = 0;
  w.timer = setTimeout(scrollNow, 16);
}

/* touch: drag scrolls the page, a tap clicks, a long press is a right click */
function touchStart(e) {
  if (state.touch) { state.touch.multi = true; return; } // a second finger: no click, no scroll
  state.touch = { id: e.pointerId, x0: e.clientX, y0: e.clientY, x: e.clientX, y: e.clientY, t: Date.now(), moved: false, multi: false, last: 0, dx: 0, dy: 0 };
  e.preventDefault();
}
function touchMove(e) {
  const t = state.touch;
  if (!t || t.id !== e.pointerId || t.multi) return;
  const r = canvas.getBoundingClientRect();
  const sx = canvas.width / r.width;
  const sy = canvas.height / r.height;
  t.dx += (t.x - e.clientX) * sx;
  t.dy += (t.y - e.clientY) * sy;
  t.x = e.clientX;
  t.y = e.clientY;
  if (!t.moved && Math.hypot(t.x - t.x0, t.y - t.y0) > 8) t.moved = true;
  if (!t.moved || Date.now() - t.last < 33) return;
  t.last = Date.now();
  input({ kind: "wheel", ...point(e), dx: Math.round(t.dx), dy: Math.round(t.dy) });
  t.dx = 0; t.dy = 0;
}
function touchEnd(e) {
  const t = state.touch;
  if (!t || t.id !== e.pointerId) { if (t && t.multi) state.touch = null; return; }
  state.touch = null;
  if (t.multi) return;
  if (t.moved) { if (t.dx || t.dy) input({ kind: "wheel", ...point(e), dx: Math.round(t.dx), dy: Math.round(t.dy) }); return; }
  if (Date.now() - t.t > 500) return; // a long press: the copy / paste menu opened (browser_clip.js)
  input({ kind: "click", ...point(e), button: "left", clicks: 1 });
}

/* keys: the hidden textarea gets the focus; keys, IME text, phone keyboards and paste go to the page */
const SPECIAL = new Set(["Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown", "Insert", "ContextMenu"]);
function clipboardKey(e) {
  const k = e.key.toLowerCase();
  const mod = e.ctrlKey || e.metaKey;
  return (mod && !e.altKey && ["c", "x", "v"].includes(k)) || (e.shiftKey && k === "insert") || (mod && k === "insert") || (e.shiftKey && k === "delete");
}
function mapKey(e) {
  if (["Shift", "Control", "Alt", "Meta", "CapsLock", "Dead", "Process", "Unidentified", "AltGraph", "Compose"].includes(e.key) || e.isComposing) return null;
  const altGr = e.getModifierState && e.getModifierState("AltGraph");
  if (e.key.length === 1 && ((!e.ctrlKey && !e.metaKey && !e.altKey) || altGr || (e.ctrlKey && e.altKey && !/^[a-z0-9]$/i.test(e.key)))) return { kind: "type", text: e.key };
  let key = e.key === " " ? "Space" : e.key;
  const mods = [];
  if (e.ctrlKey) mods.push("Control");
  if (e.altKey) mods.push("Alt");
  if (e.metaKey) mods.push("Meta");
  if (e.shiftKey && key.length > 1) mods.push("Shift");
  if (key.length === 1) {
    if (!/^[A-Za-z0-9\-=[\];',./`\\]$/.test(key)) return null;
    key = key.toLowerCase();
  } else if (!SPECIAL.has(key) && key !== "Space" && !/^F([1-9]|1[0-2])$/.test(key)) return null;
  return { kind: "key", key: [...mods, key].join("+") };
}
keys.addEventListener("keydown", (e) => {
  if (isShortcut(e)) return;
  if (clipboardKey(e)) return; // the copy / cut / paste events below do the work (local clipboard)
  const mapped = mapKey(e);
  if (!mapped) return; // IME composition, phone keyboards: handled by "input" / "compositionend"
  e.preventDefault();
  input(mapped);
});
keys.addEventListener("compositionend", (e) => { if (e.data) input({ kind: "type", text: e.data.slice(0, 5000) }); keys.value = ""; });
keys.addEventListener("input", (e) => {
  if (e.isComposing) return;
  const kind = e.inputType || "";
  if (kind === "insertText" || kind === "insertReplacementText") { if (e.data) input({ kind: "type", text: e.data }); }
  else if (kind === "insertLineBreak" || kind === "insertParagraph") input({ kind: "key", key: "Enter" });
  else if (kind === "deleteContentBackward") input({ kind: "key", key: "Backspace" });
  else if (kind === "deleteContentForward") input({ kind: "key", key: "Delete" });
  keys.value = "";
});
keys.addEventListener("paste", (e) => {
  const text = e.clipboardData?.getData("text") || "";
  e.preventDefault();
  clip.paste(text);
});
function copySelection(e, cut) {
  const text = state.selection[state.active] || "";
  e.preventDefault();
  if (text) {
    e.clipboardData?.setData("text/plain", text);
    toast(`Copied ${text.length > 60 ? `${text.length} characters` : `“${text}”`}`, { level: "success", timeout: 1600 });
  }
  if (cut) input({ kind: "key", key: "Delete" });
}
keys.addEventListener("copy", (e) => copySelection(e, false));
keys.addEventListener("cut", (e) => copySelection(e, true));
on("browser.selection", (s) => { if (s && s.tab) state.selection[s.tab] = s.text || ""; });
on("browser.hover", (h) => { if (h && h.tab === state.active) setHover(h.url); });
$("#bv-kbd").classList.toggle("hidden", !COARSE);
$("#bv-kbd").addEventListener("click", () => {
  if (keys.dataset.open) { delete keys.dataset.open; keys.blur(); return; }
  keys.dataset.open = "1";
  $("#bv-kbd").setAttribute("aria-pressed", "true");
  keys.focus();
});

/* ------------------------------------------------------------------ AI indicators */
function overlayRect(box) {
  const sx = canvas.clientWidth / canvas.width;
  const sy = canvas.clientHeight / canvas.height;
  return { left: box[0] * sx, top: box[1] * sy, width: box[2] * sx, height: box[3] * sy };
}
function ripple(pt) {
  if (!pt) return;
  const r = overlayRect([pt[0], pt[1], 0, 0]);
  const dot = el("span", { class: "bv-ripple" });
  dot.style.left = `${r.left}px`;
  dot.style.top = `${r.top}px`;
  overlay.append(dot);
  setTimeout(() => dot.remove(), 1000);
}
function highlight(box, label = "") {
  if (!box) return;
  const r = overlayRect(box);
  const node = el("div", { class: "bv-hl", title: label });
  Object.assign(node.style, { left: `${r.left - 3}px`, top: `${r.top - 3}px`, width: `${r.width + 6}px`, height: `${r.height + 6}px` });
  overlay.append(node);
  setTimeout(() => node.remove(), 1700);
}
on("browser.tabs", (msg) => {
  state.tabs = msg.tabs || [];
  state.aiTab = msg.ai_tab;
  renderTabs();
  ensureActive();
  updateChrome();
});
on("browser.tab", (tab) => {
  upsertTab(tab);
  renderTabs();
  if (tab.id === state.active) updateChrome();
});
on("browser.ai", (a) => {
  if (!a || a.tab !== state.active) {
    if (a && a.kind === "waiting") toast(a.label, { level: "warn", title: "The AI needs you", action: { label: "Show", run: () => activate(a.tab) } });
    return;
  }
  if (a.kind === "waiting") {
    $("#bv-wait-label").textContent = a.label;
    $("#bv-wait-banner").classList.remove("hidden");
    $("#bv-wait-banner").classList.add("flex");
    return;
  }
  ripple(a.point);
  highlight(a.box, a.label);
  setStatus(`AI: ${a.label}`);
});
$("#bv-wait-close").addEventListener("click", () => { $("#bv-wait-banner").classList.add("hidden"); $("#bv-wait-banner").classList.remove("flex"); });
on("browser.dialog", (d) => toast(d.message || "(empty)", { title: `The page showed a ${d.type}`, level: "info", timeout: 8000 }));
on("browser.download", (d) => {
  const level = d.status === "ok" ? "success" : d.status === "downloading" ? "info" : d.status === "infected" ? "error" : "warn";
  const text = d.status === "downloading" ? `Downloading ${d.name}…` : d.status === "ok" ? `${d.name} saved to downloads/ (virus scan: ${d.detail || "clean"})` : `${d.name}: ${d.status} - ${d.detail || ""}`;
  toast(text, { level, title: "Download" });
});
on("browser.filechooser", (d) => { if (d.tab === state.active) pickFiles(d.multiple); });
on("connection", ({ connected }) => { if (connected && state.active) activate(state.active); });
document.addEventListener("visibilitychange", () => {
  if (!state.active) return;
  if (document.hidden) send("browser.detach", { tab: state.active });
  else activate(state.active);
});

$("#bv-takeover").addEventListener("click", async () => {
  const t = await call(() => api.post(`/api/browser/tabs/${state.active}/takeover`, {}));
  if (t) { upsertTab(t); renderTabs(); updateChrome(); toast("You have the tab - the AI paused.", { level: "success" }); focusPage(); }
});
$("#bv-release").addEventListener("click", async () => {
  const t = await call(() => api.post(`/api/browser/tabs/${state.active}/release`, {}));
  if (t) { upsertTab(t); renderTabs(); updateChrome(); toast("The AI may continue in this tab.", { level: "info" }); }
});

/* ------------------------------------------------------------------ AI vision overlay */
function clearOverlay() { overlay.replaceChildren(); }
function drawScan() {
  clearOverlay();
  if (!state.vision || !state.scan) return;
  for (const e of state.scan.elements) {
    if (!e.box || e.onscreen === false) continue;
    const r = overlayRect(e.box);
    const color = KIND_COLOR[e.kind] || "#f59e0b";
    const box = el("div", { class: "bv-box", title: `#${e.id} ${e.kind}: ${e.text || ""}` });
    Object.assign(box.style, { left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px`, color });
    const tag = el("span", { class: "bv-tag" }, el("b", { text: String(e.id) }));
    tag.style.background = color;
    box.append(tag);
    overlay.append(box);
  }
}
async function rescan() {
  if (!state.active) return;
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/scan`, {}));
  if (!res) return;
  state.scan = res;
  drawScan();
  renderScanList();
}
const rescanSoon = debounce(() => rescan(), 900);
function toggleVision(force) {
  state.vision = typeof force === "boolean" ? force : !state.vision;
  $("#bv-vision").setAttribute("aria-pressed", state.vision ? "true" : "false");
  $("#bv-vision").classList.toggle("text-brand-400", state.vision);
  if (state.vision) rescan(); else clearOverlay();
}

function renderScanList() {
  const list = $("#bv-scan-list");
  const counts = $("#bv-scan-counts");
  if (!state.scan) { list.replaceChildren(el("div", { class: "empty py-6 text-sm", text: "Scan the page to see its clickables." })); return; }
  const c = state.scan.counts || {};
  counts.replaceChildren(
    el("span", { class: "badge", text: `${c.total ?? 0} clickables` }),
    el("span", { class: "badge badge-ok", text: `${c.visible ?? 0} on screen` }),
    el("span", { class: "badge badge-brand", text: `${c.both ?? 0} source+DOM` }),
    el("span", { class: "badge badge-warn", text: `${c.source_only ?? 0} source only` }),
    el("span", { class: "badge", text: `source: ${state.scan.source || "?"}` }));
  list.replaceChildren(...state.scan.elements.slice(0, 250).map((e) => {
    const row = el("button", { title: "Show where it is on the page", class: "flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[12.5px] hover:bg-surface-2", type: "button" },
      el("span", { class: "grid h-5 min-w-6 place-items-center rounded-md bg-surface-3 px-1 text-[10.5px] font-semibold tabular-nums", text: String(e.id) }),
      el("span", { class: "badge px-1.5 py-0 text-[10px]", text: e.kind }),
      el("span", { class: "min-w-0 flex-1 truncate", text: e.text || e.label || e.href || "(no text)" }),
      e.onscreen === false ? el("span", { class: "text-[10px] text-ink-faint", text: "off-screen" }) : null);
    row.addEventListener("click", () => { if (e.box) highlight(e.box, e.text); else toast(e.goes_to || e.href || "Not rendered on screen (found in the page source only).", { level: "info" }); });
    return row;
  }));
}

/* ------------------------------------------------------------------ locate */
$("#bv-locate").addEventListener("submit", async (e) => {
  e.preventDefault();
  const target = $("#bv-locate-target").value.trim();
  if (!target || !state.active) return;
  const out = $("#bv-locate-out");
  out.classList.remove("hidden");
  out.replaceChildren(el("div", { class: "flex items-center gap-2 text-xs text-ink-muted" }, spinner(), "Scanning, reading the screen (OCR) and fusing…"));
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/locate`, { target }));
  if (!res) { out.classList.add("hidden"); return; }
  if (!res.ok) {
    out.replaceChildren(el("div", { class: "alert alert-warn text-xs", text: res.error }),
      res.visible_texts?.length ? el("p", { class: "mt-1 text-[11px] text-ink-faint", text: `On screen: ${res.visible_texts.join(" · ")}` }) : null);
    return;
  }
  const ev = res.evidence || {};
  const pct = Math.round((res.confidence || 0) * 100);
  const bar = el("div", { class: "h-1.5 overflow-hidden rounded-full bg-surface-3" }, el("i", { class: "block h-full rounded-full bg-gradient-to-r from-brand-400 to-accent" }));
  bar.firstChild.style.width = `${pct}%`;
  const shot = el("button", { title: "A picture of the page with a number on every button and field", class: "btn-ghost btn-xs", type: "button" }, "Annotated screenshot");
  shot.addEventListener("click", () => showImage(res.screenshot, `Located: ${target}`));
  out.replaceChildren(el("div", { class: "card space-y-2 p-3 text-[12.5px]" },
    el("div", { class: "font-medium", text: res.how }),
    bar,
    el("div", { class: "flex flex-wrap gap-1.5" },
      ...(res.sources || []).map((s) => el("span", { class: "badge badge-brand", text: s })),
      res.grid_cell ? el("span", { class: "badge", text: `cell ${res.grid_cell}` }) : null,
      res.element_id ? el("span", { class: "badge", text: `element #${res.element_id}` }) : null,
      res.ambiguous ? el("span", { class: "badge badge-warn", text: "was ambiguous" }) : null),
    ev.dom ? el("div", { class: "text-ink-muted", text: `DOM text match ${ev.dom.score} - “${ev.dom.text}”` }) : null,
    ev.ocr ? el("div", { class: "text-ink-muted", text: `OCR ${ev.ocr.score} - read “${ev.ocr.text}” (conf ${ev.ocr.conf})` }) : null,
    ev.source ? el("div", { class: "text-ink-muted", text: `Page source line ${ev.source.line}` }) : null,
    ev.vision ? el("div", { class: "text-ink-muted", text: `Gemma vision: ${ev.vision.reason || "picked it"} (${ev.vision.confidence})` }) : null,
    shot));
  highlight(res.box, res.how);
});

/* ------------------------------------------------------------------ screenshot + image dialog */
function showImage(url, title) {
  const body = el("div", { class: "space-y-2" }, el("img", { src: url, alt: title, class: "w-full rounded-xl border border-line" }),
    el("a", { title: "Open the picture in a new tab", href: url, target: "_blank", rel: "noopener", class: "text-xs text-brand-400 underline", text: "Open full size" }));
  dialog({ title, body, wide: true, actions: [{ label: "Close", value: true, kind: "primary" }] });
}
async function annotatedShot() {
  if (!state.active) return;
  setStatus("Taking an annotated screenshot…");
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/screenshot`, { grid: true, save: false }));
  setStatus(activeTab()?.title || "");
  if (res) showImage(res.url, `Screenshot - ${res.numbered} numbered elements, ${res.grid_cell_px}px grid`);
}

/* ------------------------------------------------------------------ side panel */
function showPanel(name) {
  const box = $("#bv-panel");
  if (!name) return;
  state.panel = name;
  box.classList.remove("hidden");
  box.classList.add("flex");
  document.body.classList.add("bv-panel-open"); // toasts keep clear of the panel
  $("#bv-panel-toggle").setAttribute("aria-pressed", "true");
  $$("#bv-panel-tabs [data-panel]").forEach((b) => {
    b.classList.toggle("bv-chip-on", b.dataset.panel === name);
    b.setAttribute("aria-selected", String(b.dataset.panel === name));
    if (b.dataset.panel === name) b.scrollIntoView({ block: "nearest", inline: "nearest" });
  });
  $$("[data-section]", box).forEach((s) => s.classList.toggle("hidden", s.dataset.section !== name));
  if (name === "reader") loadReader();
  if (name === "elements" && !state.scan) rescan();
  if (name === "bookmarks") ensureList("bookmarks");
  if (name === "history") ensureList("history");
  if (name === "downloads") ensureList("downloads");
  if (name === "extension") loadExtensions();
  if (name === "settings") loadSettings();
}
function hidePanel() {
  const box = $("#bv-panel");
  box.classList.add("hidden");
  box.classList.remove("flex");
  document.body.classList.remove("bv-panel-open");
  $("#bv-panel-toggle").setAttribute("aria-pressed", "false");
}
function togglePanel() {
  const open = !$("#bv-panel").classList.contains("hidden");
  if (open) hidePanel(); else showPanel(state.panel || "ai");
}
$$("#bv-panel-tabs [data-panel]").forEach((b) => b.addEventListener("click", () => showPanel(b.dataset.panel)));
$("#bv-panel-close").addEventListener("click", () => hidePanel());

/* reader */
async function loadReader() {
  const head = $("#bv-reader-head");
  const body = $("#bv-reader-body");
  if (!state.active) { body.replaceChildren(el("div", { class: "empty", text: "No tab." })); return; }
  head.replaceChildren(el("div", { class: "skeleton h-6 w-2/3" }));
  body.replaceChildren(el("div", { class: "skeleton h-24" }));
  const res = await call(() => api.get(`/api/browser/tabs/${state.active}/reader${qs({ limit: 60000 })}`));
  if (!res) return;
  head.replaceChildren(el("h2", { class: "text-lg font-semibold leading-snug", text: res.title || "Untitled" }),
    el("p", { class: "mt-1 text-[11.5px] text-ink-faint", text: [res.site, res.byline, `${res.words} words`].filter(Boolean).join(" · ") }));
  if (!res.text) { body.replaceChildren(el("div", { class: "empty", text: "No readable text on this page." })); return; }
  setMarkdown(body, res.text);
}

/* page AI: one answer about the page that is not kept in a chat (toolbar button, Alt+A, private tabs) */
async function pageAi(action, extra = {}) {
  if (!state.active) { toast("Open a page first.", { level: "warn" }); return; }
  showPanel("ai");
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/ai`, { action, ...extra }));
  if (!res) return;
  state.aiJob = res.job_id;
  state.aiText = "";
  $("#bv-ai-out").classList.remove("hidden");
  $("#bv-ai-kind").textContent = { summarize: "Summary", explain: "Explained", translate: `Translation (${extra.language || ""})`, ask: `Q: ${extra.question || ""}` }[action];
  $("#bv-ai-typing").classList.remove("hidden");
  $("#bv-ai-text").replaceChildren();
}
on("job.delta", (d) => {
  if (!d || d.job_id !== state.aiJob) return;
  state.aiText += d.delta;
  setMarkdown($("#bv-ai-text"), state.aiText);
});
on("job.done", (d) => {
  if (!d || d.job_id !== state.aiJob) return;
  $("#bv-ai-typing").classList.add("hidden");
  if (d.status === "succeeded" && d.result?.text) setMarkdown($("#bv-ai-text"), d.result.text);
  else if (d.status !== "succeeded") $("#bv-ai-text").replaceChildren(el("div", { class: "alert alert-error text-xs", text: d.error || `The job ${d.status}.` }));
  state.aiJob = null;
});
$("#bv-summarize").addEventListener("click", () => pageAi("summarize"));
$("#bv-ai-close").addEventListener("click", () => { state.aiJob = null; $("#bv-ai-out").classList.add("hidden"); });

/* the AI panel: a chat about the pages (browser_panel.js); links in it open here */
function openHere(url) { if (state.tabs.length < TAB_LIMIT) newTab(url); else navigate(url); }
panel = chatPanel({ activeTab, openUrl: openHere, quickAnswer: pageAi });
tools = pageTools({ activeTab, canInput, call, overlay, overlayRect, setStatus, showPanel });
clip = pageClipboard({ canvas, activeTab, canInput, input, point, openUrl: openHere, focusPage, picking: () => tools.picking(), maxPaste: Number(app.dataset.pasteChars) || 100000 });
$("#bv-paste").classList.toggle("hidden", !COARSE);
$("#bv-paste").addEventListener("click", () => clip.pasteFromClipboard());

/* lists */
function row(main, sub, actions = [], badge = null) {
  return el("div", { class: "group flex items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-surface-2 animate-fade" },
    el("div", { class: "min-w-0 flex-1" }, el("div", { class: "truncate text-[13px]", text: main }), el("div", { class: "truncate text-[11px] text-ink-faint", text: sub })),
    badge, ...actions);
}
function iconBtn(path, label, fn, cls = "") {
  const b = el("button", { class: `btn-icon size-7 opacity-70 group-hover:opacity-100 ${cls}`, type: "button", title: label, "aria-label": label }, svgIcon(path, "size-3.5"));
  b.addEventListener("click", (e) => { e.stopPropagation(); fn(); });
  return b;
}
function ensureList(name) {
  if (state.lists[name]) return;
  if (name === "bookmarks") {
    state.lists.bookmarks = liveList({ container: $("#bv-bm-list"), url: "/api/browser/bookmarks", entity: "browser_bookmark", limit: 40, empty: "No bookmarks yet - use the star in the toolbar.",
      render: (b) => row(b.title || b.url, b.url, [
        iconBtn(ICON.open, "Open", () => navigate(b.url)),
        iconBtn(ICON.trash, "Delete bookmark", async () => { if (await confirmDialog("Delete bookmark?", b.title || b.url, { danger: true, okLabel: "Delete" })) call(() => api.del(`/api/browser/bookmarks/${b.id}`)); }, "hover:text-bad"),
      ]) });
    $("#bv-bm-search").addEventListener("input", debounce((e) => state.lists.bookmarks.setParams({ q: e.target.value.trim() }), 300));
  }
  if (name === "history") {
    state.lists.history = liveList({ container: $("#bv-hist-list"), url: "/api/browser/history", entity: "browser_history", limit: 40, empty: "No history.",
      render: (h) => row(h.title || h.url, `${hostOf(h.url)} · ${timeAgo(h.visited_at)}`, [
        iconBtn(ICON.open, "Open", () => navigate(h.url)),
        iconBtn(ICON.trash, "Remove from history", () => call(() => api.del(`/api/browser/history/${h.id}`)), "hover:text-bad"),
      ], h.by_ai ? el("span", { class: "badge badge-brand px-1.5 py-0 text-[10px]", text: "AI" }) : null) });
    const apply = () => {
      const who = $("#bv-hist-who").value;
      state.lists.history.setParams({ q: $("#bv-hist-search").value.trim(), by_ai: who === "ai" ? "true" : who === "me" ? "false" : "" });
    };
    $("#bv-hist-search").addEventListener("input", debounce(apply, 300));
    $("#bv-hist-who").addEventListener("change", apply);
  }
  if (name === "downloads") {
    const tone = { ok: "badge-ok", infected: "badge-bad", refused: "badge-warn", error: "badge-bad", pending: "" };
    state.lists.downloads = liveList({ container: $("#bv-dl-list"), url: "/api/browser/downloads", entity: "browser_download", limit: 30, empty: "No downloads yet.",
      render: (d) => row(d.path || d.url, `${d.detail || ""} · ${timeAgo(d.created_at)}`,
        d.status === "ok" && d.file_id ? [el("a", { class: "btn-icon size-7", href: `/api/browser/downloads/file/${d.file_id}`, title: "Save a copy", "aria-label": "Save a copy" }, svgIcon(ICON.file, "size-3.5"))] : [],
        el("span", { class: `badge ${tone[d.status] || ""} px-1.5 py-0 text-[10px]`, text: d.status })) });
  }
}
$("#bv-hist-clear").addEventListener("click", async () => {
  if (!(await confirmDialog("Clear all browsing history?", "Every history entry (yours and the AI's) is deleted on all devices.", { danger: true, okLabel: "Clear history" }))) return;
  const res = await call(() => api.post("/api/browser/history/clear", {}));
  if (res) toast(`${res.deleted} entries deleted.`, { level: "success" });
});
$("#bv-dl-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("#bv-dl-url").value.trim();
  if (!url) return;
  toast("Downloading and scanning…", { level: "info" });
  const res = await call(() => api.post("/api/browser/downloads", { url }));
  if (res) {
    toast(res.ok ? `Saved ${res.name} (${fmtBytes(res.size || 0)})` : `${res.status}: ${res.detail}`, { level: res.ok ? "success" : "warn", title: "Download" });
    if (res.ok) $("#bv-dl-url").value = "";
  }
});

/* extension devices */
async function loadExtensions() {
  const list = $("#bv-ext-list");
  const res = await call(() => api.get("/api/browser/extensions"));
  if (!res) return;
  state.ext = { t: Date.now(), online: (res.items || []).some((d) => d.online && !d.blocked) };
  if (!res.items.length) { list.replaceChildren(el("div", { class: "empty py-8 text-sm", text: "No browser extension is paired yet." })); return; }
  list.replaceChildren(...res.items.map((d) => {
    const out = el("div", { class: "hidden max-h-64 overflow-y-auto rounded-lg bg-surface-0/60 p-2 text-[12px]" });
    const run = async (action, args = {}) => {
      out.classList.remove("hidden");
      out.replaceChildren(el("div", { class: "flex items-center gap-2 text-ink-muted" }, spinner(), `${action}…`));
      const r = await call(() => api.post(`/api/browser/extensions/${d.id}/command`, { action, args }));
      if (!r) { out.classList.add("hidden"); return; }
      if (!r.ok) { out.replaceChildren(el("div", { class: "text-warn", text: r.error || "failed" })); return; }
      const data = r.result || {};
      if (action === "page.screenshot" && data.data_url) { out.replaceChildren(el("img", { src: data.data_url, alt: "Screenshot of the tab", class: "w-full rounded-lg" })); return; }
      if (action === "tabs.list") { out.replaceChildren(...(data.tabs || []).map((t) => el("div", { class: "truncate py-0.5", text: `${t.active ? "● " : ""}${t.title || t.url}` }))); return; }
      if (action === "page.summarize") { setMarkdown(out, data.summary || "(no summary)"); return; }
      out.replaceChildren(el("pre", { class: "whitespace-pre-wrap", text: JSON.stringify(data, null, 1).slice(0, 3000) }));
    };
    const btn = (label, fn) => { const b = el("button", { title: { Tabs: "List the tabs that are open there", "Open URL…": "Open an address in a new tab there", Screenshot: "Take a picture of the page that is open there",
      "Scan page": "List the buttons, links and fields of that page", "Summarize page": "Let the AI sum up that page" }[label], class: "btn btn-xs", type: "button", disabled: !d.online }, label); b.addEventListener("click", fn); return b; };
    return el("div", { class: "card space-y-2 p-3" },
      el("div", { class: "flex items-center gap-2" }, el("span", { class: "pulse-dot", dataset: { state: d.online ? "idle" : "down" } }),
        el("span", { class: "font-medium text-sm", text: d.name }), el("span", { class: "ml-auto text-[11px] text-ink-faint", text: d.online ? "online" : `offline${d.last_seen_at ? ` · ${timeAgo(d.last_seen_at)}` : ""}` })),
      el("div", { class: "flex flex-wrap gap-1.5" },
        btn("Tabs", () => run("tabs.list")),
        btn("Open URL…", async () => { const url = await promptDialog("Open in your browser", { label: "Address", placeholder: "https://…", okLabel: "Open" }); if (url) run("tab.open", { url: /^https?:\/\//i.test(url) ? url : `https://${url}`, active: true }); }),
        btn("Screenshot", () => run("page.screenshot")),
        btn("Scan page", () => run("page.scan")),
        btn("Summarize page", () => run("page.summarize"))),
      out);
  }));
}

/* settings: the search engine (per user) */
function setEngine(key) {
  state.engine = key;
  $("#bv-engine").value = key;
  addr.placeholder = `Search ${engineName(key)} or enter an address (Ctrl+L)`;
}
async function loadSettings() {
  tools.loadHints();
  const res = await api.get("/api/browser/settings").catch(() => null);
  if (res && res.search_engine) setEngine(res.search_engine);
  const status = await api.get("/api/browser/status").catch(() => null);
  if (status) {
    const b = status.browser || {};
    $("#bv-info-browser").textContent = b.channel ? `${{ msedge: "Microsoft Edge", chrome: "Google Chrome", chromium: "Chromium", bundled: "Chromium (headless shell)" }[b.channel] || b.channel} ${status.version || ""}` : "Starts with the first tab.";
    $("#bv-info-profile").textContent = !status.running ? "Sign-ins and cookies are kept between restarts." : status.profile?.persistent ? "Sign-ins and cookies are kept between restarts (this PC only)." : `Sign-ins are NOT kept right now: ${status.profile?.error || "temporary profile"}.`;
  }
}
$("#bv-engine").addEventListener("change", async (e) => {
  const key = e.target.value;
  const res = await call(() => api.patch("/api/browser/settings", { search_engine: key }));
  if (res) { setEngine(res.search_engine); toast(`Searches now use ${engineName(res.search_engine)}.`, { level: "success" }); }
});
onSync("browser_settings", ({ data }) => {
  if (!data) return;
  if (typeof data.adblock === "boolean") { $("#bv-adblock").checked = data.adblock; renderBlocked(activeTab()); }
  if (data.search_engine) setEngine(data.search_engine);
});

/* ------------------------------------------------------------------ file chooser (uploads only via the app) */
async function pickFiles(multiple) {
  const chosen = new Set();
  const listBox = el("div", { class: "max-h-72 space-y-1 overflow-y-auto" });
  const search = el("input", { title: "Find a file by name", class: "input h-9", placeholder: "Search workspace files", "aria-label": "Search workspace files" });
  async function load(q = "") {
    listBox.replaceChildren(el("div", { class: "skeleton h-10" }));
    const page = await call(() => api.get(`/api/browser/workspace-files${qs({ q, limit: 60 })}`));
    if (!page) return;
    listBox.replaceChildren(...(page.items.length ? page.items.map((f) => {
      const box = el("input", { title: "Choose this file", type: multiple ? "checkbox" : "radio", name: "bv-file", class: "accent-brand-500" });
      box.checked = chosen.has(f.path);
      box.addEventListener("change", () => { if (!multiple) chosen.clear(); if (box.checked) chosen.add(f.path); else chosen.delete(f.path); });
      return el("label", { class: "flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-[13px] hover:bg-surface-2" }, box,
        el("span", { class: "min-w-0 flex-1 truncate", text: f.path }), el("span", { class: "text-[11px] text-ink-faint", text: fmtBytes(f.size || 0) }));
    }) : [el("div", { class: "empty py-6 text-sm", text: "No matching files in the workspace." })]));
  }
  search.addEventListener("input", debounce(() => load(search.value.trim()), 300));
  load();
  const body = el("div", { class: "space-y-3" }, el("p", { text: "The page wants a file. Pick it from your Elvin Ace workspace - files never leave the app any other way." }), search, listBox);
  const ok = await dialog({ title: "Choose a file for the page", body, wide: true, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Attach", value: true, kind: "primary" }] });
  if (ok !== true || !chosen.size) return;
  const res = await call(() => api.post(`/api/browser/tabs/${state.active}/files`, { paths: [...chosen] }));
  if (res?.ok) toast(`Attached ${res.count} file(s) to the page.`, { level: "success" });
}

/* ------------------------------------------------------------------ toolbar + shortcuts */
$("#bv-address-form").addEventListener("submit", (e) => { e.preventDefault(); navigate(addr.value); addr.blur(); });
addr.addEventListener("focus", () => addr.select());
addr.addEventListener("blur", () => setTimeout(updateChrome, 100));
$("#bv-back").addEventListener("click", () => tabAction("back"));
$("#bv-forward").addEventListener("click", () => tabAction("forward"));
$("#bv-reload").addEventListener("click", () => tabAction("reload"));
$("#bv-newtab").addEventListener("click", () => newTab());
$("#bv-newprivate").addEventListener("click", () => newTab("", { privateTab: true }));
$("#bv-empty-new").addEventListener("click", () => newTab());
$("#bv-empty-private").addEventListener("click", () => newTab("", { privateTab: true }));
$("#bv-vision").addEventListener("click", () => toggleVision());
$("#bv-shot").addEventListener("click", () => annotatedShot());
$("#bv-reader").addEventListener("click", () => showPanel("reader"));
$("#bv-panel-toggle").addEventListener("click", () => togglePanel());
/* the star: filled while the page is bookmarked - in every tab and on every device that shows it */
const marks = new Map(); // address -> {id, title, folder} of its bookmark, null = not bookmarked, "?" = being asked
function renderStar() {
  const star = $("#bv-bookmark");
  const url = activeTab()?.url || "";
  const web = /^https?:/.test(url);
  const mark = web ? marks.get(url) : null;
  const on_ = !!mark && mark !== "?";
  star.setAttribute("aria-pressed", String(on_));
  star.title = on_ ? "Bookmarked - click to remove the bookmark (Alt+B)" : "Bookmark this page (Alt+B)";
  star.setAttribute("aria-label", on_ ? "Remove the bookmark" : "Bookmark");
  if (web && mark === undefined) askStar(url);
}
async function askStar(url) {
  if (marks.size > 300) marks.clear();
  marks.set(url, "?");
  const page = await api.get(`/api/browser/bookmarks${qs({ url, limit: 1 })}`).catch(() => null);
  if (marks.get(url) === "?") { if (page) marks.set(url, page.items[0] || null); else marks.delete(url); }
  if (page) renderStar();
}
async function addMark(url, title, folder = "") {
  marks.set(url, { id: 0, title, folder }); // glows at once
  renderStar();
  const res = await call(() => api.post("/api/browser/bookmarks", { url, title, folder }));
  marks.set(url, res || null);
  renderStar();
  return res;
}
$("#bv-bookmark").addEventListener("click", async () => {
  const t = activeTab();
  if (!t || !/^https?:/.test(t.url)) { toast("Open a web page to bookmark it.", { level: "warn" }); return; }
  const url = t.url;
  const mark = marks.get(url);
  if (!mark || mark === "?") { if (await addMark(url, t.title)) setStatus("Bookmarked"); return; }
  if (!mark.id) return; // still being saved
  marks.set(url, null);
  renderStar();
  if (!(await call(() => api.del(`/api/browser/bookmarks/${mark.id}`)))) { marks.set(url, mark); renderStar(); return; }
  toast("Bookmark removed.", { level: "info", timeout: 7000, action: { label: "Undo", run: () => addMark(url, mark.title, mark.folder || "") } });
});
onSync("browser_bookmark", ({ action, id, data }) => {
  if (!data?.url) return;
  if (action === "delete") { if (marks.get(data.url)?.id === id) marks.set(data.url, null); } else marks.set(data.url, { ...data, id });
  renderStar();
});
$("#bv-adblock").addEventListener("change", async (e) => {
  const box = e.target;
  const res = await call(() => api.post("/api/browser/adblock", { enabled: box.checked }));
  if (!res) box.checked = !box.checked;
  else setStatus(box.checked ? "Ad and tracker blocking is on" : "Ad and tracker blocking is off - reload the page to load its ads");
  renderBlocked(activeTab());
});
/* the network-guard note opens on a click (its button also has a tooltip) */
function showGuard(open) { $("#bv-guard-note").classList.toggle("hidden", !open); $("#bv-guard").setAttribute("aria-expanded", String(open)); }
$("#bv-guard").addEventListener("click", (e) => { e.stopPropagation(); showGuard($("#bv-guard-note").classList.contains("hidden")); });
document.addEventListener("click", (e) => { if (!e.target.closest?.("#bv-guard-note")) showGuard(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") showGuard(false); });

const SHORTCUTS = [["Ctrl+L / F6", "Address bar"], ["Alt+T", "New tab"], ["Alt+N", "New private tab"], ["Alt+W", "Close tab"], ["Alt+1…9", "Switch tab"], ["Alt+← / Alt+→", "Back / forward"], ["Alt+R", "Reload"], ["Alt+B", "Bookmark"], ["Alt+M", "Reader mode"], ["Alt+V", "AI vision overlay"], ["Alt+S", "Annotated screenshot"], ["Alt+P", "Side panel"], ["Alt+A", "Summarize the page"], ["Alt+C", "Ask about the page in a chat"], ["Alt+H", "Hide an element of the page"], ["Alt+U", "Focus mode on / off"], ["Ctrl+C / Ctrl+X / Ctrl+V (in the page)", "Copy, cut, paste"], ["Right-click, or press and hold", "Copy, paste, link and picture menu"], ["Esc (in the address bar)", "Back to the page"], ["?", "This help"]];
function help() {
  const body = el("div", { class: "grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-[13px]" },
    ...SHORTCUTS.flatMap(([k, v]) => [el("kbd", { class: "rounded-md border border-line bg-surface-2 px-1.5 py-0.5 text-[11.5px]", text: k }), el("span", { text: v })]));
  dialog({ title: "Keyboard shortcuts", body, actions: [{ label: "Got it", value: true, kind: "primary" }] });
}
$("#bv-help").addEventListener("click", help);

function isShortcut(e) {
  const k = e.key;
  if ((e.ctrlKey && k.toLowerCase() === "l") || k === "F6") return true;
  return e.altKey && !e.ctrlKey && !e.metaKey && /^(t|n|w|r|b|m|v|s|p|a|c|h|u|arrowleft|arrowright|[1-9])$/i.test(k);
}
document.addEventListener("keydown", (e) => {
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName) || document.activeElement?.isContentEditable;
  if (document.querySelector(".dialog-backdrop")) return;
  if (e.key === "Escape" && tools?.picking()) { e.preventDefault(); tools.stop(); return; }
  if ((e.ctrlKey && e.key.toLowerCase() === "l") || e.key === "F6") { e.preventDefault(); addr.focus(); return; }
  if (e.key === "Escape" && document.activeElement === addr) { addr.blur(); updateChrome(); focusPage(); return; }
  if (e.altKey && !e.ctrlKey && !e.metaKey) {
    const key = e.key.toLowerCase();
    const map = {
      t: () => newTab(), n: () => newTab("", { privateTab: true }), w: () => state.active && closeTab(state.active), r: () => tabAction("reload"), b: () => $("#bv-bookmark").click(),
      m: () => showPanel("reader"), v: () => toggleVision(), s: () => annotatedShot(), p: () => togglePanel(), a: () => pageAi("summarize"), c: () => { showPanel("ai"); panel.focus(); }, h: () => tools.toggle(), u: () => tools.toggleFocus(),
      arrowleft: () => tabAction("back"), arrowright: () => tabAction("forward"),
    };
    if (/^[1-9]$/.test(key)) { const t = state.tabs[Number(key) - 1]; if (t) { e.preventDefault(); activate(t.id); } return; }
    if (map[key]) { e.preventDefault(); map[key](); }
    return;
  }
  if (!typing && e.key === "?") { e.preventDefault(); help(); }
});

/* ------------------------------------------------------------------ boot */
async function boot() {
  setEngine(state.engine);
  if (!state.enabled) {
    const box = $("#bv-unavailable");
    box.textContent = `The built-in browser is unavailable: ${app.dataset.reason || "unknown reason"}`;
    box.classList.remove("hidden");
    $$("#bv-app button, #bv-address").forEach((b) => { if (!b.closest("#bv-panel")) b.disabled = true; });
    return;
  }
  tools.load();
  await loadTabs();
  const params = new URLSearchParams(location.search);
  const wantedTab = params.get("tab");
  const wantedUrl = params.get("url");
  if (wantedUrl) {
    history.replaceState(null, "", "/browser");
    await newTab(wantedUrl);
  } else if (wantedTab && state.tabs.some((t) => t.id === wantedTab)) {
    history.replaceState(null, "", "/browser");
    await activate(wantedTab);
  } else {
    ensureActive();
  }
  renderTabs();
  updateChrome();
  layout();
  renderScanList();
}
boot();
