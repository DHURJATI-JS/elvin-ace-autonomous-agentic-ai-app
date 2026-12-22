/*! Elvin Ace - document editor (.edoc).
    One contenteditable page holds the blocks: headings, paragraphs, lists, quotes, tables (each cell is an editing
    island), images (figure: select / resize / rotate / crop / align / drag to move), drawings (free-form shapes, text
    boxes, images and charts via office/canvas.js), page breaks and dividers.
    Undo/redo = snapshots of the whole document (typing merged), autosave with optimistic concurrency and live sync
    (office/common.js Autosaver). Strict CSP: no style attributes - styles go through the CSSOM, formatting uses tags
    and CSSOM-styled spans (office/richtext.js). */
import { $, el, promptDialog, toast, smooth } from "../core/ui.js";
import { api } from "../core/api.js";
import { Autosaver, META, PAGE, aiEditDialog, bindStatus, clamp, docTheme, download, fontCss, officeApi, resolveColor, uid, versionsDialog } from "../office/common.js";
import { History } from "../office/history.js";
import { closePopover, colorPicker, contextMenu, hint, icon, popover, setPressed, shortcutsHelp, tbtn, tgroup, tselect, tsep } from "../office/menus.js";
import { currentFormat, pastePlain, readRuns, format as rtFormat, runsToFragment, safeHref } from "../office/richtext.js";
import { CanvasEditor, makeElement } from "../office/canvas.js";
import { applyCrop, luminance } from "../office/render.js";
import { fluxAvailable, fluxGate, generateFlux, pickImage, uploadImage } from "../office/media.js";

const shell = $("#office-page");
const FILE_ID = Number(PAGE.fileId);
const TEXT_TAGS = new Set(["P", "H1", "H2", "H3", "BLOCKQUOTE"]);
const ALIGNS = new Set(["left", "center", "right", "justify"]);
const SIZES = [10, 11, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48, 64];
const MAX_RUN = 20000;

let doc = null;
let page; let paper; let paperBg; let pageLines; let scroller; let titleInput; let statusPill; let statsNode; let outlineNode;
let findBar = null;
let saver = null;
let lastSnap = "";
let typingTimer = null;
let lastRange = null;
let lastPointerBlock = null;
let activeDrawing = null;
let selectedFigure = null;
let cropState = null;
let restoring = false;
const ui = {};
const history = new History({ limit: 150, onChange: () => refreshUndo() });

/* ================================================================== metrics, theme */
const theme = () => docTheme(doc?.theme);
const pageSize = () => META.page_sizes?.[doc?.page?.size || "A4"] || [794, 1123];
const margin = () => clamp(Number(doc?.page?.margin) || 72, 16, 160);
const contentWidth = () => pageSize()[0] - 2 * margin();
const r1 = (v) => Math.round(Number(v) * 10) / 10;

function applyPaper() {
  const th = theme();
  const [w, h] = pageSize();
  paper.style.width = `${w}px`;
  paper.style.padding = `${margin()}px`;
  paper.style.minHeight = `${h}px`;
  paper.style.setProperty("--dc-heading-font", fontCss("heading", th));
  paper.style.setProperty("--dc-body-font", fontCss("body", th));
  paper.style.setProperty("--dc-title", th.title || "#111827");
  paper.style.setProperty("--dc-text", th.text || "#1f2937");
  paper.style.setProperty("--dc-accent", th.accent?.[0] || "#7c5cff");
  const paperColor = resolveColor(doc.bg?.color, th, th.paper || "#ffffff");
  paper.style.setProperty("--dc-paper", paperColor);
  paper.style.color = th.text || "#1f2937";
  paper.classList.toggle("is-dark", luminance(paperColor) < 0.35);  // dark themes / page colours: tables, quotes adapt
  paperBg.style.backgroundImage = doc.bg?.image ? `url("${doc.bg.image}")` : "none";
  paperBg.style.opacity = String(clamp(Number(doc.bg?.opacity ?? 0.18), 0, 1));
  pageLines.style.backgroundImage = `repeating-linear-gradient(to bottom, transparent 0, transparent ${h - 1}px, rgba(124,92,255,.25) ${h - 1}px, rgba(124,92,255,.25) ${h}px)`;
}

/* ================================================================== model -> DOM */
function textInto(node, runs) {
  node.replaceChildren();
  const frag = runsToFragment(runs || [], { theme: theme() });
  if (frag.childNodes.length) node.append(frag); else node.append(document.createElement("br"));
  return node;
}

function makeText(kind) {
  const tag = kind === "quote" ? "blockquote" : kind === "p" ? "p" : kind;
  const n = document.createElement(tag);
  n.className = kind === "quote" ? "dc-quote" : kind === "p" ? "dc-p" : "dc-h";
  n.dataset.id = uid("b");
  return n;
}

function tableNode(b) {
  const wrap = el("div", { class: "dc-table", contenteditable: "false" });
  const table = document.createElement("table");
  (b.rows || [[{ runs: [] }]]).forEach((row, r) => {
    const tr = document.createElement("tr");
    row.forEach((cell) => {
      const td = document.createElement(b.header && r === 0 ? "th" : "td");
      td.contentEditable = "true";
      textInto(td, cell.runs);
      if (cell.bg) { td.dataset.bg = cell.bg; td.style.backgroundColor = resolveColor(cell.bg, theme(), cell.bg); }
      if (cell.align && ALIGNS.has(cell.align)) td.dataset.align = cell.align;
      tr.append(td);
    });
    table.append(tr);
  });
  if (b.header) wrap.dataset.header = "1";
  wrap.append(table);
  return wrap;
}

function figureNode(b) {
  const fig = el("figure", { class: "dc-figure", contenteditable: "false", tabindex: "-1" });
  fig._block = { src: b.src, w: Number(b.w) || 400, h: Number(b.h) || 300, rot: Number(b.rot) || 0, crop: { l: 0, t: 0, r: 0, b: 0, ...(b.crop || {}) }, alt: b.alt || "" };
  fig.dataset.align = ALIGNS.has(b.align) && b.align !== "justify" ? b.align : "center";
  const box = el("div", { class: "dc-imgbox" });
  const clip = el("div", { class: "dc-imgclip" });
  const img = el("img", { alt: b.alt || b.caption || "", draggable: "false" });
  img.src = b.src;
  clip.append(img);
  box.append(clip);
  const cap = el("figcaption", { class: "dc-caption", contenteditable: "true", "data-placeholder": "Add a caption" });
  cap.textContent = b.caption || "";
  fig.append(box, cap);
  layoutFigure(fig);
  return fig;
}

function layoutFigure(fig) {
  const b = fig._block;
  const box = fig.querySelector(".dc-imgbox");
  const img = box.querySelector(".dc-imgclip img");
  const w = clamp(b.w, 24, contentWidth());
  const h = Math.max(12, b.h * (w / b.w));
  box.style.width = `${w}px`;
  box.style.height = `${h}px`;
  box.style.transform = b.rot ? `rotate(${b.rot}deg)` : "";
  if (img) applyCrop(img, b.crop);
}

function drawingNode(b) {
  const wrap = el("div", { class: "dc-drawing", contenteditable: "false" });
  wrap._block = { h: clamp(Number(b.h) || 320, 80, 6000), elements: b.elements || [] };
  wrap.append(el("span", { class: "dc-drawing-label", text: "Drawing" }), el("div", { class: "dc-drawing-host" }), el("div", { class: "dc-grip", title: "Drag to change the height of the drawing" }));
  return wrap;
}

function renderBlock(b) {
  let node;
  switch (b.type) {
    case "heading": node = textInto(makeText(`h${clamp(Number(b.level) || 1, 1, 3)}`), b.runs); break;
    case "paragraph": node = textInto(makeText("p"), b.runs); if (b.indent) node.dataset.indent = String(clamp(b.indent, 0, 8)); break;
    case "quote": node = textInto(makeText("quote"), b.runs); break;
    case "list": {
      node = document.createElement(b.ordered ? "ol" : "ul");
      node.className = "dc-list";
      for (const it of b.items || []) {
        const li = textInto(document.createElement("li"), it.runs);
        if (it.level) li.dataset.level = String(clamp(it.level, 0, 4));
        node.append(li);
      }
      if (!node.children.length) node.append(textInto(document.createElement("li"), []));
      break;
    }
    case "table": node = tableNode(b); break;
    case "image": node = figureNode(b); break;
    case "drawing": node = drawingNode(b); break;
    case "pagebreak": node = el("div", { class: "dc-pagebreak", contenteditable: "false", tabindex: "-1" }, el("span", { text: "Page break" })); break;
    case "divider": node = el("hr", { class: "dc-hr", contenteditable: "false", tabindex: "-1" }); break;
    default: node = textInto(makeText("p"), b.runs || []);
  }
  node.dataset.id = b.id || uid("b");
  if (b.align && ALIGNS.has(b.align) && (b.type === "heading" || b.type === "paragraph")) node.dataset.align = b.align;
  return node;
}

function mountDrawings(scope = page) {
  for (const wrap of scope.querySelectorAll(".dc-drawing")) {
    if (wrap._canvas) continue;
    const host = wrap.querySelector(".dc-drawing-host");
    const canvas = new CanvasEditor({
      host, width: contentWidth(), height: wrap._block.h, getTheme: theme, placeholders: false,
      commit: (label, _before, _after, merge) => { if (!restoring) checkpoint(label, merge ? `draw-${merge}` : null); },
      onSelect: (ids) => { if (ids.length) setActiveDrawing(wrap); refreshDrawingButtons(); },
      onPasteFiles: (files) => addImagesToDrawing(wrap, files),
    });
    canvas.load(wrap._block.elements || []);
    wrap._canvas = canvas;
  }
}

function destroyDrawings(scope = page) {
  for (const wrap of scope.querySelectorAll(".dc-drawing")) {
    try { wrap._canvas?.destroy(); } catch { /* already gone */ }
    wrap._canvas = null;
  }
  activeDrawing = null;
}

function loadContent(content) {
  doc = {
    title: content.title || "Untitled", theme: content.theme || "modern",
    page: { size: "A4", margin: 72, ...(content.page || {}) },
    bg: { color: null, image: null, opacity: 0.18, ...(content.bg || {}) },
  };
  if (document.activeElement !== titleInput) titleInput.value = doc.title;
  $("#office-crumb") && ($("#office-crumb").textContent = doc.title);
  deselectFigure();
  destroyDrawings();
  applyPaper();
  page.replaceChildren(...(content.blocks || []).map((b) => { try { return renderBlock(b); } catch { return textInto(makeText("p"), []); } }));
  normalizeTop();
  mountDrawings();
  refreshDerived();
}

/* ================================================================== DOM -> model */
function capRuns(runs) {
  const out = [];
  for (const r of runs) {
    if (r.t.length <= MAX_RUN) { out.push(r); continue; }
    for (let i = 0; i < r.t.length; i += MAX_RUN) out.push({ ...r, t: r.t.slice(i, i + MAX_RUN) });
  }
  return out.slice(0, 2000);
}
const runsOf = (n) => capRuns(readRuns(n));

function serializeNode(n, seen) {
  let id = n.dataset?.id;
  if (!id || !/^[A-Za-z0-9_-]{1,40}$/.test(id) || seen.has(id)) { id = uid("b"); if (n.dataset) n.dataset.id = id; }
  seen.add(id);
  const align = n.dataset?.align && ALIGNS.has(n.dataset.align) ? { align: n.dataset.align } : {};
  switch (n.tagName) {
    case "H1": case "H2": case "H3": return { id, type: "heading", level: Number(n.tagName[1]), runs: runsOf(n), ...align };
    case "P": {
      const b = { id, type: "paragraph", runs: runsOf(n), ...align };
      const ind = clamp(Number(n.dataset.indent || 0), 0, 8);
      if (ind) b.indent = ind;
      return b;
    }
    case "BLOCKQUOTE": return { id, type: "quote", runs: runsOf(n) };
    case "UL": case "OL": {
      const items = [...n.children].filter((li) => li.tagName === "LI").slice(0, 2000)
        .map((li) => { const it = { runs: runsOf(li) }; const lv = clamp(Number(li.dataset.level || 0), 0, 4); if (lv) it.level = lv; return it; });
      return items.length ? { id, type: "list", ordered: n.tagName === "OL", items } : null;
    }
    case "HR": return { id, type: "divider" };
    case "FIGURE": {
      const b = n._block || {};
      if (!b.src) return null;
      const crop = {};
      for (const k of ["l", "t", "r", "b"]) crop[k] = clamp(Math.round((Number(b.crop?.[k]) || 0) * 1000) / 1000, 0, 0.95);
      return { id, type: "image", src: b.src, w: clamp(r1(b.w), 8, 4000), h: clamp(r1(b.h), 8, 6000), rot: r1(b.rot || 0), crop,
        align: ["left", "center", "right"].includes(n.dataset.align) ? n.dataset.align : "center",
        caption: (n.querySelector(".dc-caption")?.textContent || "").trim().slice(0, 1000), alt: String(b.alt || "").slice(0, 1000) };
    }
    case "DIV":
      if (n.classList.contains("dc-table")) {
        const rows = [...n.querySelectorAll("tr")].slice(0, 200).map((tr) => [...tr.children].slice(0, 20).map((td) => {
          const c = { runs: runsOf(td) };
          if (td.dataset.bg) c.bg = td.dataset.bg;
          if (td.dataset.align && ALIGNS.has(td.dataset.align)) c.align = td.dataset.align;
          return c;
        })).filter((r) => r.length);
        return rows.length ? { id, type: "table", header: n.dataset.header === "1", rows } : null;
      }
      if (n.classList.contains("dc-drawing")) {
        return { id, type: "drawing", h: clamp(Math.round(n._block?.h || 320), 80, 6000),
          elements: (n._canvas ? n._canvas.getElements() : (n._block?.elements || [])).slice(0, 200) };
      }
      if (n.classList.contains("dc-pagebreak")) return { id, type: "pagebreak" };
      return { id, type: "paragraph", runs: runsOf(n) };
    default:
      return { id, type: "paragraph", runs: runsOf(n) };
  }
}

function serialize() {
  const seen = new Set();
  const blocks = [];
  for (const n of page.children) {
    const b = serializeNode(n, seen);
    if (b) blocks.push(b);
  }
  return { type: "edoc", v: 1, title: (titleInput.value.trim() || doc.title || "Untitled").slice(0, 200), theme: doc.theme,
    page: { size: doc.page.size === "Letter" ? "Letter" : "A4", margin: margin() },
    bg: { color: doc.bg.color || null, image: doc.bg.image || null, opacity: clamp(Number(doc.bg.opacity ?? 0.18), 0, 1) },
    blocks: blocks.slice(0, META.limits?.blocks || 5000) };
}
const snapshot = () => JSON.stringify(serialize());

/* ================================================================== normalisation */
const isTextBlock = (n) => !!n && TEXT_TAGS.has(n.tagName);
function moveKids(from, to) { while (from.firstChild) to.append(from.firstChild); }

function normalizeTop() {
  let dirty = false;
  for (const n of [...page.childNodes]) {
    if (n.nodeType === 1 && (TEXT_TAGS.has(n.tagName) || /^(UL|OL|FIGURE|HR)$/.test(n.tagName)
      || (n.tagName === "DIV" && /\bdc-(table|drawing|pagebreak)\b/.test(n.className)))) continue;
    dirty = true;
    break;
  }
  if (dirty) {
    const sel = saveSel();
    let pending = null;
    for (const n of [...page.childNodes]) {
      if (n.nodeType === 3) {
        if (!n.nodeValue.trim() && !pending) { n.remove(); continue; }
        if (!pending) { pending = makeText("p"); n.before(pending); }
        pending.append(n);
        continue;
      }
      if (n.nodeType !== 1) { n.remove(); continue; }
      const tag = n.tagName;
      if (TEXT_TAGS.has(tag) || /^(UL|OL|FIGURE|HR)$/.test(tag) || (tag === "DIV" && /\bdc-(table|drawing|pagebreak)\b/.test(n.className))) { pending = null; continue; }
      if (/^H[4-6]$/.test(tag)) { const h = makeText("h3"); moveKids(n, h); n.replaceWith(h); pending = null; continue; }
      if (tag === "DIV" || tag === "PRE" || tag === "SECTION" || tag === "ARTICLE") {
        const p = makeText("p");
        if (n.dataset.align) p.dataset.align = n.dataset.align;
        moveKids(n, p);
        n.replaceWith(p);
        pending = null;
        continue;
      }
      if (tag === "TABLE") { n.replaceWith(tableNode({ header: false, rows: [[{ runs: readRuns(n) }]] })); pending = null; continue; }
      if (!pending) { pending = makeText("p"); n.before(pending); }
      pending.append(n);
    }
    restoreSel(sel);
  }
  if (!page.lastElementChild || !isTextBlock(page.lastElementChild)) page.append(textInto(makeText("p"), []));
}

/* ================================================================== selection helpers */
function topOf(n) {
  while (n && n.parentNode !== page) n = n.parentNode;
  return n && n.parentNode === page ? n : null;
}
function textPos(container, node, offset) {
  try { const r = document.createRange(); r.selectNodeContents(container); r.setEnd(node, offset); return r.toString().length; } catch { return 0; }
}
function findPos(container, pos) {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let acc = 0; let last = null; let n;
  while ((n = walker.nextNode())) {
    const len = n.nodeValue.length;
    if (acc + len >= pos) return [n, pos - acc];
    acc += len;
    last = n;
  }
  if (last) return [last, last.nodeValue.length];
  return [container, 0];
}
function saveSel() {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount) return null;
  const r = sel.getRangeAt(0);
  if (!page.contains(r.startContainer) || !page.contains(r.endContainer)) return null;
  const a = topOf(r.startContainer); const b = topOf(r.endContainer);
  if (!a || !b) return null;
  const kids = [...page.children];
  return { a: [kids.indexOf(a), textPos(a, r.startContainer, r.startOffset)], b: [kids.indexOf(b), textPos(b, r.endContainer, r.endOffset)] };
}
function restoreSel(s) {
  if (!s) return;
  const A = page.children[s.a[0]]; const B = page.children[s.b[0]];
  if (!A || !B) return;
  const [n1, o1] = findPos(A, s.a[1]);
  const [n2, o2] = findPos(B, s.b[1]);
  const r = document.createRange();
  try { r.setStart(n1, o1); r.setEnd(n2, o2); } catch { return; }
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
}
function caretTo(node, atEnd = false) {
  const host = node.closest?.("[contenteditable='true']") || page;
  host.focus({ preventScroll: true });
  const r = document.createRange();
  r.selectNodeContents(node);
  r.collapse(!atEnd);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
  node.scrollIntoView?.({ block: "nearest" });
}
function selectNodes(nodes) {
  if (!nodes.length) return;
  page.focus({ preventScroll: true });
  const r = document.createRange();
  r.setStart(nodes[0], 0);
  r.setEnd(nodes[nodes.length - 1], nodes[nodes.length - 1].childNodes.length);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
}
/** Selection relative to `lines` (start/end line index + text offsets) - survives moving the lines' children. */
function lineSel(lines) {
  const sel = window.getSelection();
  if (!sel?.rangeCount || !lines.length) return null;
  const r = sel.getRangeAt(0);
  const si = lines.findIndex((l) => l.contains(r.startContainer));
  const ei = lines.findIndex((l) => l.contains(r.endContainer));
  return {
    si: Math.max(0, si), so: si < 0 ? 0 : textPos(lines[si], r.startContainer, r.startOffset),
    ei: ei < 0 ? lines.length - 1 : ei, eo: ei < 0 ? null : textPos(lines[ei], r.endContainer, r.endOffset),
  };
}
function restoreLineSel(made, s) {
  if (!made.length) return;
  if (!s) { selectNodes(made); return; }
  const A = made[Math.min(s.si, made.length - 1)];
  const B = made[Math.min(s.ei, made.length - 1)];
  const [n1, o1] = findPos(A, s.so);
  const [n2, o2] = s.eo === null ? [B, B.childNodes.length] : findPos(B, s.eo);
  page.focus({ preventScroll: true });
  const r = document.createRange();
  try { r.setStart(n1, o1); r.setEnd(n2, o2); } catch { selectNodes(made); return; }
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
}
function restoreRange(range = lastRange) {
  const sel = window.getSelection();
  // the live caret / selection first: "selectionchange" (which records lastRange) fires asynchronously
  if (sel.rangeCount && page.contains(sel.getRangeAt(0).startContainer)) return true;
  if (!range || !page.contains(range.startContainer)) return false;
  let host = range.startContainer.nodeType === 3 ? range.startContainer.parentElement : range.startContainer;
  host = host?.closest?.("[contenteditable='true']") || page;
  if (!page.contains(host) && host !== page) return false;
  host.focus({ preventScroll: true });
  sel.removeAllRanges();
  sel.addRange(range);
  return true;
}
function currentTop() {
  const sel = window.getSelection();
  if (sel?.rangeCount && page.contains(sel.anchorNode)) return topOf(sel.anchorNode);
  if (selectedFigure) return selectedFigure;
  if (activeDrawing) return activeDrawing;
  if (lastRange && page.contains(lastRange.startContainer)) return topOf(lastRange.startContainer);
  return null;
}
/** Lines touched by the selection: top-level text blocks and list items. */
function selectedLines() {
  restoreRange();
  const sel = window.getSelection();
  if (!sel?.rangeCount) return [];
  const r = sel.getRangeAt(0);
  if (!page.contains(r.startContainer)) return [];
  const first = topOf(r.startContainer);
  const out = [];
  const skipEnd = (n) => n !== first && r.endOffset === 0 && n.contains(r.endContainer) && textPos(n, r.endContainer, 0) === 0 && !r.collapsed;
  for (const n of page.children) {
    if (!r.intersectsNode(n) || skipEnd(n)) continue;
    if (n.tagName === "UL" || n.tagName === "OL") {
      const items = [...n.children].filter((li) => r.intersectsNode(li) && !(li !== n.firstElementChild && skipEnd(li)));
      out.push(...(items.length ? items : []));
    } else if (TEXT_TAGS.has(n.tagName)) out.push(n);
  }
  return out;
}

/* ================================================================== history / dirty */
function checkpoint(label = "Edit", merge = null) {
  if (restoring || !saver) return false;
  const next = snapshot();
  if (next === lastSnap) return false;
  const prev = lastSnap;
  lastSnap = next;
  history.push({ label, merge, undo: () => applySnapshot(prev), redo: () => applySnapshot(next) });
  saver.markDirty();
  scheduleDerived();
  return true;
}
function onTyping() {
  if (restoring) return;
  saver?.markDirty();
  clearTimeout(typingTimer);
  typingTimer = setTimeout(() => { typingTimer = null; checkpoint("Typing", "typing"); }, 650);
}
function flushTyping() {
  if (typingTimer) { clearTimeout(typingTimer); typingTimer = null; checkpoint("Typing", "typing"); }
}
function applySnapshot(json) {
  restoring = true;
  try {
    const sel = saveSel();
    const top = scroller.scrollTop;
    loadContent(JSON.parse(json));
    lastSnap = json;
    restoreSel(sel);
    scroller.scrollTop = top;
  } finally { restoring = false; }
  saver?.markDirty();
}
function replaceAll(content, label) {
  flushTyping();
  const prev = lastSnap;
  restoring = true;
  try { loadContent(content); } finally { restoring = false; }
  const next = snapshot();
  lastSnap = next;
  if (prev !== next) history.push({ label, undo: () => applySnapshot(prev), redo: () => applySnapshot(next) });
  return prev !== next;
}
function undo() { flushTyping(); if (!history.undo()) hint("Nothing to undo"); }
function redo() { flushTyping(); if (!history.redo()) hint("Nothing to redo"); }
function refreshUndo() {
  if (!ui.undo) return;
  ui.undo.disabled = !history.canUndo;
  ui.redo.disabled = !history.canRedo;
  ui.undo.title = history.canUndo ? `Undo ${history.nextUndo} (Ctrl+Z)` : "Undo (Ctrl+Z)";
  ui.redo.title = history.canRedo ? `Redo ${history.nextRedo} (Ctrl+Y)` : "Redo (Ctrl+Y)";
}

/* ================================================================== block commands */
function setBlockType(kind) {
  const lines = selectedLines();
  if (!lines.length) { hint("Place the cursor in a paragraph first"); return; }
  flushTyping();
  const sel = lineSel(lines);
  const made = [];
  for (const line of lines) {
    const n = makeText(kind);
    if (line.tagName === "LI") {
      moveKids(line, n);
      extractItem(line, n);
    } else {
      if (line.dataset.id) n.dataset.id = line.dataset.id;
      if (line.dataset.align && kind !== "quote") n.dataset.align = line.dataset.align;
      moveKids(line, n);
      line.replaceWith(n);
    }
    if (!n.childNodes.length) n.append(document.createElement("br"));
    made.push(n);
  }
  normalizeTop();
  restoreLineSel(made, sel);
  checkpoint("Paragraph style");
  refreshToolbar();
}

/** Take `li` out of its list (splitting the list) and put `replacement` where it was. */
function extractItem(li, replacement) {
  const list = li.parentElement;
  const rest = [];
  for (let n = li.nextElementSibling; n; n = n.nextElementSibling) rest.push(n);
  if (rest.length) {
    const tail = document.createElement(list.tagName);
    tail.className = list.className;
    tail.dataset.id = uid("b");
    tail.append(...rest);
    list.after(tail);
  }
  list.after(replacement);
  li.remove();
  if (!list.children.length) list.remove();
}

function mergeLists(list) {
  let prev = list.previousElementSibling;
  while (prev && prev.tagName === list.tagName) { list.prepend(...prev.children); prev.remove(); prev = list.previousElementSibling; }
  let next = list.nextElementSibling;
  while (next && next.tagName === list.tagName) { list.append(...next.children); next.remove(); next = list.nextElementSibling; }
}

function toggleList(ordered) {
  const lines = selectedLines();
  if (!lines.length) { hint("Place the cursor in a paragraph first"); return; }
  flushTyping();
  const sel = lineSel(lines);
  const tag = ordered ? "OL" : "UL";
  if (lines.every((l) => l.tagName === "LI" && l.parentElement?.tagName === tag)) {
    const made = [];
    for (const li of lines) {
      const p = makeText("p");
      moveKids(li, p);
      if (li.dataset.level) p.dataset.indent = li.dataset.level;
      if (!p.childNodes.length) p.append(document.createElement("br"));
      extractItem(li, p);
      made.push(p);
    }
    normalizeTop();
    restoreLineSel(made, sel);
  } else {
    const list = document.createElement(tag);
    list.className = "dc-list";
    list.dataset.id = uid("b");
    const items = [];
    lines.forEach((line, i) => {
      const li = document.createElement("li");
      if (line.tagName === "LI" && line.dataset.level) li.dataset.level = line.dataset.level;
      moveKids(line, li);
      if (!li.childNodes.length) li.append(document.createElement("br"));
      if (i === 0) {
        if (line.tagName === "LI") extractItem(line, list); else line.replaceWith(list);
      } else if (line.tagName === "LI") extractItem(line, document.createComment("moved"));
      else line.remove();
      list.append(li);
      items.push(li);
    });
    mergeLists(list);
    normalizeTop();
    restoreLineSel(items, sel);
  }
  checkpoint(ordered ? "Numbered list" : "Bullet list");
  refreshToolbar();
}

function indent(delta) {
  const cell = cellAtCaret();
  const lines = selectedLines();
  if (!lines.length && !cell) return;
  flushTyping();
  for (const l of lines) {
    if (l.tagName === "LI") {
      const v = clamp(Number(l.dataset.level || 0) + delta, 0, 4);
      if (v) l.dataset.level = String(v); else delete l.dataset.level;
    } else if (l.tagName === "P") {
      const v = clamp(Number(l.dataset.indent || 0) + delta, 0, 8);
      if (v) l.dataset.indent = String(v); else delete l.dataset.indent;
    }
  }
  checkpoint(delta > 0 ? "Indent" : "Outdent");
}

function setAlign(align) {
  flushTyping();
  const cell = cellAtCaret();
  if (cell) {
    if (align === "left") delete cell.dataset.align; else cell.dataset.align = align === "justify" ? "left" : align;
  } else if (selectedFigure) {
    selectedFigure.dataset.align = align === "justify" ? "center" : align;
  } else {
    for (const l of selectedLines()) {
      if (l.tagName === "LI" || l.tagName === "BLOCKQUOTE") continue;
      if (align === "left") delete l.dataset.align; else l.dataset.align = align;
    }
  }
  checkpoint("Align");
  refreshToolbar();
}

function headingOnly() {
  const lines = selectedLines();
  return lines.length > 0 && lines.every((l) => /^H[1-3]$/.test(l.tagName));
}

/** A caret for formatting when there is no selection in the page yet: the block clicked last, else the end of the
    last text block (like a word processor, the caret is always somewhere). */
function ensureCaret() {
  if (restoreRange()) return true;
  const target = (lastPointerBlock && page.contains(lastPointerBlock) && isTextBlock(lastPointerBlock) ? lastPointerBlock : null)
    || [...page.children].reverse().find((n) => isTextBlock(n));
  if (!target) return false;
  caretTo(target, true);
  return restoreRange();
}

function inline(cmd, value = null) {
  if (!ensureCaret()) { hint("Click into the text first"); return; }
  if (cmd === "bold" && headingOnly()) { hint("Headings are bold by design - use a paragraph for regular text"); return; }
  flushTyping();
  const sel = window.getSelection();
  const collapsed = !!sel?.isCollapsed;
  rtFormat(cmd, value, { theme: theme() });
  if (collapsed && ["bold", "italic", "underline", "strikeThrough"].includes(cmd)) {
    // nothing selected: the style is toggled for the text typed next at the caret (like any word processor)
    const names = { bold: "Bold", italic: "Italic", underline: "Underline", strikeThrough: "Strikethrough" };
    let on = false;
    try { on = document.queryCommandState(cmd); } catch { on = false; }
    for (const old of document.querySelectorAll(".o-hint")) old.remove();  // one hint at a time when toggling quickly
    hint(`${names[cmd]} ${on ? "on" : "off"} for the text you type next`, 1300);
  }
  checkpoint(cmd === "clear" ? "Clear formatting" : "Format");
  refreshToolbar();
}

async function insertLink() {
  const saved = lastRange?.cloneRange();
  const raw = await promptDialog("Insert link", { label: "Web address", placeholder: "https://example.com", okLabel: "Link" });
  if (!raw) return;
  const url = /^(https?:|mailto:|\/)/i.test(raw.trim()) ? raw.trim() : `https://${raw.trim()}`;
  const href = safeHref(url);
  if (!href) { toast("Only http(s), mailto and relative links are allowed.", { level: "warn" }); return; }
  if (!restoreRange(saved)) return;
  const sel = window.getSelection();
  if (sel.isCollapsed) {
    document.execCommand("insertText", false, raw.trim());
    const r = sel.getRangeAt(0);
    try { r.setStart(r.endContainer, Math.max(0, r.endOffset - raw.trim().length)); sel.removeAllRanges(); sel.addRange(r); } catch { /* keep caret */ }
  }
  rtFormat("link", href);
  checkpoint("Link");
}

/* ================================================================== inserting blocks */
function ensureTextAfter(node) {
  let next = node.nextElementSibling;
  if (!isTextBlock(next) && !(next && /^(UL|OL)$/.test(next.tagName))) {
    next = textInto(makeText("p"), []);
    node.after(next);
  }
  return next;
}

function insertNodes(nodes, { replaceEmpty = true, focusAfter = true } = {}) {
  flushTyping();
  deselectFigure();
  const ref = currentTop();
  if (ref && replaceEmpty && ref.tagName === "P" && !ref.textContent.trim() && !ref.querySelector("img")) ref.replaceWith(...nodes);
  else if (ref) ref.after(...nodes);
  else page.append(...nodes);
  mountDrawings();
  normalizeTop();
  const last = nodes[nodes.length - 1];
  if (focusAfter) {
    const after = isTextBlock(last) || /^(UL|OL)$/.test(last.tagName) ? last : ensureTextAfter(last);
    caretTo(after.tagName === "UL" || after.tagName === "OL" ? after.lastElementChild || after : after, true);
  }
  return nodes;
}

function insertBlock(b, label, opts) {
  const node = renderBlock(b);
  insertNodes([node], opts);
  checkpoint(label || "Insert");
  return node;
}

function tablePicker(anchor) {
  const grid = el("div", { class: "dc-tpick" });
  const label = el("div", { class: "dc-tpick-label", text: "Insert table" });
  const cells = [];
  for (let r = 0; r < 8; r += 1) for (let c = 0; c < 8; c += 1) {
    const i = el("i");
    i.dataset.r = String(r + 1);
    i.dataset.c = String(c + 1);
    cells.push(i);
    grid.append(i);
  }
  grid.addEventListener("pointerover", (e) => {
    const t = e.target.closest("i");
    if (!t) return;
    const R = Number(t.dataset.r); const C = Number(t.dataset.c);
    for (const x of cells) x.classList.toggle("is-on", Number(x.dataset.r) <= R && Number(x.dataset.c) <= C);
    label.textContent = `${C} × ${R} table`;
  });
  grid.addEventListener("click", (e) => {
    const t = e.target.closest("i");
    if (!t) return;
    closePopover();
    insertTable(Number(t.dataset.r), Number(t.dataset.c));
  });
  popover(anchor, el("div", {}, grid, label));
}

function insertTable(rows, cols) {
  const b = { id: uid("b"), type: "table", header: true, rows: Array.from({ length: Math.max(1, rows) }, () => Array.from({ length: Math.max(1, cols) }, () => ({ runs: [] }))) };
  const node = insertBlock(b, "Insert table", { focusAfter: false });
  const first = node.querySelector("th, td");
  if (first) caretTo(first);
}

async function insertImageFrom(source) {
  let pic = null;
  if (source === "flux") pic = await generateFlux({ aspect: "16:9", purpose: "image", container: shell });
  else pic = await pickImage({ title: "Insert image" });
  if (!pic) return;
  await placeImage(pic.url, pic.width, pic.height);
}

async function placeImage(url, width = 0, height = 0) {
  let w = Number(width); let h = Number(height);
  if (!w || !h) {
    const dims = await new Promise((res) => { const img = new Image(); img.onload = () => res([img.naturalWidth, img.naturalHeight]); img.onerror = () => res([1600, 900]); img.src = url; });
    [w, h] = dims;
  }
  const cw = contentWidth();
  const dw = Math.min(cw, w || cw);
  const dh = Math.max(12, Math.round((dw * (h || 9)) / (w || 16)));
  insertBlock({ id: uid("b"), type: "image", src: url, w: dw, h: dh, rot: 0, crop: { l: 0, t: 0, r: 0, b: 0 }, align: "center", caption: "", alt: "" }, "Insert image");
}

async function insertUploaded(file) {
  if (!file?.type?.startsWith("image/")) { toast("Only images can be dropped here.", { level: "warn" }); return; }
  const close = toast(`Uploading ${file.name || "image"} (virus scan)…`, { timeout: 0 });
  try {
    const pic = await uploadImage(file);
    close?.();
    await placeImage(pic.url, pic.width, pic.height);
  } catch (e) {
    close?.();
    toast(e.message, { level: "error", title: "Upload failed" });
  }
}

function insertDrawing(elements = [], h = 320) {
  const node = insertBlock({ id: uid("b"), type: "drawing", h, elements }, "Insert drawing");
  setActiveDrawing(node);
  return node;
}

function drawingTarget() {
  if (activeDrawing && page.contains(activeDrawing)) return activeDrawing;
  return insertDrawing([], 320);
}

function addShape(shape) {
  const wrap = drawingTarget();
  const cw = contentWidth();
  const H = wrap._block.h;
  const line = shape === "line" || shape === "arrow";
  const w = line ? 220 : 160; const h = line ? 24 : 110;
  const props = { shape, x: Math.round((cw - w) / 2 + (Math.random() * 40 - 20)), y: Math.round((H - h) / 2 + (Math.random() * 30 - 15)), w, h };
  if (!line) props.paras = [];
  wrap._canvas.add(makeElement("shape", props));
  wrap._canvas.focus();
}

function addTextBox() {
  const wrap = drawingTarget();
  const cw = contentWidth();
  wrap._canvas.add(makeElement("text", { x: Math.round(cw / 2 - 150), y: 30, w: 300, h: 60, paras: [{ runs: [{ t: "Text" }] }], style: { fs: 18, font: "body", align: "left", valign: "top" } }));
}

function addChart() {
  const wrap = drawingTarget();
  if (wrap._block.h < 300) { wrap._block.h = 340; wrap._canvas.resize(contentWidth(), 340); }
  const cw = contentWidth();
  wrap._canvas.add(makeElement("chart", { x: 20, y: 20, w: cw - 40, h: wrap._block.h - 40 }));
}

async function addImagesToDrawing(wrap, files) {
  for (const f of files) {
    try {
      const pic = await uploadImage(f);
      const w = Math.min(contentWidth() - 40, pic.width || 400);
      const h = Math.round((w * (pic.height || 3)) / (pic.width || 4));
      wrap._canvas.add(makeElement("image", { src: pic.url, x: 20, y: 20, w, h }));
    } catch (e) { toast(e.message, { level: "error", title: "Upload failed" }); }
  }
}

function setActiveDrawing(wrap) {
  if (activeDrawing === wrap) return;
  activeDrawing?.classList.remove("is-active");
  if (activeDrawing && activeDrawing !== wrap) activeDrawing._canvas?.clearSelection();
  activeDrawing = wrap;
  wrap?.classList.add("is-active");
  refreshDrawingButtons();
}

function refreshDrawingButtons() {
  const has = !!activeDrawing?._canvas?.selected().length;
  for (const b of ui.drawingOps || []) b.disabled = !has;
}

function moveBlock(node, dir) {
  if (!node) return;
  flushTyping();
  if (dir < 0 && node.previousElementSibling) node.previousElementSibling.before(node);
  else if (dir > 0 && node.nextElementSibling) node.nextElementSibling.after(node);
  else return;
  normalizeTop();
  node.scrollIntoView({ block: "nearest", behavior: smooth() });
  checkpoint("Move block");
}

function deleteBlock(node) {
  if (!node) return;
  flushTyping();
  if (node === selectedFigure) deselectFigure();
  if (node === activeDrawing) activeDrawing = null;
  const next = node.nextElementSibling || node.previousElementSibling;
  if (node._canvas) node._canvas.destroy();
  node.remove();
  normalizeTop();
  if (next && isTextBlock(next)) caretTo(next);
  checkpoint("Delete block");
}

function duplicateBlock(node) {
  if (!node) return;
  flushTyping();
  const b = serializeNode(node, new Set());
  if (!b) return;
  const copy = renderBlock({ ...JSON.parse(JSON.stringify(b)), id: uid("b") });
  node.after(copy);
  mountDrawings();
  checkpoint("Duplicate");
}

/* ================================================================== tables */
function cellAtCaret() {
  const sel = window.getSelection();
  let n = sel?.anchorNode;
  if (n && n.nodeType === 3) n = n.parentElement;
  const cell = n?.closest?.("td, th");
  return cell && page.contains(cell) ? cell : null;
}

function tableOp(op, cell = cellAtCaret()) {
  if (!cell) return;
  flushTyping();
  const wrap = cell.closest(".dc-table");
  const table = wrap.querySelector("table");
  const tr = cell.parentElement;
  const rows = [...table.querySelectorAll("tr")];
  const r = rows.indexOf(tr);
  const c = [...tr.children].indexOf(cell);
  const cols = Math.max(...rows.map((x) => x.children.length));
  const newCell = (header) => { const td = document.createElement(header ? "th" : "td"); td.contentEditable = "true"; td.append(document.createElement("br")); return td; };
  const header = wrap.dataset.header === "1";
  let focus = null;
  switch (op) {
    case "rowAbove": case "rowBelow": {
      if (rows.length >= 200) { hint("Tables can have up to 200 rows"); return; }
      const row = document.createElement("tr");
      for (let i = 0; i < cols; i += 1) row.append(newCell(false));
      if (op === "rowAbove" && !(header && r === 0)) tr.before(row); else tr.after(row);
      focus = row.children[Math.min(c, row.children.length - 1)];
      break;
    }
    case "colLeft": case "colRight": {
      if (cols >= 20) { hint("Tables can have up to 20 columns"); return; }
      rows.forEach((row, i) => {
        const ref = row.children[Math.min(c, row.children.length - 1)];
        const td = newCell(header && i === 0);
        if (op === "colLeft") ref.before(td); else ref.after(td);
        if (row === tr) focus = td;
      });
      break;
    }
    case "deleteRow":
      if (rows.length <= 1) { deleteBlock(wrap); return; }
      focus = (rows[r + 1] || rows[r - 1]).children[0];
      tr.remove();
      if (header && r === 0) { const first = table.querySelector("tr"); if (first) [...first.children].forEach((td) => swapCellTag(td, "th")); }
      break;
    case "deleteCol":
      if (cols <= 1) { deleteBlock(wrap); return; }
      rows.forEach((row) => row.children[c]?.remove());
      focus = tr.children[Math.max(0, c - 1)];
      break;
    case "header": {
      const on = !header;
      wrap.dataset.header = on ? "1" : "0";
      const first = table.querySelector("tr");
      [...first.children].forEach((td) => swapCellTag(td, on ? "th" : "td"));
      break;
    }
    case "delete": deleteBlock(wrap); return;
    default: return;
  }
  checkpoint("Table");
  if (focus) caretTo(focus);
}

function swapCellTag(td, tag) {
  if (td.tagName.toLowerCase() === tag) return td;
  const n = document.createElement(tag);
  n.contentEditable = "true";
  for (const k of Object.keys(td.dataset)) n.dataset[k] = td.dataset[k];
  if (td.style.backgroundColor) n.style.backgroundColor = td.style.backgroundColor;
  moveKids(td, n);
  td.replaceWith(n);
  return n;
}

function cellBackground(anchor) {
  const cell = cellAtCaret();
  if (!cell) { hint("Click into a table cell first"); return; }
  colorPicker(anchor, { value: cell.dataset.bg || null, theme: theme(), title: "Cell colour", onPick: (c) => {
    flushTyping();
    if (c) { cell.dataset.bg = c; cell.style.backgroundColor = resolveColor(c, theme(), c); } else { delete cell.dataset.bg; cell.style.backgroundColor = ""; }
    checkpoint("Cell colour");
  } });
}

function tableTab(cell, back) {
  const cells = [...cell.closest("table").querySelectorAll("th, td")];
  const i = cells.indexOf(cell);
  const next = cells[i + (back ? -1 : 1)];
  if (next) { caretTo(next); const r = document.createRange(); r.selectNodeContents(next); const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r); return; }
  if (!back) tableOp("rowBelow", cell);
}

/* ================================================================== images */
function selectFigure(fig) {
  if (selectedFigure === fig) return;
  deselectFigure();
  selectedFigure = fig;
  fig.classList.add("is-selected");
  const box = fig.querySelector(".dc-imgbox");
  for (const h of ["nw", "ne", "sw", "se", "rot"]) {
    const handle = el("span", { class: "dc-handle", title: h === "rot" ? "Rotate (Shift = 15° steps)" : "Resize" });
    handle.dataset.h = h;
    box.append(handle);
  }
  const bar = el("div", { class: "dc-figbar", role: "toolbar", "aria-label": "Image" });
  const add = (ic, title, fn, pressed = null) => {
    const b = el("button", { type: "button", title, "aria-label": title }, icon(ic, "size-4"));
    if (pressed !== null) b.setAttribute("aria-pressed", String(pressed));
    b.addEventListener("mousedown", (e) => e.preventDefault());
    b.addEventListener("click", (e) => { e.stopPropagation(); fn(); });
    bar.append(b);
  };
  const sep = () => bar.append(el("span", { class: "dc-figbar-sep" }));
  const al = fig.dataset.align;
  add("alignObjLeft", "Align left", () => figAlign("left"), al === "left");
  add("alignObjCenter", "Centre", () => figAlign("center"), al === "center");
  add("alignObjRight", "Align right", () => figAlign("right"), al === "right");
  sep();
  add("rotate", "Rotate 90°", () => figRotate(90));
  add("flipH", "Rotate -90°", () => figRotate(-90));
  add("crop", "Crop (Enter to finish)", () => startCrop(fig));
  add("refresh", "Reset size, rotation and crop", () => figReset());
  sep();
  add("image", "Replace image", () => figReplace());
  add("text", "Alternative text", () => figAlt());
  add("duplicate", "Duplicate", () => duplicateBlock(fig));
  add("backward", "Move down", () => moveBlock(fig, 1));
  add("forward", "Move up", () => moveBlock(fig, -1));
  add("trash", "Delete", () => deleteBlock(fig));
  fig.append(bar);
  fig.focus({ preventScroll: true });
  refreshToolbar();
}

function deselectFigure() {
  if (cropState) finishCrop(true);
  if (!selectedFigure) return;
  selectedFigure.classList.remove("is-selected");
  selectedFigure.querySelectorAll(".dc-handle, .dc-figbar").forEach((n) => n.remove());
  selectedFigure = null;
}

function figAlign(align) {
  const fig = selectedFigure;
  if (!fig) return;
  fig.dataset.align = align;
  checkpoint("Align image");
  deselectFigure();
  selectFigure(fig);
}
function figRotate(deg) {
  const fig = selectedFigure;
  if (!fig) return;
  const b = fig._block;
  b.rot = ((((b.rot || 0) + deg) % 360) + 540) % 360 - 180;
  layoutFigure(fig);
  checkpoint("Rotate image");
}
function figReset() {
  const fig = selectedFigure;
  if (!fig) return;
  const img = fig.querySelector("img");
  const b = fig._block;
  b.rot = 0;
  b.crop = { l: 0, t: 0, r: 0, b: 0 };
  if (img?.naturalWidth) { const w = Math.min(contentWidth(), img.naturalWidth); b.w = w; b.h = Math.round((w * img.naturalHeight) / img.naturalWidth); }
  layoutFigure(fig);
  checkpoint("Reset image");
}
async function figReplace() {
  const fig = selectedFigure;
  if (!fig) return;
  const pic = await pickImage({ title: "Replace image" });
  if (!pic) return;
  const b = fig._block;
  b.src = pic.url;
  if (pic.width && pic.height) b.h = Math.round((b.w * pic.height) / pic.width);
  b.crop = { l: 0, t: 0, r: 0, b: 0 };
  const img = fig.querySelector(".dc-imgclip img");
  img.src = pic.url;
  layoutFigure(fig);
  checkpoint("Replace image");
}
async function figAlt() {
  const fig = selectedFigure;
  if (!fig) return;
  const value = await promptDialog("Alternative text", { label: "Describe the picture for screen readers", value: fig._block.alt || "", okLabel: "Save" });
  if (value === null) return;
  fig._block.alt = value.slice(0, 1000);
  fig.querySelector("img").alt = fig._block.alt;
  checkpoint("Alt text");
}

function startFigureDrag(e, fig, mode) {
  e.preventDefault();
  e.stopPropagation();
  const b = fig._block;
  const box = fig.querySelector(".dc-imgbox");
  const rect = box.getBoundingClientRect();
  const start = { x: e.clientX, y: e.clientY, w: clamp(b.w, 24, contentWidth()), h: b.h * (clamp(b.w, 24, contentWidth()) / b.w), rot: b.rot || 0 };
  const cx = rect.left + rect.width / 2; const cy = rect.top + rect.height / 2;
  const centered = fig.dataset.align === "center";
  const move = (ev) => {
    if (mode === "rot") {
      let ang = (Math.atan2(ev.clientY - cy, ev.clientX - cx) * 180) / Math.PI + 90;
      if (ev.shiftKey) ang = Math.round(ang / 15) * 15;
      b.rot = Math.round(((((ang % 360) + 540) % 360) - 180) * 10) / 10;
    } else {
      const sign = mode.includes("w") ? -1 : 1;
      const dx = (ev.clientX - start.x) * sign * (centered ? 2 : 1);
      const w = clamp(start.w + dx, 24, contentWidth());
      b.w = Math.round(w);
      b.h = Math.max(8, Math.round((w * start.h) / start.w));
    }
    layoutFigure(fig);
  };
  const up = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", up);
    checkpoint(mode === "rot" ? "Rotate image" : "Resize image");
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
}

/** Drag a selected picture to another place in the document. */
function startFigureMove(e, fig) {
  const start = { x: e.clientX, y: e.clientY };
  let indicator = null;
  let target = null;
  const move = (ev) => {
    if (!indicator && Math.hypot(ev.clientX - start.x, ev.clientY - start.y) < 6) return;
    if (!indicator) { indicator = el("div", { class: "dc-drop-line" }); paper.append(indicator); fig.classList.add("is-moving"); }
    const hit = document.elementsFromPoint(ev.clientX, ev.clientY).map((n) => topOf(n)).find((n) => n && n !== fig);
    if (!hit) return;
    const r = hit.getBoundingClientRect();
    const before = ev.clientY < r.top + r.height / 2;
    target = { node: hit, before };
    const pr = paper.getBoundingClientRect();
    indicator.style.top = `${(before ? r.top : r.bottom) - pr.top - 2}px`;
  };
  const up = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", up);
    fig.classList.remove("is-moving");
    indicator?.remove();
    if (target && indicator) {
      if (target.before) target.node.before(fig); else target.node.after(fig);
      normalizeTop();
      checkpoint("Move image");
      fig.scrollIntoView({ block: "nearest", behavior: smooth() });
    }
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
}

function startCrop(fig) {
  if (cropState) finishCrop(true);
  const b = fig._block;
  const box = fig.querySelector(".dc-imgbox");
  const crop = { l: 0, t: 0, r: 0, b: 0, ...(b.crop || {}) };
  const dispW = parseFloat(box.style.width) || b.w;
  const dispH = parseFloat(box.style.height) || b.h;
  let fullW = dispW / Math.max(0.05, 1 - crop.l - crop.r);
  let fullH = dispH / Math.max(0.05, 1 - crop.t - crop.b);
  const fit = Math.min(1, contentWidth() / fullW);
  fullW *= fit;
  fullH *= fit;
  const saved = { box: [box.style.width, box.style.height, box.style.transform], crop: { ...crop } };
  box.style.width = `${fullW}px`;
  box.style.height = `${fullH}px`;
  box.style.transform = "";
  const clip = box.querySelector(".dc-imgclip");
  clip.style.visibility = "hidden";
  const full = el("div", { class: "dc-crop-full" }, el("img", { src: b.src, alt: "" }));
  const rect = el("div", { class: "dc-crop-rect" });
  const inner = el("img", { src: b.src, alt: "" });
  rect.append(inner);
  for (const c of ["l", "r", "t", "b"]) { const h = el("span", { class: "dc-crop-h" }); h.dataset.c = c; rect.append(h); }
  full.append(rect);
  box.append(full);
  const draw = () => {
    rect.style.left = `${crop.l * fullW}px`;
    rect.style.top = `${crop.t * fullH}px`;
    rect.style.width = `${(1 - crop.l - crop.r) * fullW}px`;
    rect.style.height = `${(1 - crop.t - crop.b) * fullH}px`;
    inner.style.width = `${fullW}px`;
    inner.style.height = `${fullH}px`;
    inner.style.left = `${-crop.l * fullW}px`;
    inner.style.top = `${-crop.t * fullH}px`;
  };
  draw();
  rect.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const which = e.target.closest(".dc-crop-h")?.dataset.c || "move";
    const sx = e.clientX; const sy = e.clientY;
    const c0 = { ...crop };
    const mv = (ev) => {
      const dx = (ev.clientX - sx) / fullW; const dy = (ev.clientY - sy) / fullH;
      if (which === "l") crop.l = clamp(c0.l + dx, 0, 0.95 - crop.r);
      else if (which === "r") crop.r = clamp(c0.r - dx, 0, 0.95 - crop.l);
      else if (which === "t") crop.t = clamp(c0.t + dy, 0, 0.95 - crop.b);
      else if (which === "b") crop.b = clamp(c0.b - dy, 0, 0.95 - crop.t);
      else {
        const wFrac = 1 - c0.l - c0.r; const hFrac = 1 - c0.t - c0.b;
        crop.l = clamp(c0.l + dx, 0, 1 - wFrac); crop.r = 1 - wFrac - crop.l;
        crop.t = clamp(c0.t + dy, 0, 1 - hFrac); crop.b = 1 - hFrac - crop.t;
      }
      draw();
    };
    const upc = () => { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", upc); };
    window.addEventListener("pointermove", mv);
    window.addEventListener("pointerup", upc);
  });
  cropState = { fig, box, full, clip, crop, saved, fullW, fullH };
  hint("Drag the edges to crop - Enter to finish, Esc to cancel");
}

function finishCrop(apply = true) {
  const st = cropState;
  if (!st) return;
  cropState = null;
  st.full.remove();
  st.clip.style.visibility = "";
  const b = st.fig._block;
  if (apply) {
    const c = st.crop;
    b.crop = { l: c.l, t: c.t, r: c.r, b: c.b };
    b.w = Math.max(24, Math.round(st.fullW * (1 - c.l - c.r)));
    b.h = Math.max(8, Math.round(st.fullH * (1 - c.t - c.b)));
    layoutFigure(st.fig);
    checkpoint("Crop image");
  } else {
    [st.box.style.width, st.box.style.height, st.box.style.transform] = st.saved.box;
    layoutFigure(st.fig);
  }
}

/* ================================================================== paste & drop */
function runsLine(text) { return text ? [{ t: text }] : []; }

function blocksFromText(text) {
  const blocks = [];
  let list = null;
  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    const line = raw.replace(/\t/g, "    ");
    const bullet = /^\s*[-*•]\s+(.*)$/.exec(line);
    const num = /^\s*\d+[.)]\s+(.*)$/.exec(line);
    const head = /^(#{1,3})\s+(.*)$/.exec(line);
    if (bullet || num) {
      const ordered = !!num;
      if (!list || list.ordered !== ordered) { list = { id: uid("b"), type: "list", ordered, items: [] }; blocks.push(list); }
      list.items.push({ runs: runsLine((bullet || num)[1]), level: Math.min(4, Math.floor((line.length - line.trimStart().length) / 2)) });
      continue;
    }
    list = null;
    if (head) blocks.push({ id: uid("b"), type: "heading", level: head[1].length, runs: runsLine(head[2]) });
    else if (line.trim()) blocks.push({ id: uid("b"), type: "paragraph", runs: runsLine(line) });
  }
  return blocks;
}

function blocksFromHtml(html) {
  const parsed = new DOMParser().parseFromString(html, "text/html");
  const blocks = [];
  let loose = null;
  const flush = () => { if (loose) { const runs = readRuns(loose); if (runs.length) blocks.push({ id: uid("b"), type: "paragraph", runs: capRuns(runs) }); loose = null; } };
  const listItems = (listNode, level, out) => {
    for (const li of listNode.children) {
      if (li.tagName !== "LI") continue;
      const clone = li.cloneNode(true);
      clone.querySelectorAll("ul, ol").forEach((x) => x.remove());
      out.push({ runs: capRuns(readRuns(clone)), level: Math.min(4, level) });
      li.querySelectorAll(":scope > ul, :scope > ol").forEach((sub) => listItems(sub, level + 1, out));
    }
  };
  const visit = (node) => {
    for (const c of [...node.childNodes]) {
      if (blocks.length > 400) return;
      if (c.nodeType === 3) { if (c.nodeValue.trim()) { loose ??= document.createElement("div"); loose.append(c.cloneNode()); } continue; }
      if (c.nodeType !== 1 || /^(SCRIPT|STYLE|META|LINK|TEMPLATE|NOSCRIPT|IFRAME|OBJECT|SVG)$/.test(c.tagName)) continue;
      const tag = c.tagName;
      if (/^H[1-6]$/.test(tag)) { flush(); blocks.push({ id: uid("b"), type: "heading", level: Math.min(3, Number(tag[1])), runs: capRuns(readRuns(c)) }); } else if (tag === "P" || tag === "PRE") { flush(); const runs = capRuns(readRuns(c)); if (runs.length) blocks.push({ id: uid("b"), type: "paragraph", runs }); } else if (tag === "BLOCKQUOTE") { flush(); blocks.push({ id: uid("b"), type: "quote", runs: capRuns(readRuns(c)) }); } else if (tag === "UL" || tag === "OL") {
        flush();
        const items = [];
        listItems(c, 0, items);
        if (items.length) blocks.push({ id: uid("b"), type: "list", ordered: tag === "OL", items });
      } else if (tag === "TABLE") {
        flush();
        const rows = [...c.querySelectorAll("tr")].slice(0, 200).map((tr) => [...tr.children].filter((x) => /^(TD|TH)$/.test(x.tagName)).slice(0, 20).map((td) => ({ runs: capRuns(readRuns(td)) }))).filter((r) => r.length);
        if (rows.length) {
          const width = Math.max(...rows.map((r) => r.length));
          rows.forEach((r) => { while (r.length < width) r.push({ runs: [] }); });
          blocks.push({ id: uid("b"), type: "table", header: !!c.querySelector("th"), rows });
        }
      } else if (tag === "HR") { flush(); blocks.push({ id: uid("b"), type: "divider" }); } else if (tag === "IMG") {
        const src = c.getAttribute("src") || "";
        if (/^\/api\/office\/media\/\d+$/.test(src)) { flush(); blocks.push({ id: uid("b"), type: "image", src, w: Math.min(contentWidth(), Number(c.getAttribute("width")) || 480), h: Number(c.getAttribute("height")) || 300, rot: 0, crop: { l: 0, t: 0, r: 0, b: 0 }, align: "center", caption: "", alt: c.getAttribute("alt") || "" }); }
      } else if (tag === "BR") { if (loose) loose.append(document.createElement("br")); } else if (/^(DIV|SECTION|ARTICLE|MAIN|BODY|HEADER|FOOTER|ASIDE|NAV|FIGURE|CENTER)$/.test(tag)) { flush(); visit(c); flush(); } else { loose ??= document.createElement("div"); loose.append(c.cloneNode(true)); }
    }
  };
  visit(parsed.body);
  flush();
  return blocks;
}

function onPaste(e) {
  if (e.target.closest?.(".cv-root")) return;
  const files = [...(e.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); files.slice(0, 10).forEach((f) => insertUploaded(f)); return; }
  if (e.target.closest?.("td, th, .dc-caption")) { pastePlain(e); onTyping(); return; }
  const html = e.clipboardData?.getData("text/html") || "";
  const text = e.clipboardData?.getData("text/plain") || "";
  const blocks = html ? blocksFromHtml(html) : blocksFromText(text);
  const simple = blocks.length <= 1 && (!blocks[0] || blocks[0].type === "paragraph");
  e.preventDefault();
  if (simple) {
    if (blocks[0] && html) {
      const frag = runsToFragment(blocks[0].runs, { theme: theme() });
      const sel = window.getSelection();
      if (sel.rangeCount) {
        const r = sel.getRangeAt(0);
        r.deleteContents();
        const last = frag.lastChild;
        r.insertNode(frag);
        if (last) { r.setStartAfter(last); r.collapse(true); sel.removeAllRanges(); sel.addRange(r); }
      }
    } else document.execCommand("insertText", false, text.replace(/\r\n?/g, " "));
    onTyping();
    return;
  }
  insertNodes(blocks.map(renderBlock));
  checkpoint("Paste");
}

/* ================================================================== find & replace */
function toggleFind(replace = false) {
  if (!findBar) buildFind();
  findBar.classList.toggle("hidden", false);
  findBar._replace.classList.toggle("hidden", !replace && !findBar._replace.value);
  const sel = window.getSelection()?.toString();
  if (sel && sel.length < 80) findBar._find.value = sel;
  findBar._find.focus();
  findBar._find.select();
  countMatches();
}

function matchesIn(q) {
  const out = [];
  if (!q) return out;
  const low = q.toLowerCase();
  const walker = document.createTreeWalker(page, NodeFilter.SHOW_TEXT, { acceptNode: (n) => (n.parentElement?.closest(".cv-root, .dc-figbar") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT) });
  let n;
  while ((n = walker.nextNode()) && out.length < 5000) {
    const t = n.nodeValue.toLowerCase();
    let i = t.indexOf(low);
    while (i >= 0) { out.push([n, i]); i = t.indexOf(low, i + low.length); }
  }
  return out;
}
let findIndex = -1;
function countMatches() {
  const m = matchesIn(findBar._find.value);
  findBar._count.textContent = m.length ? `${Math.max(0, findIndex) + 1} of ${m.length}` : "no matches";
  return m;
}
function findNext(dir = 1) {
  const q = findBar._find.value;
  const m = matchesIn(q);
  if (!m.length) { findBar._count.textContent = "no matches"; return; }
  findIndex = (findIndex + dir + m.length) % m.length;
  const [node, i] = m[findIndex];
  const host = node.parentElement.closest("[contenteditable='true']") || page;
  host.focus({ preventScroll: true });
  const r = document.createRange();
  r.setStart(node, i);
  r.setEnd(node, i + q.length);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
  node.parentElement.scrollIntoView({ block: "center", behavior: smooth() });
  findBar._count.textContent = `${findIndex + 1} of ${m.length}`;
}
function replaceOne() {
  const q = findBar._find.value;
  const sel = window.getSelection();
  if (q && sel.toString().toLowerCase() === q.toLowerCase()) {
    flushTyping();
    document.execCommand("insertText", false, findBar._replace.value);
    checkpoint("Replace");
  }
  findNext(1);
}
function replaceEvery() {
  const q = findBar._find.value;
  if (!q) return;
  const content = serialize();
  const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
  let count = 0;
  const fix = (runs) => (runs || []).forEach((r) => { r.t = r.t.replace(re, () => { count += 1; return findBar._replace.value; }); });
  for (const b of content.blocks) {
    if (b.runs) fix(b.runs);
    if (b.items) b.items.forEach((it) => fix(it.runs));
    if (b.rows) b.rows.forEach((row) => row.forEach((c) => fix(c.runs)));
    if (b.type === "image" && b.caption) b.caption = b.caption.replace(re, () => { count += 1; return findBar._replace.value; });
  }
  if (!count) { hint("No matches"); return; }
  if (replaceAll(content, "Replace all")) saver.markDirty();
  hint(`${count} replaced`);
  countMatches();
}
function buildFind() {
  const find = el("input", { title: "The text to look for", placeholder: "Find", "aria-label": "Find" });
  const rep = el("input", { title: "The text to put in its place", placeholder: "Replace with", "aria-label": "Replace with", class: "hidden" });
  const count = el("span", { class: "dc-find-count", text: "" });
  const btn = (ic, title, fn) => { const b = tbtn(ic, title, fn); return b; };
  findBar = el("div", { class: "dc-find hidden", role: "search" }, find, count,
    btn("backward", "Previous (Shift+Enter)", () => findNext(-1)), btn("forward", "Next (Enter)", () => findNext(1)),
    btn("refresh", "Show replace", () => { rep.classList.toggle("hidden"); rep.focus(); }), rep,
    el("button", { title: "Replace this one and go to the next", type: "button", class: "btn btn-xs", text: "Replace" }), el("button", { title: "Replace every match in the document", type: "button", class: "btn btn-xs", text: "Replace all" }),
    btn("close", "Close (Esc)", () => { findBar.classList.add("hidden"); page.focus({ preventScroll: true }); }));
  const [rOne, rAll] = findBar.querySelectorAll(".btn");
  rOne.addEventListener("click", replaceOne);
  rAll.addEventListener("click", replaceEvery);
  find.addEventListener("input", () => { findIndex = -1; countMatches(); });
  find.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); findNext(e.shiftKey ? -1 : 1); }
    if (e.key === "Escape") { e.preventDefault(); findBar.classList.add("hidden"); page.focus({ preventScroll: true }); }
  });
  rep.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); replaceOne(); } if (e.key === "Escape") findBar.classList.add("hidden"); });
  findBar._find = find;
  findBar._replace = rep;
  findBar._count = count;
  $(".dc-body", shell).append(findBar);
}

/* ================================================================== stats, outline, toolbar state */
let derivedTimer = null;
function scheduleDerived() { clearTimeout(derivedTimer); derivedTimer = setTimeout(refreshDerived, 400); }
function refreshDerived() {
  const text = page.innerText || "";
  const words = (text.match(/\S+/g) || []).length;
  const pages = Math.max(1, Math.ceil(paper.scrollHeight / pageSize()[1]));
  statsNode.textContent = `${words.toLocaleString()} words · ${text.replace(/\s/g, "").length.toLocaleString()} characters · ~${pages} page${pages > 1 ? "s" : ""}`;
  if (!outlineNode.classList.contains("hidden")) buildOutline();
}
function buildOutline() {
  const items = [...page.querySelectorAll(":scope > h1, :scope > h2, :scope > h3")];
  const list = outlineNode.querySelector(".dc-outline-list");
  list.replaceChildren(...(items.length ? items.map((h) => {
    const b = el("button", { title: "Jump to this heading", type: "button", class: "dc-outline-item", text: h.textContent.trim() || "(empty heading)" });
    b.dataset.level = h.tagName[1];
    b.addEventListener("click", () => { h.scrollIntoView({ block: "start", behavior: smooth() }); caretTo(h, true); });
    return b;
  }) : [el("div", { class: "dc-outline-empty", text: "Headings appear here." })]));
}

let tbFrame = 0;
function refreshToolbar() {
  cancelAnimationFrame(tbFrame);
  tbFrame = requestAnimationFrame(() => {
    if (!ui.bold) return;
    const sel = window.getSelection();
    const inPage = sel?.rangeCount && page.contains(sel.anchorNode);
    const f = inPage ? currentFormat() : {};
    setPressed(ui.bold, !!f.b);
    setPressed(ui.italic, !!f.i);
    setPressed(ui.underline, !!f.u);
    setPressed(ui.strike, !!f.s);
    const top = inPage ? topOf(sel.anchorNode) : null;
    const tag = top?.tagName;
    ui.style.value = tag === "H1" ? "h1" : tag === "H2" ? "h2" : tag === "H3" ? "h3" : tag === "BLOCKQUOTE" ? "quote" : "p";
    const align = top?.dataset?.align || "left";
    for (const [k, b] of Object.entries(ui.align)) setPressed(b, k === align);
    setPressed(ui.ul, tag === "UL");
    setPressed(ui.ol, tag === "OL");
    if (f.size && document.activeElement !== ui.size) ui.size.value = SIZES.includes(f.size) ? String(f.size) : "";
  });
}

/* ================================================================== menus */
function exportMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  contextMenu(r.left, r.bottom + 4, [
    { title: "Download" },
    { label: "Word document (.docx)", icon: "download", action: () => saveThen(() => download(officeApi.exportUrl(FILE_ID, "docx"))) },
    { label: "Markdown (.md)", icon: "download", action: () => saveThen(() => download(officeApi.exportUrl(FILE_ID, "md"))) },
    { label: "Plain text (.txt)", icon: "download", action: () => saveThen(() => download(officeApi.exportUrl(FILE_ID, "txt"))) },
    { label: "Elvin document (.edoc)", icon: "download", action: () => saveThen(() => download(officeApi.exportUrl(FILE_ID, "edoc"))) },
    { sep: true },
    { label: "Print / Save as PDF", icon: "doc", shortcut: "Ctrl+P", action: () => window.print() },
    { label: "Save a Word copy in the workspace", icon: "save", action: () => saveThen(async () => {
      try { const res = await api.post(`/api/office/files/${FILE_ID}/export`, { format: "docx" }); toast(`Saved ${res.path}`, { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
    }) },
  ]);
}
async function saveThen(fn) { flushTyping(); if (saver.dirty) await saver.saveNow({ note: "saved before export" }); fn(); }

function imageMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  contextMenu(r.left, r.bottom + 4, [
    { label: "From the workspace / upload…", icon: "image", action: () => insertImageFrom("pick") },
    { label: fluxAvailable() ? "Generate with FLUX…" : `FLUX unavailable - ${PAGE.fluxReason || "not installed"}`, icon: "sparkles", disabled: !fluxAvailable(), action: () => insertImageFrom("flux") },
  ]);
}

function shapesMenu(anchor) {
  const grid = el("div", { class: "dc-shapes" });
  for (const s of META.shapes || []) {
    const b = el("button", { type: "button", title: s, "aria-label": s }, icon(s, "size-5"));
    b.addEventListener("click", () => { closePopover(); addShape(s); });
    grid.append(b);
  }
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: activeDrawing ? "Add a shape to the drawing" : "Add a shape (creates a drawing)" }), grid));
}

function pageSetup(anchor) {
  const themes = el("div", { class: "o-chipbar" });
  for (const [key, t] of Object.entries(META.doc_themes || {})) {
    const dot = el("span", { class: "dc-theme-dot" });
    dot.style.background = t.title;
    const chip = el("button", { title: `Use the ${t.label || key} colours and fonts`, type: "button", class: "o-chip" }, dot, t.label || key);
    chip.setAttribute("aria-pressed", String(doc.theme === key));
    chip.addEventListener("click", () => { closePopover(); setDoc({ theme: key }, "Theme"); });
    themes.append(chip);
  }
  const sizes = el("div", { class: "o-chipbar" });
  for (const s of Object.keys(META.page_sizes || { A4: 1, Letter: 1 })) {
    const chip = el("button", { title: "The paper size of the pages", type: "button", class: "o-chip", text: s });
    chip.setAttribute("aria-pressed", String(doc.page.size === s));
    chip.addEventListener("click", () => { closePopover(); setDoc({ page: { ...doc.page, size: s } }, "Page size"); });
    sizes.append(chip);
  }
  const margins = el("div", { class: "o-chipbar" });
  for (const [label, m] of [["Narrow", 48], ["Normal", 72], ["Wide", 108]]) {
    const chip = el("button", { title: "The space around the text", type: "button", class: "o-chip", text: label });
    chip.setAttribute("aria-pressed", String(margin() === m));
    chip.addEventListener("click", () => { closePopover(); setDoc({ page: { ...doc.page, margin: m } }, "Margins"); });
    margins.append(chip);
  }
  const paperBtn = el("button", { title: "Choose the colour of the paper", type: "button", class: "o-chip" }, icon("palette", "size-4"), "Page colour");
  paperBtn.addEventListener("click", () => colorPicker(paperBtn, { value: doc.bg.color, theme: theme(), title: "Page colour", onPick: (c) => setDoc({ bg: { ...doc.bg, color: c } }, "Page colour") }));
  const pick = el("button", { title: "Put a picture behind the text", type: "button", class: "o-chip" }, icon("image", "size-4"), "Background picture");
  pick.addEventListener("click", async () => { closePopover(); const p = await pickImage({ title: "Page background" }); if (p) setDoc({ bg: { ...doc.bg, image: p.url } }, "Background"); });
  const fluxBtn = el("button", { title: "Let FLUX make a background picture", type: "button", class: "o-chip" }, icon("sparkles", "size-4"), "FLUX background");
  fluxBtn.addEventListener("click", async () => { closePopover(); const p = await generateFlux({ aspect: "a4", purpose: "background", container: shell }); if (p) setDoc({ bg: { ...doc.bg, image: p.url } }, "Background"); });
  const clear = el("button", { title: "Plain paper again", type: "button", class: "o-chip", text: "No background" });
  clear.addEventListener("click", () => { closePopover(); setDoc({ bg: { ...doc.bg, image: null, color: null } }, "Background"); });
  const opacity = el("input", { title: "How strong the background picture shows", type: "range", min: "0", max: "100", value: String(Math.round((doc.bg.opacity ?? 0.18) * 100)), "aria-label": "Background picture strength" });
  opacity.addEventListener("input", () => { doc.bg.opacity = Number(opacity.value) / 100; applyPaper(); });
  opacity.addEventListener("change", () => checkpoint("Background strength"));
  popover(anchor, el("div", { class: "dc-setup" },
    el("div", {}, el("div", { class: "o-pop-title", text: "Theme (heading colours and fonts)" }), themes),
    el("div", {}, el("div", { class: "o-pop-title", text: "Page size" }), sizes),
    el("div", {}, el("div", { class: "o-pop-title", text: "Margins" }), margins),
    el("div", {}, el("div", { class: "o-pop-title", text: "Background" }), el("div", { class: "o-chipbar" }, paperBtn, pick, fluxGate(fluxBtn), clear),
      el("label", { class: "o-pop-sub flex items-center gap-2" }, "Picture strength", opacity))));
}

function setDoc(patch, label) {
  const content = serialize();
  Object.assign(content, patch);
  if (replaceAll(content, label)) saver.markDirty();
}

function contextFor(e) {
  const fig = e.target.closest(".dc-figure");
  const cell = e.target.closest("td, th");
  const top = topOf(e.target);
  if (fig) {
    selectFigure(fig);
    return [
      { label: "Crop", icon: "crop", action: () => startCrop(fig) },
      { label: "Rotate 90°", icon: "rotate", action: () => figRotate(90) },
      { label: "Replace image…", icon: "image", action: () => figReplace() },
      { label: "Alternative text…", icon: "text", action: () => figAlt() },
      { sep: true },
      { label: "Duplicate", icon: "duplicate", action: () => duplicateBlock(fig) },
      { label: "Move up", icon: "forward", shortcut: "Alt+↑", action: () => moveBlock(fig, -1) },
      { label: "Move down", icon: "backward", shortcut: "Alt+↓", action: () => moveBlock(fig, 1) },
      { label: "Paragraph below", icon: "plus", action: () => { const p = textInto(makeText("p"), []); fig.after(p); caretTo(p); checkpoint("Insert"); } },
      { sep: true },
      { label: "Delete image", icon: "trash", danger: true, action: () => deleteBlock(fig) },
    ];
  }
  if (cell) {
    return [
      { title: "Table" },
      { label: "Row above", icon: "rowAbove", action: () => tableOp("rowAbove", cell) },
      { label: "Row below", icon: "rowBelow", action: () => tableOp("rowBelow", cell) },
      { label: "Column left", icon: "colLeft", action: () => tableOp("colLeft", cell) },
      { label: "Column right", icon: "colRight", action: () => tableOp("colRight", cell) },
      { sep: true },
      { label: "Header row on/off", icon: "freeze", action: () => tableOp("header", cell) },
      { label: "Cell colour…", icon: "fill", action: () => cellBackground(cell) },
      { sep: true },
      { label: "Delete row", icon: "rowDelete", action: () => tableOp("deleteRow", cell) },
      { label: "Delete column", icon: "colDelete", action: () => tableOp("deleteCol", cell) },
      { label: "Delete table", icon: "trash", danger: true, action: () => tableOp("delete", cell) },
    ];
  }
  const hasSel = !window.getSelection().isCollapsed;
  return [
    { label: "Cut", icon: "cut", shortcut: "Ctrl+X", disabled: !hasSel, action: () => { restoreRange(); document.execCommand("cut"); onTyping(); } },
    { label: "Copy", icon: "copy", shortcut: "Ctrl+C", disabled: !hasSel, action: () => { restoreRange(); document.execCommand("copy"); } },
    { label: "Paste as plain text", icon: "paste", disabled: !navigator.clipboard?.readText, action: async () => {
      try { const t = await navigator.clipboard.readText(); restoreRange(); document.execCommand("insertText", false, t); onTyping(); } catch { toast("Use Ctrl+V to paste (the browser blocked clipboard access).", { level: "info" }); }
    } },
    { sep: true },
    { label: "Normal text", icon: "text", shortcut: "Ctrl+Alt+0", action: () => setBlockType("p") },
    { label: "Heading 1", icon: "heading", shortcut: "Ctrl+Alt+1", action: () => setBlockType("h1") },
    { label: "Heading 2", icon: "heading", shortcut: "Ctrl+Alt+2", action: () => setBlockType("h2") },
    { label: "Quote", icon: "quote", action: () => setBlockType("quote") },
    { label: "Bullet list", icon: "listBullet", shortcut: "Ctrl+Shift+8", action: () => toggleList(false) },
    { sep: true },
    { label: "Insert table", icon: "table", action: () => insertTable(3, 3) },
    { label: "Insert image…", icon: "image", action: () => insertImageFrom("pick") },
    { label: "Insert drawing", icon: "drawing", action: () => insertDrawing() },
    { label: "Page break", icon: "pagebreak", shortcut: "Ctrl+Enter", action: () => insertBlock({ id: uid("b"), type: "pagebreak" }, "Page break") },
    { sep: true },
    { label: "Move block up", icon: "forward", shortcut: "Alt+↑", disabled: !top, action: () => moveBlock(top, -1) },
    { label: "Move block down", icon: "backward", shortcut: "Alt+↓", disabled: !top, action: () => moveBlock(top, 1) },
    { label: "Delete block", icon: "trash", danger: true, disabled: !top, action: () => deleteBlock(top) },
  ];
}

const SHORTCUTS = [
  { title: "Text", items: [["Ctrl+B", "Bold (nothing selected: for the text you type next)"], ["Ctrl+I", "Italic"], ["Ctrl+U", "Underline"], ["Ctrl+Shift+X", "Strikethrough"], ["Ctrl+K", "Link"], ["Ctrl+\\", "Clear formatting"]] },
  { title: "Paragraphs", items: [["Ctrl+Alt+0", "Normal text"], ["Ctrl+Alt+1 / Ctrl+Alt+2 / Ctrl+Alt+3", "Heading 1-3"], ["Ctrl+Shift+8", "Bullet list"], ["Ctrl+Shift+7", "Numbered list"], ["Tab / Shift+Tab", "Indent / outdent (lists), next cell (tables)"], ["Ctrl+Enter", "Page break"], ["Alt+↑ / Alt+↓", "Move the block up / down"]] },
    { title: "Tables", items: [["Alt+Shift+T", "Insert a table"], ["Alt+Shift+↑ / Alt+Shift+↓", "Insert a row above / below"], ["Alt+Shift+← / Alt+Shift+→", "Insert a column left / right"], ["Alt+Shift+Delete", "Delete the row"], ["Alt+Shift+Backspace", "Delete the column"]] },
  { title: "Document", items: [["Ctrl+Z", "Undo"], ["Ctrl+Y / Ctrl+Shift+Z", "Redo"], ["Ctrl+S", "Save a version now"], ["Ctrl+F", "Find"], ["Ctrl+H", "Find and replace"], ["Ctrl+P", "Print / save as PDF"], ["F5", "Presentation / reading mode"]] },
  { title: "Pictures & drawings", items: [["Click", "Select a picture (handles: resize, rotate)"], ["Enter", "Crop mode on a selected picture / finish"], ["Delete", "Delete the selected picture"], ["Drag", "Move a picture to another place"], ["Double-click", "Edit text in a drawing shape"], ["Ctrl+[ / Ctrl+]", "Send backward / bring forward (drawings)"]] },
];

/* ================================================================== keyboard */
function onKey(e) {
  if (document.querySelector(".dialog-backdrop")) return;
  const combo = [(e.ctrlKey || e.metaKey) ? "ctrl" : "", e.altKey ? "alt" : "", e.shiftKey ? "shift" : "", (e.key || "").toLowerCase()].filter(Boolean).join("+");
  const inCanvas = !!e.target.closest?.(".cv-root");
  const canvasTyping = inCanvas && e.target.isContentEditable;
  const inField = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName || "");
  if (combo === "ctrl+s") { e.preventDefault(); flushTyping(); saver.saveNow({ note: "saved" }).then((ok) => ok && hint(`Saved as version ${saver.version}`)); return; }
  if (inField) return;
  if (cropState && (e.key === "Enter" || e.key === "Escape")) { e.preventDefault(); finishCrop(e.key === "Enter"); return; }
  if ((combo === "ctrl+z") && !canvasTyping) { e.preventDefault(); undo(); return; }
  if ((combo === "ctrl+y" || combo === "ctrl+shift+z") && !canvasTyping) { e.preventDefault(); redo(); return; }
  if (combo === "f5") { e.preventDefault(); saveThen(() => { location.href = PAGE.presentUrl || `/office/doc/${FILE_ID}/present`; }); return; }
  if (combo === "ctrl+f" || combo === "ctrl+h") { e.preventDefault(); toggleFind(combo === "ctrl+h"); return; }
  if (inCanvas) return;
  if (selectedFigure && document.activeElement === selectedFigure) {
    if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); deleteBlock(selectedFigure); return; }
    if (e.key === "Enter") { e.preventDefault(); startCrop(selectedFigure); return; }
    if (e.key === "Escape") { e.preventDefault(); const f = selectedFigure; deselectFigure(); const n = ensureTextAfter(f); caretTo(n); return; }
    if (combo === "alt+arrowup" || combo === "alt+arrowdown") { e.preventDefault(); moveBlock(selectedFigure, combo.endsWith("up") ? -1 : 1); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowRight") { e.preventDefault(); const f = selectedFigure; deselectFigure(); caretTo(ensureTextAfter(f)); return; }
    if (e.key === "ArrowUp" || e.key === "ArrowLeft") { e.preventDefault(); const f = selectedFigure; deselectFigure(); const p = f.previousElementSibling; if (p) caretTo(p, true); return; }
  }
  const inPage = page.contains(e.target);
  if (!inPage) {
    if (e.key === "?" && !e.target.isContentEditable) { e.preventDefault(); shortcutsHelp("Document shortcuts", SHORTCUTS); }
    return;
  }
  const inCell = (op) => () => { const cell = cellAtCaret(); if (cell) tableOp(op, cell); else hint("Place the cursor in a table cell first (Alt+Shift+T inserts a table)"); };
  const map = {
    "ctrl+b": () => inline("bold"), "ctrl+i": () => inline("italic"), "ctrl+u": () => inline("underline"), "ctrl+shift+x": () => inline("strikeThrough"),
    "ctrl+\\": () => inline("clear"), "ctrl+k": () => insertLink(),
    "ctrl+alt+0": () => setBlockType("p"), "ctrl+alt+1": () => setBlockType("h1"), "ctrl+alt+2": () => setBlockType("h2"), "ctrl+alt+3": () => setBlockType("h3"),
    "ctrl+shift+8": () => toggleList(false), "ctrl+shift+*": () => toggleList(false), "ctrl+shift+7": () => toggleList(true), "ctrl+shift+&": () => toggleList(true),
    "ctrl+enter": () => insertBlock({ id: uid("b"), type: "pagebreak" }, "Page break"),
    "alt+arrowup": () => moveBlock(currentTop(), -1), "alt+arrowdown": () => moveBlock(currentTop(), 1),
    // NEURONYX table keys: Alt+Shift+T insert a table, Alt+Shift+arrows add rows / columns, Alt+Shift+Del / Backspace delete
    "alt+shift+t": () => insertTable(3, 3),
    "alt+shift+arrowup": inCell("rowAbove"), "alt+shift+arrowdown": inCell("rowBelow"),
    "alt+shift+arrowleft": inCell("colLeft"), "alt+shift+arrowright": inCell("colRight"),
    "alt+shift+delete": inCell("deleteRow"), "alt+shift+backspace": inCell("deleteCol"),
  };
  if (map[combo]) { e.preventDefault(); map[combo](); return; }
  if (e.key === "Tab") {
    const cell = cellAtCaret();
    e.preventDefault();
    if (cell) { tableTab(cell, e.shiftKey); return; }
    indent(e.shiftKey ? -1 : 1);
    return;
  }
  if (e.key === "Enter" && e.target.closest?.(".dc-caption")) { e.preventDefault(); return; }
  if (e.key === "Enter" && !e.shiftKey) flushTyping();
}

/* ================================================================== UI */
function buildUI() {
  shell.replaceChildren();
  // top bar
  titleInput = el("input", { class: "o-title-input", maxlength: "200", "aria-label": "Document title", value: "" });
  statusPill = el("span", { class: "o-status-pill", text: "Loading…" });
  const presentBtn = tbtn("present", "Present / reading mode (F5)", () => saveThen(() => { location.href = PAGE.presentUrl || `/office/doc/${FILE_ID}/present`; }), { label: "Present" });
  const exportBtn = tbtn("download", "Download / export", (e, b) => exportMenu(b), { label: "Export" });
  const versionsBtn = tbtn("history", "Version history", () => { flushTyping(); versionsDialog(saver, { onRestore: (content, no) => { if (replaceAll(content, `Restore version ${no}`)) saver.markDirty(); } }); });
  const aiBtn = tbtn("sparkles", "Edit with AI", async () => { flushTyping(); await aiEditDialog(saver, { kind: "doc", container: shell }); }, { label: "AI edit", cls: "ot-ai", ai: true });
  const helpBtn = tbtn("keyboard", "Keyboard shortcuts (?)", () => shortcutsHelp("Document shortcuts", SHORTCUTS));
  const top = el("div", { class: "office-top" },
    el("span", { class: "o-kind-badge o-kind-doc" }, icon("doc", "size-4")), titleInput, statusPill, el("span", { class: "ot-spacer" }),
    presentBtn, exportBtn, versionsBtn, aiBtn, helpBtn);

  // ribbon
  ui.undo = tbtn("undo", "Undo (Ctrl+Z)", () => undo());
  ui.redo = tbtn("redo", "Redo (Ctrl+Y)", () => redo());
  ui.style = tselect([{ value: "p", label: "Normal text" }, { value: "h1", label: "Heading 1" }, { value: "h2", label: "Heading 2" }, { value: "h3", label: "Heading 3" }, { value: "quote", label: "Quote" }],
    (v) => setBlockType(v), { title: "Paragraph style" });
  const fontOptions = [{ value: "", label: "Font" }, { value: "body", label: "Theme body" }, { value: "heading", label: "Theme heading" }, { value: "sans", label: "Sans" }, { value: "serif", label: "Serif" }, { value: "mono", label: "Monospace" }, { value: "display", label: "Display" }, { value: "hand", label: "Handwriting" }];
  ui.font = tselect(fontOptions, (v) => { if (v) inline("font", v); ui.font.value = ""; }, { title: "Font" });
  ui.size = tselect([{ value: "", label: "Size" }, ...SIZES.map((s) => ({ value: String(s), label: `${s}px` }))], (v) => { if (v) inline("size", Number(v)); }, { title: "Font size" });
  ui.bold = tbtn("bold", "Bold", () => inline("bold"), { toggle: true, shortcut: "Ctrl+B" });
  ui.italic = tbtn("italic", "Italic", () => inline("italic"), { toggle: true, shortcut: "Ctrl+I" });
  ui.underline = tbtn("underline", "Underline", () => inline("underline"), { toggle: true, shortcut: "Ctrl+U" });
  ui.strike = tbtn("strike", "Strikethrough", () => inline("strikeThrough"), { toggle: true, shortcut: "Ctrl+Shift+X" });
  const colorBtn = tbtn("textColor", "Text colour", (e, b) => { const saved = lastRange?.cloneRange(); colorPicker(b, { theme: theme(), title: "Text colour", onPick: (c) => { restoreRange(saved); if (c) inline("color", c); else inline("clear"); } }); });
  colorBtn.append(el("span", { class: "ot-color-bar" }));
  const hiBtn = tbtn("highlight", "Highlight", (e, b) => { const saved = lastRange?.cloneRange(); colorPicker(b, { theme: theme(), title: "Highlight", onPick: (c) => { restoreRange(saved); inline("highlight", c || "#ffffff00"); } }); });
  const clearBtn = tbtn("close", "Clear formatting (Ctrl+\\)", () => inline("clear"));
  ui.align = {
    left: tbtn("alignLeft", "Align left", () => setAlign("left"), { toggle: true }),
    center: tbtn("alignCenter", "Centre", () => setAlign("center"), { toggle: true }),
    right: tbtn("alignRight", "Align right", () => setAlign("right"), { toggle: true }),
    justify: tbtn("alignJustify", "Justify", () => setAlign("justify"), { toggle: true }),
  };
  ui.ul = tbtn("listBullet", "Bullet list", () => toggleList(false), { toggle: true, shortcut: "Ctrl+Shift+8" });
  ui.ol = tbtn("listNumber", "Numbered list", () => toggleList(true), { toggle: true, shortcut: "Ctrl+Shift+7" });
  const outdentBtn = tbtn("outdent", "Decrease indent (Shift+Tab)", () => indent(-1));
  const indentBtn = tbtn("indent", "Increase indent (Tab)", () => indent(1));
  const linkBtn = tbtn("link", "Link", () => insertLink(), { shortcut: "Ctrl+K" });
  const tableBtn = tbtn("table", "Insert table", (e, b) => tablePicker(b));
  const imageBtn = tbtn("image", "Insert image", (e, b) => imageMenu(b));
  const drawingBtn = tbtn("drawing", "Insert drawing (free-form shapes, text boxes, pictures)", () => insertDrawing());
  const shapeBtn = tbtn("shapes", "Insert shape", (e, b) => shapesMenu(b));
  const textBoxBtn = tbtn("text", "Text box (in a drawing)", () => addTextBox());
  const chartBtn = tbtn("chart", "Chart (in a drawing)", () => addChart());
  const breakBtn = tbtn("pagebreak", "Page break (Ctrl+Enter)", () => insertBlock({ id: uid("b"), type: "pagebreak" }, "Page break"));
  const hrBtn = tbtn("divider", "Divider line", () => insertBlock({ id: uid("b"), type: "divider" }, "Divider"));
  const fluxBtn = tbtn("sparkles", fluxAvailable() ? "Generate a picture with FLUX" : `FLUX unavailable: ${PAGE.fluxReason || ""}`, () => insertImageFrom("flux"), { label: "FLUX" });
  ui.drawingOps = [
    tbtn("front", "Bring to front", () => activeDrawing?._canvas?.arrange("front")),
    tbtn("back", "Send to back", () => activeDrawing?._canvas?.arrange("back")),
    tbtn("alignObjCenter", "Centre selected shapes", () => activeDrawing?._canvas?.align("center")),
    tbtn("alignObjMiddle", "Middle", () => activeDrawing?._canvas?.align("middle")),
    tbtn("duplicate", "Duplicate shapes (Ctrl+D)", () => activeDrawing?._canvas?.duplicateSelected()),
    tbtn("trash", "Delete shapes", () => activeDrawing?._canvas?.removeSelected()),
  ];
  const setupBtn = tbtn("layout", "Page setup: theme, size, margins, background", (e, b) => pageSetup(b), { label: "Page" });
  const findBtn = tbtn("filter", "Find and replace (Ctrl+F)", () => toggleFind(false));
  const outlineBtn = tbtn("notes", "Outline", () => { outlineNode.classList.toggle("hidden"); setPressed(outlineBtn, !outlineNode.classList.contains("hidden")); buildOutline(); localStorage.setItem("elvin.doc.outline", outlineNode.classList.contains("hidden") ? "0" : "1"); }, { toggle: true });
  const ribbon = el("div", { class: "ot-bar", role: "toolbar", "aria-label": "Formatting" },
    tgroup(ui.undo, ui.redo), tsep(), tgroup(ui.style, ui.font, ui.size), tsep(),
    tgroup(ui.bold, ui.italic, ui.underline, ui.strike, colorBtn, hiBtn, clearBtn), tsep(),
    tgroup(ui.align.left, ui.align.center, ui.align.right, ui.align.justify), tsep(),
    tgroup(ui.ul, ui.ol, outdentBtn, indentBtn, linkBtn), tsep(),
    tgroup(tableBtn, imageBtn, drawingBtn, shapeBtn, textBoxBtn, chartBtn, breakBtn, hrBtn), fluxGate(fluxBtn), tsep(),
    tgroup(...ui.drawingOps), tsep(), tgroup(setupBtn, findBtn, outlineBtn));

  // page
  page = el("div", { class: "dc-page", contenteditable: "true", spellcheck: "true", role: "textbox", "aria-multiline": "true", "aria-label": "Document" });
  paperBg = el("div", { class: "dc-paper-bg", "aria-hidden": "true" });
  pageLines = el("div", { class: "dc-pagelines", "aria-hidden": "true" });
  paper = el("div", { class: "dc-paper" }, paperBg, pageLines, page);
  scroller = el("div", { class: "dc-scroller" }, paper);
  outlineNode = el("aside", { class: "dc-outline hidden", "aria-label": "Outline" }, el("h3", { text: "Outline" }), el("div", { class: "dc-outline-list" }));
  if (localStorage.getItem("elvin.doc.outline") === "1") { outlineNode.classList.remove("hidden"); setPressed(outlineBtn, true); }
  const body = el("div", { class: "dc-body office-body" }, scroller, outlineNode);
  statsNode = el("span", { text: "" });
  const status = el("div", { class: "office-status" }, statsNode, el("span", { class: "o-sp" }),
    el("span", { class: "o-disclaimer", text: "AI-generated content may be inaccurate - review it. Every save is a version you can restore." }));
  shell.append(top, ribbon, body, status);
  refreshUndo();
  refreshDrawingButtons();
}

function wireEvents() {
  try { document.execCommand("defaultParagraphSeparator", false, "p"); } catch { /* old browsers */ }
  page.addEventListener("input", (e) => {
    if (e.target.closest?.(".cv-root")) return;
    if (e.inputType === "insertParagraph" || e.inputType === "deleteContentBackward" || e.inputType === "deleteContentForward") normalizeTop();
    onTyping();
    scheduleDerived();
  });
  page.addEventListener("beforeinput", (e) => {
    if (e.inputType === "historyUndo") { e.preventDefault(); undo(); }
    if (e.inputType === "historyRedo") { e.preventDefault(); redo(); }
    if (e.inputType === "formatBold" || e.inputType === "formatItalic" || e.inputType === "formatUnderline") {
      e.preventDefault();
      inline(e.inputType === "formatBold" ? "bold" : e.inputType === "formatItalic" ? "italic" : "underline");
    }
  });
  page.addEventListener("paste", onPaste);
  page.addEventListener("dragover", (e) => { if ([...(e.dataTransfer?.items || [])].some((i) => i.kind === "file")) e.preventDefault(); });
  page.addEventListener("drop", (e) => {
    const files = [...(e.dataTransfer?.files || [])].filter((f) => f.type.startsWith("image/"));
    if (!files.length || e.target.closest?.(".cv-root")) return;
    e.preventDefault();
    const hit = topOf(e.target);
    if (hit) { const r = document.createRange(); r.selectNodeContents(hit); r.collapse(false); const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r); lastRange = r.cloneRange(); }
    files.slice(0, 10).forEach((f) => insertUploaded(f));
  });
  page.addEventListener("pointerdown", (e) => {
    lastPointerBlock = topOf(e.target);
    const handle = e.target.closest(".dc-handle");
    if (handle && selectedFigure) { startFigureDrag(e, selectedFigure, handle.dataset.h); return; }
    if (e.target.closest(".dc-figbar, .dc-crop-rect")) return;
    const fig = e.target.closest(".dc-figure");
    if (fig && e.target.closest(".dc-imgbox")) {
      e.preventDefault();
      if (selectedFigure === fig) startFigureMove(e, fig); else selectFigure(fig);
      return;
    }
    if (!e.target.closest(".dc-caption")) deselectFigure();
    const drawing = e.target.closest(".dc-drawing");
    if (drawing) setActiveDrawing(drawing);
    else if (activeDrawing && !e.target.closest(".cv-root")) { activeDrawing._canvas?.clearSelection(); activeDrawing.classList.remove("is-active"); activeDrawing = null; refreshDrawingButtons(); }
    const pb = e.target.closest(".dc-pagebreak, .dc-hr");
    if (pb) { e.preventDefault(); pb.focus({ preventScroll: true }); }
  });
  page.addEventListener("keydown", (e) => {
    const pb = e.target.closest?.(".dc-pagebreak, .dc-hr");
    if (pb && (e.key === "Delete" || e.key === "Backspace")) { e.preventDefault(); deleteBlock(pb); }
  });
  page.addEventListener("contextmenu", (e) => {
    if (e.target.closest(".cv-root")) return;
    e.preventDefault();
    contextMenu(e.clientX, e.clientY, contextFor(e));
  });
  page.addEventListener("pointerdown", (e) => {
    const grip = e.target.closest(".dc-grip");
    if (!grip) return;
    e.preventDefault();
    const wrap = grip.closest(".dc-drawing");
    const sy = e.clientY;
    const h0 = wrap._block.h;
    const mv = (ev) => { wrap._block.h = clamp(Math.round(h0 + ev.clientY - sy), 80, 1600); wrap._canvas?.resize(contentWidth(), wrap._block.h); };
    const up = () => { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", up); checkpoint("Resize drawing"); };
    window.addEventListener("pointermove", mv);
    window.addEventListener("pointerup", up);
  }, true);
  document.addEventListener("selectionchange", () => {
    const sel = window.getSelection();
    if (sel?.rangeCount && page.contains(sel.anchorNode)) {
      lastRange = sel.getRangeAt(0).cloneRange();
      refreshToolbar();
    }
  });
  document.addEventListener("keydown", onKey);
  titleInput.addEventListener("input", () => { saver?.markDirty(); const c = $("#office-crumb"); if (c) c.textContent = titleInput.value || "Untitled"; });
  titleInput.addEventListener("change", () => checkpoint("Title"));
  titleInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); caretTo(page.firstElementChild || page); } });
}

/* ================================================================== start */
async function init() {
  buildUI();
  let data;
  try {
    data = await officeApi.load(FILE_ID);
  } catch (e) {
    shell.replaceChildren(el("div", { class: "alert alert-error m-6", text: `Could not open the document: ${e.message}` }));
    return;
  }
  wireEvents();
  loadContent(data.content);
  lastSnap = snapshot();
  saver = new Autosaver({
    fileId: FILE_ID, kind: "doc", version: data.version, getContent: () => serialize(), onStatus: bindStatus(statusPill),
    onRemote: (content, _version, info) => {
      const prev = lastSnap;
      restoring = true;
      try { const sel = saveSel(); loadContent(content); restoreSel(sel); } finally { restoring = false; }
      lastSnap = snapshot();
      const next = lastSnap;
      if (prev && prev !== next) history.push({ label: info?.author === "ai" ? "AI edit" : "Change from another device", undo: () => applySnapshot(prev), redo: () => applySnapshot(next) });
    },
  });
  bindStatus(statusPill)({ state: "saved", text: "Saved", version: data.version });
  const first = page.querySelector("h1, p");
  if (first && !first.textContent.trim()) caretTo(first);
  window.addEventListener("resize", scheduleDerived);
}

init();
