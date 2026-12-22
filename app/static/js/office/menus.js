/*! Elvin Ace - office/menus.js: toolbar buttons with icons, context menus, popovers, colour picker and the
    keyboard-shortcut help dialog (shared by every office editor; strict CSP: styles are set through the CSSOM). */
import { dialog, el } from "../core/ui.js";
import { resolveColor } from "./common.js";

/* ------------------------------------------------------------------ icons (24x24 stroke paths) */
export const ICONS = {
  undo: "M9 14 4 9l5-5M4 9h10.5a5.5 5.5 0 0 1 0 11H11",
  redo: "m15 14 5-5-5-5M20 9H9.5a5.5 5.5 0 0 0 0 11H13",
  bold: "M7 5h6a3.5 3.5 0 0 1 0 7H7zM7 12h7a3.5 3.5 0 0 1 0 7H7z",
  italic: "M19 4h-9M14 20H5M15 4 9 20",
  underline: "M6 4v6a6 6 0 0 0 12 0V4M4 20h16",
  strike: "M16 5H9.5a3.5 3.5 0 0 0-1.6 6.6M14 12a3.5 3.5 0 0 1 0 7H6M4 12h16",
  textColor: "M6 16 12 4l6 12M8.2 12h7.6",
  highlight: "m9 11-6 6v3h9l3-3M21.5 11.5 17 16a2 2 0 0 1-2.8 0L9 10.8a2 2 0 0 1 0-2.8L13.5 3.5",
  fill: "m19 11-8-8-8.6 8.6a2 2 0 0 0 0 2.8l5.2 5.2a2 2 0 0 0 2.8 0zM5 2l5 5M2 13h15M22 20a2 2 0 1 1-4 0c0-1.6 2-4 2-4s2 2.4 2 4z",
  alignLeft: "M4 6h16M4 10h10M4 14h16M4 18h10",
  alignCenter: "M4 6h16M7 10h10M4 14h16M7 18h10",
  alignRight: "M4 6h16M10 10h10M4 14h16M10 18h10",
  alignJustify: "M4 6h16M4 10h16M4 14h16M4 18h16",
  listBullet: "M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01",
  listNumber: "M10 6h10M10 12h10M10 18h10M4 5h1v4M4 9h2M6 19H4c0-1.2 2-2 2-3 0-.8-1-1.2-2-.6",
  indent: "m3 8 4 4-4 4M21 12H11M21 6H11M21 18H11",
  outdent: "m7 8-4 4 4 4M21 12H11M21 6H11M21 18H11",
  quote: "M7 7h4v4c0 3-2 5-4 6M15 7h4v4c0 3-2 5-4 6",
  link: "M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7",
  table: "M3 5h18v14H3zM3 10h18M3 15h18M9 5v14M15 5v14",
  image: "M3 5h18v14H3zM10 10a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0zM21 15l-5-5L5 19",
  shapes: "M8.3 10a.7.7 0 0 1-.6-1l3.7-6a.7.7 0 0 1 1.2 0l3.7 6a.7.7 0 0 1-.6 1zM3 14h7v7H3zM21 17.5a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0z",
  text: "M4 7V4h16v3M9 20h6M12 4v16",
  chart: "M3 3v18h18M7 16v-5M11 16V8M15 16v-3M19 16V6",
  pie: "M21 12A9 9 0 1 1 12 3v9zM15 3.5A9 9 0 0 1 20.5 9H15z",
  line: "M3 17 9 11l4 4 8-8",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  paste: "M9 3h6v3H9zM8 4.5H5V21h14V4.5h-3",
  cut: "M9 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM20 4 8.1 15.9M14.5 14.5 20 20M8.1 8.1 12 12",
  duplicate: "M8 8h12v12H8zM4 16V4h12M14 11v6M11 14h6",
  front: "M9 9h11v11H9z M4 4h11v3M4 4v11h3",
  back: "M4 4h11v11H4z M9 20h11V9h-3",
  forward: "M12 4v12M7 9l5-5 5 5M5 20h14",
  backward: "M12 20V8M7 15l5 5 5-5M5 4h14",
  alignObjLeft: "M4 3v18M8 7h12v4H8zM8 14h7v4H8z",
  alignObjCenter: "M12 3v18M6 7h12v4H6zM8.5 14h7v4h-7z",
  alignObjRight: "M20 3v18M4 7h12v4H4zM9 14h7v4H9z",
  alignObjTop: "M3 4h18M7 8h4v12H7zM14 8h4v7h-4z",
  alignObjMiddle: "M3 12h18M7 6h4v12H7zM14 8.5h4v7h-4z",
  alignObjBottom: "M3 20h18M7 4h4v12H7zM14 9h4v7h-4z",
  distributeH: "M4 3v18M20 3v18M9 8h6v8H9z",
  distributeV: "M3 4h18M3 20h18M8 9h8v6H8z",
  crop: "M6 2v14a2 2 0 0 0 2 2h14M18 22V8a2 2 0 0 0-2-2H2",
  rotate: "M21 12a9 9 0 1 1-3-6.7L21 8M21 3v5h-5",
  flipH: "M12 3v18M8 7 3 12l5 5zM16 7l5 5-5 5z",
  flipV: "M3 12h18M7 8l5-5 5 5zM7 16l5 5 5-5z",
  lock: "M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4",
  unlock: "M5 11h14v10H5zM8 11V7a4 4 0 0 1 7.7-1.5",
  play: "M7 4v16l13-8z",
  present: "M3 4h18v12H3zM12 16v4M8 20h8M10 8v4l3.5-2z",
  download: "M12 4v12M7 11l5 5 5-5M4 20h16",
  upload: "M12 20V8M7 13l5-5 5 5M4 4h16",
  sparkles: "M12 3l1.8 4.7L18 9.5l-4.2 1.8L12 16l-1.8-4.7L6 9.5l4.2-1.8zM19 15l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8z",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 7v5l3 2",
  keyboard: "M2 6h20v12H2zM6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10",
  plus: "M12 5v14M5 12h14",
  minus: "M5 12h14",
  sortAsc: "M4 6h7M4 12h5M4 18h3M17 18V6M14 9l3-3 3 3",
  sortDesc: "M4 6h3M4 12h5M4 18h7M17 6v12M14 15l3 3 3-3",
  filter: "M3 4h18l-7 8v6l-4 2v-8z",
  freeze: "M3 3h18v18H3zM3 8h18M8 3v18",
  fx: "M10 4H8a2 2 0 0 0-2 2v12M4 10h6M14 9l6 8M20 9l-6 8",
  percent: "M19 5 5 19M7.5 7.5h.01M16.5 16.5h.01M9 7.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0zM18 16.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0z",
  currency: "M12 2v20M17 6.5C16 5 14.5 4.5 12 4.5c-3 0-4.5 1.5-4.5 3.5 0 5 10 2.5 10 8 0 2-1.8 3.5-5 3.5-2.5 0-4.5-.8-5.5-2.5",
  rowAbove: "M3 14h18v6H3zM12 3v8M8 7h8",
  rowBelow: "M3 4h18v6H3zM12 13v8M8 17h8",
  colLeft: "M14 3h6v18h-6zM3 12h8M7 8v8",
  colRight: "M4 3h6v18H4zM13 12h8M17 8v8",
  rowDelete: "M3 9h18v6H3zM9 4l6 0M10 18l4 4M14 18l-4 4",
  colDelete: "M9 3h6v18H9zM3 10l4 4M7 10l-4 4",
  palette: "M12 3a9 9 0 1 0 0 18c1 0 1.5-.8 1.5-1.5 0-1.3-1-1.5-1-2.5s.7-1.5 1.5-1.5H16a5 5 0 0 0 5-5c0-4-4-7.5-9-7.5zM7.5 11h.01M10 7h.01M14.5 7h.01M17 11h.01",
  background: "M3 3h18v18H3zM3 15l5-5 4 4 3-3 6 6",
  notes: "M5 3h14v18H5zM9 8h6M9 12h6M9 16h3",
  grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
  layout: "M3 4h18v16H3zM3 9h18M10 9v11",
  theme: "M12 3v2M12 19v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M3 12h2M19 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0z",
  transition: "M4 6h7v12H4zM15 6h5M15 12h5M15 18h5",
  zoomIn: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4M11 8v6M8 11h6",
  zoomOut: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4M8 11h6",
  fit: "M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  close: "M6 6l12 12M18 6 6 18",
  check: "m5 12 5 5L20 7",
  refresh: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7",
  save: "M5 3h11l3 3v15H5zM8 3v5h7V3M8 21v-7h8v7",
  eye: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12zM15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0z",
  heading: "M6 4v16M18 4v16M6 12h12",
  divider: "M3 12h18M7 7h10M7 17h10",
  pagebreak: "M4 4v5h16V4M4 20v-5h16v5M2 12h3M9 12h2M13 12h2M19 12h3",
  drawing: "M3 21l3.8-1 11-11a2 2 0 0 0-2.8-2.8l-11 11zM14 6l4 4M3 3h6M3 3v6",
  rect: "M4 6h16v12H4z",
  roundRect: "M8 6h8a4 4 0 0 1 4 4v4a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4v-4a4 4 0 0 1 4-4z",
  ellipse: "M21 12c0 3.9-4 7-9 7s-9-3.1-9-7 4-7 9-7 9 3.1 9 7z",
  triangle: "M12 4 21 20H3z",
  diamond: "M12 3l9 9-9 9-9-9z",
  pentagon: "M12 3l9 6.5-3.4 10.5H6.4L3 9.5z",
  hexagon: "M7 4h10l5 8-5 8H7l-5-8z",
  star: "M12 3l2.8 5.8 6.2.9-4.5 4.4 1.1 6.3L12 17.5l-5.6 2.9 1.1-6.3L3 9.7l6.2-.9z",
  blockArrow: "M3 9h11V5l7 7-7 7v-4H3z",
  chevron: "M4 5h10l6 7-6 7H4l6-7z",
  arrow: "M4 12h15M14 7l5 5-5 5",
  slide: "M3 5h18v12H3zM8 21h8",
  speaker: "M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3zM19 11a7 7 0 0 1-14 0M12 18v3",
  doc: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5M9 13h6M9 17h6",
  sheet: "M3 4h18v16H3zM3 10h18M3 15h18M9 4v16M15 4v16",
  slides: "M3 4h18v12H3zM12 16v4M8 20h8",
  wand: "M15 4V2M15 16v-2M8 9h2M20 9h2M17.8 11.8 19 13M17.8 6.2 19 5M3 21l9-9M12.2 6.2 11 5",
  fullscreen: "M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5",
  info: "M12 8h.01M11 12h1v4h1M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
};

const NS = "http://www.w3.org/2000/svg";
export function icon(name, cls = "size-[18px]") {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS(NS, "path");
  p.setAttribute("d", ICONS[name] || ICONS.info);
  svg.append(p);
  return svg;
}

/* ------------------------------------------------------------------ toolbar helpers */
/** Toolbar button. mousedown is prevented so a text selection in an editor survives the click. */
export function tbtn(iconName, title, onClick, { id = null, toggle = false, cls = "", label = null, shortcut = null, ai = false } = {}) {
  const b = el("button", {
    type: "button", class: `ot-btn ${label ? "ot-btn-label" : ""} ${cls}`.trim(), title: shortcut ? `${title} (${shortcut})` : title,
    "aria-label": title,
  }, icon(iconName), label ? el("span", { class: "ot-label", text: label }) : null);
  if (id) b.dataset.id = id;
  if (ai) { b.setAttribute("data-ai-send", ""); b.dataset.title = b.title; }
  if (toggle) b.setAttribute("aria-pressed", "false");
  b.addEventListener("mousedown", (e) => e.preventDefault());
  b.addEventListener("click", (e) => onClick?.(e, b));
  return b;
}
export const tsep = () => el("span", { class: "ot-sep", "aria-hidden": "true" });
export const tgroup = (...children) => el("div", { class: "ot-group" }, ...children);
export function tselect(options, onChange, { title = "", cls = "", value = null } = {}) {
  const s = el("select", { class: `ot-select ${cls}`, title, "aria-label": title });
  for (const o of options) {
    const opt = el("option", { value: o.value, text: o.label });
    if (o.disabled) opt.disabled = true;
    s.append(opt);
  }
  if (value !== null) s.value = value;
  s.addEventListener("change", () => onChange(s.value, s));
  return s;
}
export function setPressed(button, on) { if (button) button.setAttribute("aria-pressed", on ? "true" : "false"); }

/* ------------------------------------------------------------------ context menu */
let openMenu = null;
export function closeMenu() {
  if (!openMenu) return;
  openMenu.node.remove();
  document.removeEventListener("mousedown", openMenu.outside, true);
  document.removeEventListener("keydown", openMenu.keys, true);
  window.removeEventListener("blur", closeMenu);
  openMenu = null;
}

/** items: [{ label, icon?, shortcut?, action, disabled?, danger? } | { sep: true } | null] */
export function contextMenu(x, y, items) {
  closeMenu();
  closePopover();
  const node = el("div", { class: "o-menu", role: "menu" });
  const buttons = [];
  for (const it of items) {
    if (!it) continue;
    if (it.sep) { if (node.lastElementChild && !node.lastElementChild.classList.contains("o-menu-sep")) node.append(el("div", { class: "o-menu-sep" })); continue; }
    if (it.title) { node.append(el("div", { class: "o-menu-title", text: it.title })); continue; }
    const b = el("button", { type: "button", class: `o-menu-item${it.danger ? " is-danger" : ""}`, role: "menuitem" },
      it.icon ? icon(it.icon, "size-4 shrink-0") : el("span", { class: "size-4 shrink-0" }),
      el("span", { class: "o-menu-label", text: it.label }),
      it.shortcut ? el("kbd", { class: "o-kbd", text: it.shortcut }) : null);
    if (it.disabled) b.disabled = true;
    b.addEventListener("mousedown", (e) => e.preventDefault());
    b.addEventListener("click", () => { closeMenu(); it.action?.(); });
    node.append(b);
    buttons.push(b);
  }
  document.body.append(node);
  const r = node.getBoundingClientRect();
  node.style.left = `${Math.max(6, Math.min(x, window.innerWidth - r.width - 8))}px`;
  node.style.top = `${Math.max(6, Math.min(y, window.innerHeight - r.height - 8))}px`;
  let idx = -1;
  const outside = (e) => { if (!node.contains(e.target)) closeMenu(); };
  const keys = (e) => {
    const enabled = buttons.filter((b) => !b.disabled);
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeMenu(); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      idx = (idx + (e.key === "ArrowDown" ? 1 : -1) + enabled.length) % enabled.length;
      enabled[idx]?.focus();
    }
  };
  openMenu = { node, outside, keys };
  setTimeout(() => {
    document.addEventListener("mousedown", outside, true);
    document.addEventListener("keydown", keys, true);
    window.addEventListener("blur", closeMenu);
  }, 0);
  return node;
}

/* ------------------------------------------------------------------ popovers */
let openPop = null;
export function closePopover() {
  if (!openPop) return;
  const p = openPop;
  openPop = null;
  p.node.remove();
  document.removeEventListener("mousedown", p.outside, true);
  document.removeEventListener("keydown", p.keys, true);
  p.onClose?.();
}

export function popover(anchor, content, { onClose = null, cls = "" } = {}) {
  closePopover();
  closeMenu();
  const node = el("div", { class: `o-pop ${cls}`.trim(), role: "dialog" }, content);
  document.body.append(node);
  const a = anchor.getBoundingClientRect();
  const r = node.getBoundingClientRect();
  let top = a.bottom + 6;
  if (top + r.height > window.innerHeight - 8) top = Math.max(8, a.top - r.height - 6);
  node.style.left = `${Math.max(8, Math.min(a.left, window.innerWidth - r.width - 8))}px`;
  node.style.top = `${top}px`;
  const outside = (e) => { if (!node.contains(e.target) && !anchor.contains(e.target)) closePopover(); };
  const keys = (e) => { if (e.key === "Escape") { e.stopPropagation(); closePopover(); } };
  openPop = { node, outside, keys, onClose };
  setTimeout(() => {
    document.addEventListener("mousedown", outside, true);
    document.addEventListener("keydown", keys, true);
  }, 0);
  return { node, close: closePopover };
}

/* ------------------------------------------------------------------ colour picker */
const SWATCHES = [
  "#000000", "#374151", "#6b7280", "#9ca3af", "#d1d5db", "#ffffff",
  "#ef4444", "#f97316", "#f59e0b", "#eab308", "#84cc16", "#22c55e",
  "#10b981", "#14b8a6", "#06b6d4", "#0ea5e9", "#3b82f6", "#6366f1",
  "#8b5cf6", "#a855f7", "#d946ef", "#ec4899", "#f43f5e", "#7c2d12",
  "#fee2e2", "#ffedd5", "#fef9c3", "#dcfce7", "#cffafe", "#e0e7ff",
];

/** Opens a palette under `anchor`; onPick(colour | null). Theme tokens (@accent1...) are offered when a theme is given. */
export function colorPicker(anchor, { value = null, onPick, theme = null, allowNone = true, title = "Colour" } = {}) {
  const pick = (c) => { closePopover(); onPick?.(c); };
  const grid = el("div", { class: "o-swatches" });
  for (const c of SWATCHES) {
    const b = el("button", { type: "button", class: "o-swatch", title: c, "aria-label": c });
    b.style.background = c;
    if (value && value.toLowerCase() === c) b.classList.add("is-current");
    b.addEventListener("click", () => pick(c));
    grid.append(b);
  }
  const parts = [el("div", { class: "o-pop-title", text: title }), grid];
  if (theme) {
    const row = el("div", { class: "o-swatches o-swatches-theme" });
    for (const token of ["@accent1", "@accent2", "@accent3", "@accent4", "@title", "@text"]) {
      const b = el("button", { type: "button", class: "o-swatch", title: `Theme ${token.slice(1)}`, "aria-label": `Theme ${token.slice(1)}` });
      b.style.background = resolveColor(token, theme, "#888888");
      if (value === token) b.classList.add("is-current");
      b.addEventListener("click", () => pick(token));
      row.append(b);
    }
    parts.push(el("div", { class: "o-pop-sub", text: "Theme colours (follow the theme)" }), row);
  }
  const custom = el("input", { title: "Pick any colour", type: "color", class: "o-color-input", "aria-label": "Custom colour" });
  custom.value = value && /^#[0-9a-f]{6}$/i.test(value) ? value : "#7c5cff";
  const hex = el("input", { title: "Type a colour as #rrggbb", class: "input input-xs w-24", placeholder: "#rrggbb", "aria-label": "Hex colour", maxlength: "9" });
  hex.value = value && value.startsWith("#") ? value : "";
  const apply = el("button", { title: "Use the typed colour", type: "button", class: "btn btn-xs", text: "Apply" });
  custom.addEventListener("change", () => pick(custom.value));
  apply.addEventListener("click", () => { const v = hex.value.trim(); if (/^#([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(v)) pick(v); else hex.classList.add("ring-2", "ring-bad/40"); });
  hex.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); apply.click(); } });
  const footer = el("div", { class: "o-pop-row" }, custom, hex, apply);
  if (allowNone) {
    const none = el("button", { title: "Remove the colour", type: "button", class: "btn-ghost btn-xs ml-auto", text: "None" });
    none.addEventListener("click", () => pick(null));
    footer.append(none);
  }
  parts.push(footer);
  return popover(anchor, el("div", { class: "o-colorpicker" }, ...parts));
}

/* ------------------------------------------------------------------ shortcuts help */
/** groups: [{ title, items: [["Ctrl+Z", "Undo"], ...] }] */
export function shortcutsHelp(title, groups) {
  const body = el("div", { class: "o-shortcuts" });
  for (const g of groups) {
    const dl = el("dl", { class: "o-shortcut-list" });
    for (const [keys, desc] of g.items) {
      const dt = el("dt");
      keys.split(" / ").forEach((alt, i) => {
        if (i) dt.append(el("span", { class: "text-ink-faint px-1", text: "or" }));
        alt.split("+").forEach((k, j) => { if (j) dt.append(el("span", { class: "text-ink-faint", text: "+" })); dt.append(el("kbd", { class: "o-kbd", text: k })); });
      });
      dl.append(dt, el("dd", { text: desc }));
    }
    body.append(el("section", {}, el("h3", { class: "o-shortcut-title", text: g.title }), dl));
  }
  return dialog({ title, body, wide: true, actions: [{ label: "Got it", value: true, kind: "primary" }] });
}

/** Floating "toast-like" hint near the bottom of an editor (e.g. "Press Esc to finish cropping"). */
export function hint(text, ms = 2600) {
  const node = el("div", { class: "o-hint", text });
  document.body.append(node);
  setTimeout(() => node.classList.add("is-leaving"), ms);
  setTimeout(() => node.remove(), ms + 400);
  return node;
}
