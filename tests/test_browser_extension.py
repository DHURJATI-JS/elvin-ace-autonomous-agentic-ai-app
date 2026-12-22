"""Browser-extension bridge: command validation, correlation ids, timeouts, device checks, event routing."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from app.services.browser import extension_bridge as bridge

ROOT = Path(__file__).resolve().parents[1]


def test_validate_actions_and_arguments():
    with pytest.raises(bridge.ExtensionError):
        bridge.validate("shell.exec", {})
    with pytest.raises(bridge.ExtensionError):
        bridge.validate("tab.open", {"url": "javascript:alert(1)"})
    with pytest.raises(bridge.ExtensionError):
        bridge.validate("tab.open", {"url": "file:///etc/passwd"})
    with pytest.raises(bridge.ExtensionError):
        bridge.validate("page.type", {"text": "x" * (bridge.MAX_TEXT + 1)})
    with pytest.raises(bridge.ExtensionError):
        bridge.validate("page.press", {})
    args = bridge.validate("page.click", {"x": 1e12, "y": "20"})
    assert args == {"x": 100000.0, "y": 20.0}
    assert bridge.validate("tab.open", {"url": " https://example.com/a "})["url"] == "https://example.com/a"


async def test_offline_device_answers_at_once(monkeypatch):
    monkeypatch.setattr(bridge, "device_online", lambda device_id: False)
    res = await bridge.send_command(7, "tabs.list")
    assert res["ok"] is False and res["offline"] is True


async def test_round_trip_with_correlation_id_from_another_thread(monkeypatch):
    sent = []
    monkeypatch.setattr(bridge, "device_online", lambda device_id: True)

    async def fake_emit(device_id, event, data):
        sent.append((device_id, event, data))

        def reply():  # the devices module's handler runs on another thread/loop in real life
            bridge.deliver_result({"id": data["id"], "ok": True, "result": {"tabs": [{"tab_id": 1}]}}, device_id=device_id)

        threading.Timer(0.05, reply).start()

    monkeypatch.setattr(bridge, "emit_device", fake_emit)
    res = await bridge.send_command(7, "tabs.list", timeout=5)
    assert res == {"ok": True, "result": {"tabs": [{"tab_id": 1}]}}
    device_id, event, payload = sent[0]
    assert device_id == 7 and event == "ext.command" and payload["action"] == "tabs.list"
    assert payload["id"] == payload["request_id"] and len(payload["id"]) == 32
    assert not bridge._PENDING  # cleaned up


async def test_result_from_another_device_is_ignored_and_times_out(monkeypatch):
    monkeypatch.setattr(bridge, "device_online", lambda device_id: True)

    async def fake_emit(device_id, event, data):
        assert bridge.deliver_result({"id": data["id"], "ok": True, "result": "spoofed"}, device_id=99) is False

    monkeypatch.setattr(bridge, "emit_device", fake_emit)
    res = await bridge.send_command(7, "ping", timeout=0.3)
    assert res["ok"] is False and res["timeout"] is True
    assert bridge.deliver_result({"id": "unknown"}) is False
    assert bridge.deliver_result("garbage") is False


async def test_scan_results_are_cached_for_click_approvals(monkeypatch):
    monkeypatch.setattr(bridge, "device_online", lambda device_id: True)

    async def fake_emit(device_id, event, data):
        payload = {"request_id": data["request_id"], "ok": True,
                   "result": {"elements": [{"id": 3, "kind": "button", "text": "Delete account"}]}}
        asyncio.get_running_loop().call_later(0.01, lambda: bridge.deliver_result(payload, device_id=device_id))

    monkeypatch.setattr(bridge, "emit_device", fake_emit)
    res = await bridge.send_command(5, "page.scan", {"tab_id": 12}, timeout=2)
    assert res["ok"]
    assert bridge.cached_element(5, 12, 3)["text"] == "Delete account"
    assert bridge.cached_element(5, 13, 3) is None


async def test_handle_device_event_routing(monkeypatch):
    async def fake_summary(device_id, data, wait_s=180.0):
        return {"ok": True, "summary": f"summary of {data['title']} for {device_id}"}

    monkeypatch.setattr(bridge, "summarize_for_device", fake_summary)
    assert (await bridge.handle_device_event(4, "ext.hello", {"kind": "extension"}))["ok"] is True
    assert (await bridge.handle_device_event(4, "ext.result", {"id": "nope"}))["ok"] is False
    res = await bridge.handle_device_event(4, "ext.summarize", {"title": "Page", "text": "x" * 50})
    assert res == {"ok": True, "summary": "summary of Page for 4"}
    assert (await bridge.handle_device_event(4, "ext.summarize", "bad"))["ok"] is False
    assert (await bridge.handle_device_event(4, "ext.whatever", {}))["ok"] is False


async def test_summarize_for_device_rate_limit_and_short_text(monkeypatch):
    from app.core import guards

    guards._LOCAL.clear()
    res = await bridge.summarize_for_device(4, {"text": "too short"})
    assert res["ok"] is False and "readable" in res["error"]

    async def many(key, ttl):
        return 7

    monkeypatch.setattr(guards, "incr_window", many)
    res = await bridge.summarize_for_device(4, {"text": "x" * 100})
    assert res["ok"] is False and "Slow down" in res["error"]


def test_extension_files_are_complete_and_consistent():
    ext = ROOT / "extension"
    manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["background"]["service_worker"] == "background.js"
    assert "socket.io.min.js" in manifest["background"]["scripts"]
    for name in ("background.js", "content.js", "popup.html", "popup.js", "popup.css", "socket.io.min.js", "README.md",
                 *manifest["icons"].values()):
        assert (ext / name).is_file(), name
    assert {"scripting", "tabs", "storage", "alarms"} <= set(manifest["permissions"])
    background = (ext / "background.js").read_text(encoding="utf-8")
    # every action the server allows is implemented by the extension (and documented)
    readme = (ext / "README.md").read_text(encoding="utf-8")
    for action in bridge.ACTIONS:
        assert f'"{action}"' in background or f"{action}:" in background, action
        assert f"`{action}`" in readme, action
    assert '"/device"' in background or "/device`" in background
    assert "ext.result" in background and "ext.command" in background and "request_id" in background
    assert "/api/devices/pair" in background
    content = (ext / "content.js").read_text(encoding="utf-8")
    assert "never types passwords" in content and "data-elvin-ext" in content
    popup = (ext / "popup.html").read_text(encoding="utf-8")
    assert "<script src=\"popup.js\"></script>" in popup and "onclick" not in popup
    assert (ext / "socket.io.min.js").read_bytes() == (ROOT / "app/static/vendor/socket.io.min.js").read_bytes()
