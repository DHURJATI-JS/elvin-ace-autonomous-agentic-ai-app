/*! Elvin Ace - pages/office-present.js: slideshow mode for presentations and documents.
    Keys (as in NEURONYX / PowerPoint): → ↓ Space PageDown Enter N next · ← ↑ PageUp Backspace P previous · Home/End ·
    G go to slide (dialog) or number+Enter · B black / W white screen · S speaker notes · M document mode (slides ↔
    paged reading) · F fullscreen · Ctrl+P print / PDF · Esc back to the editor (first Esc leaves fullscreen).
    Click/tap: right part next, left part back; swipe on touch screens. Transitions: fade, slide, zoom, flip, push.
    Hidden slides are skipped. */
import { $, el, promptDialog, toast } from "../core/ui.js";
import { META, PAGE, docTheme, officeApi, parasText, resolveColor } from "../office/common.js";
import { icon } from "../office/menus.js";
import { applyDocTheme, docContentWidth, docSections, renderDocBlocks, renderSlide, slideNode } from "../office/render.js";

const page = $("#office-page");
const kind = PAGE.kind === "doc" ? "doc" : "slides";
const fileId = Number(PAGE.fileId);
const params = new URLSearchParams(location.search);
const editorUrl = `/office/${kind}/${fileId}`;
const TRANSITIONS = new Set(["fade", "slide", "zoom", "flip", "push", "none"]);
const ui = {};
let content = null;
let frames = [];
let idx = 0;
let mode = kind === "doc" ? "slides" : "deck";
let started = false;
let blank = null;
let notesOpen = false;
let numBuf = "";
let t0 = 0;
let tick = null;
let idleTimer = null;
let book = null;

const W = () => (kind === "slides" ? Number(content?.w) || 1280 : 1280);
const H = () => (kind === "slides" ? Number(content?.h) || 720 : 720);
const fmtTime = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`; };

/* ================================================================== frames */
function deckFrames() {
  const out = [];
  (content.slides || []).forEach((s, i) => {
    if (s.hidden) return;
    out.push({ no: i + 1, title: titleOf(s, i), notes: s.notes || "", transition: TRANSITIONS.has(s.transition) ? s.transition : "fade",
      build: () => slideNode(s, content, { charts: true, animate: true, eager: true }), preview: () => renderSlide(s, content, { width: 300, charts: false }) });
  });
  if (!out.length) {
    out.push({ no: 1, title: "Every slide is hidden", notes: "", transition: "fade", build: () => emptySlide("Every slide is hidden - unhide one in the editor.") });
  }
  return out;
}

function titleOf(s, i) {
  const t = (s.elements || []).find((e) => e.role === "title" && e.paras?.length);
  return (t ? parasText(t.paras, " ").trim() : "") || `Slide ${i + 1}`;
}

function emptySlide(text) {
  const n = el("div", { class: "sl-slide pr-empty" }, el("div", { text }));
  n.style.width = `${W()}px`;
  n.style.height = `${H()}px`;
  return n;
}

/** A document section laid out as a 1280x720 slide; the content is scaled down until it fits. */
function sectionSlide(sec, i) {
  const theme = docTheme(content.theme);
  const node = el("div", { class: `sl-slide pr-docslide${sec.intro ? " is-intro" : ""}` });
  node.style.width = `${W()}px`;
  node.style.height = `${H()}px`;
  applyDocTheme(node, content, theme);
  node.style.background = resolveColor(content.bg?.color, theme, theme.paper || "#ffffff");
  if (content.bg?.image) {
    const bg = el("div", { class: "pr-docslide-bg" });
    bg.style.backgroundImage = `url("${String(content.bg.image).replace(/["\\\n]/g, "")}")`;
    bg.style.opacity = String(content.bg.opacity ?? 0.18);
    node.append(bg);
  }
  const accent = el("div", { class: "pr-docslide-accent" });
  accent.style.background = theme.accent?.[0] || "#7c5cff";
  const title = el("h1", { class: "pr-docslide-title", text: sec.intro ? (content.title || sec.title) : sec.title });
  const meta = el("div", { class: "pr-docslide-meta", text: `${i + 1} / ${frames.length || i + 1}` });
  const body = el("div", { class: "pr-docslide-body" });
  const inner = el("div", { class: "rd-doc pr-docslide-inner" });
  applyDocTheme(inner, content, theme);
  inner.append(renderDocBlocks(content, { theme, blocks: sec.blocks.filter((b) => b.type !== "pagebreak") }));
  body.append(inner);
  node.append(accent, title, body, meta);
  requestAnimationFrame(() => fitInner(body, inner));
  return node;
}

function fitInner(body, inner) {
  if (!body.isConnected) { requestAnimationFrame(() => fitInner(body, inner)); return; }
  const availW = body.clientWidth;
  const availH = body.clientHeight;
  inner.style.transform = "";
  // a wider (then scaled) box reflows into fewer lines: find the largest s with height(availW / s) * s <= availH
  const fits = (s) => { inner.style.width = `${availW / s}px`; return inner.scrollHeight * s <= availH + 1; };
  let s = 1;
  if (!fits(1)) {
    let lo = 0.3;
    let hi = 1;
    for (let k = 0; k < 8; k += 1) { const mid = (lo + hi) / 2; if (fits(mid)) lo = mid; else hi = mid; }
    s = lo;
    fits(s);
  }
  inner.style.transform = s < 1 ? `scale(${s})` : "";
  inner.classList.toggle("is-scaled", s < 1);
}

const BODY_W = 1152;
const BODY_H = 492;
const INTRO_H = 334;
const MIN_SCALE = 0.72;

/** Split the blocks of a section into chunks that fit a slide at >= MIN_SCALE (measured off-screen). */
function chunkBlocks(blocks, availH, theme) {
  if (!blocks.length) return [[]];
  const probe = el("div", { class: "rd-doc pr-docslide-inner pr-probe" });
  probe.style.position = "absolute";
  probe.style.left = "-30000px";
  probe.style.top = "0";
  probe.style.width = `${BODY_W}px`;
  probe.style.visibility = "hidden";
  applyDocTheme(probe, content, theme);
  probe.append(renderDocBlocks(content, { theme, blocks }));
  document.body.append(probe);
  const kids = [...probe.children];
  const tops = kids.map((k) => k.offsetTop);
  const total = probe.scrollHeight;
  probe.remove();
  const heights = kids.map((_, i) => (i + 1 < kids.length ? tops[i + 1] : total) - tops[i]);
  const limit = availH / MIN_SCALE;
  const chunks = [];
  let cur = [];
  let acc = 0;
  heights.forEach((h, i) => {
    if (cur.length && acc + h > limit) { chunks.push(cur); cur = []; acc = 0; }
    cur.push(blocks[i]);
    acc += h;
  });
  if (cur.length) chunks.push(cur);
  for (let k = 0; k < chunks.length - 1; k += 1) {
    const last = chunks[k][chunks[k].length - 1];
    if (last?.type === "heading" && chunks[k].length > 1) chunks[k + 1].unshift(chunks[k].pop());
  }
  return chunks;
}

function docSlideFrames() {
  const theme = docTheme(content.theme);
  const out = [];
  docSections(content).forEach((sec, si) => {
    const blocks = sec.blocks.filter((b) => b.type !== "pagebreak");
    const chunks = chunkBlocks(blocks, sec.intro ? INTRO_H : BODY_H, theme);
    chunks.forEach((part, ci) => {
      const piece = { ...sec, blocks: part, intro: sec.intro && ci === 0 };
      const title = chunks.length > 1 ? `${sec.title} (${ci + 1}/${chunks.length})` : sec.title;
      const frameIndex = out.length;
      out.push({
        no: si + 1, title, transition: "fade",
        notes: part.filter((b) => b.type === "heading").map((b) => `• ${(b.runs || []).map((r) => r.t).join("")}`).join("\n") || "",
        build: () => sectionSlide({ ...piece, title: piece.intro ? sec.title : title }, frameIndex), preview: null,
      });
    });
  });
  return out;
}

/* ================================================================== reading mode (paged document) */
function buildBook() {
  const theme = docTheme(content.theme);
  const size = META.page_sizes?.[content.page?.size || "A4"] || [794, 1123];
  const margin = Number(content.page?.margin ?? 72);
  const [pw, ph] = size;
  const cw = docContentWidth(content);
  const sheet = el("div", { class: "pr-book" });
  sheet.style.width = `${pw}px`;
  sheet.style.height = `${ph}px`;
  sheet.style.background = resolveColor(content.bg?.color, theme, theme.paper || "#ffffff");
  if (content.bg?.image) {
    const bg = el("div", { class: "pr-docslide-bg" });
    bg.style.backgroundImage = `url("${String(content.bg.image).replace(/["\\\n]/g, "")}")`;
    bg.style.opacity = String(content.bg.opacity ?? 0.18);
    sheet.append(bg);
  }
  const clip = el("div", { class: "pr-book-clip" });
  clip.style.left = `${margin}px`;
  clip.style.top = `${margin}px`;
  clip.style.width = `${cw}px`;
  clip.style.height = `${ph - 2 * margin}px`;
  const flow = el("div", { class: "rd-doc pr-book-flow" });
  applyDocTheme(flow, content, theme);
  flow.style.width = `${cw}px`;
  flow.style.height = `${ph - 2 * margin}px`;
  flow.style.columnWidth = `${cw}px`;
  flow.style.columnGap = `${2 * margin}px`;
  flow.append(renderDocBlocks(content, { theme }));
  clip.append(flow);
  const footer = el("div", { class: "pr-book-footer" });
  footer.style.bottom = `${Math.max(14, margin / 2 - 8)}px`;
  sheet.append(clip, footer);
  book = { sheet, flow, footer, pw, ph, margin, pages: 1 };
  for (const img of flow.querySelectorAll("img")) img.addEventListener("load", () => measureBook(), { once: true });
  return sheet;
}

function measureBook() {
  if (!book) return;
  const pitch = book.pw;
  const before = book.pages;
  book.pages = Math.max(1, Math.round((book.flow.scrollWidth + 2 * book.margin) / pitch));
  frames = Array.from({ length: book.pages }, (_, i) => ({ no: i + 1, title: `Page ${i + 1}`, notes: "", transition: "page" }));
  if (idx >= book.pages) idx = book.pages - 1;
  if (before !== book.pages) updateChrome();
}

function pageOfSection(sectionIndex) {
  if (!book) return 0;
  const heads = [...book.flow.querySelectorAll(".rd-h1, .rd-h2")];
  if (sectionIndex <= 0 || !heads.length) return 0;
  const h = heads[Math.min(heads.length - 1, sectionIndex - (docSections(content)[0]?.intro ? 1 : 0))];
  if (!h) return 0;
  return Math.max(0, Math.floor(h.offsetLeft / book.pw + 0.001));
}

/* ================================================================== layout & navigation */
function build() {
  page.replaceChildren();
  ui.root = el("div", { class: "pr-root", tabindex: "-1" });
  ui.viewport = el("div", { class: "pr-viewport" });
  ui.stage = el("div", { class: "pr-stage" }, ui.viewport);
  ui.blank = el("div", { class: "pr-blank hidden" });
  ui.progress = el("div", { class: "pr-progress" }, el("i"));
  ui.counter = el("span", { class: "pr-counter" });
  const btn = (iconName, label, fn, cls = "") => { const b = el("button", { type: "button", class: `pr-btn ${cls}`, title: label, "aria-label": label }, icon(iconName, "size-[18px]")); b.addEventListener("click", (e) => { e.stopPropagation(); fn(); }); return b; };
  ui.modeBtn = kind === "doc" ? el("button", { type: "button", class: "pr-btn pr-btn-label", title: "Switch between slides and paged reading (M)" }) : null;
  ui.modeBtn?.addEventListener("click", (e) => { e.stopPropagation(); toggleMode(); });
  ui.hud = el("div", { class: "pr-hud" },
    btn("close", "Back to the editor (Esc)", () => exit()),
    el("span", { class: "pr-title", text: content?.title || "" }),
    el("span", { class: "pr-sp" }),
    btn("undo", "Previous (←)", () => prev()), ui.counter, btn("redo", "Next (→)", () => next()),
    el("span", { class: "pr-sp" }),
    ui.modeBtn,
    btn("notes", "Speaker notes (S)", () => toggleNotes()),
    btn("eye", "Black screen (B)", () => toggleBlank("black")),
    btn("download", "Print / save as PDF (Ctrl+P)", () => printNow()),
    btn("fullscreen", "Fullscreen (F)", () => toggleFullscreen()));
  ui.notes = el("aside", { class: "pr-notes hidden", "aria-live": "polite" });
  ui.start = el("div", { class: "pr-start" });
  ui.print = el("div", { class: "pr-print", "aria-hidden": "true" });
  ui.root.append(ui.stage, ui.blank, ui.progress, ui.hud, ui.notes, ui.start);
  // mounted on <body>: <main> is a stacking context (z-index 1) that the sidebar/top bar would paint over
  document.body.append(ui.root, ui.print);
  page.classList.add("pr-host");
}

function fitViewport() {
  const vw = ui.stage?.clientWidth || window.innerWidth;
  const vh = ui.stage?.clientHeight || window.innerHeight;
  if (mode === "reading" && book) {
    const s = Math.min((vw - 40) / book.pw, (vh - 40) / book.ph);
    ui.viewport.style.width = `${book.pw * s}px`;
    ui.viewport.style.height = `${book.ph * s}px`;
    book.sheet.style.transform = `scale(${s})`;
    return;
  }
  const s = Math.min(vw / W(), vh / H());
  ui.viewport.style.width = `${W() * s}px`;
  ui.viewport.style.height = `${H() * s}px`;
  for (const f of ui.viewport.querySelectorAll(":scope > .pr-frame > .sl-slide")) f.style.transform = `scale(${s})`;
}

function makeFrames() {
  book = null;
  if (kind === "slides") frames = deckFrames();
  else if (mode === "slides") frames = docSlideFrames();
  else {
    ui.viewport.replaceChildren(buildBook());
    fitViewport();
    measureBook();
    requestAnimationFrame(() => { measureBook(); turnPage(idx, 0); });
  }
}

function show(i, dir = 1, { animate = true } = {}) {
  if (!frames.length) return;
  i = Math.max(0, Math.min(frames.length - 1, i));
  if (mode === "reading") { idx = i; turnPage(i, dir); updateChrome(); return; }
  const f = frames[i];
  const frame = el("div", { class: "pr-frame" });
  const node = f.build();
  frame.append(node);
  const old = [...ui.viewport.querySelectorAll(":scope > .pr-frame")];
  ui.viewport.append(frame);
  idx = i;
  fitViewport();
  const tr = animate && old.length ? f.transition || "fade" : "none";
  if (tr !== "none") {
    frame.classList.add(`pr-in-${tr}`, dir < 0 ? "is-back" : "is-fwd");
    for (const o of old) o.classList.add(`pr-out-${tr}`, dir < 0 ? "is-back" : "is-fwd");
  }
  const cleanup = () => { for (const o of old) o.remove(); frame.classList.remove(`pr-in-${tr}`, "is-back", "is-fwd"); };
  if (tr === "none") cleanup(); else setTimeout(cleanup, 720);
  updateChrome();
}

function turnPage(i, dir) {
  if (!book) return;
  book.flow.style.transform = `translateX(${-i * book.pw}px)`;
  book.footer.textContent = `${i + 1} / ${book.pages}`;
  if (dir) {
    book.sheet.classList.remove("is-turn-fwd", "is-turn-back");
    void book.sheet.offsetWidth;
    book.sheet.classList.add(dir < 0 ? "is-turn-back" : "is-turn-fwd");
  }
}

function next() { if (blank) { toggleBlank(blank); return; } if (idx < frames.length - 1) show(idx + 1, 1); else endHint(); }
function prev() { if (blank) { toggleBlank(blank); return; } if (idx > 0) show(idx - 1, -1); }

function endHint() {
  if (ui.root.querySelector(".pr-end")) return;
  const end = el("div", { class: "pr-end" }, el("div", { text: "End of the presentation" }), el("small", { text: "Esc returns to the editor" }));
  ui.root.append(end);
  setTimeout(() => end.remove(), 2600);
}

function updateChrome() {
  const total = frames.length;
  const f = frames[idx];
  ui.counter.textContent = `${idx + 1} / ${total}`;
  ui.progress.firstChild.style.width = `${total ? ((idx + 1) / total) * 100 : 0}%`;
  if (ui.modeBtn) { ui.modeBtn.replaceChildren(icon(mode === "slides" ? "doc" : "slides", "size-[18px]"), el("span", { text: mode === "slides" ? "Reading" : "Slides" })); }
  document.title = `${f?.title || content?.title || "Present"} · ${content?.title || "Elvin Ace"}`;
  if (notesOpen) renderNotes();
}

function renderNotes() {
  const f = frames[idx];
  const nextF = frames[idx + 1];
  const prevBox = el("div", { class: "pr-notes-next" });
  if (nextF?.preview) prevBox.append(el("div", { class: "pr-notes-label", text: "Next" }), nextF.preview());
  else if (nextF) prevBox.append(el("div", { class: "pr-notes-label", text: "Next" }), el("div", { class: "pr-notes-nexttitle", text: nextF.title }));
  else prevBox.append(el("div", { class: "pr-notes-label", text: "Last one" }));
  ui.timer = el("span", { class: "pr-timer", text: fmtTime(Date.now() - t0) });
  const clock = el("span", { class: "pr-clock", text: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) });
  ui.notes.replaceChildren(
    el("div", { class: "pr-notes-head" }, el("span", { class: "pr-notes-label", text: mode === "reading" ? `Page ${idx + 1} of ${frames.length}` : `${kind === "doc" ? "Section" : "Slide"} ${f?.no ?? idx + 1} · ${idx + 1} of ${frames.length}` }), el("span", { class: "pr-sp" }), ui.timer, clock),
    el("div", { class: "pr-notes-body" },
      el("div", { class: "pr-notes-text", text: f?.notes || (kind === "doc" ? "No sub-headings in this section." : "No speaker notes for this slide.") }),
      prevBox));
}

function toggleNotes(force) {
  notesOpen = force ?? !notesOpen;
  ui.notes.classList.toggle("hidden", !notesOpen);
  ui.root.classList.toggle("has-notes", notesOpen);
  if (notesOpen) renderNotes();
  fitViewport();
  if (mode === "reading") turnPage(idx, 0);
}

function toggleBlank(tone) {
  blank = blank === tone ? null : tone;
  ui.blank.classList.toggle("hidden", !blank);
  ui.blank.dataset.tone = blank || "";
}

function toggleMode() {
  if (kind !== "doc") return;
  if (mode === "slides") {
    const sec = idx;
    mode = "reading";
    ui.viewport.replaceChildren();
    makeFrames();
    requestAnimationFrame(() => requestAnimationFrame(() => { measureBook(); idx = Math.min(frames.length - 1, pageOfSection(sec)); turnPage(idx, 0); updateChrome(); }));
  } else {
    const pageNo = idx;
    mode = "slides";
    const flowHeads = book ? [...book.flow.querySelectorAll(".rd-h1, .rd-h2")].map((h) => Math.floor(h.offsetLeft / book.pw + 0.001)) : [];
    ui.viewport.replaceChildren();
    makeFrames();
    const intro = docSections(content)[0]?.intro ? 1 : 0;
    let target = 0;
    flowHeads.forEach((p, k) => { if (p <= pageNo) target = k + intro; });
    show(Math.min(frames.length - 1, target), 1, { animate: false });
  }
  ui.root.classList.toggle("is-reading", mode === "reading");
  updateChrome();
}

async function toggleFullscreen() {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen({ navigationUI: "hide" });
  } catch { toast("Fullscreen is not available here.", { level: "warn" }); }
}

function exit() {
  if (document.fullscreenElement) { document.exitFullscreen().catch(() => {}); return; }
  location.href = editorUrl;
}

function start() {
  if (started) return;
  started = true;
  t0 = Date.now();
  ui.start.classList.add("is-gone");
  setTimeout(() => ui.start.remove(), 400);
  document.documentElement.requestFullscreen?.({ navigationUI: "hide" }).catch(() => {});
  tick = setInterval(() => { if (notesOpen && ui.timer) ui.timer.textContent = fmtTime(Date.now() - t0); }, 1000);
  ui.root.focus({ preventScroll: true });
  idle();
}

function idle() {
  ui.root.classList.remove("is-idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => ui.root.classList.add("is-idle"), 2600);
}

/* ================================================================== print / PDF */
function buildPrint() {
  ui.print.replaceChildren();
  if (kind === "slides") {
    ui.print.className = "pr-print pr-print-slides";
    for (const s of content.slides || []) {
      if (s.hidden) continue;
      const pageBox = el("div", { class: "pr-print-page" });
      const frame = el("div", { class: "pr-print-frame" });
      const node = slideNode(s, content, { charts: true, animate: false, eager: true });
      const s2 = 1040 / W();
      node.style.transform = `scale(${s2})`;
      frame.style.width = `${W() * s2}px`;
      frame.style.height = `${H() * s2}px`;
      frame.append(node);
      pageBox.append(frame);
      ui.print.append(pageBox);
    }
  } else {
    ui.print.className = "pr-print pr-print-doc";
    const docNode = el("div", { class: "rd-doc pr-print-docbody" });
    applyDocTheme(docNode, content, docTheme(content.theme));
    docNode.style.width = `${docContentWidth(content)}px`;
    docNode.append(renderDocBlocks(content, {}));
    ui.print.append(docNode);
  }
}

async function printNow() {
  buildPrint();
  const imgs = [...ui.print.querySelectorAll("img")];
  await Promise.race([Promise.all(imgs.map((img) => (img.complete ? null : new Promise((r) => { img.onload = r; img.onerror = r; })))), new Promise((r) => setTimeout(r, 4000))]);
  await new Promise((r) => setTimeout(r, 450));
  window.print();
}

/* ================================================================== input */
function wire() {
  document.addEventListener("keydown", (e) => {
    // a dialog (G: go to slide) handles its own keys - including the Enter that closes it
    if (e.defaultPrevented || document.querySelector(".dialog-backdrop") || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName || "")) return;
    if (e.ctrlKey || e.metaKey || e.altKey) { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "p") { e.preventDefault(); printNow(); } return; }
    idle();
    const key = e.key;
    if (!started) {
      if (key === "Escape") { exit(); return; }
      e.preventDefault();
      start();
      return;
    }
    if (/^[0-9]$/.test(key)) { numBuf = (numBuf + key).slice(-4); flashNumber(); return; }
    if (key === "Enter" && numBuf) { e.preventDefault(); const n = Number(numBuf); numBuf = ""; goToNumber(n); return; }
    switch (key) {
      case "ArrowRight": case "ArrowDown": case "PageDown": case " ": case "Enter": case "n": case "N":
        e.preventDefault(); next(); break;
      case "ArrowLeft": case "ArrowUp": case "PageUp": case "Backspace": case "p": case "P":
        e.preventDefault();
        prev();
        break;
      case "g": case "G": e.preventDefault(); goToDialog(); break;
      case "Home": e.preventDefault(); show(0, -1); break;
      case "End": e.preventDefault(); show(frames.length - 1, 1); break;
      case "b": case "B": case ".": e.preventDefault(); toggleBlank("black"); break;
      case "w": case "W": case ",": e.preventDefault(); toggleBlank("white"); break;
      case "s": case "S": e.preventDefault(); toggleNotes(); break;
      case "m": case "M": e.preventDefault(); toggleMode(); break;
      case "f": case "F": e.preventDefault(); toggleFullscreen(); break;
      case "Escape":
        e.preventDefault();
        if (blank) toggleBlank(blank);
        else if (notesOpen) toggleNotes(false);
        else exit();
        break;
      default: break;
    }
  });
  ui.stage.addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    if (!started) { start(); return; }
    const r = ui.stage.getBoundingClientRect();
    if (e.clientX < r.left + r.width * 0.25) prev(); else next();
  });
  ui.start.addEventListener("click", () => start());
  let swipe = null;
  ui.stage.addEventListener("pointerdown", (e) => { if (e.pointerType !== "mouse") swipe = { x: e.clientX, y: e.clientY }; });
  ui.stage.addEventListener("pointerup", (e) => {
    if (!swipe) return;
    const dx = e.clientX - swipe.x; const dy = e.clientY - swipe.y;
    swipe = null;
    if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.3) { e.preventDefault(); if (dx < 0) next(); else prev(); }
  });
  let wheelLock = 0;
  ui.stage.addEventListener("wheel", (e) => {
    if (Date.now() < wheelLock || Math.abs(e.deltaY) < 20) return;
    wheelLock = Date.now() + 450;
    if (e.deltaY > 0) next(); else prev();
  }, { passive: true });
  ui.root.addEventListener("pointermove", () => idle());
  window.addEventListener("resize", () => { fitViewport(); if (mode === "reading") turnPage(idx, 0); });
  document.addEventListener("fullscreenchange", () => { ui.root.classList.toggle("is-fullscreen", !!document.fullscreenElement); setTimeout(fitViewport, 60); });
  window.addEventListener("beforeprint", () => { if (!ui.print.childElementCount) buildPrint(); });
  window.addEventListener("afterprint", () => { if (params.get("print") === "1") setTimeout(() => { location.href = editorUrl; }, 300); });
}

let flashTimer = null;
function flashNumber() {
  let n = ui.root.querySelector(".pr-goto");
  if (!n) { n = el("div", { class: "pr-goto" }); ui.root.append(n); }
  n.textContent = `Go to ${numBuf} - press Enter`;
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => { n.remove(); numBuf = ""; }, 2500);
}

/** G: ask for the slide (section / page) number and jump there. */
async function goToDialog() {
  if (!frames.length) return;
  const noun = kind === "slides" ? "slide" : mode === "reading" ? "page" : "section";
  const last = kind === "slides" ? Math.max(...frames.map((f) => f.no)) : frames.length;
  const current = kind === "slides" ? frames[idx]?.no ?? idx + 1 : idx + 1;
  const value = await promptDialog(`Go to ${noun}`, { label: `${noun[0].toUpperCase()}${noun.slice(1)} number (1-${last})`, value: String(current), type: "number", okLabel: "Go" });
  ui.root.focus({ preventScroll: true });
  const n = Math.trunc(Number(value));
  if (!value || !Number.isFinite(n) || n < 1 || n > last) { if (value) toast(`There is no ${noun} ${value}.`, { level: "warn" }); return; }
  goToNumber(n);
}

function goToNumber(n) {
  ui.root.querySelector(".pr-goto")?.remove();
  if (kind === "slides") {
    const k = frames.findIndex((f) => f.no >= n);
    show(k < 0 ? frames.length - 1 : k, k < idx ? -1 : 1);
  } else show(n - 1, n - 1 < idx ? -1 : 1);
}

function startScreen() {
  const count = kind === "slides" ? `${frames.length} slide${frames.length === 1 ? "" : "s"}` : `${frames.length} ${mode === "reading" ? "pages" : "sections"}`;
  ui.start.replaceChildren(el("div", { class: "pr-start-card" },
    el("div", { class: "pr-start-kicker", text: kind === "slides" ? "Slideshow" : "Document presentation" }),
    el("h1", { class: "pr-start-title", text: content.title || "Untitled" }),
    el("p", { class: "pr-start-sub", text: `${count} · click or press any key to start (fullscreen)` }),
    el("div", { class: "pr-start-keys" }, ...[["→ / Space", "next"], ["← / P", "back"], ["G", "go to"], ["B / W", "black / white"], ["S", "notes"], ...(kind === "doc" ? [["M", "slides ↔ reading"]] : []), ["F", "fullscreen"], ["Esc", "exit"]]
      .map(([k, d]) => el("span", {}, el("kbd", { class: "o-kbd", text: k }), ` ${d}`))),
    el("p", { class: "pr-start-disclaimer", text: "AI-generated content may be inaccurate - check facts before presenting." })));
}

/* ================================================================== boot */
async function boot() {
  try {
    const data = await officeApi.load(fileId);
    content = data.content;
  } catch (e) {
    page.replaceChildren(el("div", { class: "alert alert-error m-6", text: `Could not open this file: ${e.message}` }));
    return;
  }
  build();
  ui.root.querySelector(".pr-title").textContent = content.title || "";
  ui.root.classList.toggle("is-doc", kind === "doc");
  makeFrames();
  let first = 0;
  const startNo = Number(params.get("start") || 0);
  if (startNo > 0 && kind === "slides") { const k = frames.findIndex((f) => f.no >= startNo); first = k < 0 ? 0 : k; }
  if (mode !== "reading") show(first, 1, { animate: false });
  startScreen();
  wire();
  fitViewport();
  updateChrome();
  if (params.get("print") === "1") { started = true; ui.start.remove(); setTimeout(() => printNow(), 300); }
}

boot();
