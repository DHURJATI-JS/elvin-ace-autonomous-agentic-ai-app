"""SSRF-safe outbound HTTP for everything the AI fetches (web search, pages, downloads, feeds, market data).

Rules (all enforced on every redirect hop):

* only ``http``/``https``; no credentials in the URL; ports 80/443/8080/8443 or any >1024 except known internal ones;
* the host name is resolved ONCE here and every resolved address must be public: loopback, private (RFC1918),
  link-local (incl. 169.254.169.254 cloud metadata), CGNAT, multicast, reserved and unspecified addresses are refused,
  as are odd numeric host forms (decimal / octal / hex IPv4);
* the connection goes to the vetted IP (DNS rebinding cannot swap it), with the original Host header and TLS SNI;
* redirects are followed manually (max 5), each one re-validated; response size and time are capped.

``allow_private=True`` permits RFC1918 LAN addresses (never loopback/link-local/metadata) for trusted LAN calls.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ElvinAce/1.0 "
              "Safari/537.36")
MAX_REDIRECTS = 5
BLOCKED_PORTS = {0, 22, 23, 25, 110, 135, 139, 143, 445, 3306, 3310, 5432, 6379, 6390, 5544, 3320, 11211, 27017,
                 8000, 8001, 8777, 12434, 18091, 18601, 18611, 14124, 18083}
#: The only ports at or below 1024 a fetch may use (web ports); everything else there (FTP, DNS, SMTP...) is refused.
WEB_PORTS = {80, 443, 8080, 8443}


class UnsafeURL(ValueError):
    """The URL is not allowed (scheme, host, port or resolved address)."""


@dataclass
class SafeResponse:
    status_code: int
    headers: dict[str, str]
    content: bytes
    url: str
    redirects: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        ctype = self.headers.get("content-type", "")
        charset = "utf-8"
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        import json

        return json.loads(self.content)


def _numeric_trick(host: str) -> bool:
    """Hosts like ``2130706433``, ``0x7f.1``, ``017.0.0.1`` that browsers treat as IPv4."""
    parts = host.split(".")
    if all(p.isdigit() for p in parts) and len(parts) < 4:
        return True
    for p in parts:
        lp = p.lower()
        if lp.startswith("0x") or (len(p) > 1 and p.startswith("0") and p.isdigit()):
            return True
    return False


def ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool = False) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return False  # CGNAT
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("169.254.0.0/16"):
        return False
    if ip.is_private:
        return allow_private
    return ip.is_global


def check_url_syntax(url: str) -> tuple[str, str, int]:
    """Return (scheme, host, port) or raise UnsafeURL."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise UnsafeURL("malformed URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeURL("only http(s) URLs are allowed")
    if parts.username or parts.password:
        raise UnsafeURL("credentials in URLs are not allowed")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise UnsafeURL("missing host")
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise UnsafeURL("local host names are not allowed")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeURL("bad port") from exc
    if port in BLOCKED_PORTS or (port <= 1024 and port not in WEB_PORTS):
        raise UnsafeURL(f"port {port} is not allowed")
    if _numeric_trick(host):
        raise UnsafeURL("numeric host forms are not allowed")
    return scheme, host, port


async def resolve_public(host: str, port: int, *, allow_private: bool = False) -> list[str]:
    """Resolve ``host`` and return its addresses if ALL are allowed (else raise)."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not ip_is_public(literal, allow_private=allow_private):
            raise UnsafeURL("address not allowed")
        return [str(literal)]
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=8)
    except (TimeoutError, OSError) as exc:
        raise UnsafeURL(f"cannot resolve {host}") from exc
    addrs = sorted({info[4][0] for info in infos})
    if not addrs:
        raise UnsafeURL(f"cannot resolve {host}")
    for addr in addrs:
        if not ip_is_public(ipaddress.ip_address(addr.split("%")[0]), allow_private=allow_private):
            raise UnsafeURL(f"{host} resolves to a non-public address")
    return addrs


async def validate_public_url(url: str, *, allow_private: bool = False) -> str:
    """Raise UnsafeURL unless ``url`` is safe to fetch; returns the normalised URL."""
    _, host, port = check_url_syntax(url)
    await resolve_public(host, port, allow_private=allow_private)
    return url.strip()


async def safe_request(method: str, url: str, *, headers: dict[str, str] | None = None, data: Any = None,
                       json_body: Any = None, timeout: float = 20.0, max_bytes: int = 15 * 1024 * 1024,
                       allow_private: bool = False, follow_redirects: bool = True) -> SafeResponse:
    """Fetch ``url`` with all SSRF rules applied. Raises UnsafeURL or httpx.HTTPError."""
    redirects: list[str] = []
    current = url.strip()
    send_headers = {"User-Agent": DEFAULT_UA, "Accept-Language": "en-US,en;q=0.9"}
    send_headers.update(headers or {})
    for _hop in range(MAX_REDIRECTS + 1):
        scheme, host, port = check_url_syntax(current)
        addrs = await resolve_public(host, port, allow_private=allow_private)
        ip = addrs[0]
        parts = urlsplit(current)
        ip_host = f"[{ip}]" if ":" in ip else ip
        default_port = 443 if scheme == "https" else 80
        netloc = ip_host if port == default_port else f"{ip_host}:{port}"
        pinned = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
        host_header = host if port == default_port else f"{host}:{port}"
        req_headers = {**send_headers, "Host": host_header}
        extensions = {"sni_hostname": host} if scheme == "https" else {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=8.0), follow_redirects=False,
                                     verify=True, trust_env=False) as client:
            request = client.build_request(method, pinned, headers=req_headers, data=data, json=json_body,
                                           extensions=extensions)
            response = await client.send(request, stream=True)
            try:
                if follow_redirects and response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise UnsafeURL("redirect without location")
                    redirects.append(current)
                    current = urljoin(current, location)
                    if response.status_code == 303:
                        method, data, json_body = "GET", None, None
                    continue
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise UnsafeURL(f"response larger than {max_bytes // (1024 * 1024)} MB")
                    chunks.append(chunk)
                return SafeResponse(response.status_code, {k.lower(): v for k, v in response.headers.items()},
                                    b"".join(chunks), current, redirects)
            finally:
                await response.aclose()
    raise UnsafeURL("too many redirects")


async def safe_get(url: str, **kwargs: Any) -> SafeResponse:
    return await safe_request("GET", url, **kwargs)
