"""A pretend web for tests of server-side fetches: no test ever reaches a real site.

``safe_http`` runs for real - URL rules, DNS answers, the pinned address, redirects, size caps - only the DNS lookup and
the connection below it are replaced. Every request is recorded with the address it was sent to::

    web = FakeWeb(monkeypatch)
    web.page("site.test", "<title>Hi</title>")          # any path of https://site.test
    web.on("cdn.test", lambda request: httpx.Response(200, content=PNG, headers={"content-type": "image/png"}))
    web.dns["evil.test"] = "127.0.0.1"
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx

from app.services import safe_http

PUBLIC = "93.184.216.34"
Answer = Callable[[httpx.Request], httpx.Response]


class FakeWeb:
    def __init__(self, monkeypatch: Any) -> None:
        self.dns: dict[str, str] = {}
        self.sites: dict[str, Answer] = {}
        self.requests: list[httpx.Request] = []
        self.online = True
        web = self

        class Client(httpx.AsyncClient):
            def __init__(self, **options: Any) -> None:
                options.pop("verify", None)
                super().__init__(transport=httpx.MockTransport(web._answer), **options)

        async def lookup(_loop: Any, host: str, port: Any, **_options: Any) -> list[Any]:
            if not web.online or (host not in web.sites and host not in web.dns):
                raise socket.gaierror(11001, "getaddrinfo failed")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (web.dns.get(host, PUBLIC), port))]

        monkeypatch.setattr(safe_http, "httpx", SimpleNamespace(AsyncClient=Client, Timeout=httpx.Timeout))
        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)

    def on(self, host: str, answer: Answer) -> None:
        self.sites[host] = answer

    def page(self, host: str, html: str, *, status: int = 200, kind: str = "text/html; charset=utf-8") -> None:
        self.on(host, lambda _request: httpx.Response(status, content=html.encode(), headers={"content-type": kind}))

    def redirect(self, host: str, target: str) -> None:
        self.on(host, lambda _request: httpx.Response(302, headers={"location": target}))

    def file(self, host: str, data: bytes, *, kind: str = "video/mp4", parts: bool = True) -> None:
        """A file of any path; ``parts``: the host answers Range requests."""

        def answer(request: httpx.Request) -> httpx.Response:
            wanted = request.headers.get("range", "")
            if not parts or not wanted.startswith("bytes="):
                return httpx.Response(200, content=data, headers={"content-type": kind})
            first, last = (int(x) for x in wanted[6:].split("-"))
            part = data[first:last + 1]
            return httpx.Response(206, content=part, headers={
                "content-type": kind, "content-range": f"bytes {first}-{first + len(part) - 1}/{len(data)}"})

        self.on(host, answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers["host"].split(":")[0]
        assert request.url.host == self.dns.get(host, PUBLIC), f"{host} was not asked at its checked address"
        return self.sites[host](request)

    @property
    def asked(self) -> list[str]:
        """``host/path?query`` of every request, in order."""
        return [r.headers["host"] + r.url.raw_path.decode() for r in self.requests]
