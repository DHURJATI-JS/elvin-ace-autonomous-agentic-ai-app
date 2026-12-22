/*! Elvin Ace - pages/office-sheet.js: the spreadsheet editor.
    Grid with formulas (office/formula.js: recalculation over the whole workbook - references to other sheets like
    Sheet2!A1, lookups, circular-reference detection), row virtualisation, sheets as tabs, number formats, conditional
    formatting, sort / filter / freeze, insert & delete rows/columns with reference rewriting on every sheet (#REF!),
    charts from ranges (Chart.js), floating shapes / pictures / text boxes over the cells (office/canvas.js), clipboard
    (TSV), fill handle, undo/redo, fullscreen grid, versioned autosave with optimistic concurrency + live sync across
    devices, and AI edits (all-or-nothing). */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, debounce, dialog, el, promptDialog, toast, smooth } from "../core/ui.js";
import {
  Autosaver, META, PAGE, aiEditDialog, bindStatus, clamp, download, isEditable, keyCombo, officeApi, progressPill, slideTheme,
  uid, versionsDialog,
} from "../office/common.js";
import { History } from "../office/history.js";
import {
  closeMenu, closePopover, colorPicker, contextMenu, hint, icon, popover, setPressed, shortcutsHelp, tbtn, tgroup, tselect,
} from "../office/menus.js";
import {
  LIMITS, SHEET_COL_PX, SHEET_ROW_PX, SUPPORTED_FUNCTIONS, dropSheetInBook, evaluateBook, evaluateCells, formatValue, indexToCol,
  isErr, numberText, parse, parseInput, parseRange, parseRef, rangeStr, refStr, referencedSheets, renameSheetInBook, serialToDate, shiftBook,
  sortRows, textToNumber, translateFormula, usedBounds,
} from "../office/formula.js";
import { KIND_LABELS, chartConfig, chartFromRange, isDark, linearTrend, paletteColors, renderChart } from "../office/charts.js";
import { CanvasEditor, makeElement } from "../office/canvas.js";
import { fluxAvailable, fluxReason, generateFlux, pickImage, uploadImage } from "../office/media.js";

/* =================================================================== constants */
const ROW_H = SHEET_ROW_PX;  // 26 px - floating objects are placed on this grid (formula.js / formula.py)
const HEAD_H = 28;
const RH_W = 54;
const DEF_W = SHEET_COL_PX;  // 104 px
const DRAW_THEME = "minimal";  // theme tokens of shapes on a sheet (a light, neutral palette)
const MIN_W = 30;
const MAX_W = 800;
const MARGIN = 24;
const MAX_SHEETS = META.limits?.sheets || 20;
const MAX_CHARTS = META.limits?.charts || 20;
const MAX_ROWS = LIMITS.rows;
const MAX_COLS = LIMITS.cols;
const MAX_CF = 40;
const PALETTES = Object.keys(META.palettes || { brand: 1 });
const FILTER_OPS = META.filter_ops || ["contains", "eq", "ne", "gt", "lt", "gte", "lte", "empty", "nonempty"];
const OP_LABELS = { contains: "contains", eq: "equals", ne: "does not equal", gt: "is greater than", lt: "is less than", gte: "is at least", lte: "is at most", empty: "is empty", nonempty: "is not empty" };
const FORMATS = [
  { value: "general", label: "General" }, { value: "number", label: "Number 1,234.50" }, { value: "integer", label: "Integer 1,235" },
  { value: "currency", label: "Currency $1,234.50" }, { value: "percent", label: "Percent 12.50%" }, { value: "date", label: "Date 2026-12-16" },
  { value: "text", label: "Text" },
];
const ERR_HELP = {
  "#DIV/0!": "Division by zero", "#REF!": "Refers to a deleted cell or to a sheet that does not exist", "#NAME?": "Unknown function or name",
  "#VALUE!": "Wrong kind of value (e.g. text where a number is needed)", "#CIRC!": "Circular reference: the formula depends on its own result",
  "#NUM!": "Invalid number (too large, or an impossible calculation)", "#ERROR!": "The formula has a syntax error", "#N/A": "Value not available",
  "#NULL!": "Empty intersection",
};
const CF_PRESETS = [
  { type: "scale", label: "Red → yellow → green", colors: ["#f87171", "#fde047", "#4ade80"] },
  { type: "scale", label: "Green → yellow → red", colors: ["#4ade80", "#fde047", "#f87171"] },
  { type: "scale", label: "White → violet", colors: ["#ffffff", "#8b5cf6"] },
  { type: "scale", label: "White → ocean", colors: ["#f0f9ff", "#0284c7"] },
  { type: "bars", label: "Data bars · violet", colors: ["#7c5cff"] },
  { type: "bars", label: "Data bars · ocean", colors: ["#0ea5e9"] },
  { type: "bars", label: "Data bars · green", colors: ["#22c55e"] },
];
const KIND_ICONS = { bar: "chart", hbar: "alignLeft", stacked: "grid", line: "line", area: "line", pie: "pie", doughnut: "pie", radar: "theme", polar: "pie", scatter: "more", combo: "chart" };
const CONTENT_CLASSES = ["sh-num", "sh-bool", "sh-err", "sh-b", "sh-i", "sh-u"];
const SEL_CLASSES = ["sh-in", "sh-cur", "sh-et", "sh-eb", "sh-el", "sh-er"];
const nf = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

/* =================================================================== state */
const root = $("#office-page");
const fileId = Number(PAGE.fileId);
const ui = {};
let book = null;
let saver = null;
let values = {};
let positions = [];
let circRefs = [];
let cfCache = [];
let sel = { ac: 0, ar: 0, ax: 0, ay: 0, fx: 0, fy: 0 };
const sheetSel = new Map();
let editing = null;
let clip = null;
let colX = [0];
let rowOrder = [];
let rowPos = new Map();
let frozenRows = [];
let bodyRows = [];
let bodyPos = new Map();
let rendered = { start: 0, end: 0 };
let bodyRefs = [];
const cellNodes = new Map();
const rowHeads = new Map();
let colHeads = [];
let selPainted = [];
const marks = { point: [], fill: [], copied: [] };
let fillHandle = null;
let chartsOpen = false;
let chartsUserClosed = false;
const seenCharts = new Set();
let dragTab = null;
let scrollRaf = 0;
let titleSuffix = "";
let measureCtx = null;
const history = new History({ limit: 300, onChange: () => updateUndoButtons() });

/* =================================================================== small helpers */
const sheet = () => book.sheets[book.active];
const colW = (c) => { const w = sheet().colw?.[indexToCol(c)]; return typeof w === "number" ? w : DEF_W; };
const activeRef = () => refStr(sel.ac, sel.ar);
const selRange = () => [Math.min(sel.ax, sel.fx), Math.min(sel.ay, sel.fy), Math.max(sel.ax, sel.fx), Math.max(sel.ay, sel.fy)];
const rangeSel = ([c1, r1, c2, r2], ac = c1, ar = r1) => ({ ac, ar, ax: c1, ay: r1, fx: c2, fy: r2 });
const inSel = (c, r) => { const [c1, r1, c2, r2] = selRange(); return c >= c1 && c <= c2 && r >= r1 && r <= r2; };
const isBlank = (v) => v === null || v === undefined || v === "";
const filled = (cell) => !!cell && (!!cell.f || !isBlank(cell.v));

function clampSel(s) {
  const sh = sheet();
  const mc = sh.cols - 1;
  const mr = sh.rows - 1;
  return { ac: clamp(s.ac, 0, mc), ar: clamp(s.ar, 0, mr), ax: clamp(s.ax, 0, mc), ay: clamp(s.ay, 0, mr), fx: clamp(s.fx, 0, mc), fy: clamp(s.fy, 0, mr) };
}

function hexRgb(hex) {
  let h = String(hex || "").replace("#", "");
  if (h.length === 3 || h.length === 4) h = h.slice(0, 3).split("").map((x) => x + x).join("");
  const n = parseInt(h.slice(0, 6), 16);
  return Number.isNaN(n) ? [124, 92, 255] : [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
const rgba = (hex, a) => { const [r, g, b] = hexRgb(hex); return `rgba(${r}, ${g}, ${b}, ${a})`; };
function scaleColor(colors, t) {
  const cs = (colors?.length ? colors : ["#ffffff", "#7c5cff"]).map(hexRgb);
  const u0 = clamp(t, 0, 1);
  if (cs.length === 1) return `rgb(${cs[0].join(", ")})`;
  let a; let b; let u;
  if (cs.length === 2) { [a, b] = cs; u = u0; } else if (u0 <= 0.5) { a = cs[0]; b = cs[1]; u = u0 * 2; } else { a = cs[1]; b = cs[2]; u = (u0 - 0.5) * 2; }
  return `rgb(${a.map((x, i) => Math.round(x + (b[i] - x) * u)).join(", ")})`;
}

function measureText(text, bold = false) {
  measureCtx ||= document.createElement("canvas").getContext("2d");
  measureCtx.font = `${bold ? "700 " : ""}13px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif`;
  return measureCtx.measureText(String(text)).width;
}

function newSheet(name) {
  return { id: uid("sh"), name, rows: 100, cols: 26, cells: {}, colw: {}, freeze: 0, filter: null, charts: [], cf: [] };
}

function cleanSheetName(name) {
  return String(name || "").replace(/[\\/?*[\]:]/g, "-").replace(/\s+/g, " ").trim().slice(0, 40);
}

function uniqueName(base, exceptIndex = -1) {
  const taken = new Set(book.sheets.filter((_, i) => i !== exceptIndex).map((s) => s.name.trim().toLowerCase()));
  const clean = cleanSheetName(base) || "Sheet";
  if (!taken.has(clean.toLowerCase())) return clean;
  if (/^sheet$/i.test(clean)) {
    for (let n = book.sheets.length + 1; n < 1000; n += 1) if (!taken.has(`sheet${n}`) && !taken.has(`sheet ${n}`)) return `Sheet${n}`;
  }
  for (let n = 2; n < 1000; n += 1) {
    const suffix = ` (${n})`;
    const name = `${clean.slice(0, 40 - suffix.length)}${suffix}`;
    if (!taken.has(name.toLowerCase())) return name;
  }
  return `${clean.slice(0, 30)}-${uid().slice(0, 6)}`;
}

function normalizeBook() {
  if (!book || !Array.isArray(book.sheets) || !book.sheets.length) {
    book = { type: "esheet", v: 1, title: book?.title || PAGE.title || "Untitled", active: 0, sheets: [newSheet("Sheet1")] };
  }
  book.type = "esheet";
  book.v = book.v || 1;
  book.title = String(book.title || PAGE.title || "Untitled").slice(0, 200);
  for (const sh of book.sheets) {
    sh.cells ||= {};
    sh.colw ||= {};
    sh.freeze = clamp(Number(sh.freeze || 0), 0, 50);
    if (sh.filter === undefined) sh.filter = null;
    sh.charts ||= [];
    sh.cf ||= [];
    sh.rows = clamp(Number(sh.rows) || 100, 1, MAX_ROWS);
    sh.cols = clamp(Number(sh.cols) || 26, 1, MAX_COLS);
  }
  book.active = clamp(Number(book.active) || 0, 0, book.sheets.length - 1);
}

/* =================================================================== cells: raw text <-> cell objects */
function cleanCell(cell) {
  if (!cell) return null;
  const out = {};
  for (const [k, v] of Object.entries(cell)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "v" && v === "") continue;
    if (k === "fmt" && v === "general") continue;
    if (k === "f" && (typeof v !== "string" || v.trim().length < 2)) continue;
    out[k] = v;
  }
  if (out.f) delete out.v;
  return Object.keys(out).length ? out : null;
}

function rawOf(cell) {
  if (!cell) return "";
  if (cell.f) return cell.f;
  const v = cell.v;
  if (isBlank(v)) return "";
  if (typeof v === "boolean") return v ? "TRUE" : "FALSE";
  if (typeof v === "number") {
    if (cell.fmt === "percent") return `${numberText(Number((v * 100).toPrecision(15)))}%`;
    if (cell.fmt === "date") return serialToDate(v) || numberText(v);
    return numberText(v);
  }
  const s = String(v);
  if (cell.fmt === "text") return s;
  if (s.startsWith("=") || s.startsWith("'") || parseInput(s).value !== s) return `'${s}`;
  return s;
}

function cellFromRaw(raw, base) {
  const cell = { ...(base || {}) };
  delete cell.v;
  delete cell.f;
  const s = String(raw ?? "");
  if (s.startsWith("=") && s.trim().length > 1) { cell.f = s.trim(); return cleanCell(cell); }
  if (s.startsWith("'")) { if (s.length > 1) cell.v = s.slice(1, 32001); return cleanCell(cell); }
  if (cell.fmt === "text") { if (s !== "") cell.v = s.slice(0, 32000); return cleanCell(cell); }
  const { value, fmt } = parseInput(s);
  let v = value;
  if (cell.fmt === "percent" && fmt === null && typeof v === "number" && !s.includes("%")) v /= 100;
  if (v !== null) cell.v = typeof v === "string" ? v.slice(0, 32000) : v;
  if (fmt && (!cell.fmt || cell.fmt === "general")) cell.fmt = fmt;
  return cleanCell(cell);
}

/* =================================================================== recalculation */
/** Does a sheet refer to other sheets (Sheet2!A1)? Then the whole workbook is evaluated, else just this sheet. */
const refersToOtherSheets = (sh) => Object.values(sh.cells || {}).some((c) => c && c.f && String(c.f).replace(/#(REF|DIV\/0|NULL)!/g, "").includes("!"));

function recalc() {
  const sh = sheet();
  values = refersToOtherSheets(sh) ? evaluateBook(book)[book.active] : evaluateCells(sh.cells);
  positions = [];
  for (const ref of Object.keys(sh.cells)) {
    try { const [c, r] = parseRef(ref); positions.push([ref, c, r]); } catch { /* invalid key: ignored */ }
  }
  circRefs = positions.filter(([ref]) => isErr(values[ref]) && values[ref].code === "#CIRC!").map(([ref]) => ref);
  cfCache = [];
  for (const rule of sh.cf || []) {
    let rg;
    try { rg = parseRange(rule.range); } catch { continue; }
    let min = Infinity;
    let max = -Infinity;
    for (const [ref, c, r] of positions) {
      if (c < rg[0] || c > rg[2] || r < rg[1] || r > rg[3]) continue;
      const v = values[ref];
      if (typeof v === "number") { if (v < min) min = v; if (v > max) max = v; }
    }
    if (min !== Infinity) cfCache.push({ ...rule, rg, min, max });
  }
}

function matchFilter(v, f, fmt) {
  const q = String(f.q ?? "").trim();
  const ql = q.toLowerCase();
  const text = formatValue(v ?? null, fmt || "general").toLowerCase();
  const num = typeof v === "number" ? v : null;
  const qn = textToNumber(q);
  const eq = () => (num !== null && qn !== null ? num === qn : text === ql);
  switch (f.op) {
    case "contains": return text.includes(ql);
    case "eq": return eq();
    case "ne": return !eq();
    case "gt": return num !== null && qn !== null && num > qn;
    case "lt": return num !== null && qn !== null && num < qn;
    case "gte": return num !== null && qn !== null && num >= qn;
    case "lte": return num !== null && qn !== null && num <= qn;
    case "empty": return isBlank(v);
    case "nonempty": return !isBlank(v);
    default: return true;
  }
}

function filterHidden(sh) {
  const f = sh.filter;
  if (!f?.col) return null;
  let col;
  try { col = parseRef(`${f.col}1`)[0]; } catch { return null; }
  const head = Math.max(1, sh.freeze || 0);
  const [, usedRows] = usedBounds(sh.cells);
  const hidden = new Set();
  for (let r = head; r < usedRows; r += 1) {
    const ref = refStr(col, r);
    if (!matchFilter(values[ref], f, sh.cells[ref]?.fmt)) hidden.add(r);
  }
  return hidden;
}

/* =================================================================== layout & rendering */
function computeLayout() {
  const sh = sheet();
  colX = [0];
  for (let c = 0; c < sh.cols; c += 1) colX.push(colX[c] + colW(c));
  const hidden = filterHidden(sh);
  const freeze = Math.min(sh.freeze || 0, sh.rows);
  rowOrder = [];
  frozenRows = [];
  bodyRows = [];
  for (let r = 0; r < sh.rows; r += 1) {
    if (hidden && hidden.has(r)) continue;
    rowOrder.push(r);
    (r < freeze ? frozenRows : bodyRows).push(r);
  }
  rowPos = new Map(rowOrder.map((r, i) => [r, i]));
  bodyPos = new Map(bodyRows.map((r, i) => [r, i]));
}

function renderGrid() {
  computeLayout();
  const sh = sheet();
  cellNodes.clear();
  rowHeads.clear();
  selPainted = [];
  marks.point = [];
  marks.fill = [];
  marks.copied = [];
  bodyRefs = [];
  const cols = [document.createElement("col")];
  cols[0].style.width = `${RH_W}px`;
  for (let c = 0; c < sh.cols; c += 1) {
    const col = document.createElement("col");
    col.style.width = `${colW(c)}px`;
    cols.push(col);
  }
  ui.colgroup.replaceChildren(...cols);
  ui.table.style.width = `${RH_W + colX[sh.cols]}px`;
  const head = document.createElement("tr");
  const corner = document.createElement("th");
  corner.className = "sh-corner";
  corner.title = "Select all (Ctrl+A)";
  head.append(corner);
  colHeads = [];
  for (let c = 0; c < sh.cols; c += 1) {
    const th = document.createElement("th");
    th.className = "sh-ch";
    th.dataset.c = String(c);
    const letters = indexToCol(c);
    th.textContent = sh.filter?.col === letters ? `${letters} ▾` : letters;
    if (sh.filter?.col === letters) th.title = `Filtered: ${OP_LABELS[sh.filter.op] || sh.filter.op} ${sh.filter.q || ""}`;
    const grip = document.createElement("i");
    grip.className = "sh-resize";
    grip.dataset.c = String(c);
    grip.title = "Drag to resize · double-click to fit";
    th.append(grip);
    head.append(th);
    colHeads.push(th);
  }
  ui.thead.replaceChildren(head);
  ui.tfrozen.replaceChildren(...frozenRows.map((r, i) => buildRow(r, i)));
  rendered = { start: -1, end: -1 };
  renderBody(true);
  ui.tfoot.replaceChildren(footRow());
  paintSelection();
  syncDrawLayer();
}

function buildRow(r, frozenIndex = -1) {
  const sh = sheet();
  const tr = document.createElement("tr");
  tr.dataset.r = String(r);
  const frozen = frozenIndex >= 0;
  const top = `${HEAD_H + frozenIndex * ROW_H}px`;
  const last = frozen && frozenIndex === frozenRows.length - 1;
  const th = document.createElement("th");
  th.className = "sh-rh";
  th.dataset.r = String(r);
  th.textContent = String(r + 1);
  if (frozen) { th.classList.add("sh-fz"); th.style.top = top; if (last) th.classList.add("sh-fz-last"); }
  tr.append(th);
  rowHeads.set(r, th);
  for (let c = 0; c < sh.cols; c += 1) {
    const td = document.createElement("td");
    td.dataset.c = String(c);
    td.dataset.r = String(r);
    if (frozen) { td.classList.add("sh-fz"); td.style.top = top; if (last) td.classList.add("sh-fz-last"); }
    renderCell(td, c, r);
    const ref = refStr(c, r);
    cellNodes.set(ref, td);
    if (!frozen) bodyRefs.push(ref);
    tr.append(td);
  }
  return tr;
}

function spacer(height) {
  const tr = document.createElement("tr");
  tr.className = "sh-spacer";
  const td = document.createElement("td");
  td.colSpan = sheet().cols + 1;
  td.style.height = `${height}px`;
  tr.append(td);
  return tr;
}

function bodyWindow() {
  const sc = ui.scroller;
  const avail = Math.max(ROW_H, sc.clientHeight - HEAD_H - frozenRows.length * ROW_H);
  return [Math.floor(sc.scrollTop / ROW_H), Math.ceil((sc.scrollTop + avail) / ROW_H)];
}

function renderBody(force = false) {
  if (!book) return;
  const n = bodyRows.length;
  const [first, last] = bodyWindow();
  if (!force && rendered.end > rendered.start) {
    const okTop = rendered.start === 0 || first >= rendered.start + 4;
    const okBottom = rendered.end >= n || last <= rendered.end - 4;
    if (okTop && okBottom) return;
  }
  const start = clamp(first - MARGIN, 0, n);
  const end = clamp(last + MARGIN, 0, n);
  const hadFocus = editing?.inCell && document.activeElement === editing.input;
  for (const ref of bodyRefs) cellNodes.delete(ref);
  for (const r of rowHeads.keys()) if (!frozenRows.includes(r)) rowHeads.delete(r);
  bodyRefs = [];
  selPainted = selPainted.filter((td) => td.isConnected && td.classList.contains("sh-fz"));
  const rows = [];
  if (start > 0) rows.push(spacer(start * ROW_H));
  for (let i = start; i < end; i += 1) rows.push(buildRow(bodyRows[i]));
  if (end < n) rows.push(spacer((n - end) * ROW_H));
  ui.tbody.replaceChildren(...rows);
  rendered = { start, end };
  if (editing?.inCell) { placeEditor(); if (hadFocus && editing.input.isConnected) editing.input.focus({ preventScroll: true }); }
  paintSelection();
  repaintMarks();
}

function renderCell(td, c, r) {
  if (editing?.inCell && editing.td === td) return;
  const ref = refStr(c, r);
  const cell = sheet().cells[ref];
  td.classList.remove(...CONTENT_CLASSES);
  if (td.title) td.removeAttribute("title");
  td.style.removeProperty("color");
  td.style.removeProperty("background-color");
  td.style.removeProperty("background-image");
  td.style.removeProperty("text-align");
  if (!cell) { if (td.firstChild) td.textContent = ""; return; }
  const v = values[ref];
  if (typeof v === "number") td.classList.add("sh-num");
  else if (typeof v === "boolean") td.classList.add("sh-bool");
  else if (isErr(v)) { td.classList.add("sh-err"); td.title = `${v.code} · ${ERR_HELP[v.code] || "error"}`; }
  if (cell.b) td.classList.add("sh-b");
  if (cell.i) td.classList.add("sh-i");
  if (cell.u) td.classList.add("sh-u");
  if (cell.al) td.style.textAlign = cell.al;
  if (cell.c) td.style.color = cell.c;
  if (cell.bg) td.style.backgroundColor = cell.bg;
  if (typeof v === "number" && cfCache.length) applyCf(td, c, r, v, cell);
  td.textContent = formatValue(v === undefined ? null : v, cell.fmt || "general");
}

function applyCf(td, c, r, v, cell) {
  for (const rule of cfCache) {
    const [c1, r1, c2, r2] = rule.rg;
    if (c < c1 || c > c2 || r < r1 || r > r2) continue;
    if (rule.type === "bars") {
      const lo = Math.min(0, rule.min);
      const span = rule.max - lo || 1;
      const pct = Math.round(clamp((v - lo) / span, 0, 1) * 100);
      const color = rule.colors?.[0] || "#7c5cff";
      td.style.backgroundImage = `linear-gradient(90deg, ${rgba(color, 0.55)} 0%, ${rgba(color, 0.32)} ${pct}%, transparent ${pct}%)`;
    } else {
      const t = rule.max > rule.min ? (v - rule.min) / (rule.max - rule.min) : 1;
      td.style.backgroundColor = scaleColor(rule.colors, t);
      if (!cell.c) td.style.color = "#111827";
    }
  }
}

function refreshCells() {
  for (const td of cellNodes.values()) renderCell(td, Number(td.dataset.c), Number(td.dataset.r));
}

function renderCellAt(ref) {
  const td = cellNodes.get(ref);
  if (td) renderCell(td, Number(td.dataset.c), Number(td.dataset.r));
}

function footRow() {
  const sh = sheet();
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = sh.cols + 1;
  const addRows = el("button", { title: "Add 100 empty rows at the end", type: "button", class: "btn btn-xs", text: "+ 100 rows" });
  addRows.disabled = sh.rows >= MAX_ROWS;
  addRows.addEventListener("click", () => snapshotChange("Add rows", () => { sheet().rows = Math.min(MAX_ROWS, sheet().rows + 100); }));
  const addCols = el("button", { title: "Add 10 empty columns on the right", type: "button", class: "btn btn-xs", text: "+ 10 columns" });
  addCols.disabled = sh.cols >= MAX_COLS;
  addCols.addEventListener("click", () => snapshotChange("Add columns", () => { sheet().cols = Math.min(MAX_COLS, sheet().cols + 10); }));
  td.append(el("div", { class: "sh-more" }, addRows, addCols,
    el("span", { text: `${sh.rows} rows × ${sh.cols} columns (max ${MAX_ROWS} × ${MAX_COLS})` })));
  tr.append(td);
  return tr;
}

/* ------------------------------------------------------------------- selection painting */
function visibleSpan(r1, r2) {
  let top = null;
  let bot = null;
  let lo = 0;
  let hi = rowOrder.length;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (rowOrder[mid] < r1) lo = mid + 1; else hi = mid; }
  for (let i = lo; i < rowOrder.length && rowOrder[i] <= r2; i += 1) { if (top === null) top = rowOrder[i]; bot = rowOrder[i]; }
  return [top, bot];
}

function paintSelection() {
  if (!book || !ui.table) return;
  for (const td of selPainted) td.classList.remove(...SEL_CLASSES);
  selPainted = [];
  const [c1, r1, c2, r2] = selRange();
  const [topRow, botRow] = visibleSpan(r1, r2);
  for (const td of cellNodes.values()) {
    const c = Number(td.dataset.c);
    const r = Number(td.dataset.r);
    if (c < c1 || c > c2 || r < r1 || r > r2) continue;
    td.classList.add("sh-in");
    if (r === topRow) td.classList.add("sh-et");
    if (r === botRow) td.classList.add("sh-eb");
    if (c === c1) td.classList.add("sh-el");
    if (c === c2) td.classList.add("sh-er");
    selPainted.push(td);
  }
  const cur = cellNodes.get(activeRef());
  if (cur) { cur.classList.add("sh-cur"); selPainted.push(cur); }
  colHeads.forEach((th, c) => th.classList.toggle("is-sel", c >= c1 && c <= c2));
  for (const [r, th] of rowHeads) th.classList.toggle("is-sel", r >= r1 && r <= r2);
  fillHandle?.remove();
  if (!editing && botRow !== null && !saver?.locked) {
    const td = cellNodes.get(refStr(c2, botRow));
    if (td) {
      if (!fillHandle) { fillHandle = document.createElement("i"); fillHandle.className = "sh-fill"; fillHandle.title = "Drag to fill · double-click to fill down to the data"; }
      td.append(fillHandle);
    }
  }
  if (document.activeElement !== ui.name) ui.name.value = c1 === c2 && r1 === r2 ? activeRef() : rangeStr(c1, r1, c2, r2);
  if (!editing && document.activeElement !== ui.fx) ui.fx.value = rawOf(sheet().cells[activeRef()]);
  updateRibbon();
  scheduleInsights();
}

function setMarks(kind, cls, range) {
  for (const td of marks[kind]) td.classList.remove(cls);
  marks[kind] = [];
  if (!range) return;
  const [c1, r1, c2, r2] = range;
  for (const td of cellNodes.values()) {
    const c = Number(td.dataset.c);
    const r = Number(td.dataset.r);
    if (c >= c1 && c <= c2 && r >= r1 && r <= r2) { td.classList.add(cls); marks[kind].push(td); }
  }
}
let markRanges = { point: null, fill: null, copied: null };
const MARK_CLASS = { point: "sh-point", fill: "sh-fillpre", copied: "sh-copied" };
function mark(kind, range) { markRanges[kind] = range; setMarks(kind, MARK_CLASS[kind], range); }
function repaintMarks() {
  for (const kind of Object.keys(markRanges)) setMarks(kind, MARK_CLASS[kind], kind === "copied" && clip?.sheetId !== sheet().id ? null : markRanges[kind]);
}

/* ------------------------------------------------------------------- scrolling & selection */
function ensureVisible(c, r) {
  const sc = ui.scroller;
  const bi = bodyPos.get(r);
  if (bi !== undefined) {
    const avail = sc.clientHeight - HEAD_H - frozenRows.length * ROW_H;
    const top = bi * ROW_H;
    if (top < sc.scrollTop) sc.scrollTop = top;
    else if (top + ROW_H > sc.scrollTop + avail) sc.scrollTop = top + ROW_H - avail;
  }
  if (c >= 0 && c < colX.length - 1) {
    const viewW = sc.clientWidth - RH_W;
    if (colX[c] < sc.scrollLeft) sc.scrollLeft = colX[c];
    else if (colX[c + 1] > sc.scrollLeft + viewW) sc.scrollLeft = Math.min(colX[c], colX[c + 1] - viewW);
  }
  renderBody();
}

function select(c, r, { extend = false, keep = false } = {}) {
  const sh = sheet();
  const cc = clamp(c, 0, sh.cols - 1);
  const rr = clamp(r, 0, sh.rows - 1);
  if (extend) { sel.fx = cc; sel.fy = rr; } else sel = { ac: cc, ar: rr, ax: cc, ay: rr, fx: cc, fy: rr };
  if (!keep) ensureVisible(cc, rr);
  paintSelection();
}

function selectAll() {
  const sh = sheet();
  sel = rangeSel([0, 0, sh.cols - 1, sh.rows - 1], sel.ac, sel.ar);
  paintSelection();
}

function selectLine(axis, a, b) {
  const sh = sheet();
  if (axis === "col") sel = { ac: a, ar: rowOrder[0] ?? 0, ax: a, ay: 0, fx: b, fy: sh.rows - 1 };
  else sel = { ac: 0, ar: a, ax: 0, ay: a, fx: sh.cols - 1, fy: b };
  paintSelection();
}

function lineSelected(axis, idx) {
  const [c1, r1, c2, r2] = selRange();
  const sh = sheet();
  return axis === "col" ? r1 === 0 && r2 === sh.rows - 1 && idx >= c1 && idx <= c2 : c1 === 0 && c2 === sh.cols - 1 && idx >= r1 && idx <= r2;
}

function stepRow(r, d) {
  let i = rowPos.get(r);
  let dd = d;
  if (i === undefined) {
    i = rowOrder.findIndex((x) => x > r);
    if (i < 0) i = rowOrder.length - 1;
    if (dd > 0) dd -= 1;
  }
  return rowOrder[clamp(i + dd, 0, rowOrder.length - 1)] ?? r;
}

function pageRows() { return Math.max(1, Math.floor((ui.scroller.clientHeight - HEAD_H - frozenRows.length * ROW_H) / ROW_H) - 1); }

function moveBy(dr, dc) { select(clamp(sel.ac + dc, 0, sheet().cols - 1), dr ? stepRow(sel.ar, dr) : sel.ar); }
function extendBy(dr, dc) { select(clamp(sel.fx + dc, 0, sheet().cols - 1), dr ? stepRow(sel.fy, dr) : sel.fy, { extend: true }); }

function jumpFrom(c, r, dc, dr) {
  const sh = sheet();
  const has = (x, y) => filled(sh.cells[refStr(x, y)]);
  const inside = (x, y) => x >= 0 && y >= 0 && x < sh.cols && y < sh.rows;
  let x = c;
  let y = r;
  if (!inside(x + dc, y + dr)) return [x, y];
  if (has(x, y) && has(x + dc, y + dr)) {
    while (inside(x + dc, y + dr) && has(x + dc, y + dr)) { x += dc; y += dr; }
    return [x, y];
  }
  x += dc;
  y += dr;
  while (!has(x, y) && inside(x + dc, y + dr)) { x += dc; y += dr; }
  return [x, y];
}
function jump(dc, dr, extend = false) {
  const [x, y] = jumpFrom(extend ? sel.fx : sel.ac, extend ? sel.fy : sel.ar, dc, dr);
  select(x, y, { extend });
}

/** Enter / Tab: inside a multi-cell selection the active cell walks through it, otherwise it moves. */
function advance(dr, dc) {
  const [c1, r1, c2, r2] = selRange();
  if (c1 === c2 && r1 === r2) { moveBy(dr, dc); return; }
  let c = sel.ac;
  let r = sel.ar;
  if (dr) {
    const nr = stepRow(r, dr);
    if (nr > r2 || nr < r1 || nr === r) { r = dr > 0 ? r1 : r2; c += dr > 0 ? 1 : -1; if (c > c2) c = c1; if (c < c1) c = c2; } else r = nr;
  } else {
    c += dc;
    if (c > c2 || c < c1) { c = dc > 0 ? c1 : c2; const nr = stepRow(r, dc); r = nr > r2 || nr < r1 || nr === r ? (dc > 0 ? r1 : r2) : nr; }
  }
  sel.ac = c;
  sel.ar = r;
  ensureVisible(c, r);
  paintSelection();
}

function focusGrid() { ui.sink?.focus({ preventScroll: true }); }

/* =================================================================== editing */
function beginEdit({ initial = null, inCell = true } = {}) {
  if (saver?.locked) { hint("The AI is editing this sheet - please wait…"); return; }
  if (editing) return;
  const c = sel.ac;
  const r = sel.ar;
  const ref = refStr(c, r);
  ensureVisible(c, r);
  const original = rawOf(sheet().cells[ref]);
  const value = initial !== null ? initial : original;
  let input = ui.fx;
  if (inCell) {
    input = document.createElement("input");
    input.className = "sh-editor";
    input.spellcheck = false;
    input.autocomplete = "off";
    input.setAttribute("aria-label", `Edit ${ref}`);
    input.addEventListener("input", onEditorInput);
    input.addEventListener("keydown", onEditorKey);
  }
  input.value = value;
  editing = { ref, c, r, sheetId: sheet().id, input, inCell, original, point: null, pointAnchor: null, mode: initial !== null ? "enter" : "edit", td: null };
  fillHandle?.remove();
  if (inCell) placeEditor();
  else editing.td = cellNodes.get(ref) || null;
  ui.fx.value = value;
  input.focus({ preventScroll: true });
  const end = input.value.length;
  input.setSelectionRange(end, end);
  if (inCell) sizeEditor();
}

function placeEditor() {
  if (!editing?.inCell) return;
  const td = cellNodes.get(editing.ref) || null;
  if (editing.td && editing.td !== td) editing.td.classList.remove("sh-editing");
  editing.td = td;
  if (!td) return;
  td.classList.add("sh-editing");
  if (editing.input.parentNode !== td) { td.textContent = ""; td.append(editing.input); }
  sizeEditor();
}

function sizeEditor() {
  if (!editing?.inCell) return;
  const ed = editing.input;
  ed.classList.toggle("is-formula", ed.value.startsWith("="));
  ed.style.width = `${Math.max(colW(editing.c), Math.min(640, measureText(ed.value) + 28))}px`;
}

function syncEditor() {
  if (!editing) return;
  const v = editing.input.value;
  if (editing.inCell) { ui.fx.value = v; sizeEditor(); } else if (editing.td) editing.td.textContent = v;
}

function onEditorInput() {
  if (!editing) return;
  editing.point = null;
  mark("point", null);
  syncEditor();
}

function onEditorKey(e) {
  if (!editing || e.isComposing) return;
  const k = keyCombo(e);
  if (k === "enter" || k === "shift+enter") { e.preventDefault(); commitEdit(); advance(k === "enter" ? 1 : -1, 0); return; }
  if (k === "ctrl+enter") { e.preventDefault(); commitEdit({ fillSelection: true }); return; }
  if (k === "tab" || k === "shift+tab") { e.preventDefault(); commitEdit(); advance(0, k === "tab" ? 1 : -1); return; }
  if (k === "escape") { e.preventDefault(); cancelEdit(); return; }
  if (k === "f2") {
    e.preventDefault();
    editing.mode = editing.mode === "enter" ? "edit" : "enter";
    hint(editing.mode === "edit" ? "Edit mode - the arrow keys move the caret" : "Enter mode - the arrow keys finish the entry", 1600);
    return;
  }
  const arrows = { arrowup: [-1, 0], arrowdown: [1, 0], arrowleft: [0, -1], arrowright: [0, 1] };
  if (editing.mode === "enter" && editing.inCell && arrows[k] && !editing.input.value.startsWith("=")) {
    e.preventDefault();
    commitEdit();
    moveBy(...arrows[k]);
    return;
  }
  e.stopPropagation();
}

/** Commit the open editor. Returns true when something was committed. */
function commitEdit({ fillSelection = false, refocus = true } = {}) {
  if (!editing) return false;
  const ed = editing;
  const raw = ed.input.value;
  closeEditor(ed);
  editing = null;
  if (ed.sheetId !== sheet().id) { paintSelection(); return false; }
  if (raw.startsWith("=") && raw.length > 4000) {
    toast("Formulas can be at most 4000 characters.", { level: "error" });
    renderCellAt(ed.ref);
    paintSelection();
    return false;
  }
  if (raw !== ed.original || fillSelection) {
    const sh = sheet();
    const changes = new Map();
    if (fillSelection) {
      const [c1, r1, c2, r2] = selRange();
      for (let r = r1; r <= r2; r += 1) {
        if (!rowPos.has(r)) continue;
        for (let c = c1; c <= c2; c += 1) {
          const ref = refStr(c, r);
          let cell = cellFromRaw(raw, sh.cells[ref]);
          if (cell?.f && (c !== ed.c || r !== ed.r)) cell = { ...cell, f: translateFormula(cell.f, c - ed.c, r - ed.r) };
          changes.set(ref, cell);
        }
      }
    } else changes.set(ed.ref, cellFromRaw(raw, sh.cells[ed.ref]));
    setCells(changes, `Edit ${ed.ref}`);
    if (raw.startsWith("=")) checkFormula(raw, ed.ref);
  } else {
    renderCellAt(ed.ref);
  }
  paintSelection();
  if (refocus) focusGrid();
  return true;
}

function cancelEdit() {
  if (!editing) return;
  const ed = editing;
  closeEditor(ed);
  editing = null;
  renderCellAt(ed.ref);
  ui.fx.value = ed.original;
  paintSelection();
  focusGrid();
}

function closeEditor(ed) {
  mark("point", null);
  if (ed.inCell) {
    ed.input.removeEventListener("input", onEditorInput);
    ed.input.removeEventListener("keydown", onEditorKey);
    ed.input.remove();
    ed.td?.classList.remove("sh-editing");
  }
}

function finishEditing() { if (editing) commitEdit({ refocus: false }); }

function checkFormula(raw, ref) {
  try {
    parse(raw);
  } catch (e) {
    toast(`${ref}: ${e.message}. The cell shows #ERROR! until the formula is fixed.`, { level: "warn", title: "Formula problem" });
    return;
  }
  const unknown = [...raw.matchAll(/([A-Za-z_][A-Za-z0-9_.]*)\s*\(/g)].map((m) => m[1].toUpperCase()).filter((f) => !SUPPORTED_FUNCTIONS.has(f));
  if (unknown.length) { hint(`Unknown function ${unknown[0]} - click “fx” to see the supported functions.`, 3600); return; }
  const names = new Set(book.sheets.map((s) => s.name.trim().toLowerCase()));
  const missing = [...referencedSheets(raw)].find((n) => !names.has(n.trim().toLowerCase()));
  if (missing) hint(`There is no sheet called “${missing}” - the cell shows #REF! (sheets: ${book.sheets.map((s) => s.name).join(", ")}).`, 4200);
}

/* ------------------------------------------------------------------- formula pointing (click cells while typing =) */
function canPoint() {
  if (!editing) return false;
  const inp = editing.input;
  const v = inp.value;
  if (!v.startsWith("=")) return false;
  const pos = inp.selectionStart ?? v.length;
  if (editing.point && pos === editing.point.end) return true;
  return /[=(,;+\-*/^&<>:%]$/.test(v.slice(0, pos).replace(/\s+$/, ""));
}

function pointAt(c1, r1, c2 = c1, r2 = r1) {
  if (!editing) return;
  const inp = editing.input;
  const v = inp.value;
  const lo = [Math.min(c1, c2), Math.min(r1, r2), Math.max(c1, c2), Math.max(r1, r2)];
  const text = lo[0] === lo[2] && lo[1] === lo[3] ? refStr(lo[0], lo[1]) : rangeStr(...lo);
  let start;
  let end;
  if (editing.point && (inp.selectionStart ?? -1) === editing.point.end) ({ start, end } = editing.point);
  else { start = inp.selectionStart ?? v.length; end = inp.selectionEnd ?? start; }
  inp.value = v.slice(0, start) + text + v.slice(end);
  editing.point = { start, end: start + text.length };
  inp.setSelectionRange(editing.point.end, editing.point.end);
  syncEditor();
  mark("point", lo);
}

/* =================================================================== mutations + history */
function guardLocked() {
  if (saver?.locked) { hint("The AI is editing this sheet - please wait…"); return true; }
  return false;
}

/** Cell-level change of the active sheet: one undoable command with before/after cell objects. */
function setCells(changes, label, { selAfter = null } = {}) {
  if (guardLocked()) return false;
  finishEditing();
  const sh = sheet();
  const sid = sh.id;
  const before = new Map();
  const after = new Map();
  let changed = false;
  for (const [ref, cell] of changes) {
    const prev = sh.cells[ref] ? structuredClone(sh.cells[ref]) : null;
    const next = cleanCell(cell);
    before.set(ref, prev);
    after.set(ref, next);
    if (!changed && JSON.stringify(prev) !== JSON.stringify(next)) changed = true;
  }
  if (!changed) { if (selAfter) { sel = clampSel(selAfter); paintSelection(); } return false; }
  const selB = { ...sel };
  const selA = selAfter ? { ...selAfter } : { ...sel };
  history.exec({ label, undo: () => applyCellMap(sid, before, selB), redo: () => applyCellMap(sid, after, selA) });
  return true;
}

function applyCellMap(sid, map, s) {
  const idx = book.sheets.findIndex((x) => x.id === sid);
  if (idx < 0) return;
  const switching = idx !== book.active;
  if (switching) { rememberSel(); book.active = idx; }
  const sh = book.sheets[idx];
  for (const [ref, cell] of map) {
    if (cell) sh.cells[ref] = structuredClone(cell);
    else delete sh.cells[ref];
  }
  if (s) sel = clampSel(s);
  afterChange({ structural: switching || !!sh.filter });
  if (switching) { renderTabs(); renderCharts(true); }
}

/** Structural change (rows, columns, sheets, charts, filters...): snapshot of the whole workbook. */
function snapshotChange(label, fn) {
  if (guardLocked()) return false;
  finishEditing();
  const before = JSON.stringify(book);
  const selB = { ...sel };
  fn();
  normalizeBook();
  const after = JSON.stringify(book);
  if (before === after) return false;
  sel = clampSel(sel);
  const selA = { ...sel };
  history.push({ label, undo: () => restoreBook(before, selB), redo: () => restoreBook(after, selA) });
  afterChange({ structural: true });
  renderTabs();
  renderCharts(true);
  updateTitle();
  return true;
}

function restoreBook(json, s) {
  book = JSON.parse(json);
  normalizeBook();
  sel = clampSel(s);
  afterChange({ structural: true });
  renderTabs();
  renderCharts(true);
  updateTitle();
}

function afterChange({ structural = false } = {}) {
  recalc();
  if (structural || sheet().filter) renderGrid();
  else { refreshCells(); paintSelection(); }
  scheduleCharts();
  updateBanners();
  saver?.markDirty();
}

function replaceSheet(next) { book.sheets[book.active] = next; }
function rememberSel() { if (book) sheetSel.set(sheet().id, { ...sel }); }

function doUndo() {
  if (editing) { cancelEdit(); return; }
  if (guardLocked()) return;
  if (!history.undo()) hint("Nothing to undo", 1200);
}
function doRedo() {
  if (editing) return;
  if (guardLocked()) return;
  if (!history.redo()) hint("Nothing to redo", 1200);
}

function updateUndoButtons() {
  if (!ui.undo) return;
  ui.undo.disabled = !history.canUndo;
  ui.redo.disabled = !history.canRedo;
  ui.undo.title = history.canUndo ? `Undo ${history.nextUndo} (Ctrl+Z)` : "Undo (Ctrl+Z)";
  ui.redo.title = history.canRedo ? `Redo ${history.nextRedo} (Ctrl+Y)` : "Redo (Ctrl+Y)";
}

/* =================================================================== formatting */
function formatTargets() {
  const [c1, r1, c2, r2] = selRange();
  if ((c2 - c1 + 1) * (r2 - r1 + 1) <= 5000) {
    const refs = [];
    for (let r = r1; r <= r2; r += 1) for (let c = c1; c <= c2; c += 1) refs.push(refStr(c, r));
    return refs;
  }
  const refs = new Set();
  for (const [ref, c, r] of positions) if (c >= c1 && c <= c2 && r >= r1 && r <= r2) refs.add(ref);
  const [uc, ur] = usedBounds(sheet().cells);
  const ec = Math.min(c2, uc - 1);
  const er = Math.min(r2, ur - 1);
  if (ec >= c1 && er >= r1 && (ec - c1 + 1) * (er - r1 + 1) <= 20000) {
    for (let r = r1; r <= er; r += 1) for (let c = c1; c <= ec; c += 1) refs.add(refStr(c, r));
  }
  return [...refs];
}

function formatCells(label, mutate) {
  finishEditing();
  const sh = sheet();
  const changes = new Map();
  for (const ref of formatTargets()) {
    const cell = { ...(sh.cells[ref] || {}) };
    mutate(cell, ref);
    changes.set(ref, cell);
  }
  setCells(changes, label);
  focusGrid();
}

function toggleFlag(flag) {
  finishEditing();
  const targets = formatTargets();
  const on = !targets.every((ref) => sheet().cells[ref]?.[flag]);
  const names = { b: "Bold", i: "Italic", u: "Underline" };
  formatCells(`${names[flag]} ${on ? "on" : "off"}`, (cell) => { if (on) cell[flag] = true; else delete cell[flag]; });
}

function setFormat(fmt) {
  formatCells("Number format", (cell) => { if (fmt === "general") delete cell.fmt; else cell.fmt = fmt; });
}

function setAlign(al) {
  finishEditing();
  const current = sheet().cells[activeRef()]?.al;
  const next = current === al ? null : al;
  formatCells(next ? `Align ${al}` : "Default alignment", (cell) => { if (next) cell.al = next; else delete cell.al; });
}

function setColor(key, color) {
  formatCells(key === "c" ? "Text colour" : "Fill colour", (cell) => { if (color) cell[key] = color; else delete cell[key]; });
}

function clearFormatting() {
  formatCells("Clear formatting", (cell) => { for (const k of ["fmt", "b", "i", "u", "c", "bg", "al"]) delete cell[k]; });
}

function clearContents() {
  finishEditing();
  const [c1, r1, c2, r2] = selRange();
  const sh = sheet();
  const changes = new Map();
  for (const [ref, c, r] of positions) {
    if (c < c1 || c > c2 || r < r1 || r > r2) continue;
    const cell = { ...sh.cells[ref] };
    delete cell.v;
    delete cell.f;
    changes.set(ref, cell);
  }
  if (changes.size) setCells(changes, "Clear contents");
}

/* =================================================================== rows, columns, sort, filter, freeze */
function insertRows(below) {
  finishEditing();
  const sh = sheet();
  const [c1, r1, c2, r2] = selRange();
  let n = r2 - r1 + 1;
  if (n >= sh.rows) n = 1;
  if (sh.rows + n > MAX_ROWS) { toast(`A sheet can have at most ${MAX_ROWS} rows.`, { level: "warn" }); return; }
  const at = below ? r2 + 1 : r1;
  snapshotChange(n > 1 ? `Insert ${n} rows` : "Insert row", () => {
    book = shiftBook(book, book.active, "row", at, n);  // formulas on every sheet follow
    sel = rangeSel([c1, at, c2, at + n - 1]);
  });
}

function insertCols(right) {
  finishEditing();
  const sh = sheet();
  const [c1, r1, c2, r2] = selRange();
  let n = c2 - c1 + 1;
  if (n >= sh.cols) n = 1;
  if (sh.cols + n > MAX_COLS) { toast(`A sheet can have at most ${MAX_COLS} columns.`, { level: "warn" }); return; }
  const at = right ? c2 + 1 : c1;
  snapshotChange(n > 1 ? `Insert ${n} columns` : "Insert column", () => {
    book = shiftBook(book, book.active, "col", at, n);
    sel = rangeSel([at, r1, at + n - 1, r2]);
  });
}

function deleteRows() {
  finishEditing();
  const [c1, r1, c2, r2] = selRange();
  const n = r2 - r1 + 1;
  snapshotChange(n > 1 ? `Delete ${n} rows` : "Delete row", () => {
    book = shiftBook(book, book.active, "row", r1, -n);
    sel = rangeSel([c1, Math.min(r1, sheet().rows - 1), c2, Math.min(r1, sheet().rows - 1)]);
  });
  if (Object.values(values).some((v) => isErr(v) && v.code === "#REF!")) hint("Formulas that pointed at the deleted rows now show #REF!", 3200);
}

function deleteCols() {
  finishEditing();
  const [c1, r1, c2, r2] = selRange();
  const n = c2 - c1 + 1;
  snapshotChange(n > 1 ? `Delete ${n} columns` : "Delete column", () => {
    book = shiftBook(book, book.active, "col", c1, -n);
    sel = rangeSel([Math.min(c1, sheet().cols - 1), r1, Math.min(c1, sheet().cols - 1), r2]);
  });
  if (Object.values(values).some((v) => isErr(v) && v.code === "#REF!")) hint("Formulas that pointed at the deleted columns now show #REF!", 3200);
}

function sortBy(desc) {
  finishEditing();
  const col = sel.ac;
  const head = Math.max(1, sheet().freeze || 0);
  const changed = snapshotChange(`Sort ${indexToCol(col)} ${desc ? "Z → A" : "A → Z"}`, () => {
    replaceSheet(sortRows(sheet(), col, { desc, headerRows: head, values }));
  });
  if (changed) hint(`Sorted by column ${indexToCol(col)} - ${head > 1 ? `the first ${head} rows stay` : "the header row stays"} on top`, 2200);
}

function toggleFreeze() {
  finishEditing();
  const on = !!sheet().freeze;
  snapshotChange(on ? "Unfreeze rows" : "Freeze header row", () => { sheet().freeze = on ? 0 : 1; });
}

function freezeAbove(r) {
  snapshotChange(r ? `Freeze ${r} row${r > 1 ? "s" : ""}` : "Unfreeze rows", () => { sheet().freeze = clamp(r, 0, 50); });
}

function headerLabel(c) {
  const v = values[refStr(c, 0)];
  return typeof v === "string" && v.trim() ? ` · ${v.trim().slice(0, 24)}` : "";
}

async function filterDialog() {
  finishEditing();
  const sh = sheet();
  const f = sh.filter || { col: indexToCol(sel.ac), op: "contains", q: "" };
  const [uc] = usedBounds(sh.cells);
  const colSel = el("select", { title: "The column to filter", class: "input", "aria-label": "Column" });
  for (let c = 0; c < Math.max(uc, sel.ac + 1, 1); c += 1) colSel.append(el("option", { value: indexToCol(c), text: `${indexToCol(c)}${headerLabel(c)}` }));
  colSel.value = f.col;
  const opSel = el("select", { title: "Which rows stay visible", class: "input", "aria-label": "Condition" });
  for (const op of FILTER_OPS) opSel.append(el("option", { value: op, text: OP_LABELS[op] || op }));
  opSel.value = f.op;
  const q = el("input", { title: "What to compare with", class: "input", maxlength: "200", placeholder: "Value", "aria-label": "Value" });
  q.value = f.q || "";
  const sync = () => { q.disabled = opSel.value === "empty" || opSel.value === "nonempty"; };
  opSel.addEventListener("change", sync);
  sync();
  const head = Math.max(1, sh.freeze || 0);
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-xs", text: `Shows only the data rows that match (the first ${head} row${head > 1 ? "s are" : " is"} the header and always stays). Filtering only hides rows - nothing is deleted.` }),
    el("div", { class: "sh-form" }, el("label", {}, "Column", colSel), el("label", {}, "Condition", opSel), el("label", { class: "sh-full" }, "Value", q)));
  const actions = [{ label: "Cancel", value: null, kind: "ghost" }];
  if (sh.filter) actions.push({ label: "Clear filter", value: "clear" });
  actions.push({ label: "Apply filter", value: "apply", kind: "primary" });
  setTimeout(() => q.focus(), 60);
  const res = await dialog({ title: "Filter rows", body, actions });
  if (res === "clear") clearFilter();
  else if (res === "apply") {
    const next = { col: colSel.value, op: opSel.value, q: q.disabled ? "" : q.value.slice(0, 200) };
    snapshotChange(`Filter ${next.col}`, () => { sheet().filter = next; });
  }
  focusGrid();
}

function clearFilter() { snapshotChange("Clear filter", () => { sheet().filter = null; }); }

function filterByValue() {
  finishEditing();
  const ref = activeRef();
  const v = values[ref];
  const text = formatValue(v ?? null, sheet().cells[ref]?.fmt || "general");
  const next = isBlank(v) ? { col: indexToCol(sel.ac), op: "empty", q: "" } : { col: indexToCol(sel.ac), op: "eq", q: text };
  snapshotChange(`Filter ${next.col}`, () => { sheet().filter = next; });
}

/* =================================================================== conditional formatting */
function addCf(preset) {
  finishEditing();
  const sh = sheet();
  if ((sh.cf || []).length >= MAX_CF) { toast(`At most ${MAX_CF} formatting rules per sheet.`, { level: "warn" }); return; }
  const [c1, r1, c2, r2] = effectiveRange();
  snapshotChange(preset.label, () => { sheet().cf.push({ range: rangeStr(c1, r1, c2, r2), type: preset.type, colors: [...preset.colors] }); });
  hint(`${preset.type === "bars" ? "Data bars" : "Colour scale"} on ${rangeStr(c1, r1, c2, r2)}`, 1800);
}

function clearCf(all) {
  const [c1, r1, c2, r2] = selRange();
  snapshotChange(all ? "Clear all formatting rules" : "Clear formatting rules", () => {
    sheet().cf = all ? [] : sheet().cf.filter((rule) => {
      try { const [a, b, c, d] = parseRange(rule.range); return a > c2 || c < c1 || b > r2 || d < r1; } catch { return false; }
    });
  });
}

function cfMenu(anchor) {
  finishEditing();
  const [c1, r1, c2, r2] = effectiveRange();
  const grid = el("div", { class: "sh-cf-grid" });
  for (const p of CF_PRESETS) {
    const sw = el("i", { class: "sh-cf-swatch" });
    sw.style.backgroundImage = p.type === "bars" ? `linear-gradient(90deg, ${rgba(p.colors[0], 0.6)} 64%, transparent 64%)` : `linear-gradient(90deg, ${p.colors.join(", ")})`;
    const b = el("button", { title: `Colour the selected cells: ${p.label}`, type: "button", class: "sh-cf-option" }, sw, el("span", { text: p.label }));
    b.addEventListener("click", () => { closePopover(); addCf(p); });
    grid.append(b);
  }
  const clearSel = el("button", { title: "Remove the colour rules of the selected cells", type: "button", class: "btn btn-xs", text: "Clear rules in selection" });
  clearSel.addEventListener("click", () => { closePopover(); clearCf(false); });
  const clearAll = el("button", { title: "Remove every colour rule of this sheet", type: "button", class: "btn-ghost btn-xs", text: "Clear all" });
  clearAll.addEventListener("click", () => { closePopover(); clearCf(true); });
  popover(anchor, el("div", { class: "space-y-2 w-72" },
    el("div", { class: "o-pop-title", text: "Conditional formatting" }),
    el("p", { class: "text-[11.5px] text-ink-faint", text: `Colours ${rangeStr(c1, r1, c2, r2)} by value - patterns across rows (products, months…) jump out.` }),
    grid, el("div", { class: "o-pop-row" }, clearSel, clearAll)));
}

/** The selection, or the data block around the active cell when only one cell is selected. */
function effectiveRange() {
  const [c1, r1, c2, r2] = selRange();
  if (c1 === c2 && r1 === r2) return currentRegion(c1, r1);
  const [uc, ur] = usedBounds(sheet().cells);
  return [c1, r1, Math.max(c1, Math.min(c2, uc - 1)), Math.max(r1, Math.min(r2, ur - 1))];
}

function currentRegion(c, r) {
  const sh = sheet();
  const has = (x, y) => x >= 0 && y >= 0 && x < sh.cols && y < sh.rows && filled(sh.cells[refStr(x, y)]);
  const strip = (x1, y1, x2, y2) => {
    for (let y = Math.max(0, y1); y <= Math.min(sh.rows - 1, y2); y += 1) for (let x = Math.max(0, x1); x <= Math.min(sh.cols - 1, x2); x += 1) if (has(x, y)) return true;
    return false;
  };
  let [c1, r1, c2, r2] = [c, r, c, r];
  for (let guard = 0; guard < 12000; guard += 1) {
    let grew = false;
    if (r1 > 0 && strip(c1 - 1, r1 - 1, c2 + 1, r1 - 1)) { r1 -= 1; grew = true; }
    if (r2 < sh.rows - 1 && strip(c1 - 1, r2 + 1, c2 + 1, r2 + 1)) { r2 += 1; grew = true; }
    if (c1 > 0 && strip(c1 - 1, r1 - 1, c1 - 1, r2 + 1)) { c1 -= 1; grew = true; }
    if (c2 < sh.cols - 1 && strip(c2 + 1, r1 - 1, c2 + 1, r2 + 1)) { c2 += 1; grew = true; }
    if (!grew) break;
  }
  return [c1, r1, c2, r2];
}

/* =================================================================== clipboard */
function clipRange() {
  const [c1, r1, c2, r2] = selRange();
  const [uc, ur] = usedBounds(sheet().cells);
  return [c1, r1, Math.max(c1, Math.min(c2, Math.max(uc - 1, c1))), Math.max(r1, Math.min(r2, Math.max(ur - 1, r1)))];
}

function copySelection(cut = false) {
  finishEditing();
  const [c1, r1, c2, r2] = clipRange();
  if ((c2 - c1 + 1) * (r2 - r1 + 1) > 200000) { toast("That selection is too large to copy.", { level: "warn" }); return null; }
  const sh = sheet();
  const cells = [];
  const lines = [];
  for (let r = r1; r <= r2; r += 1) {
    const row = [];
    const text = [];
    for (let c = c1; c <= c2; c += 1) {
      const ref = refStr(c, r);
      const cell = sh.cells[ref];
      row.push(cell ? structuredClone(cell) : null);
      text.push(cell ? formatValue(values[ref] ?? null, cell.fmt || "general").replace(/[\t\r\n]+/g, " ") : "");
    }
    cells.push(row);
    if (rowPos.has(r)) lines.push(text.join("\t"));
  }
  const tsv = lines.join("\n");
  clip = { sheetId: sh.id, c1, r1, c2, r2, cells, cut, tsv };
  mark("copied", [c1, r1, c2, r2]);
  hint(`${cut ? "Cut" : "Copied"} ${rangeStr(c1, r1, c2, r2)} - paste with Ctrl+V`, 1600);
  return tsv;
}

function parseCsv(text) {
  const rows = [];
  let row = [];
  let cur = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') { if (text[i + 1] === '"') { cur += '"'; i += 1; } else quoted = false; } else cur += ch;
    } else if (ch === '"' && cur === "") quoted = true;
    else if (ch === ",") { row.push(cur); cur = ""; } else if (ch === "\n") { row.push(cur); rows.push(row); row = []; cur = ""; } else cur += ch;
  }
  row.push(cur);
  rows.push(row);
  return rows;
}

function parseTable(text) {
  const t = String(text || "").replace(/\r\n?/g, "\n").replace(/\n+$/, "");
  if (!t) return [];
  if (t.includes("\t")) return t.split("\n").map((line) => line.split("\t"));
  if (/,/.test(t) && t.split("\n").every((line) => line.includes(",") || !line.trim())) return parseCsv(t);
  return t.split("\n").map((line) => [line]);
}

function pasteText(text) {
  if (guardLocked()) return;
  finishEditing();
  if (clip && text === clip.tsv) { pasteInternal(); return; }
  const rows = parseTable(text);
  if (!rows.length) return;
  const [c0, r0] = selRange();
  const h = rows.length;
  const w = Math.max(...rows.map((x) => x.length));
  if (h * w > 200000) { toast("That is too much data to paste at once.", { level: "warn" }); return; }
  const needRows = r0 + h;
  const needCols = c0 + w;
  const target = rangeSel([c0, r0, Math.min(c0 + w, MAX_COLS) - 1, Math.min(r0 + h, MAX_ROWS) - 1]);
  const build = (sh) => {
    const changes = new Map();
    rows.forEach((line, i) => line.forEach((raw, j) => {
      if (r0 + i >= sh.rows || c0 + j >= sh.cols) return;
      const ref = refStr(c0 + j, r0 + i);
      changes.set(ref, cellFromRaw(raw, sh.cells[ref]));
    }));
    return changes;
  };
  if (needRows > sheet().rows || needCols > sheet().cols) {
    if (needRows > MAX_ROWS || needCols > MAX_COLS) toast(`Only the part that fits was pasted (max ${MAX_ROWS} × ${MAX_COLS}).`, { level: "warn" });
    snapshotChange("Paste", () => {
      const sh = sheet();
      sh.rows = clamp(Math.max(sh.rows, needRows), 1, MAX_ROWS);
      sh.cols = clamp(Math.max(sh.cols, needCols), 1, MAX_COLS);
      for (const [ref, cell] of build(sh)) { const clean = cleanCell(cell); if (clean) sh.cells[ref] = clean; else delete sh.cells[ref]; }
      sel = target;
    });
  } else setCells(build(sheet()), "Paste", { selAfter: target });
  flashRange(selRange());
}

function pasteInternal() {
  const cb = clip;
  const sh = sheet();
  const h = cb.r2 - cb.r1 + 1;
  const w = cb.c2 - cb.c1 + 1;
  const [t1c, t1r, t2c, t2r] = selRange();
  const selH = t2r - t1r + 1;
  const selW = t2c - t1c + 1;
  const tilesY = selH > h && selH % h === 0 ? selH / h : 1;
  const tilesX = selW > w && selW % w === 0 ? selW / w : 1;
  const changes = new Map();
  for (let ty = 0; ty < tilesY; ty += 1) {
    for (let tx = 0; tx < tilesX; tx += 1) {
      for (let i = 0; i < h; i += 1) {
        for (let j = 0; j < w; j += 1) {
          const tc = t1c + tx * w + j;
          const tr = t1r + ty * h + i;
          if (tc >= sh.cols || tr >= sh.rows) continue;
          const src = cb.cells[i][j];
          const cell = src ? structuredClone(src) : null;
          if (cell?.f && !cb.cut) cell.f = translateFormula(cell.f, tc - (cb.c1 + j), tr - (cb.r1 + i));
          changes.set(refStr(tc, tr), cell);
        }
      }
    }
  }
  const target = rangeSel([t1c, t1r, Math.min(sh.cols - 1, t1c + tilesX * w - 1), Math.min(sh.rows - 1, t1r + tilesY * h - 1)]);
  if (cb.cut) {
    if (cb.sheetId === sh.id) {
      for (let r = cb.r1; r <= cb.r2; r += 1) for (let c = cb.c1; c <= cb.c2; c += 1) { const ref = refStr(c, r); if (!changes.has(ref)) changes.set(ref, null); }
      setCells(changes, "Move", { selAfter: target });
    } else {
      snapshotChange("Move", () => {
        const dst = sheet();
        for (const [ref, cell] of changes) { const clean = cleanCell(cell); if (clean) dst.cells[ref] = clean; else delete dst.cells[ref]; }
        const src = book.sheets.find((s) => s.id === cb.sheetId);
        if (src) for (let r = cb.r1; r <= cb.r2; r += 1) for (let c = cb.c1; c <= cb.c2; c += 1) delete src.cells[refStr(c, r)];
        sel = target;
      });
    }
    clip = null;
    mark("copied", null);
  } else setCells(changes, "Paste", { selAfter: target });
  flashRange(selRange());
}

function flashRange([c1, r1, c2, r2]) {
  for (const td of cellNodes.values()) {
    const c = Number(td.dataset.c);
    const r = Number(td.dataset.r);
    if (c >= c1 && c <= c2 && r >= r1 && r <= r2) { td.classList.remove("sh-flash"); void td.offsetWidth; td.classList.add("sh-flash"); }
  }
}

async function menuCopy(cut) {
  const tsv = copySelection(cut);
  if (tsv !== null) try { await navigator.clipboard?.writeText(tsv); } catch { /* the internal clipboard still works */ }
}

async function menuPaste() {
  let text = null;
  try { text = await navigator.clipboard?.readText(); } catch { text = null; }
  if (text === null || text === undefined) {
    if (clip) pasteInternal(); else hint("Use Ctrl+V to paste from other apps.", 2200);
    return;
  }
  pasteText(text);
}

/* =================================================================== fill (handle drag, Ctrl+D / Ctrl+R) */
function numericSeries(cells) {
  if (cells.length < 2) return null;
  const nums = cells.map((c) => (c && !c.f && typeof c.v === "number" ? c.v : null));
  if (nums.some((x) => x === null)) return null;
  const step = nums[1] - nums[0];
  for (let i = 2; i < nums.length; i += 1) if (Math.abs(nums[i] - nums[i - 1] - step) > 1e-9) return null;
  return { first: nums[0], step };
}

function applyFill(src, dir, range) {
  const [c1, r1, c2, r2] = src;
  const sh = sheet();
  const vertical = dir === "down" || dir === "up";
  const changes = new Map();
  const lines = vertical ? [c1, c2] : [r1, r2];
  for (let line = lines[0]; line <= lines[1]; line += 1) {
    const srcPos = [];
    for (let p = vertical ? r1 : c1; p <= (vertical ? r2 : c2); p += 1) srcPos.push(p);
    const srcCells = srcPos.map((p) => sh.cells[vertical ? refStr(line, p) : refStr(p, line)] || null);
    const series = numericSeries(srcCells);
    const from = vertical ? range[1] : range[0];
    const to = vertical ? range[3] : range[2];
    for (let t = from; t <= to; t += 1) {
      if (t >= srcPos[0] && t <= srcPos[srcPos.length - 1]) continue;
      const n = srcPos.length;
      const i = (((t - srcPos[0]) % n) + n) % n;
      const ref = vertical ? refStr(line, t) : refStr(t, line);
      let cell = srcCells[i] ? structuredClone(srcCells[i]) : null;
      if (series) cell = { ...(cell || {}), v: Math.round((series.first + series.step * (t - srcPos[0])) * 1e12) / 1e12 };
      else if (cell?.f) cell.f = vertical ? translateFormula(cell.f, 0, t - srcPos[i]) : translateFormula(cell.f, t - srcPos[i], 0);
      changes.set(ref, cell);
    }
  }
  setCells(changes, "Fill", { selAfter: rangeSel(range) });
  flashRange(range);
}

function fillTarget([c1, r1, c2, r2], c, r) {
  const down = r - r2;
  const up = r1 - r;
  const right = c - c2;
  const left = c1 - c;
  const best = Math.max(down, up, right, left);
  if (best <= 0) return null;
  if (best === down) return { dir: "down", range: [c1, r1, c2, r] };
  if (best === up) return { dir: "up", range: [c1, r, c2, r2] };
  if (best === right) return { dir: "right", range: [c1, r1, c, r2] };
  return { dir: "left", range: [c, r1, c2, r2] };
}

function startFill(e) {
  e.preventDefault();
  e.stopPropagation();
  finishEditing();
  if (guardLocked()) return;
  const src = selRange();
  let target = null;
  dragLoop((c, r) => { target = fillTarget(src, c, r); mark("fill", target ? target.range : null); }, () => {
    mark("fill", null);
    if (target) applyFill(src, target.dir, target.range);
  });
}

function fillDown() {
  finishEditing();
  const [c1, r1, c2, r2] = selRange();
  if (r2 > r1) applyFill([c1, r1, c2, r1], "down", [c1, r1, c2, r2]);
  else if (r1 > 0) applyFill([c1, r1 - 1, c2, r1 - 1], "down", [c1, r1 - 1, c2, r1]);
}

function fillRight() {
  finishEditing();
  const [c1, r1, c2, r2] = selRange();
  if (c2 > c1) applyFill([c1, r1, c1, r2], "right", [c1, r1, c2, r2]);
  else if (c1 > 0) applyFill([c1 - 1, r1, c1 - 1, r2], "right", [c1 - 1, r1, c1, r2]);
}

/** Double-click on the fill handle: fill down as far as the neighbouring column has data. */
function fillDownToData() {
  const [c1, r1, c2, r2] = selRange();
  const sh = sheet();
  let end = r2;
  for (const c of [c1 - 1, c2 + 1]) {
    if (c < 0 || c >= sh.cols) continue;
    let r = r2 + 1;
    while (r < sh.rows && filled(sh.cells[refStr(c, r)])) r += 1;
    end = Math.max(end, r - 1);
  }
  if (end > r2) applyFill([c1, r1, c2, r2], "down", [c1, r1, c2, end]);
  else hint("No data next to the selection to fill along.", 1800);
}

function autoSum() {
  finishEditing();
  const c = sel.ac;
  const r = sel.ar;
  const isNum = (x, y) => typeof values[refStr(x, y)] === "number";
  let text = "=SUM()";
  let r0 = r - 1;
  while (r0 >= 0 && isNum(c, r0)) r0 -= 1;
  if (r0 < r - 1) text = `=SUM(${rangeStr(c, r0 + 1, c, r - 1)})`;
  else {
    let c0 = c - 1;
    while (c0 >= 0 && isNum(c0, r)) c0 -= 1;
    if (c0 < c - 1) text = `=SUM(${rangeStr(c0 + 1, r, c - 1, r)})`;
  }
  beginEdit({ initial: text });
  if (editing && text === "=SUM()") editing.input.setSelectionRange(5, 5);
}

/* =================================================================== mouse */
function cellAt(ev) {
  const target = document.elementFromPoint(ev.clientX, ev.clientY);
  const td = target?.closest?.("td[data-c]");
  return td && ui.table.contains(td) ? [Number(td.dataset.c), Number(td.dataset.r)] : null;
}

function headerAt(ev, axis) {
  const target = document.elementFromPoint(ev.clientX, ev.clientY);
  if (axis === "col") { const th = target?.closest?.("th.sh-ch"); return th ? Number(th.dataset.c) : null; }
  const th = target?.closest?.("th.sh-rh") || target?.closest?.("td[data-r]");
  return th ? Number(th.dataset.r) : null;
}

function dragLoop(onCell, onEnd = null, pick = cellAt) {
  let last = null;
  let timer = null;
  let lastEv = null;
  const hit = (ev) => {
    const h = pick(ev);
    if (h === null || h === undefined) return;
    const key = Array.isArray(h) ? h.join(",") : String(h);
    if (key !== last) { last = key; Array.isArray(h) ? onCell(...h) : onCell(h); }
  };
  const autoscroll = (ev) => {
    const rect = ui.scroller.getBoundingClientRect();
    let dx = 0;
    let dy = 0;
    if (ev.clientY < rect.top + HEAD_H + frozenRows.length * ROW_H + 6) dy = -ROW_H;
    else if (ev.clientY > rect.bottom - 8) dy = ROW_H;
    if (ev.clientX < rect.left + RH_W + 6) dx = -40;
    else if (ev.clientX > rect.right - 8) dx = 40;
    clearInterval(timer);
    timer = null;
    if (dx || dy) {
      timer = setInterval(() => {
        ui.scroller.scrollTop += dy;
        ui.scroller.scrollLeft += dx;
        renderBody();
        if (lastEv) hit(lastEv);
      }, 45);
    }
  };
  const move = (ev) => { lastEv = ev; hit(ev); autoscroll(ev); };
  const up = () => {
    clearInterval(timer);
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
    onEnd?.();
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
}

function onTableDown(e) {
  if (e.button !== 0 && e.button !== 2) return;
  const t = e.target;
  if (t.closest("tfoot")) return;
  if (t.classList.contains("sh-resize")) { if (e.button === 0) startResize(e, Number(t.dataset.c)); return; }
  if (t.classList.contains("sh-fill")) { if (e.button === 0) startFill(e); return; }
  if (t.closest(".sh-corner")) { e.preventDefault(); finishEditing(); selectAll(); focusGrid(); return; }
  const ch = t.closest("th.sh-ch");
  if (ch) { headerDown(e, "col", Number(ch.dataset.c)); return; }
  const rh = t.closest("th.sh-rh");
  if (rh) { headerDown(e, "row", Number(rh.dataset.r)); return; }
  const td = t.closest("td[data-c]");
  if (!td) return;
  if (editing?.inCell && t === editing.input) return;
  cellDown(e, Number(td.dataset.c), Number(td.dataset.r));
}

function cellDown(e, c, r) {
  if (e.button === 2) { if (!inSel(c, r)) { finishEditing(); select(c, r, { keep: true }); } return; }
  if (editing && canPoint()) {
    e.preventDefault();
    editing.pointAnchor = [c, r];
    pointAt(c, r);
    dragLoop((cc, rr) => { if (editing?.pointAnchor) pointAt(editing.pointAnchor[0], editing.pointAnchor[1], cc, rr); });
    return;
  }
  if (editing) commitEdit({ refocus: false });
  e.preventDefault();
  ui.draw?.clearSelection();
  focusGrid();
  if (e.shiftKey) select(c, r, { extend: true, keep: true });
  else select(c, r, { keep: true });
  dragLoop((cc, rr) => select(cc, rr, { extend: true, keep: true }));
}

function headerDown(e, axis, idx) {
  if (e.button === 2) { if (!lineSelected(axis, idx)) { finishEditing(); selectLine(axis, idx, idx); } return; }
  finishEditing();
  e.preventDefault();
  focusGrid();
  const start = e.shiftKey ? (axis === "col" ? sel.ac : sel.ar) : idx;
  selectLine(axis, start, idx);
  dragLoop((i) => selectLine(axis, start, i), null, (ev) => headerAt(ev, axis));
}

function startResize(e, c) {
  e.preventDefault();
  e.stopPropagation();
  finishEditing();
  if (guardLocked()) return;
  const grip = e.target;
  grip.classList.add("is-drag");
  const startX = e.clientX;
  const startW = colW(c);
  let w = startW;
  const col = ui.colgroup.children[c + 1];
  const total = colX[sheet().cols];
  const move = (ev) => {
    w = clamp(Math.round(startW + ev.clientX - startX), MIN_W, MAX_W);
    col.style.width = `${w}px`;
    ui.table.style.width = `${RH_W + total - startW + w}px`;
  };
  const up = () => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
    grip.classList.remove("is-drag");
    if (w !== startW) snapshotChange(`Resize column ${indexToCol(c)}`, () => { sheet().colw[indexToCol(c)] = w; });
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
}

function autoFit(c) {
  let w = measureText(indexToCol(c)) + 28;
  const sh = sheet();
  for (const [ref, cc] of positions) {
    if (cc !== c) continue;
    const cell = sh.cells[ref];
    w = Math.max(w, measureText(formatValue(values[ref] ?? null, cell?.fmt || "general"), cell?.b) + 20);
  }
  const width = clamp(Math.ceil(w), MIN_W, 480);
  snapshotChange(`Fit column ${indexToCol(c)}`, () => { sheet().colw[indexToCol(c)] = width; });
}

function onTableDblClick(e) {
  const t = e.target;
  if (t.classList.contains("sh-resize")) { autoFit(Number(t.dataset.c)); return; }
  if (t.classList.contains("sh-fill")) { fillDownToData(); return; }
  const td = t.closest("td[data-c]");
  if (!td || (editing?.inCell && t === editing.input)) return;
  select(Number(td.dataset.c), Number(td.dataset.r), { keep: true });
  beginEdit({ inCell: true });
}

function onTableContext(e) {
  const t = e.target;
  const ch = t.closest("th.sh-ch");
  const rh = t.closest("th.sh-rh");
  const td = t.closest("td[data-c]");
  if (!ch && !rh && !td) return;
  e.preventDefault();
  finishEditing();
  if (ch) { const c = Number(ch.dataset.c); if (!lineSelected("col", c)) selectLine("col", c, c); colMenu(e.clientX, e.clientY, c); return; }
  if (rh) { const r = Number(rh.dataset.r); if (!lineSelected("row", r)) selectLine("row", r, r); rowMenu(e.clientX, e.clientY, r); return; }
  const c = Number(td.dataset.c);
  const r = Number(td.dataset.r);
  if (!inSel(c, r)) select(c, r, { keep: true });
  cellMenu(e.clientX, e.clientY);
}

/* ------------------------------------------------------------------- context menus */
function cellMenu(x, y) {
  const [c1, r1, c2, r2] = selRange();
  const nr = r2 - r1 + 1;
  const nc = c2 - c1 + 1;
  contextMenu(x, y, [
    { label: "Cut", icon: "cut", shortcut: "Ctrl+X", action: () => menuCopy(true) },
    { label: "Copy", icon: "copy", shortcut: "Ctrl+C", action: () => menuCopy(false) },
    { label: "Paste", icon: "paste", shortcut: "Ctrl+V", action: () => menuPaste() },
    { sep: true },
    { label: nr > 1 ? `Insert ${nr} rows above` : "Insert row above", icon: "rowAbove", action: () => insertRows(false) },
    { label: nr > 1 ? `Insert ${nr} rows below` : "Insert row below", icon: "rowBelow", action: () => insertRows(true) },
    { label: nc > 1 ? `Insert ${nc} columns left` : "Insert column left", icon: "colLeft", action: () => insertCols(false) },
    { label: nc > 1 ? `Insert ${nc} columns right` : "Insert column right", icon: "colRight", action: () => insertCols(true) },
    { label: nr > 1 ? `Delete ${nr} rows` : "Delete row", icon: "rowDelete", danger: true, action: () => deleteRows() },
    { label: nc > 1 ? `Delete ${nc} columns` : "Delete column", icon: "colDelete", danger: true, action: () => deleteCols() },
    { sep: true },
    { label: "Clear contents", icon: "trash", shortcut: "Del", action: () => clearContents() },
    { label: "Clear formatting", icon: "close", action: () => clearFormatting() },
    { sep: true },
    { label: "Sort A → Z", icon: "sortAsc", action: () => sortBy(false) },
    { label: "Sort Z → A", icon: "sortDesc", action: () => sortBy(true) },
    { label: "Filter by this value", icon: "filter", action: () => filterByValue() },
    { sep: true },
    { label: "Chart from selection", icon: "chart", action: () => chartDialog() },
    { label: "Colour scale", icon: "palette", action: () => addCf(CF_PRESETS[0]) },
    { label: "Data bars", icon: "chart", action: () => addCf(CF_PRESETS[4]) },
  ]);
}

function colMenu(x, y, c) {
  const [c1, , c2] = selRange();
  const n = c2 - c1 + 1;
  contextMenu(x, y, [
    { title: n > 1 ? `Columns ${indexToCol(c1)}-${indexToCol(c2)}` : `Column ${indexToCol(c)}` },
    { label: "Insert column left", icon: "colLeft", action: () => insertCols(false) },
    { label: "Insert column right", icon: "colRight", action: () => insertCols(true) },
    { label: n > 1 ? `Delete ${n} columns` : "Delete column", icon: "colDelete", danger: true, action: () => deleteCols() },
    { sep: true },
    { label: "Sort sheet A → Z", icon: "sortAsc", action: () => { sel.ac = c; sortBy(false); } },
    { label: "Sort sheet Z → A", icon: "sortDesc", action: () => { sel.ac = c; sortBy(true); } },
    { label: "Filter this column…", icon: "filter", action: () => { sel.ac = c; filterDialog(); } },
    { sep: true },
    { label: "Fit width to content", icon: "fit", action: () => autoFit(c) },
    { label: "Clear contents", icon: "trash", action: () => clearContents() },
  ]);
}

function rowMenu(x, y, r) {
  const [, r1, , r2] = selRange();
  const n = r2 - r1 + 1;
  const fz = sheet().freeze || 0;
  contextMenu(x, y, [
    { title: n > 1 ? `Rows ${r1 + 1}-${r2 + 1}` : `Row ${r + 1}` },
    { label: "Insert row above", icon: "rowAbove", action: () => insertRows(false) },
    { label: "Insert row below", icon: "rowBelow", action: () => insertRows(true) },
    { label: n > 1 ? `Delete ${n} rows` : "Delete row", icon: "rowDelete", danger: true, action: () => deleteRows() },
    { sep: true },
    { label: fz === r + 1 ? "Unfreeze rows" : `Freeze rows 1-${r + 1}`, icon: "freeze", action: () => freezeAbove(fz === r + 1 ? 0 : r + 1) },
    { label: "Clear contents", icon: "trash", action: () => clearContents() },
  ]);
}

/* =================================================================== keyboard */
function onSinkKey(e) {
  if (e.isComposing || e.keyCode === 229) return;
  const k = keyCombo(e);
  const map = {
    arrowup: () => moveBy(-1, 0), arrowdown: () => moveBy(1, 0), arrowleft: () => moveBy(0, -1), arrowright: () => moveBy(0, 1),
    "shift+arrowup": () => extendBy(-1, 0), "shift+arrowdown": () => extendBy(1, 0), "shift+arrowleft": () => extendBy(0, -1), "shift+arrowright": () => extendBy(0, 1),
    "ctrl+arrowup": () => jump(0, -1), "ctrl+arrowdown": () => jump(0, 1), "ctrl+arrowleft": () => jump(-1, 0), "ctrl+arrowright": () => jump(1, 0),
    "ctrl+shift+arrowup": () => jump(0, -1, true), "ctrl+shift+arrowdown": () => jump(0, 1, true), "ctrl+shift+arrowleft": () => jump(-1, 0, true), "ctrl+shift+arrowright": () => jump(1, 0, true),
    tab: () => advance(0, 1), "shift+tab": () => advance(0, -1), enter: () => advance(1, 0), "shift+enter": () => advance(-1, 0),
    home: () => select(0, sel.ar), "ctrl+home": () => select(0, rowOrder[0] ?? 0),
    "ctrl+end": () => { const [uc, ur] = usedBounds(sheet().cells); select(Math.max(0, uc - 1), Math.max(0, ur - 1)); },
    pagedown: () => moveBy(pageRows(), 0), pageup: () => moveBy(-pageRows(), 0),
    "shift+pagedown": () => extendBy(pageRows(), 0), "shift+pageup": () => extendBy(-pageRows(), 0),
    f2: () => beginEdit({ inCell: true }), delete: () => clearContents(), backspace: () => clearContents(),
    escape: () => { if (clip) { clip = null; mark("copied", null); } else if (isFullscreen()) toggleFullscreen(false); closeMenu(); },
    // NEURONYX / Excel-style structure keys: Alt+Shift+arrows insert rows / columns, Alt+Shift+Del / Backspace delete
    "alt+shift+arrowup": () => insertRows(false), "alt+shift+arrowdown": () => insertRows(true),
    "alt+shift+arrowleft": () => insertCols(false), "alt+shift+arrowright": () => insertCols(true),
    "alt+shift+delete": () => deleteRows(), "alt+shift+backspace": () => deleteCols(),
    "ctrl+shift+f": () => toggleFullscreen(),
    "ctrl+a": () => selectAll(), "ctrl+z": () => doUndo(), "ctrl+y": () => doRedo(), "ctrl+shift+z": () => doRedo(),
    "ctrl+b": () => toggleFlag("b"), "ctrl+i": () => toggleFlag("i"), "ctrl+u": () => toggleFlag("u"),
    "ctrl+d": () => fillDown(), "ctrl+r": () => fillRight(), "ctrl+s": () => saveNow(),
    "ctrl+space": () => selectLine("col", sel.ax, sel.fx), "shift+space": () => selectLine("row", sel.ay, sel.fy),
    "ctrl+shift+l": () => filterDialog(), "alt+=": () => autoSum(), "shift+?": () => showShortcuts(), "?": () => showShortcuts(),
  };
  const fn = map[k];
  if (fn) { e.preventDefault(); fn(); return; }
  if (k === "ctrl+c" || k === "ctrl+x" || k === "ctrl+v") return;
  if (e.key && e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); beginEdit({ initial: e.key }); }
}

function onDocKey(e) {
  if (document.querySelector(".dialog-backdrop")) return;
  if (e.target === ui.sink || (editing && e.target === editing.input)) return;
  if (isEditable(e.target)) {
    if (keyCombo(e) === "ctrl+s") { e.preventDefault(); saveNow(); }
    return;
  }
  const k = keyCombo(e);
  if (k === "ctrl+z") { e.preventDefault(); doUndo(); } else if (k === "ctrl+y" || k === "ctrl+shift+z") { e.preventDefault(); doRedo(); } else if (k === "ctrl+s") { e.preventDefault(); saveNow(); } else if (k === "shift+?" || k === "?") { e.preventDefault(); showShortcuts(); } else if (k === "f" || k === "ctrl+shift+f") { e.preventDefault(); toggleFullscreen(); } else if (k === "escape" && isFullscreen()) { e.preventDefault(); toggleFullscreen(false); } else if (k.startsWith("arrow") || k.startsWith("alt+shift+") || k === "enter" || k === "f2") { focusGrid(); onSinkKey(e); }
}

async function saveNow() {
  finishEditing();
  const ok = await saver.saveNow({ note: "saved" });
  if (ok) hint(`Saved · version ${saver.version}`, 1500);
}

function showShortcuts() {
  shortcutsHelp("Spreadsheet shortcuts", [
    { title: "Move & select", items: [["Arrows", "Move"], ["Shift+Arrows", "Extend the selection"], ["Ctrl+Arrows", "Jump to the edge of the data"],
      ["Tab / Shift+Tab", "Next / previous cell"], ["Enter / Shift+Enter", "Down / up (inside a selection: next cell)"], ["Ctrl+A", "Select all"],
      ["Ctrl+Space / Shift+Space", "Select column / row"], ["Ctrl+Home / Ctrl+End", "First cell / last used cell"], ["PageUp / PageDown", "One screen up / down"]] },
    { title: "Edit", items: [["Type / F2", "Edit the cell (F2 keeps the content)"], ["=", "Start a formula - click cells to insert references"],
      ["Ctrl+Enter", "Fill the whole selection with the entry"], ["Esc", "Cancel editing"], ["Delete", "Clear contents"],
      ["Ctrl+C / Ctrl+X / Ctrl+V", "Copy / cut / paste (formulas adjust)"], ["Ctrl+D / Ctrl+R", "Fill down / right"], ["Alt+=", "AutoSum"],
      ["Ctrl+Z / Ctrl+Y", "Undo / redo"]] },
    { title: "Rows & columns", items: [["Alt+Shift+↑ / Alt+Shift+↓", "Insert a row above / below"], ["Alt+Shift+← / Alt+Shift+→", "Insert a column left / right"], ["Alt+Shift+Delete", "Delete the selected rows"], ["Alt+Shift+Backspace", "Delete the selected columns"]] },
    { title: "Format & data", items: [["Ctrl+B / Ctrl+I / Ctrl+U", "Bold / italic / underline"], ["Ctrl+Shift+L", "Filter rows"], ["Ctrl+S", "Save a version now"], ["F (no cell focused) / Ctrl+Shift+F", "Fullscreen grid (Esc leaves it)"], ["?", "This help"]] },
    { title: "Shapes & pictures", items: [["Click", "Select a shape or picture over the cells"], ["Drag / handles", "Move, resize, rotate"], ["Double-click / Enter", "Edit text · crop a picture"], ["Delete", "Delete it"], ["Ctrl+D", "Duplicate"], ["Esc", "Back to the cells"]] },
  ]);
}

/* =================================================================== charts */
/** charts.js alpha() reads only the first 3 digits of #rrggbb colours (regex alternation order), so translucent
    fills come out in the wrong hue. Recompute them from the real palette colours (idempotent once fixed upstream). */
function fixChartColors(cfg, spec) {
  const pal = paletteColors(spec.palette || "brand", null);
  const fix = (val, base) => {
    const m = /^rgba\(\s*\d+,\s*\d+,\s*\d+,\s*([\d.]+)\)$/.exec(String(val || ""));
    return m && /^#[0-9a-f]{6}$/i.test(base || "") ? rgba(base, Number(m[1])) : val;
  };
  for (const ds of cfg.data?.datasets || []) {
    if (Array.isArray(ds.backgroundColor)) ds.backgroundColor = ds.backgroundColor.map((v, k) => fix(v, pal[k % pal.length]));
    else if (typeof ds.borderColor === "string") ds.backgroundColor = fix(ds.backgroundColor, ds.borderColor);
  }
  return cfg;
}

function drawChart(canvas, spec, opts) {
  if (!window.Chart) return renderChart(canvas, spec, opts);
  window.Chart.getChart(canvas)?.destroy();
  return new window.Chart(canvas, fixChartColors(chartConfig(spec, opts), spec));
}

function chartSpec(ch) {
  const data = chartFromRange(values, ch.range || "A1", { series: ch.series || "cols" });
  return { kind: ch.type || "bar", title: ch.title || "", palette: ch.palette || "brand", trend: !!ch.trend, legend: true, ...data };
}

function defaultChartRange() {
  const [c1, r1, c2, r2] = effectiveRange();
  return rangeStr(c1, r1, c2, r2);
}

function guessChart(rangeText) {
  const spec = chartFromRange(values, rangeText, { series: "cols" });
  const firstHeader = spec.series[0]?.name;
  const title = spec.series.length === 1 && firstHeader && !/^Series \d+$/.test(firstHeader) ? firstHeader : "";
  let type = "bar";
  if (spec.labels.length > 14) type = "line";
  else if (spec.series.length === 1 && spec.labels.length <= 6 && spec.series[0].data.every((v) => v === null || v >= 0)) type = "doughnut";
  else if (spec.series.length >= 3) type = "combo";
  return { type, title };
}

function fillInsight(node, spec) {
  node.replaceChildren();
  const s = spec.series[0];
  const pts = (s?.data || []).map((v, i) => [spec.labels[i] ?? String(i + 1), v]).filter(([, v]) => typeof v === "number");
  if (!pts.length) { node.textContent = "No numbers in this range yet."; return; }
  const hi = pts.reduce((a, b) => (b[1] > a[1] ? b : a));
  const lo = pts.reduce((a, b) => (b[1] < a[1] ? b : a));
  const total = pts.reduce((a, [, v]) => a + v, 0);
  const b = (t) => el("b", { text: t });
  node.append("▲ Highest ", b(String(hi[0])), ` (${nf.format(hi[1])}) · ▼ Lowest `, b(String(lo[0])), ` (${nf.format(lo[1])}) · Σ ${nf.format(total)}`);
  if (pts.length > 2) {
    const trend = linearTrend(s.data).filter((x) => x !== null);
    const first = pts[0][1];
    const last = pts[pts.length - 1][1];
    const slope = trend.length > 1 ? trend[trend.length - 1] - trend[0] : 0;
    const change = first !== 0 ? ((last - first) / Math.abs(first)) * 100 : null;
    node.append(` · ${slope >= 0 ? "↗ rising" : "↘ falling"} trend${change !== null ? ` (${change >= 0 ? "+" : ""}${change.toFixed(1)}% first → last)` : ""}`);
  }
  if (spec.series.length > 1) {
    const sums = spec.series.map((x) => [x.name, x.data.reduce((a, v) => a + (typeof v === "number" ? v : 0), 0)]);
    const lead = sums.reduce((a, x) => (x[1] > a[1] ? x : a));
    node.append(" · leader ", b(String(lead[0])), ` (Σ ${nf.format(lead[1])})`);
  }
}

async function chartDialog(existing = null) {
  finishEditing();
  if (guardLocked()) return;
  const sh = sheet();
  if (!existing && sh.charts.length >= MAX_CHARTS) { toast(`At most ${MAX_CHARTS} charts per sheet.`, { level: "warn" }); return; }
  const range0 = existing ? existing.range : defaultChartRange();
  const guess = existing ? null : guessChart(range0);
  const spec = existing ? { ...existing } : { id: uid("ch"), type: guess.type, title: guess.title, range: range0, series: "cols", trend: false, palette: "brand", w: 480, h: 300 };
  const kinds = el("div", { class: "sh-kinds", role: "radiogroup", "aria-label": "Chart type" });
  const kindBtns = {};
  const title = el("input", { class: "input", maxlength: "300", placeholder: "Chart title", "aria-label": "Title" });
  title.value = spec.title || "";
  const range = el("input", { title: "The cells the chart shows, e.g. A1:D13", class: "input font-mono uppercase", maxlength: "24", "aria-label": "Data range" });
  range.value = spec.range;
  const series = el("select", { title: "Is each data row in a column or in a row?", class: "input", "aria-label": "Series" },
    el("option", { value: "cols", text: "Columns (first row = names)" }), el("option", { value: "rows", text: "Rows (first column = names)" }));
  series.value = spec.series || "cols";
  const pal = el("select", { title: "The colours of the chart", class: "input", "aria-label": "Colours" });
  for (const p of PALETTES) pal.append(el("option", { value: p, text: p[0].toUpperCase() + p.slice(1) }));
  pal.value = PALETTES.includes(spec.palette) ? spec.palette : PALETTES[0];
  const trend = el("input", { title: "Draw a line that shows the direction", type: "checkbox", "aria-label": "Trend line" });
  trend.checked = !!spec.trend;
  const canvas = el("canvas", { role: "img", "aria-label": "Chart preview" });
  const box = el("div", { class: "sh-chart-preview" }, canvas);
  const insight = el("div", { class: "sh-chart-insight px-0" });
  const errorLine = el("p", { class: "text-xs text-bad hidden" });
  const preview = debounce(() => {
    let ok = true;
    try { parseRange(range.value.trim().toUpperCase()); } catch { ok = false; }
    errorLine.textContent = ok ? "" : "Use a range like A1:D7.";
    errorLine.classList.toggle("hidden", ok);
    if (!ok) return;
    Object.assign(spec, { title: title.value.trim(), range: range.value.trim().toUpperCase().replace(/\$/g, ""), series: series.value, palette: pal.value, trend: trend.checked });
    const data = chartSpec(spec);
    drawChart(canvas, data, { dark: isDark(), animate: false });
    fillInsight(insight, data);
  }, 120);
  for (const [k, labelText] of Object.entries(KIND_LABELS)) {
    const b = el("button", { title: "Draw the chart this way", type: "button", class: "sh-kind", role: "radio" }, icon(KIND_ICONS[k] || "chart", "size-4 shrink-0"), el("span", { text: labelText }));
    b.setAttribute("aria-pressed", String(k === spec.type));
    b.addEventListener("click", () => {
      spec.type = k;
      for (const [kk, bb] of Object.entries(kindBtns)) bb.setAttribute("aria-pressed", String(kk === k));
      preview();
    });
    kindBtns[k] = b;
    kinds.append(b);
  }
  for (const n of [title, range]) n.addEventListener("input", preview);
  for (const n of [series, pal, trend]) n.addEventListener("change", preview);
  const body = el("div", { class: "space-y-3" }, kinds,
    el("div", { class: "sh-form" },
      el("label", {}, "Title", title), el("label", {}, "Data range", range),
      el("label", {}, "Series in", series), el("label", {}, "Colours", pal),
      el("label", { class: "sh-check sh-full" }, trend, "Add a trend line (linear fit of the first series)")),
    errorLine, box, insight);
  const shown = dialog({ title: existing ? "Edit chart" : "Chart from selection", body, wide: true,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: existing ? "Save chart" : "Insert chart", value: true, kind: "primary" }] });
  requestAnimationFrame(() => requestAnimationFrame(preview));
  const ok = await shown;
  window.Chart?.getChart?.(canvas)?.destroy();
  if (ok !== true) { focusGrid(); return; }
  let rg;
  try { rg = parseRange(range.value.trim().toUpperCase().replace(/\$/g, "")); } catch { toast("That data range is not valid (e.g. A1:D7).", { level: "error" }); return; }
  const clean = {
    id: spec.id, type: spec.type, title: title.value.trim().slice(0, 300), range: rangeStr(...rg), series: series.value,
    trend: trend.checked, palette: pal.value, w: clamp(Number(spec.w) || 480, 120, 3000), h: clamp(Number(spec.h) || 300, 100, 2000),
  };
  snapshotChange(existing ? "Edit chart" : "Insert chart", () => {
    const list = sheet().charts;
    const i = list.findIndex((x) => x.id === clean.id);
    if (i >= 0) list[i] = clean; else list.push(clean);
  });
  openCharts(true, clean.id);
  focusGrid();
}

/** Open the charts panel automatically when the visible sheet has charts (unless the user closed it). */
function autoOpenCharts() {
  if (!chartsOpen && !chartsUserClosed && (sheet().charts || []).length) openCharts(true);
}

function openCharts(on, focusId = null, { user = false } = {}) {
  if (user) chartsUserClosed = !on;
  chartsOpen = on;
  ui.charts.hidden = !on;
  setPressed(ui.chartsToggle, on);
  renderCharts(true);
  if (focusId) {
    requestAnimationFrame(() => {
      const card = ui.charts.querySelector(`[data-id="${CSS.escape(focusId)}"]`);
      if (card) { card.scrollIntoView({ behavior: smooth(), block: "nearest" }); card.classList.add("is-focus"); setTimeout(() => card.classList.remove("is-focus"), 1400); }
    });
  }
}

const scheduleCharts = debounce(() => renderCharts(false), 220);
let chartSig = "";
const chartsSignature = () => `${sheet().id}|${isDark()}|${JSON.stringify((sheet().charts || []).map((c) => [c.id, c.type, c.range, c.series, c.palette, c.trend, c.title, c.h]))}`;

/** New values for the charts already on screen: data is swapped in place so Chart.js animates the change. */
function refreshChartData() {
  for (const card of ui.charts.querySelectorAll(".sh-chart-card")) {
    const ch = (sheet().charts || []).find((x) => x.id === card.dataset.id);
    if (!ch) continue;
    const spec = chartSpec(ch);
    const inst = window.Chart?.getChart?.(card.querySelector("canvas"));
    if (inst) {
      const cfg = fixChartColors(chartConfig(spec, { dark: isDark(), animate: true }), spec);
      inst.data = cfg.data;
      inst.update();
    }
    const insight = card.querySelector(".sh-chart-insight");
    if (insight) fillInsight(insight, spec);
  }
}

function renderCharts(force = false) {
  if (!ui.charts || ui.charts.hidden || !book) return;
  const sh = sheet();
  const list = sh.charts || [];
  const sig = chartsSignature();
  if (!force && sig === chartSig && list.length && ui.charts.querySelector(".sh-chart-card")) { refreshChartData(); return; }
  chartSig = sig;
  for (const canvas of ui.charts.querySelectorAll("canvas")) window.Chart?.getChart?.(canvas)?.destroy();
  const headRow = el("div", { class: "sh-charts-head" }, el("h3", { text: `Charts · ${sh.name}` }), el("span", { class: "ot-spacer" }),
    tbtn("plus", "Chart from selection", () => chartDialog(), { label: "New" }),
    tbtn("close", "Hide charts", () => openCharts(false, null, { user: true })));
  if (!list.length) {
    const create = el("button", { title: "Draw a chart from the selected cells", type: "button", class: "btn btn-sm btn-primary", text: "Chart from selection" });
    create.addEventListener("click", () => chartDialog());
    ui.charts.replaceChildren(headRow, el("div", { class: "sh-charts-empty" }, icon("chart", "size-8"),
      el("p", { text: "Select a block with labels in the first column and numbers next to them, then make a chart. Charts update live as the numbers change." }), create));
    return;
  }
  const cards = list.map((ch) => chartCard(ch, !seenCharts.has(ch.id)));
  ui.charts.replaceChildren(headRow, ...cards);
}

function chartCard(ch, animate) {
  const spec = chartSpec(ch);
  const canvas = el("canvas", { role: "img", "aria-label": ch.title || KIND_LABELS[ch.type] || "Chart" });
  const box = el("div", { class: "sh-chart-box" }, canvas);
  box.style.height = `${clamp(ch.h || 300, 160, 640)}px`;
  const rangeChip = el("button", { type: "button", class: "sh-chart-range", text: ch.range, title: "Select the data of this chart" });
  rangeChip.addEventListener("click", () => {
    try { sel = rangeSel(parseRange(ch.range)); ensureVisible(sel.ac, sel.ar); paintSelection(); focusGrid(); } catch { /* invalid range */ }
  });
  const head = el("div", { class: "sh-chart-head" }, icon(KIND_ICONS[ch.type] || "chart", "size-4 text-ink-faint shrink-0"),
    el("div", { class: "sh-chart-title", text: ch.title || KIND_LABELS[ch.type] || "Chart" }), rangeChip);
  const insight = el("div", { class: "sh-chart-insight" });
  fillInsight(insight, spec);
  const grip = el("div", { class: "sh-chart-grip", title: "Drag to change the height" });
  grip.addEventListener("pointerdown", (e) => resizeChart(e, ch, box, grip));
  const foot = el("div", { class: "sh-chart-foot" },
    tbtn("drawing", "Edit chart", () => chartDialog(ch)),
    tbtn("duplicate", "Duplicate chart", () => duplicateChart(ch)),
    tbtn("fit", "Small / medium / large", () => cycleChartSize(ch)),
    el("span", { class: "ot-spacer" }),
    tbtn("trash", "Delete chart", () => deleteChart(ch)));
  const card = el("article", { class: "sh-chart-card", dataset: { id: ch.id } }, head, box, insight, grip, foot);
  card.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    contextMenu(e.clientX, e.clientY, [
      { label: "Edit chart…", icon: "drawing", action: () => chartDialog(ch) },
      { label: "Duplicate", icon: "duplicate", action: () => duplicateChart(ch) },
      { label: "Select its data", icon: "grid", action: () => rangeChip.click() },
      { sep: true },
      { label: "Delete chart", icon: "trash", danger: true, action: () => deleteChart(ch) },
    ]);
  });
  requestAnimationFrame(() => {
    if (!canvas.isConnected) return;
    drawChart(canvas, spec, { dark: isDark(), animate });
    seenCharts.add(ch.id);
  });
  return card;
}

function resizeChart(e, ch, box, grip) {
  e.preventDefault();
  if (guardLocked()) return;
  grip.setPointerCapture(e.pointerId);
  grip.classList.add("is-drag");
  const startY = e.clientY;
  const startH = clamp(ch.h || 300, 160, 640);
  let h = startH;
  const move = (ev) => { h = clamp(Math.round(startH + ev.clientY - startY), 160, 640); box.style.height = `${h}px`; window.Chart?.getChart?.(box.querySelector("canvas"))?.resize(); };
  const up = () => {
    grip.removeEventListener("pointermove", move);
    grip.removeEventListener("pointerup", up);
    grip.classList.remove("is-drag");
    if (h !== startH) snapshotChange("Resize chart", () => { const c = sheet().charts.find((x) => x.id === ch.id); if (c) c.h = h; });
  };
  grip.addEventListener("pointermove", move);
  grip.addEventListener("pointerup", up);
}

function cycleChartSize(ch) {
  const sizes = [[360, 220], [480, 300], [640, 420]];
  const i = sizes.findIndex(([, h]) => h === ch.h);
  const [w, h] = sizes[(i + 1) % sizes.length];
  snapshotChange("Chart size", () => { const c = sheet().charts.find((x) => x.id === ch.id); if (c) { c.w = w; c.h = h; } });
}

function duplicateChart(ch) {
  if (sheet().charts.length >= MAX_CHARTS) { toast(`At most ${MAX_CHARTS} charts per sheet.`, { level: "warn" }); return; }
  const copy = { ...ch, id: uid("ch"), title: ch.title ? `${ch.title} (copy)`.slice(0, 300) : "" };
  snapshotChange("Duplicate chart", () => { const list = sheet().charts; list.splice(list.findIndex((x) => x.id === ch.id) + 1, 0, copy); });
}

function deleteChart(ch) {
  if (snapshotChange("Delete chart", () => { sheet().charts = sheet().charts.filter((x) => x.id !== ch.id); })) {
    toast("Chart deleted.", { level: "info", action: { label: "Undo", run: () => doUndo() } });
  }
}

/* =================================================================== floating shapes, pictures and text boxes */
/** The canvas over the cells follows the grid size; hidden while a filter hides rows (positions are per row). */
function syncDrawLayer({ reload = true } = {}) {
  if (!ui.draw || !book) return;
  const sh = sheet();
  ui.draw.resize(Math.max(10, colX[sh.cols] || DEF_W), Math.max(10, sh.rows * ROW_H));
  ui.drawHost.hidden = !!sh.filter;
  if (reload) ui.draw.load(sh.elements || []);
}

function setSheetElements(sh, els) {
  if (els.length) sh.elements = els; else delete sh.elements;
}

/** Element changes recorded by the canvas, scoped to the sheet they happened on (undo switches back to it). */
function commitElements(label, before, after, merge) {
  const sid = sheet().id;
  history.push({ label, merge: merge ? `${merge}@${sid}` : null, undo: () => applyElements(sid, before), redo: () => applyElements(sid, after) });
}

function applyElements(sid, state) {
  const idx = book.sheets.findIndex((s) => s.id === sid);
  if (idx < 0) return;
  setSheetElements(book.sheets[idx], JSON.parse(state));
  if (idx !== book.active) switchSheet(idx); else ui.draw.load(book.sheets[idx].elements || []);
  saver?.markDirty();
}

function onDrawChange(label) {
  if (label === "edit-start" || label === "edit-stop") return;
  setSheetElements(sheet(), ui.draw.getElements());
  saver?.markDirty();
}

/** Where new objects go: next to the active cell. */
function anchorPoint() {
  return { x: Math.round((colX[sel.ac] || 0) + 8), y: Math.round(sel.ar * ROW_H + 8) };
}

function addObject(element, label) {
  if (guardLocked()) return;
  finishEditing();
  if (sheet().filter) { toast("Clear the filter first - pictures and shapes are hidden while rows are filtered.", { level: "warn" }); return; }
  if ((sheet().elements || []).length >= (META.limits?.elements || 200)) { toast("This sheet has the maximum number of shapes and pictures.", { level: "warn" }); return; }
  ui.draw.add(element, { label });
  ui.draw.focus();
}

function addShape(shape) {
  const line = shape === "line" || shape === "arrow";
  addObject(makeElement("shape", { shape, ...anchorPoint(), w: line ? 220 : 160, h: line ? 24 : 100, ...(line ? {} : { paras: [] }) }), `Add ${shape}`);
}

function addTextBox() {
  addObject(makeElement("text", { ...anchorPoint(), w: 260, h: 64, paras: [{ runs: [{ t: "Text" }] }], style: { fs: 18, font: "body", align: "left", valign: "top", fill: "#ffffff" } }), "Add text box");
  const id = ui.draw.selected()[0];
  if (id) setTimeout(() => ui.draw.editText(id), 30);
}

function pictureBox(w, h, max = 420) {
  const iw = Number(w) || 400; const ih = Number(h) || 300;
  const s = Math.min(1, max / Math.max(iw, ih));
  return { ...anchorPoint(), w: Math.max(24, Math.round(iw * s)), h: Math.max(18, Math.round(ih * s)) };
}

async function addPicture() {
  const img = await pickImage({ title: "Picture on the sheet" });
  if (img) addObject(makeElement("image", { ...pictureBox(img.width, img.height), src: img.url }), "Add picture");
}

async function addFluxPicture() {
  const head = sheet().name || "";
  const res = await generateFlux({ aspect: "4:3", purpose: "image", prompt: book.title ? `${book.title}${head ? `, ${head}` : ""}` : "" });
  if (res) addObject(makeElement("image", { ...pictureBox(res.width || 1024, res.height || 768), src: res.url }), "Add FLUX picture");
}

async function addPictureFiles(files) {
  const f = [...(files || [])].find((x) => x.type?.startsWith("image/"));
  if (!f) return;
  hint(`Uploading ${f.name || "picture"}… (virus scan)`);
  try {
    const img = await uploadImage(f);
    addObject(makeElement("image", { ...pictureBox(img.width, img.height), src: img.url }), "Paste picture");
  } catch (e) { toast(e.message, { level: "error", title: "Picture not added" }); }
}

function shapesPopover(anchor) {
  finishEditing();
  const grid = el("div", { class: "sh-shape-grid" });
  for (const shape of META.shapes || []) {
    const label = { roundRect: "Rounded rectangle", blockArrow: "Block arrow" }[shape] || shape[0].toUpperCase() + shape.slice(1);
    const b = el("button", { type: "button", class: "sh-shape-btn", title: label, "aria-label": label }, icon(shape, "size-6"), el("span", { text: label }));
    b.addEventListener("click", () => { closePopover(); addShape(shape); });
    grid.append(b);
  }
  popover(anchor, el("div", {}, el("div", { class: "o-pop-title", text: "Shape over the cells" }), grid));
}

function pictureMenu(anchor) {
  finishEditing();
  const r = anchor.getBoundingClientRect();
  contextMenu(r.left, r.bottom + 6, [
    { label: "From the workspace / upload…", icon: "image", action: () => addPicture() },
    { label: fluxAvailable() ? "Generate picture (FLUX)…" : `Generate picture (FLUX) - unavailable: ${fluxReason()}`, icon: "sparkles", disabled: !fluxAvailable(), action: () => addFluxPicture() },
  ]);
}

function drawMenu(e) {
  contextMenu(e.clientX, e.clientY, ui.draw.defaultMenuItems());
}

/* =================================================================== fullscreen grid */
const isFullscreen = () => document.body.classList.contains("sh-full");

/** F / Ctrl+Shift+F / the button: the editor fills the screen (browser fullscreen when allowed); Esc leaves it. */
async function toggleFullscreen(on = !isFullscreen()) {
  finishEditing();
  document.body.classList.toggle("sh-full", on);
  setPressed(ui.fullBtn, on);
  try {
    if (on && !document.fullscreenElement && document.documentElement.requestFullscreen) await document.documentElement.requestFullscreen({ navigationUI: "hide" });
    else if (!on && document.fullscreenElement) await document.exitFullscreen();
  } catch { /* the maximised editor still works without the browser's fullscreen */ }
  if (on) hint("Fullscreen grid - press Esc to leave", 1800);
  requestAnimationFrame(() => { renderBody(true); focusGrid(); });
}

/* =================================================================== sheets (tabs) */
function renderTabs() {
  if (!ui.tabs) return;
  const nodes = book.sheets.map((sh, i) => {
    const b = el("button", { type: "button", class: `sh-tab${i === book.active ? " is-active" : ""}`, role: "tab", "aria-selected": String(i === book.active), draggable: "true",
      title: `${sh.name} - double-click to rename, drag to reorder, right-click for more` },
    sh.charts?.length ? el("i", { class: "sh-tab-dot", title: "Has charts" }) : null, el("span", { text: sh.name }));
    b.addEventListener("click", () => switchSheet(i));
    b.addEventListener("dblclick", () => renameSheet(i));
    b.addEventListener("contextmenu", (e) => { e.preventDefault(); tabMenu(e.clientX, e.clientY, i); });
    b.addEventListener("dragstart", (e) => { dragTab = i; b.classList.add("is-dragging"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", sh.name); });
    b.addEventListener("dragend", () => { dragTab = null; b.classList.remove("is-dragging"); $$(".sh-tab.is-drop", ui.tabs).forEach((x) => x.classList.remove("is-drop")); });
    b.addEventListener("dragover", (e) => { if (dragTab === null) return; e.preventDefault(); e.dataTransfer.dropEffect = "move"; b.classList.add("is-drop"); });
    b.addEventListener("dragleave", () => b.classList.remove("is-drop"));
    b.addEventListener("drop", (e) => { e.preventDefault(); b.classList.remove("is-drop"); const from = dragTab; dragTab = null; if (from !== null && from !== i) moveSheet(from, i); });
    return b;
  });
  const add = tbtn("plus", "Add a sheet", () => addSheet(), { cls: "sh-tab-add" });
  add.disabled = book.sheets.length >= MAX_SHEETS;
  const sh = sheet();
  ui.tabs.replaceChildren(...nodes, add, el("span", { class: "sh-tabs-info", text: `${sh.rows} rows × ${sh.cols} columns · ${book.sheets.length}/${MAX_SHEETS} sheets` }));
}

function switchSheet(i) {
  if (i === book.active || i < 0 || i >= book.sheets.length) return;
  finishEditing();
  rememberSel();
  book.active = i;
  sel = clampSel(sheetSel.get(sheet().id) || { ac: 0, ar: 0, ax: 0, ay: 0, fx: 0, fy: 0 });
  ui.scroller.scrollTop = 0;
  ui.scroller.scrollLeft = 0;
  recalc();
  renderGrid();
  renderTabs();
  renderCharts(true);
  autoOpenCharts();
  updateBanners();
  repaintMarks();
  focusGrid();
}

function addSheet() {
  if (book.sheets.length >= MAX_SHEETS) { toast(`At most ${MAX_SHEETS} sheets per workbook.`, { level: "warn" }); return; }
  const taken = new Set(book.sheets.map((s) => s.name.trim().toLowerCase()));
  let n = book.sheets.length + 1;
  while (taken.has(`sheet${n}`)) n += 1;
  snapshotChange("Add sheet", () => {
    rememberSel();
    book.sheets.push(newSheet(`Sheet${n}`));
    book.active = book.sheets.length - 1;
    sel = rangeSel([0, 0, 0, 0]);
  });
  ui.scroller.scrollTop = 0;
  focusGrid();
}

async function renameSheet(i) {
  const sh = book.sheets[i];
  const name = await promptDialog("Rename sheet", { label: "Sheet name (max 40 characters)", value: sh.name, okLabel: "Rename" });
  if (name === null) { focusGrid(); return; }
  const clean = cleanSheetName(name);
  if (!clean) { toast("A sheet needs a name.", { level: "warn" }); return; }
  if (book.sheets.some((s, j) => j !== i && s.name.trim().toLowerCase() === clean.toLowerCase())) { toast(`There is already a sheet called “${clean}”.`, { level: "warn" }); return; }
  snapshotChange("Rename sheet", () => {
    const old = book.sheets[i].name;
    book.sheets[i].name = clean;
    renameSheetInBook(book, old, clean);  // =Sales!B2 elsewhere follows the new name
  });
  focusGrid();
}

async function deleteSheet(i) {
  if (book.sheets.length <= 1) { hint("A workbook keeps at least one sheet.", 1800); return; }
  const sh = book.sheets[i];
  const ok = await confirmDialog(`Delete “${sh.name}”?`, "Its cells, charts and pictures are removed from this workbook; formulas on other sheets that refer to it show #REF!. You can undo it with Ctrl+Z, and every saved version stays in the history.", { danger: true, okLabel: "Delete sheet" });
  if (!ok) return;
  snapshotChange("Delete sheet", () => {
    const activeId = sheet().id;
    book.sheets.splice(i, 1);
    dropSheetInBook(book, sh.name);
    const idx = book.sheets.findIndex((s) => s.id === activeId);
    book.active = idx >= 0 ? idx : Math.max(0, i - 1);
    sel = clampSel(sheetSel.get(sheet().id) || rangeSel([0, 0, 0, 0]));
  });
  focusGrid();
}

function duplicateSheet(i) {
  if (book.sheets.length >= MAX_SHEETS) { toast(`At most ${MAX_SHEETS} sheets per workbook.`, { level: "warn" }); return; }
  snapshotChange("Duplicate sheet", () => {
    const src = book.sheets[i];
    const copy = structuredClone(src);
    copy.id = uid("sh");
    copy.name = uniqueName(`${src.name} (copy)`);
    copy.charts = (copy.charts || []).map((ch) => ({ ...ch, id: uid("ch") }));
    if (copy.elements) copy.elements = copy.elements.map((e) => ({ ...e, id: uid("e") }));
    rememberSel();
    book.sheets.splice(i + 1, 0, copy);
    book.active = i + 1;
  });
}

function moveSheet(from, to) {
  snapshotChange("Move sheet", () => {
    const activeId = sheet().id;
    const [s] = book.sheets.splice(from, 1);
    book.sheets.splice(to, 0, s);
    book.active = book.sheets.findIndex((x) => x.id === activeId);
  });
}

function tabMenu(x, y, i) {
  contextMenu(x, y, [
    { title: book.sheets[i].name },
    { label: "Rename…", icon: "drawing", action: () => renameSheet(i) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicateSheet(i) },
    { label: "Move left", icon: "outdent", disabled: i === 0, action: () => moveSheet(i, i - 1) },
    { label: "Move right", icon: "indent", disabled: i === book.sheets.length - 1, action: () => moveSheet(i, i + 1) },
    { sep: true },
    { label: "Add a sheet", icon: "plus", action: () => addSheet() },
    { label: "Delete sheet…", icon: "trash", danger: true, disabled: book.sheets.length <= 1, action: () => deleteSheet(i) },
  ]);
}

/* =================================================================== banners, insights, ribbon state */
function updateBanners() {
  if (!ui.banners) return;
  const sh = sheet();
  const out = [];
  if (sh.filter) {
    const f = sh.filter;
    const [, usedRows] = usedBounds(sh.cells);
    const head = Math.max(1, sh.freeze || 0);
    const total = Math.max(0, usedRows - head);
    const shown = rowOrder.filter((r) => r >= head && r < usedRows).length;
    const edit = el("button", { title: "Change the filter", type: "button", class: "btn btn-xs", text: "Edit" });
    edit.addEventListener("click", () => filterDialog());
    const clear = el("button", { title: "Show all rows again", type: "button", class: "btn btn-xs", text: "Clear filter" });
    clear.addEventListener("click", () => clearFilter());
    const what = f.op === "empty" || f.op === "nonempty" ? OP_LABELS[f.op] : `${OP_LABELS[f.op] || f.op} “${f.q}”`;
    out.push(el("div", { class: "o-banner" }, icon("filter", "size-4"),
      el("span", { text: `Filter: column ${f.col}${headerLabel(colIndexOf(f.col))} ${what} - showing ${shown} of ${total} data rows.` }), el("span", { class: "ot-spacer" }), edit, clear));
  }
  if (circRefs.length) {
    const go = el("button", { title: "Go to the cell", type: "button", class: "btn btn-xs", text: "Show" });
    go.addEventListener("click", () => { const [c, r] = parseRef(circRefs[0]); select(c, r); focusGrid(); });
    const list = circRefs.slice(0, 6).join(", ") + (circRefs.length > 6 ? ` and ${circRefs.length - 6} more` : "");
    out.push(el("div", { class: "o-banner is-warn" }, icon("info", "size-4"),
      el("span", { text: `Circular reference in ${list}: these formulas depend on their own result (#CIRC!).` }), el("span", { class: "ot-spacer" }), go));
  }
  ui.banners.replaceChildren(...out);
}

function colIndexOf(letters) { try { return parseRef(`${letters}1`)[0]; } catch { return 0; } }

const scheduleInsights = debounce(() => updateInsights(), 90);
function updateInsights() {
  if (!ui.chips || !book) return;
  const [c1, r1, c2, r2] = selRange();
  const nums = [];
  let count = 0;
  const rowInfo = new Map();
  for (const [ref, c, r] of positions) {
    if (c < c1 || c > c2 || r < r1 || r > r2 || !rowPos.has(r)) continue;
    const v = values[ref];
    if (isBlank(v)) continue;
    count += 1;
    if (typeof v === "number") nums.push(v);
    if (c2 > c1) {
      const info = rowInfo.get(r) || {};
      if (c === c1 && typeof v === "string") info.label = v;
      else if (c > c1 && typeof v === "number" && info.num === undefined) info.num = v;
      rowInfo.set(r, info);
    }
  }
  const chips = [];
  const chip = (label, value, cls = "") => el("span", { class: `sh-chipx ${cls}`.trim() }, label, el("b", { text: value }));
  if (count > 1 || nums.length > 1) {
    chips.push(chip("Count", nf.format(count)));
    if (nums.length) {
      const sum = nums.reduce((a, b) => a + b, 0);
      chips.push(chip("Sum", nf.format(sum)), chip("Avg", nf.format(sum / nums.length)),
        chip("Min", nf.format(nums.reduce((a, b) => (b < a ? b : a)))), chip("Max", nf.format(nums.reduce((a, b) => (b > a ? b : a)))));
    }
    const labelled = [...rowInfo.values()].filter((x) => x.label !== undefined && typeof x.num === "number");
    if (labelled.length >= 2) {
      const best = labelled.reduce((a, b) => (b.num > a.num ? b : a));
      const worst = labelled.reduce((a, b) => (b.num < a.num ? b : a));
      chips.push(chip("▲ Best", `${best.label.slice(0, 24)} (${nf.format(best.num)})`, "is-up"), chip("▼ Lowest", `${worst.label.slice(0, 24)} (${nf.format(worst.num)})`, "is-down"));
    }
  } else {
    const v = values[activeRef()];
    if (isErr(v)) chips.push(chip(v.code, ` ${ERR_HELP[v.code] || ""}`, "is-down"));
    else chips.push(el("span", { class: "text-ink-faint", text: `${activeRef()} · select several cells for quick insights` }));
  }
  ui.chips.replaceChildren(...chips);
}

function updateRibbon() {
  if (!ui.bold || !book) return;
  const cell = sheet().cells[activeRef()] || {};
  setPressed(ui.bold, !!cell.b);
  setPressed(ui.italic, !!cell.i);
  setPressed(ui.underline, !!cell.u);
  setPressed(ui.alL, cell.al === "left");
  setPressed(ui.alC, cell.al === "center");
  setPressed(ui.alR, cell.al === "right");
  if (document.activeElement !== ui.fmt) ui.fmt.value = cell.fmt || "general";
  ui.textBar.style.background = cell.c || "currentColor";
  ui.fillBar.style.background = cell.bg || "transparent";
  setPressed(ui.freezeBtn, !!sheet().freeze);
  setPressed(ui.filterBtn, !!sheet().filter);
  setPressed(ui.chartsToggle, chartsOpen);
}

function updateTitle() {
  if (!ui.title || !book) return;
  if (document.activeElement !== ui.title) ui.title.value = book.title || "";
  const crumb = $("#office-crumb");
  if (crumb) crumb.textContent = book.title || "Untitled";
  document.title = `${book.title || "Untitled"}${titleSuffix}`;
}

/* =================================================================== import / export / versions / AI */
async function importFile(file) {
  if (!file) return;
  if (guardLocked()) return;
  if (book.sheets.length >= MAX_SHEETS) { toast(`At most ${MAX_SHEETS} sheets per workbook.`, { level: "warn" }); return; }
  const pill = progressPill(root, `Importing ${file.name}…`);
  try {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("kind", "sheet");
    const res = await api.post("/api/office/convert", fd);
    const sheets = res?.content?.sheets || [];
    if (!sheets.length) throw new Error("The file contains no sheets.");
    let added = 0;
    snapshotChange(`Import ${file.name}`, () => {
      let first = -1;
      for (const s of sheets) {
        if (book.sheets.length >= MAX_SHEETS) break;
        const copy = { ...s, id: uid("sh"), name: uniqueName(cleanSheetName(s.name) || file.name.replace(/\.[^.]+$/, "")), charts: (s.charts || []).map((ch) => ({ ...ch, id: uid("ch") })) };
        book.sheets.push(copy);
        added += 1;
        if (first < 0) first = book.sheets.length - 1;
      }
      if (first >= 0) { rememberSel(); book.active = first; sel = rangeSel([0, 0, 0, 0]); }
    });
    ui.scroller.scrollTop = 0;
    autoOpenCharts();
    toast(`Imported ${added} sheet${added === 1 ? "" : "s"} from ${file.name}${added < sheets.length ? " (sheet limit reached)" : ""}.`, { level: "success" });
  } catch (e) {
    toast(e.message, { level: "error", title: "Import failed" });
  } finally {
    pill.close();
    focusGrid();
  }
}

async function flush() {
  finishEditing();
  if (saver.dirty) await saver.saveNow({ note: "saved" });
}

async function exportAs(fmt) {
  await flush();
  download(officeApi.exportUrl(fileId, fmt, fmt === "csv" ? `&sheet=${book.active}` : ""));
}

async function saveCopy(fmt) {
  await flush();
  try {
    const res = await api.post(`/api/office/files/${fileId}/export`, { format: fmt });
    toast(`Saved as ${res.path}`, { level: "success", title: "Copy saved to the workspace" });
  } catch (e) {
    toast(e.message, { level: "error", title: "Could not save a copy" });
  }
}

function exportMenu(anchor) {
  const r = anchor.getBoundingClientRect();
  contextMenu(r.left, r.bottom + 6, [
    { title: "Download" },
    { label: "Excel workbook (.xlsx) - with native charts", icon: "sheet", action: () => exportAs("xlsx") },
    { label: `CSV of “${sheet().name}” (.csv)`, icon: "download", action: () => exportAs("csv") },
    { label: "Elvin spreadsheet (.esheet)", icon: "download", action: () => exportAs("esheet") },
    { sep: true },
    { title: "Keep in the workspace" },
    { label: "Save an .xlsx copy to spreadsheets/", icon: "save", action: () => saveCopy("xlsx") },
    { label: "Save a .csv copy to spreadsheets/", icon: "save", action: () => saveCopy("csv") },
  ]);
}

async function openVersions() {
  await flush();
  await versionsDialog(saver, {
    onRestore: async (content, no) => {
      snapshotChange(`Restore version ${no}`, () => { book = structuredClone(content); normalizeBook(); });
    },
  });
  focusGrid();
}

async function aiEdit() {
  finishEditing();
  await aiEditDialog(saver, { kind: "sheet", container: root });
  focusGrid();
}

/** Content changed elsewhere (another device or the AI): replace the workbook, keep the selection. */
async function onRemote(content, version, info = {}) {
  const before = JSON.stringify(book);
  const selB = { ...sel };
  const keepEdit = editing;
  if (keepEdit) cancelEdit();
  book = content;
  normalizeBook();
  sel = clampSel(sel);
  const after = JSON.stringify(book);
  if (before !== after) {
    if (info?.author === "ai") history.push({ label: "AI edit", undo: () => restoreBook(before, selB), redo: () => restoreBook(after, { ...sel }) });
    else history.clear();
  }
  recalc();
  renderGrid();
  renderTabs();
  renderCharts(true);
  updateBanners();
  updateTitle();
}

function functionHelp(anchor) {
  const groups = {
    "Maths & stats": ["SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "MEDIAN", "STDEV", "PRODUCT", "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "MOD", "ABS", "SQRT", "POWER", "PI"],
    "Conditions": ["IF", "IFERROR", "AND", "OR", "NOT", "COUNTIF", "SUMIF", "AVERAGEIF"],
    "Lookup": ["VLOOKUP", "HLOOKUP", "INDEX", "MATCH"],
    Text: ["CONCAT", "CONCATENATE", "LEN", "UPPER", "LOWER", "TRIM", "LEFT", "RIGHT"],
  };
  const body = el("div", { class: "space-y-3 w-80" }, el("div", { class: "o-pop-title", text: "Supported functions" }),
    el("p", { class: "text-[11.5px] text-ink-faint", text: "Ranges like A1:B9, other sheets like Sheet2!B2 or 'My sheet'!B2:B9, operators + - * / ^ & = <> < > <= >=, percentages (50%). Click a function to insert it." }),
    el("p", { class: "text-[11.5px] text-ink-faint", text: "Lookups: =VLOOKUP(\"pen\", Prices!A2:B9, 2, FALSE) · =INDEX(B2:B9, MATCH(\"pen\", A2:A9, 0))" }));
  for (const [title, names] of Object.entries(groups)) {
    const row = el("div", { class: "o-chipbar" });
    for (const n of names.filter((x) => SUPPORTED_FUNCTIONS.has(x))) {
      const chip = el("button", { title: "Insert this function", type: "button", class: "o-chip font-mono", text: n });
      chip.addEventListener("click", () => {
        closePopover();
        if (!editing) beginEdit({ initial: `=${n}(`, inCell: true });
        else { const inp = editing.input; const pos = inp.selectionStart ?? inp.value.length; inp.value = `${inp.value.slice(0, pos)}${n}(${inp.value.slice(pos)}`; inp.focus(); inp.setSelectionRange(pos + n.length + 1, pos + n.length + 1); syncEditor(); }
      });
      row.append(chip);
    }
    body.append(el("div", { class: "o-pop-sub", text: title }), row);
  }
  popover(anchor, body);
}

/* =================================================================== chrome */
function buildChrome() {
  ui.title = el("input", { class: "o-title-input", maxlength: "200", "aria-label": "Spreadsheet title", spellcheck: "false" });
  ui.title.value = book.title || "";
  ui.title.addEventListener("input", debounce(() => {
    const t = ui.title.value.trim().slice(0, 200);
    if (!t || t === book.title) return;
    book.title = t;
    updateTitle();
    saver?.markDirty();
  }, 500));
  ui.title.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === "Escape") { e.preventDefault(); if (e.key === "Escape") ui.title.value = book.title; focusGrid(); } });
  ui.title.addEventListener("blur", () => { if (!ui.title.value.trim()) ui.title.value = book.title; });
  ui.status = el("span", { class: "o-status-pill", text: "Saved", role: "status" });
  ui.undo = tbtn("undo", "Undo", () => doUndo(), { shortcut: "Ctrl+Z" });
  ui.redo = tbtn("redo", "Redo", () => doRedo(), { shortcut: "Ctrl+Y" });
  ui.file = el("input", { title: "Choose a CSV or Excel file", type: "file", class: "hidden", accept: ".csv,.tsv,.xlsx", "aria-label": "Import a CSV or Excel file" });
  ui.file.addEventListener("change", () => { const f = ui.file.files?.[0]; ui.file.value = ""; importFile(f); });
  ui.aiBtn = tbtn("sparkles", "Edit with AI (all-or-nothing edit batch)", () => aiEdit(), { label: "Edit with AI", ai: true, cls: "ot-ai" });
  const top = el("div", { class: "office-top" },
    el("span", { class: "o-kind-badge o-kind-sheet", title: "Spreadsheet" }, icon("sheet", "size-[17px]")), ui.title, ui.status,
    el("span", { class: "ot-spacer" }),
    tgroup(ui.undo, ui.redo),
    tbtn("history", "Version history - every save is a timestamped version", () => openVersions(), { label: "Versions" }),
    tbtn("upload", "Import CSV or Excel (.xlsx) as new sheets", () => ui.file.click(), { label: "Import" }),
    tbtn("download", "Download or export", (e, b) => exportMenu(b), { label: "Export" }),
    ui.fullBtn = tbtn("fullscreen", "Fullscreen grid", () => toggleFullscreen(), { toggle: true, shortcut: "F / Ctrl+Shift+F" }),
    tbtn("keyboard", "Keyboard shortcuts", () => showShortcuts(), { shortcut: "?" }),
    ui.aiBtn, ui.file);

  ui.fmt = tselect(FORMATS, (v) => { setFormat(v); focusGrid(); }, { title: "Number format", value: "general" });
  ui.bold = tbtn("bold", "Bold", () => toggleFlag("b"), { toggle: true, shortcut: "Ctrl+B" });
  ui.italic = tbtn("italic", "Italic", () => toggleFlag("i"), { toggle: true, shortcut: "Ctrl+I" });
  ui.underline = tbtn("underline", "Underline", () => toggleFlag("u"), { toggle: true, shortcut: "Ctrl+U" });
  ui.textColor = tbtn("textColor", "Text colour", (e, b) => { finishEditing(); colorPicker(b, { value: sheet().cells[activeRef()]?.c || null, title: "Text colour", onPick: (c) => setColor("c", c) }); });
  ui.textBar = el("i", { class: "ot-color-bar" });
  ui.textColor.append(ui.textBar);
  ui.fillColor = tbtn("fill", "Fill colour", (e, b) => { finishEditing(); colorPicker(b, { value: sheet().cells[activeRef()]?.bg || null, title: "Fill colour", onPick: (c) => setColor("bg", c) }); });
  ui.fillBar = el("i", { class: "ot-color-bar" });
  ui.fillColor.append(ui.fillBar);
  ui.alL = tbtn("alignLeft", "Align left", () => setAlign("left"), { toggle: true });
  ui.alC = tbtn("alignCenter", "Align centre", () => setAlign("center"), { toggle: true });
  ui.alR = tbtn("alignRight", "Align right", () => setAlign("right"), { toggle: true });
  ui.filterBtn = tbtn("filter", "Filter rows", () => filterDialog(), { toggle: true, shortcut: "Ctrl+Shift+L" });
  ui.freezeBtn = tbtn("freeze", "Freeze the header row", () => toggleFreeze(), { toggle: true });
  ui.cfBtn = tbtn("palette", "Conditional formatting (colour scales, data bars)", (e, b) => cfMenu(b));
  ui.chartsToggle = tbtn("pie", "Show or hide the charts panel", () => openCharts(!chartsOpen, null, { user: true }), { toggle: true });
  const shapesBtn = tbtn("shapes", "Shape over the cells", (e, b) => shapesPopover(b), { label: "Shapes" });
  const pictureBtn = tbtn("image", "Picture over the cells: workspace, upload or FLUX", (e, b) => pictureMenu(b), { label: "Picture" });
  const textBoxBtn = tbtn("text", "Text box over the cells", () => addTextBox());
  const ribbon = el("div", { class: "ot-bar", role: "toolbar", "aria-label": "Spreadsheet tools" },
    tgroup(ui.fmt),
    tgroup(ui.bold, ui.italic, ui.underline, ui.textColor, ui.fillColor, tbtn("close", "Clear formatting", () => clearFormatting())),
    tgroup(ui.alL, ui.alC, ui.alR),
    tgroup(tbtn("rowAbove", "Insert row above", () => insertRows(false)), tbtn("rowBelow", "Insert row below", () => insertRows(true)),
      tbtn("colLeft", "Insert column left", () => insertCols(false)), tbtn("colRight", "Insert column right", () => insertCols(true)),
      tbtn("rowDelete", "Delete selected rows", () => deleteRows()), tbtn("colDelete", "Delete selected columns", () => deleteCols())),
    tgroup(tbtn("sortAsc", "Sort A → Z by the active column", () => sortBy(false)), tbtn("sortDesc", "Sort Z → A by the active column", () => sortBy(true)), ui.filterBtn, ui.freezeBtn),
    tgroup(ui.cfBtn, tbtn("chart", "Chart from selection", () => chartDialog(), { label: "Chart" }), ui.chartsToggle),
    tgroup(shapesBtn, pictureBtn, textBoxBtn));

  ui.name = el("input", { title: "The selected cell. Type another one, e.g. B7, and press Enter", class: "sh-namebox", "aria-label": "Cell or range (type a reference and press Enter)", spellcheck: "false", maxlength: "24" });
  ui.name.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); goTo(ui.name.value); }
    if (e.key === "Escape") { e.preventDefault(); paintSelection(); focusGrid(); }
  });
  ui.name.addEventListener("blur", () => setTimeout(() => paintSelection(), 0));
  const fxBtn = el("button", { type: "button", class: "sh-fx-icon", title: "Supported functions", text: "fx" });
  fxBtn.addEventListener("mousedown", (e) => e.preventDefault());
  fxBtn.addEventListener("click", () => functionHelp(fxBtn));
  ui.fx = el("input", { title: "Type a value, or a formula that starts with =", class: "sh-fx", "aria-label": "Cell content or formula", spellcheck: "false", autocomplete: "off", placeholder: "Type a value, or a formula like =SUM(B2:B9)" });
  ui.fx.addEventListener("focus", () => { if (!editing && book) { if (saver?.locked) { ui.fx.blur(); return; } beginEdit({ inCell: false }); } });
  ui.fx.addEventListener("input", () => { if (editing && !editing.inCell) onEditorInput(); });
  ui.fx.addEventListener("keydown", (e) => { if (editing && !editing.inCell) onEditorKey(e); });
  ui.fx.addEventListener("blur", () => setTimeout(() => { if (editing && !editing.inCell && document.activeElement !== ui.fx) commitEdit({ refocus: false }); }, 0));
  const fbar = el("div", { class: "sh-fbar" }, ui.name, fxBtn, ui.fx);

  ui.banners = el("div", { class: "sh-banners" });
  ui.colgroup = document.createElement("colgroup");
  ui.thead = document.createElement("thead");
  ui.tfrozen = document.createElement("tbody");
  ui.tbody = document.createElement("tbody");
  ui.tfoot = document.createElement("tfoot");
  ui.table = el("table", { class: "sh-grid", role: "grid", "aria-label": "Cells" });
  ui.table.append(ui.colgroup, ui.thead, ui.tfrozen, ui.tbody, ui.tfoot);
  ui.sink = el("textarea", { class: "sh-sink", "aria-label": "Spreadsheet - type to edit the active cell", spellcheck: "false", autocomplete: "off" });
  ui.drawHost = el("div", { class: "sh-draw" });
  ui.scroller = el("div", { class: "sh-scroller" }, ui.sink, ui.table, ui.drawHost);
  ui.draw = new CanvasEditor({
    host: ui.drawHost, width: 2600, height: 2600, getTheme: () => slideTheme(DRAW_THEME), commit: commitElements,
    onChange: onDrawChange, onContext: drawMenu, onPasteFiles: (files) => addPictureFiles(files), placeholders: false,
  });
  ui.draw.root.setAttribute("aria-label", "Shapes and pictures over the cells - click one to select it");
  ui.charts = el("aside", { class: "sh-charts", "aria-label": "Charts" });
  ui.charts.hidden = true;
  const main = el("div", { class: "sh-main" }, ui.scroller, ui.charts);
  ui.tabs = el("div", { class: "sh-tabs", role: "tablist", "aria-label": "Sheets" });
  ui.chips = el("div", { class: "sh-chips", "aria-live": "polite" });
  const status = el("div", { class: "office-status" }, ui.chips, el("span", { class: "o-sp" }),
    el("span", { class: "o-disclaimer", text: "AI-generated content may be inaccurate - double-check formulas and figures." }));
  root.replaceChildren(top, ribbon, fbar, ui.banners, main, ui.tabs, status);

  ui.table.addEventListener("mousedown", onTableDown);
  ui.table.addEventListener("dblclick", onTableDblClick);
  ui.table.addEventListener("contextmenu", onTableContext);
  ui.sink.addEventListener("keydown", onSinkKey);
  ui.sink.addEventListener("copy", (e) => { const tsv = copySelection(false); if (tsv === null) return; e.preventDefault(); e.clipboardData.setData("text/plain", tsv); });
  ui.sink.addEventListener("cut", (e) => { if (guardLocked()) return; const tsv = copySelection(true); if (tsv === null) return; e.preventDefault(); e.clipboardData.setData("text/plain", tsv); });
  ui.sink.addEventListener("paste", (e) => {
    e.preventDefault();
    const pics = [...(e.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
    if (pics.length && !(e.clipboardData?.getData("text/plain") || "").trim()) { addPictureFiles(pics); return; }  // a screenshot -> a picture
    pasteText(e.clipboardData?.getData("text/plain") || "");
  });
  ui.sink.addEventListener("input", () => { ui.sink.value = ""; });
  ui.scroller.addEventListener("scroll", () => {
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(() => { scrollRaf = 0; renderBody(); });
  }, { passive: true });
  ui.scroller.addEventListener("mousedown", (e) => { if (e.target === ui.scroller) focusGrid(); });
  document.addEventListener("keydown", onDocKey);
  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement && isFullscreen()) { document.body.classList.remove("sh-full"); setPressed(ui.fullBtn, false); requestAnimationFrame(() => renderBody(true)); }
  });
  new ResizeObserver(debounce(() => renderBody(true), 60)).observe(ui.scroller);
  new MutationObserver(() => renderCharts(true)).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
}

function goTo(text) {
  try {
    const [c1, r1, c2, r2] = parseRange(text.trim().toUpperCase());
    const sh = sheet();
    if (c2 >= sh.cols || r2 >= sh.rows) throw new Error("outside");
    sel = rangeSel([c1, r1, c2, r2]);
    ensureVisible(c1, r1);
    paintSelection();
    focusGrid();
  } catch {
    ui.name.classList.add("is-bad");
    setTimeout(() => ui.name.classList.remove("is-bad"), 450);
    hint(`“${text}” is not a cell or range of this sheet (e.g. B12 or A1:C9).`, 2400);
  }
}

/* =================================================================== start */
async function init() {
  titleSuffix = document.title.includes(" · ") ? document.title.slice(document.title.indexOf(" · ")) : "";
  let data;
  try {
    data = await officeApi.load(fileId);
  } catch (e) {
    root.replaceChildren(el("div", { class: "m-6 alert alert-error", text: `Could not open this spreadsheet: ${e.message}` }));
    return;
  }
  book = data.content;
  normalizeBook();
  buildChrome();
  const status = bindStatus(ui.status);
  saver = new Autosaver({
    fileId, kind: "sheet", version: data.version, getContent: () => structuredClone(book), onRemote,
    onStatus: (s) => { status(s); root.classList.toggle("sh-locked", s.state === "locked"); if (s.state === "locked") fillHandle?.remove(); },
  });
  saver.status("saved");
  recalc();
  renderGrid();
  renderTabs();
  updateBanners();
  updateTitle();
  updateUndoButtons();
  autoOpenCharts();
  focusGrid();
}

init();
