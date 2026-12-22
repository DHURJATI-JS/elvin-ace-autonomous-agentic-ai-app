"""Is this page a site's anti-bot block or challenge (not the content that was asked for)?

A small, maintainable set of signals, checked in this order:

1. **URL** of the page: known block / challenge pages (DuckDuckGo's ``/static-pages/home-error/418.html``, Google's
   ``/sorry/``, Startpage's ``error-pages/blocked``, Cloudflare's ``/cdn-cgi/challenge-platform/`` and Turnstile).
2. **Title**: strong challenge titles ("Just a moment...", "Captcha - Brave Search", "Verify you are human"...)
   count on their own; weak ones ("Access denied", "Too many requests"...) only with a bot status code.
3. **Status** of the main document: 429 (rate limited) on its own.
4. **In-page markers** (:data:`MARKER_JS`, run in the page after it loaded): challenges that keep the normal
   results URL and title - DuckDuckGo's "bots use DuckDuckGo too" puzzle, Bing's "One last step", the Cloudflare /
   PerimeterX / DataDome challenge widgets.

The result is shown to the user (banner: "This site blocks automated browsers") and given to the AI instead of
the block page's content. Nothing here tries to pass a check: the user opens the page in his own browser or uses
another search engine.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.services.browser import engines

#: (pattern over the full URL, what it is)
BLOCK_URLS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^https?://(?:[\w-]+\.)*duckduckgo\.com/static-pages/[^?#]*(?:418|error)", re.I),
     "DuckDuckGo's anti-bot page"),
    (re.compile(r"^https?://(?:[\w-]+\.)*google\.[a-z.]{2,6}/sorry/", re.I), "Google's unusual-traffic check"),
    (re.compile(r"^https?://(?:[\w-]+\.)*startpage\.com/sp/cdn/error-pages/blocked", re.I),
     "Startpage's abuse block"),
    (re.compile(r"^https?://(?:[\w-]+\.)*bing\.com/(?:turing/captcha|challenge)", re.I), "Bing's captcha"),
    (re.compile(r"^https?://search\.brave\.com/captcha", re.I), "Brave Search's captcha"),
    (re.compile(r"^https?://[^/]+/cdn-cgi/challenge-platform/", re.I), "a Cloudflare challenge"),
    (re.compile(r"^https?://challenges\.cloudflare\.com/", re.I), "a Cloudflare Turnstile check"),
    (re.compile(r"^https?://(?:[\w-]+\.)*captcha-delivery\.com/", re.I), "a DataDome captcha"),
)
#: Page titles that are a challenge whatever the status (matched on the lower-cased, space-normalised title). They
#: are anchored so that an article ABOUT captchas ("CAPTCHA - Wikipedia") is not taken for one.
STRONG_TITLES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^just a moment\W*$"), "a Cloudflare challenge"),
    (re.compile(r"^attention required!? \| cloudflare$"), "a Cloudflare block"),
    (re.compile(r"^checking your browser\b"), "a browser check"),
    (re.compile(r"^one more step\b"), "a Cloudflare challenge"),
    (re.compile(r"^captcha - brave search$"), "Brave Search's captcha"),
    (re.compile(r"^(?:are you a robot|robot check|bot check|bot verification|human verification)\W*$"),
     "a robot check"),
    (re.compile(r"\bverify(?:ing)? (?:that )?you are (?:a )?human\b"), "a human-verification check"),
    (re.compile(r"^pardon our interruption\W*$"), "a bot check"),
    (re.compile(r"^access to this page has been denied\W*$"), "a bot block"),
    (re.compile(r"^ddos-guard$"), "a DDoS-Guard check"),
    (re.compile(r"^(?:vercel )?security checkpoint$"), "a security checkpoint"),
)
#: Titles that mean a bot block only together with a bot status code (substring match).
WEAK_TITLES: tuple[str, ...] = ("captcha", "access denied", "access blocked", "request blocked", "blocked",
                                "too many requests", "rate limit", "unusual traffic", "error 1020", "error 1015",
                                "are you a robot")
BOT_STATUS = frozenset({403, 429, 503})
#: Known full-page challenge overlays (returns what it is, or null). Only small pages' text is read (a challenge
#: page is short); innerText ignores scripts, so a page that merely ships the overlay's code is not flagged.
MARKER_JS = """() => {
  const q = (s) => { try { return document.querySelector(s); } catch (e) { return null; } };
  if (q('.anomaly-modal__modal, .anomaly-modal__title, #anomaly-modal')) return "DuckDuckGo's bot challenge";
  if (q('#challenge-form, #challenge-running, #cf-challenge-running, #challenge-stage')) {
    return 'a Cloudflare challenge';
  }
  if (q('#px-captcha')) return 'a PerimeterX captcha';
  if (q('iframe[src*="captcha-delivery.com"]')) return 'a DataDome captcha';
  const body = document.body;
  if (!body || (body.textContent || '').length > 40000) return null;
  const text = (body.innerText || '').replace(/\\s+/g, ' ').toLowerCase();
  if (text.includes('bots use duckduckgo too')) return "DuckDuckGo's bot challenge";
  if (text.includes('one last step') && text.includes('solve the challenge')) return 'a "one last step" challenge';
  if (text.includes('verify you are human') || text.includes('verifying you are human')) {
    return 'a human-verification check';
  }
  return null;
}"""


def _host(url: str) -> str:
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def detect(url: str, *, status: int | None = None, title: str | None = None,
           marker: str | None = None) -> dict[str, Any] | None:
    """``{"reason", "signal", "host"}`` when the page is an anti-bot block/challenge, else None. ``marker`` is the
    result of :data:`MARKER_JS` in the page (when it was run)."""
    url = str(url or "")
    if not url.lower().startswith(("http://", "https://")):
        return None
    host = _host(url)
    for pattern, what in BLOCK_URLS:
        if pattern.search(url):
            return {"reason": what, "signal": "url", "host": host}
    if marker:
        return {"reason": str(marker)[:80], "signal": "page", "host": host}
    low = " ".join(str(title or "").lower().split())
    for pattern, what in STRONG_TITLES:
        if pattern.search(low):
            return {"reason": what, "signal": "title", "host": host}
    if status in BOT_STATUS and any(needle in low for needle in WEAK_TITLES):
        return {"reason": f"an access block (HTTP {status})", "signal": "status+title", "host": host}
    if status == 429:
        return {"reason": "rate limiting (HTTP 429)", "signal": "status", "host": host}
    return None


def intended_url(block_url: str, chain: list[str] | None = None, previous: str | None = None) -> str:
    """The page the user actually asked for when ``block_url`` answered instead: Google's ``continue=``, else the
    first URL of the redirect chain, else the previous page of the same site, else the block page itself."""
    try:
        query = parse_qs(urlsplit(block_url).query)
    except ValueError:
        query = {}
    cont = (query.get("continue") or [""])[0]
    if cont.lower().startswith(("http://", "https://")):
        return cont
    for candidate in [*(chain or [])[:1], previous]:
        if candidate and candidate != block_url and candidate.lower().startswith(("http://", "https://")) \
                and detect(candidate) is None and _same_site(candidate, block_url):
            return candidate
    return block_url


def _same_site(a: str, b: str) -> bool:
    ha, hb = _host(a), _host(b)
    return bool(ha and hb) and ha.split(".")[-2:] == hb.split(".")[-2:]


def describe(block: dict[str, Any]) -> dict[str, Any]:
    """The block as shown in the banner and given to the AI (adds the query to search elsewhere)."""
    url = block.get("intended_url") or block.get("url") or ""
    query = engines.query_of(url)
    return {**block, "query": query or (_host(url) or url)[:200], "engine": engines.engine_of(url),
            "is_search": query is not None}


def message(block: dict[str, Any]) -> str:
    """One line for the AI / the logs."""
    host = block.get("host") or "This site"
    return (f"{host} blocks automated browsers: it answered with {block.get('reason') or 'a bot check'} instead of "
            "the page. Nothing on it is the content you asked for. Try another search engine (browser.open with "
            "another engine's results URL), web.search / web.fetch, or ask the user to open it in their own browser.")
