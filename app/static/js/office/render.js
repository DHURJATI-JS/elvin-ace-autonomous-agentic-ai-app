/*! Elvin Ace - office/render.js: read-only renderers shared by the editors, thumbnails and the slideshow.
    renderElement (canvas elements: text, shapes as SVG, cropped images, charts, tables), applyBackground, renderSlide,
    renderDocBlocks + docSections (documents). Strict CSP: every style is set through the CSSOM. */
import { META, docTheme, fontCss, resolveColor, runsText, slideTheme } from "./common.js";
import { renderChart } from "./charts.js";
import { parasToFragment, runsToFragment } from "./richtext.js";

const NS = "http://www.w3.org/2000/svg";
const ALIGNS = new Set(["left", "center", "right", "justify"]);

function svg(tag, attrs = {}) {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined && v !== false) n.setAttribute(k, String(v));
  return n;
}
const div = (cls) => { const d = document.createElement("div"); if (cls) d.className = cls; return d; };
const num = (v, d = 0) => (Number.isFinite(Number(v)) ? Number(v) : d);

/* ------------------------------------------------------------------ colours */
export function luminance(hex) {
  const m = /^#([0-9a-f]{3,8})$/i.exec(hex || "");
  if (!m) return 1;
  let h = m[1];
  if (h.length <= 4) h = h.slice(0, 3).split("").map((c) => c + c).join("");
  const [r, g, b] = [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
export function contrastText(fill, theme) {
  const c = resolveColor(fill, theme);
  if (!c || !c.startsWith("#")) return theme?.text || "#111827";
  return luminance(c) < 0.42 ? "#ffffff" : "#111827";
}
export function textColor(style, theme, fill = null) {
  if (style?.color) return resolveColor(style.color, theme, "#111827");
  if (fill) return contrastText(fill, theme);
  return style?.font === "heading" ? (theme?.title || "#111827") : (theme?.text || "#374151");
}
const cssUrl = (src) => String(src || "").replace(/["\\\n\r]/g, "");
export const gradientCss = (g, theme) => `linear-gradient(${num(g?.[2], 135)}deg, ${resolveColor(g?.[0], theme, "#7c5cff")}, ${resolveColor(g?.[1], theme, "#22d3ee")})`;

/* ------------------------------------------------------------------ text boxes */
/** The flex box holding paragraphs; `.cv-paras` inside is what becomes contenteditable while editing. */
export function textBox(el, theme, { placeholders = false, bake = false, fill = null, pad = null } = {}) {
  const style = el.style || {};
  const box = div("cv-text");
  box.style.fontSize = `${num(style.fs, 24)}px`;
  box.style.color = textColor(style, theme, fill);
  box.style.fontFamily = fontCss(style.font || "body", theme);
  box.style.lineHeight = String(num(style.lh, 1.25));
  box.style.fontWeight = style.bold && !bake ? "700" : "400";
  box.style.fontStyle = style.italic && !bake ? "italic" : "normal";
  box.style.textAlign = ALIGNS.has(style.align) ? style.align : "left";
  box.style.justifyContent = { top: "flex-start", middle: "center", bottom: "flex-end" }[style.valign || (el.type === "shape" ? "middle" : "top")] || "flex-start";
  box.style.padding = `${num(pad ?? style.pad, el.type === "shape" ? 12 : 8)}px`;
  if (style.fill && el.type === "text") box.style.backgroundColor = resolveColor(style.fill, theme);
  if (style.shadow) box.classList.add("cv-shadow");
  const paras = div("cv-paras");
  const hasText = (el.paras || []).some((p) => (p.runs || []).some((r) => r.t));
  if (hasText || (bake && el.paras?.length)) paras.append(parasToFragment(el.paras, style, theme, { bake }));
  else if (bake) paras.append(parasToFragment([{ runs: [] }], style, theme, { bake }));
  else if (placeholders && el.ph) {
    const ph = div("cv-ph");
    ph.textContent = el.ph;
    paras.append(ph);
  }
  box.append(paras);
  return box;
}

/* ------------------------------------------------------------------ shapes */
const UNIT = {
  triangle: [[0.5, 0], [1, 1], [0, 1]],
  diamond: [[0.5, 0], [1, 0.5], [0.5, 1], [0, 0.5]],
  hexagon: [[0.25, 0], [0.75, 0], [1, 0.5], [0.75, 1], [0.25, 1], [0, 0.5]],
  blockArrow: [[0, 0.3], [0.62, 0.3], [0.62, 0], [1, 0.5], [0.62, 1], [0.62, 0.7], [0, 0.7]],
  chevron: [[0, 0], [0.72, 0], [1, 0.5], [0.72, 1], [0, 1], [0.28, 0.5]],
};
function polar(n, inner = null) {
  const pts = [];
  const count = inner ? n * 2 : n;
  for (let k = 0; k < count; k += 1) {
    const r = inner && k % 2 ? inner : 1;
    const a = ((-90 + (360 / count) * k) * Math.PI) / 180;
    pts.push([Math.cos(a) * r, Math.sin(a) * r]);
  }
  const xs = pts.map((p) => p[0]); const ys = pts.map((p) => p[1]);
  const x0 = Math.min(...xs); const y0 = Math.min(...ys); const w = Math.max(...xs) - x0; const h = Math.max(...ys) - y0;
  return pts.map(([x, y]) => [(x - x0) / w, (y - y0) / h]);
}
UNIT.pentagon = polar(5);
UNIT.star = polar(5, 0.4);

function pathFor(points, w, h, inset) {
  const W = Math.max(0, w - 2 * inset); const H = Math.max(0, h - 2 * inset);
  return points.map(([x, y], i) => `${i ? "L" : "M"}${(inset + x * W).toFixed(2)},${(inset + y * H).toFixed(2)}`).join(" ") + " Z";
}

/** Inline SVG of a shape element (geometry in the element's own px box). */
export function shapeSvg(el, theme) {
  const w = Math.max(1, num(el.w, 1)); const h = Math.max(1, num(el.h, 1));
  const sw = Math.max(0, num(el.sw, 0));
  const line = el.shape === "line" || el.shape === "arrow";
  const stroke = resolveColor(el.stroke, theme) || (line ? resolveColor(el.fill, theme) || theme?.text || "#374151" : null);
  const fill = line ? "none" : resolveColor(el.fill, theme) || "none";
  const root = svg("svg", { class: "cv-svg", viewBox: `0 0 ${w} ${h}`, width: "100%", height: "100%", preserveAspectRatio: "none", overflow: "visible", "aria-hidden": "true" });
  const g = svg("g");
  if (el.flipH || el.flipV) g.setAttribute("transform", `translate(${el.flipH ? w : 0},${el.flipV ? h : 0}) scale(${el.flipH ? -1 : 1},${el.flipV ? -1 : 1})`);
  const strokeW = line ? Math.max(1, sw || 3) : sw;
  const paint = { fill, stroke: stroke && strokeW ? stroke : "none", "stroke-width": strokeW || null, "stroke-linejoin": "round", "stroke-linecap": "round" };
  if (el.dash === "dash") paint["stroke-dasharray"] = `${strokeW * 3} ${strokeW * 2}`;
  else if (el.dash === "dot") paint["stroke-dasharray"] = `0.1 ${strokeW * 2}`;
  const inset = paint.stroke === "none" ? 0 : strokeW / 2;
  let shape;
  switch (el.shape) {
    case "rect":
      shape = svg("rect", { x: inset, y: inset, width: Math.max(0, w - 2 * inset), height: Math.max(0, h - 2 * inset), ...paint });
      break;
    case "roundRect": {
      const r = Math.min(num(el.radius, 18), (w - 2 * inset) / 2, (h - 2 * inset) / 2);
      shape = svg("rect", { x: inset, y: inset, width: Math.max(0, w - 2 * inset), height: Math.max(0, h - 2 * inset), rx: Math.max(0, r), ry: Math.max(0, r), ...paint });
      break;
    }
    case "ellipse":
      shape = svg("ellipse", { cx: w / 2, cy: h / 2, rx: Math.max(0, w / 2 - inset), ry: Math.max(0, h / 2 - inset), ...paint });
      break;
    case "line": case "arrow": {
      const y = h / 2;
      const head = el.shape === "arrow" ? Math.max(10, strokeW * 3.4) : 0;
      shape = svg("g");
      shape.append(svg("line", { x1: 0, y1: y, x2: Math.max(0, w - head * 0.75), y2: y, ...paint }));
      if (head) {
        shape.append(svg("path", { d: `M${w},${y} L${w - head},${y - head * 0.58} L${w - head},${y + head * 0.58} Z`, fill: paint.stroke === "none" ? (theme?.text || "#374151") : paint.stroke, stroke: "none" }));
      }
      break;
    }
    default: {
      const pts = UNIT[el.shape] || UNIT.diamond;
      shape = svg("path", { d: pathFor(pts, w, h, inset), ...paint });
    }
  }
  g.append(shape);
  root.append(g);
  return root;
}

/* ------------------------------------------------------------------ images & charts */
export function imageBox(el, { eager = false } = {}) {
  const wrap = div("cv-img");
  if (el.radius) wrap.style.borderRadius = `${num(el.radius)}px`;
  if (el.flipH || el.flipV) wrap.style.transform = `scale(${el.flipH ? -1 : 1}, ${el.flipV ? -1 : 1})`;
  const img = document.createElement("img");
  img.alt = el.alt || "";
  img.draggable = false;
  img.decoding = "async";
  if (!eager) img.loading = "lazy";
  img.src = el.src || "";
  applyCrop(img, el.crop);
  wrap.append(img);
  return wrap;
}

/** Position an <img> inside its overflow-hidden box so only the crop region (fractions l/t/r/b) shows. */
export function applyCrop(img, crop) {
  const c = crop || {};
  const l = num(c.l); const t = num(c.t); const r = num(c.r); const b = num(c.b);
  const fw = Math.max(0.05, 1 - l - r); const fh = Math.max(0.05, 1 - t - b);
  img.style.position = "absolute";
  img.style.maxWidth = "none";
  img.style.width = `${100 / fw}%`;
  img.style.height = `${100 / fh}%`;
  img.style.left = `${(-l / fw) * 100}%`;
  img.style.top = `${(-t / fh) * 100}%`;
}

export function chartBox(el, theme, { charts = true, animate = false } = {}) {
  const box = div("cv-chart");
  if (!charts) {
    box.classList.add("is-placeholder");
    const t = div("cv-chart-ph");
    t.textContent = el.chart?.title || "Chart";
    box.append(t);
    return box;
  }
  const canvas = document.createElement("canvas");
  canvas.setAttribute("aria-label", el.chart?.title || "Chart");
  box.append(canvas);
  let tries = 0;
  const draw = () => {
    if (!box.isConnected) { if ((tries += 1) < 120) requestAnimationFrame(draw); return; }
    try { renderChart(canvas, el.chart || {}, { theme, animate }); } catch (e) { console.warn("chart", e); }
  };
  requestAnimationFrame(draw);
  return box;
}

/* ------------------------------------------------------------------ tables */
/** A table element: header row in the theme accent (or "fill"), optional banded rows, grid lines ("stroke"),
    cells with rich-text runs. Cells carry data-r / data-c (the canvas editor makes them editable). */
export function tableBox(el, theme) {
  const wrap = div("cv-table");
  const table = document.createElement("table");
  table.className = "cv-tbl";
  const style = el.style || {};
  table.style.fontSize = `${num(style.fs, 20)}px`;
  table.style.fontFamily = fontCss(style.font || "body", theme);
  table.style.color = resolveColor(style.color, theme) || theme?.text || "#374151";
  if (style.bold) table.style.fontWeight = "700";
  if (style.italic) table.style.fontStyle = "italic";
  const rows = (el.rows || []).filter((r) => Array.isArray(r) && r.length);
  const cols = Math.max(1, ...rows.map((r) => r.length));
  const widths = Array.isArray(el.widths) && el.widths.length === cols ? el.widths.map((w) => Math.max(0, num(w))) : null;
  const total = widths ? widths.reduce((a, b) => a + b, 0) : 0;
  if (widths && total > 0) {
    const cg = document.createElement("colgroup");
    for (const w of widths) { const col = document.createElement("col"); col.style.width = `${((w / total) * 100).toFixed(3)}%`; cg.append(col); }
    table.append(cg);
  }
  const head = resolveColor(el.fill || "@accent1", theme, "#7c5cff");
  const grid = resolveColor(el.stroke, theme) || "rgba(127, 127, 127, 0.45)";
  const body = document.createElement("tbody");
  rows.forEach((row, ri) => {
    const tr = document.createElement("tr");
    tr.style.height = `${(100 / rows.length).toFixed(4)}%`;
    const isHead = !!el.header && ri === 0;
    for (let ci = 0; ci < cols; ci += 1) {
      const cell = row[ci] || { runs: [] };
      const td = document.createElement(isHead ? "th" : "td");
      td.dataset.r = String(ri);
      td.dataset.c = String(ci);
      td.style.borderColor = grid;
      const frag = runsToFragment(cell.runs, { theme });
      if (frag.childNodes.length) td.append(frag); else td.append(document.createElement("br"));
      if (cell.bg) td.style.backgroundColor = resolveColor(cell.bg, theme, cell.bg);
      else if (isHead) { td.style.backgroundColor = head; td.style.color = contrastText(head, theme); } else if (el.banded && ri % 2 === (el.header ? 1 : 0)) {
        td.style.backgroundColor = `color-mix(in srgb, ${head} 16%, transparent)`;
      }
      td.style.textAlign = ALIGNS.has(cell.align) ? cell.align : (isHead ? "center" : "left");
      tr.append(td);
    }
    body.append(tr);
  });
  table.append(body);
  wrap.append(table);
  return wrap;
}

/* ------------------------------------------------------------------ elements */
/** One canvas element, absolutely positioned in slide/drawing px. */
export function renderElement(el, { theme = null, placeholders = false, charts = true, animate = false, bake = false, eager = false } = {}) {
  const node = div(`cv-el cv-${el.type}`);
  node.dataset.id = el.id;
  node.style.left = `${num(el.x)}px`;
  node.style.top = `${num(el.y)}px`;
  node.style.width = `${Math.max(0, num(el.w))}px`;
  node.style.height = `${Math.max(0, num(el.h))}px`;
  if (num(el.rot)) node.style.transform = `rotate(${num(el.rot)}deg)`;
  if (el.op !== undefined && el.op !== null && Number(el.op) !== 1) node.style.opacity = String(Math.max(0, Math.min(1, Number(el.op))));
  if (el.lock) node.dataset.locked = "1";
  if (el.role) node.dataset.role = el.role;
  switch (el.type) {
    case "text":
      node.append(textBox(el, theme, { placeholders, bake }));
      break;
    case "shape": {
      if (el.shape === "line" || el.shape === "arrow") node.classList.add("cv-line");
      node.append(shapeSvg(el, theme));
      const hasText = (el.paras || []).some((p) => (p.runs || []).some((r) => r.t));
      if (hasText || bake || (placeholders && el.ph && el.shape !== "line" && el.shape !== "arrow")) {
        node.append(textBox(el, theme, { placeholders, bake, fill: el.fill }));
      }
      break;
    }
    case "image":
      node.append(imageBox(el, { eager }));
      break;
    case "chart":
      node.append(chartBox(el, theme, { charts, animate }));
      break;
    case "table":
      node.append(tableBox(el, theme));
      break;
    default:
      break;
  }
  return node;
}

/* ------------------------------------------------------------------ slides */
/** Slide background (slide bg over the theme bg): colour, gradient [c1, c2, angle], image (cover) + dim. */
export function applyBackground(node, bg = {}, theme = null) {
  for (const n of [...node.children]) if (n.classList.contains("cv-bg-img") || n.classList.contains("cv-bg-dim")) n.remove();
  const s = bg || {};
  const tb = theme?.bg || {};
  node.style.background = "";
  if (s.gradient) node.style.background = gradientCss(s.gradient, theme);
  else if (s.color) node.style.background = resolveColor(s.color, theme, "#ffffff");
  else if (tb.gradient) node.style.background = gradientCss(tb.gradient, theme);
  else node.style.background = resolveColor(tb.color, theme, theme?.paper || "#ffffff");
  if (s.image) {
    const img = div("cv-bg-img");
    img.style.backgroundImage = `url("${cssUrl(s.image)}")`;
    node.append(img);
    if (num(s.dim) > 0) {
      const dim = div("cv-bg-dim");
      dim.style.backgroundColor = `rgba(0,0,0,${Math.min(0.9, num(s.dim))})`;
      node.append(dim);
    }
  }
}

/** The unscaled slide (deck w x h px): background layer + elements. */
export function slideNode(slide, deck, { placeholders = false, charts = true, animate = false, eager = false } = {}) {
  const W = num(deck?.w, 1280); const H = num(deck?.h, 720);
  const theme = slideTheme(deck?.theme);
  const inner = div("sl-slide");
  inner.style.width = `${W}px`;
  inner.style.height = `${H}px`;
  const bg = div("cv-bg");
  applyBackground(bg, slide?.bg, theme);
  inner.append(bg);
  for (const el of slide?.elements || []) inner.append(renderElement(el, { theme, placeholders, charts, animate, eager }));
  return inner;
}

/** A slide scaled into a frame `width` px wide (thumbnails, previews). */
export function renderSlide(slide, deck, { width = 240, placeholders = false, charts = true, animate = false } = {}) {
  const W = num(deck?.w, 1280); const H = num(deck?.h, 720);
  const frame = div("sl-frame");
  frame.style.width = `${width}px`;
  frame.style.height = `${Math.round((width * H) / W)}px`;
  const inner = slideNode(slide, deck, { placeholders, charts, animate });
  inner.style.transform = `scale(${width / W})`;
  frame.append(inner);
  return frame;
}

/* ------------------------------------------------------------------ documents */
export function docContentWidth(doc) {
  const size = META.page_sizes?.[doc?.page?.size || "A4"] || [794, 1123];
  return size[0] - 2 * num(doc?.page?.margin, 72);
}

/** CSS variables for read-only document blocks (fonts/colours of the document theme). */
export function applyDocTheme(node, doc, theme = null) {
  const th = theme || docTheme(doc?.theme);
  node.style.setProperty("--rd-heading-font", fontCss("heading", th));
  node.style.setProperty("--rd-body-font", fontCss("body", th));
  node.style.setProperty("--rd-title", th.title || "#111827");
  node.style.setProperty("--rd-text", th.text || "#1f2937");
  node.style.setProperty("--rd-accent", th.accent?.[0] || "#7c5cff");
  node.style.setProperty("--rd-paper", resolveColor(doc?.bg?.color, th, th.paper || "#ffffff"));
  return th;
}

function runsInto(node, runs, theme) {
  const frag = runsToFragment(runs, { theme });
  if (frag.childNodes.length) node.append(frag); else node.append(document.createElement("br"));
  return node;
}

function listNode(b, theme) {
  const tag = b.ordered ? "ol" : "ul";
  const root = document.createElement(tag);
  root.className = "rd-list";
  const stack = [root];
  let lastLi = null;
  for (const item of b.items || []) {
    const lvl = Math.max(0, Math.min(4, num(item.level)));
    while (stack.length - 1 < lvl && lastLi) {
      const nested = document.createElement(tag);
      nested.className = "rd-list";
      lastLi.append(nested);
      stack.push(nested);
    }
    while (stack.length - 1 > lvl) stack.pop();
    const li = runsInto(document.createElement("li"), item.runs, theme);
    stack[stack.length - 1].append(li);
    lastLi = li;
  }
  return root;
}

function tableNode(b, theme) {
  const table = document.createElement("table");
  table.className = "rd-table";
  const rows = b.rows || [];
  const cols = Math.max(0, ...rows.map((r) => r.length));
  if (Array.isArray(b.widths) && b.widths.length) {
    const cg = document.createElement("colgroup");
    for (let c = 0; c < cols; c += 1) {
      const col = document.createElement("col");
      const w = num(b.widths[c], 0);
      if (w > 0) col.style.width = `${(w * 100).toFixed(2)}%`;
      cg.append(col);
    }
    table.append(cg);
  }
  const body = document.createElement("tbody");
  rows.forEach((row, ri) => {
    const tr = document.createElement("tr");
    for (const cell of row) {
      const td = document.createElement(b.header && ri === 0 ? "th" : "td");
      runsInto(td, cell.runs, theme);
      if (cell.bg) td.style.backgroundColor = resolveColor(cell.bg, theme);
      if (ALIGNS.has(cell.align)) td.style.textAlign = cell.align;
      tr.append(td);
    }
    body.append(tr);
  });
  table.append(body);
  return table;
}

function figureNode(b) {
  const fig = document.createElement("figure");
  fig.className = "rd-figure";
  fig.dataset.align = ALIGNS.has(b.align) ? b.align : "center";
  const box = div("rd-img-box");
  const w = Math.max(8, num(b.w, 400)); const h = Math.max(8, num(b.h, 300));
  box.style.width = `${w}px`;
  box.style.aspectRatio = `${w} / ${h}`;
  if (num(b.rot)) box.style.transform = `rotate(${num(b.rot)}deg)`;
  const img = document.createElement("img");
  img.src = b.src || "";
  img.alt = b.alt || b.caption || "";
  img.draggable = false;
  applyCrop(img, b.crop);
  box.append(img);
  fig.append(box);
  if (b.caption) {
    const cap = document.createElement("figcaption");
    cap.textContent = b.caption;
    fig.append(cap);
  }
  return fig;
}

/** One read-only document block. */
export function renderDocBlock(b, theme, { contentWidth = 650 } = {}) {
  switch (b.type) {
    case "heading": {
      const lvl = Math.max(1, Math.min(3, num(b.level, 1)));
      const hEl = runsInto(document.createElement(`h${lvl}`), b.runs, theme);
      hEl.className = `rd-h rd-h${lvl}`;
      if (ALIGNS.has(b.align)) hEl.style.textAlign = b.align;
      return hEl;
    }
    case "paragraph": {
      const p = runsInto(document.createElement("p"), b.runs, theme);
      p.className = "rd-p";
      if (ALIGNS.has(b.align)) p.style.textAlign = b.align;
      if (num(b.indent)) p.style.marginLeft = `${num(b.indent) * 24}px`;
      return p;
    }
    case "list":
      return listNode(b, theme);
    case "quote": {
      const q = runsInto(document.createElement("blockquote"), b.runs, theme);
      q.className = "rd-quote";
      return q;
    }
    case "table": {
      const wrap = div("rd-table-wrap");
      wrap.append(tableNode(b, theme));
      return wrap;
    }
    case "image":
      return figureNode(b);
    case "drawing": {
      const box = div("rd-drawing");
      box.style.width = `${contentWidth}px`;
      box.style.height = `${Math.max(20, num(b.h, 200))}px`;
      for (const el of b.elements || []) box.append(renderElement(el, { theme, charts: true }));
      return box;
    }
    case "pagebreak":
      return div("rd-pagebreak");
    case "divider": {
      const hr = document.createElement("hr");
      hr.className = "rd-hr";
      return hr;
    }
    default:
      return div("rd-unknown");
  }
}

/** Read-only document blocks (all of them, or `blocks`). Wrap them in an element with applyDocTheme(). */
export function renderDocBlocks(doc, { theme = null, blocks = null } = {}) {
  const th = theme || docTheme(doc?.theme);
  const contentWidth = docContentWidth(doc);
  const frag = document.createDocumentFragment();
  for (const b of blocks || doc?.blocks || []) frag.append(renderDocBlock(b, th, { contentWidth }));
  return frag;
}

/** Split a document into sections at headings of level 1-2 (content before the first heading = intro). */
export function docSections(doc) {
  const sections = [];
  let cur = { title: doc?.title || "Untitled", level: 0, intro: true, blocks: [] };
  for (const b of doc?.blocks || []) {
    if (b.type === "heading" && num(b.level, 1) <= 2) {
      if (cur.blocks.length || !cur.intro) sections.push(cur);
      cur = { title: runsText(b.runs) || "Untitled section", level: num(b.level, 1), heading: b, intro: false, blocks: [] };
    } else cur.blocks.push(b);
  }
  if (cur.blocks.length || !cur.intro || !sections.length) sections.push(cur);
  return sections;
}
