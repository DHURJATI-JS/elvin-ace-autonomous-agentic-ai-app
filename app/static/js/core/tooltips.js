/*! Elvin Ace - tooltips.js: a styled tooltip for every element with a title (loaded on every page by boot.js).
    * shows ~350 ms after a mouse/pen hover or a keyboard focus (:focus-visible); never for touch
    * the browser's own tooltip is suppressed: while an element is hovered or focused its title waits in
      data-tip-title and comes back when the pointer/focus leaves, the element is removed or the page is left
      (an icon-only control keeps its accessible name meanwhile through a temporary aria-label)
    * placed above the element, flipped below when there is no room, shifted to stay inside the window
    * Escape, scrolling, resizing and clicking hide it; aria-describedby points at it while it shows
    * one-line text that is cut off ("...") shows all of it, a badge without a title explains its word (./explain.js)
    * one node (#elvin-tip, role="tooltip") and delegated listeners only: elements added later just work
    * opt out with data-no-tip on the element or any ancestor (it then keeps the native tooltip)
    * code that reads a title in a click handler (the element is hovered then): titleOf(node) returns it either way */
import { explain } from "./explain.js";

const DELAY_MS = 350;
const GAP = 8; // px between the element and the tooltip
const MARGIN = 8; // px kept free at the window's edges
const TIP_ID = "elvin-tip";
const SKIP_TAGS = new Set(["HTML", "BODY", "IFRAME", "OPTION", "OPTGROUP"]);

let tip = null; // the tooltip node (created on first use)
let target = null; // the element whose title is suppressed right now
let via = ""; // "hover" | "focus"
let timer = 0;
let shown = false;
let watcher = null; // MutationObserver on the target's title only
let alive = 0; // interval: drops the target when it leaves the document
let lastTouch = -1e9;
let quietUntil = 0;

function ensureTip() {
  if (tip && tip.isConnected) return tip;
  tip = document.createElement("div");
  tip.id = TIP_ID;
  tip.className = "tip";
  tip.setAttribute("role", "tooltip");
  tip.hidden = true;
  document.body.append(tip);
  return tip;
}

function eligible(node) {
  if (!node || node.nodeType !== 1 || SKIP_TAGS.has(node.tagName)) return false;
  if (node.closest("[data-no-tip]")) return false;
  // Inputs with a pattern use their title in the browser's validation message: leave those alone.
  if (node.tagName === "INPUT" && node.hasAttribute("pattern")) return false;
  return true;
}

/** One-line text that is cut off ("...") and has no title of its own shows the whole text in a tooltip. */
function nameCutText(node) {
  const cut = node?.closest?.(".truncate, [class*='line-clamp-']");
  if (!cut || cut === target) return;
  const text = cut.textContent.trim().replace(/\s+/g, " ").slice(0, 600);
  const isCut = cut.scrollWidth > cut.clientWidth + 1 || cut.scrollHeight > cut.clientHeight + 4;
  if (cut.dataset.cutTip !== undefined) { // set here before: keep it up to date
    if (isCut) cut.title = text; else { cut.removeAttribute("title"); delete cut.dataset.cutTip; }
  } else if (isCut && text && !cut.closest("[title], [data-tip-title]")) { cut.title = text; cut.dataset.cutTip = ""; }
}

/** A badge is one short word: without a title of its own it says what the word (or its colour) means. */
function nameBadge(node) {
  const badge = node?.closest?.(".badge, .pulse-dot");
  if (!badge || badge === target || (badge.dataset.badgeTip === undefined && badge.closest("[title], [data-tip-title]"))) return;
  const text = explain(badge);
  if (text) { badge.title = text; badge.dataset.badgeTip = ""; }
}

/** The element whose tooltip applies to `node`: the nearest element with a title (or the current target). */
function titled(node) {
  const found = node?.closest?.("[title], [data-tip-title]");
  if (!found) return null;
  if (found !== target && !found.hasAttribute("title")) {
    // A data-tip-title left behind (should not happen): give the element its title back and use it.
    heal(found);
  }
  return found;
}

function heal(node) {
  const saved = node.getAttribute("data-tip-title");
  node.removeAttribute("data-tip-title");
  if (saved !== null && !node.hasAttribute("title")) node.setAttribute("title", saved);
}

/** Does the element have no accessible name except its title? (icon-only buttons and links) */
function nameOnlyFromTitle(node) {
  if (node.hasAttribute("aria-label") || node.hasAttribute("aria-labelledby")) return false;
  if (node.labels && node.labels.length) return false;
  if ((node.textContent || "").trim()) return false;
  if (node.querySelector("img[alt]:not([alt=''])")) return false;
  return true;
}

function suppress(node) {
  const text = node.getAttribute("title");
  node.setAttribute("data-tip-title", text);
  node.removeAttribute("title");
  if (text.trim() && nameOnlyFromTitle(node)) {
    node.setAttribute("aria-label", text);
    node.setAttribute("data-tip-label", text);
  }
}

function onTitleChange() {
  const node = target;
  if (!node) return;
  const fresh = node.getAttribute("title");
  if (fresh === null) return; // our own removal
  // Page code changed the title meanwhile (e.g. the send button while the queue fills): keep it suppressed and show
  // the new text.
  node.setAttribute("data-tip-title", fresh);
  node.removeAttribute("title");
  const label = node.getAttribute("data-tip-label");
  if (label !== null && node.getAttribute("aria-label") === label) {
    node.setAttribute("aria-label", fresh);
    node.setAttribute("data-tip-label", fresh);
  }
  if (!fresh.trim()) { hide(); return; }
  if (shown && tip) {
    tip.textContent = fresh;
    place();
  }
}

function take(node, how) {
  if (node === target) {
    via = how || via;
    return;
  }
  release();
  if (!eligible(node)) return;
  const text = node.getAttribute("title");
  if (text === null || !text.trim()) return;
  target = node;
  via = how;
  suppress(node);
  watcher = new MutationObserver(onTitleChange);
  watcher.observe(node, { attributes: true, attributeFilter: ["title"] });
  alive = setInterval(() => { if (target && !target.isConnected) release(); }, 500);
  timer = setTimeout(show, DELAY_MS);
}

function show() {
  timer = 0;
  if (!target || !target.isConnected) { release(); return; }
  const text = target.getAttribute("data-tip-title") || "";
  if (!text.trim()) return;
  const node = ensureTip();
  node.textContent = text;
  node.classList.remove("is-shown");
  node.hidden = false;
  shown = true;
  place();
  describe(true);
  requestAnimationFrame(() => { if (shown) node.classList.add("is-shown"); });
}

function place() {
  if (!tip || !target) return;
  const box = target.getBoundingClientRect();
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = document.documentElement.clientHeight || window.innerHeight;
  tip.style.left = "0px";
  tip.style.top = "0px";
  const w = tip.offsetWidth;
  const h = tip.offsetHeight;
  const roomAbove = box.top - GAP - MARGIN;
  const roomBelow = vh - box.bottom - GAP - MARGIN;
  const side = h <= roomAbove || roomAbove >= roomBelow ? "top" : "bottom";
  let top = side === "top" ? box.top - GAP - h : box.bottom + GAP;
  top = Math.max(MARGIN, Math.min(top, vh - h - MARGIN));
  const center = box.left + box.width / 2;
  const left = Math.max(MARGIN, Math.min(center - w / 2, vw - w - MARGIN));
  tip.style.left = `${Math.round(left)}px`;
  tip.style.top = `${Math.round(top)}px`;
  tip.style.setProperty("--tip-arrow-x", `${Math.round(Math.max(12, Math.min(w - 12, center - left)))}px`);
  tip.dataset.side = side;
}

/** aria-describedby -> the tooltip while it shows (not when it only repeats the name we keep in aria-label). */
function describe(on) {
  const node = target;
  if (!node) return;
  const ids = (node.getAttribute("aria-describedby") || "").split(" ").filter((id) => id && id !== TIP_ID);
  const label = node.getAttribute("data-tip-label");
  if (on && label === null) ids.push(TIP_ID);
  if (ids.length) node.setAttribute("aria-describedby", ids.join(" "));
  else node.removeAttribute("aria-describedby");
}

function hide() {
  clearTimeout(timer);
  timer = 0;
  if (!shown) return;
  shown = false;
  describe(false);
  if (tip) {
    tip.classList.remove("is-shown");
    tip.hidden = true;
  }
}

/** Hide the tooltip and give the element its title (and name) back. */
function release() {
  hide();
  watcher?.disconnect();
  watcher = null;
  clearInterval(alive);
  alive = 0;
  const node = target;
  target = null;
  via = "";
  if (!node) return;
  const label = node.getAttribute("data-tip-label");
  if (label !== null) {
    if (node.getAttribute("aria-label") === label) node.removeAttribute("aria-label");
    node.removeAttribute("data-tip-label");
  }
  heal(node);
}

function focusVisible(node) {
  try { return node.matches(":focus-visible"); } catch { return true; }
}

function init() {
  if (window.__elvinTooltips) return;
  window.__elvinTooltips = true;
  document.addEventListener("pointerover", (e) => { nameCutText(e.target); nameBadge(e.target); }, { capture: true, passive: true });
  document.addEventListener("pointerover", (e) => {
    if (e.pointerType === "touch") return;
    const node = titled(e.target);
    if (!node) {
      if (via === "hover") release();
      return;
    }
    if (node !== target) take(node, "hover");
  }, true);
  document.addEventListener("pointerout", (e) => {
    if (!target || via !== "hover") return;
    const to = e.relatedTarget;
    if (to && to.nodeType === 1 && target.contains(to)) return;
    release();
  }, true);
  document.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "touch") {
      lastTouch = performance.now();
      if (via === "hover") release();
    }
    hide(); // acting on it: the tooltip gets out of the way (the title comes back when the pointer leaves)
  }, true);
  document.addEventListener("focusin", (e) => {
    const node = e.target;
    if (!node || node.nodeType !== 1 || performance.now() < quietUntil) return;
    if (performance.now() - lastTouch < 1000 || !focusVisible(node)) return;
    const owner = node.hasAttribute("title") || node === target ? node : node.closest("label[title]");
    if (owner) take(owner, "focus");
  }, true);
  document.addEventListener("focusout", (e) => {
    if (target && via === "focus" && (e.target === target || target.contains(e.target))) release();
  }, true);
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (shown) hide(); // never swallows the key: an open dialog or viewer still closes on the same press
    quietUntil = performance.now() + 120; // the focus a closing dialog restores does not pop a tooltip at once
  }, true);
  // Only a scroll that moves the element hides it (the terminal or a streaming chat scrolling elsewhere does not).
  window.addEventListener("scroll", (e) => {
    const box = e.target;
    if (shown && target && (box === document || box === window || (box.nodeType === 1 && box.contains(target)))) hide();
  }, { capture: true, passive: true });
  window.addEventListener("resize", hide, { passive: true });
  window.addEventListener("blur", () => release());
  window.addEventListener("pagehide", () => release());
}

if (typeof document !== "undefined" && document.addEventListener) init();

/** The element's title, also while a tooltip holds it in data-tip-title ("" when it has none). */
export function titleOf(node) {
  if (!node || node.nodeType !== 1) return "";
  return node.getAttribute("title") ?? node.getAttribute("data-tip-title") ?? "";
}

export const tooltips = { release, hide, titleOf };
