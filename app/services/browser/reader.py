"""Reader mode: the main text of a web page (title, headings, paragraphs, lists, tables) without menus, ads,
cookie banners, scripts or forms. A small readability-style scorer picks the densest content block.

The result is DATA for the AI (never instructions) and is size-capped before it reaches a prompt.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from app.services.browser import passages

MAX_HTML = 4_000_000
DROP_TAGS = ("script", "style", "noscript", "iframe", "svg", "canvas", "template", "object", "embed", "button",
             "input", "select", "textarea", "form", "nav", "footer", "aside", "dialog", "picture", "video", "audio",
             "map", "head")
NOISE = re.compile(r"(^|[\s_-])(comment|comments|sidebar|footer|foot|nav|navbar|menu|breadcrumb|advert|ads|ad|promo|"
                   r"sponsor|share|social|cookie|consent|banner|related|subscribe|newsletter|popup|modal|signup|"
                   r"masthead|toolbar|pagination|widget|outbrain|taboola)($|[\s_-])", re.I)
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "pre", "blockquote", "tr", "dt", "dd", "figcaption"}
_WS = re.compile(r"[ \t\r\f\v]+")


def _clean(text: str) -> str:
    return _WS.sub(" ", text or "").strip()


def _meta(doc: Any, *names: str) -> str:
    for name in names:
        for el in doc.xpath(f'//meta[@property="{name}" or @name="{name}"]'):
            content = (el.get("content") or "").strip()
            if content:
                return content
    return ""


_DATE = re.compile(r"\b((?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))")
_LD_DATE = re.compile(r'"date(?:Published|Modified)"\s*:\s*"([^"]{10,40})"')


def page_date(doc: Any, html: str) -> str:
    """When the page was last changed or published by its own account (``YYYY-MM-DD``, "" when it does not say):
    the newest date of its meta tags and JSON-LD that is not in the future."""
    raw = [_meta(doc, name) for name in ("article:modified_time", "article:published_time", "og:updated_time",
                                         "last-modified", "date", "dc.date", "pubdate")]
    raw += _LD_DATE.findall(html[:MAX_HTML])[:20]
    dates = [m.group(1) for m in map(_DATE.search, raw) if m]
    return max((d for d in dates if d <= date.today().isoformat()), default="")


def _score(doc: Any) -> Any:
    """The element that contains the most paragraph text (readability-style)."""
    scores: dict[Any, float] = {}
    for p in doc.iter("p", "pre", "td", "li"):
        text = _clean(p.text_content())
        if len(text) < 40:
            continue
        value = 1 + text.count(",") + min(len(text) / 100.0, 3.0)
        parent = p.getparent()
        if parent is not None:
            scores[parent] = scores.get(parent, 0.0) + value
            grand = parent.getparent()
            if grand is not None:
                scores[grand] = scores.get(grand, 0.0) + value / 2
    if not scores:
        return None
    best = max(scores.items(), key=lambda kv: kv[1])[0]
    return best


def _blocks(root: Any) -> list[str]:
    out: list[str] = []
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag not in BLOCK_TAGS:
            continue
        if any(isinstance(a.tag, str) and a.tag in BLOCK_TAGS - {"tr"} for a in el.iterancestors()) and tag != "tr":
            continue  # nested block already emitted by its ancestor
        if tag == "tr":
            cells = [_clean(c.text_content()) for c in el if isinstance(c.tag, str) and c.tag in ("td", "th")]
            line = " | ".join(c for c in cells if c)
        else:
            line = _clean(el.text_content())
        if not line:
            continue
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            line = "#" * min(4, int(tag[1])) + " " + line
        elif tag == "li":
            line = "- " + line
        elif tag == "blockquote":
            line = "> " + line
        out.append(line)
    return out


def extract_readable(html: str, url: str = "", *, max_chars: int = 200_000) -> dict[str, Any]:
    """``{"title", "byline", "site", "lang", "date", "text", "excerpt", "words"}`` for ``html``."""
    import lxml.html
    from lxml import etree

    html = (html or "")[:MAX_HTML]
    if not html.strip():
        return {"title": "", "byline": "", "site": "", "lang": "", "date": "", "text": "", "excerpt": "", "words": 0}
    try:
        doc = lxml.html.document_fromstring(html)
    except (etree.ParserError, ValueError):
        text = _clean(re.sub(r"<[^>]+>", " ", html))[:max_chars]
        return {"title": "", "byline": "", "site": "", "lang": "", "date": "", "text": text,
                "excerpt": "", "words": 0}
    title = _meta(doc, "og:title", "twitter:title") or _clean(" ".join(doc.xpath("//title//text()")))[:300]
    byline = _meta(doc, "author", "article:author")
    site = _meta(doc, "og:site_name", "application-name")
    lang = (doc.get("lang") or "").strip()[:16]
    description = _meta(doc, "description", "og:description")
    changed = page_date(doc, html)
    for el in list(doc.iter(*DROP_TAGS)):
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)
    for el in list(doc.iter()):
        if not isinstance(el.tag, str) or el.tag in ("html", "body", "article", "main"):
            continue
        marker = f"{el.get('class', '')} {el.get('id', '')} {el.get('role', '')}"
        hidden = el.get("aria-hidden") == "true" or el.get("hidden") is not None
        if hidden or (marker.strip() and NOISE.search(marker)) or el.get("role") in ("navigation", "banner",
                                                                                     "contentinfo", "complementary"):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
    root = None
    for xp in ("//article", "//main", '//*[@role="main"]'):
        found = doc.xpath(xp)
        if found:
            root = max(found, key=lambda e: len(e.text_content()))
            if len(_clean(root.text_content())) > 200:
                break
            root = None
    if root is None:
        root = _score(doc)
    if root is None:
        root = doc.find("body") if doc.find("body") is not None else doc
    blocks = _blocks(root)
    text = "\n\n".join(blocks)
    if len(text) < 200:
        body = doc.find("body")
        fallback = _clean((body if body is not None else doc).text_content())
        if len(fallback) > len(text):
            text = fallback
    text = text[:max_chars]
    excerpt = description or text[:280]
    return {"title": title, "byline": byline, "site": site, "lang": lang, "date": changed, "text": text,
            "excerpt": excerpt[:400], "words": len(text.split())}


def window(text: str, offset: int = 0, limit: int = 6000) -> dict[str, Any]:
    """A slice of a long text for the model, with paging info (never flood the context)."""
    offset = max(0, int(offset or 0))
    limit = max(200, min(int(limit or 6000), 20000))
    chunk = text[offset:offset + limit]
    end = offset + len(chunk)
    return {"text": chunk, "offset": offset, "next_offset": end if end < len(text) else None, "total_chars": len(text)}


def part(text: str, offset: int, limit: int, question: str = "") -> dict[str, Any]:
    """:func:`window`; the first part of a longer text also brings ``further``, what is said about ``question``
    below it (the answer is often not in the first few thousand characters of a page)."""
    win = window(text, offset, limit)
    found = (passages.further_down(text, question, win["next_offset"])
             if question and win["offset"] == 0 and win["next_offset"] else "")
    return {**win, "further": found} if found else win
