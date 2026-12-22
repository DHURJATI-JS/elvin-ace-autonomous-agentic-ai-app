"""Devices: page + auth/CSRF, pairing codes (hashed, 10 min expiry, single use, LAN only, device limit), agent
file downloads."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from tests.conftest import api_headers
from tests.test_devices_support import LAN_IP, clean_devices, create_code, fake_sio, lan_client, pair_device  # noqa: F401


def _db(coro_fn):
    from app.db.session import get_sessionmaker

    async def run():
        async with get_sessionmaker()() as db:
            return await coro_fn(db)

    return asyncio.run(run())


def test_page_requires_login_and_shows_disclaimer(client, auth_client):
    anon = client.__class__(client.app, base_url="http://testserver")
    r = anon.get("/devices", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (303, 307) and "/auth/login" in r.headers["location"]
    assert anon.get("/api/devices", headers={"accept": "application/json"}).status_code == 401
    page = auth_client.get("/devices", headers={"accept": "text/html"})
    assert page.status_code == 200
    assert "Remote-control disclaimer" in page.text and "js/pages/devices.js" in page.text
    assert 'style="' not in page.text.split("<main", 1)[1]  # strict CSP: no inline styles in the page body
    nav = auth_client.get("/chat", headers={"accept": "text/html"}).text
    assert 'href="/devices"' in nav


def test_pairing_requires_csrf_and_login(client, auth_client, clean_devices):
    r = auth_client.post("/api/devices/pairings", json={"name": "PC"}, headers={"Accept": "application/json"})
    assert r.status_code == 403  # CSRF token missing
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.post("/api/devices/pairings", json={"name": "PC"},
                     headers={"Accept": "application/json"}).status_code in (401, 403)


def test_pairing_code_is_hashed_single_use_and_returns_commands(auth_client, app, clean_devices, fake_sio):
    p = create_code(auth_client, "Gaming PC")
    code = p["code"]
    assert len(code) == 9 and code[4] == "-"
    assert set(p["commands"]) == {"windows", "macos", "linux"}
    assert f"--pair {code}" in p["commands"]["windows"] and '--name "Gaming PC"' in p["commands"]["linux"]
    assert p["server_urls"] and p["server_urls"][0].startswith("http")
    from app.models.devices import Device, DevicePairing

    rows = _db(lambda db: _all(db, DevicePairing))
    norm = code.replace("-", "")
    assert rows[0].code_hash == hashlib.sha256(norm.encode()).hexdigest()
    assert all(code not in str(vars(r)) for r in rows)  # the plain code is never stored

    agent = lan_client(app)
    r = agent.post("/api/devices/pair", json={"code": code.lower(), "os": "Windows 11", "hostname": "GAMER",
                                              "capabilities": ["open_url", "screenshot", "rm_rf_everything"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "Gaming PC" and len(body["token"]) >= 60 and body["namespace"] == "/device"
    device = _db(lambda db: db.get(Device, body["device_id"]))
    assert device.token_hash == hashlib.sha256(body["token"].encode()).hexdigest()
    assert device.capabilities == ["open_url", "screenshot"]  # unknown capabilities dropped
    assert any(s["action"] == "create" for s in fake_sio.syncs("device"))  # every browser sees it instantly
    again = agent.post("/api/devices/pair", json={"code": code})
    assert again.status_code == 400 and "Invalid or expired" in again.json()["detail"]


def test_pairing_code_expires(auth_client, app, clean_devices):
    from app.models.devices import DevicePairing

    p = create_code(auth_client, "Laptop")

    async def expire(db):
        row = await db.get(DevicePairing, p["id"])
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()

    _db(expire)
    r = lan_client(app).post("/api/devices/pair", json={"code": p["code"]})
    assert r.status_code == 400
    listed = auth_client.get("/api/devices/pairings", headers=api_headers(auth_client)).json()["items"]
    assert all(item["id"] != p["id"] for item in listed)


def test_pairing_is_lan_only(auth_client, app, clean_devices, monkeypatch):
    code = create_code(auth_client, "Remote")["code"]
    r = lan_client(app, "8.8.8.8").post("/api/devices/pair", json={"code": code})
    assert r.status_code == 403 and "home network" in r.json()["detail"]
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "DEVICES_LAN_ONLY", False)
    assert lan_client(app, "8.8.4.4").post("/api/devices/pair", json={"code": code}).status_code == 200


def test_device_limit_and_pending_code_cap(auth_client, app, clean_devices):
    from app.core.limits import LIMITS
    from app.models.devices import Device

    async def add_devices(db, n):
        for i in range(n):
            db.add(Device(name=f"PC {i}", token_hash=hashlib.sha256(f"tok-{i}".encode()).hexdigest()))
        await db.commit()

    limit = LIMITS["devices_total"]
    _db(lambda db: add_devices(db, limit - 1))
    code = create_code(auth_client, "Last one")["code"]  # 9 devices: a code can still be created
    _db(lambda db: add_devices_named(db, "Sneaky"))       # someone fills the 10th slot meanwhile
    r = lan_client(app).post("/api/devices/pair", json={"code": code})
    assert r.status_code == 409 and "max 10" in r.json()["detail"]
    r = auth_client.post("/api/devices/pairings", json={"name": "Eleventh"}, headers=api_headers(auth_client))
    assert r.status_code == 409 and "max 10" in r.json()["detail"]


async def add_devices_named(db, name):
    from app.models.devices import Device

    db.add(Device(name=name, token_hash=hashlib.sha256(name.encode()).hexdigest()))
    await db.commit()


def test_pending_codes_are_capped_and_cancellable(auth_client, clean_devices):
    from app.services.devices import MAX_PENDING_PAIRINGS

    ids = [create_code(auth_client, f"PC {i}")["id"] for i in range(MAX_PENDING_PAIRINGS)]
    r = auth_client.post("/api/devices/pairings", json={"name": "One too many"}, headers=api_headers(auth_client))
    assert r.status_code == 409
    assert auth_client.delete(f"/api/devices/pairings/{ids[0]}", headers=api_headers(auth_client)).json()["ok"]
    assert create_code(auth_client, "Now it fits")["code"]


def test_invalid_names_rejected(auth_client, clean_devices):
    for bad in ['PC"; rm -rf ~; "', "a$b", "x" * 81, "  "]:
        r = auth_client.post("/api/devices/pairings", json={"name": bad}, headers=api_headers(auth_client))
        assert r.status_code in (400, 422), bad


def test_agent_file_download_needs_login_or_valid_code(client, auth_client, app, clean_devices):
    anon = lan_client(app)
    assert anon.get("/api/devices/agent/elvin_agent.py").status_code == 401
    assert anon.get("/api/devices/agent/../../.env").status_code == 404
    assert anon.get("/api/devices/agent/conftest.py").status_code == 404
    code = create_code(auth_client, "Downloader")["code"]
    r = anon.get(f"/api/devices/agent/elvin_agent.py?code={code}")
    assert r.status_code == 200 and "Elvin Ace device agent" in r.text
    assert r.headers["content-disposition"].startswith("attachment")
    assert anon.get(f"/api/devices/agent/requirements.txt?code={code}").status_code == 200
    outside = lan_client(app, "8.8.8.8")
    assert outside.get(f"/api/devices/agent/elvin_agent.py?code={code}").status_code == 403
    assert auth_client.get("/api/devices/agent/README.md").status_code == 200


def test_rename_and_remove_device(auth_client, app, clean_devices, fake_sio):
    device_id, _token = pair_device(auth_client, app, "Old name")
    h = api_headers(auth_client)
    r = auth_client.patch(f"/api/devices/{device_id}", json={"name": "New name"}, headers=h)
    assert r.status_code == 200 and r.json()["name"] == "New name"
    assert auth_client.patch(f"/api/devices/{device_id}", json={"name": "bad<name>"}, headers=h).status_code == 400
    assert auth_client.delete(f"/api/devices/{device_id}", headers=h).json()["ok"]
    assert auth_client.get(f"/api/devices/{device_id}", headers=h).status_code == 404
    assert any(s["action"] == "delete" for s in fake_sio.syncs("device"))


def test_overview_and_device_list_pagination(auth_client, app, clean_devices):
    for i in range(3):
        pair_device(auth_client, app, f"Box {i}", ip=f"192.168.0.{60 + i}")
    h = api_headers(auth_client)
    page1 = auth_client.get("/api/devices?limit=2", headers=h).json()
    assert len(page1["items"]) == 2 and page1["next_offset"] == 2
    page2 = auth_client.get("/api/devices?offset=2&limit=2", headers=h).json()
    assert len(page2["items"]) == 1 and page2["next_offset"] is None
    o = auth_client.get("/api/devices/overview", headers=h).json()
    assert o["devices"] == 3 and o["limit"] == 10 and o["lan_only"] is True


async def _all(db, model):
    return list((await db.execute(select(model))).scalars().all())


def test_lan_ip_rules():
    from app.services.devices import is_lan_ip

    for ip in ("127.0.0.1", "::1", "192.168.0.226", "10.1.2.3", "172.20.0.5", "169.254.10.1", "fd00::1",
               "::ffff:192.168.1.5", LAN_IP):
        assert is_lan_ip(ip), ip
    for ip in ("8.8.8.8", "100.64.0.1", "172.32.0.1", "2001:4860::8888", "testclient", "", None):
        assert not is_lan_ip(ip), ip
