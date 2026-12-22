/*! Elvin Ace - pages/office-slides.js: the presentation editor.
    Slide sorter rail (drag to reorder; a collapsible strip under the slide on phones) + grid sorter view, 16:9 canvas
    stage (shapes, text, tables, images incl. FLUX pictures, charts, crop, rotate, snapping...), themes, layouts,
    backgrounds (incl. FLUX), transitions, speaker notes, properties panel, undo/redo for everything, autosave as
    versions with live sync across devices, AI edits, export and slideshow (P / F5 / Shift+F5). */
import { api } from "../core/api.js";
import { $, dialog, el, toast } from "../core/ui.js";
import {
  Autosaver, META, PAGE, aiEditDialog, bindStatus, clamp, clone, download, isEditable, keyCombo, officeApi, resolveColor,
  slideTheme, uid, versionsDialog,
} from "../office/common.js";
import { History } from "../office/history.js";
import { closeMenu, closePopover, colorPicker, contextMenu, hint, icon, popover, setPressed, shortcutsHelp, tbtn, tgroup, tselect, tsep } from "../office/menus.js";
import { CanvasEditor, emptyRows, isLine, isTable, isTexty, makeElement } from "../office/canvas.js";
import { applyBackground, gradientCss, renderSlide } from "../office/render.js";
import { fluxAvailable, fluxGate, fluxReason, generateFlux, pickImage, uploadImage } from "../office/media.js";
import { KIND_LABELS } from "../office/charts.js";
import { currentFormat, selectedParas } from "../office/richtext.js";

const page = $("#office-page");
const fileId = Number(PAGE.fileId);
const LAYOUT_ROLES = new Set(["title", "subtitle", "body", "left", "right", "quote", "author", "stat", "caption", "mark", "accent", "image", "chart"]);
const ROLE_FALLBACK = { body: ["body", "left", "quote", "caption"], left: ["left", "body"], right: ["right"], subtitle: ["subtitle", "caption", "author"],
  caption: ["caption", "subtitle", "body"], quote: ["quote", "body"], author: ["author", "subtitle"], stat: ["stat"], title: ["title"] };
const FONT_SIZES = [10, 12, 14, 16, 18, 20, 24, 28, 32, 36, 40, 48, 56, 64, 72, 88, 104, 128, 160];
const ZOOMS = [["fit", "Fit"], ["0.5", "50%"], ["0.75", "75%"], ["1", "100%"], ["1.25", "125%"], ["1.5", "150%"], ["2", "200%"]];
const FONT_LABELS = { heading: "Theme heading", body: "Theme body", sans: "Sans", serif: "Serif", mono: "Mono", display: "Display", hand: "Handwriting" };
const GRADIENTS = [["#1e1b4b", "#5b21b6", 135], ["#0f172a", "#334155", 160], ["#f97316", "#be185d", 135], ["#0c4a6e", "#0891b2", 135], ["#052e16", "#166534", 160],
  ["#fdf2f8", "#e0e7ff", 135], ["#fef3c7", "#fde68a", 180], ["#111827", "#7c3aed", 120], ["#ecfeff", "#a5f3fc", 160], ["#18181b", "#3f3f46", 90]];

const LAYOUT_ORDER = ["title", "title-content", "two-column", "section", "image-left", "image-right", "quote", "big-number", "chart", "title-only", "blank"];
/** META.layouts in a friendly order (the JSON from the server has sorted keys). */
const layoutEntries = () => Object.entries(META.layouts || {}).sort(([a], [b]) => {
  const ia = LAYOUT_ORDER.indexOf(a); const ib = LAYOUT_ORDER.indexOf(b);
  return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
});
const hist = new History({ limit: 300, onChange: () => updateUndo() });
const ui = {};
let deck = null;
let cur = 0;
let saver = null;
let canvas = null;
let view = "edit";
let zoom = "fit";
let thumbTimer = null;
let lastSelection = "";
const TABLE_MAX = { rows: META.table_limits?.rows || 200, cols: META.table_limits?.cols || 20 };
const RAIL_KEY = "elvin.slides.rail";

/* ================================================================== helpers */
const phoneQuery = window.matchMedia("(max-width: 760px)");
/** Phones get the slide list as a collapsible strip under the slide, and the slide fitted to the width. */
const isPhone = () => phoneQuery.matches;
const thumbWidth = () => (isPhone() ? 112 : 164);
const theme = () => slideTheme(deck?.theme);
const curSlide = () => deck.slides[cur];
const W = () => Number(deck?.w) || 1280;
const H = () => Number(deck?.h) || 720;
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

function elementFromTemplate(tpl, text) {
  const e = clone(tpl);
  delete e.bullets;
  delete e.paras_text;
  e.id = uid("e");
  e.rot = e.rot || 0;
  if (e.type === "text") {
    let lines;
    if (text === undefined || text === null) lines = tpl.paras_text || [];
    else lines = Array.isArray(text) ? text : (text ? [text] : []);
    e.paras = lines.map((t) => ({ runs: t ? [{ t: String(t) }] : [], ...(tpl.bullets ? { bullet: true } : {}) }));
    if (!e.paras.length && tpl.bullets) e.paras = [{ runs: [], bullet: true }];
    e.style = e.style || {};
  }
  return e;
}

function slideFromLayout(layout, content = {}) {
  const spec = META.layouts?.[layout] || META.layouts?.["title-content"] || { elements: [] };
  return { id: uid("s"), layout: META.layouts?.[layout] ? layout : "title-content", bg: {}, transition: "fade", notes: "",
    elements: spec.elements.map((tpl) => elementFromTemplate(tpl, content[tpl.role])) };
}

function cleanBg(bg) {
  const out = {};
  for (const [k, v] of Object.entries(bg || {})) if (v !== null && v !== undefined && v !== "" && !(k === "dim" && !Number(v))) out[k] = v;
  return out;
}

function slideTitle(s, i) {
  const t = (s.elements || []).find((e) => e.role === "title" && e.paras?.length);
  const text = t ? t.paras.map((p) => (p.runs || []).map((r) => r.t).join("")).join(" ").trim() : "";
  return text || `Slide ${i + 1}`;
}

/* ================================================================== history plumbing */
/** Element changes recorded by the canvas, scoped to the slide they happened on. */
function commitElements(label, before, after, merge) {
  const sid = curSlide().id;
  hist.push({ label, merge: merge ? `${merge}@${sid}` : null, undo: () => applyElements(sid, before), redo: () => applyElements(sid, after) });
}

function applyElements(sid, state) {
  const idx = deck.slides.findIndex((s) => s.id === sid);
  if (idx < 0) return;
  deck.slides[idx].elements = JSON.parse(state);
  if (idx !== cur) { cur = idx; loadCurrent(); renderRail(); } else canvas.load(deck.slides[idx].elements);
  refreshThumb(idx);
  saver.markDirty();
  renderPanel();
}

function syncCanvas({ stop = false } = {}) {
  if (!canvas || !deck || view !== "edit") return;
  if (stop && canvas.editing) canvas.stopEditing();
  deck.slides[cur].elements = canvas.getElements();
}

/** Deck-level change (slides, theme, backgrounds, layouts...) as one undoable step. */
function deckChange(label, mutate, { merge = null } = {}) {
  syncCanvas({ stop: true });
  const before = JSON.stringify(deck);
  const beforeCur = cur;
  mutate();
  const after = JSON.stringify(deck);
  const afterCur = cur;
  if (before === after && beforeCur === afterCur) return false;
  hist.push({ label, merge, undo: () => applyDeck(before, beforeCur), redo: () => applyDeck(after, afterCur) });
  fullRender();
  saver.markDirty();
  return true;
}

function applyDeck(state, idx) {
  deck = JSON.parse(state);
  cur = Math.max(0, Math.min(deck.slides.length - 1, idx));
  fullRender();
  saver.markDirty();
}

function undo() { if (canvas.editing) canvas.stopEditing(); if (hist.undo()) hint(`Undo: ${hist.nextRedo || "change"}`, 1200); }
function redo() { if (canvas.editing) canvas.stopEditing(); if (hist.redo()) hint(`Redo: ${hist.nextUndo || "change"}`, 1200); }

function updateUndo() {
  if (!ui.undo) return;
  ui.undo.disabled = !hist.canUndo;
  ui.redo.disabled = !hist.canRedo;
  ui.undo.title = hist.canUndo ? `Undo ${hist.nextUndo} (Ctrl+Z)` : "Nothing to undo";
  ui.redo.title = hist.canRedo ? `Redo ${hist.nextRedo} (Ctrl+Y)` : "Nothing to redo";
}

/* ================================================================== layout of the page */
function build() {
  page.replaceChildren();
  // ---- top bar
  ui.title = el("input", { class: "o-title-input", maxlength: "200", "aria-label": "Presentation title", spellcheck: "false" });
  ui.status = el("span", { class: "o-status-pill", dataset: { state: "saved" }, text: "Saved" });
  ui.present = tbtn("play", "Present from the start", () => present(false), { label: "Present", shortcut: "F5", cls: "sl-present-btn" });
  const presentHere = tbtn("present", "Present from this slide", () => present(true), { shortcut: "P / Shift+F5" });
  const exportBtn = tbtn("download", "Export / download", (_e, b) => exportMenu(b), { label: "Export" });
  const versions = tbtn("history", "Version history", () => versionsDialog(saver, { onRestore: restoreVersion }), { label: "Versions" });
  ui.ai = tbtn("sparkles", "Edit with AI", () => aiEdit(), { label: "Edit with AI", cls: "ot-ai", ai: true });
  const help = tbtn("keyboard", "Keyboard shortcuts", () => showShortcuts(), { shortcut: "?" });
  const top = el("div", { class: "office-top" },
    el("span", { class: "o-kind-badge o-kind-slides" }, icon("slides", "size-4")), ui.title, ui.status,
    el("span", { class: "ot-spacer" }), ui.present, presentHere, exportBtn, versions, ui.ai, help);

  // ---- ribbon
  ui.undo = tbtn("undo", "Undo", () => undo(), { shortcut: "Ctrl+Z" });
  ui.redo = tbtn("redo", "Redo", () => redo(), { shortcut: "Ctrl+Y" });
  const newSlide = tbtn("plus", "New slide", (_e, b) => layoutPopover(b, "insert"), { label: "Slide", shortcut: "Ctrl+M" });
  const dupSlide = tbtn("duplicate", "Duplicate slide", () => duplicateSlide(cur));
  const delSlide = tbtn("trash", "Delete slide", () => deleteSlide(cur));
  const textBox = tbtn("text", "Text box", () => insertText(), { label: "Text" });
  const shapes = tbtn("shapes", "Shapes", (_e, b) => shapesPopover(b), { label: "Shapes" });
  const table = tbtn("table", "Table", (_e, b) => tablePicker(b), { label: "Table" });
  const image = tbtn("image", "Picture: workspace, upload or generate with FLUX", (_e, b) => imageMenu(b), { label: "Image" });
  const chart = tbtn("chart", "Chart", () => insertChart(), { label: "Chart" });
  const themeBtn = tbtn("theme", "Theme (D)", (_e, b) => themePopover(b), { label: "Theme" });
  ui.themeBtn = themeBtn;
  const layoutBtn = tbtn("layout", "Layout of this slide", (_e, b) => layoutPopover(b, "change"), { label: "Layout" });
  const bgBtn = tbtn("background", "Slide background", (_e, b) => backgroundPopover(b), { label: "Background" });
  ui.flux = tbtn("wand", "Generate a background with FLUX", () => fluxBackground(), { label: "FLUX", ai: true });
  ui.transition = tselect((META.transitions || ["none", "fade"]).map((t) => ({ value: t, label: `Transition: ${t}` })), (v) => setTransition(v), { title: "Slide transition" });
  const arrange = tbtn("front", "Arrange & align", (_e, b) => arrangeMenu(b), { label: "Arrange" });
  ui.font = tselect(Object.keys(FONT_LABELS).map((k) => ({ value: k, label: FONT_LABELS[k] })), (v) => textCmd("font", v), { title: "Font" });
  ui.size = tselect(FONT_SIZES.map((n) => ({ value: String(n), label: String(n) })), (v) => textCmd("size", Number(v)), { title: "Font size", cls: "sl-size" });
  ui.bold = tbtn("bold", "Bold", () => textCmd("bold"), { toggle: true, shortcut: "Ctrl+B" });
  ui.italic = tbtn("italic", "Italic", () => textCmd("italic"), { toggle: true, shortcut: "Ctrl+I" });
  ui.underline = tbtn("underline", "Underline", () => textCmd("underline"), { toggle: true, shortcut: "Ctrl+U" });
  ui.color = tbtn("textColor", "Text colour", (_e, b) => colorPicker(b, { theme: theme(), title: "Text colour", onPick: (c) => textCmd("color", c) }));
  ui.colorBar = el("i", { class: "ot-color-bar" });
  ui.color.append(ui.colorBar);
  const alignL = tbtn("alignLeft", "Align left", () => textCmd("align", "left"));
  const alignC = tbtn("alignCenter", "Align centre", () => textCmd("align", "center"));
  const alignR = tbtn("alignRight", "Align right", () => textCmd("align", "right"));
  const bullets = tbtn("listBullet", "Bullets", () => textCmd("bullets"));
  const numbers = tbtn("listNumber", "Numbered list", () => textCmd("numbers"));
  ui.zoom = tselect(ZOOMS.map(([v, l]) => ({ value: v, label: l })), (v) => { zoom = v === "fit" ? "fit" : v === "custom" ? canvas.scale : Number(v); fitStage(); }, { title: "Zoom" });
  ui.sorterBtn = tbtn("grid", "Slide sorter view", () => setView(view === "sorter" ? "edit" : "sorter"), { toggle: true, label: "Sorter" });
  const ribbon = el("div", { class: "ot-bar", role: "toolbar", "aria-label": "Presentation tools" },
    tgroup(ui.undo, ui.redo), tsep(),
    tgroup(newSlide, dupSlide, delSlide), tsep(),
    tgroup(textBox, shapes, table, image, chart), tsep(),
    tgroup(themeBtn, layoutBtn, bgBtn, fluxGate(ui.flux)), ui.transition, tsep(),
    tgroup(arrange), tsep(),
    tgroup(ui.font, ui.size), tgroup(ui.bold, ui.italic, ui.underline, ui.color), tgroup(alignL, alignC, alignR, bullets, numbers), tsep(),
    tgroup(ui.zoom, ui.sorterBtn));

  // ---- body: rail | stage + notes | properties
  ui.thumbs = el("div", { class: "sl-thumbs", role: "listbox", "aria-label": "Slides", tabindex: "0" });
  ui.railCount = el("span", { class: "sl-rail-count" });
  const addBtn = el("button", { title: "Add a slide after this one", type: "button", class: "sl-add" }, icon("plus", "size-4"), "New slide");
  addBtn.addEventListener("click", () => addSlide("title-content"));
  ui.railToggle = el("button", { type: "button", class: "sl-rail-head", "aria-expanded": "true", "aria-controls": "sl-thumbs", title: "Show or hide the slide list" },
    el("span", { text: "Slides" }), ui.railCount, el("span", { class: "sl-rail-chev", "aria-hidden": "true" }, icon("backward", "size-3.5")));
  ui.thumbs.id = "sl-thumbs";
  ui.railToggle.addEventListener("click", () => { if (isPhone()) setRailCollapsed(!ui.rail.classList.contains("is-collapsed")); });
  const rail = el("aside", { class: "sl-rail" }, ui.railToggle, ui.thumbs, addBtn);
  ui.rail = rail;
  ui.stageWrap = el("div", { class: "sl-stage-wrap" });
  ui.notes = el("textarea", { title: "Your notes for this slide. Only you see them while presenting", class: "sl-notes-input", placeholder: "Speaker notes for this slide - shown in presenter view (press S while presenting)", "aria-label": "Speaker notes", maxlength: "20000" });
  const notes = el("div", { class: "sl-notes" }, el("div", { class: "sl-notes-head" }, icon("notes", "size-4"), el("span", { text: "Speaker notes" })), ui.notes);
  ui.sorter = el("div", { class: "sl-sorter hidden", role: "listbox", "aria-label": "Slide sorter", tabindex: "0" });
  ui.center = el("div", { class: "sl-center" }, ui.stageWrap, notes, ui.sorter);
  ui.panel = el("aside", { class: "o-panel sl-panel", "aria-label": "Properties" });
  const body = el("div", { class: "office-body" }, rail, ui.center, ui.panel);

  // ---- status bar
  ui.stSlide = el("span");
  ui.stSel = el("span");
  ui.stZoom = el("span");
  const status = el("div", { class: "office-status" }, ui.stSlide, ui.stSel, ui.stZoom, el("span", { class: "o-sp" }),
    el("span", { class: "o-disclaimer", text: "AI-generated content may be inaccurate. FLUX renders locally." }));
  page.append(top, ribbon, body, status);

  // ---- canvas
  canvas = new CanvasEditor({
    host: ui.stageWrap, width: W(), height: H(), getTheme: theme, commit: commitElements,
    onChange: onCanvasChange, onSelect: onCanvasSelect, onContext: canvasMenu, onPasteFiles: (files) => insertFiles(files),
    onTableKey: tableKey,
  });
  wireEvents();
}

/* ================================================================== rendering */
function fullRender() {
  if (!deck) return;
  if (canvas.W !== W() || canvas.H !== H()) canvas.resize(W(), H());
  if (ui.title !== document.activeElement) ui.title.value = deck.title || "";
  renderRail();
  loadCurrent();
  if (view === "sorter") renderSorter();
  updateUndo();
}

function loadCurrent() {
  const s = curSlide();
  canvas.load(s.elements || []);
  applyBackground(canvas.bgLayer, s.bg, theme());
  if (ui.notes !== document.activeElement) ui.notes.value = s.notes || "";
  ui.transition.value = s.transition || "none";
  for (const t of ui.thumbs.children) t.classList.toggle("is-current", Number(t.dataset.index) === cur);
  ui.thumbs.children[cur]?.scrollIntoView({ block: "nearest" });
  renderPanel();
  updateStatus();
  fitStage();
}

function thumbNode(s, i, width) {
  const btn = el("button", { type: "button", class: `sl-thumb${i === cur ? " is-current" : ""}${s.hidden ? " is-hidden" : ""}`, role: "option",
    "aria-label": `Slide ${i + 1}: ${slideTitle(s, i)}`, dataset: { index: String(i), id: s.id } },
  el("span", { class: "sl-thumb-no", text: String(i + 1) }),
  renderSlide(s, deck, { width, charts: false }));
  if (s.hidden) btn.append(el("span", { class: "sl-thumb-hidden", title: "Hidden in the slideshow" }, icon("eye", "size-3.5")));
  if (s.notes) btn.append(el("span", { class: "sl-thumb-notes", title: "Has speaker notes" }, icon("notes", "size-3.5")));
  return btn;
}

function renderRail() {
  const w = thumbWidth();
  ui.thumbs.replaceChildren(...deck.slides.map((s, i) => thumbNode(s, i, w)));
  ui.railCount.textContent = String(deck.slides.length);
  ui.thumbs.children[cur]?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

function refreshThumb(i) {
  const s = deck.slides[i];
  const old = ui.thumbs.children[i];
  if (!s || !old) return;
  const fresh = thumbNode(s, i, thumbWidth());
  old.replaceWith(fresh);
  if (view === "sorter") renderSorter();
}

/** Phones: the slide strip under the slide can be folded away (remembered per browser). */
function setRailCollapsed(on) {
  ui.rail.classList.toggle("is-collapsed", on);
  ui.railToggle.setAttribute("aria-expanded", String(!on));
  try { localStorage.setItem(RAIL_KEY, on ? "0" : "1"); } catch { /* storage disabled */ }
  requestAnimationFrame(() => fitStage());
}

function onLayoutChange() {
  if (!deck) return;
  if (!isPhone()) { ui.rail.classList.remove("is-collapsed"); ui.stageWrap.style.removeProperty("height"); }
  else {
    let stored = null;
    try { stored = localStorage.getItem(RAIL_KEY); } catch { stored = null; }
    ui.rail.classList.toggle("is-collapsed", stored === "0");
  }
  ui.railToggle.setAttribute("aria-expanded", String(!ui.rail.classList.contains("is-collapsed")));
  renderRail();
  fitStage();
}

function scheduleThumb() {
  clearTimeout(thumbTimer);
  thumbTimer = setTimeout(() => refreshThumb(cur), 260);
}

function renderSorter() {
  ui.sorter.replaceChildren(...deck.slides.map((s, i) => {
    const node = thumbNode(s, i, 232);
    node.classList.add("is-large");
    node.append(el("span", { class: "sl-thumb-caption", text: slideTitle(s, i) }));
    return node;
  }));
}

function setView(v) {
  if (v === view) return;
  if (view === "edit") syncCanvas({ stop: true });
  view = v;
  setPressed(ui.sorterBtn, v === "sorter");
  ui.sorter.classList.toggle("hidden", v !== "sorter");
  ui.stageWrap.classList.toggle("hidden", v === "sorter");
  ui.center.querySelector(".sl-notes").classList.toggle("hidden", v === "sorter");
  ui.panel.classList.toggle("hidden", v === "sorter");
  if (v === "sorter") { renderSorter(); ui.sorter.focus(); } else { loadCurrent(); canvas.focus(); }
}

function fitStage() {
  if (!canvas || view !== "edit") return;
  const r = ui.stageWrap.getBoundingClientRect();
  let s = zoom;
  if (isPhone()) {
    // phones: the slide takes the full width and the stage grows to its height (the column scrolls if needed)
    const pad = 8;
    if (zoom === "fit") s = Math.max(0.1, (r.width - 2 * pad) / W());
    ui.stageWrap.style.height = `${Math.ceil(H() * Math.min(s, (r.width - 2 * pad) / W()) + 2 * pad)}px`;
  } else {
    ui.stageWrap.style.removeProperty("height");
    if (zoom === "fit") s = Math.max(0.1, Math.min((r.width - 56) / W(), (r.height - 56) / H()));
  }
  canvas.setScale(s);
  ui.stageWrap.classList.toggle("is-scrolling", zoom !== "fit");
  ui.stZoom.textContent = `Zoom ${Math.round(s * 100)}%`;
}

function updateStatus() {
  if (!deck) return;
  const s = curSlide();
  ui.stSlide.textContent = `Slide ${cur + 1} / ${deck.slides.length}${s.hidden ? " (hidden)" : ""}`;
  const n = canvas.selected().length;
  ui.stSel.textContent = n ? `${plural(n, "element")} selected` : plural((s.elements || []).length, "element");
}

/* ================================================================== canvas callbacks */
function onCanvasChange(label, info = {}) {
  if (label === "edit-start" || label === "edit-stop") { syncToolbar(); renderPanel(); return; }
  deck.slides[cur].elements = canvas.getElements();
  saver.markDirty();
  scheduleThumb();
  if (!info.typing) refreshPanelValues();
  updateStatus();
}

function onCanvasSelect(ids) {
  const key = ids.join(",");
  if (key !== lastSelection) { lastSelection = key; renderPanel(); }
  syncToolbar();
  updateStatus();
}

function canvasMenu(e, ids) {
  const items = canvas.defaultMenuItems();
  const one = ids.length === 1 ? canvas.byId(ids[0]) : null;
  const extra = [];
  if (one?.role === "image" && one.type === "shape") extra.push({ label: "Insert picture here", icon: "image", action: () => fillPlaceholder(one.id) });
  if (one?.type === "image") extra.push({ label: "Replace image…", icon: "image", action: () => replaceImage(one.id) });
  if (one?.type === "chart") extra.push({ label: "Edit chart data…", icon: "chart", action: () => editChart(one.id) });
  if (one && isTable(one)) extra.push(...tableMenuItems(one.id, canvas.cellAt(e)));
  if (!ids.length) {
    extra.push({ label: "Slide background…", icon: "background", action: () => backgroundPopover(ui.stageWrap) });
    extra.push({ label: "Change layout…", icon: "layout", action: () => layoutPopover(ui.stageWrap, "change") });
    extra.push({ label: "Insert table (3 × 3)", icon: "table", action: () => insertTable(3, 3) });
    extra.push({ label: "Generate picture (FLUX)…", icon: "sparkles", disabled: !fluxAvailable(), action: () => insertFluxImage() });
  }
  contextMenu(e.clientX, e.clientY, extra.length ? [...extra, { sep: true }, ...items] : items);
}

/* ================================================================== slides */
function goto(i, { focusRail = false } = {}) {
  if (!deck || i < 0 || i >= deck.slides.length) return;
  if (i === cur && view === "edit") return;
  syncCanvas({ stop: true });
  cur = i;
  loadCurrent();
  if (view === "sorter") for (const t of ui.sorter.children) t.classList.toggle("is-current", Number(t.dataset.index) === cur);
  if (focusRail) ui.thumbs.focus();
}

function addSlide(layout, { at = cur + 1 } = {}) {
  if (deck.slides.length >= (META.limits?.slides || 300)) { toast("This presentation has the maximum number of slides.", { level: "warn" }); return; }
  deckChange("New slide", () => {
    const s = slideFromLayout(layout);
    deck.slides.splice(at, 0, s);
    cur = at;
  });
  hint(`New ${META.layouts?.[layout]?.label || layout} slide`, 1400);
}

function duplicateSlide(i) {
  deckChange("Duplicate slide", () => {
    const copy = clone(deck.slides[i]);
    copy.id = uid("s");
    copy.elements = (copy.elements || []).map((e) => ({ ...e, id: uid("e") }));
    deck.slides.splice(i + 1, 0, copy);
    cur = i + 1;
  });
}

function deleteSlide(i) {
  if (deck.slides.length <= 1) { toast("A presentation needs at least one slide.", { level: "warn" }); return; }
  deckChange("Delete slide", () => {
    deck.slides.splice(i, 1);
    cur = Math.min(i, deck.slides.length - 1);
  });
  toast(`Slide ${i + 1} deleted.`, { level: "info", action: { label: "Undo", run: () => undo() } });
}

function moveSlide(from, to) {
  if (to === from || to === from + 1) return;
  deckChange("Reorder slides", () => {
    const id = deck.slides[cur].id;
    const [s] = deck.slides.splice(from, 1);
    deck.slides.splice(to > from ? to - 1 : to, 0, s);
    cur = deck.slides.findIndex((x) => x.id === id);
  });
}

function toggleHidden(i) {
  deckChange(deck.slides[i].hidden ? "Show slide" : "Hide slide", () => {
    if (deck.slides[i].hidden) delete deck.slides[i].hidden; else deck.slides[i].hidden = true;
  });
}

function slideMenu(e, i) {
  e.preventDefault();
  const s = deck.slides[i];
  contextMenu(e.clientX, e.clientY, [
    { label: "New slide after", icon: "plus", shortcut: "Ctrl+M", action: () => addSlide("title-content", { at: i + 1 }) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicateSlide(i) },
    { label: s.hidden ? "Show in slideshow" : "Hide in slideshow", icon: "eye", action: () => toggleHidden(i) },
    { sep: true },
    { label: "Move up", icon: "forward", disabled: i === 0, action: () => moveSlide(i, i - 1) },
    { label: "Move down", icon: "backward", disabled: i === deck.slides.length - 1, action: () => moveSlide(i, i + 2) },
    { sep: true },
    { label: "Present from here", icon: "play", action: () => { goto(i); present(true); } },
    { label: "Delete slide", icon: "trash", danger: true, disabled: deck.slides.length <= 1, action: () => deleteSlide(i) },
  ]);
}

/** Pointer-driven drag & drop reordering for the rail (vertical; a horizontal strip on phones) and the sorter grid. */
function makeSortable(container, { grid = false, flow = null } = {}) {
  container.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const item = e.target.closest(".sl-thumb");
    if (!item || !container.contains(item)) return;
    const across = grid || !!flow?.();  // items laid out in rows (sorter grid, phone strip)
    const from = Number(item.dataset.index);
    const start = { x: e.clientX, y: e.clientY };
    let dragging = false;
    let ghost = null;
    let marker = null;
    let to = from;
    const items = () => [...container.querySelectorAll(".sl-thumb")];
    const move = (ev) => {
      if (!dragging) {
        if (Math.hypot(ev.clientX - start.x, ev.clientY - start.y) < 6) return;
        dragging = true;
        item.classList.add("is-dragging");
        container.classList.add("is-sorting");
        ghost = item.cloneNode(true);
        ghost.classList.add("sl-ghost");
        const r = item.getBoundingClientRect();
        ghost.style.width = `${r.width}px`;
        document.body.append(ghost);
        marker = el("div", { class: `sl-drop${across ? " is-grid" : ""}` });
        container.append(marker);
      }
      ghost.style.left = `${ev.clientX - 30}px`;
      ghost.style.top = `${ev.clientY - 20}px`;
      const list = items();
      to = list.length;
      for (let k = 0; k < list.length; k += 1) {
        const r = list[k].getBoundingClientRect();
        if (across) {
          if (ev.clientY < r.bottom && ev.clientX < r.left + r.width / 2 && ev.clientY > r.top - 12) { to = k; break; }
          if (ev.clientY < r.top) { to = k; break; }
        } else if (ev.clientY < r.top + r.height / 2) { to = k; break; }
      }
      const cRect = container.getBoundingClientRect();
      const ref = list[Math.min(to, list.length - 1)].getBoundingClientRect();
      if (across) {
        const x = to < list.length ? ref.left - 7 : ref.right + 5;
        marker.style.left = `${x - cRect.left + container.scrollLeft}px`;
        marker.style.top = `${ref.top - cRect.top + container.scrollTop}px`;
        marker.style.height = `${ref.height}px`;
      } else {
        const y = to < list.length ? ref.top - 5 : ref.bottom + 3;
        marker.style.top = `${y - cRect.top + container.scrollTop}px`;
      }
      const edge = 40;
      if (ev.clientY < cRect.top + edge) container.scrollTop -= 12;
      else if (ev.clientY > cRect.bottom - edge) container.scrollTop += 12;
      if (ev.clientX < cRect.left + edge) container.scrollLeft -= 12;
      else if (ev.clientX > cRect.right - edge) container.scrollLeft += 12;
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
      ghost?.remove();
      marker?.remove();
      item.classList.remove("is-dragging");
      container.classList.remove("is-sorting");
      if (dragging) moveSlide(from, to);
      else goto(from);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
  });
  container.addEventListener("contextmenu", (e) => {
    const item = e.target.closest(".sl-thumb");
    if (item) slideMenu(e, Number(item.dataset.index));
  });
  container.addEventListener("dblclick", (e) => {
    const item = e.target.closest(".sl-thumb");
    if (item && grid) { setView("edit"); goto(Number(item.dataset.index)); }
  });
  container.addEventListener("keydown", (e) => {
    const k = keyCombo(e);
    if (k === "arrowdown" || k === "arrowright" || k === "pagedown") { e.preventDefault(); goto(cur + 1, { focusRail: !grid }); }
    else if (k === "arrowup" || k === "arrowleft" || k === "pageup") { e.preventDefault(); goto(cur - 1, { focusRail: !grid }); }
    else if (k === "home") { e.preventDefault(); goto(0); } else if (k === "end") { e.preventDefault(); goto(deck.slides.length - 1); }
    else if (k === "delete" || k === "backspace") { e.preventDefault(); deleteSlide(cur); } else if (k === "ctrl+d") { e.preventDefault(); duplicateSlide(cur); }
    else if (k === "enter" && grid) { e.preventDefault(); setView("edit"); } else if (k === "alt+arrowup") { e.preventDefault(); moveSlide(cur, cur - 1); }
    else if (k === "alt+arrowdown") { e.preventDefault(); moveSlide(cur, cur + 2); }
  });
}

/* ================================================================== insert */
function centered(w, h) { return { x: Math.round((W() - w) / 2), y: Math.round((H() - h) / 2), w: Math.round(w), h: Math.round(h) }; }

function insertText() {
  const box = centered(520, 110);
  canvas.add(makeElement("text", { ...box, paras: [{ runs: [{ t: "New text" }] }], style: { fs: 32, font: "body", align: "left", valign: "top" } }), { label: "Add text box" });
  const id = canvas.selected()[0];
  setTimeout(() => canvas.editText(id), 30);
}

function insertShape(shape) {
  const line = shape === "line" || shape === "arrow";
  const box = line ? centered(360, 24) : centered(shape === "star" ? 220 : 280, shape === "star" ? 210 : 180);
  canvas.add(makeElement("shape", { shape, ...box }), { label: `Add ${shape}` });
  canvas.focus();
}

function fitImageBox(iw, ih, maxW = W() * 0.62, maxH = H() * 0.72) {
  let w = iw || 640; let h = ih || 400;
  const s = Math.min(1, maxW / w, maxH / h);
  w *= s; h *= s;
  return centered(Math.max(40, w), Math.max(30, h));
}

async function insertImage() {
  const img = await pickImage({ title: "Insert an image" });
  if (!img) return;
  canvas.add(makeElement("image", { ...fitImageBox(img.width, img.height), src: img.url }), { label: "Add image" });
  canvas.focus();
}

/** Insert a picture painted by FLUX (the same path as documents: candidates, pick one). */
async function insertFluxImage() {
  syncCanvas({ stop: true });
  const t = slideTitle(curSlide(), cur);
  const res = await generateFlux({ aspect: "16:9", purpose: "image", prompt: /^Slide \d+$/.test(t) ? "" : t });
  if (!res) return;
  canvas.add(makeElement("image", { ...fitImageBox(res.width || 1024, res.height || 576), src: res.url }), { label: "Add FLUX picture" });
  canvas.focus();
}

function imageMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  contextMenu(r.left, r.bottom + 6, [
    { label: "From the workspace / upload…", icon: "image", action: () => insertImage() },
    { label: fluxAvailable() ? "Generate picture (FLUX)…" : `Generate picture (FLUX) - unavailable: ${fluxReason()}`, icon: "sparkles", disabled: !fluxAvailable(), action: () => insertFluxImage() },
  ]);
}

/* ------------------------------------------------------------------ tables */
function tablePicker(anchor) {
  const grid = el("div", { class: "cv-tpick", role: "grid", "aria-label": "Table size" });
  const label = el("div", { class: "cv-tpick-label", text: "Insert a table" });
  const cells = [];
  for (let r = 1; r <= 8; r += 1) {
    for (let c = 1; c <= 8; c += 1) {
      const i = el("i", { dataset: { r: String(r), c: String(c) }, title: `${c} × ${r}` });
      cells.push(i);
      grid.append(i);
    }
  }
  grid.addEventListener("pointerover", (e) => {
    const t = e.target.closest("i");
    if (!t) return;
    const R = Number(t.dataset.r); const C = Number(t.dataset.c);
    for (const x of cells) x.classList.toggle("is-on", Number(x.dataset.r) <= R && Number(x.dataset.c) <= C);
    label.textContent = `${C} columns × ${R} rows`;
  });
  grid.addEventListener("click", (e) => {
    const t = e.target.closest("i");
    if (!t) return;
    closePopover();
    insertTable(Number(t.dataset.r), Number(t.dataset.c));
  });
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: "Table" }), grid, label));
}

function insertTable(rows, cols) {
  const w = Math.min(W() * 0.86, 170 * cols + 40);
  const h = Math.min(H() * 0.72, 58 * rows);
  canvas.add(makeElement("table", { ...centered(w, h), rows: emptyRows(rows, cols), header: rows > 1, banded: rows > 2, style: { fs: rows > 6 ? 18 : 22, font: "body" } }), { label: "Add table" });
  const id = canvas.selected()[0];
  setTimeout(() => canvas.editTable(id), 30);
}

/** Add / remove a row or column of a table element; the box grows or shrinks so the other rows keep their size.
    Returns whether the table changed. */
function tableOp(id, op, at = null) {
  const e = canvas.byId(id);
  if (!e || !isTable(e)) return false;
  if (canvas.editing === id) canvas.stopEditing();
  const rows = clone(e.rows || [[{ runs: [] }]]);
  const nr = rows.length; const nc = Math.max(1, ...rows.map((r) => r.length));
  const [ar, ac] = at || [nr - 1, nc - 1];
  const patch = {};
  if (op === "rowAbove" || op === "rowBelow") {
    if (nr >= TABLE_MAX.rows) { hint(`A table has at most ${TABLE_MAX.rows} rows`); return false; }
    rows.splice(op === "rowAbove" ? ar : ar + 1, 0, Array.from({ length: nc }, () => ({ runs: [] })));
    Object.assign(patch, { h: Math.round((e.h + e.h / nr) * 10) / 10 });
  } else if (op === "colLeft" || op === "colRight") {
    if (nc >= TABLE_MAX.cols) { hint(`A table has at most ${TABLE_MAX.cols} columns`); return false; }
    const pos = op === "colLeft" ? ac : ac + 1;
    for (const r of rows) { while (r.length < nc) r.push({ runs: [] }); r.splice(pos, 0, { runs: [] }); }
    if (Array.isArray(e.widths) && e.widths.length === nc) { const ws = [...e.widths]; ws.splice(pos, 0, 1 / nc); const sum = ws.reduce((a, b) => a + b, 0); patch.widths = ws.map((x) => Math.round((x / sum) * 10000) / 10000); }
    Object.assign(patch, { w: Math.round(Math.min(20000, e.w + e.w / nc) * 10) / 10 });
  } else if (op === "deleteRow") {
    if (nr <= 1) { hint("A table keeps at least one row - delete the table instead"); return false; }
    rows.splice(ar, 1);
    Object.assign(patch, { h: Math.round((e.h - e.h / nr) * 10) / 10 });
    if (ar === 0 && e.header) patch.header = rows.length > 1;
  } else if (op === "deleteCol") {
    if (nc <= 1) { hint("A table keeps at least one column - delete the table instead"); return false; }
    for (const r of rows) r.splice(ac, 1);
    if (Array.isArray(e.widths) && e.widths.length === nc) { const ws = [...e.widths]; ws.splice(ac, 1); const sum = ws.reduce((a, b) => a + b, 0) || 1; patch.widths = ws.map((x) => Math.round((x / sum) * 10000) / 10000); }
    Object.assign(patch, { w: Math.round((e.w - e.w / nc) * 10) / 10 });
  } else return false;
  patch.rows = rows;
  const labels = { rowAbove: "Insert row", rowBelow: "Insert row", colLeft: "Insert column", colRight: "Insert column", deleteRow: "Delete row", deleteCol: "Delete column" };
  return canvas.update(id, patch, labels[op]);
}

/** NEURONYX table keys on the selected table (Alt+Shift+arrows add a row / column, Alt+Shift+Delete / Backspace
    remove one): at the edited cell - the caret then moves into the new cell, as in documents - or, when the table
    is only selected, at its edge (top / left for Up / Left, bottom / right otherwise). */
function tableKey(id, op, at) {
  const t = canvas.byId(id);
  if (!t) return;
  const nr = t.rows?.length || 1;
  const nc = Math.max(1, ...(t.rows || [[]]).map((r) => r.length));
  const where = at || (op === "rowAbove" || op === "colLeft" ? [0, 0] : [nr - 1, nc - 1]);
  const changed = tableOp(id, op, where);
  if (!at) return;
  const [r, c] = at;
  const next = !changed ? at : { rowBelow: [r + 1, c], colRight: [r, c + 1], deleteRow: [Math.min(r, nr - 2), c], deleteCol: [r, Math.min(c, nc - 2)] }[op] || at;
  canvas.editTable(id, next);
}

function tableMenuItems(id, at) {
  return [
    { title: at ? `Table · row ${at[0] + 1}, column ${at[1] + 1}` : "Table" },
    { label: "Edit cells", icon: "text", shortcut: "Enter", action: () => canvas.editTable(id, at) },
    { label: "Insert row above", icon: "rowAbove", shortcut: "Alt+Shift+↑", action: () => tableOp(id, "rowAbove", at) },
    { label: "Insert row below", icon: "rowBelow", shortcut: "Alt+Shift+↓", action: () => tableOp(id, "rowBelow", at) },
    { label: "Insert column left", icon: "colLeft", shortcut: "Alt+Shift+←", action: () => tableOp(id, "colLeft", at) },
    { label: "Insert column right", icon: "colRight", shortcut: "Alt+Shift+→", action: () => tableOp(id, "colRight", at) },
    { label: "Delete row", icon: "rowDelete", shortcut: "Alt+Shift+Del", action: () => tableOp(id, "deleteRow", at) },
    { label: "Delete column", icon: "colDelete", shortcut: "Alt+Shift+⌫", action: () => tableOp(id, "deleteCol", at) },
  ];
}

async function insertFiles(files) {
  const f = [...files].find((x) => x.type.startsWith("image/"));
  if (!f) return;
  hint(`Uploading ${f.name || "image"}…`);
  try {
    const img = await uploadImage(f);
    canvas.add(makeElement("image", { ...fitImageBox(img.width, img.height), src: img.url }), { label: "Paste image" });
  } catch (e) { toast(e.message, { level: "error", title: "Image not added" }); }
}

function coverCrop(w, h, iw, ih) {
  if (!iw || !ih) return { l: 0, t: 0, r: 0, b: 0 };
  const a = w / h; const ia = iw / ih;
  if (ia > a) { const fw = a / ia; const side = Math.round(((1 - fw) / 2) * 10000) / 10000; return { l: side, r: side, t: 0, b: 0 }; }
  const fh = ia / a; const side = Math.round(((1 - fh) / 2) * 10000) / 10000;
  return { l: 0, r: 0, t: side, b: side };
}

async function fillPlaceholder(id) {
  const ph = canvas.byId(id);
  if (!ph) return;
  const img = await pickImage({ title: "Picture for this slide" });
  if (!img) return;
  canvas.update(id, { type: "image", src: img.url, crop: coverCrop(ph.w, ph.h, img.width, img.height), shape: undefined, fill: undefined, stroke: undefined, sw: undefined, op: undefined, paras: undefined, style: undefined, radius: undefined },
    "Insert picture");
}

async function replaceImage(id) {
  const old = canvas.byId(id);
  const img = await pickImage({ title: "Replace image" });
  if (!img || !old) return;
  canvas.update(id, { src: img.url, crop: coverCrop(old.w, old.h, img.width, img.height) }, "Replace image");
}

function insertChart() {
  canvas.add(makeElement("chart", centered(720, 420)), { label: "Add chart" });
  const id = canvas.selected()[0];
  setTimeout(() => editChart(id), 60);
}

/* ================================================================== chart data editor */
async function editChart(id) {
  const elx = canvas.byId(id);
  if (!elx) return;
  const ch = clone(elx.chart || {});
  let labels = [...(ch.labels || [])];
  let series = (ch.series || []).map((s) => ({ name: s.name || "", data: [...(s.data || [])] }));
  if (!series.length) series = [{ name: "Series 1", data: labels.map(() => null) }];
  const kind = tselect(Object.entries(KIND_LABELS).map(([v, l]) => ({ value: v, label: l })), () => {}, { value: ch.kind || "bar", title: "Chart type" });
  const palettes = [{ value: "theme", label: "Theme colours" }, ...Object.keys(META.palettes || {}).map((p) => ({ value: p, label: p[0].toUpperCase() + p.slice(1) }))];
  const palette = tselect(palettes, () => {}, { value: ch.palette || "theme", title: "Colours" });
  const title = el("input", { class: "input h-9", placeholder: "Chart title (optional)", maxlength: "300" });
  title.value = ch.title || "";
  const check = (label, on) => { const c = el("input", { type: "checkbox" }); c.checked = !!on; return [c, el("label", { class: "sl-check" }, c, label)]; };
  const [legend, legendL] = check("Legend", ch.legend !== false);
  const [stacked, stackedL] = check("Stacked", ch.stacked);
  const [trend, trendL] = check("Trend line", ch.trend);
  const table = el("table", { class: "sl-data" });
  const readTable = () => {
    const rows = [...table.querySelectorAll("tbody tr")];
    const heads = [...table.querySelectorAll("thead input")];
    labels = rows.map((r) => r.querySelector("input").value);
    series = heads.map((hInput, si) => ({ name: hInput.value, data: rows.map((r) => { const v = r.querySelectorAll("input")[si + 1].value.trim(); const n = Number(v.replace(/,/g, "")); return v === "" || !Number.isFinite(n) ? null : n; }) }));
  };
  const drawTable = () => {
    const head = el("tr", {}, el("th", { text: "Label" }), ...series.map((s, si) => {
      const inp = el("input", { title: "The name of this data row", class: "sl-data-in", value: s.name, "aria-label": `Series ${si + 1} name` });
      const rm = el("button", { type: "button", class: "sl-data-x", title: "Remove series", "aria-label": "Remove series" }, "×");
      rm.addEventListener("click", () => { readTable(); if (series.length > 1) { series.splice(si, 1); drawTable(); } });
      return el("th", {}, inp, rm);
    }));
    const body = el("tbody", {}, ...labels.map((lab, ri) => {
      const rm = el("button", { type: "button", class: "sl-data-x", title: "Remove row", "aria-label": "Remove row" }, "×");
      rm.addEventListener("click", () => { readTable(); if (labels.length > 1) { labels.splice(ri, 1); series.forEach((s) => s.data.splice(ri, 1)); drawTable(); } });
      return el("tr", {}, el("td", {}, el("input", { title: "The label on the axis", class: "sl-data-in", value: lab ?? "", "aria-label": `Label ${ri + 1}` })),
        ...series.map((s) => el("td", {}, el("input", { title: "The value", class: "sl-data-in is-num", value: s.data[ri] ?? "", inputmode: "decimal" }))), el("td", {}, rm));
    }));
    table.replaceChildren(el("thead", {}, head), body);
  };
  drawTable();
  const addRow = el("button", { title: "Add a line to the data", type: "button", class: "btn btn-xs" }, icon("plus", "size-3.5"), "Row");
  addRow.addEventListener("click", () => { readTable(); labels.push(`Item ${labels.length + 1}`); series.forEach((s) => s.data.push(null)); drawTable(); });
  const addSeries = el("button", { title: "Add another data row", type: "button", class: "btn btn-xs" }, icon("plus", "size-3.5"), "Series");
  addSeries.addEventListener("click", () => { readTable(); if (series.length < 12) { series.push({ name: `Series ${series.length + 1}`, data: labels.map(() => null) }); drawTable(); } });
  const body = el("div", { class: "space-y-3" },
    el("div", { class: "sl-chart-form" }, el("label", { class: "label" }, "Type", kind), el("label", { class: "label" }, "Colours", palette)),
    title, el("div", { class: "flex flex-wrap gap-3" }, legendL, stackedL, trendL),
    el("div", { class: "sl-data-wrap" }, table), el("div", { class: "flex gap-2" }, addRow, addSeries),
    el("p", { class: "o-disclaimer", text: "Pie, doughnut and polar charts use the first series. Scatter uses numeric labels as X values." }));
  const ok = await dialog({ title: "Chart data", body, wide: true, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Apply", value: true, kind: "primary" }] });
  if (ok !== true) return;
  readTable();
  const chart = { kind: kind.value, title: title.value.trim(), labels: labels.slice(0, 1000), series: series.slice(0, 16).map((s) => ({ name: s.name.slice(0, 200), data: s.data.slice(0, 1000) })),
    palette: palette.value, legend: legend.checked, stacked: stacked.checked, trend: trend.checked };
  canvas.update(id, { chart }, "Edit chart");
}

/* ================================================================== text formatting */
function allRuns(paras, pred) {
  const runs = (paras || []).flatMap((p) => p.runs || []).filter((r) => r.t);
  return runs.length > 0 && runs.every(pred);
}

function wholeFormat(e, cmd, value) {
  const style = { ...(e.style || {}) };
  const paras = clone(e.paras || []);
  const strip = (k) => paras.forEach((p) => (p.runs || []).forEach((r) => { delete r[k]; }));
  const setAll = (k, v) => paras.forEach((p) => (p.runs || []).forEach((r) => { if (v) r[k] = v; else delete r[k]; }));
  switch (cmd) {
    case "bold": { const on = !(style.bold || allRuns(paras, (r) => r.b)); style.bold = on; strip("b"); if (!on) delete style.bold; break; }
    case "italic": { const on = !(style.italic || allRuns(paras, (r) => r.i)); style.italic = on; strip("i"); if (!on) delete style.italic; break; }
    case "underline": setAll("u", !allRuns(paras, (r) => r.u)); break;
    case "strikeThrough": setAll("s", !allRuns(paras, (r) => r.s)); break;
    case "color": if (value) style.color = value; else delete style.color; strip("c"); break;
    case "size": style.fs = Number(value); strip("sz"); break;
    case "font": style.font = value; strip("f"); break;
    case "align": style.align = value; paras.forEach((p) => { delete p.align; }); break;
    case "valign": style.valign = value; break;
    case "bullets": { const on = !paras.every((p) => p.bullet === true); paras.forEach((p) => { if (on) p.bullet = true; else delete p.bullet; }); break; }
    case "numbers": { const on = !paras.every((p) => p.bullet === "num"); paras.forEach((p) => { if (on) p.bullet = "num"; else delete p.bullet; }); break; }
    default: break;
  }
  return { style, paras };
}

function textCmd(cmd, value = null) {
  if (canvas.editing) {
    const map = { bold: "bold", italic: "italic", underline: "underline", strikeThrough: "strikeThrough", color: "color", size: "size", font: "font" };
    if (map[cmd]) canvas.formatText(map[cmd], value);
    else {
      const root = canvas.editNode();
      const paras = selectedParas(root);
      if (cmd === "align") paras.forEach((p) => { p.dataset.align = value; p.style.textAlign = value; });
      if (cmd === "bullets" || cmd === "numbers") {
        const want = cmd === "bullets" ? "1" : "num";
        const on = !paras.every((p) => p.dataset.bullet === want);
        paras.forEach((p) => { if (on) p.dataset.bullet = want; else delete p.dataset.bullet; });
      }
      canvas.syncText();
    }
    syncToolbar();
    return;
  }
  const targets = canvas.selectedElements().filter((e) => (isTexty(e) || isTable(e)) && !e.lock);
  if (!targets.length) { hint("Select a text box, shape or table first (double-click to edit its text)"); return; }
  const labels = { bold: "Bold", italic: "Italic", underline: "Underline", color: "Text colour", size: "Font size", font: "Font", align: "Align text", bullets: "Bullets", numbers: "Numbering", valign: "Vertical align" };
  canvas.updateSelected((e) => (isTexty(e) ? wholeFormat(e, cmd, value) : isTable(e) ? tableFormat(e, cmd, value) : {}), labels[cmd] || "Format text");
  syncToolbar();
}

/** Whole-table formatting (style of every cell) from the toolbar when a table is selected but not edited. */
function tableFormat(e, cmd, value) {
  const style = { ...(e.style || {}) };
  if (cmd === "bold") style.bold = !style.bold || undefined;
  else if (cmd === "italic") style.italic = !style.italic || undefined;
  else if (cmd === "color") { if (value) style.color = value; else delete style.color; } else if (cmd === "size") style.fs = clamp(Number(value) || 20, 4, 400);
  else if (cmd === "font") style.font = value;
  else if (cmd === "align") return { style, rows: (e.rows || []).map((r) => r.map((c) => ({ ...c, align: value }))) };
  else return {};
  for (const k of Object.keys(style)) if (style[k] === undefined) delete style[k];
  return { style };
}

function syncToolbar() {
  if (!canvas) return;
  const one = canvas.selectedElements().find(isTexty);
  let fmt = null;
  if (canvas.editing) fmt = currentFormat();
  else if (one) fmt = { b: !!one.style?.bold || allRuns(one.paras, (r) => r.b), i: !!one.style?.italic || allRuns(one.paras, (r) => r.i), u: allRuns(one.paras, (r) => r.u), size: one.style?.fs || 24, color: resolveColor(one.style?.color, theme()) };
  setPressed(ui.bold, !!fmt?.b);
  setPressed(ui.italic, !!fmt?.i);
  setPressed(ui.underline, !!fmt?.u);
  if (fmt?.size) {
    const v = String(Math.round(fmt.size));
    if (![...ui.size.options].some((o) => o.value === v)) ui.size.append(el("option", { value: v, text: v }));
    ui.size.value = v;
  }
  ui.font.value = one?.style?.font || "body";
  ui.colorBar.style.background = fmt?.color || theme().text || "#888";
}

/* ================================================================== design: themes, layouts, backgrounds, transitions */
const SAMPLE = { title: "Big idea", subtitle: "Subtitle", body: ["First point", "Second point"], left: ["Left"], right: ["Right"], quote: "Quote", author: "- Name", stat: "87%", caption: "Caption" };

function themePopover(anchor) {
  const grid = el("div", { class: "sl-theme-grid" });
  for (const [name, th] of Object.entries(META.slide_themes || {})) {
    const preview = renderSlide(slideFromLayout("title", { title: th.label, subtitle: "Aa Bb Cc" }), { ...deck, theme: name }, { width: 168, charts: false });
    const card = el("button", { type: "button", class: `sl-theme-card${deck.theme === name ? " is-current" : ""}`, title: th.label }, preview, el("span", { text: th.label }));
    card.addEventListener("click", () => {
      closePopover();
      deckChange(`Theme: ${th.label}`, () => { deck.theme = name; });
    });
    grid.append(card);
  }
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: "Theme - colours, fonts and backgrounds of every slide" }), grid), { cls: "sl-pop-wide" });
}

function layoutPopover(anchor, mode) {
  const grid = el("div", { class: "sl-layout-grid" });
  for (const [name, spec] of layoutEntries()) {
    const preview = renderSlide(slideFromLayout(name, SAMPLE), deck, { width: 132, charts: false, placeholders: true });
    const card = el("button", { type: "button", class: `sl-layout-card${mode === "change" && curSlide().layout === name ? " is-current" : ""}` }, preview, el("span", { text: spec.label }));
    card.addEventListener("click", () => { closePopover(); if (mode === "insert") addSlide(name); else changeLayout(name); });
    grid.append(card);
  }
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: mode === "insert" ? "New slide - pick a layout" : "Change the layout of this slide (text is kept)" }), grid), { cls: "sl-pop-wide" });
}

function changeLayout(layout) {
  const spec = META.layouts?.[layout];
  if (!spec) return;
  deckChange(`Layout: ${spec.label}`, () => {
    const s = curSlide();
    const byRole = new Map();
    for (const e of s.elements || []) if (e.role && e.paras?.some((p) => (p.runs || []).some((r) => r.t)) && !byRole.has(e.role)) byRole.set(e.role, e);
    const keep = (s.elements || []).filter((e) => !e.role || !LAYOUT_ROLES.has(e.role) || (e.role === "image" && e.type === "image") || (e.role === "chart" && e.type === "chart" && !spec.elements.some((t) => t.role === "chart")));
    const hasPicture = keep.some((e) => e.role === "image" && e.type === "image");
    const used = new Set();
    const fresh = [];
    for (const tpl of spec.elements) {
      if (tpl.role === "image" && hasPicture) continue;
      const e = elementFromTemplate(tpl, null);
      if (e.type === "text") {
        const src = (ROLE_FALLBACK[tpl.role] || [tpl.role]).map((r) => byRole.get(r)).find((x) => x && !used.has(x.id));
        if (src) { used.add(src.id); e.paras = clone(src.paras); if (tpl.bullets) e.paras.forEach((p) => { p.bullet = p.bullet || true; }); }
      } else if (e.type === "chart") {
        const oldChart = (s.elements || []).find((x) => x.type === "chart");
        if (oldChart) e.chart = clone(oldChart.chart);
      }
      fresh.push(e);
    }
    s.elements = [...fresh, ...keep];
    s.layout = layout;
  });
}

function setBg(patch, label = "Background") {
  deckChange(label, () => { curSlide().bg = cleanBg({ ...(curSlide().bg || {}), ...patch }); });
}

function backgroundPopover(anchor) {
  const s = curSlide();
  const th = theme();
  const colorBtn = el("button", { title: "One colour behind the slide", type: "button", class: "btn btn-sm" }, icon("palette", "size-4"), "Solid colour");
  colorBtn.addEventListener("click", () => colorPicker(colorBtn, { theme: th, title: "Background colour", value: s.bg?.color || null, onPick: (c) => setBg({ color: c, gradient: null }) }));
  const grads = el("div", { class: "sl-grads" });
  const presets = [[th.accent?.[0], th.accent?.[1], 135], ...GRADIENTS].filter((g) => g[0] && g[1]);
  for (const g of presets) {
    const b = el("button", { type: "button", class: "sl-grad", title: "Gradient" });
    b.style.background = gradientCss(g, th);
    b.addEventListener("click", () => setBg({ gradient: g, color: null }));
    grads.append(b);
  }
  const fromWs = el("button", { title: "A picture behind the slide", type: "button", class: "btn btn-sm" }, icon("image", "size-4"), "Image…");
  fromWs.addEventListener("click", async () => { closePopover(); const img = await pickImage({ title: "Background image" }); if (img) setBg({ image: img.url, dim: s.bg?.dim ?? 0.25 }, "Background image"); });
  const fluxBtn = el("button", { title: "Let FLUX make the background", type: "button", class: "btn btn-sm" }, icon("wand", "size-4"), "Generate with FLUX");
  fluxBtn.addEventListener("click", () => { closePopover(); fluxBackground(); });
  const dim = el("input", { title: "Darken the picture, so the text stays readable", type: "range", min: "0", max: "0.85", step: "0.05", class: "sl-range", "aria-label": "Darken image" });
  dim.value = String(s.bg?.dim || 0);
  dim.disabled = !s.bg?.image;
  dim.addEventListener("change", () => setBg({ dim: Number(dim.value) }, "Background dim"));
  const noImg = el("button", { title: "Take the picture away", type: "button", class: "btn-ghost btn-xs" }, "Remove image");
  noImg.disabled = !s.bg?.image;
  noImg.addEventListener("click", () => setBg({ image: null, dim: null }, "Remove background image"));
  const reset = el("button", { title: "Go back to the theme's background", type: "button", class: "btn-ghost btn-xs" }, "Use theme background");
  reset.addEventListener("click", () => { closePopover(); deckChange("Reset background", () => { curSlide().bg = {}; }); });
  const all = el("button", { title: "Give every slide this background", type: "button", class: "btn btn-xs" }, "Apply to all slides");
  all.addEventListener("click", () => { closePopover(); const bg = clone(curSlide().bg || {}); deckChange("Background on all slides", () => { deck.slides.forEach((x) => { x.bg = clone(bg); }); }); });
  popover(anchor, el("div", { class: "sl-bg-pop" },
    el("div", { class: "o-pop-title", text: "Slide background" }),
    el("div", { class: "flex flex-wrap gap-2" }, colorBtn, fromWs, fluxGate(fluxBtn)),
    el("div", { class: "o-pop-sub", text: "Gradients" }), grads,
    el("div", { class: "o-pop-sub", text: "Darken the image (keeps text readable)" }), dim,
    el("div", { class: "o-pop-row" }, noImg, reset, el("span", { class: "flex-1" }), all)));
}

async function fluxBackground() {
  const res = await generateFlux({ aspect: "16:9", purpose: "background", prompt: deck.title ? `${deck.title}, ${slideTitle(curSlide(), cur)}` : "", container: ui.center });
  if (res) setBg({ image: res.url, dim: curSlide().bg?.dim ?? 0.3 }, "FLUX background");
}

function setTransition(v) {
  deckChange(`Transition: ${v}`, () => { curSlide().transition = v; });
}

/* ================================================================== arrange */
function arrangeMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  const n = canvas.selected().length;
  contextMenu(r.left, r.bottom + 6, [
    { title: "Order" },
    { label: "Bring to front", icon: "front", shortcut: "Ctrl+Shift+]", disabled: !n, action: () => canvas.arrange("front") },
    { label: "Bring forward", icon: "forward", shortcut: "Ctrl+]", disabled: !n, action: () => canvas.arrange("forward") },
    { label: "Send backward", icon: "backward", shortcut: "Ctrl+[", disabled: !n, action: () => canvas.arrange("backward") },
    { label: "Send to back", icon: "back", shortcut: "Ctrl+Shift+[", disabled: !n, action: () => canvas.arrange("back") },
    { title: n > 1 ? "Align to each other" : "Align to the slide" },
    { label: "Left", icon: "alignObjLeft", disabled: !n, action: () => canvas.align("left") },
    { label: "Centre", icon: "alignObjCenter", disabled: !n, action: () => canvas.align("center") },
    { label: "Right", icon: "alignObjRight", disabled: !n, action: () => canvas.align("right") },
    { label: "Top", icon: "alignObjTop", disabled: !n, action: () => canvas.align("top") },
    { label: "Middle", icon: "alignObjMiddle", disabled: !n, action: () => canvas.align("middle") },
    { label: "Bottom", icon: "alignObjBottom", disabled: !n, action: () => canvas.align("bottom") },
    { title: "Distribute (3+ elements)" },
    { label: "Horizontally", icon: "distributeH", disabled: n < 3, action: () => canvas.distribute("h") },
    { label: "Vertically", icon: "distributeV", disabled: n < 3, action: () => canvas.distribute("v") },
  ]);
}

function shapesPopover(anchor) {
  const grid = el("div", { class: "sl-shape-grid" });
  for (const shape of META.shapes || []) {
    const label = { roundRect: "Rounded rectangle", blockArrow: "Block arrow" }[shape] || shape[0].toUpperCase() + shape.slice(1);
    const b = el("button", { type: "button", class: "sl-shape-btn", title: label, "aria-label": label }, icon(shape, "size-6"), el("span", { text: label }));
    b.addEventListener("click", () => { closePopover(); insertShape(shape); });
    grid.append(b);
  }
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: "Insert a shape" }), grid));
}

/* ================================================================== properties panel */
function field(label, input) { return el("label", {}, el("span", { text: label }), input); }

function numInput(value, onCommit, { step = 1, min = null, max = null } = {}) {
  const i = el("input", { title: "Type a number, or use the arrow keys", type: "number", step: String(step), value: String(Math.round(Number(value) * 10) / 10) });
  if (min !== null) i.min = String(min);
  if (max !== null) i.max = String(max);
  i.addEventListener("change", () => { const v = Number(i.value); if (Number.isFinite(v)) onCommit(min !== null ? Math.max(min, max !== null ? Math.min(max, v) : v) : v); });
  return i;
}

function swatch(value, title, onPick, { allowNone = true } = {}) {
  const b = el("button", { type: "button", class: "o-swatch-btn", title, "aria-label": title });
  const fill = el("i");
  const resolved = resolveColor(value, theme());
  if (resolved) fill.style.background = resolved;
  b.append(fill);
  b.addEventListener("click", () => colorPicker(b, { value, theme: theme(), title, allowNone, onPick }));
  return b;
}

function selectInput(options, value, onChange) {
  const s = el("select", { title: "Choose a value for the selected element or slide" }, ...options.map(([v, l]) => el("option", { value: v, text: l })));
  s.value = value ?? options[0]?.[0] ?? "";
  s.addEventListener("change", () => onChange(s.value));
  return s;
}

function section(title, ...children) { return el("section", { class: "sl-sec" }, el("h3", { text: title }), ...children); }

function renderPanel() {
  if (!canvas || !deck) return;
  const els = canvas.selectedElements();
  ui.panel.replaceChildren(...(els.length === 0 ? slidePanel() : els.length === 1 ? elementPanel(els[0]) : multiPanel(els)));
}

function refreshPanelValues() {
  const els = canvas.selectedElements();
  if (els.length !== 1 || ui.panel.contains(document.activeElement)) return;
  renderPanel();
}

function slidePanel() {
  const s = curSlide();
  const layouts = layoutEntries().map(([k, v]) => [k, v.label]);
  const hidden = el("input", { title: "Skip this slide in the slideshow", type: "checkbox" });
  hidden.checked = !!s.hidden;
  hidden.addEventListener("change", () => toggleHidden(cur));
  const bgPrev = el("button", { type: "button", class: "sl-bg-preview", title: "Edit background" });
  applyBackground(bgPrev, s.bg, theme());
  bgPrev.addEventListener("click", () => backgroundPopover(bgPrev));
  const trans = selectInput((META.transitions || []).map((t) => [t, t]), s.transition || "none", (v) => setTransition(v));
  const allTrans = el("button", { title: "Use this transition on every slide", type: "button", class: "btn btn-xs" }, "Apply to all");
  allTrans.addEventListener("click", () => { const t = curSlide().transition || "fade"; deckChange("Transition on all slides", () => deck.slides.forEach((x) => { x.transition = t; })); });
  const themeSel = selectInput(Object.entries(META.slide_themes || {}).map(([k, v]) => [k, v.label]), deck.theme, (v) => deckChange("Theme", () => { deck.theme = v; }));
  return [
    section(`Slide ${cur + 1} of ${deck.slides.length}`,
      el("div", { class: "o-field" }, field("Layout", selectInput(layouts, s.layout || "blank", (v) => changeLayout(v))), field("Transition", trans)),
      el("div", { class: "flex items-center gap-2 mt-2" }, allTrans, el("label", { class: "sl-check" }, hidden, "Hide in slideshow"))),
    section("Background", bgPrev, el("div", { class: "flex gap-2 mt-2 flex-wrap" },
      (() => { const b = el("button", { title: "Change the background", type: "button", class: "btn btn-xs" }, "Edit…"); b.addEventListener("click", () => backgroundPopover(b)); return b; })(),
      fluxGate((() => { const b = el("button", { title: "Let FLUX make the background", type: "button", class: "btn btn-xs" }, icon("wand", "size-3.5"), "FLUX"); b.addEventListener("click", () => fluxBackground()); return b; })()))),
    section("Presentation", el("div", { class: "o-field" }, field("Theme", themeSel), field("Size", el("input", { title: "The size of the slides in pixels", value: `${W()} × ${H()}`, disabled: true }))),
      el("p", { class: "sl-tip", text: "Tip: double-click text to edit it, drag the round handle to rotate, hold Shift to keep proportions, Alt to move without snapping." })),
  ];
}

function elementPanel(e) {
  const id = e.id;
  const upd = (patch, label, merge = null) => canvas.update(id, patch, label, merge);
  const pos = el("div", { class: "o-field" },
    field("X", numInput(e.x, (v) => upd({ x: v }, "Move"))), field("Y", numInput(e.y, (v) => upd({ y: v }, "Move"))),
    field("Width", numInput(e.w, (v) => upd({ w: Math.max(4, v) }, "Resize"), { min: 4 })), field("Height", numInput(e.h, (v) => upd({ h: Math.max(4, v) }, "Resize"), { min: 4 })),
    field("Rotation °", numInput(e.rot || 0, (v) => upd({ rot: ((v % 360) + 540) % 360 - 180 }, "Rotate"))),
    field("Opacity %", numInput(Math.round((e.op ?? 1) * 100), (v) => upd({ op: Math.max(0, Math.min(100, v)) / 100 }, "Opacity"), { min: 0, max: 100 })));
  const lock = el("button", { title: "Locked elements cannot be moved by accident", type: "button", class: "btn btn-xs" }, icon(e.lock ? "unlock" : "lock", "size-3.5"), e.lock ? "Unlock" : "Lock");
  lock.addEventListener("click", () => upd({ lock: e.lock ? undefined : true }, e.lock ? "Unlock" : "Lock"));
  const dup = el("button", { title: "Make a copy of it", type: "button", class: "btn btn-xs" }, icon("duplicate", "size-3.5"), "Duplicate");
  dup.addEventListener("click", () => canvas.duplicateSelected());
  const del = el("button", { title: "Delete it (Del)", type: "button", class: "btn btn-xs text-bad" }, icon("trash", "size-3.5"), "Delete");
  del.addEventListener("click", () => canvas.removeSelected());
  const order = el("div", { class: "flex gap-1" }, ...[["front", "Bring to front"], ["forward", "Bring forward"], ["backward", "Send backward"], ["back", "Send to back"]].map(([k, l]) => {
    const b = el("button", { type: "button", class: "ot-btn", title: l, "aria-label": l }, icon(k));
    b.addEventListener("click", () => canvas.arrange(k));
    return b;
  }));
  const out = [section(`${{ text: "Text box", shape: "Shape", image: "Image", chart: "Chart", table: "Table" }[e.type] || "Element"}${e.role ? ` · ${e.role}` : ""}`, pos)];
  if (isTexty(e)) {
    const st = e.style || {};
    const font = selectInput(Object.entries(FONT_LABELS), st.font || "body", (v) => textCmd("font", v));
    const size = numInput(st.fs || 24, (v) => textCmd("size", Math.max(4, Math.min(400, v))), { min: 4, max: 400 });
    const valign = selectInput([["top", "Top"], ["middle", "Middle"], ["bottom", "Bottom"]], st.valign || (e.type === "shape" ? "middle" : "top"), (v) => textCmd("valign", v));
    const lh = numInput(st.lh || 1.25, (v) => upd({ style: { ...(e.style || {}), lh: Math.max(0.6, Math.min(4, v)) } }, "Line spacing"), { step: 0.05, min: 0.6, max: 4 });
    const shadow = el("input", { title: "A shadow behind the text", type: "checkbox" });
    shadow.checked = !!st.shadow;
    shadow.addEventListener("change", () => upd({ style: { ...(e.style || {}), shadow: shadow.checked || undefined } }, "Text shadow"));
    const textRow = el("div", { class: "o-field" }, field("Font", font), field("Size", size), field("Vertical", valign), field("Line height", lh));
    const colors = el("div", { class: "flex items-center gap-2 mt-2" }, el("span", { class: "sl-mini", text: "Colour" }), swatch(st.color || null, "Text colour", (c) => textCmd("color", c)));
    if (e.type === "text") colors.append(el("span", { class: "sl-mini", text: "Box" }), swatch(st.fill || null, "Text box fill", (c) => upd({ style: { ...(e.style || {}), fill: c || undefined } }, "Text box fill")));
    colors.append(el("label", { class: "sl-check" }, shadow, "Shadow"));
    const edit = el("button", { title: "Type into this element", type: "button", class: "btn btn-xs" }, icon("text", "size-3.5"), "Edit text");
    edit.addEventListener("click", () => canvas.editText(id));
    out.push(section("Text", textRow, colors, el("div", { class: "mt-2" }, edit)));
  }
  if (e.type === "shape") {
    const shapes = (META.shapes || []).map((s) => [s, { roundRect: "Rounded rectangle", blockArrow: "Block arrow" }[s] || s]);
    const kind = selectInput(shapes, e.shape, (v) => upd({ shape: v, radius: v === "roundRect" ? (e.radius || 22) : e.radius }, "Change shape"));
    const sw = numInput(e.sw || 0, (v) => upd({ sw: Math.max(0, Math.min(80, v)) }, "Stroke width"), { min: 0, max: 80 });
    const dash = selectInput([["solid", "Solid"], ["dash", "Dashed"], ["dot", "Dotted"]], e.dash || "solid", (v) => upd({ dash: v === "solid" ? undefined : v }, "Line style"));
    const row = el("div", { class: "o-field" }, field("Shape", kind), field("Line width", sw), field("Line style", dash));
    if (e.shape === "roundRect") row.append(field("Corner radius", numInput(e.radius ?? 22, (v) => upd({ radius: Math.max(0, v) }, "Corner radius"), { min: 0 })));
    const colors = el("div", { class: "flex items-center gap-2 mt-2" });
    if (!isLine(e)) colors.append(el("span", { class: "sl-mini", text: "Fill" }), swatch(e.fill || null, "Fill colour", (c) => upd({ fill: c }, "Fill colour")));
    colors.append(el("span", { class: "sl-mini", text: isLine(e) ? "Colour" : "Outline" }), swatch(e.stroke || null, "Line colour", (c) => upd({ stroke: c, sw: c && !e.sw ? 2 : e.sw }, "Line colour")));
    const flip = el("button", { title: "Turn it around", type: "button", class: "btn btn-xs" }, icon("flipH", "size-3.5"), isLine(e) ? "Reverse" : "Flip");
    flip.addEventListener("click", () => upd({ flipH: e.flipH ? undefined : true }, "Flip"));
    colors.append(flip);
    out.push(section(isLine(e) ? "Line" : "Shape", row, colors));
  }
  if (e.type === "image") {
    const crop = el("button", { title: "Cut off the edges", type: "button", class: "btn btn-xs" }, icon("crop", "size-3.5"), "Crop");
    crop.addEventListener("click", () => { canvas.select([id]); canvas.startCrop(); });
    const reset = el("button", { title: "Show the whole picture again", type: "button", class: "btn btn-xs" }, icon("refresh", "size-3.5"), "Reset crop");
    reset.disabled = !(e.crop && (e.crop.l || e.crop.t || e.crop.r || e.crop.b));
    reset.addEventListener("click", () => canvas.resetCrop(id));
    const replace = el("button", { title: "Use another picture, the size stays", type: "button", class: "btn btn-xs" }, icon("image", "size-3.5"), "Replace");
    replace.addEventListener("click", () => replaceImage(id));
    const fh = el("button", { title: "Mirror left and right", type: "button", class: "btn btn-xs" }, icon("flipH", "size-3.5"), "Flip H");
    fh.addEventListener("click", () => upd({ flipH: e.flipH ? undefined : true }, "Flip"));
    const fv = el("button", { title: "Mirror top and bottom", type: "button", class: "btn btn-xs" }, icon("flipV", "size-3.5"), "Flip V");
    fv.addEventListener("click", () => upd({ flipV: e.flipV ? undefined : true }, "Flip"));
    out.push(section("Image", el("div", { class: "flex flex-wrap gap-1.5" }, crop, reset, replace, fh, fv),
      el("div", { class: "o-field mt-2" }, field("Corner radius", numInput(e.radius || 0, (v) => upd({ radius: Math.max(0, v) || undefined }, "Corner radius"), { min: 0 })))));
  }
  if (e.type === "chart") {
    const ch = e.chart || {};
    const kind = selectInput(Object.entries(KIND_LABELS), ch.kind || "bar", (v) => upd({ chart: { ...ch, kind: v } }, "Chart type"));
    const pal = selectInput([["theme", "Theme colours"], ...Object.keys(META.palettes || {}).map((p) => [p, p])], ch.palette || "theme", (v) => upd({ chart: { ...ch, palette: v } }, "Chart colours"));
    const edit = el("button", { title: "Change the numbers of the chart", type: "button", class: "btn btn-xs" }, icon("table", "size-3.5"), "Edit data…");
    edit.addEventListener("click", () => editChart(id));
    out.push(section("Chart", el("div", { class: "o-field" }, field("Type", kind), field("Colours", pal)), el("div", { class: "mt-2" }, edit)));
  }
  if (e.role === "image" && e.type === "shape") {
    const pic = el("button", { title: "Put a picture into this place", type: "button", class: "btn btn-primary btn-xs" }, icon("image", "size-3.5"), "Insert picture here");
    pic.addEventListener("click", () => fillPlaceholder(id));
    out.push(section("Picture placeholder", pic));
  }
  if (isTable(e)) {
    const st = e.style || {};
    const check = (label, on, fn) => { const c = el("input", { type: "checkbox" }); c.checked = !!on; c.addEventListener("change", () => fn(c.checked)); return el("label", { class: "sl-check" }, c, label); };
    const size = numInput(st.fs || 20, (v) => upd({ style: { ...(e.style || {}), fs: Math.max(4, Math.min(400, v)) } }, "Font size"), { min: 4, max: 400 });
    const font = selectInput(Object.entries(FONT_LABELS), st.font || "body", (v) => upd({ style: { ...(e.style || {}), font: v } }, "Font"));
    const btn = (iconName, label, fn) => { const b = el("button", { title: `${label} in the selected table`, type: "button", class: "btn btn-xs" }, icon(iconName, "size-3.5"), label); b.addEventListener("click", fn); return b; };
    const nr = (e.rows || []).length; const nc = Math.max(1, ...(e.rows || [[]]).map((r) => r.length));
    out.push(section(`Table · ${nc} × ${nr}`,
      el("div", { class: "o-field" }, field("Font", font), field("Size", size)),
      el("div", { class: "flex flex-wrap items-center gap-2 mt-2" },
        check("Header row", e.header, (v) => upd({ header: v || undefined }, "Header row")),
        check("Banded rows", e.banded, (v) => upd({ banded: v || undefined }, "Banded rows"))),
      el("div", { class: "flex items-center gap-2 mt-2" },
        el("span", { class: "sl-mini", text: "Header" }), swatch(e.fill || "@accent1", "Header colour", (c) => upd({ fill: c || undefined }, "Header colour")),
        el("span", { class: "sl-mini", text: "Lines" }), swatch(e.stroke || null, "Grid line colour", (c) => upd({ stroke: c || undefined }, "Grid colour")),
        el("span", { class: "sl-mini", text: "Text" }), swatch(st.color || null, "Text colour", (c) => upd({ style: { ...(e.style || {}), color: c || undefined } }, "Text colour"))),
      el("div", { class: "flex flex-wrap gap-1.5 mt-2" },
        btn("text", "Edit cells", () => canvas.editTable(id, canvas.activeCell())),
        btn("rowBelow", "Row", () => tableOp(id, "rowBelow", canvas.activeCell())),
        btn("colRight", "Column", () => tableOp(id, "colRight", canvas.activeCell())),
        btn("rowDelete", "Row", () => tableOp(id, "deleteRow", canvas.activeCell())),
        btn("colDelete", "Column", () => tableOp(id, "deleteCol", canvas.activeCell()))),
      el("p", { class: "sl-tip", text: "Double-click a cell to type; Tab moves to the next cell. Right-click a cell to insert or delete rows and columns there." })));
  }
  out.push(section("Arrange", order, el("div", { class: "flex flex-wrap gap-1.5 mt-2" }, lock, dup, del)));
  return out;
}

function multiPanel(els) {
  const btn = (iconName, label, fn) => { const b = el("button", { type: "button", class: "ot-btn", title: label, "aria-label": label }, icon(iconName)); b.addEventListener("click", fn); return b; };
  const del = el("button", { title: "Delete it (Del)", type: "button", class: "btn btn-xs text-bad" }, icon("trash", "size-3.5"), "Delete");
  del.addEventListener("click", () => canvas.removeSelected());
  const dup = el("button", { title: "Make a copy of it", type: "button", class: "btn btn-xs" }, icon("duplicate", "size-3.5"), "Duplicate");
  dup.addEventListener("click", () => canvas.duplicateSelected());
  const op = numInput(Math.round((els[0].op ?? 1) * 100), (v) => canvas.updateSelected({ op: Math.max(0, Math.min(100, v)) / 100 }, "Opacity"), { min: 0, max: 100 });
  return [
    section(`${els.length} elements`,
      el("div", { class: "flex flex-wrap gap-1" }, btn("alignObjLeft", "Align left", () => canvas.align("left")), btn("alignObjCenter", "Align centres", () => canvas.align("center")),
        btn("alignObjRight", "Align right", () => canvas.align("right")), btn("alignObjTop", "Align top", () => canvas.align("top")),
        btn("alignObjMiddle", "Align middles", () => canvas.align("middle")), btn("alignObjBottom", "Align bottom", () => canvas.align("bottom")),
        btn("distributeH", "Distribute horizontally", () => canvas.distribute("h")), btn("distributeV", "Distribute vertically", () => canvas.distribute("v"))),
      el("div", { class: "o-field mt-2" }, field("Opacity %", op)),
      el("div", { class: "flex flex-wrap gap-1.5 mt-2" }, dup, del),
      el("p", { class: "sl-tip", text: "Shift-click adds or removes elements. Drag to move them together." })),
  ];
}

/* ================================================================== top bar actions */
async function present(fromHere) {
  syncCanvas({ stop: true });
  if (saver.dirty) await saver.saveNow({ note: "saved before presenting" });
  const url = PAGE.presentUrl || `/office/slides/${fileId}/present`;
  location.href = fromHere ? `${url}?start=${cur + 1}` : url;
}

async function exportFile(fmt) {
  syncCanvas({ stop: true });
  if (saver.dirty) await saver.saveNow({ note: "saved before export" });
  download(officeApi.exportUrl(fileId, fmt));
}

async function saveCopy(fmt) {
  syncCanvas({ stop: true });
  if (saver.dirty) await saver.saveNow({ note: "saved before export" });
  try {
    const r = await api.post(`/api/office/files/${fileId}/export`, { format: fmt });
    toast(`Saved to the workspace: ${r.path}`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error", title: "Export failed" }); }
}

function exportMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  const fmts = (PAGE.export || "pptx,md,eslides").split(",");
  contextMenu(r.left, r.bottom + 6, [
    { title: "Download" },
    fmts.includes("pptx") ? { label: "PowerPoint (.pptx)", icon: "slides", action: () => exportFile("pptx") } : null,
    fmts.includes("md") ? { label: "Outline as Markdown (.md)", icon: "doc", action: () => exportFile("md") } : null,
    fmts.includes("eslides") ? { label: "Elvin slides (.eslides)", icon: "download", action: () => exportFile("eslides") } : null,
    { label: "Print / Save as PDF", icon: "present", action: async () => { if (saver.dirty) await saver.saveNow({ note: "saved before printing" }); location.href = `${PAGE.presentUrl || `/office/slides/${fileId}/present`}?print=1`; } },
    { sep: true },
    { title: "Keep a copy in the workspace" },
    { label: "Save as .pptx in presentations/", icon: "save", action: () => saveCopy("pptx") },
  ]);
}

async function aiEdit() {
  syncCanvas({ stop: true });
  await aiEditDialog(saver, { kind: "slides", container: ui.center });
}

async function restoreVersion(content) {
  deckChange("Restore version", () => {
    const keepId = curSlide()?.id;
    deck = content;
    cur = Math.max(0, deck.slides.findIndex((s) => s.id === keepId));
  });
}

function showShortcuts() {
  shortcutsHelp("Presentation shortcuts", [
    { title: "Slides", items: [["Ctrl+M / N", "New slide"], ["Up / Down / J / K", "Next / previous slide (nothing selected)"], ["Alt+Up / Alt+Down", "Move slide up / down"], ["Shift+D", "Duplicate slide"], ["Delete", "Delete slide (slide list)"], ["D", "Design: themes"], ["F5", "Present from the start"], ["P / Shift+F5", "Present from this slide"], ["Ctrl+S", "Save a version now"]] },
    { title: "Tables", items: [["Double-click / Enter", "Edit the cells"], ["Tab / Shift+Tab", "Next / previous cell"], ["Alt+Shift+↑ / Alt+Shift+↓", "Insert a row above / below"], ["Alt+Shift+← / Alt+Shift+→", "Insert a column left / right"], ["Alt+Shift+Delete", "Delete the row"], ["Alt+Shift+Backspace", "Delete the column"]] },
    { title: "Elements", items: [["Double-click / Enter", "Edit text · edit table cells · crop image"], ["Arrows", "Nudge 1px"], ["Shift+Arrows", "Nudge 10px"], ["Ctrl+C / Ctrl+X / Ctrl+V", "Copy · cut · paste (also between slides)"], ["Ctrl+D", "Duplicate"], ["Delete", "Delete"], ["Ctrl+A", "Select all"], ["Ctrl+] / Ctrl+[", "Forward / backward"], ["Ctrl+Shift+] / [", "Front / back"], ["Esc", "Deselect / stop editing"]] },
    { title: "Slideshow", items: [["→ / Space / N", "Next"], ["← / Backspace / P", "Previous"], ["G", "Go to slide (or type the number + Enter)"], ["B / W", "Black / white screen"], ["S", "Speaker notes"], ["F", "Fullscreen"], ["Esc", "Back to the editor"]] },
    { title: "Mouse", items: [["Shift+Drag", "Straight move · keep proportions"], ["Alt+Drag", "Move without snapping"], ["Shift+Rotate", "Rotate in 15° steps"], ["Drag empty area", "Select several elements"], ["Ctrl+Wheel", "Zoom"]] },
    { title: "History", items: [["Ctrl+Z", "Undo"], ["Ctrl+Y / Ctrl+Shift+Z", "Redo"], ["Ctrl+B / Ctrl+I / Ctrl+U", "Bold · italic · underline"], ["?", "This help"]] },
  ]);
}

/* ================================================================== events */
function wireEvents() {
  makeSortable(ui.thumbs, { flow: isPhone });
  makeSortable(ui.sorter, { grid: true });
  ui.title.addEventListener("input", () => {
    const v = ui.title.value.slice(0, 200);
    const before = deck.title;
    deck.title = v;
    hist.push({ label: "Rename", merge: "title", undo: () => { deck.title = before; ui.title.value = before; setCrumb(); saver.markDirty(); }, redo: () => { deck.title = v; ui.title.value = v; setCrumb(); saver.markDirty(); } });
    setCrumb();
    saver.markDirty();
  });
  ui.title.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); canvas.focus(); } });
  ui.notes.addEventListener("input", () => {
    const s = curSlide();
    const sid = s.id;
    const before = s.notes || "";
    const v = ui.notes.value;
    s.notes = v;
    const setNotes = (text) => { const x = deck.slides.find((y) => y.id === sid); if (!x) return; x.notes = text; if (curSlide().id === sid && ui.notes !== document.activeElement) ui.notes.value = text; refreshThumb(deck.slides.indexOf(x)); saver.markDirty(); };
    hist.push({ label: "Edit notes", merge: `notes-${sid}`, undo: () => setNotes(before), redo: () => setNotes(v) });
    saver.markDirty();
    scheduleThumb();
  });
  // image placeholders: double-click opens the picture picker
  ui.stageWrap.addEventListener("dblclick", (e) => {
    const elx = canvas.byId(canvas.idAt(e));
    if (elx?.role === "image" && elx.type === "shape") { e.stopPropagation(); fillPlaceholder(elx.id); }
    if (elx?.type === "chart") { e.stopPropagation(); editChart(elx.id); }
  }, true);
  ui.stageWrap.addEventListener("pointerdown", (e) => {
    if (e.target === ui.stageWrap) { if (canvas.editing) canvas.stopEditing(); canvas.clearSelection(); }
  });
  ui.stageWrap.addEventListener("dragover", (e) => { if ([...(e.dataTransfer?.items || [])].some((i) => i.kind === "file")) { e.preventDefault(); ui.stageWrap.classList.add("is-drop"); } });
  ui.stageWrap.addEventListener("dragleave", () => ui.stageWrap.classList.remove("is-drop"));
  ui.stageWrap.addEventListener("drop", (e) => { e.preventDefault(); ui.stageWrap.classList.remove("is-drop"); if (e.dataTransfer?.files?.length) insertFiles(e.dataTransfer.files); });
  ui.stageWrap.addEventListener("wheel", (e) => {
    if (!(e.ctrlKey || e.metaKey)) return;
    e.preventDefault();
    const s = canvas.scale * (e.deltaY < 0 ? 1.1 : 1 / 1.1);
    zoom = Math.max(0.1, Math.min(4, s));
    ui.zoom.value = "fit";
    if (![...ui.zoom.options].some((o) => o.value === "custom")) ui.zoom.append(el("option", { value: "custom", text: "Custom" }));
    ui.zoom.value = "custom";
    fitStage();
  }, { passive: false });
  new ResizeObserver(() => fitStage()).observe(ui.stageWrap);
  document.addEventListener("selectionchange", () => { if (canvas.editing) syncToolbar(); });
  document.addEventListener("keydown", (e) => {
    const k = keyCombo(e);
    if (k === "ctrl+s") { e.preventDefault(); syncCanvas(); saver.saveNow({ note: "saved", force: false }).then((ok) => ok && hint(`Saved as version ${saver.version}`)); return; }
    if (k === "f5" || k === "shift+f5") { e.preventDefault(); present(k === "shift+f5"); return; }
    if (isEditable(e.target) || document.querySelector(".dialog-backdrop")) return;
    if (k === "ctrl+z") { e.preventDefault(); undo(); return; }
    if (k === "ctrl+y" || k === "ctrl+shift+z") { e.preventDefault(); redo(); return; }
    if (k === "ctrl+m") { e.preventDefault(); addSlide("title-content"); return; }
    if (e.key === "?") { e.preventDefault(); showShortcuts(); return; }
    // NEURONYX keys: P present from this slide, N new slide, Shift+D duplicate, D design, J / K next / previous
    if (k === "p") { e.preventDefault(); present(true); return; }
    if (k === "n") { e.preventDefault(); addSlide("title-content"); return; }
    if (k === "shift+d") { e.preventDefault(); duplicateSlide(cur); return; }
    if (k === "d") { e.preventDefault(); themePopover(ui.themeBtn || ui.stageWrap); return; }
    const inCanvas = canvas.root.contains(document.activeElement);
    if ((k === "j" || k === "pagedown" || (k === "arrowdown" && !inCanvas)) && !canvas.selected().length) { e.preventDefault(); goto(cur + 1); return; }
    if ((k === "k" || k === "pageup" || (k === "arrowup" && !inCanvas)) && !canvas.selected().length) { e.preventDefault(); goto(cur - 1); }
  });
  window.addEventListener("resize", () => { closeMenu(); });
  phoneQuery.addEventListener("change", () => onLayoutChange());
}

function setCrumb() {
  const t = deck.title || "Untitled";
  const crumb = document.getElementById("office-crumb");
  if (crumb) crumb.textContent = t;
  document.title = `${t} · Elvin Ace`;
}

/* ================================================================== boot */
async function boot() {
  build();
  let data;
  try {
    data = await officeApi.load(fileId);
  } catch (e) {
    page.replaceChildren(el("div", { class: "alert alert-error m-6", text: `Could not open this presentation: ${e.message}` }));
    return;
  }
  deck = data.content;
  deck.slides = deck.slides?.length ? deck.slides : [slideFromLayout("title", { title: deck.title || "Untitled" })];
  saver = new Autosaver({
    fileId, kind: "slides", version: data.version,
    getContent: () => { syncCanvas(); deck.title = (ui.title.value || deck.title || "Untitled").slice(0, 200); return deck; },
    onRemote: (content) => {
      const keepId = curSlide()?.id;
      deck = content;
      cur = Math.max(0, deck.slides.findIndex((s) => s.id === keepId));
      hist.clear();
      fullRender();
      setCrumb();
    },
    onStatus: (s) => { bindStatus(ui.status)(s); const locked = s.state === "locked"; page.classList.toggle("is-locked", locked); },
  });
  bindStatus(ui.status)({ state: "saved", version: data.version, text: "Saved" });
  setCrumb();
  fullRender();
  onLayoutChange();
  canvas.focus();
  updateUndo();
}

boot();
