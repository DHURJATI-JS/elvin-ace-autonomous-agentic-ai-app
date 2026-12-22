"""The single outbound-HTTP seam of the insights package (always ``app.services.safe_http``: SSRF-safe, size and
time capped) and web search.

Web search uses the registry tool ``web.search`` (browser module) when it is registered, else the DuckDuckGo HTML
endpoint through safe_http. Tests monkeypatch :func:`fetch` / :func:`web_search`.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlsplit

import regex as re

from app.services import safe_http
from app.services.insights.common import one_line, safe_url, strip_html

logger = logging.getLogger(__name__)

FEED_MAX_BYTES = 6 * 1024 * 1024
DDG_URL = "https://html.duckduckgo.com/html/?q={q}"


async def fetch(url: str, *, timeout: float = 25.0, max_bytes: int = FEED_MAX_BYTES,
                headers: dict[str, str] | None = None) -> safe_http.SafeResponse:
    """GET ``url`` with every SSRF rule applied (raises safe_http.UnsafeURL / httpx.HTTPError)."""
    return await safe_http.safe_get(url, timeout=timeout, max_bytes=max_bytes, headers=headers)


# ----------------------------------------------------------------------------- web search
def _normalize_results(raw: Any, limit: int) -> list[dict[str, str]]:
    items: list[Any]
    if isinstance(raw, dict):
        items = raw.get("results") or raw.get("items") or raw.get("hits") or []
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = safe_url(item.get("url") or item.get("link") or item.get("href"))
        if not url or url in seen:
            continue
        seen.add(url)
        title = one_line(item.get("title") or item.get("name") or url, 200)
        snippet = strip_html(str(item.get("snippet") or item.get("description") or item.get("body")
                                 or item.get("text") or item.get("content") or ""), 400)
        out.append({"title": title, "url": url, "snippet": snippet})
        if len(out) >= limit:
            break
    return out


def parse_ddg_html(page: str, limit: int = 8) -> list[dict[str, str]]:
    """Organic results of DuckDuckGo's HTML endpoint (ads are skipped, redirect links decoded)."""
    results: list[dict[str, str]] = []
    try:
        from lxml import html as lxml_html

        doc = lxml_html.fromstring(page)
        blocks = doc.xpath('//div[contains(concat(" ", normalize-space(@class), " "), " result ")]')
        for block in blocks:
            cls = block.get("class") or ""
            if "result--ad" in cls:
                continue
            links = block.xpath('.//a[contains(@class, "result__a")]')
            if not links:
                continue
            href = links[0].get("href") or ""
            title = links[0].text_content()
            snippets = block.xpath('.//*[contains(@class, "result__snippet")]')
            snippet = snippets[0].text_content() if snippets else ""
            results.append({"href": href, "title": title, "snippet": snippet})
    except Exception:  # noqa: BLE001 - lxml missing or odd markup: regex fallback
        for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=class="result__a"|$)',
                             page, re.S):
            sn = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', m.group(3), re.S)
            results.append({"href": m.group(1), "title": strip_html(m.group(2)),
                            "snippet": strip_html(sn.group(1)) if sn else ""})
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for r in results:
        href = r["href"].replace("&amp;", "&")
        if "duckduckgo.com/y.js" in href or "ad_domain=" in href:
            continue  # sponsored result
        if href.startswith("//"):
            href = "https:" + href
        if "duckduckgo.com/l/" in href:
            target = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
            href = target or href
        url = safe_url(href)
        if not url or url in seen or "duckduckgo.com" in urlsplit(url).netloc:
            continue
        seen.add(url)
        out.append({"title": one_line(strip_html(r["title"]), 200) or url, "url": url,
                    "snippet": strip_html(r["snippet"], 400)})
        if len(out) >= limit:
            break
    return out


async def web_search(query: str, *, limit: int = 6, tool_ctx: Any = None) -> list[dict[str, str]]:
    """``[{"title", "url", "snippet"}]`` for ``query`` - registry ``web.search`` first, DuckDuckGo HTML fallback.

    Never raises: search problems return an empty list (callers say so instead of inventing sources)."""
    query = one_line(query, 300)
    if not query:
        return []
    try:
        from app.skills import tools as registry

        if "web.search" in registry.TOOLS:
            ctx = tool_ctx or registry.ToolContext()
            res = await registry.call("web.search", ctx, {"query": query, "limit": min(10, max(1, limit))})
            found = _normalize_results(res, limit)
            if found:
                return found
    except Exception as exc:  # noqa: BLE001 - fall back to DuckDuckGo
        logger.info("web.search tool failed (%s); using DuckDuckGo HTML", exc)
    try:
        resp = await fetch(DDG_URL.format(q=quote_plus(query)), timeout=20.0, max_bytes=2 * 1024 * 1024,
                           headers={"Accept": "text/html"})
        if resp.status_code != 200:
            return []
        return parse_ddg_html(resp.text, limit)
    except Exception as exc:  # noqa: BLE001 - search returns [] instead
        logger.info("DuckDuckGo search failed: %s", exc)
        return []
