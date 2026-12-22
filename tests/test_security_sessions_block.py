"""Security regressions for blocking browsers (review finding M4) and the per-account login limit (finding L1).

M4: blocking a browser blocks its IP address too by default, so clearing the cookies does not get it back in -
except this PC itself (loopback / its own addresses: never blocked) and addresses other signed-in browsers share
(only on purpose). Login and the API refuse a blocked IP; unblocking clears the client id and the IP; the answer
says plainly that a device knowing the password can still sign in from another network until ADMIN_PASSWORD
changes.

L1: only failed logins count against the account (per account + IP, and 3x that per account from all IPs);
successful logins never lock the owner out, and a successful login clears that IP's earlier failures.
"""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_PASS, ADMIN_USER, api_headers, get_csrf, login
from tests.test_devices_support import clean_devices  # noqa: F401


def browser(app, ip: str) -> TestClient:
    """Another browser (own cookie jar) at ``ip``."""
    return TestClient(app, base_url="http://testserver", client=(ip, 50000))


def signed_in(app, ip: str) -> TestClient:
    other = browser(app, ip)
    login(other)
    assert other.get("/api/devices", headers={"accept": "application/json"}).status_code == 200
    return other


def session_of(owner: TestClient, other: TestClient) -> dict:
    cid = other.cookies.get("elvin_cid")
    items = owner.get("/api/devices/sessions?limit=50", headers=api_headers(owner)).json()["items"]
    return next(s for s in items if s["client"] == f"{cid[:6]}…")


def block(owner: TestClient, other: TestClient, **body):
    r = owner.post(f"/api/devices/sessions/{session_of(owner, other)['id']}/block", json=body,
                   headers=api_headers(owner))
    assert r.status_code == 200, r.text
    return r.json()


def unblock_all(owner: TestClient) -> None:
    for entry in owner.get("/api/devices/blocked", headers=api_headers(owner)).json()["items"]:
        if entry["type"] == "client":
            assert owner.delete(f"/api/devices/blocked/{entry['id']}", headers=api_headers(owner)).json()["ok"]


def try_login(client: TestClient, password: str = ADMIN_PASS, username: str = ADMIN_USER) -> int:
    token = get_csrf(client, "/auth/login") if client.get("/auth/login").status_code == 200 else ""
    return client.post("/auth/login", data={"username": username, "password": password, "csrf_token": token},
                       follow_redirects=False).status_code


# ----------------------------------------------------------------------------- M4: block the IP by default
def test_block_includes_the_ip_and_a_fresh_cookie_jar_stays_out(app, auth_client, clean_devices):
    phone = signed_in(app, "192.168.0.181")
    data = block(auth_client, phone, reason="lost phone")  # no by_ip: the default
    assert data["ip_blocked"] is True and data["ip"] == "192.168.0.181" and data["ip_note"] is None
    assert "different network" in data["notice"] and "ADMIN_PASSWORD" in data["notice"]
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 403
    fresh = browser(app, "192.168.0.181")  # the same device after clearing its cookies
    assert fresh.get("/auth/login", headers={"accept": "text/html"}).status_code == 403
    assert try_login(fresh) == 403
    assert fresh.get("/api/approvals", headers={"accept": "application/json"}).status_code == 403
    assert auth_client.get("/api/devices", headers=api_headers(auth_client)).status_code == 200
    listed = auth_client.get("/api/devices/blocked", headers=api_headers(auth_client)).json()["items"]
    entry = next(b for b in listed if b["type"] == "client")
    assert "IP 192.168.0.181" in entry["detail"] and "client" in entry["detail"]
    unblock_all(auth_client)  # one entry: unblocking clears the client id AND the IP
    assert try_login(fresh) == 303 and fresh.get("/api/devices", headers={"accept": "application/json"}).status_code \
        == 200
    login(phone)
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 200


def test_this_pc_is_never_blocked(app, auth_client, clean_devices, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    local = signed_in(app, "127.0.0.1")
    data = block(auth_client, local)
    assert data["ip_blocked"] is False and "loopback" in data["ip_note"] and "ADMIN_PASSWORD" in data["notice"]
    assert browser(app, "127.0.0.1").get("/auth/login", headers={"accept": "text/html"}).status_code == 200
    monkeypatch.setattr(svc, "host_ips", lambda: {"192.168.0.182"})  # pretend this is the PC's LAN address
    own = signed_in(app, "192.168.0.182")
    data = block(auth_client, own, by_ip=True)  # even on purpose
    assert data["ip_blocked"] is False and "own address" in data["ip_note"]
    assert try_login(browser(app, "192.168.0.182")) == 303
    assert own.get("/api/devices", headers={"accept": "application/json"}).status_code == 403  # the browser is

    async def direct():
        async with get_sessionmaker()() as db:
            await svc.block_client(db, ip="192.168.0.182", label="this PC")

    with pytest.raises(svc.DeviceError) as exc:
        asyncio.run(direct())
    assert "own address" in exc.value.detail


def test_a_shared_ip_is_only_blocked_on_purpose(app, auth_client, clean_devices):
    first = signed_in(app, "192.168.0.183")
    second = signed_in(app, "192.168.0.183")  # another browser behind the same address
    data = block(auth_client, first)
    assert data["ip_blocked"] is False and "1 other signed-in browser" in data["ip_note"]
    assert first.get("/api/devices", headers={"accept": "application/json"}).status_code == 403
    assert second.get("/api/devices", headers={"accept": "application/json"}).status_code == 200
    data = block(auth_client, second, by_ip=True)
    assert data["ip_blocked"] is True and data["ip"] == "192.168.0.183"
    assert try_login(browser(app, "192.168.0.183")) == 403


def test_by_ip_false_blocks_only_the_browser(app, auth_client, clean_devices):
    tablet = signed_in(app, "192.168.0.184")
    data = block(auth_client, tablet, by_ip=False)
    assert data["ip_blocked"] is False and "as you chose" in data["ip_note"]
    assert tablet.get("/api/devices", headers={"accept": "application/json"}).status_code == 403
    assert try_login(browser(app, "192.168.0.184")) == 303


def test_the_ai_block_includes_the_ip_and_a_second_block_extends_the_entry(app, auth_client, clean_devices):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    laptop = signed_in(app, "192.168.0.185")
    sid = session_of(auth_client, laptop)["id"]

    async def ai_block():
        async with get_sessionmaker()() as db:
            return await svc.perform_block(db, {"target": "session", "session_id": sid, "reason": "unknown device"},
                                           by="ai (approved)")

    data = asyncio.run(ai_block())
    assert data["ok"] and data["ip_blocked"] is True and data["ip"] == "192.168.0.185"
    unblock_all(auth_client)

    desk = signed_in(app, "192.168.0.187")
    first = block(auth_client, desk, by_ip=False)
    cid = desk.cookies.get("elvin_cid")

    async def again():
        async with get_sessionmaker()() as db:
            return await svc.block_client(db, client_id=cid, ip="192.168.0.187", label="desk")

    second = asyncio.run(again())
    assert second["id"] == first["id"] and second["ip"] == "192.168.0.187"  # the same entry, now with its IP
    assert try_login(browser(app, "192.168.0.187")) == 403
    unblock_all(auth_client)
    assert try_login(browser(app, "192.168.0.187")) == 303
    login(desk)
    assert desk.get("/api/devices", headers={"accept": "application/json"}).status_code == 200


def test_ipv4_mapped_addresses_are_the_same_address(app, auth_client, clean_devices):
    mapped = signed_in(app, "::ffff:192.168.0.186")
    data = block(auth_client, mapped)
    assert data["ip_blocked"] is True and data["ip"] == "192.168.0.186"
    assert try_login(browser(app, "192.168.0.186")) == 403
    assert try_login(browser(app, "::ffff:192.168.0.186")) == 403


# ----------------------------------------------------------------------------- L1: only failures count
@pytest.fixture
def account_limit(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "RATE_LIMIT_LOGIN_ACCOUNT", "2/hour")
    return 2


def test_successful_logins_never_lock_the_account(client, account_limit):
    assert [try_login(client) for _ in range(account_limit * 5)] == [303] * (account_limit * 5)


def test_failures_lock_that_address_first_then_the_whole_account(app, client, account_limit):
    from app.routers.auth import ACCOUNT_FAILS_ALL_IPS

    a, b, c, d = (browser(app, f"198.51.100.{n}") for n in (21, 22, 23, 24))
    assert [try_login(a, "wrong") for _ in range(account_limit)] == [400] * account_limit
    assert try_login(a) == 429  # this address is locked out, even with the right password ...
    assert try_login(b) == 303  # ... the owner elsewhere is not
    budget = account_limit * ACCOUNT_FAILS_ALL_IPS - account_limit
    for who in (b, c):
        assert [try_login(who, "wrong") for _ in range(account_limit)] == [400] * account_limit
        budget -= account_limit
    assert budget == 0
    assert try_login(d) == 429  # every address together used up the account's failures
    assert try_login(d, username="someone-else") == 400  # other accounts are not affected


def test_a_successful_login_forgets_that_addresses_failures(app, client, account_limit):
    a = browser(app, "198.51.100.31")
    assert try_login(a, "typo") == 400
    assert try_login(a) == 303
    assert try_login(a, "typo again") == 400
    assert try_login(a) == 303  # 2 failures in total, but the success in between cleared the first
