/*! Elvin Ace - office/canvas.js: free-form canvas editor used by slides and document drawings.
    new CanvasEditor({ host, width, height, getTheme, history, commit, onChange, onSelect, onContext, onTableKey, snap, readOnly })
    Move / 8-handle resize (Shift keeps proportions) / rotate (Shift = 15°) / line endpoints / image crop, snapping
    guides (Alt disables), marquee + Shift/Ctrl multi-select, keyboard (arrows, Delete, Ctrl+C/X/V/D/A, Ctrl+[ ] z-order,
    Enter edits text), inline rich-text editing (also the cells of tables: Tab / Shift+Tab move between cells;
    Alt+Shift+arrows / Delete / Backspace on a table call onTableKey(id, op, [row, col] | null)),
    clipboard across slides/decks (localStorage), undo snapshots.
    Every change is recorded as a snapshot command: `commit(label, before, after, merge)` when given, else pushed to
    `history` (office/history.js); then onChange(label) is called. */
import { el as make } from "../core/ui.js";
import { clone, uid } from "./common.js";
import { snapshotCommand } from "./history.js";
import { contextMenu, hint } from "./menus.js";
import { renderElement } from "./render.js";
import { format as rtFormat, pastePlain, readParas, readRuns } from "./richtext.js";

const HANDLES = [["nw", -1, -1], ["n", 0, -1], ["ne", 1, -1], ["e", 1, 0], ["se", 1, 1], ["s", 0, 1], ["sw", -1, 1], ["w", -1, 0]];
const CLIP_KEY = "elvin.office.clip";
/** Alt+Shift+key on a selected / edited table -> table operation (NEURONYX table keys). */
const TABLE_KEYS = { ArrowUp: "rowAbove", ArrowDown: "rowBelow", ArrowLeft: "colLeft", ArrowRight: "colRight", Delete: "deleteRow", Backspace: "deleteCol" };
const toRad = (d) => (d * Math.PI) / 180;
export function rotate(x, y, deg) {
  const a = toRad(deg); const c = Math.cos(a); const s = Math.sin(a);
  return [x * c - y * s, x * s + y * c];
}
export const isLine = (e) => e?.type === "shape" && (e.shape === "line" || e.shape === "arrow");
export const isTexty = (e) => !!e && (e.type === "text" || (e.type === "shape" && !isLine(e)));
export const isTable = (e) => e?.type === "table";

/** Rows of a table element read back from its edited <table> (cell colours / alignment kept from `old`). */
export function readTableRows(table, old = []) {
  const rows = [];
  [...table.querySelectorAll("tr")].forEach((tr, ri) => {
    const cells = [...tr.children].filter((c) => c.tagName === "TD" || c.tagName === "TH")
      .map((td, ci) => ({ ...(old?.[ri]?.[ci] || {}), runs: readRuns(td).slice(0, 2000) }));
    if (cells.length) rows.push(cells);
  });
  return rows;
}

/** A rows x cols table of empty cells. */
export function emptyRows(rows, cols) {
  return Array.from({ length: Math.max(1, rows) }, () => Array.from({ length: Math.max(1, cols) }, () => ({ runs: [] })));
}
const norm = (deg) => { let d = ((deg % 360) + 360) % 360; if (d > 180) d -= 360; return Math.round(d * 100) / 100; };

/** Axis-aligned bounding box of an element (rotation included). */
export function aabb(e) {
  const cx = e.x + e.w / 2; const cy = e.y + e.h / 2;
  if (!e.rot) return { x: e.x, y: e.y, w: e.w, h: e.h, cx, cy };
  const pts = [[-e.w / 2, -e.h / 2], [e.w / 2, -e.h / 2], [e.w / 2, e.h / 2], [-e.w / 2, e.h / 2]].map(([x, y]) => rotate(x, y, e.rot));
  const xs = pts.map((p) => p[0] + cx); const ys = pts.map((p) => p[1] + cy);
  const x = Math.min(...xs); const y = Math.min(...ys);
  return { x, y, w: Math.max(...xs) - x, h: Math.max(...ys) - y, cx, cy };
}
function union(boxes) {
  const x = Math.min(...boxes.map((b) => b.x)); const y = Math.min(...boxes.map((b) => b.y));
  const r = Math.max(...boxes.map((b) => b.x + b.w)); const btm = Math.max(...boxes.map((b) => b.y + b.h));
  return { x, y, w: r - x, h: btm - y, cx: (x + r) / 2, cy: (y + btm) / 2 };
}

/** A new element with sensible defaults. kind: text | shape | image | chart. */
export function makeElement(kind, props = {}) {
  const base = { id: uid("e"), x: 100, y: 100, w: 320, h: 120, rot: 0 };
  if (kind === "text") {
    return { ...base, type: "text", w: 420, h: 90, paras: [{ runs: [{ t: "Text" }] }], style: { fs: 28, font: "body", align: "left", valign: "top" }, ...props };
  }
  if (kind === "shape") {
    const shape = props.shape || "rect";
    if (shape === "line" || shape === "arrow") return { ...base, type: "shape", shape, w: 320, h: 24, fill: null, stroke: "@accent1", sw: 4, ...props };
    return { ...base, type: "shape", shape, w: 240, h: 160, fill: "@accent1", stroke: null, sw: 0, radius: shape === "roundRect" ? 22 : undefined, ...props };
  }
  if (kind === "image") return { ...base, type: "image", w: 480, h: 320, crop: { l: 0, t: 0, r: 0, b: 0 }, ...props };
  if (kind === "chart") {
    return { ...base, type: "chart", w: 640, h: 380, chart: { kind: "bar", title: "", labels: ["Q1", "Q2", "Q3", "Q4"], series: [{ name: "Revenue", data: [12, 19, 15, 24] }, { name: "Costs", data: [8, 11, 10, 13] }], palette: "theme", legend: true }, ...props };
  }
  if (kind === "table") {
    return { ...base, type: "table", w: 720, h: 168, rows: emptyRows(3, 3), header: true, banded: true, style: { fs: 22, font: "body" }, ...props };
  }
  return { ...base, ...props };
}

export class CanvasEditor {
  constructor({ host, width = 1280, height = 720, getTheme = () => null, history = null, commit = null, onChange = () => {},
    onSelect = () => {}, onContext = null, onPasteFiles = null, onTableKey = null, snap = true, readOnly = false, placeholders = true } = {}) {
    Object.assign(this, { host, W: width, H: height, getTheme, history, commit, onChange, onSelect, onContext, onPasteFiles, onTableKey, snap, readOnly, placeholders });
    this.elements = [];
    this.sel = new Set();
    this.nodes = new Map();
    this.keys = new Map();
    this.scale = 1;
    this.editing = null;
    this.cropping = null;
    this.drag = null;
    this.clip = null;
    this.pasteCount = 0;
    this.lastTap = { id: null, t: 0 };
    this.root = make("div", { class: "cv-root", tabindex: "0", role: "application", "aria-label": "Canvas editor - select elements with the mouse, Enter edits text" });
    this.surface = make("div", { class: "cv-surface" });
    this.bgLayer = make("div", { class: "cv-bg" });
    this.layer = make("div", { class: "cv-layer" });
    this.surface.append(this.bgLayer, this.layer);
    this.overlay = make("div", { class: "cv-overlay", "aria-hidden": "true" });
    this.guides = make("div", { class: "cv-guides" });
    this.root.append(this.surface, this.overlay, this.guides);
    if (readOnly) this.root.classList.add("is-readonly");
    host.append(this.root);
    this.onDown = (e) => this.pointerDown(e);
    this.onMoveEv = (e) => this.pointerMove(e);
    this.onUpEv = (e) => this.pointerUp(e);
    this.onKey = (e) => this.keyDown(e);
    this.onCtx = (e) => this.contextMenuEvent(e);
    this.onDbl = (e) => this.doubleClick(e);
    this.onCopyEv = (e) => this.clipboardEvent(e, "copy");
    this.onCutEv = (e) => this.clipboardEvent(e, "cut");
    this.onPasteEv = (e) => this.clipboardEvent(e, "paste");
    this.root.addEventListener("copy", this.onCopyEv);
    this.root.addEventListener("cut", this.onCutEv);
    this.root.addEventListener("paste", this.onPasteEv);
    this.root.addEventListener("pointerdown", this.onDown);
    this.root.addEventListener("pointermove", this.onMoveEv);
    this.root.addEventListener("pointerup", this.onUpEv);
    this.root.addEventListener("pointercancel", this.onUpEv);
    this.root.addEventListener("keydown", this.onKey);
    this.root.addEventListener("contextmenu", this.onCtx);
    this.root.addEventListener("dblclick", this.onDbl);
    this.setScale(1);
  }

  /* ---------------------------------------------------------------- data */
  load(elements) {
    this.stopEditing(false);
    this.cancelCrop();
    this.elements = clone(elements || []);
    this.sel = new Set([...this.sel].filter((id) => this.byId(id)));
    this.render(true);
    this.emitSelect();
  }

  getElements() { return clone(this.elements); }
  byId(id) { return this.elements.find((e) => e.id === id) || null; }
  selected() { return this.elements.filter((e) => this.sel.has(e.id)).map((e) => e.id); }
  selectedElements() { return this.elements.filter((e) => this.sel.has(e.id)); }

  record(label, before, after, merge = null) {
    if (before === after) return;
    if (this.commit) this.commit(label, before, after, merge);
    else if (this.history) this.history.push(snapshotCommand(label, before, after, (s) => this.restore(s), merge));
  }

  /** Apply a recorded state (undo/redo). */
  restore(state) {
    this.stopEditing(false);
    this.cancelCrop();
    this.elements = JSON.parse(state);
    this.sel = new Set([...this.sel].filter((id) => this.byId(id)));
    this.render();
    this.emitSelect();
    this.onChange("restore", { restored: true });
  }

  /** Mutate elements inside a recorded, re-rendered change. */
  change(label, mutate, { merge = null, select = null } = {}) {
    if (this.readOnly) return false;
    const before = JSON.stringify(this.elements);
    mutate(this.elements);
    const after = JSON.stringify(this.elements);
    if (before === after) return false;
    this.record(label, before, after, merge);
    if (select) this.sel = new Set(select);
    this.render();
    if (select) this.emitSelect();
    this.onChange(label);
    return true;
  }

  add(elOrList, { select = true, label = "Add" } = {}) {
    const list = (Array.isArray(elOrList) ? elOrList : [elOrList]).map((e) => ({ ...clone(e), id: e.id && !this.byId(e.id) ? e.id : uid("e") }));
    this.change(label, (els) => { els.push(...list); }, { select: select ? list.map((e) => e.id) : null });
    return list.map((e) => e.id);
  }

  update(id, patch, label = "Edit", merge = null) {
    return this.change(label, (els) => {
      const e = els.find((x) => x.id === id);
      if (e) Object.assign(e, typeof patch === "function" ? patch(clone(e)) : patch);
    }, { merge });
  }

  updateSelected(patch, label = "Edit", merge = null) {
    return this.change(label, (els) => {
      for (const e of els) if (this.sel.has(e.id)) Object.assign(e, typeof patch === "function" ? patch(clone(e)) : patch);
    }, { merge });
  }

  removeSelected(label = "Delete") {
    const ids = this.selected();
    if (!ids.length) return false;
    const locked = this.selectedElements().filter((e) => e.lock).length;
    if (locked) hint(`${locked} locked element${locked > 1 ? "s were" : " was"} kept - unlock first`);
    const kill = new Set(this.selectedElements().filter((e) => !e.lock).map((e) => e.id));
    if (!kill.size) return false;
    return this.change(label, (els) => { for (let i = els.length - 1; i >= 0; i -= 1) if (kill.has(els[i].id)) els.splice(i, 1); }, { select: [] });
  }

  duplicateSelected() {
    const copies = this.selectedElements().map((e) => ({ ...clone(e), id: uid("e"), x: e.x + 24, y: e.y + 24, lock: undefined }));
    if (!copies.length) return [];
    return this.add(copies, { label: "Duplicate" });
  }

  /* ---------------------------------------------------------------- selection */
  select(ids) {
    this.sel = new Set((ids || []).filter((id) => this.byId(id)));
    this.drawOverlay();
    this.emitSelect();
  }
  selectAll() { this.select(this.elements.map((e) => e.id)); }
  clearSelection() { if (this.sel.size) this.select([]); }
  emitSelect() { this.onSelect(this.selected()); }

  /* ---------------------------------------------------------------- arrange / align */
  arrange(how) {
    const sel = this.sel;
    if (!sel.size) return false;
    return this.change(how === "front" ? "Bring to front" : how === "back" ? "Send to back" : how === "forward" ? "Bring forward" : "Send backward", (els) => {
      if (how === "front") { const moved = els.filter((e) => sel.has(e.id)); const rest = els.filter((e) => !sel.has(e.id)); els.splice(0, els.length, ...rest, ...moved); } else if (how === "back") { const moved = els.filter((e) => sel.has(e.id)); const rest = els.filter((e) => !sel.has(e.id)); els.splice(0, els.length, ...moved, ...rest); } else if (how === "forward") {
        for (let i = els.length - 2; i >= 0; i -= 1) if (sel.has(els[i].id) && !sel.has(els[i + 1].id)) [els[i], els[i + 1]] = [els[i + 1], els[i]];
      } else {
        for (let i = 1; i < els.length; i += 1) if (sel.has(els[i].id) && !sel.has(els[i - 1].id)) [els[i], els[i - 1]] = [els[i - 1], els[i]];
      }
    });
  }

  align(how) {
    const items = this.selectedElements().filter((e) => !e.lock);
    if (!items.length) return false;
    const target = items.length === 1 ? { x: 0, y: 0, w: this.W, h: this.H } : union(items.map(aabb));
    return this.change(`Align ${how}`, () => {
      for (const e of items) {
        const b = aabb(e);
        if (how === "left") e.x += target.x - b.x;
        else if (how === "center") e.x += target.x + target.w / 2 - (b.x + b.w / 2);
        else if (how === "right") e.x += target.x + target.w - (b.x + b.w);
        else if (how === "top") e.y += target.y - b.y;
        else if (how === "middle") e.y += target.y + target.h / 2 - (b.y + b.h / 2);
        else if (how === "bottom") e.y += target.y + target.h - (b.y + b.h);
        e.x = Math.round(e.x * 10) / 10;
        e.y = Math.round(e.y * 10) / 10;
      }
    });
  }

  distribute(axis) {
    const items = this.selectedElements().filter((e) => !e.lock);
    if (items.length < 3) { hint("Select at least three elements to distribute"); return false; }
    const horizontal = axis !== "v";
    const sorted = items.map((e) => ({ e, b: aabb(e) })).sort((a, b) => (horizontal ? a.b.x - b.b.x : a.b.y - b.b.y));
    const first = sorted[0].b; const last = sorted[sorted.length - 1].b;
    const span = horizontal ? last.x + last.w - first.x : last.y + last.h - first.y;
    const total = sorted.reduce((s, it) => s + (horizontal ? it.b.w : it.b.h), 0);
    const gap = (span - total) / (sorted.length - 1);
    return this.change(horizontal ? "Distribute horizontally" : "Distribute vertically", () => {
      let pos = horizontal ? first.x : first.y;
      for (const { e, b } of sorted) {
        if (horizontal) e.x += pos - b.x; else e.y += pos - b.y;
        pos += (horizontal ? b.w : b.h) + gap;
      }
    });
  }

  nudge(dx, dy) {
    const items = this.selectedElements().filter((e) => !e.lock);
    if (!items.length) return false;
    const ids = new Set(items.map((e) => e.id));
    return this.change("Nudge", (els) => { for (const e of els) if (ids.has(e.id)) { e.x += dx; e.y += dy; } }, { merge: "nudge" });
  }

  /* ---------------------------------------------------------------- clipboard */
  copy() {
    const els = this.selectedElements();
    if (!els.length) return false;
    this.clip = clone(els);
    this.pasteCount = 0;
    try { localStorage.setItem(CLIP_KEY, JSON.stringify({ t: Date.now(), els })); } catch { /* storage full or disabled */ }
    return true;
  }

  cut() {
    if (!this.copy()) return false;
    this.pasteCount = -1;
    return this.removeSelected("Cut");
  }

  paste() {
    let els = null;
    try { els = JSON.parse(localStorage.getItem(CLIP_KEY) || "null")?.els || null; } catch { els = null; }
    els = els || this.clip;
    if (!els?.length) return false;
    this.pasteCount += 1;
    const off = 20 * this.pasteCount;
    const copies = els.map((e) => ({ ...clone(e), id: uid("e"), x: e.x + off, y: e.y + off, lock: undefined }));
    this.add(copies, { label: "Paste" });
    return true;
  }

  /** Native clipboard events: elements travel as text "elvin-elements:<json>" so screenshots, text and elements
      copied elsewhere all paste correctly; image files go to onPasteFiles(files), plain text becomes a text box. */
  clipboardEvent(e, kind) {
    if (this.editing || this.readOnly) return;
    if (kind === "copy" || kind === "cut") {
      const els = this.selectedElements();
      if (!els.length) return;
      e.preventDefault();
      e.clipboardData?.setData("text/plain", `elvin-elements:${JSON.stringify(els)}`);
      if (kind === "cut") this.cut(); else this.copy();
      return;
    }
    const data = e.clipboardData;
    if (!data) return;
    const files = [...(data.files || [])].filter((f) => f.type.startsWith("image/"));
    const text = data.getData("text/plain") || "";
    e.preventDefault();
    if (text.startsWith("elvin-elements:")) {
      try {
        const els = JSON.parse(text.slice(15));
        if (Array.isArray(els) && els.length) {
          try { localStorage.setItem(CLIP_KEY, JSON.stringify({ t: Date.now(), els })); } catch { /* ignore */ }
          this.paste();
          return;
        }
      } catch { /* not ours after all */ }
    }
    if (files.length && this.onPasteFiles) { this.onPasteFiles(files); return; }
    if (text.trim()) {
      const lines = text.replace(/\r\n?/g, "\n").split("\n").slice(0, 200);
      const w = Math.min(this.W * 0.7, 640);
      this.add({ ...makeElement("text", { x: (this.W - w) / 2, y: this.H * 0.3, w, h: Math.min(this.H * 0.6, 60 + lines.length * 36) }), paras: lines.map((t) => ({ runs: t ? [{ t }] : [] })) }, { label: "Paste text" });
      return;
    }
    this.paste();
  }

  /* ---------------------------------------------------------------- rendering */
  setScale(s) {
    this.scale = Math.max(0.05, Number(s) || 1);
    this.root.style.width = `${Math.round(this.W * this.scale)}px`;
    this.root.style.height = `${Math.round(this.H * this.scale)}px`;
    this.surface.style.width = `${this.W}px`;
    this.surface.style.height = `${this.H}px`;
    this.surface.style.transform = `scale(${this.scale})`;
    this.drawOverlay();
  }

  resize(width, height) {
    this.W = Math.max(10, Number(width) || this.W);
    this.H = Math.max(10, Number(height) || this.H);
    this.setScale(this.scale);
  }

  render(force = false) {
    const theme = this.getTheme?.() || null;
    const tk = JSON.stringify(theme);
    if (tk !== this.themeKey) { this.themeKey = tk; force = true; }
    const seen = new Set();
    let prev = null;
    for (const el of this.elements) {
      seen.add(el.id);
      let node = this.nodes.get(el.id);
      if (!(el.id === this.editing && node)) {
        const key = JSON.stringify(el);
        if (force || !node || this.keys.get(el.id) !== key) {
          const fresh = renderElement(el, { theme, placeholders: this.placeholders, charts: true });
          if (node) node.replaceWith(fresh);
          node = fresh;
          this.nodes.set(el.id, node);
          this.keys.set(el.id, key);
        }
      }
      const expected = prev ? prev.nextSibling : this.layer.firstChild;
      if (node !== expected) this.layer.insertBefore(node, expected);
      prev = node;
    }
    for (const [id, node] of [...this.nodes]) if (!seen.has(id)) { node.remove(); this.nodes.delete(id); this.keys.delete(id); }
    for (const id of [...this.sel]) if (!seen.has(id)) this.sel.delete(id);
    if (this.editing && !seen.has(this.editing)) this.editing = null;
    this.drawOverlay();
  }

  /** Re-render one element now (during drags) without recording. */
  refreshNode(e, { full = true } = {}) {
    const node = this.nodes.get(e.id);
    if (!node) return;
    if (full && e.type === "shape") {
      const fresh = renderElement(e, { theme: this.getTheme?.() || null, placeholders: this.placeholders });
      node.replaceWith(fresh);
      this.nodes.set(e.id, fresh);
      this.keys.set(e.id, JSON.stringify(e));
      return;
    }
    node.style.left = `${e.x}px`;
    node.style.top = `${e.y}px`;
    node.style.width = `${Math.max(0, e.w)}px`;
    node.style.height = `${Math.max(0, e.h)}px`;
    node.style.transform = e.rot ? `rotate(${e.rot}deg)` : "";
    this.keys.set(e.id, JSON.stringify(e));
  }

  drawOverlay() {
    if (!this.overlay) return;
    this.overlay.replaceChildren();
    if (this.cropping) { this.drawCrop(); return; }
    const items = this.selectedElements();
    const s = this.scale;
    const single = items.length === 1 ? items[0] : null;
    for (const e of items) {
      const box = make("div", { class: "cv-sel" });
      box.style.left = `${e.x * s}px`;
      box.style.top = `${e.y * s}px`;
      box.style.width = `${Math.max(1, e.w * s)}px`;
      box.style.height = `${Math.max(1, e.h * s)}px`;
      if (e.rot) box.style.transform = `rotate(${e.rot}deg)`;
      if (e.lock) box.classList.add("is-locked");
      if (e.id === this.editing) box.classList.add("is-editing");
      if (isLine(e)) box.classList.add("is-line");
      if (single && !e.lock && !this.readOnly && e.id !== this.editing) {
        if (isLine(e)) {
          for (const end of ["p1", "p2"]) box.append(make("div", { class: `cv-handle cv-h-${end}`, dataset: { handle: end } }));
        } else {
          for (const [dir] of HANDLES) box.append(make("div", { class: `cv-handle cv-h-${dir}`, dataset: { handle: dir } }));
          box.append(make("div", { class: "cv-rot-stem" }), make("div", { class: "cv-rot", dataset: { handle: "rot" }, title: "Rotate (Shift: 15° steps)" }));
        }
      }
      if (e.lock) box.append(make("div", { class: "cv-lockbadge", title: "Locked" }));
      this.overlay.append(box);
    }
    if (items.length > 1) {
      const u = union(items.map(aabb));
      const g = make("div", { class: "cv-group" });
      g.style.left = `${u.x * s}px`;
      g.style.top = `${u.y * s}px`;
      g.style.width = `${u.w * s}px`;
      g.style.height = `${u.h * s}px`;
      this.overlay.append(g);
    }
    if (this.marquee) this.overlay.append(this.marquee);
  }

  showGuides(xs = [], ys = []) {
    this.guides.replaceChildren();
    const s = this.scale;
    for (const x of xs) { const g = make("div", { class: "cv-guide is-v" }); g.style.left = `${x * s}px`; this.guides.append(g); }
    for (const y of ys) { const g = make("div", { class: "cv-guide is-h" }); g.style.top = `${y * s}px`; this.guides.append(g); }
  }

  /* ---------------------------------------------------------------- pointer handling */
  toModel(e) {
    const r = this.root.getBoundingClientRect();
    return { x: (e.clientX - r.left) / this.scale, y: (e.clientY - r.top) / this.scale };
  }

  pointerDown(e) {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    const t = e.target;
    if (this.editing) {
      const node = this.nodes.get(this.editing);
      if (node && node.contains(t)) return;
      this.stopEditing();
    }
    if (this.cropping) {
      const ch = t.closest("[data-crop]");
      if (ch) { this.startCropDrag(e, ch.dataset.crop); return; }
      if (t.closest(".cv-crop-frame")) { this.startCropPan(e); return; }
      this.finishCrop();
    }
    this.root.focus({ preventScroll: true });
    if (this.readOnly) return;
    const handle = t.closest("[data-handle]");
    if (handle) {
      const which = handle.dataset.handle;
      if (which === "rot") this.startRotate(e);
      else if (which === "p1" || which === "p2") this.startEndpoint(e, which);
      else this.startResize(e, which);
      return;
    }
    const node = t.closest(".cv-el");
    if (node && this.layer.contains(node)) {
      const id = node.dataset.id;
      const additive = e.shiftKey || e.ctrlKey || e.metaKey;
      if (additive) {
        if (this.sel.has(id)) this.sel.delete(id); else this.sel.add(id);
        this.drawOverlay();
        this.emitSelect();
        if (!this.sel.has(id)) return;
      } else if (!this.sel.has(id)) {
        this.select([id]);
      }
      const now = performance.now();
      if (e.pointerType !== "mouse" && this.lastTap.id === id && now - this.lastTap.t < 320) { this.lastTap = { id: null, t: 0 }; this.editText(id); return; }
      this.lastTap = { id, t: now };
      this.startMove(e);
      return;
    }
    if (!(e.shiftKey || e.ctrlKey || e.metaKey)) this.clearSelection();
    this.startMarquee(e);
  }

  capture(e) {
    try { this.root.setPointerCapture(e.pointerId); } catch { /* pointer already released */ }
    e.preventDefault();
  }

  startMove(e) {
    const items = this.selectedElements().filter((x) => !x.lock);
    if (!items.length) return;
    this.capture(e);
    this.drag = { kind: "move", start: this.toModel(e), before: JSON.stringify(this.elements), moved: false,
      orig: items.map((x) => ({ el: x, x: x.x, y: x.y })), box: union(items.map(aabb)), ids: new Set(items.map((x) => x.id)) };
  }

  startResize(e, dir) {
    const el = this.selectedElements()[0];
    if (!el || el.lock) return;
    this.capture(e);
    const [, sx, sy] = HANDLES.find((hd) => hd[0] === dir);
    const cx = el.x + el.w / 2; const cy = el.y + el.h / 2;
    const [ax, ay] = rotate(-sx * el.w / 2, -sy * el.h / 2, el.rot || 0);
    this.drag = { kind: "resize", el, sx, sy, before: JSON.stringify(this.elements), orig: { ...el }, anchor: { x: cx + ax, y: cy + ay }, ratio: el.w / Math.max(1, el.h) };
  }

  startRotate(e) {
    const el = this.selectedElements()[0];
    if (!el || el.lock) return;
    this.capture(e);
    const c = { x: el.x + el.w / 2, y: el.y + el.h / 2 };
    const p = this.toModel(e);
    this.drag = { kind: "rotate", el, c, before: JSON.stringify(this.elements), startAngle: Math.atan2(p.y - c.y, p.x - c.x), origRot: el.rot || 0 };
  }

  startEndpoint(e, which) {
    const el = this.selectedElements()[0];
    if (!el || el.lock) return;
    this.capture(e);
    const cx = el.x + el.w / 2; const cy = el.y + el.h / 2;
    const [ox, oy] = rotate((which === "p1" ? 1 : -1) * el.w / 2, 0, el.rot || 0);
    this.drag = { kind: "endpoint", el, before: JSON.stringify(this.elements), fixed: { x: cx + ox, y: cy + oy }, which };
  }

  startMarquee(e) {
    this.capture(e);
    const p = this.toModel(e);
    this.marquee = make("div", { class: "cv-marquee" });
    this.drag = { kind: "marquee", start: p, base: new Set(this.sel) };
    this.drawOverlay();
  }

  snapLines(exclude) {
    const xs = [0, this.W / 2, this.W]; const ys = [0, this.H / 2, this.H];
    for (const e of this.elements) {
      if (exclude.has(e.id)) continue;
      const b = aabb(e);
      xs.push(b.x, b.x + b.w / 2, b.x + b.w);
      ys.push(b.y, b.y + b.h / 2, b.y + b.h);
    }
    return { xs, ys };
  }

  snapDelta(values, candidates, threshold) {
    let best = null;
    for (const v of values) for (const c of candidates) {
      const d = c - v;
      if (Math.abs(d) <= threshold && (best === null || Math.abs(d) < Math.abs(best.d))) best = { d, c };
    }
    return best;
  }

  pointerMove(e) {
    const d = this.drag;
    if (!d) {
      if (this.cropDrag) this.cropMove(e);
      return;
    }
    const p = this.toModel(e);
    const noSnap = !this.snap || e.altKey;
    const th = 6 / this.scale;
    if (d.kind === "move") {
      let dx = p.x - d.start.x; let dy = p.y - d.start.y;
      if (!d.moved && Math.hypot(dx, dy) * this.scale < 3) return;
      d.moved = true;
      this.root.classList.add("is-dragging");
      if (e.shiftKey) { if (Math.abs(dx) > Math.abs(dy)) dy = 0; else dx = 0; }
      const gx = []; const gy = [];
      if (!noSnap) {
        const lines = this.snapLines(d.ids);
        const b = d.box;
        const sx = this.snapDelta([b.x + dx, b.x + b.w / 2 + dx, b.x + b.w + dx], lines.xs, th);
        const sy = this.snapDelta([b.y + dy, b.y + b.h / 2 + dy, b.y + b.h + dy], lines.ys, th);
        if (sx) { dx += sx.d; gx.push(sx.c); }
        if (sy) { dy += sy.d; gy.push(sy.c); }
      }
      for (const o of d.orig) {
        o.el.x = Math.round((o.x + dx) * 10) / 10;
        o.el.y = Math.round((o.y + dy) * 10) / 10;
        this.refreshNode(o.el, { full: false });
      }
      this.showGuides(gx, gy);
      this.drawOverlay();
      return;
    }
    if (d.kind === "resize") {
      const el = d.el;
      const rot = el.rot || 0;
      const [lx, ly] = rotate(p.x - d.anchor.x, p.y - d.anchor.y, -rot);
      const minW = 6; const minH = isLine(el) ? 6 : 6;
      let w = d.sx ? Math.max(minW, d.sx * lx) : d.orig.w;
      let h = d.sy ? Math.max(minH, d.sy * ly) : d.orig.h;
      const keep = e.shiftKey || (el.type === "image" && d.sx && d.sy && !e.ctrlKey);
      if (keep && d.sx && d.sy) {
        if (w / d.ratio > h) h = w / d.ratio; else w = h * d.ratio;
      }
      const gx = []; const gy = [];
      if (!noSnap && !rot) {
        const lines = this.snapLines(new Set([el.id]));
        if (d.sx) {
          const edge = d.sx > 0 ? d.anchor.x + w : d.anchor.x - w;
          const s = this.snapDelta([edge], lines.xs, th);
          if (s) { w = Math.max(minW, w + d.sx * s.d); gx.push(s.c); }
        }
        if (d.sy) {
          const edge = d.sy > 0 ? d.anchor.y + h : d.anchor.y - h;
          const s = this.snapDelta([edge], lines.ys, th);
          if (s) { h = Math.max(minH, h + d.sy * s.d); gy.push(s.c); }
        }
      }
      const [ox, oy] = rotate(d.sx * w / 2, d.sy * h / 2, rot);
      const cx = d.anchor.x + ox; const cy = d.anchor.y + oy;
      el.w = Math.round(w * 10) / 10;
      el.h = Math.round(h * 10) / 10;
      el.x = Math.round((cx - w / 2) * 10) / 10;
      el.y = Math.round((cy - h / 2) * 10) / 10;
      d.moved = true;
      this.refreshNode(el, { full: el.type === "shape" });
      this.showGuides(gx, gy);
      this.drawOverlay();
      return;
    }
    if (d.kind === "rotate") {
      const ang = Math.atan2(p.y - d.c.y, p.x - d.c.x);
      let deg = d.origRot + ((ang - d.startAngle) * 180) / Math.PI;
      if (e.shiftKey) deg = Math.round(deg / 15) * 15;
      else { const near = Math.round(deg / 90) * 90; if (Math.abs(deg - near) < 3) deg = near; }
      d.el.rot = norm(deg);
      d.moved = true;
      this.refreshNode(d.el, { full: false });
      this.drawOverlay();
      return;
    }
    if (d.kind === "endpoint") {
      const el = d.el;
      let dx = p.x - d.fixed.x; let dy = p.y - d.fixed.y;
      let ang = (Math.atan2(dy, dx) * 180) / Math.PI;
      const len = Math.max(8, Math.hypot(dx, dy));
      if (e.shiftKey) ang = Math.round(ang / 15) * 15;
      dx = Math.cos(toRad(ang)) * len; dy = Math.sin(toRad(ang)) * len;
      const end = { x: d.fixed.x + dx, y: d.fixed.y + dy };
      const start = d.which === "p2" ? d.fixed : end;
      const stop = d.which === "p2" ? end : d.fixed;
      const cx = (start.x + stop.x) / 2; const cy = (start.y + stop.y) / 2;
      el.w = Math.round(len * 10) / 10;
      el.rot = norm((Math.atan2(stop.y - start.y, stop.x - start.x) * 180) / Math.PI);
      el.x = Math.round((cx - el.w / 2) * 10) / 10;
      el.y = Math.round((cy - el.h / 2) * 10) / 10;
      d.moved = true;
      this.refreshNode(el, { full: true });
      this.drawOverlay();
      return;
    }
    if (d.kind === "marquee") {
      const x = Math.min(d.start.x, p.x); const y = Math.min(d.start.y, p.y);
      const w = Math.abs(p.x - d.start.x); const h = Math.abs(p.y - d.start.y);
      const s = this.scale;
      this.marquee.style.left = `${x * s}px`;
      this.marquee.style.top = `${y * s}px`;
      this.marquee.style.width = `${w * s}px`;
      this.marquee.style.height = `${h * s}px`;
      const hits = this.elements.filter((el) => { const b = aabb(el); return b.x < x + w && b.x + b.w > x && b.y < y + h && b.y + b.h > y; }).map((el) => el.id);
      this.sel = new Set([...d.base, ...hits]);
      this.drawOverlay();
    }
  }

  pointerUp(e) {
    if (this.cropDrag) { this.cropDrag = null; return; }
    const d = this.drag;
    if (!d) return;
    this.drag = null;
    this.root.classList.remove("is-dragging");
    try { this.root.releasePointerCapture(e.pointerId); } catch { /* not captured */ }
    this.showGuides();
    if (d.kind === "marquee") {
      this.marquee = null;
      this.drawOverlay();
      this.emitSelect();
      return;
    }
    if (!d.moved) return;
    const after = JSON.stringify(this.elements);
    const label = { move: "Move", resize: "Resize", rotate: "Rotate", endpoint: "Adjust line" }[d.kind] || "Edit";
    this.record(label, d.before, after);
    this.render();
    this.onChange(label);
  }

  /** Id of the element under a pointer event (pointer capture retargets click/dblclick to the root). */
  idAt(e) {
    const hit = document.elementsFromPoint(e.clientX, e.clientY).find((n) => n.classList?.contains("cv-el") && this.layer.contains(n));
    return hit ? hit.dataset.id : null;
  }

  /** [row, col] of the table cell under a pointer event (null when not over a cell). */
  cellAt(e) {
    const td = document.elementsFromPoint(e.clientX, e.clientY).find((n) => (n.tagName === "TD" || n.tagName === "TH") && n.closest?.(".cv-tbl") && this.layer.contains(n));
    return td ? [Number(td.dataset.r), Number(td.dataset.c)] : null;
  }

  doubleClick(e) {
    if (this.readOnly || this.editing) return;
    const el = this.byId(this.idAt(e));
    if (!el) return;
    if (isTexty(el)) this.editText(el.id);
    else if (isTable(el)) this.editTable(el.id, this.cellAt(e));
    else if (el.type === "image") { this.select([el.id]); this.startCrop(); }
  }

  /* ---------------------------------------------------------------- keyboard */
  keyDown(e) {
    const tableOp = this.onTableKey && e.altKey && e.shiftKey && !e.ctrlKey && !e.metaKey ? TABLE_KEYS[e.key] : null;
    if (tableOp && !this.readOnly) {
      const id = this.editing || (this.sel.size === 1 ? [...this.sel][0] : null);
      if (id && isTable(this.byId(id))) {
        e.preventDefault();
        e.stopPropagation();
        this.onTableKey(id, tableOp, this.editing === id ? this.activeCell() : null);
        return;
      }
    }
    if (this.editing) {
      const k = e.key.toLowerCase();
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); this.stopEditing(); this.root.focus({ preventScroll: true }); return; }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && ["b", "i", "u"].includes(k)) {
        e.preventDefault();
        e.stopPropagation();
        rtFormat(k === "b" ? "bold" : k === "i" ? "italic" : "underline");
        this.syncText();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && ["z", "y", "s"].includes(k)) return; // native text undo / page save shortcut
      if (isTable(this.byId(this.editing))) {
        if (e.key === "Tab") { e.preventDefault(); e.stopPropagation(); this.moveCell(e.shiftKey ? -1 : 1); return; }
        if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
          e.preventDefault();
          e.stopPropagation();
          try { document.execCommand("insertLineBreak"); } catch { /* old browsers */ }
          this.syncText();
          return;
        }
      }
      e.stopPropagation();
      return;
    }
    if (this.cropping) {
      if (e.key === "Enter" || e.key === "Escape") { e.preventDefault(); e.stopPropagation(); this.finishCrop(); }
      return;
    }
    const ctrl = e.ctrlKey || e.metaKey;
    const k = e.key.toLowerCase();
    let handled = true;
    if (e.key === "Delete" || e.key === "Backspace") handled = this.removeSelected() || this.sel.size > 0;
    else if (e.key.startsWith("Arrow") && this.sel.size) {
      const step = e.shiftKey ? 10 : 1;
      const dx = e.key === "ArrowLeft" ? -step : e.key === "ArrowRight" ? step : 0;
      const dy = e.key === "ArrowUp" ? -step : e.key === "ArrowDown" ? step : 0;
      this.nudge(dx, dy);
    } else if (ctrl && ["c", "x", "v"].includes(k)) handled = false; // native copy/cut/paste events (system clipboard)
    else if (ctrl && k === "d") handled = this.duplicateSelected().length > 0;
    else if (ctrl && k === "a") this.selectAll();
    else if (ctrl && e.code === "BracketRight") this.arrange(e.shiftKey ? "front" : "forward");
    else if (ctrl && e.code === "BracketLeft") this.arrange(e.shiftKey ? "back" : "backward");
    else if (e.key === "Escape") { if (this.sel.size) this.clearSelection(); else handled = false; } else if (e.key === "Enter" && !ctrl) {
      const one = this.selectedElements();
      if (one.length === 1 && isTexty(one[0])) this.editText(one[0].id);
      else if (one.length === 1 && isTable(one[0])) this.editTable(one[0].id);
      else if (one.length === 1 && one[0].type === "image") this.startCrop();
      else handled = false;
    } else handled = false;
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  }

  /* ---------------------------------------------------------------- inline text editing */
  editNode() {
    if (!this.editing) return null;
    const node = this.nodes.get(this.editing);
    return node?.querySelector(".cv-paras") || node?.querySelector(".cv-tbl") || null;
  }

  /** Edit the cells of a table element in place (at = [row, col] to start in). */
  editTable(id, at = null) {
    const el = this.byId(id);
    if (!el || this.readOnly || el.lock || !isTable(el)) return false;
    if (this.editing) this.stopEditing();
    this.sel = new Set([id]);
    this.editing = id;
    const node = renderElement(el, { theme: this.getTheme?.() || null, placeholders: false });
    node.classList.add("cv-editing");
    const old = this.nodes.get(id);
    if (old) old.replaceWith(node); else this.layer.append(node);
    this.nodes.set(id, node);
    this.keys.delete(id);
    const table = node.querySelector(".cv-tbl");
    const cells = [...table.querySelectorAll("td, th")];
    for (const td of cells) { td.contentEditable = "true"; td.spellcheck = true; }
    this.editState = JSON.stringify(this.elements);
    this.editStart = this.editState;
    this.onEditInput = () => this.syncText();
    table.addEventListener("input", this.onEditInput);
    table.addEventListener("paste", pastePlain);
    const target = (at && cells.find((td) => Number(td.dataset.r) === at[0] && Number(td.dataset.c) === at[1])) || cells[0];
    this.focusCell(target, true);
    this.drawOverlay();
    this.emitSelect();
    this.onChange("edit-start", { editing: true });
    return true;
  }

  focusCell(td, selectAll = false) {
    if (!td) return;
    td.focus({ preventScroll: true });
    const range = document.createRange();
    range.selectNodeContents(td);
    if (!selectAll) range.collapse(false);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }

  /** Tab / Shift+Tab while editing a table: the next / previous cell. */
  moveCell(delta) {
    const table = this.editNode();
    if (!table) return;
    const cells = [...table.querySelectorAll("td, th")];
    let n = window.getSelection()?.anchorNode || null;
    if (n && n.nodeType === 3) n = n.parentElement;
    const current = n?.closest?.("td, th");
    const i = cells.indexOf(current);
    const next = cells[Math.max(0, Math.min(cells.length - 1, (i < 0 ? 0 : i) + delta))];
    if (next && next !== current) this.focusCell(next, true);
  }

  /** [row, col] of the cell holding the caret while a table is edited (null otherwise). */
  activeCell() {
    let n = window.getSelection()?.anchorNode || null;
    if (n && n.nodeType === 3) n = n.parentElement;
    const td = n?.closest?.(".cv-tbl td, .cv-tbl th");
    return td && this.layer.contains(td) ? [Number(td.dataset.r), Number(td.dataset.c)] : null;
  }

  editText(id) {
    const el = this.byId(id);
    if (!el || this.readOnly || el.lock || !isTexty(el)) return false;
    if (this.editing) this.stopEditing();
    this.sel = new Set([id]);
    this.editing = id;
    if (!el.paras || !el.paras.length) el.paras = [{ runs: [] }];
    const node = renderElement(el, { theme: this.getTheme?.() || null, placeholders: false, bake: true });
    node.classList.add("cv-editing");
    const old = this.nodes.get(id);
    if (old) old.replaceWith(node); else this.layer.append(node);
    this.nodes.set(id, node);
    this.keys.delete(id);
    const ed = node.querySelector(".cv-paras");
    ed.contentEditable = "true";
    ed.spellcheck = true;
    ed.setAttribute("role", "textbox");
    ed.setAttribute("aria-multiline", "true");
    this.editState = JSON.stringify(this.elements);
    this.editStart = this.editState;
    this.onEditInput = () => this.syncText();
    ed.addEventListener("input", this.onEditInput);
    ed.addEventListener("paste", pastePlain);
    ed.focus({ preventScroll: true });
    try {
      document.execCommand("defaultParagraphSeparator", false, "div");
      document.execCommand("styleWithCSS", false, false);
    } catch { /* old browsers */ }
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(ed);
    sel.removeAllRanges();
    sel.addRange(range);
    this.drawOverlay();
    this.emitSelect();
    this.onChange("edit-start", { editing: true });
    return true;
  }

  /** Read the edited text back into the element (called on input and after toolbar formatting). */
  syncText() {
    const id = this.editing;
    const ed = this.editNode();
    const el = this.byId(id);
    if (!ed || !el) return;
    if (isTable(el)) {
      el.rows = readTableRows(ed, el.rows);
    } else {
      el.paras = readParas(ed);
      el.style = { ...(el.style || {}) };
      delete el.style.bold;
      delete el.style.italic;
    }
    const after = JSON.stringify(this.elements);
    if (after === this.editState) return;
    this.record("Edit text", this.editState, after, `text-${id}`);
    this.editState = after;
    this.onChange("Edit text", { typing: true });
  }

  stopEditing(sync = true) {
    if (!this.editing) return;
    const id = this.editing;
    const ed = this.editNode();
    if (ed && sync) this.syncText();
    if (ed) {
      ed.removeEventListener("input", this.onEditInput);
      ed.removeEventListener("paste", pastePlain);
      ed.contentEditable = "false";
    }
    this.editing = null;
    this.keys.delete(id);
    window.getSelection()?.removeAllRanges();
    this.render();
    this.onChange("edit-stop", { editing: false });
  }

  /** Apply inline formatting to the text being edited (toolbar buttons). */
  formatText(command, value = null) {
    if (!this.editing) return false;
    const ok = rtFormat(command, value, { theme: this.getTheme?.() || null });
    this.syncText();
    return ok;
  }

  /* ---------------------------------------------------------------- image crop */
  startCrop() {
    const el = this.selectedElements()[0];
    if (!el || el.type !== "image" || el.lock || this.readOnly) return false;
    this.stopEditing();
    const c = { l: 0, t: 0, r: 0, b: 0, ...(el.crop || {}) };
    const fw = Math.max(0.05, 1 - c.l - c.r); const fh = Math.max(0.05, 1 - c.t - c.b);
    const fullW = el.w / fw; const fullH = el.h / fh;
    const ax = (-0.5 + c.l) * fullW; const bx = (0.5 - c.r) * fullW;
    const ay = (-0.5 + c.t) * fullH; const by = (0.5 - c.b) * fullH;
    const [vx, vy] = rotate((ax + bx) / 2, (ay + by) / 2, el.rot || 0);
    const ec = { x: el.x + el.w / 2, y: el.y + el.h / 2 };
    this.cropping = { id: el.id, el, before: JSON.stringify(this.elements), fullW, fullH, fc: { x: ec.x - vx, y: ec.y - vy }, ax, bx, ay, by };
    this.root.classList.add("is-cropping");
    this.drawOverlay();
    hint("Drag the crop handles - Enter or Esc to finish");
    return true;
  }

  drawCrop() {
    const c = this.cropping;
    if (!c) return;
    const s = this.scale;
    const el = c.el;
    const rot = el.rot || 0;
    const ghost = make("div", { class: "cv-crop-ghost" });
    ghost.style.left = `${(c.fc.x - c.fullW / 2) * s}px`;
    ghost.style.top = `${(c.fc.y - c.fullH / 2) * s}px`;
    ghost.style.width = `${c.fullW * s}px`;
    ghost.style.height = `${c.fullH * s}px`;
    if (rot) ghost.style.transform = `rotate(${rot}deg)`;
    const img = document.createElement("img");
    img.src = el.src;
    img.alt = "";
    img.draggable = false;
    ghost.append(img);
    const frame = make("div", { class: "cv-crop-frame" });
    frame.style.left = `${(c.ax + c.fullW / 2) * s}px`;
    frame.style.top = `${(c.ay + c.fullH / 2) * s}px`;
    frame.style.width = `${(c.bx - c.ax) * s}px`;
    frame.style.height = `${(c.by - c.ay) * s}px`;
    for (const [dir] of HANDLES) frame.append(make("div", { class: `cv-crop-handle cv-h-${dir}`, dataset: { crop: dir } }));
    ghost.append(frame);
    this.overlay.append(ghost);
  }

  startCropDrag(e, dir) {
    try { this.root.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    e.preventDefault();
    const [, sx, sy] = HANDLES.find((hd) => hd[0] === dir);
    this.cropDrag = { sx, sy, mode: "edge" };
  }

  startCropPan(e) {
    try { this.root.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    e.preventDefault();
    const c = this.cropping;
    this.cropDrag = { mode: "pan", start: this.toModel(e), fc: { ...c.fc }, ax: c.ax, bx: c.bx, ay: c.ay, by: c.by };
  }

  cropMove(e) {
    const c = this.cropping;
    const d = this.cropDrag;
    if (!c || !d) return;
    const el = c.el;
    const rot = el.rot || 0;
    const p = this.toModel(e);
    const min = 12;
    if (d.mode === "pan") {
      // move the picture under a fixed frame (the frame keeps its place on the slide)
      const [dx, dy] = rotate(p.x - d.start.x, p.y - d.start.y, -rot);
      const w = d.bx - d.ax; const h = d.by - d.ay;
      const shiftX = Math.max(-c.fullW / 2 - d.ax, Math.min(c.fullW / 2 - d.bx, -dx));
      const shiftY = Math.max(-c.fullH / 2 - d.ay, Math.min(c.fullH / 2 - d.by, -dy));
      c.ax = d.ax + shiftX; c.bx = c.ax + w; c.ay = d.ay + shiftY; c.by = c.ay + h;
      const [wx, wy] = rotate(-shiftX, -shiftY, rot);
      c.fc = { x: d.fc.x + wx, y: d.fc.y + wy };
    } else {
      const [qx, qy] = rotate(p.x - c.fc.x, p.y - c.fc.y, -rot);
      if (d.sx < 0) c.ax = Math.max(-c.fullW / 2, Math.min(qx, c.bx - min));
      if (d.sx > 0) c.bx = Math.min(c.fullW / 2, Math.max(qx, c.ax + min));
      if (d.sy < 0) c.ay = Math.max(-c.fullH / 2, Math.min(qy, c.by - min));
      if (d.sy > 0) c.by = Math.min(c.fullH / 2, Math.max(qy, c.ay + min));
    }
    const r4 = (v) => Math.max(0, Math.min(0.95, Math.round(v * 10000) / 10000));
    el.crop = { l: r4(c.ax / c.fullW + 0.5), r: r4(0.5 - c.bx / c.fullW), t: r4(c.ay / c.fullH + 0.5), b: r4(0.5 - c.by / c.fullH) };
    el.w = Math.round((c.bx - c.ax) * 10) / 10;
    el.h = Math.round((c.by - c.ay) * 10) / 10;
    const [vx, vy] = rotate((c.ax + c.bx) / 2, (c.ay + c.by) / 2, rot);
    el.x = Math.round((c.fc.x + vx - el.w / 2) * 10) / 10;
    el.y = Math.round((c.fc.y + vy - el.h / 2) * 10) / 10;
    const node = renderElement(el, { theme: this.getTheme?.() || null, placeholders: this.placeholders });
    this.nodes.get(el.id)?.replaceWith(node);
    this.nodes.set(el.id, node);
    this.keys.set(el.id, JSON.stringify(el));
    this.drawOverlay();
  }

  finishCrop() {
    const c = this.cropping;
    if (!c) return;
    this.cropping = null;
    this.cropDrag = null;
    this.root.classList.remove("is-cropping");
    const after = JSON.stringify(this.elements);
    if (after !== c.before) {
      this.record("Crop image", c.before, after);
      this.onChange("Crop image");
    }
    this.render();
  }

  cancelCrop() {
    if (!this.cropping) return;
    this.finishCrop();
  }

  /* ---------------------------------------------------------------- context menu */
  defaultMenuItems() {
    const items = this.selectedElements();
    const n = items.length;
    const one = n === 1 ? items[0] : null;
    const locked = items.some((e) => e.lock);
    return [
      { label: "Cut", icon: "cut", shortcut: "Ctrl+X", disabled: !n, action: () => this.cut() },
      { label: "Copy", icon: "copy", shortcut: "Ctrl+C", disabled: !n, action: () => this.copy() },
      { label: "Paste", icon: "paste", shortcut: "Ctrl+V", action: () => this.paste() },
      { label: "Duplicate", icon: "duplicate", shortcut: "Ctrl+D", disabled: !n, action: () => this.duplicateSelected() },
      { sep: true },
      one && isTexty(one) ? { label: "Edit text", icon: "text", shortcut: "Enter", disabled: one.lock, action: () => this.editText(one.id) } : null,
      one && isTable(one) ? { label: "Edit cells", icon: "table", shortcut: "Enter", disabled: one.lock, action: () => this.editTable(one.id) } : null,
      one && one.type === "image" ? { label: "Crop image", icon: "crop", disabled: one.lock, action: () => this.startCrop() } : null,
      one && one.type === "image" && one.crop && (one.crop.l || one.crop.t || one.crop.r || one.crop.b) ? { label: "Reset crop", icon: "refresh", action: () => this.resetCrop(one.id) } : null,
      { sep: true },
      { label: "Bring to front", icon: "front", shortcut: "Ctrl+Shift+]", disabled: !n, action: () => this.arrange("front") },
      { label: "Bring forward", icon: "forward", shortcut: "Ctrl+]", disabled: !n, action: () => this.arrange("forward") },
      { label: "Send backward", icon: "backward", shortcut: "Ctrl+[", disabled: !n, action: () => this.arrange("backward") },
      { label: "Send to back", icon: "back", shortcut: "Ctrl+Shift+[", disabled: !n, action: () => this.arrange("back") },
      { sep: true },
      { label: n > 1 ? "Align left edges" : "Align to left of canvas", icon: "alignObjLeft", disabled: !n, action: () => this.align("left") },
      { label: "Align centres", icon: "alignObjCenter", disabled: !n, action: () => this.align("center") },
      { label: "Align middles", icon: "alignObjMiddle", disabled: !n, action: () => this.align("middle") },
      { sep: true },
      { label: locked ? "Unlock" : "Lock position", icon: locked ? "unlock" : "lock", disabled: !n, action: () => this.updateSelected({ lock: locked ? undefined : true }, locked ? "Unlock" : "Lock") },
      { label: "Delete", icon: "trash", shortcut: "Del", danger: true, disabled: !n, action: () => this.removeSelected() },
    ];
  }

  resetCrop(id) {
    const el = this.byId(id);
    if (!el?.crop) return false;
    const c = el.crop;
    const fw = Math.max(0.05, 1 - c.l - c.r); const fh = Math.max(0.05, 1 - c.t - c.b);
    const fullW = el.w / fw; const fullH = el.h / fh;
    const ax = (-0.5 + c.l) * fullW; const ay = (-0.5 + c.t) * fullH;
    const bx = (0.5 - c.r) * fullW; const by = (0.5 - c.b) * fullH;
    const [vx, vy] = rotate((ax + bx) / 2, (ay + by) / 2, el.rot || 0);
    const fc = { x: el.x + el.w / 2 - vx, y: el.y + el.h / 2 - vy };
    return this.update(id, { crop: { l: 0, t: 0, r: 0, b: 0 }, w: Math.round(fullW), h: Math.round(fullH), x: Math.round(fc.x - fullW / 2), y: Math.round(fc.y - fullH / 2) }, "Reset crop");
  }

  contextMenuEvent(e) {
    if (this.editing) return; // native menu (spelling) while typing
    e.preventDefault();
    if (this.readOnly) return;
    const node = e.target.closest(".cv-el");
    if (node && this.layer.contains(node)) {
      if (!this.sel.has(node.dataset.id)) this.select([node.dataset.id]);
    } else if (!e.target.closest(".cv-sel")) this.clearSelection();
    this.root.focus({ preventScroll: true });
    if (this.onContext) this.onContext(e, this.selected());
    else contextMenu(e.clientX, e.clientY, this.defaultMenuItems());
  }

  focus() { this.root.focus({ preventScroll: true }); }

  destroy() {
    this.stopEditing(false);
    this.root.removeEventListener("pointerdown", this.onDown);
    this.root.removeEventListener("pointermove", this.onMoveEv);
    this.root.removeEventListener("pointerup", this.onUpEv);
    this.root.removeEventListener("pointercancel", this.onUpEv);
    this.root.removeEventListener("keydown", this.onKey);
    this.root.removeEventListener("contextmenu", this.onCtx);
    this.root.removeEventListener("dblclick", this.onDbl);
    this.root.removeEventListener("copy", this.onCopyEv);
    this.root.removeEventListener("cut", this.onCutEv);
    this.root.removeEventListener("paste", this.onPasteEv);
    this.root.remove();
    this.nodes.clear();
  }
}
