"""Security regressions for live-sync sockets (review findings M3 / M4), against a real uvicorn server.

* a browser socket is bound to its server-side login: logout, "Sign out" and "Block" on the Devices page, the
  10-device cap and :func:`revalidate_sockets` (session deleted elsewhere, expired, browser blocked in another
  worker) all close it, and nothing synced afterwards reaches it;
* the presence / blocking client id is the one stored with the login, never ``auth.client`` from the client;
* blocked browsers and blocked IP addresses are refused at connect; blocking a browser blocks its IP too, so a
  fresh cookie jar on that network gets nowhere (the reviewer's repro, from a non-loopback address);
* device agents: :func:`revalidate_agents` closes sockets of devices blocked / removed meanwhile or whose IP got
  blocked, and a device blocked while connecting is refused.

The server is reached through 127.0.0.1; uvicorn trusts ``X-Forwarded-For`` from there (its default), which lets a
test browser appear to come from another address.
"""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import socketio
from socketio.exceptions import ConnectionRefusedError as SocketRefused

from tests.conftest import ADMIN_PASS, ADMIN_USER
from tests.test_devices_support import attach_agent, clean_devices, connect, fake_sio, pair_device  # noqa: F401

CSRF_FIELD_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Live:
    url: str
    loop: asyncio.AbstractEventLoop

    async def run(self, coro: Any, timeout: float = 20) -> Any:
        """Run ``coro`` on the server's event loop (Socket.IO state lives there)."""
        return await asyncio.wait_for(asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop)), timeout)


@pytest.fixture
def live(client, clean_devices):
    import uvicorn

    from app.main import asgi
    from app.services import realtime

    before = set(realtime.PRESENCE)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    loop = asyncio.new_event_loop()

    def serve():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.serve())

    thread = threading.Thread(target=serve, name="security-uvicorn", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    yield Live(f"http://127.0.0.1:{port}", loop)
    server.should_exit = True
    thread.join(10)
    if not loop.is_running() and not loop.is_closed():  # engine.io ping tasks of the sockets that were cut
        leftovers = asyncio.all_tasks(loop)
        for task in leftovers:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*leftovers, return_exceptions=True))
        loop.close()
    for sid in set(realtime.PRESENCE) - before:
        realtime.PRESENCE.pop(sid, None)


class Browser:
    """One browser (own cookie jar) talking to the live server, optionally from another IP (X-Forwarded-For)."""

    def __init__(self, live: Live, *, ip: str | None = None, cid: str | None = None) -> None:
        self.live, self.ip = live, ip
        self.http = httpx.Client(base_url=live.url, follow_redirects=False, timeout=30,
                                 headers={"X-Forwarded-For": ip} if ip else {})
        if cid:
            self.http.cookies.set("elvin_cid", cid)

    def login(self, expect: int = 303) -> Browser:
        page = self.http.get("/auth/login", headers={"accept": "text/html"})
        match = CSRF_FIELD_RE.search(page.text)
        token = match.group(1) if match else ""
        r = self.http.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token})
        assert r.status_code == expect, r.text[:300]
        if expect == 303:
            page = self.http.get("/legal", headers={"accept": "text/html"})
            if "I understand and accept" in page.text:
                self.http.post("/legal/accept", data={"csrf_token": CSRF_FIELD_RE.search(page.text).group(1)})
        return self

    def csrf(self) -> str:
        return CSRF_META_RE.search(self.http.get("/legal", headers={"accept": "text/html"}).text).group(1)

    def api(self, method: str, url: str, body: Any = None) -> httpx.Response:
        return self.http.request(method, url, json=body, headers={"X-CSRF-Token": self.csrf(),
                                                                  "Accept": "application/json"})

    def status(self, url: str = "/api/devices") -> int:
        return self.http.get(url, headers={"accept": "application/json"}).status_code

    @property
    def session_id(self) -> str:
        """``UserSession.id``: SHA-256 of the token inside the (signed) session cookie."""
        from app.core.config import get_settings

        raw = self.http.cookies.get(get_settings().session_cookie_name)
        data = raw.split(".", 1)[0]
        token = json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))["sid"]
        return hashlib.sha256(token.encode()).hexdigest()

    @property
    def cid(self) -> str | None:
        return self.http.cookies.get("elvin_cid")

    async def socket(self, *, auth: Any = None) -> tuple[socketio.AsyncClient, list[dict[str, Any]]]:
        sio = socketio.AsyncClient(reconnection=False)
        got: list[dict[str, Any]] = []

        @sio.on("sync")
        async def on_sync(data):
            got.append(data)

        cookie = "; ".join(f"{k}={v}" for k, v in self.http.cookies.items())
        headers = {"Cookie": cookie, **({"X-Forwarded-For": self.ip} if self.ip else {})}
        await sio.connect(self.live.url, headers=headers, transports=["websocket"], socketio_path="/socket.io",
                          auth=auth, wait_timeout=10)
        return sio, got


async def closed(sio: socketio.AsyncClient, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while sio.connected and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return not sio.connected


def presence_of(session_id: str) -> dict[str, Any] | None:
    from app.services.realtime import PRESENCE

    return next((dict(i) for i in list(PRESENCE.values()) if i.get("session_id") == session_id), None)


async def _db(fn):
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as db:
        out = await fn(db)
        await db.commit()
        return out


# ----------------------------------------------------------------------------- M3: sockets end with the login
def test_logout_closes_the_socket_and_nothing_more_arrives(live):
    async def scenario():
        owner = Browser(live).login()
        other = Browser(live, cid="c" * 32).login()
        sio, got = await other.socket(auth={"client": "not-my-real-client-id"})
        login_id = other.session_id
        info = presence_of(login_id)
        assert info and info["client_id"] == "c" * 32  # the login's client id, not the one the client claimed
        r = other.http.post("/auth/logout", data={"csrf_token": other.csrf()})
        assert r.status_code == 303 and other.status() == 401
        assert await closed(sio), "the logged-out socket is still connected"
        assert presence_of(login_id) is None
        assert owner.api("POST", "/api/notes", {"title": "bank PIN", "body": "my PIN is 4242"}).status_code == 200
        await asyncio.sleep(0.5)
        assert not [g for g in got if g.get("entity") == "note"]
        with pytest.raises(socketio.exceptions.ConnectionError):  # the old cookie cannot reconnect
            await other.socket()
        owner_sio, _ = await owner.socket()
        assert owner_sio.connected  # other logins are untouched
        await owner_sio.disconnect()

    asyncio.run(scenario())


def test_sign_out_and_block_on_the_devices_page_close_the_sockets(live):
    async def scenario():
        owner = Browser(live).login()
        tablet = Browser(live).login()
        phone = Browser(live).login()
        tablet_sio, _ = await tablet.socket()
        phone_sio, phone_got = await phone.socket(auth={"client": "spoofed-client-id"})
        owner_sio, _ = await owner.socket()
        r = owner.api("POST", f"/api/devices/sessions/{tablet.session_id}/signout", {})
        assert r.status_code == 200 and r.json()["sockets_closed"] == 1, r.text
        assert await closed(tablet_sio) and tablet.status() == 401
        assert phone_sio.connected and owner_sio.connected
        r = owner.api("POST", f"/api/devices/sessions/{phone.session_id}/block", {"reason": "sec test"})
        data = r.json()
        assert r.status_code == 200 and data["sessions_revoked"] == 1 and data["sockets_closed"] == 1, r.text
        assert await closed(phone_sio) and phone.status() == 403
        assert data["ip_blocked"] is False and "loopback" in data["ip_note"]  # 127.0.0.1 is this PC
        assert "ADMIN_PASSWORD" in data["notice"]
        assert owner.api("POST", "/api/notes", {"title": "after block", "body": "secret"}).status_code == 200
        await asyncio.sleep(0.5)
        assert not [g for g in phone_got if g.get("entity") == "note"]
        assert owner_sio.connected and owner.status() == 200
        await owner_sio.disconnect()

    asyncio.run(scenario())


def test_session_cap_eviction_closes_the_evicted_socket(live):
    from datetime import UTC, datetime

    from sqlalchemy import update

    from app.models.user_session import UserSession

    async def scenario():
        victim = Browser(live).login()
        sio, _ = await victim.socket()
        stamp = datetime(2001, 1, 1, tzinfo=UTC)  # the least recently used login
        await live.run(_db(lambda db: db.execute(update(UserSession).where(UserSession.id == victim.session_id)
                                                 .values(created_at=stamp, last_seen_at=stamp))))
        for _ in range(11):  # more than LIMITS["sessions_total"] logins: the least recently used one goes
            Browser(live).login()
            if not sio.connected:
                break
        assert await closed(sio), "the evicted login's socket is still connected"
        assert victim.status() == 401

    asyncio.run(scenario())


def test_revalidation_drops_sockets_whose_login_ended_or_got_blocked(live):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import delete, update

    from app.models.devices import BlockedClient
    from app.models.user_session import UserSession
    from app.services.realtime import revalidate_sockets

    async def scenario():
        gone, expired, blocked, fine = (Browser(live).login() for _ in range(4))
        socks = {name: (await b.socket())[0] for name, b in
                 (("gone", gone), ("expired", expired), ("blocked", blocked), ("fine", fine))}
        await live.run(_db(lambda db: db.execute(delete(UserSession).where(UserSession.id == gone.session_id))))
        await live.run(_db(lambda db: db.execute(update(UserSession).where(UserSession.id == expired.session_id)
                                                 .values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))))

        async def block_elsewhere(db):  # as another worker process would: only the database knows
            db.add(BlockedClient(client_id=blocked.cid, label="other worker"))

        await live.run(_db(block_elsewhere))
        assert all(s.connected for s in socks.values())  # nothing told this process yet
        assert await live.run(revalidate_sockets()) == 3
        for name in ("gone", "expired", "blocked"):
            assert await closed(socks[name]), name
        assert socks["fine"].connected and await live.run(revalidate_sockets()) == 0
        await socks["fine"].disconnect()

    asyncio.run(scenario())


# ----------------------------------------------------------------------------- M4: blocking by IP, refused at connect
def test_blocked_browser_cannot_come_back_with_a_fresh_cookie_jar(live):
    """The reviewer's repro from a LAN address: B is blocked, then clears its cookies and signs in again."""
    async def scenario():
        owner = Browser(live).login()
        b = Browser(live, ip="198.51.100.7", cid="b" * 32).login()
        b_sio, _ = await b.socket()
        r = owner.api("POST", f"/api/devices/sessions/{b.session_id}/block", {"reason": "sec test"})
        data = r.json()
        assert r.status_code == 200 and data["ip_blocked"] is True and data["ip"] == "198.51.100.7", r.text
        assert await closed(b_sio) and b.status() == 403
        fresh = Browser(live, ip="198.51.100.7")  # same network, cookies cleared
        assert fresh.http.get("/auth/login", headers={"accept": "text/html"}).status_code == 403
        r = fresh.http.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": ""})
        assert r.status_code == 403
        assert fresh.status() in (401, 403)
        assert owner.status() == 200  # the owner's browser is not affected

        late = Browser(live).login()  # a login made from elsewhere, then used from the blocked address
        late.ip = "198.51.100.7"
        with pytest.raises(socketio.exceptions.ConnectionError):
            await late.socket()
        late.ip = None
        ok_sio, _ = await late.socket()
        assert ok_sio.connected
        await ok_sio.disconnect()

        entry = next(e for e in owner.api("GET", "/api/devices/blocked").json()["items"] if e["type"] == "client")
        assert owner.api("DELETE", f"/api/devices/blocked/{entry['id']}").json()["ok"]
        again = Browser(live, ip="198.51.100.7").login()  # unblocking cleared the client id AND the IP
        assert again.status() == 200

    asyncio.run(scenario())


def test_blocked_client_id_is_refused_at_connect(live):
    async def scenario():
        b = Browser(live, cid="e" * 32).login()

        async def block(db):
            from app.models.devices import BlockedClient
            from app.services.admin_auth import refresh_blocklist

            db.add(BlockedClient(client_id="e" * 32, label="test"))
            await db.commit()
            await refresh_blocklist(db)

        await live.run(_db(block))
        with pytest.raises(socketio.exceptions.ConnectionError):
            await b.socket()

    asyncio.run(scenario())


# ----------------------------------------------------------------------------- device agents (/device)
def _set_device(device_id: int, **values):
    from sqlalchemy import update

    from app.models.devices import Device

    asyncio.run(_db(lambda db: db.execute(update(Device).where(Device.id == device_id).values(**values))))


def test_revalidation_closes_agent_sockets_of_blocked_or_removed_devices(auth_client, app, clean_devices, fake_sio,
                                                                          monkeypatch):
    from sqlalchemy import delete

    from app.core import guards
    from app.models.devices import Device
    from app.services import devices as svc

    a_id, a_token = pair_device(auth_client, app, "Gaming PC")
    b_id, b_token = pair_device(auth_client, app, "Laptop", ip="192.168.0.51")
    c_id, c_token = pair_device(auth_client, app, "Old box", ip="192.168.0.52")
    a = attach_agent(fake_sio, a_id, a_token, sid="sid-a")
    b = attach_agent(fake_sio, b_id, b_token, sid="sid-b", ip="192.168.0.51")
    c = attach_agent(fake_sio, c_id, c_token, sid="sid-c", ip="192.168.0.52")
    assert asyncio.run(svc.revalidate_agents()) == 0
    _set_device(a_id, blocked=True)  # blocked without the kick (e.g. in another worker process)
    monkeypatch.setitem(guards._BLOCKED, "ip", {"192.168.0.51"})
    asyncio.run(_db(lambda db: db.execute(delete(Device).where(Device.id == c_id))))
    assert asyncio.run(svc.revalidate_agents()) == 3
    assert a.revoked == ["blocked"] and b.revoked == ["blocked network address"] and c.revoked == ["removed"]
    assert {("sid-a", "/device"), ("sid-b", "/device"), ("sid-c", "/device")} <= set(fake_sio.kicked)
    assert not svc.online_sids(a_id) and not svc.online_sids(b_id)


def test_device_blocked_while_connecting_is_refused(auth_client, app, clean_devices, fake_sio, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.services import devices as svc

    device_id, token = pair_device(auth_client, app, "Racy PC")

    async def stale_check(tok, ip):  # the token check passed just before the device got blocked
        async with get_sessionmaker()() as db:
            return await db.get(Device, device_id)

    monkeypatch.setattr(svc, "authenticate_agent", stale_check)
    _set_device(device_id, blocked=True)
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "sid-racy"))
    assert "blocked" in str(exc.value.error_args)
    assert not svc.online_sids(device_id) and svc.device_of_sid("sid-racy") is None
