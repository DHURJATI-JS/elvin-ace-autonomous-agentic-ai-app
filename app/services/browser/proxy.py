"""In-process HTTP/HTTPS (CONNECT) proxy that Chromium is forced through: the SSRF boundary of the browser.

Chromium is launched with ``--proxy-server=http://127.0.0.1:<port>`` and ``--proxy-bypass-list=<-loopback>`` (so
even ``localhost`` goes through here). For every connection the proxy

1. parses the target (``CONNECT host:port`` for HTTPS/WSS, an absolute ``http://`` URL for plain HTTP);
2. refuses bad syntax, local host names, numeric host tricks, internal ports and ad/tracker hosts;
3. resolves the host ITSELF (Chromium never resolves names when a proxy is set) and refuses the connection unless
   EVERY address is public (``safe_http.ip_is_public``: no loopback, RFC1918, link-local / 169.254.169.254
   metadata, CGNAT, multicast, reserved) - ``BROWSER_ALLOW_PRIVATE`` permits RFC1918 LAN hosts only;
4. connects to the vetted IP (not the name), so DNS rebinding between check and use is impossible.

Plain-HTTP requests are rewritten to origin-form with ``Connection: close`` (one request per connection, so a
second request on the same socket can never reach another host). Refusals are counted and kept in a short log.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.services.browser.blocklist import is_blocked_host
from app.services.browser.netguard import fixture_loopback_allowed
from app.services.safe_http import UnsafeURL, check_url_syntax, ip_is_public

logger = logging.getLogger(__name__)

Resolver = Callable[[str, int], Awaitable[list[str]]]
HEAD_LIMIT = 64 * 1024
HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "trailer",
               "proxy-authenticate"}


class ProxyRefused(Exception):
    def __init__(self, reason: str, status: int = 403) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=8)
    return sorted({info[4][0] for info in infos}, key=lambda a: (":" in a, a))  # IPv4 first


@dataclass
class ProxyStats:
    connections: int = 0
    allowed: int = 0
    refused: int = 0
    blocked_ads: int = 0
    errors: int = 0
    bytes_up: int = 0
    bytes_down: int = 0
    recent: deque = field(default_factory=lambda: deque(maxlen=60))

    def public(self) -> dict[str, Any]:
        return {"connections": self.connections, "allowed": self.allowed, "refused": self.refused,
                "blocked_ads": self.blocked_ads, "errors": self.errors, "bytes_up": self.bytes_up,
                "bytes_down": self.bytes_down, "recent": list(self.recent)[-20:]}


class SafeProxy:
    def __init__(self, *, resolver: Resolver | None = None, allow_private: Callable[[], bool] | bool = False,
                 adblock: Callable[[], bool] | bool = True, connect_timeout: float = 10.0,
                 idle_timeout: float = 600.0, max_connections: int = 512) -> None:
        self.resolver = resolver or system_resolver
        self._allow_private = allow_private
        self._adblock = adblock
        self.connect_timeout = connect_timeout
        self.idle_timeout = idle_timeout
        self.max_connections = max_connections
        self.stats = ProxyStats()
        self.port: int | None = None
        self._server: asyncio.AbstractServer | None = None
        self._sem: asyncio.Semaphore | None = None
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ lifecycle
    @property
    def allow_private(self) -> bool:
        return bool(self._allow_private() if callable(self._allow_private) else self._allow_private)

    @property
    def adblock(self) -> bool:
        return bool(self._adblock() if callable(self._adblock) else self._adblock)

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._sem = asyncio.Semaphore(self.max_connections)
        self._server = await asyncio.start_server(self._accept, host, port, limit=HEAD_LIMIT)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("browser SSRF proxy listening on %s:%s", host, self.port)
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 3)
            self._server = None
        for task in list(self._tasks):
            task.cancel()

    def _note(self, host: str, port: int, verdict: str, reason: str = "") -> None:
        self.stats.recent.append({"t": time.time(), "host": host[:200], "port": port, "verdict": verdict,
                                  "reason": reason[:160]})

    def last_refusal_for(self, host: str) -> str | None:
        host = (host or "").lower()
        for item in reversed(self.stats.recent):
            if item["host"] == host and item["verdict"] != "allowed":
                return item["reason"]
        return None

    # ------------------------------------------------------------------ vetting
    async def vet(self, host: str, port: int) -> list[str]:
        """Addresses to connect to, or raise ProxyRefused. All resolved addresses must be allowed."""
        host = (host or "").strip().strip("[]").rstrip(".").lower()
        if not host:
            raise ProxyRefused("missing host", 400)
        if not 0 < port < 65536:
            raise ProxyRefused("bad port", 400)
        if fixture_loopback_allowed(host, port):
            return ["127.0.0.1"]
        literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
        try:
            literal = ipaddress.ip_address(host.split("%")[0])
        except ValueError:
            literal = None
        url_host = f"[{host}]" if literal is not None and literal.version == 6 else host
        try:
            check_url_syntax(f"https://{url_host}:{port}/")
        except UnsafeURL as exc:
            raise ProxyRefused(str(exc)) from exc
        if self.adblock and is_blocked_host(host):
            self.stats.blocked_ads += 1
            raise ProxyRefused("ad/tracker host blocked")
        if literal is not None:
            if not ip_is_public(literal, allow_private=self.allow_private):
                raise ProxyRefused("address not allowed (private, loopback, link-local or reserved)")
            return [str(literal)]
        try:
            addrs = await self.resolver(host, port)
        except (OSError, TimeoutError, UnicodeError, ValueError) as exc:
            raise ProxyRefused(f"cannot resolve {host}", 502) from exc
        if not addrs:
            raise ProxyRefused(f"cannot resolve {host}", 502)
        for addr in addrs:
            try:
                ip = ipaddress.ip_address(str(addr).split("%")[0])
            except ValueError as exc:
                raise ProxyRefused("resolver returned an invalid address") from exc
            if not ip_is_public(ip, allow_private=self.allow_private):
                raise ProxyRefused(f"{host} resolves to a non-public address ({ip})")
        return [str(a).split("%")[0] for a in addrs]

    async def _open_upstream(self, addrs: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last: Exception | None = None
        for addr in addrs[:4]:
            try:
                return await asyncio.wait_for(asyncio.open_connection(addr, port), timeout=self.connect_timeout)
            except (OSError, TimeoutError) as exc:
                last = exc
        raise ProxyRefused(f"connection failed ({type(last).__name__ if last else 'no address'})", 502)

    # ------------------------------------------------------------------ connection handling
    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        assert self._sem is not None
        try:
            async with self._sem:
                await self._handle(reader, writer)
        except Exception:  # never let one bad connection kill the proxy
            self.stats.errors += 1
            logger.debug("proxy connection failed", exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            if task is not None:
                self._tasks.discard(task)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.stats.connections += 1
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=20)
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
            return
        except asyncio.LimitOverrunError:
            await self._reply(writer, 431, "request header too large")
            return
        try:
            text = head.decode("latin-1")
            request_line, *header_lines = text.split("\r\n")
            method, target, version = request_line.split(" ", 2)
        except ValueError:
            await self._reply(writer, 400, "malformed request")
            return
        method = method.upper()
        if method == "CONNECT":
            await self._connect_tunnel(target, reader, writer)
        else:
            await self._forward_http(method, target, version, header_lines, reader, writer)

    async def _connect_tunnel(self, target: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host, _, port_s = target.rpartition(":")
        try:
            port = int(port_s)
        except ValueError:
            await self._reply(writer, 400, "bad CONNECT target")
            return
        try:
            addrs = await self.vet(host, port)
            up_reader, up_writer = await self._open_upstream(addrs, port)
        except ProxyRefused as exc:
            self._refused(host, port, exc)
            await self._reply(writer, exc.status, exc.reason)
            return
        self.stats.allowed += 1
        self._note(host.strip("[]").lower(), port, "allowed")
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await self._splice(reader, writer, up_reader, up_writer)

    async def _forward_http(self, method: str, target: str, version: str, header_lines: list[str],
                            reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            parts = urlsplit(target)
            scheme = parts.scheme.lower()
            host = (parts.hostname or "").lower()
            port = parts.port or 80
        except ValueError:
            await self._reply(writer, 400, "bad request target")
            return
        if scheme not in ("http", "ws"):
            await self._reply(writer, 400, "only absolute http:// targets are proxied (use CONNECT for https)")
            return
        if parts.username or parts.password:
            await self._reply(writer, 403, "credentials in URLs are not allowed")
            return
        try:
            addrs = await self.vet(host, port)
            up_reader, up_writer = await self._open_upstream(addrs, port)
        except ProxyRefused as exc:
            self._refused(host, port, exc)
            await self._reply(writer, exc.status, exc.reason)
            return
        self.stats.allowed += 1
        self._note(host, port, "allowed")
        upgrade = any(line.lower().startswith("upgrade:") for line in header_lines)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        out = [f"{method} {path} {version}"]
        host_header = host if port == 80 else f"{host}:{port}"
        for line in header_lines:
            if not line:
                continue
            name = line.split(":", 1)[0].strip().lower()
            if name == "host":
                continue
            if name in HOP_HEADERS and not (upgrade and name == "connection"):
                continue
            out.append(line)
        out.insert(1, f"Host: {host_header}")
        if not upgrade:
            out.append("Connection: close")
        up_writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        await up_writer.drain()
        await self._splice(reader, writer, up_reader, up_writer)

    async def _splice(self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter,
                      u_reader: asyncio.StreamReader, u_writer: asyncio.StreamWriter) -> None:
        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter, up: bool) -> None:
            try:
                while True:
                    data = await asyncio.wait_for(src.read(65536), timeout=self.idle_timeout)
                    if not data:
                        break
                    if up:
                        self.stats.bytes_up += len(data)
                    else:
                        self.stats.bytes_down += len(data)
                    dst.write(data)
                    await dst.drain()
            except (TimeoutError, ConnectionError, OSError, asyncio.IncompleteReadError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    if dst.can_write_eof():
                        dst.write_eof()
                    else:
                        dst.close()

        try:
            await asyncio.gather(pump(c_reader, u_writer, True), pump(u_reader, c_writer, False))
        finally:
            with contextlib.suppress(Exception):
                u_writer.close()

    def _refused(self, host: str, port: int, exc: ProxyRefused) -> None:
        self.stats.refused += 1
        self._note(host.strip("[]").lower(), port, "refused", exc.reason)
        logger.info("browser proxy refused %s:%s - %s", host, port, exc.reason)

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        titles = {400: "Bad Request", 403: "Forbidden", 431: "Request Header Fields Too Large", 502: "Bad Gateway"}
        safe = reason.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        header_reason = "".join(ch for ch in reason if 32 <= ord(ch) < 127)[:120]
        body = (f"<!doctype html><title>Blocked by Elvin Ace</title><body style=\"font-family:sans-serif;"
                f"padding:2rem\"><h2>Blocked by Elvin Ace network guard</h2><p>{safe}</p></body>").encode()
        head = (f"HTTP/1.1 {status} {titles.get(status, 'Error')}\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nX-Elvin-Blocked: {header_reason}\r\nConnection: close\r\n\r\n")
        with contextlib.suppress(Exception):
            writer.write(head.encode("latin-1", "replace") + body)
            await writer.drain()
