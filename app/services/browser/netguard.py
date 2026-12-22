"""URL rules for the built-in browser (defence in depth on top of the SSRF proxy).

* Top-level navigations: only ``http``/``https`` (and ``about:blank``); ``file:``, ``chrome:``, ``javascript:``,
  ``view-source:``, ``data:`` ... are refused; credentials in URLs, local host names, numeric host tricks and
  internal ports are refused (``safe_http.check_url_syntax``) and the host must resolve to public addresses only.
* Sub-requests (Playwright ``route``): ad/tracker hosts are blocked, literal private/loopback/link-local IPs and
  local host names are blocked, odd schemes are blocked. The proxy enforces the same rules on the resolved IPs,
  so DNS rebinding cannot get around them.
* Tests may allow ONE loopback port for a fixture server with :func:`allow_loopback_for_tests` (refused outside
  ``APP_ENV=test``).
"""

from __future__ import annotations

import contextlib
import ipaddress
from collections.abc import Iterator
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.services.browser import engines
from app.services.browser.blocklist import is_blocked_host
from app.services.safe_http import BLOCKED_PORTS, UnsafeURL, check_url_syntax, ip_is_public, resolve_public

#: Schemes a page may load sub-resources from without touching the network.
LOCAL_SCHEMES = {"data", "blob", "about"}
#: Schemes that are always refused (navigation and sub-requests).
REFUSED_SCHEMES = {"file", "chrome", "chrome-extension", "chrome-untrusted", "chrome-search", "chrome-devtools",
                   "devtools", "javascript", "view-source", "filesystem", "ftp", "edge", "brave", "opera",
                   "moz-extension", "resource", "jar", "intent", "ms-settings", "vbscript", "smb", "ssh"}

#: Loopback ports a TEST fixture server may use (never set outside APP_ENV=test).
_TEST_LOOPBACK_PORTS: set[int] = set()


class NavigationRefused(ValueError):
    """The URL may not be opened in the built-in browser (the message is safe to show)."""


@contextlib.contextmanager
def allow_loopback_for_tests(port: int) -> Iterator[None]:
    """Let the browser reach ``127.0.0.1:<port>`` (a fixture server) - tests only."""
    if not get_settings().is_test:
        raise RuntimeError("loopback access is only available to the test suite")
    _TEST_LOOPBACK_PORTS.add(int(port))
    try:
        yield
    finally:
        _TEST_LOOPBACK_PORTS.discard(int(port))


def fixture_loopback_allowed(host: str, port: int) -> bool:
    """True only for an allow-listed test fixture port on 127.0.0.1/localhost (and only under APP_ENV=test)."""
    if not _TEST_LOOPBACK_PORTS or int(port) not in _TEST_LOOPBACK_PORTS:
        return False
    if not get_settings().is_test:
        return False
    return host.strip("[]").lower() in ("127.0.0.1", "localhost", "::1")


def allow_private() -> bool:
    return bool(get_settings().BROWSER_ALLOW_PRIVATE)


def scheme_of(url: str) -> str:
    head = (url or "").strip().split(":", 1)[0].lower()
    return head if ":" in (url or "") else ""


def normalize_user_input(text: str, engine: str | None = None, *, search: bool = False) -> str:
    """What the user typed in the address bar -> a URL. Search terms become a search on ``engine`` (the user's
    setting, :mod:`app.services.browser.engines`; default :data:`engines.DEFAULT_ENGINE`); ``search=True`` searches
    even for text that looks like an address ("Search with another engine")."""
    raw = (text or "").strip()
    if not raw:
        return "about:blank"
    if search:
        return engines.search_url(engine, raw[:400])
    lowered = raw.lower()
    if lowered == "about:blank":
        return "about:blank"
    if lowered.startswith(("http://", "https://")):
        return raw
    scheme = scheme_of(raw)
    if scheme and scheme in REFUSED_SCHEMES | LOCAL_SCHEMES:
        return raw  # refused later with a clear message
    first = raw.split("/", 1)[0]
    looks_like_host = (" " not in raw and "." in first and not first.endswith(".")
                       and all(part for part in first.split(":")[0].split(".")))
    if looks_like_host:
        return "https://" + raw
    return engines.search_url(engine, raw[:400])


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]").split("%")[0])
    except ValueError:
        return None


def check_navigation_syntax(url: str) -> tuple[str, str, int]:
    """Synchronous checks for a top-level navigation. Returns (scheme, host, port)."""
    url = (url or "").strip()
    if url.lower() == "about:blank":
        return "about", "", 0
    scheme = scheme_of(url)
    if scheme in REFUSED_SCHEMES or scheme in LOCAL_SCHEMES:
        raise NavigationRefused(f"'{scheme}:' pages cannot be opened in the built-in browser")
    if scheme not in ("http", "https"):
        raise NavigationRefused("only http(s) web pages can be opened")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NavigationRefused("bad port") from exc
    if fixture_loopback_allowed(host, port):
        return scheme, host, port
    try:
        return check_url_syntax(url)
    except UnsafeURL as exc:
        raise NavigationRefused(str(exc)) from exc


async def check_navigation(url: str) -> str:
    """Full check for a top-level navigation (syntax + public DNS). Returns the URL or raises NavigationRefused."""
    scheme, host, port = check_navigation_syntax(url)
    if scheme == "about":
        return "about:blank"
    if fixture_loopback_allowed(host, port):
        return url.strip()
    if is_blocked_host(host):
        raise NavigationRefused(f"{host} is on the ad/tracker block list")
    try:
        await resolve_public(host, port, allow_private=allow_private())
    except UnsafeURL as exc:
        raise NavigationRefused(str(exc)) from exc
    return url.strip()


def request_verdict(url: str, *, adblock: bool = True) -> str | None:
    """Why a sub-request must be blocked (``"ad"``, ``"scheme"``, ``"private"``, ``"port"``), or None to allow it.

    Cheap and synchronous (no DNS): the proxy re-checks the resolved address of every connection.
    """
    scheme = scheme_of(url)
    if scheme in LOCAL_SCHEMES:
        return None
    if scheme not in ("http", "https", "ws", "wss"):
        return "scheme"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port or (443 if scheme in ("https", "wss") else 80)
    except ValueError:
        return "scheme"
    if not host:
        return "scheme"
    if fixture_loopback_allowed(host, port):
        return None
    if adblock and is_blocked_host(host):
        return "ad"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "private"
    if port in BLOCKED_PORTS:
        return "port"
    literal = _literal_ip(host)
    if literal is not None and not ip_is_public(literal, allow_private=allow_private()):
        return "private"
    return None
