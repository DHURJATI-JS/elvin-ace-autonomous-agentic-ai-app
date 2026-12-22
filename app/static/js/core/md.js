/*! Elvin Ace - md.js: small, safe Markdown renderer. Input is HTML-escaped FIRST; only whitelisted
    formatting is produced and links must be http(s)/mailto/relative. Model output can never inject HTML.
    Option { headingIds: true, idPrefix: "" } (the Docs page): h1-h4 get GitHub-style ids from slugify() - only
    letters, digits, "-" and "_" - de-duplicated per document ("x", "x-1"...). app/services/docs_index.py computes
    the same anchors for search hits. Without options the output is exactly what it always was (the chat uses it). */
import { escapeHtml } from "./ui.js";

const ENTITIES = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'" };
const unescapeHtml = (s) => s.replace(/&(?:amp|lt|gt|quot|#39);/g, (m) => ENTITIES[m]);

/** Anchor of a heading's Markdown source: "1. Request + security model" -> "1-request--security-model".
    Mirrors slugify() in app/services/docs_index.py - keep both in step (tests/test_help_docs_md.py). */
export function slugify(raw) {
  const codes = [];
  let s = String(raw ?? "").replace(/\u0000/g, "")
    .replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; })
    .replace(/\[([^\]\n]{1,200})\]\(([^)\s]{1,800})\)/g, "$1")
    .replace(/(^|[^A-Za-z0-9_/*])__([^_\n]+)__(?![A-Za-z0-9_])/g, "$1$2")
    .replace(/(^|[^A-Za-z0-9_/*])_([^_\n]+)_(?![A-Za-z0-9_])/g, "$1$2")
    .replace(/\u0000(\d+)\u0000/g, (_, n) => codes[Number(n)] ?? "");
  s = s.toLowerCase().replace(/[^\p{L}\p{N}\p{M} _-]/gu, "").replace(/^ +| +$/g, "").replace(/ /g, "-");
  return s || "section";
}

function uniqueSlug(base, used) {
  let slug = base;
  for (let n = 1; used.has(slug); n += 1) slug = `${base}-${n}`;
  used.add(slug);
  return slug;
}

function safeHref(url) {
  const u = url.trim().replace(/&amp;/g, "&");
  if (/^(https?:|mailto:|\/(?!\/))/i.test(u) && !/[\s"'<>\\]/.test(u)) return u.replace(/"/g, "%22");
  return null;
}

function inline(s) {
  // Code spans are set aside first, so emphasis rules never touch their content.
  const codes = [];
  s = s.replace(/\u0000/g, "").replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  return s
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    // _em_ / __strong__ only at word boundaries: snake_case words and URL paths stay as they are.
    .replace(/(^|[^\w/*_])__([^_\n]+)__(?![\w_])/g, "$1<strong>$2</strong>")
    .replace(/(^|[^\w/*_])_([^_\n]+)_(?![\w_])/g, "$1<em>$2</em>")
    .replace(/~~([^~\n]+)~~/g, "<del>$1</del>")
    .replace(/\[([^\]\n]{1,200})\]\(([^)\s]{1,800})\)/g, (m, text, url) => {
      const href = safeHref(url);
      return href ? `<a href="${href}" target="_blank" rel="noopener noreferrer nofollow">${text}</a>` : text;
    })
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]{3,500})/g, (m, pre, url) => {
      const href = safeHref(url);
      return href ? `${pre}<a href="${href}" target="_blank" rel="noopener noreferrer nofollow">${url}</a>` : m;
    })
    .replace(/\u0000(\d+)\u0000/g, (_, n) => `<code>${codes[Number(n)] ?? ""}</code>`);
}

export function renderMarkdown(src, opts = {}) {
  const ids = opts && opts.headingIds ? new Set() : null;
  const prefix = ids ? String(opts.idPrefix ?? "").replace(/[^A-Za-z0-9_-]/g, "") : "";
  const text = escapeHtml(String(src ?? "")).replace(/\r\n?/g, "\n");
  const out = [];
  const lines = text.split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    // Any line starting with ``` opens a code block ("```js title", "````"): never leave such a line unconsumed.
    const fence = line.match(/^(`{3,})\s*([\w+#.-]*).*$/);
    if (fence) {
      const buf = [];
      const closer = new RegExp(`^${fence[1]}\`*\\s*$`);
      i += 1;
      while (i < lines.length && !closer.test(lines[i])) { buf.push(lines[i]); i += 1; }
      i += 1;
      out.push(`<pre data-lang="${fence[2]}"><code>${buf.join("\n")}</code></pre>`);
      continue;
    }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      // The id is built from the unescaped source and holds only letters/digits/marks, "-" and "_": it can never
      // close the attribute or carry markup.
      const id = ids ? ` id="${prefix}${uniqueSlug(slugify(unescapeHtml(h[2])), ids)}"` : "";
      out.push(`<h${h[1].length}${id}>${inline(h[2])}</h${h[1].length}>`);
      i += 1;
      continue;
    }
    if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) { out.push("<hr>"); i += 1; continue; }
    if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const row = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
      const head = row(line);
      i += 2;
      const body = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { body.push(row(lines[i])); i += 1; }
      out.push(`<div class="overflow-x-auto"><table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>${
        body.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    if (/^\s*&gt;\s?/.test(line)) {
      const buf = [];
      while (i < lines.length && /^\s*&gt;\s?/.test(lines[i])) { buf.push(lines[i].replace(/^\s*&gt;\s?/, "")); i += 1; }
      out.push(`<blockquote>${inline(buf.join("<br>"))}</blockquote>`);
      continue;
    }
    if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
        let item = lines[i].replace(/^\s*([-*+]|\d+[.)])\s+/, "");
        const task = item.match(/^\[( |x|X)\]\s+(.*)$/);
        if (task) item = `<input type="checkbox" disabled ${task[1] !== " " ? "checked" : ""}> ${task[2]}`;
        items.push(`<li>${inline(item)}</li>`);
        i += 1;
      }
      out.push(ordered ? `<ol>${items.join("")}</ol>` : `<ul>${items.join("")}</ul>`);
      continue;
    }
    if (!line.trim()) { i += 1; continue; }
    const para = [lines[i]];  // always consume the current line: the renderer can never stall
    i += 1;
    while (i < lines.length && lines[i].trim() && !/^(```|#{1,4}\s|\s*([-*+]|\d+[.)])\s+|\s*&gt;)/.test(lines[i])) {
      para.push(lines[i]);
      i += 1;
    }
    out.push(`<p>${inline(para.join("<br>"))}</p>`);
  }
  return out.join("");
}

/** Render into an element. The string is produced only by renderMarkdown (escaped input + whitelisted tags). */
export function setMarkdown(node, src, opts) {
  node.innerHTML = renderMarkdown(src, opts);
}
