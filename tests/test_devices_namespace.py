"""The /device Socket.IO namespace: token auth, LAN-only, blocked devices/IPs, one connection per device, heartbeat,
offline status synced to browsers, result/progress routing (a device can only answer its own commands),
extension event routing."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio

import pytest
from socketio.exceptions import ConnectionRefusedError as SocketRefused

from tests.conftest import api_headers
from tests.test_devices_support import LAN_IP, clean_devices, connect, fake_sio, lan_client, pair_device  # noqa: F401


def _device(device_id):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run():
        async with get_sessionmaker()() as db:
            return await db.get(Device, device_id)

    return asyncio.run(run())


def test_token_auth_marks_online_and_syncs(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    assert asyncio.run(connect(token, "s1", hello={"os": "Windows 11", "capabilities": ["open_url", "nope"]}))
    device = _device(device_id)
    assert device.online and device.last_ip == LAN_IP and device.capabilities == ["open_url"]
    assert f"device:{device_id}" in fake_sio.rooms["s1"]
    assert any(s["action"] == "update" and s["data"]["online"] for s in fake_sio.syncs("device"))
    assert fake_sio.of("device.status")
    from app.services.device_namespace import device_disconnect

    asyncio.run(device_disconnect("s1"))
    assert not _device(device_id).online
    assert fake_sio.syncs("device")[-1]["data"]["online"] is False


@pytest.mark.parametrize("token", ["", "short", "x" * 300, "A" * 64, None, 12345])
def test_bad_tokens_are_refused(auth_client, app, clean_devices, fake_sio, token):
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "s2"))
    assert "invalid token" in str(exc.value.error_args)


def test_lan_only_and_blocked_ip_refused(auth_client, app, clean_devices, fake_sio, monkeypatch):
    _id, token = pair_device(auth_client, app, "Laptop")
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "s3", ip="203.0.113.9"))
    assert "LAN only" in str(exc.value.error_args)
    from app.core import guards

    monkeypatch.setitem(guards._BLOCKED, "ip", {LAN_IP})
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "s4"))
    assert "blocked" in str(exc.value.error_args)
    monkeypatch.setitem(guards._BLOCKED, "ip", set())
    assert asyncio.run(connect(token, "s5"))


def test_blocked_device_refused(auth_client, app, clean_devices, fake_sio):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    device_id, token = pair_device(auth_client, app, "Old PC")

    async def block():
        async with get_sessionmaker()() as db:
            await svc.block_device(db, device_id, reason="lost")

    asyncio.run(block())
    with pytest.raises(SocketRefused) as exc:
        asyncio.run(connect(token, "s6"))
    assert "blocked" in str(exc.value.error_args)


def test_one_connection_per_device(auth_client, app, clean_devices, fake_sio):
    from app.services import devices as svc

    device_id, token = pair_device(auth_client, app, "Desk")
    asyncio.run(connect(token, "old"))
    asyncio.run(connect(token, "new"))
    assert svc.online_sids(device_id) == {"new"}
    assert ("old", "/device") in fake_sio.kicked
    revoked = [e for e in fake_sio.of("device.revoked") if e["to"] == "old"]
    assert revoked and "replaced" in revoked[0]["data"]["reason"]
    assert _device(device_id).online  # the old socket closing does not mark it offline


def test_heartbeat_updates_stats(auth_client, app, clean_devices, fake_sio):
    from app.services.device_namespace import device_heartbeat

    device_id, token = pair_device(auth_client, app, "Stats")
    asyncio.run(connect(token, "hb"))
    ack = asyncio.run(device_heartbeat("hb", {"cpu": 42.5, "mem": 61, "battery": 80, "charging": True,
                                              "evil": "x" * 10000}))
    assert ack["ok"]
    stats = _device(device_id).info["stats"]
    assert stats["cpu"] == 42.5 and stats["battery"] == 80.0 and stats["charging"] is True and "evil" not in stats
    assert asyncio.run(device_heartbeat("unknown-sid", {}))["ok"] is False


def test_results_only_from_the_owning_device(auth_client, app, clean_devices, fake_sio):
    from app.services import devices as svc
    from app.services.device_namespace import device_progress, device_result

    a_id, a_token = pair_device(auth_client, app, "Device A")
    b_id, b_token = pair_device(auth_client, app, "Device B", ip="192.168.0.51")
    asyncio.run(connect(a_token, "sa"))
    asyncio.run(connect(b_token, "sb", ip="192.168.0.51"))

    async def scenario():
        sent = await svc.dispatch_command(a_id, "system_info", {}, requested_by="user")
        # device B tries to answer A's command, and to smuggle a screenshot in: ignored, nothing stored
        assert (await device_result("sb", {"id": sent["id"], "ok": True, "result": {"image_b64": "AAAA"}}))["ok"] \
            is False
        assert (await device_progress("sb", {"id": sent["id"], "message": "hi"}))["ok"] is False
        assert (await device_progress("sa", {"id": sent["id"], "message": "Reading system info…"}))["ok"]
        assert (await device_result("sa", {"id": sent["id"], "ok": True, "status": "ok",
                                           "result": {"os": "Windows 11", "image": "https://evil.example/x.png"}}))["ok"]
        done = await svc.wait_for_result(sent["id"], 2)
        assert done["status"] == "ok" and done["result"]["os"] == "Windows 11"
        assert "image" not in done["result"]  # agents cannot make browsers load foreign URLs
        assert not svc.screenshot_path(sent["id"]).exists()
        # a second answer for a finished command is ignored
        assert (await device_result("sa", {"id": sent["id"], "ok": False}))["ok"] is False

    asyncio.run(scenario())
    progress = fake_sio.of("device.progress")
    assert progress and progress[-1]["data"]["message"] == "Reading system info…"
    assert b_id != a_id


def test_extension_events_are_routed(auth_client, app, clean_devices, fake_sio):
    from app.services import devices as svc
    from app.services.device_namespace import device_any, ext_result

    code = auth_client.post("/api/devices/pairings", json={"name": "Chrome ext", "kind": "extension"},
                            headers=api_headers(auth_client))
    assert "options page" in code.json()["commands"]["windows"]
    r = lan_client(app).post("/api/devices/pair", json={"code": code.json()["code"], "capabilities": ["tabs"]})
    token, ext_id = r.json()["token"], r.json()["device_id"]
    asyncio.run(connect(token, "ext1"))
    seen = []

    @svc.on_extension_event
    async def listener(device_id, event, data):
        seen.append((device_id, event, data))

    try:
        async def scenario():
            task = asyncio.ensure_future(svc.send_extension_command(ext_id, {"action": "tabs"}, timeout=2))
            await asyncio.sleep(0.05)
            sent = [e for e in fake_sio.of("ext.command") if e["to"] == f"device:{ext_id}"]
            assert sent
            await ext_result("ext1", {"request_id": sent[-1]["data"]["request_id"], "ok": True, "tabs": [1, 2]})
            assert (await task)["tabs"] == [1, 2]
            await device_any("ext.tabs_changed", "ext1", {"count": 2})
            assert (await device_any("evil.event", "ext1", {}))["ok"] is False

        asyncio.run(scenario())
    finally:
        svc._EXT_HANDLERS.remove(listener)
    assert [e for _d, e, _x in seen] == ["ext.result", "ext.tabs_changed"]
    with pytest.raises(svc.DeviceError):
        asyncio.run(svc.dispatch_command(ext_id, "open_url", {"url": "https://example.com"}))
