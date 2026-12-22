"""SSRF boundary of the built-in browser: the in-process CONNECT/HTTP proxy and the URL rules.

The proxy resolves names itself (mock resolver here) and refuses unless EVERY address is public, then connects to
the vetted IP - so DNS rebinding cannot swap the target. Loopback is only reachable for an allow-listed test port.
"""


from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from app.services.browser import netguard
from app.services.browser.netguard import NavigationRefused
from app.services.browser.proxy import ProxyRefused, SafeProxy


def resolver_for(table: dict[str, list[str]]):
    calls: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        if host not in table:
            raise OSError("NXDOMAIN")
        return table[host]

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


async def _raw(port: int, payload: bytes, *, read: int = 4096) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    data = b""
    try:
        while len(data) < read:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=3)
            if not chunk:
                break
            data += chunk
    except TimeoutError:
        pass
    writer.close()
    return data


@pytest.fixture
async def proxy():
    resolve = resolver_for({
        "public.test": ["93.184.216.34"],
        "rebind.test": ["93.184.216.34", "127.0.0.1"],
        "metadata.test": ["169.254.169.254"],
        "lan.test": ["192.168.1.20"],
        "v6local.test": ["::1"],
        "mapped.test": ["::ffff:127.0.0.1"],
        "cgnat.test": ["100.64.1.1"],
    })
    p = SafeProxy(resolver=resolve)
    await p.start()
    yield p
    await p.stop()


@pytest.mark.parametrize("target,reason", [
    ("127.0.0.1:443", "address not allowed"),
    ("[::1]:443", "address not allowed"),
    ("localhost:443", "local host names"),
    ("rebind.test:443", "non-public"),
    ("metadata.test:80", "non-public"),
    ("169.254.169.254:80", "address not allowed"),
    ("lan.test:443", "non-public"),
    ("10.0.0.5:443", "address not allowed"),
    ("v6local.test:443", "non-public"),
    ("mapped.test:443", "non-public"),
    ("cgnat.test:443", "non-public"),
    ("2130706433:443", "numeric host"),
    ("public.test:6379", "port 6379"),
    ("public.test:8777", "port 8777"),
    ("doubleclick.net:443", "ad/tracker"),
    ("ads.doubleclick.net:443", "ad/tracker"),
])
async def test_connect_refusals(proxy, target, reason):
    reply = await _raw(proxy.port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    head = reply.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    assert head.startswith("HTTP/1.1 403"), head
    assert reason.lower() in head.lower() or reason.lower() in reply.decode("latin-1", "replace").lower()
    assert proxy.stats.refused >= 1


async def test_plain_http_to_loopback_is_refused_with_a_page(proxy):
    reply = await _raw(proxy.port, b"GET http://127.0.0.1:8777/api/approvals HTTP/1.1\r\nHost: 127.0.0.1:8777\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 403")
    assert b"X-Elvin-Blocked" in reply and b"Blocked by Elvin Ace network guard" in reply


async def test_non_http_absolute_targets_and_credentials_refused(proxy):
    reply = await _raw(proxy.port, b"GET ftp://public.test/x HTTP/1.1\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 400")
    reply = await _raw(proxy.port, b"GET http://user:pw@public.test/ HTTP/1.1\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 403")
    reply = await _raw(proxy.port, b"garbage\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 400")


async def test_connects_to_the_vetted_ip_not_the_name(proxy, monkeypatch):
    """DNS rebinding: the hostname is resolved once by the proxy and the connection goes to that IP."""
    seen: list[tuple[list[str], int]] = []

    async def fake_open(addrs, port):
        seen.append((list(addrs), port))
        raise ProxyRefused("test stops here", 502)

    monkeypatch.setattr(proxy, "_open_upstream", fake_open)
    reply = await _raw(proxy.port, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 502")
    assert seen == [(["93.184.216.34"], 443)]
    assert proxy.resolver.calls.count("public.test") == 1


async def test_vet_allows_lan_only_when_configured():
    resolve = resolver_for({"lan.test": ["192.168.1.20"], "loop.test": ["127.0.0.1"]})
    p = SafeProxy(resolver=resolve, allow_private=True)
    assert await p.vet("lan.test", 443) == ["192.168.1.20"]
    assert await p.vet("10.1.2.3", 8443) == ["10.1.2.3"]
    with pytest.raises(ProxyRefused):
        await p.vet("loop.test", 443)  # never loopback, even with allow_private
    with pytest.raises(ProxyRefused):
        await p.vet("169.254.169.254", 80)  # never link-local / cloud metadata


async def test_adblock_can_be_switched_off():
    p = SafeProxy(resolver=resolver_for({"doubleclick.net": ["93.184.216.34"]}), adblock=lambda: False)
    assert await p.vet("doubleclick.net", 443) == ["93.184.216.34"]


class _Fixture(BaseHTTPRequestHandler):
    seen: ClassVar[list[str]] = []

    def do_GET(self):
        _Fixture.seen.append(f"{self.command} {self.path} | conn={self.headers.get('Connection')} | "
                             f"host={self.headers.get('Host')} | proxy={self.headers.get('Proxy-Connection')}")
        body = b"fixture-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture
def fixture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()


async def test_allowed_test_port_is_proxied_with_origin_form_and_connection_close(proxy, fixture_server):
    port = fixture_server
    with netguard.allow_loopback_for_tests(port):
        reply = await _raw(proxy.port, (f"GET http://127.0.0.1:{port}/hello?x=1 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                                        "Proxy-Connection: keep-alive\r\nUser-Agent: t\r\n\r\n").encode())
        assert reply.startswith(b"HTTP/1.0 200") or reply.startswith(b"HTTP/1.1 200")
        assert reply.endswith(b"fixture-ok")
        line = _Fixture.seen[-1]
        assert line.startswith("GET /hello?x=1 ") and "conn=close" in line and "proxy=None" in line
        # a CONNECT tunnel to the same allowed port works too (bytes are spliced through)
        tunnel = await _raw(proxy.port, (f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\nGET /via-tunnel HTTP/1.1\r\n"
                                         f"Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n").encode())
        assert tunnel.startswith(b"HTTP/1.1 200 Connection Established") and b"fixture-ok" in tunnel
    # outside the context the same port is refused again
    reply = await _raw(proxy.port, f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\n\r\n".encode())
    assert reply.startswith(b"HTTP/1.1 403")


def test_loopback_allowance_only_in_the_test_environment(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "APP_ENV", "development")
    with pytest.raises(RuntimeError), netguard.allow_loopback_for_tests(1234):
        pass
    netguard._TEST_LOOPBACK_PORTS.add(1234)
    try:
        assert netguard.fixture_loopback_allowed("127.0.0.1", 1234) is False  # ignored outside tests
    finally:
        netguard._TEST_LOOPBACK_PORTS.discard(1234)


@pytest.mark.parametrize("url", ["file:///C:/Windows/win.ini", "chrome://settings", "javascript:alert(1)",
                                 "view-source:https://example.com", "data:text/html,<b>x</b>", "chrome-extension://abc/x",
                                 "ftp://example.com/", "http://localhost:8777/", "http://user:pw@example.com/",
                                 "http://0x7f.1/", "http://example.com:6390/"])
def test_navigation_syntax_refusals(url):
    with pytest.raises(NavigationRefused):
        netguard.check_navigation_syntax(url)


async def test_navigation_dns_refusals(monkeypatch):
    with pytest.raises(NavigationRefused):
        await netguard.check_navigation("http://127.0.0.1/")
    with pytest.raises(NavigationRefused):
        await netguard.check_navigation("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(NavigationRefused):
        await netguard.check_navigation("https://doubleclick.net/")
    assert await netguard.check_navigation("about:blank") == "about:blank"


def test_address_bar_normalisation():
    assert netguard.normalize_user_input("example.com/path") == "https://example.com/path"
    assert netguard.normalize_user_input("https://x.org") == "https://x.org"
    # the default search engine is Bing (the one that serves the built-in browser; the user can pick another)
    assert netguard.normalize_user_input("how to upload a folder").startswith("https://www.bing.com/search?q=how+to+upload")
    assert netguard.normalize_user_input("how to upload a folder", "duckduckgo").startswith("https://duckduckgo.com/?q=how+to+upload")
    assert netguard.normalize_user_input("") == "about:blank"
    assert netguard.normalize_user_input("file:///etc/passwd") == "file:///etc/passwd"  # refused later, clearly


@pytest.mark.parametrize("url,verdict", [
    ("https://www.googletagmanager.com/gtm.js", "ad"),
    ("https://pagead2.googlesyndication.com/x.js", "ad"),
    ("http://10.0.0.1/admin", "private"),
    ("http://192.168.0.1/", "private"),
    ("http://[::1]:9000/", "private"),
    ("http://169.254.169.254/", "private"),
    ("http://printer.local/", "private"),
    ("http://example.com:6379/", "port"),
    ("file:///C:/x", "scheme"),
    ("chrome-extension://abc/script.js", "scheme"),
    ("https://example.com/app.js", None),
    ("data:image/png;base64,AAAA", None),
    ("blob:https://example.com/uuid", None),
    ("wss://example.com/socket", None),
])
def test_request_verdicts(url, verdict):
    assert netguard.request_verdict(url) == verdict


def test_adblock_off_keeps_the_ssrf_rules():
    assert netguard.request_verdict("https://www.googletagmanager.com/gtm.js", adblock=False) is None
    assert netguard.request_verdict("http://10.0.0.1/", adblock=False) == "private"
