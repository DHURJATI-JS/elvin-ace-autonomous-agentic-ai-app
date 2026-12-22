/*! Elvin Ace - menus.js: right-click menus (NEURONYX contextmenu.js parity). Loaded on every page by palette.js.
    * openMenu(items, x, y, {trigger, title, keyboard, touch}) / closeMenu() - one menu (and one sub-menu) at a time.
    * contextMenu(root, selector, build, {title}) - a delegated menu for elements inside root (returns an unbind).
    * addMenu(selector, build, {title}) - a page-wide menu provider (checked in the order they were added).
    * menuButton(button, build, {title}) - the same menu from a "⋯" button (click, Enter or tap).
      Item: {label, icon, hint, action, href, newTab, danger, disabled, reason, checked, items, title} | "-" | {header}.
        icon: a MENU_ICONS name or an SVG path; hint: the keyboard shortcut shown on the right;
        disabled + reason: greyed out with the reason under the label (and as its tooltip);
        items: a sub-menu - opens on hover, click / tap, Enter or →; ← or Esc goes back to the parent menu.
    * Keyboard: Shift+F10 or the Menu key opens the menu of the focused item - as a "contextmenu" event, so the menus
      pages build themselves (chat list, files...) open too. Inside a menu: ↑/↓ Home/End or a letter move, Enter runs,
      → / ← open / leave a sub-menu, Esc closes, Tab closes. Shift + right-click and right-click in a text field keep
      the browser's own menu.
    * Touch: a long press (finger held still ~half a second) opens the same menu as a right-click - also dispatched as
      a "contextmenu" event; the tap that ends the press never clicks what is under the finger.
    * Every list row of a page ([data-key], rendered by core/list.js) gets a menu made of its own buttons, links and
      check boxes plus "Copy text" - unless the page shows its own menu. No inline handlers, no innerHTML.
    * askElvin({...}) - "Ask Elvin about ..." items: a new chat whose first message carries the attached files (the
      server grants them to that chat, as with uploads) and the question typed in a dialog. */
import { api } from "./core/api.js";
import { dialog, el, svgIcon, toast } from "./core/ui.js";

const MENU = "fixed z-[75] min-w-[12rem] max-w-[min(22rem,calc(100vw-12px))] overflow-y-auto overscroll-contain rounded-xl border border-line bg-surface-1/95 backdrop-blur-xl shadow-2xl p-1 animate-pop outline-none";
const ITEM = "w-full flex items-center gap-2.5 rounded-lg px-2.5 text-left hover:bg-surface-2 focus:bg-surface-2 focus:outline-none aria-expanded:bg-surface-2 aria-disabled:cursor-not-allowed";
const LONG_PRESS_MS = 520;
const MOVE_SLOP = 10;

/** Stroke icons (24x24 paths) for menu items: `icon: "trash"`. */
export const MENU_ICONS = {
  open: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
  eye: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12zM15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0z",
  edit: "M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4",
  download: "M12 4v12M7 11l5 5 5-5M4 20h16",
  upload: "M12 20V8M7 13l5-5 5 5M4 4h16",
  folder: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
  folderPlus: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM12 10v6M9 13h6",
  folderUp: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM12 16v-6M9.5 12.5 12 10l2.5 2.5",
  plus: "M12 5v14M5 12h14",
  doc: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5M9 13h6M9 17h6",
  text: "M5 3h10l4 4v14H5zM9 9h6M9 13h6M9 17h4",
  sheet: "M3 4h18v16H3zM3 10h18M3 15h18M9 4v16M15 4v16",
  slides: "M3 4h18v12H3zM12 16v4M8 20h8",
  code: "m8 8-4 4 4 4M16 8l4 4-4 4M14 4l-4 16",
  music: "M9 18V5l12-2v13M6 15a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM18 13a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  image: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM21 16l-5-5-9 9M9 8a2 2 0 1 0 0 4 2 2 0 0 0 0-4z",
  copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  cut: "M9 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM20 4 8.1 15.9M14.5 14.5 20 20M8.1 8.1 12 12",
  paste: "M9 3h6v3H9zM8 4.5H5V21h14V4.5h-3",
  duplicate: "M8 8h12v12H8zM4 16V4h12M14 11v6M11 14h6",
  link: "M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 7v5l3 2",
  move: "M5 12h14M13 6l6 6-6 6",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  restore: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5",
  refresh: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7",
  sort: "M4 6h7M4 12h5M4 18h3M17 18V6M14 9l3-3 3 3",
  select: "M4 4h16v16H4zM8 12l3 3 5-6",
  sparkles: "M12 3l1.8 4.7L18 9.5l-4.2 1.8L12 16l-1.8-4.7L6 9.5l4.2-1.8zM19 15l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8z",
  chat: "M4 5h16v11H9l-5 4z",
  play: "M7 4v16l13-8z",
  pause: "M6 5h4v14H6zM14 5h4v14h-4z",
  pin: "M12 17v5M9 3h6l-1 6 4 4H6l4-4z",
  check: "m5 12 5 5L20 7",
  undo: "M9 14 4 9l5-5M4 9h10.5a5.5 5.5 0 0 1 0 11H11",
  heart: "M12 20s-7-4.4-9-9a5 5 0 0 1 9-3 5 5 0 0 1 9 3c-2 4.6-9 9-9 9z",
  info: "M12 8h.01M11 12h1v4h1M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  shield: "M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6zM9 12l2 2 4-4",
  present: "M3 4h18v12H3zM12 16v4M8 20h8M10 8v4l3.5-2z",
  clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7v5l3 2",
  mail: "M3 6h18v12H3zM3 7l9 6 9-6",
  power: "M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0",
  archive: "M4 7h16M5 7v11a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7M4 4h16v3H4zM10 12h4",
  terminal: "M4 5h16v14H4zM7 9l3 3-3 3M12 15h5",
  x: "M6 6l12 12M18 6 6 18",
  globe: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18",
  grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
  list: "M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01",
};

const providers = [];
let current = null; // { node, trigger, touch, sub: {node, button} | null, width }
let swallowUntil = 0; // a native menu right after a keyboard-opened one is not shown twice
let hoverTimer = 0;
let press = null; // the touch long press in progress: { id, x, y, target, timer, fired, native }
let clickGuard = null; // the click that ends a long press: { x, y, until }

export function isTextField(node) {
  if (!node || node.nodeType !== 1) return false;
  if (node.isContentEditable) return true;
  if (node.tagName === "TEXTAREA" || node.tagName === "SELECT") return true;
  if (node.tagName !== "INPUT") return false;
  return !["button", "checkbox", "radio", "range", "color", "file", "submit", "reset", "image"].includes((node.getAttribute("type") || "text").toLowerCase());
}

/* The browser's own copy command, from a field nobody sees: works without https (devices on the home network). */
function copyWithCommand(text) {
  const field = el("textarea", { readonly: true, "aria-hidden": "true", tabindex: "-1" });
  Object.assign(field.style, { position: "fixed", top: "0", left: "-9999px", opacity: "0" });
  field.value = text;
  const focused = document.activeElement;
  (document.querySelector(".dialog") || document.body).append(field);
  field.select();
  let done = false;
  try { done = document.execCommand("copy"); } catch { /* not supported */ }
  field.remove();
  try { focused?.focus?.({ preventScroll: true }); } catch { /* not focusable */ }
  return done;
}

/** Copy text to the clipboard; resolves to whether it worked. `quiet`: no "copied" message (the caller says it). */
export async function copyText(value, what = "Text", { quiet = false } = {}) {
  const text = String(value ?? "");
  let done = false;
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); done = true; } catch { /* not allowed: the command below */ }
  }
  done = done || copyWithCommand(text);
  if (!done) toast("Copy failed - this browser blocked clipboard access.", { level: "warn" });
  else if (!quiet) toast(`${what} copied.`, { level: "success", timeout: 1600 });
  return done;
}

const actionable = (it) => it && it !== "-" && !it.separator && !it.header;

function enabledItems(menu) {
  return [...menu.querySelectorAll("[role^=menuitem]")].filter((b) => b.getAttribute("aria-disabled") !== "true");
}

function focusItem(menu, index) {
  const list = enabledItems(menu);
  if (!list.length) return;
  list[((index % list.length) + list.length) % list.length].focus({ preventScroll: true });
}

const inMenus = (node) => !!current && (current.node.contains(node) || !!current.sub?.node.contains(node));

function onKey(e) {
  if (!current) return;
  const inSub = !!current.sub && current.sub.node.contains(document.activeElement);
  const menu = inSub ? current.sub.node : current.node;
  const list = enabledItems(menu);
  const index = list.indexOf(document.activeElement);
  const focused = index >= 0 ? list[index] : null;
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopImmediatePropagation();
    if (current.sub) closeSub(true); else closeMenu();
  } else if (e.key === "Tab") closeMenu(false);
  else if (e.key === "ArrowDown") { e.preventDefault(); focusItem(menu, index + 1); }
  else if (e.key === "ArrowUp") { e.preventDefault(); focusItem(menu, index < 0 ? list.length - 1 : index - 1); }
  else if (e.key === "Home" || e.key === "PageUp") { e.preventDefault(); focusItem(menu, 0); }
  else if (e.key === "End" || e.key === "PageDown") { e.preventDefault(); focusItem(menu, list.length - 1); }
  else if (e.key === "ArrowRight") {
    if (focused?.getAttribute("aria-haspopup") === "menu") { e.preventDefault(); focused.click(); }
  } else if (e.key === "ArrowLeft") {
    if (inSub) { e.preventDefault(); closeSub(true); }
  } else if (e.key.length === 1 && e.key !== " " && !e.ctrlKey && !e.metaKey && !e.altKey) {
    const letter = e.key.toLowerCase();
    for (let step = 1; step <= list.length; step++) {
      const candidate = list[(Math.max(index, -1) + step) % list.length];
      if (candidate.textContent.trim().toLowerCase().startsWith(letter)) { e.preventDefault(); candidate.focus(); break; }
    }
  }
}
function onOutside(e) { if (current && !inMenus(e.target)) closeMenu(false); }
// Scrolling the page closes the menu - but not the scroll event of a scroll that happened just before it opened
// (scroll events arrive one frame late).
function onScroll(e) { if (current && !inMenus(e.target) && performance.now() - current.openedAt > 150) closeMenu(false); }
function onBlur() { closeMenu(false); }
function onResize() {
  // Phones resize the viewport when the address bar hides: only a real width change closes the menu.
  if (current && Math.abs(window.innerWidth - current.width) > 2) closeMenu(false);
}

function closeSub(focusParent = false) {
  const sub = current?.sub;
  if (!sub) return;
  current.sub = null;
  sub.node.remove();
  sub.button.setAttribute("aria-expanded", "false");
  if (focusParent) sub.button.focus({ preventScroll: true });
}

export function closeMenu(restoreFocus = true) {
  clearTimeout(hoverTimer);
  if (!current) return;
  closeSub();
  const { node, trigger } = current;
  current = null;
  node.remove();
  document.removeEventListener("pointerdown", onOutside, true);
  document.removeEventListener("keydown", onKey, true);
  document.removeEventListener("scroll", onScroll, true);
  window.removeEventListener("blur", onBlur);
  window.removeEventListener("resize", onResize);
  if (restoreFocus && trigger?.isConnected && typeof trigger.focus === "function") {
    try { trigger.focus({ preventScroll: true }); } catch { /* not focusable */ }
  }
}

export function menuOpen() { return !!current; }

function follow(href, newTab) {
  if (newTab) { window.open(href, "_blank", "noopener"); return; }
  location.href = href;
}

async function run(item) {
  if (item.disabled) return;
  closeMenu(!item.href);
  try {
    if (item.href) follow(item.href, item.newTab);
    if (item.action) await item.action();
  } catch (e) { toast(e.message || String(e), { level: "error" }); }
}

function place(node, left, top) {
  node.style.left = `${Math.round(left)}px`;
  node.style.top = `${Math.round(top)}px`;
  node.style.visibility = "";
}

function measure(node) {
  node.style.left = "0px";
  node.style.top = "0px";
  node.style.visibility = "hidden";
  node.style.maxHeight = `${Math.max(160, window.innerHeight - 12)}px`;
  document.body.append(node);
  return { width: node.offsetWidth, height: node.offsetHeight }; // the layout size: the pop-in animation scales it
}

function openSub(button, item, { keyboard = false } = {}) {
  if (!current || !current.node.contains(button)) return;
  clearTimeout(hoverTimer);
  if (current.sub?.button === button) { if (keyboard) focusItem(current.sub.node, 0); return; }
  closeSub();
  const node = render(item.items, { touch: current.touch, sub: true, label: item.label });
  node.addEventListener("pointerenter", () => clearTimeout(hoverTimer));
  const r = measure(node);
  const b = button.getBoundingClientRect();
  // the parent's own place (not its rectangle: it may still be scaling in)
  const parent = { left: parseFloat(current.node.style.left) || 0, right: (parseFloat(current.node.style.left) || 0) + current.node.offsetWidth };
  let left = parent.right - 4;
  let top = b.top - 5;
  if (left + r.width > window.innerWidth - 6) left = parent.left - r.width + 4; // no room on the right: open left
  if (left < 6) { // no room on either side (phones): below the item, overlapping the menu a little to the right
    left = Math.max(6, Math.min(b.left + 28, window.innerWidth - r.width - 6));
    top = b.bottom - 2;
  }
  top = Math.max(6, Math.min(top, window.innerHeight - r.height - 6));
  place(node, left, top);
  button.setAttribute("aria-expanded", "true");
  current.sub = { node, button };
  if (keyboard) focusItem(node, 0);
}

function hover(button, item) {
  clearTimeout(hoverTimer);
  if (!current || current.sub?.node.contains(button)) return;
  if (Array.isArray(item.items)) {
    if (current.sub?.button === button || button.getAttribute("aria-disabled") === "true") return;
    hoverTimer = setTimeout(() => openSub(button, item), 140);
  } else if (current.sub) {
    hoverTimer = setTimeout(() => closeSub(), 280);
  }
}

function itemButton(item, touch) {
  const checkable = item.checked !== undefined;
  const hasSub = Array.isArray(item.items);
  const disabled = !!item.disabled || (hasSub && !item.items.some(actionable));
  const reason = disabled ? item.reason || (hasSub ? item.emptyReason : "") || "" : "";
  const size = touch ? "py-2.5 text-[14px]" : "py-1.5 text-[13px]";
  const button = el("button", {
    type: "button", class: `${ITEM} ${size} ${item.danger ? "text-bad" : "text-ink"}`, role: checkable ? "menuitemcheckbox" : "menuitem",
    tabindex: "-1", "aria-disabled": disabled ? "true" : null, "aria-checked": checkable ? String(!!item.checked) : null,
    "aria-haspopup": hasSub ? "menu" : null, "aria-expanded": hasSub ? "false" : null, title: item.title || reason || null,
    dataset: item.id ? { menuId: item.id } : undefined,
  });
  const lead = el("span", { class: `w-4 shrink-0 grid place-items-center ${item.danger ? "" : "text-brand-400"} ${disabled ? "opacity-50" : ""}`, "aria-hidden": "true" });
  if (checkable) lead.textContent = item.checked ? "✓" : "";
  else if (item.icon) lead.append(svgIcon(MENU_ICONS[item.icon] || item.icon, "size-4"));
  const body = el("span", { class: "min-w-0 flex-1" },
    el("span", { class: `block truncate ${disabled ? "opacity-50" : ""}`, text: item.label }),
    reason ? el("span", { class: "block whitespace-normal text-[11px] leading-snug text-ink-muted", text: reason }) : null);
  button.append(lead, body);
  if (hasSub) button.append(el("span", { class: `ml-auto pl-3 text-ink-faint ${disabled ? "opacity-50" : ""}`, "aria-hidden": "true", text: "›" }));
  else if (item.hint) {
    // keyboard shortcuts are shown with a mouse / keyboard - a long-press menu on a phone stays uncluttered
    if (!touch) button.append(el("kbd", { class: "ml-auto pl-4 font-sans text-[11px] text-ink-faint", "aria-hidden": "true", text: item.hint }));
    button.setAttribute("aria-keyshortcuts", item.hint.replaceAll(" then ", " "));
  }
  button.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (button.getAttribute("aria-disabled") === "true") return;
    if (hasSub) openSub(button, item, { keyboard: e.detail === 0 || !!current?.touch });
    else run(item);
  });
  button.addEventListener("pointerenter", (e) => { if (e.pointerType === "mouse") hover(button, item); });
  button.addEventListener("mousemove", () => { if (document.activeElement !== button && !disabled) button.focus({ preventScroll: true }); });
  return button;
}

function render(items, { title = "", touch = false, sub = false, label = "" } = {}) {
  const menu = el("div", { class: `${MENU}${touch ? " min-w-[14rem]" : ""}`, role: "menu", tabindex: "-1",
    "aria-label": title || label || "Options", id: sub ? "context-submenu" : "context-menu", dataset: { touch: touch ? "1" : "0" } });
  if (title) menu.append(el("div", { class: "px-2.5 pt-1.5 pb-1 text-[10.5px] font-semibold uppercase tracking-[.12em] text-ink-faint truncate", text: title }));
  let lastSep = true;
  for (const item of items) {
    if (!item) continue;
    if (item === "-" || item.separator) {
      if (!lastSep) menu.append(el("div", { class: "my-1 h-px bg-line", role: "separator" }));
      lastSep = true;
      continue;
    }
    if (item.header) {
      menu.append(el("div", { class: "px-2.5 pt-1.5 pb-0.5 text-[11px] font-medium text-ink-faint", text: item.header }));
      lastSep = false;
      continue;
    }
    menu.append(itemButton(item, touch));
    lastSep = false;
  }
  while (menu.lastChild?.getAttribute?.("role") === "separator") menu.lastChild.remove();
  return menu;
}

export function openMenu(items, x, y, { trigger = null, title = "", keyboard = false, touch = false } = {}) {
  closeMenu(false);
  const list = (items || []).filter(Boolean);
  if (!list.some(actionable)) return null;
  const node = render(list, { title, touch });
  const r = measure(node);
  const left = Math.max(6, Math.min(x, window.innerWidth - r.width - 6));
  const top = y + r.height + 6 <= window.innerHeight ? y : Math.max(6, Math.min(y - r.height, window.innerHeight - r.height - 6));
  place(node, left, top);
  current = { node, trigger, touch, sub: null, width: window.innerWidth, openedAt: performance.now() };
  document.addEventListener("pointerdown", onOutside, true);
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("scroll", onScroll, true);
  window.addEventListener("blur", onBlur);
  window.addEventListener("resize", onResize);
  if (keyboard) focusItem(node, 0);
  else node.focus({ preventScroll: true });
  return node;
}

function position(target, e) {
  if (!e.elvinKeyboard && (e.clientX || e.clientY)) return [e.clientX, e.clientY];
  const r = target.getBoundingClientRect();
  return [r.left + Math.min(24, r.width / 2), r.top + Math.min(r.height, 30)];
}

function titleOf(title, target) { return typeof title === "function" ? title(target) : title; }

function tryOpen(e, target, build, title) {
  let items = null;
  try { items = build(target, e); } catch (err) { console.error(err); return false; }
  if (!items || !items.length) return false;
  e.preventDefault();
  const [x, y] = position(target, e);
  const opened = !!openMenu(items, x, y, { trigger: target, title: titleOf(title, target), keyboard: !!e.elvinKeyboard, touch: !!e.elvinTouch });
  if (opened && e.elvinTouch) touchOpened();
  return opened;
}

function usable(e) {
  if (e.shiftKey && !e.elvinKeyboard) return false; // Shift + right-click: the browser's own menu
  return !isTextField(e.target); // copy / paste in fields stays the browser's
}

/** A delegated menu for the elements matching ``selector`` inside ``root``. Returns an unbind function. */
export function contextMenu(root, selector, build, { title = "" } = {}) {
  if (!root) return () => {};
  const handler = (e) => {
    if (e.defaultPrevented || !usable(e)) return;
    const target = selector ? e.target.closest?.(selector) : root;
    if (!target || !root.contains(target)) return;
    tryOpen(e, target, build, title);
  };
  root.addEventListener("contextmenu", handler);
  return () => root.removeEventListener("contextmenu", handler);
}

/** A page-wide menu for every element matching ``selector`` (pages' own menus win). */
export function addMenu(selector, build, { title = "" } = {}) {
  providers.push({ selector, build, title });
}

/** The menu of a "⋯" button: opens under it on click / Enter / tap (keyboard users land on the first item). */
export function menuButton(button, build, { title = "" } = {}) {
  if (!button) return;
  button.setAttribute("aria-haspopup", "menu");
  button.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (current?.trigger === button) { closeMenu(); return; }
    let items = null;
    try { items = build(button, e); } catch (err) { console.error(err); return; }
    const r = button.getBoundingClientRect();
    openMenu(items, r.left, r.bottom + 4, { trigger: button, title: titleOf(title, button), keyboard: e.detail === 0, touch: e.pointerType === "touch" });
  });
}

/* ------------------------------------------------------------------ touch: long press = right-click */
function cancelPress() {
  if (!press) return;
  clearTimeout(press.timer);
  press = null;
}

function touchOpened() {
  if (press) press.fired = true;
  window.getSelection?.()?.removeAllRanges?.();
}

function firePress() {
  const p = press;
  if (!p || p.native || !p.target.isConnected) return;
  const ev = new MouseEvent("contextmenu", { bubbles: true, cancelable: true, view: window, button: 2, buttons: 0, clientX: p.x, clientY: p.y });
  ev.elvinTouch = true;
  p.target.dispatchEvent(ev);
  if (ev.defaultPrevented) touchOpened(); // also pages that show their own menu or dialog
}

document.addEventListener("pointerdown", (e) => {
  if (e.pointerType !== "touch" && e.pointerType !== "pen") return;
  cancelPress();
  if (!e.isPrimary || inMenus(e.target) || isTextField(e.target)) return;
  press = { id: e.pointerId, x: e.clientX, y: e.clientY, target: e.target, fired: false, native: false, timer: 0 };
  press.timer = setTimeout(firePress, LONG_PRESS_MS);
}, { capture: true, passive: true });
document.addEventListener("pointermove", (e) => {
  if (press && e.pointerId === press.id && !press.fired && Math.hypot(e.clientX - press.x, e.clientY - press.y) > MOVE_SLOP) cancelPress();
}, { capture: true, passive: true });
document.addEventListener("pointerup", (e) => {
  if (!press || e.pointerId !== press.id) return;
  if (press.fired) clickGuard = { x: e.clientX, y: e.clientY, until: performance.now() + 700 };
  cancelPress();
}, true);
document.addEventListener("pointercancel", (e) => { if (press && e.pointerId === press.id && !press.fired) cancelPress(); }, true);
// The tap that ends a long press must not open / run what is under the finger (a card, a link, a menu item).
document.addEventListener("click", (e) => {
  if (!clickGuard) return;
  const guard = clickGuard;
  clickGuard = null;
  if (performance.now() <= guard.until && Math.abs(e.clientX - guard.x) < 32 && Math.abs(e.clientY - guard.y) < 32) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }
}, true);

/* ------------------------------------------------------------------ list rows ([data-key], core/list.js) */
function visible(node) { return !!(node.offsetWidth || node.offsetHeight || node.getClientRects().length); }
function labelOf(node) {
  const raw = node.getAttribute("aria-label") || node.getAttribute("title") || node.textContent || "";
  const label = raw.replace(/\s+/g, " ").trim();
  return label.length > 48 ? `${label.slice(0, 47)}…` : label;
}
function isDanger(node, label) {
  return node.classList.contains("text-bad") || node.classList.contains("btn-danger") || /^(delete|remove|trash|revoke|block|forget)\b/i.test(label);
}
function safeLink(a) {
  try { const u = new URL(a.getAttribute("href"), location.href); return ["http:", "https:"].includes(u.protocol) ? u.href : null; } catch { return null; }
}
/** The row's own words, without the labels of its buttons and menus ("Copy text"). */
export function rowText(row) {
  const parts = [];
  const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.parentElement?.closest("button, select, [role=button], [aria-hidden=true], script, style")) continue;
    const t = n.textContent.replace(/\s+/g, " ").trim();
    if (t) parts.push(t);
  }
  return parts.join(" ");
}

export function rowItems(row) {
  const items = [];
  const seen = new Set();
  const controls = [...row.querySelectorAll("button, input[type=checkbox], [role=button], [role=switch]")].filter(visible).slice(0, 14);
  for (const c of controls) {
    const label = labelOf(c);
    if (!label || seen.has(label)) continue;
    seen.add(label);
    const disabled = c.disabled || c.getAttribute("aria-disabled") === "true";
    if (c.matches("input[type=checkbox]")) items.push({ label, checked: c.checked, disabled, action: () => c.click() });
    else items.push({ label, danger: isDanger(c, label), disabled, action: () => c.click() });
  }
  const link = [row.matches("a[href]") ? row : null, ...row.querySelectorAll("a[href]")].find((a) => a && safeLink(a));
  if (link) {
    const href = safeLink(link);
    items.push("-", { label: "Open", icon: "open", action: () => link.click() }, { label: "Open in new tab", href, newTab: true },
      { label: "Copy link", icon: "link", action: () => copyText(href, "Link") });
  }
  if (!items.length) return [];
  const text = rowText(row);
  if (text) items.push("-", { label: "Copy text", icon: "copy", action: () => copyText(text.slice(0, 4000), "Text") });
  return items;
}

/* ------------------------------------------------------------------ "Ask Elvin about ..." */
/** Start a chat about something: asks for the question in a dialog (pre-filled with ``question``), creates the
    chat (in ``projectId`` when given), sends the question with ``attachments`` (workspace file ids - the server
    grants them to the new chat) and opens it. ``context`` is shown above the question. */
export async function askElvin({ title = "New chat", question = "", context = "", attachments = [], projectId = null } = {}) {
  const r = await dialog({ title: "Ask Elvin", message: context,
    input: { label: "Your question", type: "textarea", value: question, required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Ask", value: true, kind: "primary" }] });
  if (!r || typeof r !== "object") return null;
  const text = String(r.value || "").trim();
  if (!text) return null;
  const chat = await api.post("/api/chats", { title: String(title).slice(0, 200), project_id: projectId || null });
  try {
    await api.post(`/api/chats/${chat.id}/messages`, { content: text.slice(0, 20000), attachments: attachments.slice(0, 20) });
  } catch (e) {
    toast(`The chat is ready, but the question was not sent: ${e.message}`, { level: "warn", timeout: 8000 });
  }
  location.href = `/chat/${chat.id}`;
  return chat;
}

/* ------------------------------------------------------------------ global wiring */
document.addEventListener("contextmenu", (e) => {
  if (e.elvinKeyboard || e.elvinTouch) return; // dispatched by this module
  if (press) { // a finger is down: the browser's own long-press event (Android)
    if (press.fired) { e.preventDefault(); e.stopImmediatePropagation(); return; } // our menu is already open
    press.native = true;
    clearTimeout(press.timer);
    e.elvinTouch = true; // positioned and sized for a finger, the closing tap is guarded
    return;
  }
  if (performance.now() < swallowUntil) { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);

document.addEventListener("contextmenu", (e) => {
  if (e.defaultPrevented || !usable(e)) return; // a page already showed its own menu
  for (const p of providers) {
    const target = e.target.closest?.(p.selector);
    if (target && tryOpen(e, target, p.build, p.title)) return;
  }
  const row = e.target.closest?.("#main [data-key]");
  if (row && !row.closest("[data-native-menu]")) tryOpen(e, row, rowItems, "");
});
// After every handler: the browser's own long-press event (Android) that some page answered guards its closing tap.
window.addEventListener("contextmenu", (e) => { if (e.elvinTouch && e.defaultPrevented && press && !press.fired) touchOpened(); });

// Shift+F10 / the Menu key: the menu of the focused element (pages' own menus included).
document.addEventListener("keydown", (e) => {
  const menuKey = e.key === "ContextMenu" || (e.key === "F10" && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey);
  if (!menuKey || current) return;
  const target = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
  if (!target || isTextField(target)) return; // fields keep the browser's menu (copy / paste)
  const r = target.getBoundingClientRect();
  const ev = new MouseEvent("contextmenu", { bubbles: true, cancelable: true, view: window, button: 2,
    clientX: Math.round(r.left + Math.min(24, r.width / 2)), clientY: Math.round(r.top + Math.min(r.height, 30)) });
  ev.elvinKeyboard = true;
  target.dispatchEvent(ev);
  if (ev.defaultPrevented) { e.preventDefault(); swallowUntil = performance.now() + 600; }
}, true);
