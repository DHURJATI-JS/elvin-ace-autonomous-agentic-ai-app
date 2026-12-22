"""Find every clickable thing on a page: a regex scan of the page SOURCE + the live DOM's interactive elements.

1. :func:`scan_source` - regular expressions over the view-source HTML (the original document response, or the
   serialized DOM when the original is unavailable): ``<a href>``, ``<button>``, ``<input type=submit|button|
   image|reset>`` and form fields, ``[role=button|link|tab|menuitem|...]``, ``onclick=`` handlers,
   ``location.href=`` / ``window.location`` / ``location.assign|replace`` / ``window.open`` navigation targets
   (in attributes AND scripts), ``<form action>`` and ``<summary>``. Each item keeps its source line number.
2. :data:`DOM_COLLECT_JS` - evaluated in the page: interactive elements with ``getBoundingClientRect`` boxes,
   visibility, viewport/covered state, accessible text; every element is tagged ``data-elvin-dom=<n>`` so a
   later click can target it exactly. ``nav`` says where it sits (landmarks, list, dialog or fixed box) and how it
   looks (menu bars, avatar, popup state): what navmap.py recognises navigation features from.
3. :func:`merge` - matches source items to DOM elements (href, id, name, text), keeps source-only items (hidden
   menus, script navigation) and numbers everything: visible elements in reading order first.

All regexes run with a timeout (``regex`` module) over a size-capped source, so hostile pages cannot hang it.
"""

# ruff: noqa: E501 - the long lines are JavaScript inside DOM_COLLECT_JS
from __future__ import annotations

import html as html_lib
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin, urlsplit

import regex as re

MAX_SOURCE_CHARS = 3_000_000
MAX_SOURCE_ITEMS = 1500
REGEX_TIMEOUT = 4.0
ATTRS = r"""((?:[^>"']|"[^"]*"|'[^']*')*)"""

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_SCRIPT = re.compile(r"<script\b" + ATTRS + r">(.*?)</script\s*>", re.S | re.I)
_STYLE = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.S | re.I)
_ATTR = re.compile(r"""([^\s"'=<>/`]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""")
_OPEN_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)\b" + ATTRS + r">")
_LOCATION = re.compile(r"""(?:window\.|document\.|self\.|top\.|parent\.)?location(?:\.href)?\s*=\s*"""
                       r"""(["'`])([^"'`\s<>]{1,600})\1""")
_LOCATION_CALL = re.compile(r"""location\.(?:assign|replace)\(\s*(["'`])([^"'`\s<>]{1,600})\1""")
_WINDOW_OPEN = re.compile(r"""window\.open\(\s*(["'`])([^"'`\s<>]{1,600})\1""")
_TAGS = re.compile(r"<[^>]+>")
_IMG_ALT = re.compile(r"""<(?:img|svg|i|span)\b[^>]*\b(?:alt|aria-label|title)\s*=\s*["']([^"']{1,120})["']""", re.I)
_WS = re.compile(r"\s+")

CLICKABLE_INPUT_TYPES = {"submit", "button", "image", "reset"}
FIELD_INPUT_TYPES = {"text", "email", "password", "search", "url", "tel", "number", "date", "datetime-local",
                     "month", "week", "time", "color", "range", ""}
TOGGLE_INPUT_TYPES = {"checkbox", "radio"}
INTERESTING_TAGS = {"a", "button", "summary", "input", "select", "textarea", "form"}
CLICK_ROLES = {"button", "link", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option", "checkbox", "switch",
               "radio", "treeitem"}


@dataclass
class SourceItem:
    kind: str
    tag: str
    text: str = ""
    href: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)
    line: int = 0
    action_url: str | None = None  # navigation target found in onclick / location.href

    def public(self) -> dict[str, Any]:
        return {"kind": self.kind, "tag": self.tag, "text": self.text, "href": self.href, "line": self.line,
                "action_url": self.action_url, "id_attr": self.attrs.get("id"), "name": self.attrs.get("name"),
                "role": self.attrs.get("role"), "label": self.attrs.get("aria-label") or self.attrs.get("title")}


def parse_attrs(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR.finditer(raw or "", timeout=REGEX_TIMEOUT):
        name = m.group(1).lower()
        if name in out:
            continue
        value = m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4)
        out[name] = html_lib.unescape(value) if value is not None else ""
    return out


def clean_text(fragment: str, limit: int = 160) -> str:
    """Visible text of an HTML fragment (tags removed, entities decoded, whitespace collapsed)."""
    if not fragment:
        return ""
    fragment = _SCRIPT.sub(" ", fragment, timeout=REGEX_TIMEOUT)
    fragment = _STYLE.sub(" ", fragment, timeout=REGEX_TIMEOUT)
    text = _TAGS.sub(" ", fragment, timeout=REGEX_TIMEOUT)
    text = _WS.sub(" ", html_lib.unescape(text)).strip()
    if not text:
        alt = _IMG_ALT.search(fragment, timeout=REGEX_TIMEOUT)
        if alt:
            text = _WS.sub(" ", html_lib.unescape(alt.group(1))).strip()
    return text[:limit]


def norm_url(href: str | None, base: str) -> str | None:
    if href is None:
        return None
    href = href.strip()
    if not href:
        return None
    lowered = href.lower()
    if lowered.startswith(("javascript:", "data:", "vbscript:")):
        return None
    if href.startswith("#"):
        return href
    try:
        return urljoin(base, href) if base else href
    except ValueError:
        return None


class _Lines:
    """Fast offset -> 1-based line number."""

    def __init__(self, text: str) -> None:
        self.starts = [0]
        idx = text.find("\n")
        while idx != -1:
            self.starts.append(idx + 1)
            idx = text.find("\n", idx + 1)

    def line(self, offset: int) -> int:
        lo, hi = 0, len(self.starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1


@lru_cache(maxsize=64)
def _close_tag(tag: str) -> Any:
    return re.compile(rf"</{re.escape(tag)}\s*>", re.I)


def _blank(match: Any) -> str:
    """Replace a comment/script/style with spaces of the same length (keeps offsets and line numbers)."""
    return "".join("\n" if ch == "\n" else " " for ch in match.group(0))


def _nav_targets(code: str, base: str) -> list[str]:
    found: list[str] = []
    for rx in (_LOCATION, _LOCATION_CALL, _WINDOW_OPEN):
        for m in rx.finditer(code, timeout=REGEX_TIMEOUT):
            url = norm_url(m.group(2), base)
            if url and url not in found:
                found.append(url)
    return found


def scan_source(source: str, base_url: str = "") -> dict[str, Any]:
    """Regex scan of the page source. Returns ``{"items": [SourceItem], "nav_targets": [...], "stats": {...}}``."""
    started = time.monotonic()
    source = (source or "")[:MAX_SOURCE_CHARS]
    lines = _Lines(source)
    nav: list[dict[str, Any]] = []
    seen_nav: set[str] = set()
    # scripts: navigation targets (location.href = ..., window.open(...)); then blank them out
    for m in _SCRIPT.finditer(source, timeout=REGEX_TIMEOUT):
        attrs = parse_attrs(m.group(1))
        if attrs.get("type", "").lower() in ("application/ld+json", "application/json", "text/template"):
            continue
        for url in _nav_targets(m.group(2), base_url):
            if url not in seen_nav:
                seen_nav.add(url)
                nav.append({"url": url, "line": lines.line(m.start(2)), "via": "script"})
    body = _COMMENT.sub(_blank, source, timeout=REGEX_TIMEOUT)
    body = _SCRIPT.sub(_blank, body, timeout=REGEX_TIMEOUT)
    body = _STYLE.sub(_blank, body, timeout=REGEX_TIMEOUT)
    items: list[SourceItem] = []
    keys: set[tuple] = set()

    def add(item: SourceItem) -> None:
        key = (item.kind, item.tag, item.text.lower(), item.href, item.attrs.get("id"), item.attrs.get("name"),
               item.action_url)
        if key in keys or len(items) >= MAX_SOURCE_ITEMS:
            return
        keys.add(key)
        items.append(item)

    def inner(tag: str, end_of_open: int) -> str:
        m_close = _close_tag(tag).search(body, end_of_open, end_of_open + 8000, timeout=REGEX_TIMEOUT)
        return body[end_of_open:m_close.start()] if m_close else body[end_of_open:end_of_open + 300]

    for m in _OPEN_TAG.finditer(body, timeout=REGEX_TIMEOUT):
        tag = m.group(1).lower()
        raw = m.group(2) or ""
        raw_l = raw.lower()
        if tag not in INTERESTING_TAGS and "role" not in raw_l and "onclick" not in raw_l:
            continue
        attrs = parse_attrs(raw.rstrip("/"))
        line = lines.line(m.start())
        role = attrs.get("role", "").lower()
        onclick = attrs.get("onclick")
        action = None
        if onclick is not None:
            targets = _nav_targets(onclick, base_url)
            action = targets[0] if targets else None
        if tag in ("a", "button", "summary"):
            text = clean_text(inner(tag, m.end())) or attrs.get("aria-label", "") or attrs.get("title", "")
            kind = {"a": "link", "button": "button", "summary": "summary"}[tag]
            item = SourceItem(kind=kind, tag=tag, text=text[:160], attrs=attrs, line=line, action_url=action)
            if tag == "a":
                if "href" not in attrs and onclick is None and not role:
                    continue  # a named anchor, not clickable
                item.href = norm_url(attrs.get("href"), base_url)
            if tag == "button" and attrs.get("type", "").lower() == "submit":
                item.kind = "submit"
            add(item)
        elif tag == "input":
            itype = attrs.get("type", "text").lower()
            if itype == "hidden":
                continue
            if itype in CLICKABLE_INPUT_TYPES:
                kind = "submit" if itype in ("submit", "image") else "button"
                text = (attrs.get("value") or attrs.get("aria-label") or attrs.get("alt") or attrs.get("title")
                        or itype)
            elif itype == "file":
                kind, text = "file", attrs.get("aria-label") or attrs.get("title") or attrs.get("name") or "file"
            elif itype in TOGGLE_INPUT_TYPES:
                kind = itype
                text = (attrs.get("aria-label") or attrs.get("title") or attrs.get("name")
                        or attrs.get("value", ""))
            else:
                kind = "field"
                text = (attrs.get("aria-label") or attrs.get("placeholder") or attrs.get("title")
                        or attrs.get("name") or attrs.get("id") or itype)
            add(SourceItem(kind=kind, tag="input", text=text[:160], attrs=attrs, line=line, action_url=action))
        elif tag in ("select", "textarea"):
            text = (attrs.get("aria-label") or attrs.get("placeholder") or attrs.get("title") or attrs.get("name")
                    or tag)
            add(SourceItem(kind="select" if tag == "select" else "field", tag=tag, text=text[:160], attrs=attrs,
                           line=line))
        elif tag == "form":
            target = norm_url(attrs.get("action") or base_url, base_url)
            label = attrs.get("aria-label") or attrs.get("name") or attrs.get("id") or "form"
            add(SourceItem(kind="form", tag="form", text=label[:160], href=target, attrs=attrs, line=line))
        elif role in CLICK_ROLES:
            text = clean_text(inner(tag, m.end())) or attrs.get("aria-label", "") or attrs.get("title", "")
            add(SourceItem(kind=role, tag=tag, text=text[:160], attrs=attrs, line=line, action_url=action))
        elif onclick is not None:
            text = clean_text(inner(tag, m.end())) or attrs.get("aria-label", "") or attrs.get("title", "")
            add(SourceItem(kind="onclick", tag=tag, text=text[:160], attrs=attrs, line=line, action_url=action))
    # navigation targets inside attribute handlers (onclick=..., onmousedown=..., data-href is common too)
    for item in items:
        for name in ("onclick", "onmousedown", "onmouseup"):
            if name in item.attrs:
                for url in _nav_targets(item.attrs[name], base_url):
                    if url not in seen_nav:
                        seen_nav.add(url)
                        nav.append({"url": url, "line": item.line, "via": name})
    elapsed = int((time.monotonic() - started) * 1000)
    kinds: dict[str, int] = {}
    for item in items:
        kinds[item.kind] = kinds.get(item.kind, 0) + 1
    return {"items": items, "nav_targets": nav[:200], "stats": {"items": len(items), "kinds": kinds,
                                                                "chars": len(source), "ms": elapsed}}


# ----------------------------------------------------------------------------------------------- live DOM
DOM_COLLECT_JS = r"""
(args) => {
  const MAX = (args && args.max) || 600;
  const vw = window.innerWidth, vh = window.innerHeight;
  const SEL = 'a[href],a[onclick],button,input:not([type=hidden]),select,textarea,summary,'
    + '[role=button],[role=link],[role=tab],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],'
    + '[role=option],[role=checkbox],[role=switch],[role=radio],[role=treeitem],[onclick],'
    + '[contenteditable=""],[contenteditable=true],label[for],[tabindex]:not([tabindex="-1"])';
  const roots = [document];
  const out = [];
  const seen = new Set();
  const clip = (s, n) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  // forget the ids of the previous scan (light DOM + open shadow roots)
  const clearIn = (root) => root.querySelectorAll('[data-elvin-dom]').forEach((e) => e.removeAttribute('data-elvin-dom'));
  const collectRoots = (root, depth) => {
    if (depth > 4 || roots.length > 60) return;
    root.querySelectorAll('*').forEach((e) => { if (e.shadowRoot && roots.length < 60) { roots.push(e.shadowRoot); collectRoots(e.shadowRoot, depth + 1); } });
  };
  try { collectRoots(document, 0); } catch (e) {}
  roots.forEach(clearIn);
  const labelOf = (el) => {
    let t = el.getAttribute('aria-label') || '';
    const by = el.getAttribute('aria-labelledby');
    if (!t && by) t = by.split(/\s+/).map((id) => (document.getElementById(id) || {}).innerText || '').join(' ');
    if (!t && el.labels && el.labels.length) t = el.labels[0].innerText || '';
    return clip(t || el.getAttribute('title') || '', 120);
  };
  const textOf = (el, tag, type) => {
    if (tag === 'input') {
      if (['submit', 'button', 'reset', 'image'].includes(type)) return clip(el.value || el.getAttribute('alt') || '', 120);
      return '';  // never read what is typed in fields (passwords!)
    }
    if (tag === 'select') { const o = el.options && el.options[el.selectedIndex]; return clip(o ? o.text : '', 120); }
    if (tag === 'textarea') return '';
    let t = clip(el.innerText || el.textContent || '', 160);
    if (!t) { const img = el.querySelector('img[alt],svg[aria-label],[aria-label]'); if (img) t = clip(img.getAttribute('alt') || img.getAttribute('aria-label') || '', 120); }
    return t;
  };
  // ---- where an element sits and what it looks like (navmap.py reads this; nothing on the page is changed)
  const MARK = {HEADER: 'header', NAV: 'nav', FOOTER: 'footer', ASIDE: 'aside', MAIN: 'main', DIALOG: 'dialog', SEARCH: 'search'};
  const ROLE_MARK = {banner: 'header', navigation: 'nav', menubar: 'nav', contentinfo: 'footer', complementary: 'aside', main: 'main',
    dialog: 'dialog', alertdialog: 'dialog', search: 'search', menu: 'menu', tablist: 'tabs'};
  const GROUPS = {UL: 1, OL: 1, NAV: 1}, GROUP_ROLES = {menubar: 1, menu: 1, tablist: 1, list: 1, navigation: 1};
  const HINT = /burger|menu|nav|header|footer|bread ?crumb|sidebar|drawer|offcanvas|paginat|pager|cookie|consent|gdpr|popup|modal|overlay|newsletter|search|cart|basket|account|profile|avatar|user|lang|locale|setting|gear|login|sign-?in|toggle|close|dismiss|tabs?\b/ig;
  const hintsOf = (n) => { const s = (typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || ''); return (s.slice(0, 300).match(HINT) || []).map((w) => w.toLowerCase()); };
  const overlayRoots = [];
  const groupIds = new Map();
  const memo = new Map();
  const around = (n) => {  // facts inherited from the ancestors of an element
    if (!n || n.nodeType !== 1) return { marks: [], hints: [], label: '', group: null, over: -1, depth: 0 };
    if (memo.has(n)) return memo.get(n);
    const up = around(n.parentElement || (n.getRootNode && n.getRootNode().host) || null);
    const role = (n.getAttribute('role') || '').toLowerCase();
    const mark = ROLE_MARK[role] || MARK[n.tagName];
    const own = hintsOf(n).slice(0, 4);
    const me = { marks: mark ? [mark, ...up.marks.filter((m) => m !== mark)].slice(0, 5) : up.marks, hints: [...own.map((w) => [w, 0]), ...up.hints.filter((h) => h[1] < 3).map((h) => [h[0], h[1] + 1])].slice(0, 12),
      label: mark && labelOf(n) ? labelOf(n) : up.label, group: up.group, over: up.over, depth: up.depth + 1 };
    if (GROUPS[n.tagName] || GROUP_ROLES[role]) { if (!groupIds.has(n)) groupIds.set(n, groupIds.size); me.group = groupIds.get(n); }
    if (me.over < 0 && n !== document.body && n !== document.documentElement) {
      const pos = window.getComputedStyle(n).position;
      if (mark === 'dialog' || n.getAttribute('aria-modal') === 'true' || pos === 'fixed' || (pos === 'sticky' && own.some((w) => /cookie|consent|gdpr/.test(w)))) {
        me.over = overlayRoots.length;
        overlayRoots.push({ node: n, modal: mark === 'dialog' || n.getAttribute('aria-modal') === 'true', pos });
      }
    }
    memo.set(n, me);
    return me;
  };
  const barsIn = (el) => {  // the three lines of a "hamburger" icon: drawn as an SVG or as thin boxes
    const svg = el.querySelector('svg');
    if (svg) {
      if (svg.querySelectorAll('line,rect').length === 3) return true;
      const d = [...svg.querySelectorAll('path')].map((p) => p.getAttribute('d') || '').join(' ');
      if ((d.match(/M\s*[\d.]+[\s,]+[\d.]+\s*[hH]/g) || []).length === 3) return true;
    }
    const thin = [...el.querySelectorAll('span,i,div')].filter((b) => { const q = b.getBoundingClientRect(); return q.width >= 10 && q.width <= 40 && q.height >= 1 && q.height <= 5; });
    return thin.length === 3;
  };
  const navOf = (el, tag, r) => {
    const a = around(el);
    const img = el.querySelector && el.querySelector('img');
    const round = img && parseFloat(window.getComputedStyle(img).borderRadius) >= 12 && img.getBoundingClientRect().width <= 72;
    const target = el.getAttribute('aria-controls') && document.getElementById(el.getAttribute('aria-controls').split(/\s+/)[0]);
    return { marks: a.marks, hints: a.hints, label: clip(a.label, 60), group: a.group, over: a.over,
      popup: (el.getAttribute('aria-haspopup') || '').toLowerCase(), expanded: el.getAttribute('aria-expanded'),
      controls: target ? (MARK[target.tagName] || ROLE_MARK[(target.getAttribute('role') || '').toLowerCase()] || 'part') : '',
      current: !!el.getAttribute('aria-current'), selected: el.getAttribute('aria-selected') === 'true',
      rel: clip(el.getAttribute('rel') || '', 40).toLowerCase(), lang: clip(el.getAttribute('hreflang') || (tag === 'a' ? el.getAttribute('lang') : '') || '', 12).toLowerCase(),
      searchbox: tag === 'input' && ((el.getAttribute('type') || '').toLowerCase() === 'search' || (el.getAttribute('role') || '').toLowerCase() === 'searchbox' || el.getAttribute('enterkeyhint') === 'search'),
      options: tag === 'select' ? [...el.options].slice(0, 12).map((o) => clip(o.text, 24)) : [],
      icon: !clip(el.innerText || '', 4) && !!(el.querySelector && el.querySelector('svg,img,i,span')), bars: !!el.querySelector && r.width <= 160 && barsIn(el), avatar: !!round,
      y: Math.round(r.top + window.scrollY) };
  };
  const kindOf = (el, tag, type, role, hint) => {
    if (hint) return hint;
    if (tag === 'a') return 'link';
    if (tag === 'button') return (type === 'submit' || (!el.getAttribute('type') && el.form)) ? 'submit' : 'button';
    if (tag === 'input') {
      if (type === 'submit' || type === 'image') return 'submit';
      if (type === 'button' || type === 'reset') return 'button';
      if (type === 'file') return 'file';
      if (type === 'checkbox' || type === 'radio') return type;
      return 'field';
    }
    if (tag === 'select') return 'select';
    if (tag === 'textarea' || el.isContentEditable) return 'field';
    if (tag === 'summary') return 'summary';
    if (tag === 'label') return 'label';
    if (role) return role;
    if (el.hasAttribute('onclick')) return 'onclick';
    return 'focusable';
  };
  const add = (el, hint) => {
    if (seen.has(el) || out.length >= MAX) return;
    seen.add(el);
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || (tag === 'input' ? 'text' : '')).toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    const r = el.getBoundingClientRect();
    const cs = window.getComputedStyle(el);
    let visible = !(cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.05
      || r.width < 2 || r.height < 2);
    const inView = r.right > 0 && r.bottom > 0 && r.left < vw && r.top < vh;
    let covered = false;
    if (visible && inView) {
      const cx = Math.min(vw - 1, Math.max(0, r.left + r.width / 2));
      const cy = Math.min(vh - 1, Math.max(0, r.top + r.height / 2));
      const hit = document.elementFromPoint(cx, cy);
      covered = !!hit && !(hit === el || el.contains(hit) || hit.contains(el) || (hit.shadowRoot && hit.contains(el))
        || (el.getRootNode && el.getRootNode().host === hit));
    }
    const n = out.length;
    try { el.setAttribute('data-elvin-dom', String(n)); } catch (e) {}
    out.push({
      dom: n, tag, type, role, kind: kindOf(el, tag, type, role, hint),
      text: textOf(el, tag, type), label: labelOf(el),
      placeholder: clip(el.getAttribute('placeholder') || '', 120),
      name: clip(el.getAttribute('name') || '', 80), id_attr: clip(el.id || '', 80),
      href: tag === 'a' && el.href ? String(el.href).slice(0, 800) : null,
      onclick: clip(el.getAttribute('onclick') || '', 300),
      form_action: el.form && el.form.action ? String(el.form.action).slice(0, 400) : null,
      form_method: el.form ? (el.form.getAttribute('method') || 'get').toLowerCase() : null,
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      checked: (type === 'checkbox' || type === 'radio') ? !!el.checked : null,
      box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
      visible, in_viewport: inView, covered,
      font: Math.round(parseFloat(cs.fontSize) || 0), nav: navOf(el, tag, r),
    });
  };
  roots.forEach((root) => { try { root.querySelectorAll(SEL).forEach((el) => add(el)); } catch (e) {} });
  // elements made clickable by script (cursor: pointer) - outermost only, bounded
  const all = document.body ? document.body.getElementsByTagName('*') : [];
  let checked = 0;
  for (const el of all) {
    if (out.length >= MAX || checked++ > 5000) break;
    if (seen.has(el)) continue;
    const tag = el.tagName;
    if (!['DIV', 'SPAN', 'LI', 'IMG', 'SVG', 'I', 'P', 'TD', 'TR', 'H1', 'H2', 'H3', 'H4', 'SECTION', 'ARTICLE', 'FIGURE'].includes(tag)) continue;
    let cs;
    try { cs = window.getComputedStyle(el); } catch (e) { continue; }
    if (cs.cursor !== 'pointer') continue;
    const p = el.parentElement;
    if (p && window.getComputedStyle(p).cursor === 'pointer') continue;
    if (el.querySelector(SEL)) continue;
    add(el, 'pointer');
  }
  const overlays = overlayRoots.slice(0, 20).map(({ node, modal, pos }) => {
    const r = node.getBoundingClientRect(), cs = window.getComputedStyle(node);
    const w = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0)), h = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
    return { modal, pos, visible: cs.display !== 'none' && cs.visibility !== 'hidden' && w > 2 && h > 2, text: clip(node.innerText || '', 400), label: labelOf(node),
      hints: hintsOf(node).slice(0, 6), box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)], covers: Math.round(100 * w * h / Math.max(1, vw * vh)) / 100 };
  });
  // what the page says outside its links, menus and pop-ups (data: "did we arrive?" is judged from it)
  const passages = [];
  if (document.body) {
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const done = new Set();
    for (let n = walk.nextNode(), i = 0; n && i < 4000 && passages.length < 120; n = walk.nextNode(), i++) {
      if (n.data.trim().length < 2) continue;
      const box = n.parentElement && n.parentElement.closest('p,li,td,th,dd,dt,h1,h2,h3,h4,h5,h6,blockquote,figcaption,label,pre,div,section,article');
      if (!box || done.has(box) || n.parentElement.closest('a,button,nav,footer,script,style,noscript,select,textarea,[role=navigation],[role=button]')) continue;
      done.add(box);
      if (around(box).over >= 0 || box.getBoundingClientRect().height < 2) continue;
      const text = clip([...box.childNodes].filter((c) => c.nodeType === 3 || !/^(DIV|SECTION|ARTICLE|UL|OL|TABLE|NAV|P)$/.test(c.nodeName)).map((c) => c.innerText ?? c.textContent).join(' '), 400);
      if (text) passages.push(text);
    }
  }
  return {
    passages, overlays, headings: [...document.querySelectorAll('h1,h2,[role=heading]')].filter((h) => h.getBoundingClientRect().height > 0).slice(0, 6).map((h) => clip(h.innerText, 120)),
    elements: out, viewport: { w: vw, h: vh }, scroll: { x: Math.round(window.scrollX), y: Math.round(window.scrollY) },
    doc: { w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight },
    title: document.title, url: location.href,
  };
}
"""


# ----------------------------------------------------------------------------------------------- merge
def _norm(text: str | None) -> str:
    return _WS.sub(" ", (text or "").lower()).strip()


def _strip_slash(url: str | None) -> str | None:
    if not url:
        return url
    return url[:-1] if url.endswith("/") and urlsplit(url).path not in ("", "/") else url


def merge(source: dict[str, Any] | None, dom: dict[str, Any] | None) -> dict[str, Any]:
    """Merge source items into DOM elements and number everything.

    Returns ``{"elements": [...], "nav_targets": [...], "viewport", "scroll", "counts"}``. Each element:
    ``id, kind, tag, text, label, href, box, visible, in_viewport, covered, sources, line, dom, ...``.
    """
    dom = dom or {}
    dom_items: list[dict[str, Any]] = [dict(e) for e in (dom.get("elements") or [])]
    for e in dom_items:
        e["sources"] = ["dom"]
        e["line"] = None
        e["action_url"] = None
    by_href: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    by_text: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in dom_items:
        if e.get("href"):
            by_href.setdefault(_strip_slash(e["href"]) or "", []).append(e)
        if e.get("id_attr"):
            by_id.setdefault(e["id_attr"], e)
        if e.get("name"):
            by_name.setdefault(e["name"], []).append(e)
        for label in {e.get("text"), e.get("label"), e.get("placeholder")}:
            key = (e.get("tag", ""), _norm(label))
            if key[1]:
                by_text.setdefault(key, []).append(e)
    extra: list[dict[str, Any]] = []
    matched: set[int] = set()

    def pick(cands: list[dict[str, Any]] | None) -> dict[str, Any] | None:
        for c in cands or []:
            if id(c) not in matched:
                return c
        return (cands or [None])[0]

    for item in (source or {}).get("items", []):
        target: dict[str, Any] | None = None
        attr_id = item.attrs.get("id")
        if attr_id and attr_id in by_id:
            target = by_id[attr_id]
        elif item.href and not item.href.startswith("#") and _strip_slash(item.href) in by_href:
            target = pick(by_href[_strip_slash(item.href) or ""])
        elif item.attrs.get("name") and item.kind in ("field", "select", "file", "checkbox", "radio") \
                and item.attrs["name"] in by_name:
            target = pick(by_name[item.attrs["name"]])
        else:
            key = (item.tag, _norm(item.text))
            if key[1]:
                target = pick(by_text.get(key))
        if target is not None:
            matched.add(id(target))
            if "source" not in target["sources"]:
                target["sources"].append("source")
            target["line"] = target["line"] or item.line
            target["action_url"] = target["action_url"] or item.action_url
            continue
        if item.kind == "form":
            continue  # forms are listed separately
        extra.append({"dom": None, "tag": item.tag, "type": item.attrs.get("type", ""), "role": item.attrs.get("role", ""),
                      "kind": item.kind, "text": item.text, "label": item.attrs.get("aria-label") or item.attrs.get("title", ""),
                      "placeholder": item.attrs.get("placeholder", ""), "name": item.attrs.get("name", ""),
                      "id_attr": item.attrs.get("id", ""), "href": item.href, "onclick": item.attrs.get("onclick", "")[:300],
                      "form_action": None, "form_method": None, "disabled": "disabled" in item.attrs, "checked": None,
                      "box": None, "visible": False, "in_viewport": False, "covered": False, "font": 0,
                      "sources": ["source"], "line": item.line, "action_url": item.action_url})
    for e in dom_items:
        if e.get("onclick") and not e.get("action_url"):
            from_attr = _nav_targets(e["onclick"], dom.get("url") or "")
            e["action_url"] = from_attr[0] if from_attr else None

    def order(e: dict[str, Any]) -> tuple:
        box = e.get("box") or [0, 0, 0, 0]
        rank = 0 if (e.get("visible") and e.get("in_viewport") and not e.get("covered")) else \
            1 if (e.get("visible") and e.get("in_viewport")) else 2 if e.get("visible") else 3 if e.get("dom") is not None else 4
        return (rank, round(box[1] / 12), box[0])

    elements = sorted(dom_items, key=order) + extra
    for n, e in enumerate(elements, start=1):
        e["id"] = n
    forms = [i.public() for i in (source or {}).get("items", []) if i.kind == "form"]
    counts = {"total": len(elements), "dom": len(dom_items), "source": len((source or {}).get("items", [])),
              "source_only": len(extra), "visible": sum(1 for e in elements if e.get("visible") and e.get("in_viewport")),
              "both": sum(1 for e in elements if len(e.get("sources", [])) > 1)}
    return {"elements": elements, "nav_targets": (source or {}).get("nav_targets", []), "forms": forms[:50],
            "viewport": dom.get("viewport") or {"w": 0, "h": 0}, "scroll": dom.get("scroll") or {"x": 0, "y": 0},
            "doc": dom.get("doc") or {}, "overlays": dom.get("overlays") or [], "headings": dom.get("headings") or [],
            "passages": dom.get("passages") or [],
            "counts": counts,
            "source_stats": (source or {}).get("stats", {})}


def compact(e: dict[str, Any], *, with_box: bool = True) -> dict[str, Any]:
    """Small JSON for the model context (the AI must not be flooded)."""
    out: dict[str, Any] = {"id": e["id"], "kind": e.get("kind")}
    text = e.get("text") or e.get("label") or e.get("placeholder") or e.get("name") or ""
    if text:
        out["text"] = text[:80]
    if e.get("label") and e.get("label") != text:
        out["label"] = e["label"][:60]
    if e.get("href") and e.get("kind") == "link":
        out["href"] = e["href"][:140]
    if e.get("action_url"):
        out["goes_to"] = e["action_url"][:140]
    if with_box and e.get("box") and e.get("visible"):
        out["box"] = e["box"]
    if not (e.get("visible") and e.get("in_viewport")):
        out["onscreen"] = False
    if e.get("covered"):
        out["covered"] = True
    if e.get("disabled"):
        out["disabled"] = True
    out["src"] = "+".join(e.get("sources", []))
    return out
