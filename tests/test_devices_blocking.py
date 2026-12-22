"""Stopping / blocking devices: device agents (token refused + kicked), browser sessions (BlockedClient + sessions
revoked + 403 on the next request + sockets kicked), unblock, self-block protection, sign-out only, and the AI's
device.block tool which only acts after the user's approval."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from socketio.exceptions import ConnectionRefusedError as SocketRefused

from tests.conftest import api_headers, login
from tests.test_devices_support import attach_agent, clean_devices, connect, fake_sio, pair_device  # noqa: F401

OTHER_IP = "192.168.0.77"


@pytest.fixture
def phone(app, auth_client, clean_devices):
    """A second browser (another device on the LAN) signed in to the same account."""
    other = TestClient(app, base_url="http://testserver", client=(OTHER_IP, 50000))
    login(other)
    assert other.get("/api/devices", headers={"accept": "application/json"}).status_code == 200
    return other


def sessions(client):
    return client.get("/api/devices/sessions", headers=api_headers(client)).json()["items"]


def session_of(client, browser):
    """The session row of ``browser`` (matched by its own client-id cookie, not just the IP)."""
    cid = browser.cookies.get("elvin_cid")
    return next(s for s in sessions(client) if s["client"] == f"{cid[:6]}…")


def test_sessions_list_marks_current_and_other_devices(auth_client, phone):
    items = sessions(auth_client)
    current = [s for s in items if s["current"]]
    assert len(current) == 1 and items[0]["current"]  # current session first
    other = session_of(auth_client, phone)
    assert not other["current"] and other["client"].endswith("…") and len(other["client"]) == 7
    assert other["label"] and other["last_seen_at"]


def test_block_browser_session_revokes_and_refuses(auth_client, phone, fake_sio):
    target = session_of(auth_client, phone)
    r = auth_client.post(f"/api/devices/sessions/{target['id']}/block", json={"reason": "lost phone"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["sessions_revoked"] == 1
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 403
    assert phone.get("/auth/login", headers={"accept": "text/html"}).status_code == 403  # cannot even sign in
    assert auth_client.get("/api/devices", headers=api_headers(auth_client)).status_code == 200
    assert any(s["action"] == "create" for s in fake_sio.syncs("device_block"))
    blocked = auth_client.get("/api/devices/blocked", headers=api_headers(auth_client)).json()["items"]
    entry = next(b for b in blocked if b["type"] == "client")
    assert "lost phone" in (entry["reason"] or "")
    assert auth_client.delete(f"/api/devices/blocked/{entry['id']}", headers=api_headers(auth_client)).json()["ok"]
    assert phone.get("/auth/login", headers={"accept": "text/html"}).status_code == 200
    login(phone)
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 200


def test_block_by_ip_and_loopback_refusal(auth_client, phone):
    target = session_of(auth_client, phone)
    r = auth_client.post(f"/api/devices/sessions/{target['id']}/block", json={"by_ip": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["ip"] == OTHER_IP
    fresh = TestClient(auth_client.app, base_url="http://testserver", client=(OTHER_IP, 50001))
    assert fresh.get("/auth/login", headers={"accept": "text/html"}).status_code == 403  # new browser, same IP
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    async def loopback():
        async with get_sessionmaker()() as db:
            await svc.block_client(db, ip="127.0.0.1", label="this PC")

    with pytest.raises(svc.DeviceError) as exc:
        asyncio.run(loopback())
    assert "lock this PC out" in exc.value.detail


def test_self_block_needs_explicit_confirmation(auth_client, phone):
    me = next(s for s in sessions(auth_client) if s["current"])
    r = auth_client.post(f"/api/devices/sessions/{me['id']}/block", json={}, headers=api_headers(auth_client))
    assert r.status_code == 409 and "you are using right now" in r.json()["detail"]
    assert auth_client.get("/api/devices", headers=api_headers(auth_client)).status_code == 200
    r = auth_client.post(f"/api/devices/sessions/{me['id']}/block", json={"confirm_self": True},
                         headers=api_headers(auth_client))
    assert r.status_code == 200
    assert auth_client.get("/api/devices", headers={"accept": "application/json"}).status_code == 403
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 200


def test_sign_out_only(auth_client, phone):
    target = session_of(auth_client, phone)
    r = auth_client.post(f"/api/devices/sessions/{target['id']}/signout", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 401
    login(phone)  # not blocked: it can sign in again
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 200
    me = next(s for s in sessions(auth_client) if s["current"])
    r = auth_client.post(f"/api/devices/sessions/{me['id']}/signout", json={}, headers=api_headers(auth_client))
    assert r.status_code == 409


def test_block_device_kicks_refuses_and_unblocks(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    agent = attach_agent(fake_sio, device_id, token, auto=False)
    pending = auth_client.post(f"/api/devices/{device_id}/commands", json={"action": "system_info", "args": {}},
                               headers=api_headers(auth_client)).json()["command"]
    r = auth_client.post(f"/api/devices/{device_id}/block", json={"reason": "stolen"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["blocked"] and r.json()["online"] is False
    assert agent.revoked == ["blocked"] and ("sid-1", "/device") in fake_sio.kicked
    cmd = auth_client.get(f"/api/devices/commands/{pending['id']}", headers=api_headers(auth_client)).json()
    assert cmd["status"] == "error" and "blocked" in cmd["error"]
    with pytest.raises(SocketRefused):
        asyncio.run(connect(token, "sid-2"))
    r = auth_client.post(f"/api/devices/{device_id}/commands", json={"action": "system_info", "args": {}},
                         headers=api_headers(auth_client))
    assert r.status_code == 403
    blocked = auth_client.get("/api/devices/blocked", headers=api_headers(auth_client)).json()["items"]
    assert any(b["type"] == "device" and b["id"] == device_id for b in blocked)
    assert auth_client.post(f"/api/devices/{device_id}/unblock", json={}, headers=api_headers(auth_client)).json()[
        "blocked"] is False
    assert asyncio.run(connect(token, "sid-3"))


def test_removed_device_token_stops_working(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Old laptop")
    agent = attach_agent(fake_sio, device_id, token)
    assert auth_client.delete(f"/api/devices/{device_id}", headers=api_headers(auth_client)).json()["ok"]
    assert agent.revoked == ["removed"]
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "sid-9"))
    assert "invalid token" in str(exc.value.error_args)


def test_ai_block_tool_waits_for_approval(auth_client, phone, fake_sio):
    from app.skills.tools import ToolContext, call

    target = session_of(auth_client, phone)
    res = asyncio.run(call("device.block", ToolContext(user_id=1), {"client_id": target["client"],
                                                                    "reason": "unknown device"}))
    assert res["status"] == "awaiting_approval" and res["done"] is False
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 200  # nothing yet
    appr = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    mine = next(a for a in appr if a["id"] == res["approval_id"])
    assert mine["kind"] == "device.block" and mine["risk"] == "high"
    decided = auth_client.post(f"/api/approvals/{mine['id']}", json={"approve": True},
                               headers=api_headers(auth_client))
    assert decided.json()["status"] == "executed" and decided.json()["result"]["ok"]
    assert phone.get("/api/devices", headers={"accept": "application/json"}).status_code == 403


def test_ai_block_tool_declined_does_nothing(auth_client, app, clean_devices, fake_sio):
    from app.skills.tools import ToolContext, call

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    attach_agent(fake_sio, device_id, token)
    res = asyncio.run(call("device.block", ToolContext(user_id=1), {"device_id": "my gaming pc"}))
    assert res["status"] == "awaiting_approval"
    decided = auth_client.post(f"/api/approvals/{res['approval_id']}", json={"approve": False},
                               headers=api_headers(auth_client))
    assert decided.json()["status"] == "declined"
    assert auth_client.get(f"/api/devices/{device_id}", headers=api_headers(auth_client)).json()["blocked"] is False
    bad = asyncio.run(call("device.block", ToolContext(user_id=1), {}))
    assert bad["ok"] is False and "Say which device" in bad["error"]
