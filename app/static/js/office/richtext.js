/*! Elvin Ace - office/richtext.js: rich text runs <-> DOM for slides, drawings and documents.
    Runs: { t, b, i, u, s, c, bg, sz, f, href }. Bold/italic/underline/strike are rendered as <b>/<i>/<u>/<s> tags so the
    browser's editing commands can toggle them without style attributes (the strict CSP blocks style="" attributes);
    colour, highlight, size and font are spans styled through the CSSOM (with data-* keeping theme tokens/font keys). */
import { fontCss, resolveColor } from "./common.js";

const SAFE_HREF = /^(https?:\/\/|mailto:|\/(?!\/))[^\s"'<>\\]*$/i;
export const safeHref = (h) => (typeof h === "string" && SAFE_HREF.test(h.trim()) ? h.trim() : null);

/** <font size="1..7"> -> px (what execCommand("fontSize") would produce). */
export const FONT_SIZE_PX = { 1: 10, 2: 13, 3: 16, 4: 18, 5: 24, 6: 32, 7: 48 };
const BLOCK_TAGS = new Set(["DIV", "P", "LI", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "PRE", "UL", "OL"]);
const ALIGNS = new Set(["left", "center", "right", "justify"]);

/* ------------------------------------------------------------------ colours */
export function normColor(value) {
  if (!value) return null;
  const v = String(value).trim().toLowerCase();
  if (!v || v === "transparent" || v === "initial" || v === "inherit") return null;
  if (v.startsWith("#")) return v;
  const m = /^rgba?\(\s*(\d+)[,\s]+(\d+)[,\s]+(\d+)(?:[,\s/]+([\d.]+%?))?\s*\)$/.exec(v);
  if (!m) return null;
  let a = m[4] === undefined ? 1 : m[4].endsWith("%") ? parseFloat(m[4]) / 100 : parseFloat(m[4]);
  if (a === 0) return null;
  const hex = [m[1], m[2], m[3]].map((n) => Math.max(0, Math.min(255, Number(n))).toString(16).padStart(2, "0")).join("");
  if (a < 1) { a = Math.round(a * 255); return `#${hex}${a.toString(16).padStart(2, "0")}`; }
  return `#${hex}`;
}

/* ------------------------------------------------------------------ runs -> DOM */
function textWithBreaks(text) {
  const frag = document.createDocumentFragment();
  String(text).split("\n").forEach((part, i) => {
    if (i) frag.append(document.createElement("br"));
    if (part) frag.append(document.createTextNode(part));
  });
  return frag;
}

/** One run as DOM. `bake` = { b, i } forces bold/italic tags (used while editing text whose box style is bold). */
export function runNode(run, { theme = null, bake = null } = {}) {
  let node = textWithBreaks(run.t ?? "");
  const wrap = (tag) => { const e = document.createElement(tag); e.append(node); node = e; return e; };
  if (run.s) wrap("s");
  if (run.u) wrap("u");
  if (run.i ?? bake?.i) wrap("i");
  if (run.b ?? bake?.b) wrap("b");
  if (run.c || run.bg || run.sz || run.f) {
    const span = wrap("span");
    if (run.c) { span.style.color = resolveColor(run.c, theme, run.c); span.dataset.c = run.c; }
    if (run.bg) { span.style.backgroundColor = resolveColor(run.bg, theme, run.bg); span.dataset.bg = run.bg; }
    if (run.sz) { span.style.fontSize = `${run.sz}px`; span.dataset.sz = String(run.sz); }
    if (run.f) { span.style.fontFamily = fontCss(run.f, theme); span.dataset.f = run.f; }
  }
  const href = safeHref(run.href);
  if (href) {
    const a = wrap("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
  }
  return node;
}

export function runsToFragment(runs, { theme = null, bake = null } = {}) {
  const frag = document.createDocumentFragment();
  for (const r of runs || []) if (r && r.t) frag.append(runNode(r, { theme, bake }));
  return frag;
}

/** Paragraphs of a text box: <div class="cv-p" data-bullet data-level> with runs; empty ones keep a <br>. */
export function parasToFragment(paras, style = {}, theme = null, { bake = false } = {}) {
  const frag = document.createDocumentFragment();
  const bk = bake ? { b: !!style?.bold, i: !!style?.italic } : null;
  for (const p of paras || []) {
    const div = document.createElement("div");
    div.className = "cv-p";
    if (p.bullet) div.dataset.bullet = p.bullet === "num" ? "num" : "1";
    if (p.level) div.dataset.level = String(p.level);
    if (p.align && ALIGNS.has(p.align)) { div.dataset.align = p.align; div.style.textAlign = p.align; }
    const content = runsToFragment(p.runs, { theme, bake: bk });
    if (content.childNodes.length) div.append(content); else div.append(document.createElement("br"));
    frag.append(div);
  }
  return frag;
}

/* ------------------------------------------------------------------ DOM -> runs */
function formatOf(node, root) {
  const f = {};
  for (let e = node.nodeType === 1 ? node : node.parentElement; e && e !== root; e = e.parentElement) {
    const tag = e.tagName;
    if (tag === "B" || tag === "STRONG") f.b ??= true;
    else if (tag === "I" || tag === "EM") f.i ??= true;
    else if (tag === "U" || tag === "INS") f.u ??= true;
    else if (tag === "S" || tag === "STRIKE" || tag === "DEL") f.s ??= true;
    else if (tag === "A") { const h = safeHref(e.getAttribute("href")); if (h) f.href ??= h; } else if (tag === "FONT") {
      if (e.getAttribute("color")) f.c ??= normColor(e.getAttribute("color"));
      const sz = e.getAttribute("size");
      if (sz && FONT_SIZE_PX[sz]) f.sz ??= FONT_SIZE_PX[sz];
    }
    const st = e.style;
    if (st && st.length) {
      if (st.fontWeight) f.b ??= st.fontWeight === "bold" || st.fontWeight === "bolder" || Number(st.fontWeight) >= 600;
      if (st.fontStyle) f.i ??= st.fontStyle === "italic" || st.fontStyle === "oblique";
      const deco = st.textDecorationLine || st.textDecoration || "";
      if (deco) {
        if (deco.includes("underline")) f.u ??= true;
        if (deco.includes("line-through")) f.s ??= true;
      }
      if (st.color) f.c ??= e.dataset?.c || normColor(st.color);
      if (st.backgroundColor) f.bg ??= e.dataset?.bg || normColor(st.backgroundColor);
      if (st.fontSize) f.sz ??= e.dataset?.sz ? Number(e.dataset.sz) : (parseFloat(st.fontSize) || null);
      if (st.fontFamily && e.dataset?.f) f.f ??= e.dataset.f;
    }
  }
  return f;
}

const FMT_KEYS = ["b", "i", "u", "s", "c", "bg", "sz", "f", "href"];
const sameFmt = (a, b) => FMT_KEYS.every((k) => (a[k] ?? null) === (b[k] ?? null));
function cleanRun(r) {
  const out = { t: r.t };
  for (const k of FMT_KEYS) {
    const v = r[k];
    if (v === undefined || v === null || v === false || v === "") continue;
    if (k === "sz") { const n = Math.round(Number(v) * 10) / 10; if (Number.isFinite(n) && n >= 4 && n <= 400) out.sz = n; continue; }
    out[k] = v;
  }
  return out;
}

function isTrailingBr(br, root) {
  let n = br;
  while (n && n !== root) {
    let sib = n.nextSibling;
    while (sib && sib.nodeType === 3 && !sib.nodeValue) sib = sib.nextSibling;
    if (sib) return false;
    n = n.parentNode;
  }
  return true;
}

/** Runs of one paragraph-like node (formatting from tags + CSSOM styles between the text and `root`). */
export function readRuns(root) {
  const runs = [];
  const push = (t, fmt) => {
    if (!t) return;
    const last = runs[runs.length - 1];
    if (last && sameFmt(last, fmt)) last.t += t;
    else runs.push({ ...fmt, t });
  };
  const walk = (n) => {
    for (const c of n.childNodes) {
      if (c.nodeType === 3) push(c.nodeValue.replace(/ /g, " ").replace(/​/g, ""), formatOf(c, root));
      else if (c.nodeType === 1) {
        if (c.tagName === "BR") { if (!isTrailingBr(c, root)) push("\n", formatOf(c, root)); } else if (c.classList?.contains("cv-ph")) continue;
        else walk(c);
      }
    }
  };
  walk(root);
  return runs.map(cleanRun).filter((r) => r.t);
}

function paraFromBlock(node) {
  const p = { runs: readRuns(node) };
  const align = node.dataset?.align || node.style?.textAlign;
  if (align && ALIGNS.has(align)) p.align = align;
  const bullet = node.dataset?.bullet;
  if (bullet) p.bullet = bullet === "num" ? "num" : true;
  const level = Number(node.dataset?.level || 0);
  if (level > 0) p.level = Math.min(4, Math.round(level));
  return p;
}

/** Paragraphs of a contenteditable text box (block children; loose inline content becomes its own paragraph). */
export function readParas(container) {
  const paras = [];
  let loose = null;
  const flushLoose = () => {
    if (loose) { paras.push(paraFromBlock(loose)); loose = null; }
  };
  const visit = (parent) => {
    for (const child of [...parent.childNodes]) {
      if (child.nodeType === 1 && child.classList?.contains("cv-ph")) continue;
      if (child.nodeType === 1 && BLOCK_TAGS.has(child.tagName)) {
        flushLoose();
        const hasBlockKids = [...child.children].some((k) => BLOCK_TAGS.has(k.tagName));
        if (hasBlockKids) visit(child);
        else paras.push(paraFromBlock(child));
      } else {
        if (child.nodeType === 3 && !child.nodeValue.trim() && !loose) continue;
        if (!loose) loose = document.createElement("div");
        loose.append(child.cloneNode(true));
      }
    }
  };
  visit(container);
  flushLoose();
  // drop one trailing empty paragraph the browser may leave behind, but keep at least one paragraph
  while (paras.length > 1 && !paras[paras.length - 1].runs.length && !paras[paras.length - 1].bullet) paras.pop();
  return paras;
}

/* ------------------------------------------------------------------ editing commands */
export function editableRoot(node = null) {
  const sel = window.getSelection();
  let n = node || sel?.anchorNode || null;
  if (n && n.nodeType === 3) n = n.parentElement;
  while (n && n !== document.body) {
    if (n.isContentEditable && (!n.parentElement || !n.parentElement.isContentEditable)) return n;
    n = n.parentElement;
  }
  return null;
}

function cmd(name, value = null) {
  try { return document.execCommand(name, false, value); } catch { return false; }
}

function selectNodeContents(node) {
  const sel = window.getSelection();
  const r = document.createRange();
  r.selectNodeContents(node);
  sel.removeAllRanges();
  sel.addRange(r);
}

/** Paragraph elements (direct block children of the editable root) touched by the selection. */
export function selectedParas(root) {
  const sel = window.getSelection();
  if (!root || !sel || !sel.rangeCount) return [];
  const range = sel.getRangeAt(0);
  const out = [...root.children].filter((child) => BLOCK_TAGS.has(child.tagName) && range.intersectsNode(child));
  if (!out.length) {
    let n = range.startContainer.nodeType === 3 ? range.startContainer.parentElement : range.startContainer;
    while (n && n.parentElement !== root) n = n.parentElement;
    if (n && n !== root) out.push(n);
  }
  return out;
}

/** Wrap the selection in spans styled via the CSSOM (marker trick: fontName creates <font face=marker> nodes). */
function wrapStyled(root, apply, { props = [], data = [], attrs = [] } = {}) {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount) return false;
  if (sel.isCollapsed) {
    const paras = selectedParas(root);
    if (paras.length) selectNodeContents(paras[0]); else selectNodeContents(root);
  }
  const marker = `elvin-mark-${Math.random().toString(36).slice(2, 10)}`;
  cmd("styleWithCSS", false);
  cmd("fontName", marker);
  const fonts = [...root.querySelectorAll("font")].filter((f) => f.getAttribute("face") === marker);
  if (!fonts.length) return false;
  const spans = [];
  for (const f of fonts) {
    const span = document.createElement("span");
    while (f.firstChild) span.append(f.firstChild);
    for (const d of span.querySelectorAll("*")) {
      for (const p of props) if (d.style) d.style[p] = "";
      for (const k of data) if (d.dataset) delete d.dataset[k];
      for (const a of attrs) if (d.tagName === "FONT") d.removeAttribute(a);
    }
    apply(span);
    f.replaceWith(span);
    spans.push(span);
  }
  for (const s of root.querySelectorAll("span")) if (!s.textContent && !s.querySelector("br")) s.remove();
  const r = document.createRange();
  r.setStartBefore(spans[0]);
  r.setEndAfter(spans[spans.length - 1]);
  sel.removeAllRanges();
  sel.addRange(r);
  root.dispatchEvent(new Event("input", { bubbles: true }));
  return true;
}

/**
 * Inline formatting inside the focused contenteditable. cmd: bold | italic | underline | strikeThrough | color |
 * highlight | size (px) | font (font key) | link (href) | unlink | clear. Theme tokens (@accent1...) are kept.
 */
export function format(command, value = null, { theme = null } = {}) {
  const root = editableRoot();
  if (!root) return false;
  cmd("styleWithCSS", false);
  switch (command) {
    case "bold": case "italic": case "underline": case "strikeThrough":
      return cmd(command);
    case "color":
      return wrapStyled(root, (s) => { if (value) { s.style.color = resolveColor(value, theme, value); s.dataset.c = value; } }, { props: ["color"], data: ["c"], attrs: ["color"] });
    case "highlight":
      return wrapStyled(root, (s) => { if (value) { s.style.backgroundColor = resolveColor(value, theme, value); s.dataset.bg = value; } }, { props: ["backgroundColor"], data: ["bg"] });
    case "size":
      return wrapStyled(root, (s) => { if (value) { s.style.fontSize = `${Number(value)}px`; s.dataset.sz = String(Number(value)); } }, { props: ["fontSize"], data: ["sz"], attrs: ["size"] });
    case "font":
      return wrapStyled(root, (s) => { if (value) { s.style.fontFamily = fontCss(value, theme); s.dataset.f = value; } }, { props: ["fontFamily"], data: ["f"], attrs: ["face"] });
    case "link": {
      const href = safeHref(value);
      if (!href) return false;
      const ok = cmd("createLink", href);
      for (const a of root.querySelectorAll("a")) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
      return ok;
    }
    case "unlink":
      return cmd("unlink");
    case "clear": {
      cmd("removeFormat");
      cmd("unlink");
      return wrapStyled(root, () => {}, { props: ["color", "backgroundColor", "fontSize", "fontFamily", "fontWeight", "fontStyle", "textDecoration"], data: ["c", "bg", "sz", "f"], attrs: ["color", "size", "face"] });
    }
    default:
      return false;
  }
}

const qstate = (name) => { try { return document.queryCommandState(name); } catch { return false; } };

/** Formatting at the caret / selection (for toolbar states). */
export function currentFormat() {
  const out = { b: qstate("bold"), i: qstate("italic"), u: qstate("underline"), s: qstate("strikeThrough"), color: null, size: null };
  const sel = window.getSelection();
  let n = sel?.anchorNode || null;
  if (n && n.nodeType === 3) n = n.parentElement;
  if (n && n instanceof Element) {
    const cs = getComputedStyle(n);
    out.size = Math.round(parseFloat(cs.fontSize)) || null;
    out.color = normColor(cs.color);
  }
  return out;
}

/** Paste as plain text (keeps the document free of foreign markup and style attributes). */
export function pastePlain(e) {
  const text = e.clipboardData?.getData("text/plain");
  if (text === undefined || text === null) return;
  e.preventDefault();
  cmd("insertText", text.replace(/\r\n?/g, "\n"));
}
