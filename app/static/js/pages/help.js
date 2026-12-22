/*! Elvin Ace - Docs page (/help): renders a project document with the safe Markdown renderer (core/md.js with
    heading ids), builds the table of contents, follows deep links (/help/<doc>#<anchor>) and searches every
    document by meaning (GET /api/help/search: debounced, paginated, matches highlighted with DOM text nodes - the
    server's text is never parsed as HTML). "/" focuses the search box (palette.js prefers [data-page-search]). */
import { api, qs } from "../core/api.js";
import { $, $$, debounce, el, toast } from "../core/ui.js";
import { setMarkdown } from "../core/md.js";
import { onSync } from "../core/realtime.js";
import { reflow } from "./help-reflow.js";

const PREFIX = "doc-"; // heading ids are "doc-<anchor>": a heading can never take over an app id (#main, #terminal)
const PAGE = 8;
const data = (() => {
  try { return JSON.parse($("#help-doc")?.textContent || "{}"); } catch { return {}; }
})();
const content = $("#doc-content");
const input = $("#help-search");
const box = $("#help-results");
const hint = $("#help-search-hint");
const scroller = $("#main");

/* ------------------------------------------------------------------ highlighting (safe DOM only) */
function termRegex(terms) {
  const alts = (terms || []).filter((t) => typeof t === "string" && t).map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return alts.length ? new RegExp(`(?<![\\p{L}\\p{N}])(?:${alts.join("|")})[\\p{L}\\p{N}'_-]*`, "giu") : null;
}

/** Text with every match wrapped in <mark>: built from text nodes, so the text can never become markup. */
function highlighted(text, rx) {
  const frag = document.createDocumentFragment();
  const s = String(text ?? "");
  if (!rx) { frag.append(s); return frag; }
  let last = 0;
  for (const m of s.matchAll(rx)) {
    if (m.index > last) frag.append(s.slice(last, m.index));
    frag.append(el("mark", { class: "rounded-[3px] bg-warn/30 px-0.5 text-ink", text: m[0] }));
    last = m.index + m[0].length;
  }
  if (last < s.length) frag.append(s.slice(last));
  return frag;
}

function markWithin(nodes, rx, limit = 200) {
  let left = limit;
  for (const root of nodes) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const texts = [];
    while (walker.nextNode()) texts.push(walker.currentNode);
    for (const t of texts) {
      if (left <= 0) return;
      if (t.parentElement?.closest("mark, .heading-anchor")) continue;
      rx.lastIndex = 0;
      const hits = [...t.nodeValue.matchAll(rx)].length;
      if (!hits) continue;
      left -= hits;
      t.replaceWith(highlighted(t.nodeValue, rx));
    }
  }
}

/* ------------------------------------------------------------------ the document */
const headingText = (h) => [...h.childNodes].filter((n) => !(n instanceof Element && n.classList.contains("heading-anchor")))
  .map((n) => n.textContent).join("").trim();

function sectionOf(heading) {
  const level = Number(heading.tagName[1]);
  const out = [heading];
  for (let n = heading.nextElementSibling; n; n = n.nextElementSibling) {
    if (/^H[1-4]$/.test(n.tagName) && Number(n.tagName[1]) <= level) break;
    out.push(n);
  }
  return out;
}

function buildToc() {
  const heads = $$("h2[id], h3[id]", content);
  const make = () => heads.map((h) => el("a", {
    href: `#${h.id.slice(PREFIX.length)}`, dataset: { toc: h.id },
    class: `-ml-px block truncate border-l-2 border-transparent py-1 pr-2 text-[12.5px] leading-snug text-ink-muted transition hover:text-ink data-[active=true]:border-brand-400 data-[active=true]:font-medium data-[active=true]:text-ink ${h.tagName === "H3" ? "pl-5" : "pl-3"}`,
  }, headingText(h)));
  $("#doc-toc")?.replaceChildren(...make());
  $("#toc-mobile-list")?.replaceChildren(...make().map((a) => { a.classList.add("rounded-md"); return a; }));
  $("#toc-mobile")?.classList.toggle("hidden", heads.length < 2);
  $("#toc-aside")?.classList.toggle("xl:block", heads.length >= 2);
  return heads;
}

function decorateHeadings() {
  for (const h of $$("h1[id], h2[id], h3[id], h4[id]", content)) {
    const anchor = h.id.slice(PREFIX.length);
    h.classList.add("group");
    h.append(el("a", {
      href: `#${anchor}`, class: "heading-anchor ml-2 align-baseline text-[0.8em] font-normal text-ink-faint no-underline opacity-0 transition group-hover:opacity-100 focus-visible:opacity-100 hover:text-brand-400",
      "aria-label": `Link to “${headingText(h)}”`, title: "Copy a link to this section",
    }, "#"));
  }
}

const CALLOUTS = {
  NOTE: ["Note", "border-brand-500/70 bg-brand-500/5"], TIP: ["Tip", "border-ok/70 bg-ok/5"],
  IMPORTANT: ["Important", "border-accent/70 bg-accent/5"], WARNING: ["Warning", "border-warn/70 bg-warn/10"],
  CAUTION: ["Caution", "border-bad/70 bg-bad/5"],
};

function callouts() {
  for (const q of $$("blockquote", content)) {
    const first = q.firstChild;
    const m = first?.nodeType === Node.TEXT_NODE ? first.nodeValue.match(/^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*/i) : null;
    if (!m) continue;
    first.nodeValue = first.nodeValue.slice(m[0].length);
    if (!first.nodeValue && first.nextSibling?.nodeName === "BR") first.nextSibling.remove();
    const [label, cls] = CALLOUTS[m[1].toUpperCase()];
    q.classList.add(...cls.split(" "), "rounded-r-lg", "py-2", "pr-3", "text-ink");
    q.prepend(el("div", { class: "mb-1 text-[11px] font-semibold uppercase tracking-wider", text: label }));
  }
}

function linkDocPaths() {
  const byPath = new Map((data.docs || []).map((d) => [d.path.toLowerCase(), d]));
  for (const code of $$("code", content)) {
    if (code.closest("pre, a")) continue;
    const doc = byPath.get(code.textContent.trim().replace(/^\.\//, "").toLowerCase());
    if (!doc || doc.slug === data.slug) continue;
    const a = el("a", { href: `/help/${encodeURIComponent(doc.slug)}`, title: `Open “${doc.label}”` });
    code.replaceWith(a);
    a.append(code);
  }
}

function currentAnchor() {
  try { return decodeURIComponent(location.hash.slice(1)); } catch { return ""; }
}

function goTo(anchor, { smooth = false, flash = true } = {}) {
  if (!anchor || !content) return false;
  const target = document.getElementById(PREFIX + anchor);
  if (!target || !content.contains(target)) return false;
  target.scrollIntoView({ block: "start", behavior: smooth ? "smooth" : "auto" });
  if (flash) {
    const cls = ["rounded-md", "bg-brand-500/15", "transition-colors", "duration-700"];
    target.classList.add(...cls);
    setTimeout(() => target.classList.remove("bg-brand-500/15"), 1600);
  }
  return true;
}

let tocHeads = [];
function spy() {
  if (!tocHeads.length || !scroller) return;
  const top = scroller.getBoundingClientRect().top + 90;
  let active = tocHeads[0];
  for (const h of tocHeads) { if (h.getBoundingClientRect().top <= top) active = h; else break; }
  for (const a of $$("[data-toc]")) a.dataset.active = String(a.dataset.toc === active.id);
}

function renderDoc() {
  if (!content || typeof data.markdown !== "string") return;
  setMarkdown(content, reflow(data.markdown), { headingIds: true, idPrefix: PREFIX });
  tocHeads = buildToc();
  decorateHeadings();
  callouts();
  linkDocPaths();
  const rx = termRegex(data.terms);
  const anchor = currentAnchor();
  requestAnimationFrame(() => {
    const target = anchor && document.getElementById(PREFIX + anchor);
    if (rx) markWithin(target && content.contains(target) ? sectionOf(target) : [content], rx);
    if (anchor && !goTo(anchor)) toast(`This document has no section “${anchor}” any more.`, { level: "warn" });
    spy();
  });
  let ticking = false;
  scroller?.addEventListener("scroll", () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => { ticking = false; spy(); });
  }, { passive: true });
}

/* In-page links (table of contents, heading anchors, same-document hits): no reload, back/forward still work. */
document.addEventListener("click", async (ev) => {
  const a = ev.target instanceof Element ? ev.target.closest("a[href^='#']") : null;
  if (!a || !$("#help-page")?.contains(a) || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
  const anchor = decodeURIComponent(a.getAttribute("href").slice(1));
  if (!document.getElementById(PREFIX + anchor)) return;
  ev.preventDefault();
  // Collapse the phone "On this page" box BEFORE scrolling: closing it afterwards would shift the page up by its
  // height and leave the heading above the screen.
  $("#toc-mobile")?.removeAttribute("open");
  history.pushState(null, "", `#${encodeURIComponent(anchor)}`);
  goTo(anchor, { smooth: true });
  if (a.classList.contains("heading-anchor") && navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(location.href); toast("Link to this section copied", { level: "success" }); } catch { /* the URL bar has it */ }
  }
});
// A fragment change can fire both popstate and hashchange: follow it once.
let followed = { anchor: null, t: 0 };
function follow() {
  const anchor = currentAnchor();
  if (anchor === followed.anchor && performance.now() - followed.t < 300) return;
  followed = { anchor, t: performance.now() };
  goTo(anchor, { smooth: true });
}
window.addEventListener("hashchange", follow);
window.addEventListener("popstate", follow);

/* ------------------------------------------------------------------ search */
let seq = 0;
let ctrl = null;
let state = { q: "", terms: [], next: null };

function setHint(text) { if (hint) hint.textContent = text; }

function statusLine(res, shown) {
  const mode = res.mode === "semantic" ? "matched by meaning + keywords" : "keyword match only - the embedding server is offline";
  const idx = res.index || {};
  const busy = idx.indexing || idx.pending_embeddings > 0 ? " · the docs are still being indexed, results may be incomplete" : "";
  return `${shown} section${shown === 1 ? "" : "s"} · ${mode}${busy} · Esc clears`;
}

function crumbs(item, rx) {
  const path = (item.heading_path || []).filter(Boolean);
  const parts = path.length ? path : [item.heading || item.doc_title];
  const out = [];
  parts.forEach((p, i) => {
    if (i) out.push(el("span", { class: "mx-1 text-ink-faint", text: "›" }));
    out.push(i === parts.length - 1 ? el("span", { class: "text-ink" }, highlighted(p, rx)) : el("span", { class: "text-ink-muted", text: p }));
  });
  return out;
}

function resultRow(item, rx) {
  const href = `/help/${encodeURIComponent(item.doc)}${qs({ q: state.q })}${item.anchor ? `#${encodeURIComponent(item.anchor)}` : ""}`;
  const row = el("a", {
    href, dataset: { result: "1" },
    class: "block rounded-xl px-3 py-2.5 outline-none transition hover:bg-surface-2 focus-visible:bg-surface-2 focus-visible:ring-2 focus-visible:ring-brand-500/40",
  },
  el("div", { class: "flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm font-medium" },
    el("span", { class: "badge badge-brand shrink-0", text: item.doc_label }),
    el("span", { class: "min-w-0 break-words" }, ...crumbs(item, rx))),
  el("p", { class: "mt-1 line-clamp-3 break-words text-[13px] leading-relaxed text-ink-muted" }, highlighted(item.snippet, rx)),
  el("div", { class: "mt-1 flex min-w-0 items-center gap-2 text-[11px] text-ink-faint", title: `score ${Number(item.score).toFixed(3)}` },
    el("code", { class: "truncate", text: item.path }),
    item.anchor ? el("span", { class: "min-w-0 truncate", text: `#${item.anchor}` }) : null));
  if (item.doc === data.slug) {
    row.addEventListener("click", (ev) => {
      if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
      ev.preventDefault();
      history.pushState(null, "", href);
      const target = item.anchor && document.getElementById(PREFIX + item.anchor);
      if (target) markWithin(sectionOf(target), rx);
      goTo(item.anchor, { smooth: true });
    });
  }
  return row;
}

function showResults(res, append) {
  const rx = termRegex(res.terms);
  if (!append) box.replaceChildren();
  $("#help-more")?.remove();
  for (const item of res.items || []) box.append(resultRow(item, rx));
  const shown = $$("[data-result]", box).length;
  if (!shown) {
    box.append(el("p", { class: "px-3 py-4 text-sm text-ink-muted", text: `No section matched “${state.q}”. Try other words - describe what you want to do.` }));
  }
  if (res.next_offset != null) {
    const more = el("button", { title: "Show more places where the docs answer this", id: "help-more", type: "button", class: "btn btn-sm mx-auto my-1.5 flex", text: "More results" });
    more.addEventListener("click", () => run(state.q, res.next_offset));
    box.append(more);
  }
  box.classList.remove("hidden");
  state.next = res.next_offset;
  setHint(statusLine(res, shown));
}

async function run(q, offset = 0) {
  const mine = ++seq;
  ctrl?.abort();
  ctrl = new AbortController();
  state.q = q;
  if (!offset) setHint("Searching…");
  try {
    const res = await api.get(`/api/help/search${qs({ q, offset, limit: PAGE })}`, { signal: ctrl.signal });
    if (mine !== seq) return;
    state.terms = res.terms || [];
    showResults(res, offset > 0);
  } catch (e) {
    if (e?.name === "AbortError" || mine !== seq) return;
    box.replaceChildren(el("p", { class: "px-3 py-3 text-sm text-bad", text: `Search failed: ${e.message}` }));
    box.classList.remove("hidden");
    setHint("Search is unavailable right now - the documents below still work.");
  }
}

function clearSearch() {
  seq += 1;
  ctrl?.abort();
  state = { q: "", terms: [], next: null };
  box.replaceChildren();
  box.classList.add("hidden");
  setHint("Type at least 2 characters · press / to search from anywhere on this page");
}

const live = debounce(() => {
  const q = input.value.trim();
  if (q.length < 2) { clearSearch(); return; }
  if (q !== state.q) run(q);
}, 220);

if (input && box) {
  input.addEventListener("input", live);
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { input.value = ""; clearSearch(); return; }
    const first = $("[data-result]", box);
    if (ev.key === "ArrowDown" && first) { ev.preventDefault(); first.focus(); }
    if (ev.key === "Enter") {
      ev.preventDefault();
      const q = input.value.trim();
      if (q.length >= 2 && q !== state.q) run(q); // do not wait for the debounce
      else if (first) first.click();
    }
  });
  box.addEventListener("keydown", (ev) => {
    const rows = $$("[data-result]", box);
    const i = rows.indexOf(document.activeElement);
    if (i < 0) return;
    if (ev.key === "ArrowDown" && rows[i + 1]) { ev.preventDefault(); rows[i + 1].focus(); }
    if (ev.key === "ArrowUp") { ev.preventDefault(); (rows[i - 1] || input).focus(); }
    if (ev.key === "Escape") { ev.preventDefault(); input.focus(); }
  });
  // The index finished (re)building on the server: refresh the open search.
  onSync("docs", () => { if (state.q) run(state.q); });
}

renderDoc();
