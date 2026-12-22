"""Search engines of the built-in browser's address bar (a per-user setting, ``user.prefs["browser"]``).

The address bar decides "address or search" (:func:`app.services.browser.netguard.normalize_user_input`); a search
opens the chosen engine's normal results page in the tab - an ordinary page load through the SSRF proxy.

:data:`DEFAULT_ENGINE` is the engine that served the embedded browser a normal results page in the real-site
checks of December 2026: Bing. DuckDuckGo (its "bots use DuckDuckGo too" puzzle / 418 page), Brave Search (captcha),
Google (/sorry) and Startpage (abuse block) answered the headless browser with bot checks; the user can still pick
any of them, and a bot check is reported honestly (blockpage.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlsplit


@dataclass(frozen=True)
class Engine:
    key: str
    name: str
    template: str  # "{q}" = the URL-encoded query
    hosts: tuple[str, ...]  # registrable host names (any subdomain matches)
    paths: tuple[str, ...]  # results-page paths
    params: tuple[str, ...] = ("q",)  # query parameters that carry the search terms

    def url(self, query: str) -> str:
        return self.template.format(q=quote_plus(" ".join((query or "").split())[:400]))

    def public(self) -> dict[str, str]:
        return {"key": self.key, "name": self.name, "home": f"https://{self.template.split('/')[2]}/"}


ENGINES: dict[str, Engine] = {e.key: e for e in (
    Engine("bing", "Bing", "https://www.bing.com/search?q={q}", ("bing.com",), ("/search",)),
    Engine("brave", "Brave Search", "https://search.brave.com/search?q={q}", ("search.brave.com",), ("/search",)),
    Engine("duckduckgo", "DuckDuckGo", "https://duckduckgo.com/?q={q}", ("duckduckgo.com",), ("/", "/html/", "/lite/")),
    Engine("google", "Google", "https://www.google.com/search?q={q}", ("google.com",), ("/search",)),
    Engine("startpage", "Startpage", "https://www.startpage.com/do/search?q={q}", ("startpage.com",),
           ("/do/search", "/sp/search", "/search"), ("q", "query")),
)}
DEFAULT_ENGINE = "bing"


def normalize_engine(value: Any) -> str:
    """A known engine key (case-insensitive), else :data:`DEFAULT_ENGINE`."""
    key = str(value or "").strip().lower()
    return key if key in ENGINES else DEFAULT_ENGINE


def search_url(engine: str | None, query: str) -> str:
    return ENGINES[normalize_engine(engine)].url(query)


def _host_matches(host: str, names: tuple[str, ...]) -> bool:
    return any(host == n or host.endswith("." + n) for n in names)


def engine_of(url: str) -> str | None:
    """The engine whose site ``url`` is on (any page of it), or None."""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return None
    for engine in ENGINES.values():
        if _host_matches(host, engine.hosts):
            return engine.key
    return None


def query_of(url: str) -> str | None:
    """The search terms of an engine's results URL (``?q=...``), or None for any other page."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return None
    key = engine_of(url)
    if key is None:
        return None
    engine = ENGINES[key]
    path = parts.path or "/"
    if not any(path == p or (p != "/" and path.startswith(p)) for p in engine.paths):
        return None
    values = parse_qs(parts.query)
    for name in engine.params:
        terms = " ".join((values.get(name) or [""])[0].split())
        if terms:
            return terms[:400]
    return None


def public_list() -> list[dict[str, str]]:
    return [e.public() for e in ENGINES.values()]
