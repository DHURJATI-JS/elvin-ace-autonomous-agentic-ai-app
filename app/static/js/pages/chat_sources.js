/*! Elvin Ace - chat_sources.js: the sources of a web answer (meta.sources / meta.searches of a reply, built by
    app/services/web_sources.py) and the composer's "Search the web" toggle.
    - linkCitations(): "[1]" in the rendered answer becomes a small pill that opens source 1 (never in code or links);
    - sourcesRow(): the "Sources" chips under the answer, with the full list (title, site, excerpt) behind "+N";
    - searchedText(): "Searched the web: ..." for the steps panel;
    - textWithSources(): a copied answer ends with the list its numbers stand for;
    - webToggle(): on / off is remembered per device (localStorage).
    Titles and excerpts come from the web: they are only ever set as text, and only http(s) addresses become links.
    No favicons are loaded - that would tell every site (or a favicon service) what was asked: a letter stands for it. */
import { el, svgIcon } from "../core/ui.js";

export const GLOBE = "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18";
const SHOWN = 3; // chips before "+N"
const TONES = 6; // .src-avatar[data-tone] colours in tailwind.css
const CITED = /\[(\d{1,2})\]/g;
const LINK = { target: "_blank", rel: "noopener noreferrer" };
/* "bbc.co.uk" is the BBC, not "co" */
const SECOND_LEVEL = new Set(["co", "com", "org", "net", "gov", "ac", "edu", "go", "or", "ne"]);

/* The sources as they may be shown: a whole number, an http(s) address, plain text. */
export function validSources(sources) {
  const out = [];
  for (const s of Array.isArray(sources) ? sources : []) {
    if (!s || !Number.isInteger(s.n) || s.n < 1 || typeof s.url !== "string") continue;
    let url;
    try { url = new URL(s.url); } catch { continue; }
    if (url.protocol !== "https:" && url.protocol !== "http:") continue;
    const domain = url.hostname.replace(/^www\./, "");
    out.push({ n: s.n, url: url.href, domain, title: String(s.title || domain), snippet: String(s.snippet || "") });
  }
  return out;
}

function siteName(domain) {
  const parts = domain.split(".");
  if (parts.length < 2 || /^[\d.]+$/.test(domain)) return domain;
  const name = parts[parts.length - 2];
  return parts.length > 2 && SECOND_LEVEL.has(name) ? parts[parts.length - 3] : name;
}

function avatar(domain) {
  const name = siteName(domain);
  let hash = 0;
  for (const c of name) hash = (hash * 31 + c.codePointAt(0)) % 9973;
  return el("span", { class: "src-avatar", "aria-hidden": "true", dataset: { tone: hash % TONES }, text: ([...name][0] || "?").toUpperCase() });
}

/* ------------------------------------------------------------ [1] in the text */
export function linkCitations(body, sources) {
  const byNumber = new Map(validSources(sources).map((s) => [s.n, s]));
  if (!byNumber.size || !body) return;
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (/\[\d{1,2}\]/.test(node.data) && !node.parentElement.closest("a, code, pre")) nodes.push(node);
  }
  for (const node of nodes) {
    const parts = [];
    let last = 0;
    for (const m of node.data.matchAll(CITED)) {
      const s = byNumber.get(Number(m[1]));
      if (!s) continue;
      parts.push(node.data.slice(last, m.index), el("a", { class: "cite", href: s.url, ...LINK, title: `${s.title}\n${s.domain}`,
        "aria-label": `Source ${s.n}: ${s.title} (${s.domain})`, text: String(s.n) }));
      last = m.index + m[0].length;
    }
    if (parts.length) node.replaceWith(...parts, node.data.slice(last));
  }
}

/* ------------------------------------------------------------ the Sources row */
let rows = 0;

function chip(s) {
  return el("a", { class: "src-chip", href: s.url, ...LINK, title: `${s.title}\n${s.domain}`, "aria-label": `Source ${s.n}: ${s.title} (${s.domain})` },
    avatar(s.domain), el("span", { class: "src-n", text: String(s.n) }), el("span", { class: "src-site", text: s.domain }),
    s.title === s.domain ? null : el("span", { class: "src-name", text: s.title }));
}

function item(s) {
  return el("li", {}, el("a", { class: "src-item", href: s.url, ...LINK, title: `Open ${s.url.length > 200 ? `${s.url.slice(0, 200)}…` : s.url} in a new tab` },
    avatar(s.domain),
    el("span", { class: "min-w-0 flex-1" },
      el("span", { class: "src-item-title", text: s.title }),
      el("span", { class: "src-item-site", text: `${s.n} · ${s.domain}` }),
      s.snippet ? el("span", { class: "src-item-text", text: s.snippet }) : null)));
}

/** The row under the answer (null without sources). `open` / `onToggle` keep the list open when the reply is drawn again. */
export function sourcesRow(sources, { open = false, onToggle = () => {} } = {}) {
  const all = validSources(sources);
  if (!all.length) return null;
  rows += 1;
  const listId = `src-list-${rows}`;
  const count = `${all.length} source${all.length === 1 ? "" : "s"}`;
  const list = el("ol", { class: "src-list", id: listId, "aria-label": `All ${count}` }, all.map(item));
  const more = el("button", { title: "Show every web page the answer used", class: "src-more", type: "button", "aria-controls": listId });
  const box = el("section", { class: "src", "aria-label": "Sources", dataset: { sources: all.length } },
    el("div", { class: "src-row" }, el("span", { class: "src-label", text: "Sources" }), all.slice(0, SHOWN).map(chip), more), list);
  const show = (value) => {
    list.hidden = !value;
    box.classList.toggle("is-open", value);
    more.setAttribute("aria-expanded", String(value));
    more.textContent = value ? "Show less" : all.length > SHOWN ? `+${all.length - SHOWN}` : "Details";
    more.title = value ? "Hide the list of sources" : `Show ${all.length === 1 ? "the source" : `all ${count}`} with title, site and excerpt`;
    more.setAttribute("aria-label", more.title);
  };
  more.addEventListener("click", () => { show(list.hidden); onToggle(!list.hidden); });
  show(Boolean(open));
  return box;
}

export function searchedText(searches) {
  const used = (Array.isArray(searches) ? searches : []).filter((q) => typeof q === "string" && q.trim());
  const short = used.slice(0, 3).map((q) => `“${q.length > 80 ? `${q.slice(0, 79)}…` : q}”`);
  if (used.length > short.length) short.push(`+${used.length - short.length}`);
  return short.length ? `Searched the web: ${short.join(", ")}` : "";
}

/* ------------------------------------------------------------ copying */
export function textWithSources(text, sources) {
  const all = validSources(sources);
  return all.length ? `${text}\n\nSources:\n${all.map((s) => `[${s.n}] ${s.title} - ${s.url}`).join("\n")}` : text;
}

/* ------------------------------------------------------------ the composer's toggle */
const KEY = "elvin-chat-web";

/** A pressed button = every message is sent with `web: true`, until it is turned off (on this device only). */
export function webToggle(btn) {
  let active = false;
  try { active = localStorage.getItem(KEY) === "1"; } catch { /* storage blocked: it still works until the page closes */ }
  const show = () => {
    btn?.setAttribute("aria-pressed", String(active));
    if (btn) btn.title = active ? "Search the web is on: Elvin looks your questions up and lists the sources - click to turn it off" : "Search the web: have Elvin look your questions up and list the sources (stays on until you turn it off)";
  };
  btn?.addEventListener("click", () => {
    active = !active;
    try { localStorage.setItem(KEY, active ? "1" : "0"); } catch { /* see above */ }
    show();
  });
  window.addEventListener("storage", (e) => { if (e.key === KEY) { active = e.newValue === "1"; show(); } });
  show();
  return { isOn: () => active };
}

/** The mark on a message that was sent with the toggle on. */
export function webMark() {
  return el("span", { class: "inline-flex items-center gap-1 text-white/80", dataset: { web: "1" }, title: "Sent with “Search the web” turned on" }, svgIcon(GLOBE, "size-3"), "Web");
}
