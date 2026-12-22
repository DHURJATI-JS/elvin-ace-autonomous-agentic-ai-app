/*! Elvin Ace - photo-viewer.js: every content picture of the app opens in this full-screen viewer, never a new tab.
    * one delegated click handler (capture phase) for pictures and for links that wrap pictures. UI images are left
      alone: icons, avatars, logos, emoji, pictures under 48 px, anything inside [data-no-viewer], pictures inside
      buttons / editors, links to pages. [data-viewer] opts a picture in, data-viewer-src gives its full-size URL.
    * view: zoom (wheel, buttons, pinch, double-click), pan, fit / 100 %, previous / next among the page's pictures,
      name + size (GET /api/photo-editor/source for pictures that are files in Files), Download, Open original, Close
    * keys: Esc, arrows, + / -, 0 (fit), 1 (100 %), E (edit), Ctrl+Z / Ctrl+Y while editing; focus trap, focus restored
    * edit mode on a canvas: crop (free + presets), rotate, flip, brightness / contrast / saturation / exposure /
      warmth, filters, resize, pen + text, undo / redo, reset, hold-to-compare. Save as a new version of the file,
      save a copy to Files ("Edited images") - POST /api/photo-editor/save - or download. Pictures from other sites
      can be viewed but not edited (the browser does not let a page read their pixels). */
import { api } from "./api.js";
import { confirmDialog, el, fmtBytes, svgIcon, toast } from "./ui.js";
import "./media-download.js"; // the download link on pictures and videos

const MIN_PX = 48;
const MAX_EDIT_PIXELS = 50e6;
const HISTORY = 30;
const SKIP_PAGES = new Set(["browser", "office-doc", "office-slides", "office-present", "office-sheet", "live", "immersive"]);
const UI_CLASS = /(^|[\s_-])(avatar|logo|logo-orb|icon|emoji|favicon|spinner)([\s_-]|$)/i;
const INTERACTIVE = "button, [role=button], [role=option], [role=gridcell], [role=menuitem], [role=tab], [role=application], label, summary, select, [contenteditable=''], [contenteditable=true], [draggable=true]";
const IMAGE_PATH = /\.(png|jpe?g|jfif|gif|webp|bmp|avif|svg)$|^\/files\/\d+\/(preview|download)$|^\/api\/files\/\d+\/(thumb|versions\/\d+\/download)$|^\/api\/media\/items\/\d+\/(file|thumb)$/i;
const MIME = { PNG: "image/png", JPEG: "image/jpeg", WEBP: "image/webp" };
const EXT_MIME = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", jfif: "image/jpeg", webp: "image/webp" };
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp" };
const ZERO = { brightness: 0, contrast: 0, saturation: 0, exposure: 0, warmth: 0 };
const ADJUST = [["brightness", "Brightness"], ["contrast", "Contrast"], ["saturation", "Saturation"], ["exposure", "Exposure"], ["warmth", "Warmth"]];
const FILTERS = [["none", "None"], ["grayscale", "Grayscale"], ["sepia", "Sepia"], ["vivid", "Vivid"], ["cool", "Cool"], ["warm", "Warm"]];
const RATIOS = [["free", "Free", 0], ["original", "Original", -1], ["1:1", "1:1", 1], ["4:3", "4:3", 4 / 3], ["3:2", "3:2", 3 / 2], ["16:9", "16:9", 16 / 9], ["9:16", "9:16", 9 / 16]];
const NO_EDIT = "This picture comes from another website, so the browser does not let Elvin read its pixels: it can be viewed and downloaded here, not edited.";
const I = {
  zoomIn: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM21 21l-5-5M11 8v6M8 11h6",
  zoomOut: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM21 21l-5-5M8 11h6",
  fit: "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5",
  edit: "M4 20h4L19 9l-4-4L4 16v4zM13.5 6.5l4 4",
  download: "M12 4v11m0 0-4-4m4 4 4-4M5 20h14",
  external: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
  close: "M6 6l12 12M18 6 6 18",
  prev: "m15 5-7 7 7 7",
  next: "m9 5 7 7-7 7",
  undo: "M9 14 4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3",
  redo: "m15 14 5-5-5-5M20 9H10a6 6 0 0 0 0 12h3",
  reset: "M4 4v6h6M20 12a8 8 0 1 1-2.3-5.7L20 8",
  compare: "M12 3v18M5 7h4v10H5zM15 7h4v10h-4z",
  rotL: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5",
  rotR: "M21 12a9 9 0 1 1-3-6.7L21 8M21 3v5h-5",
  flipH: "M12 3v18M8 7l-5 5 5 5V7zM16 7l5 5-5 5V7z",
  flipV: "M3 12h18M7 8l5-5 5 5H7zM7 16l5 5 5-5H7z",
};

/* ------------------------------------------------------------------------------------------------ which pictures */
function pathOf(url) {
  try {
    const u = new URL(url, location.href);
    return u.origin === location.origin ? u.pathname + u.search : null;
  } catch { return null; }
}

export function sameOrigin(url) {
  if (/^(data:image\/|blob:)/i.test(url || "")) return true;
  return pathOf(url) !== null;
}

/** The picture a link points at, or null for links to pages (those keep working as links). */
function imageHref(a) {
  const href = a?.getAttribute("href") || "";
  if (!href || href.startsWith("#") || /^javascript:/i.test(href)) return null;
  if (/^data:image\//i.test(href) && !/^data:image\/svg/i.test(href)) return href;
  let u;
  try { u = new URL(href, location.href); } catch { return null; }
  if (!/^(https?|blob):$/.test(u.protocol)) return null;
  return u.protocol === "blob:" || IMAGE_PATH.test(u.pathname) ? u.href : null;
}

/** A link that shows a picture: its URL is a picture's, it points at the picture it wraps, or it is marked. */
function pictureLink(link, img) {
  if (!link || link.hasAttribute("download")) return null; // a download link keeps downloading
  const href = imageHref(link);
  if (href) return href;
  const raw = link.getAttribute("href") || "";
  if (!raw || raw.startsWith("#") || /^javascript:/i.test(raw)) return null;
  return link.hasAttribute("data-viewer") || link.href === (img.currentSrc || img.src) ? link.href : null;
}

export function fullSource(img, link) {
  if (img.dataset.viewerSrc) return img.dataset.viewerSrc;
  const fromLink = pictureLink(link, img);
  if (fromLink) return fromLink;
  const src = img.currentSrc || img.src;
  const p = pathOf(src);
  if (p) {
    let m = p.match(/^\/api\/files\/(\d+)\/thumb/);
    if (m) return `/files/${m[1]}/preview`;
    m = p.match(/^\/api\/media\/items\/(\d+)\/thumb/);
    if (m) return `/api/media/items/${m[1]}/file`;
  }
  return src;
}

export function isContentImage(img) {
  if (!(img instanceof HTMLImageElement)) return false;
  if (!img.currentSrc && !img.getAttribute("src")) return false;
  if (img.closest("[data-no-viewer]")) return false;
  if (img.closest("[data-viewer]")) return true;
  if (SKIP_PAGES.has(document.body?.dataset.page || "")) return false;
  if (img.getAttribute("aria-hidden") === "true" || img.getAttribute("role") === "presentation") return false;
  if (UI_CLASS.test(img.getAttribute("class") || "") || UI_CLASS.test(img.parentElement?.getAttribute("class") || "")) return false;
  const r = img.getBoundingClientRect();
  if (r.width < MIN_PX || r.height < MIN_PX) return false;
  if (img.complete && img.naturalWidth && img.naturalWidth < MIN_PX && img.naturalHeight < MIN_PX) return false;
  if (img.closest(INTERACTIVE)) return false;
  const link = img.closest("a[href]");
  return !link || !!pictureLink(link, img);
}

export function nameFromUrl(url) {
  if (/^data:/i.test(url)) return "Picture";
  const p = pathOf(url) ?? url;
  const last = decodeURIComponent((p.split("?")[0].split("/").pop() || "").trim());
  return /\.[a-z0-9]{2,5}$/i.test(last) ? last : "Picture";
}

function nameFor(img, src) {
  const own = img.dataset.viewerName || img.getAttribute("title") || img.getAttribute("data-tip-title") || "";
  const alt = (img.getAttribute("alt") || "").replace(/^Preview of\s+/i, "").trim();
  return (own || (alt && !/^(image|picture|photo)$/i.test(alt) ? alt : "") || nameFromUrl(src)).slice(0, 160);
}

function collect(clicked) {
  const scope = clicked.closest("[data-viewer-group], .dialog-backdrop, [role=dialog]") || document;
  const items = [];
  const seen = new Map();
  for (const img of scope.querySelectorAll("img")) {
    if (img !== clicked && !isContentImage(img)) continue;
    const src = fullSource(img, img.closest("a[href]"));
    if (!src) continue;
    if (seen.has(src)) { if (img === clicked) seen.get(src).node = img; continue; }
    const item = { src, thumb: img.currentSrc || img.src, name: nameFor(img, src), node: img, file: undefined };
    seen.set(src, item);
    items.push(item);
  }
  const index = Math.max(0, items.findIndex((i) => i.node === clicked));
  return { items, index };
}

/* ------------------------------------------------------------------------------------------------ helpers */
const canvasOf = (w, h) => { const c = document.createElement("canvas"); c.width = Math.max(1, Math.round(w)); c.height = Math.max(1, Math.round(h)); return c; };
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

function clone(src) {
  const c = canvasOf(src.width, src.height);
  c.getContext("2d").drawImage(src, 0, 0);
  return c;
}

function rotated(src, dir) {
  const c = canvasOf(src.height, src.width);
  const x = c.getContext("2d");
  x.translate(c.width / 2, c.height / 2);
  x.rotate(dir * Math.PI / 2);
  x.drawImage(src, -src.width / 2, -src.height / 2);
  return c;
}

function flipped(src, horizontal) {
  const c = canvasOf(src.width, src.height);
  const x = c.getContext("2d");
  x.translate(horizontal ? c.width : 0, horizontal ? 0 : c.height);
  x.scale(horizontal ? -1 : 1, horizontal ? 1 : -1);
  x.drawImage(src, 0, 0);
  return c;
}

function cropped(src, r) {
  const c = canvasOf(r.w, r.h);
  c.getContext("2d").drawImage(src, r.x, r.y, r.w, r.h, 0, 0, c.width, c.height);
  return c;
}

function resized(src, w, h) {
  let cur = src;
  while (cur.width / 2 >= w && cur.height / 2 >= h) { // halve step by step: a smooth downscale
    const half = canvasOf(cur.width / 2, cur.height / 2);
    const hx = half.getContext("2d");
    hx.imageSmoothingQuality = "high";
    hx.drawImage(cur, 0, 0, half.width, half.height);
    cur = half;
  }
  const c = canvasOf(w, h);
  const x = c.getContext("2d");
  x.imageSmoothingQuality = "high";
  x.drawImage(cur, 0, 0, c.width, c.height);
  return c;
}

/** Brightness / contrast / exposure through one lookup table, then saturation, filter and warmth per pixel. */
export function applyPixels(d, a, filter) {
  const lut = new Uint8ClampedArray(256);
  const expo = 2 ** (a.exposure / 50);
  const c = a.contrast * 2.55;
  const cf = ((259 * (c + 255)) / (255 * (259 - c))) * (filter === "vivid" ? 1.12 : 1);
  const b = a.brightness * 1.28;
  for (let i = 0; i < 256; i++) lut[i] = (i * expo - 128) * cf + 128 + b;
  const sat = (1 + a.saturation / 100) * (filter === "vivid" ? 1.35 : 1);
  const warm = a.warmth * 0.35 + (filter === "warm" ? 18 : filter === "cool" ? -18 : 0);
  const gray = filter === "grayscale";
  const sepia = filter === "sepia";
  for (let i = 0; i < d.length; i += 4) {
    let r = lut[d[i]], g = lut[d[i + 1]], bl = lut[d[i + 2]];
    if (sat !== 1 || gray || sepia) {
      const y = 0.2126 * r + 0.7152 * g + 0.0722 * bl;
      if (gray) { r = y; g = y; bl = y; }
      else {
        if (sepia) { const rr = 0.393 * r + 0.769 * g + 0.189 * bl, gg = 0.349 * r + 0.686 * g + 0.168 * bl; bl = 0.272 * r + 0.534 * g + 0.131 * bl; r = rr; g = gg; }
        if (sat !== 1) { r = y + (r - y) * sat; g = y + (g - y) * sat; bl = y + (bl - y) * sat; }
      }
    }
    if (warm) { r += warm; g += warm * 0.15; bl -= warm; }
    d[i] = r; d[i + 1] = g; d[i + 2] = bl;
  }
}

function dataUrlBlob(url) {
  const [head, body] = url.split(",", 2);
  const mime = (head.match(/^data:([^;,]+)/) || [])[1] || "application/octet-stream";
  const bin = /;base64/i.test(head) ? atob(body) : decodeURIComponent(body);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Blob([bytes], { type: mime });
}

function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: name, class: "hidden" });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

function button(icon, label, onClick, extra = {}) {
  const b = el("button", { type: "button", class: `pv-btn ${extra.cls || ""}`, title: extra.title || label, "aria-label": label, ...(extra.attrs || {}) },
    icon ? svgIcon(icon, "size-[18px]") : null, extra.text ? el("span", { text: extra.text }) : null);
  b.addEventListener("click", onClick);
  return b;
}

/* ------------------------------------------------------------------------------------------------ the viewer */
const V = { open: false, items: [], index: 0, trigger: null, inerted: null, mode: "view", meta: new Map(), below: [],
  ready: false }; // ready: the view belongs to the picture shown now (measure)
const view = { scale: 1, fit: 1, x: 0, y: 0, w: 0, h: 0 };
const pointers = new Map();
let gesture = null;
let ui = null;

function build() {
  const img = el("img", { class: "pv-img", alt: "", draggable: "false" });
  const stage = el("div", { class: "pv-stage" }, img, el("div", { class: "pv-spin", "aria-hidden": "true" }));
  const status = el("p", { class: "pv-msg", role: "status", "aria-live": "polite" });
  const name = el("div", { class: "pv-name" });
  const sub = el("div", { class: "pv-sub" });
  const zoomLabel = el("button", { type: "button", class: "pv-btn pv-zoom", title: "Zoom level - click to switch between fit and 100 % (0 / 1)", "aria-label": "Toggle fit or actual size" });
  const editBtn = button(I.edit, "Edit picture", () => enterEdit(), { text: "Edit", cls: "pv-edit-btn", title: "Edit this picture: crop, rotate, adjust, filters, draw, resize (E)" });
  const prev = button(I.prev, "Previous picture", () => step(-1), { cls: "pv-nav pv-prev", title: "Previous picture (←)" });
  const next = button(I.next, "Next picture", () => step(1), { cls: "pv-nav pv-next", title: "Next picture (→)" });
  const viewTools = el("div", { class: "pv-tools" },
    button(I.zoomOut, "Zoom out", () => zoomBy(1 / 1.25), { title: "Zoom out (-)" }), zoomLabel,
    button(I.zoomIn, "Zoom in", () => zoomBy(1.25), { title: "Zoom in (+)" }),
    button(I.fit, "Fit to screen", () => fit(), { title: "Fit the picture to the screen (0)" }),
    el("span", { class: "pv-sep", "aria-hidden": "true" }), editBtn,
    button(I.download, "Download", () => downloadCurrent(), { title: "Download this picture" }),
    button(I.external, "Open original", () => openOriginal(), { title: "Open the original file in a new tab" }),
    button(I.close, "Close viewer", () => close(), { cls: "pv-close", title: "Close (Esc)" }));
  const head = el("div", { class: "pv-head" }, el("div", { class: "pv-info" }, name, sub), viewTools);
  const editor = buildEditor();
  const root = el("div", { class: "pv-root", role: "dialog", "aria-modal": "true", "aria-label": "Picture viewer", "data-no-viewer": "", "data-mode": "view", hidden: "" },
    head, el("div", { class: "pv-body" }, stage, prev, next, editor.stageWrap, editor.panel), status);
  zoomLabel.addEventListener("click", () => { if (measure()) (Math.abs(view.scale - 1) < 0.01 ? fit() : zoomTo(1)); });
  wireStage(stage);
  document.body.append(root);
  ui = { root, img, stage, status, name, sub, zoomLabel, editBtn, prev, next, ...editor };
  img.addEventListener("load", onLoaded);
  img.addEventListener("error", onFailed);
  return ui;
}

function setStatus(text) { if (ui) ui.status.textContent = text || ""; }

function open(items, index, trigger) {
  if (!items.length) return;
  if (!ui) build();
  V.items = items;
  V.trigger = trigger;
  V.open = true;
  V.mode = "view";
  ui.root.hidden = false;
  ui.root.dataset.mode = "view";
  document.body.classList.add("pv-open");
  // dialogs already open (a Files preview the picture was clicked in) stay below; new ones (discard? approvals) go above
  V.below = [...document.querySelectorAll("#dialog-root .dialog-backdrop")];
  V.below.forEach((b) => b.classList.add("pv-below"));
  const app = document.getElementById("app");
  if (app && !app.hasAttribute("inert") && !app.contains(ui.root)) { app.setAttribute("inert", ""); V.inerted = app; }
  show(index);
  setTimeout(() => ui.root.querySelector(".pv-close")?.focus(), 30);
}

async function close() {
  if (!V.open) return;
  if (V.mode === "edit" && E.dirty && !(await confirmDialog("Discard your edits?", "The changes to this picture are not saved.", { danger: true, okLabel: "Discard" }))) return;
  leaveEdit(true);
  V.open = false;
  ui.root.hidden = true;
  ui.img.removeAttribute("src");
  document.body.classList.remove("pv-open");
  V.below.forEach((b) => b.classList.remove("pv-below"));
  V.below = [];
  V.inerted?.removeAttribute("inert");
  V.inerted = null;
  const back = V.trigger;
  V.trigger = null;
  if (back && back.isConnected && typeof back.focus === "function") back.focus({ preventScroll: true });
}

function current() { return V.items[V.index]; }

function show(index) {
  const n = V.items.length;
  V.index = ((index % n) + n) % n;
  const item = current();
  ui.root.classList.add("is-loading");
  ui.prev.hidden = ui.next.hidden = n < 2;
  ui.name.textContent = item.name;
  ui.sub.textContent = n > 1 ? `${V.index + 1} / ${n}` : "";
  item.editable = sameOrigin(item.src);
  syncEditButton(item);
  setStatus("");
  load(item.src);
  lookup(item);
}

function load(src) { V.ready = false; ui.img.src = src; }

/** Is the size the browser reports this picture's own? Until the new picture has one, it reports the previous one's. */
function sized() { return ui.img.naturalWidth > 0 && (V.ready || ui.img.currentSrc === ui.img.src); }

/** Size and fit the picture, once per picture; false while its size is unknown. Every zoom asks here first: the size
    comes before the load event (long before it on a slow line), and a zoom made in between must stay when the event
    comes. */
function measure(loaded = false) {
  if (V.ready) return true;
  if (!loaded && !sized()) return false;
  V.ready = true;
  view.w = ui.img.naturalWidth || 1;
  view.h = ui.img.naturalHeight || 1;
  ui.img.style.width = `${view.w}px`;
  ui.img.style.height = `${view.h}px`;
  fit();
  return true;
}

function syncEditButton(item) {
  const ok = item.editable !== false;
  ui.editBtn.setAttribute("aria-disabled", ok ? "false" : "true");
  ui.editBtn.title = ok ? "Edit this picture: crop, rotate, adjust, filters, draw, resize (E)" : NO_EDIT;
}

function infoLine(item) {
  const parts = [];
  if (V.items.length > 1) parts.push(`${V.index + 1} / ${V.items.length}`);
  if (sized()) parts.push(`${ui.img.naturalWidth} × ${ui.img.naturalHeight} px`);
  if (item.file?.size) parts.push(fmtBytes(item.file.size));
  if (item.file?.versions > 1) parts.push(`version ${item.file.versions}`);
  if (item.editable === false) parts.push("from another site");
  return parts.join(" · ");
}

async function lookup(item) {
  const path = pathOf(item.src);
  if (!path || item.file !== undefined) { ui.sub.textContent = infoLine(item); return; }
  if (V.meta.has(path)) { item.file = V.meta.get(path); }
  else {
    try { item.file = await api.get(`/api/photo-editor/source?url=${encodeURIComponent(path)}`); }
    catch { item.file = null; }
    V.meta.set(path, item.file);
  }
  if (item.file?.name) item.name = item.file.name;
  if (current() === item) { ui.name.textContent = item.name; ui.sub.textContent = infoLine(item); syncSave(); }
}

function onLoaded() {
  const item = current();
  ui.root.classList.remove("is-loading");
  measure(true);
  if (item) ui.sub.textContent = infoLine(item);
}

function onFailed() {
  const item = current();
  if (item && item.thumb && item.src !== item.thumb && !item.triedThumb) {
    item.triedThumb = true;
    item.src = item.thumb; // the full-size file is gone or refused: show what the page showed
    load(item.thumb);
    return;
  }
  ui.root.classList.remove("is-loading");
  setStatus("This picture could not be loaded.");
}

function step(delta) { if (V.mode === "view" && V.items.length > 1) show(V.index + delta); }

/* ---------------------------------------------------------------- zoom & pan */
function stageBox() { return ui.stage.getBoundingClientRect(); }

function fitScale() {
  const r = stageBox();
  return Math.min(1, (r.width - 24) / view.w, (r.height - 24) / view.h) || 1;
}

function applyView() {
  const r = stageBox();
  const maxX = Math.max(0, (view.w * view.scale - r.width) / 2 + 60);
  const maxY = Math.max(0, (view.h * view.scale - r.height) / 2 + 60);
  view.x = clamp(view.x, -maxX, maxX);
  view.y = clamp(view.y, -maxY, maxY);
  ui.img.style.transform = `translate(-50%, -50%) translate(${view.x}px, ${view.y}px) scale(${view.scale})`;
  ui.zoomLabel.textContent = `${Math.round(view.scale * 100)}%`;
  ui.stage.classList.toggle("can-pan", view.scale > view.fit + 0.001);
}

function fit() { view.fit = fitScale(); view.scale = view.fit; view.x = 0; view.y = 0; applyView(); }

function zoomAt(scale, cx, cy) {
  const r = stageBox();
  const next = clamp(scale, Math.min(view.fit, 1) * 0.5, 16);
  const px = (cx ?? r.left + r.width / 2) - (r.left + r.width / 2);
  const py = (cy ?? r.top + r.height / 2) - (r.top + r.height / 2);
  view.x = px - (px - view.x) * (next / view.scale);
  view.y = py - (py - view.y) * (next / view.scale);
  view.scale = next;
  applyView();
}

function zoomBy(f, cx, cy) { if (measure()) zoomAt(view.scale * f, cx, cy); }
function zoomTo(s) { if (measure()) zoomAt(s); }

function wireStage(stage) {
  stage.addEventListener("wheel", (e) => {
    if (V.mode !== "view") return;
    e.preventDefault();
    zoomBy(Math.exp(-e.deltaY * (e.deltaMode === 1 ? 0.05 : 0.0015)), e.clientX, e.clientY);
  }, { passive: false });
  stage.addEventListener("dblclick", (e) => { if (measure()) (view.scale > view.fit + 0.01 ? fit() : zoomAt(Math.max(1, view.fit * 2), e.clientX, e.clientY)); });
  stage.addEventListener("pointerdown", (e) => {
    if (V.mode !== "view" || e.button > 0) return;
    measure(); // a pinch starts from this picture's own scale
    stage.setPointerCapture?.(e.pointerId);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const pts = [...pointers.values()];
    gesture = pts.length >= 2
      ? { kind: "pinch", dist: Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1, scale: view.scale }
      : { kind: "pan", sx: e.clientX, sy: e.clientY, x: view.x, y: view.y, moved: false };
  });
  stage.addEventListener("pointermove", (e) => {
    if (!pointers.has(e.pointerId) || !gesture) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const pts = [...pointers.values()];
    if (gesture.kind === "pinch" && pts.length >= 2) {
      const d = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      if (measure()) zoomAt(gesture.scale * (d / gesture.dist), (pts[0].x + pts[1].x) / 2, (pts[0].y + pts[1].y) / 2);
    } else if (gesture.kind === "pan") {
      const dx = e.clientX - gesture.sx, dy = e.clientY - gesture.sy;
      if (Math.abs(dx) + Math.abs(dy) > 4) gesture.moved = true;
      if (view.scale > view.fit + 0.001) { view.x = gesture.x + dx; view.y = gesture.y + dy; applyView(); }
    }
  });
  const end = (e) => {
    if (!pointers.has(e.pointerId)) return;
    pointers.delete(e.pointerId);
    if (gesture?.kind === "pan" && pointers.size === 0 && view.scale <= view.fit + 0.001 && e.type === "pointerup") {
      const dx = e.clientX - gesture.sx; // a swipe at fit size: previous / next
      if (Math.abs(dx) > 70 && Math.abs(dx) > Math.abs(e.clientY - gesture.sy) * 1.5) step(dx < 0 ? 1 : -1);
    }
    V.justPanned = !!gesture?.moved;
    gesture = pointers.size ? { kind: "pan", sx: [...pointers.values()][0].x, sy: [...pointers.values()][0].y, x: view.x, y: view.y } : null;
  };
  stage.addEventListener("pointerup", end);
  stage.addEventListener("pointercancel", end);
  stage.addEventListener("click", (e) => {
    if (V.justPanned) { V.justPanned = false; return; }
    if (e.target === stage && V.mode === "view" && !pointers.size) close(); // a click beside the picture closes
  });
  window.addEventListener("resize", () => { if (V.open && V.mode === "view" && view.w) { const was = view.scale <= view.fit + 0.001; view.fit = fitScale(); if (was) fit(); else applyView(); } if (V.open && V.mode === "edit") render(); });
}

function downloadCurrent() {
  const item = current();
  if (!item) return;
  if (item.file?.download) { window.location.assign(item.file.download); return; }
  if (/^data:/i.test(item.src)) { saveBlob(dataUrlBlob(item.src), item.name.includes(".") ? item.name : "picture.png"); return; }
  const a = el("a", { href: item.src, download: sameOrigin(item.src) ? nameFromUrl(item.src) : null, target: sameOrigin(item.src) ? null : "_blank", rel: "noopener", class: "hidden" });
  document.body.append(a);
  a.click();
  a.remove();
}

function openOriginal() {
  const item = current();
  if (!item) return;
  const url = item.file?.original || item.src;
  if (/^data:/i.test(url)) { const u = URL.createObjectURL(dataUrlBlob(url)); window.open(u, "_blank", "noopener"); setTimeout(() => URL.revokeObjectURL(u), 60000); return; }
  window.open(url, "_blank", "noopener");
}

/* ------------------------------------------------------------------------------------------------ edit mode */
const E = { base: null, ann: null, original: null, adjust: { ...ZERO }, filter: "none", history: [], future: [], dirty: false,
  tool: "", crop: null, ratio: 0, drag: null, sliding: false, comparing: false, viewScale: 1, busy: false, raf: 0 };

function buildEditor() {
  const canvas = el("canvas", { class: "pv-canvas", "aria-label": "Picture being edited", role: "img" });
  const stageWrap = el("div", { class: "pv-edit-stage" }, canvas);
  const tabs = el("div", { class: "pv-tabs", role: "tablist", "aria-label": "Editing tools" });
  const sections = {};
  const panel = el("aside", { class: "pv-panel", "aria-label": "Picture editor" });
  const history = el("div", { class: "pv-row" },
    button(I.undo, "Undo", () => undo(), { cls: "pv-undo", title: "Undo (Ctrl+Z)" }),
    button(I.redo, "Redo", () => redo(), { cls: "pv-redo", title: "Redo (Ctrl+Y)" }),
    button(I.reset, "Reset all edits", () => resetAll(), { title: "Back to the original picture (can be undone)" }),
    compareButton());
  const addSection = (key, label, ...children) => {
    const tab = el("button", { type: "button", class: "pv-tab", role: "tab", "aria-selected": "false", title: `${label} tools`, dataset: { tab: key }, text: label });
    tab.addEventListener("click", () => selectTab(key));
    tabs.append(tab);
    sections[key] = el("div", { class: "pv-section", role: "tabpanel", "aria-label": label, hidden: "" }, ...children);
  };
  // crop & rotate
  const ratioRow = el("div", { class: "pv-chips" }, RATIOS.map(([key, label, value]) => {
    const b = el("button", { type: "button", class: "pv-chip", "aria-pressed": key === "free" ? "true" : "false", title: key === "free" ? "Crop freely" : key === "original" ? "Keep the picture's own proportions" : `Crop to ${label}`, dataset: { ratio: key }, text: label });
    b.addEventListener("click", () => setRatio(key, value));
    return b;
  }));
  const applyCrop = el("button", { type: "button", class: "btn btn-primary btn-sm", title: "Cut the picture to the frame", text: "Apply crop" });
  applyCrop.addEventListener("click", () => commitCrop());
  addSection("crop", "Crop",
    el("p", { class: "pv-hint", text: "Drag the frame or its corners, then apply." }), ratioRow,
    el("div", { class: "pv-row" }, applyCrop),
    el("div", { class: "pv-label", text: "Rotate & flip" }),
    el("div", { class: "pv-row" },
      button(I.rotL, "Rotate left", () => geometry((c) => rotated(c, -1)), { title: "Rotate 90° to the left" }),
      button(I.rotR, "Rotate right", () => geometry((c) => rotated(c, 1)), { title: "Rotate 90° to the right" }),
      button(I.flipH, "Flip horizontally", () => geometry((c) => flipped(c, true)), { title: "Mirror left to right" }),
      button(I.flipV, "Flip vertically", () => geometry((c) => flipped(c, false)), { title: "Mirror top to bottom" })));
  // adjust
  const sliders = {};
  addSection("adjust", "Adjust", ...ADJUST.map(([key, label]) => {
    const value = el("output", { class: "pv-val", text: "0" });
    const input = el("input", { type: "range", min: "-100", max: "100", step: "1", value: "0", class: "pv-range", "aria-label": label, title: `${label}: drag, or use the arrow keys` });
    input.addEventListener("input", () => {
      if (!E.sliding) { pushHistory(); E.sliding = true; }
      E.adjust[key] = Number(input.value);
      value.textContent = input.value;
      E.dirty = true;
      scheduleRender();
    });
    input.addEventListener("change", () => { E.sliding = false; syncEditUi(); });
    input.addEventListener("dblclick", () => { pushHistory(); E.adjust[key] = 0; E.dirty = true; syncEditUi(); render(); });
    sliders[key] = { input, value };
    return el("label", { class: "pv-slider" }, el("span", { class: "pv-slider-head" }, el("span", { text: label }), value), input);
  }), el("p", { class: "pv-hint", text: "Double-click a slider to set it back to 0." }));
  // filters
  const filterRow = el("div", { class: "pv-chips" }, FILTERS.map(([key, label]) => {
    const b = el("button", { type: "button", class: "pv-chip", "aria-pressed": key === "none" ? "true" : "false", title: key === "none" ? "No filter" : `${label} filter`, dataset: { filter: key }, text: label });
    b.addEventListener("click", () => { if (E.filter !== key) commit(() => { E.filter = key; }); });
    return b;
  }));
  addSection("filters", "Filters", filterRow);
  // draw & text
  const color = el("input", { type: "color", value: "#ff3b6b", class: "pv-color", "aria-label": "Pen and text colour", title: "Pen and text colour" });
  const size = el("input", { type: "range", min: "2", max: "64", value: "6", class: "pv-range", "aria-label": "Pen and text size", title: "Pen width and text size" });
  const text = el("input", { type: "text", class: "input input-sm", maxlength: "200", placeholder: "Text to place", "aria-label": "Text to place on the picture", title: "Type the text, choose Text, then click the picture where it goes" });
  const penBtn = el("button", { type: "button", class: "pv-chip", "aria-pressed": "false", title: "Draw freehand on the picture", dataset: { tool: "pen" }, text: "Pen" });
  const textBtn = el("button", { type: "button", class: "pv-chip", "aria-pressed": "false", title: "Click the picture to place the text", dataset: { tool: "text" }, text: "Text" });
  penBtn.addEventListener("click", () => setTool(E.tool === "pen" ? "" : "pen"));
  textBtn.addEventListener("click", () => setTool(E.tool === "text" ? "" : "text"));
  addSection("draw", "Draw",
    el("div", { class: "pv-chips" }, penBtn, textBtn),
    el("div", { class: "pv-row" }, color, el("label", { class: "pv-slider grow" }, el("span", { class: "pv-slider-head" }, el("span", { text: "Size" })), size)),
    text, el("p", { class: "pv-hint", text: "Pen: drag on the picture. Text: type it, then click where it goes." }));
  // resize
  const rw = el("input", { type: "number", min: "1", max: "12000", class: "input input-sm", "aria-label": "Width in pixels", title: "New width in pixels" });
  const rh = el("input", { type: "number", min: "1", max: "12000", class: "input input-sm", "aria-label": "Height in pixels", title: "New height in pixels" });
  const lock = el("input", { type: "checkbox", checked: "", "aria-label": "Keep proportions", title: "Keep the picture's proportions" });
  rw.addEventListener("input", () => { if (lock.checked && E.base) rh.value = Math.max(1, Math.round((Number(rw.value) || 0) * E.base.height / E.base.width)); });
  rh.addEventListener("input", () => { if (lock.checked && E.base) rw.value = Math.max(1, Math.round((Number(rh.value) || 0) * E.base.width / E.base.height)); });
  const applyResize = el("button", { type: "button", class: "btn btn-primary btn-sm", title: "Scale the picture to this size", text: "Apply size" });
  applyResize.addEventListener("click", () => {
    const w = Math.round(Number(rw.value)), h = Math.round(Number(rh.value));
    if (!(w >= 1 && h >= 1 && w <= 12000 && h <= 12000)) { setStatus("Choose a width and height between 1 and 12000 px."); return; }
    if (w * h > MAX_EDIT_PIXELS) { setStatus("That is more than 50 megapixels - choose a smaller size."); return; }
    if (w === E.base.width && h === E.base.height) return;
    geometry((c) => resized(c, w, h));
  });
  addSection("resize", "Resize",
    el("div", { class: "pv-row" }, el("label", { class: "pv-field" }, el("span", { text: "Width" }), rw), el("span", { class: "pv-x", text: "×" }), el("label", { class: "pv-field" }, el("span", { text: "Height" }), rh)),
    el("label", { class: "pv-check" }, lock, el("span", { text: "Keep proportions" })), el("div", { class: "pv-row" }, applyResize));
  // save
  const saveVersion = el("button", { type: "button", class: "btn btn-primary btn-sm pv-save-version", title: "Save the edit as the newest version of this file (older versions stay in its history)", text: "Save as new version" });
  const saveCopy = el("button", { type: "button", class: "btn btn-sm", title: "Save the edit as a new file in Files → images/Edited images", text: "Save as a copy" });
  const saveDownload = el("button", { type: "button", class: "btn btn-sm", title: "Download the edited picture to this device", text: "Download" });
  const cancel = el("button", { type: "button", class: "btn btn-ghost btn-sm", title: "Leave the editor (Esc)", text: "Done" });
  saveVersion.addEventListener("click", () => save("version"));
  saveCopy.addEventListener("click", () => save("copy"));
  saveDownload.addEventListener("click", () => save("download"));
  cancel.addEventListener("click", () => leaveEdit());
  panel.append(history, tabs, ...Object.values(sections),
    el("div", { class: "pv-save" }, saveVersion, saveCopy, saveDownload, cancel),
    el("p", { class: "pv-hint", text: "Saved pictures are re-encoded: camera and location details (EXIF) are removed." }));
  wireCanvas(canvas);
  return { canvas, stageWrap, panel, tabs, sections, sliders, filterRow, ratioRow, color, size, text, penBtn, textBtn, rw, rh, saveVersion, saveCopy, saveDownload };
}

function compareButton() {
  const b = el("button", { type: "button", class: "pv-btn", title: "Hold to see the original (click to switch)", "aria-label": "Compare with the original", "aria-pressed": "false" }, svgIcon(I.compare, "size-[18px]"));
  let byPointer = 0;
  const set = (on) => { E.comparing = on; b.setAttribute("aria-pressed", on ? "true" : "false"); ui?.root.classList.toggle("is-comparing", on); render(); };
  b.addEventListener("pointerdown", (e) => { byPointer = Date.now(); b.setPointerCapture?.(e.pointerId); set(true); });
  b.addEventListener("pointerup", () => set(false));
  b.addEventListener("pointercancel", () => set(false));
  b.addEventListener("click", () => { if (Date.now() - byPointer > 600) set(!E.comparing); });
  return b;
}

function selectTab(key) {
  for (const t of ui.tabs.querySelectorAll(".pv-tab")) t.setAttribute("aria-selected", t.dataset.tab === key ? "true" : "false");
  for (const [k, s] of Object.entries(ui.sections)) s.hidden = k !== key;
  setTool(key === "crop" ? "crop" : key === "draw" ? (E.tool === "text" ? "text" : "pen") : "");
  if (key === "resize" && E.base) { ui.rw.value = E.base.width; ui.rh.value = E.base.height; }
}

function setTool(tool) {
  E.tool = tool;
  if (tool === "crop" && E.base) setRatio(ui.ratioRow.querySelector('[aria-pressed="true"]')?.dataset.ratio || "free", undefined, true);
  else E.crop = null;
  ui.penBtn.setAttribute("aria-pressed", tool === "pen" ? "true" : "false");
  ui.textBtn.setAttribute("aria-pressed", tool === "text" ? "true" : "false");
  ui.canvas.dataset.tool = tool;
  render();
}

function setRatio(key, value, keepFrame = false) {
  for (const b of ui.ratioRow.querySelectorAll(".pv-chip")) b.setAttribute("aria-pressed", b.dataset.ratio === key ? "true" : "false");
  const preset = RATIOS.find((r) => r[0] === key);
  let ratio = value ?? (preset ? preset[2] : 0);
  if (ratio === -1) ratio = E.base.width / E.base.height;
  E.ratio = ratio;
  if (keepFrame && E.crop && !ratio) { render(); return; }
  const W = E.base.width, H = E.base.height;
  let w = W, h = H;
  if (ratio) { if (W / H > ratio) w = H * ratio; else h = W / ratio; }
  if (!ratio || key !== "free") { w *= ratio ? 0.9 : 1; h *= ratio ? 0.9 : 1; }
  E.crop = { x: (W - w) / 2, y: (H - h) / 2, w, h };
  render();
}

function enterEdit() {
  const item = current();
  if (!item || V.mode === "edit") return;
  if (item.editable === false) { setStatus(NO_EDIT); return; }
  const img = ui.img;
  if (!img.complete || !img.naturalWidth) { setStatus("Wait for the picture to load first."); return; }
  if (img.naturalWidth * img.naturalHeight > MAX_EDIT_PIXELS) { setStatus("This picture is too large to edit here (over 50 megapixels)."); return; }
  const base = canvasOf(img.naturalWidth, img.naturalHeight);
  try {
    const ctx = base.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(img, 0, 0);
    ctx.getImageData(0, 0, 1, 1);
  } catch {
    item.editable = false;
    syncEditButton(item);
    setStatus(NO_EDIT);
    return;
  }
  Object.assign(E, { base, original: base, ann: canvasOf(base.width, base.height), adjust: { ...ZERO }, filter: "none", history: [], future: [], dirty: false, tool: "", crop: null, comparing: false });
  V.mode = "edit";
  ui.root.dataset.mode = "edit";
  setStatus("");
  selectTab("adjust");
  syncEditUi();
  render();
  setTimeout(() => ui.tabs.querySelector('[aria-selected="true"]')?.focus(), 30);
}

async function leaveEdit(force = false) {
  if (V.mode !== "edit") return;
  if (!force && E.dirty && !(await confirmDialog("Discard your edits?", "The changes to this picture are not saved.", { danger: true, okLabel: "Discard" }))) return;
  V.mode = "view";
  ui.root.dataset.mode = "view";
  Object.assign(E, { base: null, original: null, ann: null, history: [], future: [], dirty: false, tool: "", crop: null, comparing: false });
  ui.root.classList.remove("is-comparing");
  if (view.w) requestAnimationFrame(() => fit());
  if (!force) setTimeout(() => ui.editBtn.focus(), 30);
}

function snapshot() { return { base: E.base, ann: E.ann, adjust: { ...E.adjust }, filter: E.filter }; }
function pushHistory() { E.history.push(snapshot()); if (E.history.length > HISTORY) E.history.shift(); E.future = []; }
function restore(s) { Object.assign(E, { base: s.base, ann: s.ann, adjust: { ...s.adjust }, filter: s.filter, dirty: true }); if (E.tool === "crop") setRatio("free", 0); syncEditUi(); render(); }
function commit(fn) { pushHistory(); fn(); E.dirty = true; syncEditUi(); render(); }
function undo() { if (!E.history.length) return; E.future.push(snapshot()); restore(E.history.pop()); }
function redo() { if (!E.future.length) return; E.history.push(snapshot()); restore(E.future.pop()); }
function geometry(fn) { commit(() => { E.base = fn(E.base); E.ann = fn(E.ann); if (E.tool === "crop") E.crop = null; }); if (E.tool === "crop") setRatio("free", 0); if (!ui.sections.resize.hidden) { ui.rw.value = E.base.width; ui.rh.value = E.base.height; } }
function resetAll() { commit(() => { E.base = E.original; E.ann = canvasOf(E.original.width, E.original.height); E.adjust = { ...ZERO }; E.filter = "none"; }); }

function commitCrop() {
  const r = E.crop;
  if (!r) return;
  const box = { x: Math.round(r.x), y: Math.round(r.y), w: Math.max(1, Math.round(r.w)), h: Math.max(1, Math.round(r.h)) };
  if (box.x <= 0 && box.y <= 0 && box.w >= E.base.width && box.h >= E.base.height) return;
  geometry((c) => cropped(c, box));
}

function syncEditUi() {
  if (!ui) return;
  for (const [key, s] of Object.entries(ui.sliders)) { s.input.value = String(E.adjust[key]); s.value.textContent = String(E.adjust[key]); }
  for (const b of ui.filterRow.querySelectorAll(".pv-chip")) b.setAttribute("aria-pressed", b.dataset.filter === E.filter ? "true" : "false");
  ui.root.querySelector(".pv-undo").disabled = !E.history.length;
  ui.root.querySelector(".pv-redo").disabled = !E.future.length;
  syncSave();
}

function syncSave() {
  if (!ui) return;
  const item = current();
  const file = item?.file;
  const can = !!(file && file.versionable);
  ui.saveVersion.hidden = !can;
  ui.saveVersion.title = can ? `Save the edit as the newest version of “${file.name}” (older versions stay in its history)` : "";
}

function scheduleRender() {
  if (E.raf) return;
  E.raf = requestAnimationFrame(() => { E.raf = 0; render(); });
}

function neutral() { return E.filter === "none" && Object.keys(ZERO).every((k) => !E.adjust[k]); }

function render() {
  if (!ui || V.mode !== "edit" || !E.base) return;
  const shown = E.comparing ? E.original : E.base;
  const box = ui.stageWrap.getBoundingClientRect();
  if (box.width < 40 || box.height < 40) return;
  const s = Math.min((box.width - 32) / shown.width, (box.height - 32) / shown.height, 4) || 1;
  const w = Math.max(1, Math.round(shown.width * s)), h = Math.max(1, Math.round(shown.height * s));
  const dpr = Math.min(window.devicePixelRatio || 1, 1.5); // the preview: sharp enough, fast enough for sliders
  const c = ui.canvas;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  c.style.width = `${w}px`;
  c.style.height = `${h}px`;
  E.viewScale = s;
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.imageSmoothingQuality = "high";
  ctx.clearRect(0, 0, c.width, c.height);
  ctx.drawImage(shown, 0, 0, c.width, c.height);
  if (E.comparing) return;
  if (!neutral()) {
    const d = ctx.getImageData(0, 0, c.width, c.height);
    applyPixels(d.data, E.adjust, E.filter);
    ctx.putImageData(d, 0, 0);
  }
  ctx.drawImage(E.ann, 0, 0, c.width, c.height);
  if (E.tool === "crop" && E.crop) drawCrop(ctx, c.width / E.base.width);
}

function drawCrop(ctx, k) {
  const r = E.crop;
  const x = r.x * k, y = r.y * k, w = r.w * k, h = r.h * k;
  ctx.save();
  ctx.fillStyle = "rgba(0,0,0,.5)";
  ctx.beginPath();
  ctx.rect(0, 0, ctx.canvas.width, ctx.canvas.height);
  ctx.rect(x, y, w, h);
  ctx.fill("evenodd");
  ctx.strokeStyle = "#fff";
  ctx.lineWidth = 2;
  ctx.strokeRect(x, y, w, h);
  ctx.strokeStyle = "rgba(255,255,255,.45)";
  ctx.lineWidth = 1;
  for (let i = 1; i < 3; i++) {
    ctx.beginPath(); ctx.moveTo(x + (w * i) / 3, y); ctx.lineTo(x + (w * i) / 3, y + h); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(x, y + (h * i) / 3); ctx.lineTo(x + w, y + (h * i) / 3); ctx.stroke();
  }
  ctx.fillStyle = "#fff";
  const hs = 10 * Math.min(window.devicePixelRatio || 1, 2);
  for (const [cx, cy] of [[x, y], [x + w, y], [x, y + h], [x + w, y + h]]) ctx.fillRect(cx - hs / 2, cy - hs / 2, hs, hs);
  ctx.restore();
}

function toImage(e) {
  const r = ui.canvas.getBoundingClientRect();
  return { x: ((e.clientX - r.left) / r.width) * E.base.width, y: ((e.clientY - r.top) / r.height) * E.base.height, k: E.base.width / r.width };
}

function wireCanvas(canvas) {
  canvas.addEventListener("pointerdown", (e) => {
    if (V.mode !== "edit" || !E.base || E.comparing || e.button > 0) return;
    const p = toImage(e);
    if (E.tool === "crop" && E.crop) {
      canvas.setPointerCapture?.(e.pointerId);
      const r = E.crop, near = 16 * p.k;
      const corner = [["nw", r.x, r.y], ["ne", r.x + r.w, r.y], ["sw", r.x, r.y + r.h], ["se", r.x + r.w, r.y + r.h]].find(([, cx, cy]) => Math.abs(p.x - cx) < near && Math.abs(p.y - cy) < near);
      if (corner) E.drag = { kind: corner[0], start: { ...r } };
      else if (p.x > r.x && p.x < r.x + r.w && p.y > r.y && p.y < r.y + r.h) E.drag = { kind: "move", start: { ...r }, px: p.x, py: p.y };
      else { E.crop = { x: p.x, y: p.y, w: 1, h: 1 }; E.drag = { kind: "se", start: { ...E.crop } }; }
      return;
    }
    if (E.tool === "pen") {
      canvas.setPointerCapture?.(e.pointerId);
      pushHistory();
      E.ann = clone(E.ann);
      const ctx = E.ann.getContext("2d");
      ctx.strokeStyle = ui.color.value;
      ctx.lineWidth = Number(ui.size.value) * p.k;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      E.drag = { kind: "pen", ctx, last: p };
      ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(p.x + 0.01, p.y + 0.01); ctx.stroke();
      E.dirty = true;
      scheduleRender();
      return;
    }
    if (E.tool === "text") {
      const words = ui.text.value.trim();
      if (!words) { setStatus("Type the text first, then click the picture."); ui.text.focus(); return; }
      commit(() => {
        E.ann = clone(E.ann);
        const ctx = E.ann.getContext("2d");
        const px = Math.max(8, Number(ui.size.value) * 3 * p.k);
        ctx.font = `600 ${px}px system-ui, -apple-system, "Segoe UI", sans-serif`;
        ctx.textBaseline = "middle";
        ctx.lineJoin = "round";
        ctx.lineWidth = Math.max(2, px / 8);
        ctx.strokeStyle = "rgba(0,0,0,.55)";
        ctx.strokeText(words, p.x, p.y);
        ctx.fillStyle = ui.color.value;
        ctx.fillText(words, p.x, p.y);
      });
    }
  });
  canvas.addEventListener("pointermove", (e) => {
    const d = E.drag;
    if (!d || V.mode !== "edit") return;
    const p = toImage(e);
    if (d.kind === "pen") {
      d.ctx.beginPath(); d.ctx.moveTo(d.last.x, d.last.y); d.ctx.lineTo(p.x, p.y); d.ctx.stroke();
      d.last = p;
      scheduleRender();
      return;
    }
    const W = E.base.width, H = E.base.height, s = d.start;
    if (d.kind === "move") {
      E.crop = { ...s, x: clamp(s.x + p.x - d.px, 0, W - s.w), y: clamp(s.y + p.y - d.py, 0, H - s.h) };
    } else {
      const ax = d.kind.includes("w") ? s.x + s.w : s.x, ay = d.kind.includes("n") ? s.y + s.h : s.y; // the fixed corner
      let w = Math.abs(clamp(p.x, 0, W) - ax), h = Math.abs(clamp(p.y, 0, H) - ay);
      if (E.ratio) { if (w / Math.max(h, 1) > E.ratio) w = h * E.ratio; else h = w / E.ratio; }
      const left = clamp(p.x, 0, W) < ax, up = clamp(p.y, 0, H) < ay;
      w = Math.min(w, left ? ax : W - ax);
      h = Math.min(h, up ? ay : H - ay);
      if (E.ratio) { if (w / Math.max(h, 1) > E.ratio) w = h * E.ratio; else h = w / E.ratio; }
      E.crop = { x: left ? ax - w : ax, y: up ? ay - h : ay, w: Math.max(1, w), h: Math.max(1, h) };
    }
    scheduleRender();
  });
  const end = () => { if (E.drag?.kind === "pen") syncEditUi(); E.drag = null; };
  canvas.addEventListener("pointerup", end);
  canvas.addEventListener("pointercancel", end);
}

function exportCanvas() {
  const c = canvasOf(E.base.width, E.base.height);
  const x = c.getContext("2d", { willReadFrequently: true });
  x.drawImage(E.base, 0, 0);
  if (!neutral()) {
    const d = x.getImageData(0, 0, c.width, c.height);
    applyPixels(d.data, E.adjust, E.filter);
    x.putImageData(d, 0, 0);
  }
  x.drawImage(E.ann, 0, 0);
  return c;
}

function outType(item, mode) {
  if (mode === "version" && item.file?.format) return MIME[item.file.format] || "image/png";
  const ext = ((item.file?.name || nameFromUrl(item.src)).split(".").pop() || "").toLowerCase();
  return EXT_MIME[ext] || "image/png";
}

function editedName(item, type) {
  const base = (item.file?.name || item.name || "picture").replace(/\.[a-z0-9]{2,5}$/i, "").slice(0, 100) || "picture";
  return `${base} (edited).${MIME_EXT[type] || "png"}`;
}

async function save(mode) {
  if (E.busy || V.mode !== "edit" || !E.base) return;
  const item = current();
  E.busy = true;
  ui.root.classList.add("is-saving");
  setStatus(mode === "download" ? "Preparing the download…" : "Saving…");
  try {
    const type = outType(item, mode);
    const blob = await new Promise((resolve, reject) => exportCanvas().toBlob((b) => (b ? resolve(b) : reject(new Error("The browser could not export the picture."))), type, 0.92));
    const name = editedName(item, blob.type || type);
    if (mode === "download") { saveBlob(blob, name); setStatus("Downloaded."); return; }
    const form = new FormData();
    form.append("mode", mode);
    if (item.file?.file_id) form.append("file_id", String(item.file.file_id));
    if (mode === "version" && item.file?.sha256) form.append("base_sha256", item.file.sha256);
    form.append("name", name);
    form.append("image", blob, name);
    const saved = await api.post("/api/photo-editor/save", form);
    E.dirty = false;
    if (mode === "version") {
      item.file = { ...item.file, sha256: saved.sha256, size: saved.size, versions: saved.version_count };
      V.meta.set(pathOf(item.src), item.file);
      toast(`Saved as version ${saved.version_count} of “${saved.name}”.`, { level: "success" });
      await leaveEdit(true);
      item.src = `${item.file.original}?v=${(saved.sha256 || "").slice(0, 12)}`;
      load(item.src);
    } else {
      toast(`Saved “${saved.name}” in Files → ${saved.folder}.`, { level: "success", title: "Copy saved", action: { label: "Open in Files", run: () => { location.href = `/files?folder=${encodeURIComponent(saved.folder)}&open=${saved.id}`; } } });
      setStatus(`Saved a copy: ${saved.name}`);
    }
  } catch (e) {
    setStatus(e.message || "Not saved.");
    toast(e.message || "The picture was not saved.", { level: "error", title: "Not saved" });
  } finally {
    E.busy = false;
    ui.root.classList.remove("is-saving");
  }
}

/* ------------------------------------------------------------------------------------------------ keys & focus */
function focusables() {
  return [...ui.root.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
    .filter((n) => !n.disabled && !n.closest("[hidden]") && n.getClientRects().length);
}

function onKey(e) {
  if (!V.open || ui.root.hidden) return;
  if ([...document.querySelectorAll("#dialog-root .dialog-backdrop")].some((b) => !V.below.includes(b))) return; // a dialog above the viewer has the keys
  const t = e.target;
  const typing = t instanceof HTMLElement && ui.root.contains(t) && (t.matches("input, textarea, select") || t.isContentEditable);
  const key = e.key;
  e.stopPropagation(); // the page's own shortcuts (palette, chat) stay quiet while the viewer is open
  if (key === "Tab") {
    const f = focusables();
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && (document.activeElement === first || !ui.root.contains(document.activeElement))) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && (document.activeElement === last || !ui.root.contains(document.activeElement))) { e.preventDefault(); first.focus(); }
    return;
  }
  if (key === "Escape") {
    e.preventDefault();
    if (V.mode === "edit") { if (E.tool === "crop" || E.tool === "text" || E.tool === "pen") { setTool(""); return; } leaveEdit(); } else close();
    return;
  }
  if (V.mode === "edit") {
    if ((e.ctrlKey || e.metaKey) && !typing) {
      const k = key.toLowerCase();
      if (k === "z" && !e.shiftKey) { e.preventDefault(); undo(); }
      else if (k === "y" || (k === "z" && e.shiftKey)) { e.preventDefault(); redo(); }
    }
    if (key === "Enter" && E.tool === "crop" && !typing && t === ui.canvas) { e.preventDefault(); commitCrop(); }
    return;
  }
  if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (key === "ArrowLeft") { e.preventDefault(); step(-1); }
  else if (key === "ArrowRight") { e.preventDefault(); step(1); }
  else if (key === "+" || key === "=") { e.preventDefault(); zoomBy(1.25); }
  else if (key === "-" || key === "_") { e.preventDefault(); zoomBy(1 / 1.25); }
  else if (key === "0") { e.preventDefault(); if (measure()) fit(); }
  else if (key === "1") { e.preventDefault(); zoomTo(1); }
  else if (key === "e" || key === "E") { e.preventDefault(); enterEdit(); }
}

/* ------------------------------------------------------------------------------------------------ wiring */
function onClick(e) {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const t = e.target;
  if (!(t instanceof Element)) return;
  let img = t.closest("img");
  if (!img) {
    const a = t.closest("a[href]");
    const inner = a?.querySelector("img");
    if (inner && pictureLink(a, inner)) img = inner; // the click landed on a picture link's padding
  }
  if (!img || !isContentImage(img)) return;
  e.preventDefault();
  e.stopPropagation();
  const { items, index } = collect(img);
  const trigger = img.closest("a[href], button, [tabindex]") || (document.activeElement !== document.body ? document.activeElement : null);
  open(items, index, trigger);
}

/** Open the viewer from code: openPhotoViewer([{src, name}], 0). */
export function openPhotoViewer(list, index = 0) {
  const items = (list || []).filter((i) => i && i.src).map((i) => ({ src: i.src, thumb: i.thumb || i.src, name: i.name || nameFromUrl(i.src), node: null, file: undefined }));
  open(items, index, document.activeElement);
}

if (typeof document !== "undefined" && !window.__elvinPhotoViewer) {
  window.__elvinPhotoViewer = true;
  document.addEventListener("click", onClick, true);
  window.addEventListener("keydown", onKey, true);
}
