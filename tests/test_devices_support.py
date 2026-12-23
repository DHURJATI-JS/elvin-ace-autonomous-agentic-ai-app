"""Shared helpers for the devices tests (no tests here).

* ``fake_sio`` - replaces emit/enter_room/disconnect of the shared Socket.IO server: records every event and
  routes ``/device`` events to an in-process fake agent;
* ``FakeAgent`` - the REAL agent Dispatcher (agent/elvin_agent.py) with fake screen / mouse / OCR / runner, wired to
  the server's real ``/device`` namespace handlers: server dispatch -> agent policy -> result routing;
* ``pair_device`` - pairing through the real HTTP endpoints (browser creates the code, agent redeems it on the LAN).
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import api_headers

ROOT = Path(__file__).resolve().parents[1]
LAN_IP = "192.168.0.50"


def load_agent() -> Any:
    """Import agent/elvin_agent.py (a stand-alone script, not a package)."""
    if "elvin_agent" in sys.modules:
        return sys.modules["elvin_agent"]
    spec = importlib.util.spec_from_file_location("elvin_agent", ROOT / "agent" / "elvin_agent.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["elvin_agent"] = module
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------------------- fake Socket.IO server
class FakeSio:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.rooms: dict[str, set[str]] = {}
        self.kicked: list[tuple[str, str | None]] = []
        self.agents: dict[str, FakeAgent] = {}

    async def emit(self, event, data=None, to=None, room=None, skip_sid=None, namespace=None, callback=None,
                   ignore_queue=False):
        target = to or room
        self.events.append({"event": event, "data": data, "to": target, "namespace": namespace})
        if namespace == "/device":
            for agent in list(self.agents.values()):
                if target in (agent.sid, f"device:{agent.device_id}"):
                    agent.receive(event, data)

    async def enter_room(self, sid, room, namespace=None):
        self.rooms.setdefault(sid, set()).add(room)

    async def leave_room(self, sid, room, namespace=None):
        self.rooms.get(sid, set()).discard(room)

    async def disconnect(self, sid, namespace=None, ignore_queue=False):
        self.kicked.append((sid, namespace))
        if namespace == "/device":
            from app.services.device_namespace import device_disconnect

            self.agents.pop(sid, None)
            await device_disconnect(sid)

    def of(self, event: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] == event]

    def syncs(self, entity: str) -> list[dict[str, Any]]:
        return [e["data"] for e in self.events if e["event"] == "sync" and e["data"]["entity"] == entity]


@pytest.fixture
def fake_sio(monkeypatch):
    from app.services import devices, realtime

    fake = FakeSio()
    for name in ("emit", "enter_room", "leave_room", "disconnect"):
        monkeypatch.setattr(realtime.sio, name, getattr(fake, name))
    devices._DEVICE_SIDS.clear()
    devices._SID_DEVICE.clear()
    yield fake
    # Let in-flight agent answers finish on the TestClient loop before it shuts down: a task stopped in the
    # middle of a write would leave SQLite's write lock behind for the next test.
    deadline = time.monotonic() + 15
    while any(agent.tasks for agent in fake.agents.values()) and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.1)
    devices._DEVICE_SIDS.clear()
    devices._SID_DEVICE.clear()


# ----------------------------------------------------------------------------- fakes for the agent dispatcher
class FakeRunner:
    def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
        self.calls: list[tuple[str, Any]] = []
        self.rc, self.out, self.err = rc, out, err

    def run(self, argv, *, timeout=30.0, input_text=None, cwd=None, env=None):
        self.calls.append(("run", list(argv)))
        return self.rc, self.out, self.err

    def spawn(self, argv, *, cwd=None):
        self.calls.append(("spawn", list(argv)))

    def startfile(self, target):
        self.calls.append(("startfile", target))

    def open_url(self, url):
        self.calls.append(("open_url", url))
        return True


class FakeGui:
    def __init__(self) -> None:
        self.actions: list[tuple] = []

    def available(self) -> bool:
        return True

    def size(self):
        return 1920, 1080

    def click(self, x, y, button="left", clicks=1):
        self.actions.append(("click", x, y, button, clicks))

    def write(self, text, interval=0.01):
        self.actions.append(("write", text))

    def press(self, key):
        self.actions.append(("press", key))

    def hotkey(self, keys):
        self.actions.append(("hotkey", tuple(keys)))

    def paste(self, text):
        self.actions.append(("paste", text))


class FakeScreen:
    def __init__(self, size=(1920, 1080)) -> None:
        self.size = size

    @staticmethod
    def available() -> bool:
        return True

    def grab(self, monitor=1):
        from PIL import Image

        return Image.new("RGB", self.size, (30, 30, 40)), {"left": 0, "top": 0, "width": self.size[0],
                                                          "height": self.size[1]}


class FakeOcr:
    def __init__(self, lines=None) -> None:
        self.lines = lines if lines is not None else [
            {"text": "File  Edit  View", "score": 0.95, "box": [10, 5, 300, 30]},
            {"text": "Sign in", "score": 0.98, "box": [900, 500, 1000, 540]},
            {"text": "Send message", "score": 0.97, "box": [1500, 980, 1700, 1010]},
        ]

    @staticmethod
    def available() -> bool:
        return True

    def read(self, image):
        return [dict(line) for line in self.lines]


class FakeForeground:
    def __init__(self, fg=None) -> None:
        self.fg = fg if fg is not None else {"title": "Untitled - Notepad", "process": "notepad.exe"}

    def get(self):
        return dict(self.fg)


class LaunchStub:
    """App resolver that finds every app at C:/Apps/<name>.exe."""

    def resolve(self, name):
        return load_agent().LaunchPlan("argv", [f"C:/Apps/{name}.exe"], name)


def make_dispatcher(policy: dict | None = None, *, os_name: str = "windows", fg=None, ocr_lines=None,
                    runner: FakeRunner | None = None, resolver=None, adb: str | None = None):
    """``adb``: the path the agent's Android wrapper uses (None: adb is not installed)."""
    agent = load_agent()
    pol = agent.Policy(policy or {})
    runner = runner or FakeRunner()
    phone = agent.Adb(os_name, runner, pol)
    phone._binary = adb
    return agent.Dispatcher(pol, os_name=os_name, runner=runner,
                            screen=FakeScreen(), gui=FakeGui(), ocr=FakeOcr(ocr_lines),
                            foreground=FakeForeground(fg), resolver=resolver, log_lines=deque(maxlen=50), adb=phone)


class FakeAgent:
    """Answers ``device.command`` through the real dispatcher and the server's real namespace handlers."""

    def __init__(self, fake: FakeSio, device_id: int, sid: str, dispatcher, *, auto: bool = True) -> None:
        self.fake, self.device_id, self.sid, self.dispatcher, self.auto = fake, device_id, sid, dispatcher, auto
        self.commands: list[dict[str, Any]] = []
        self.cancelled: list[int] = []
        self.revoked: list[str] = []
        self.tasks: set[asyncio.Task] = set()

    def receive(self, event: str, data: Any) -> None:
        if event == "device.command":
            self.commands.append(data)
            if self.auto:
                task = asyncio.get_running_loop().create_task(self.answer(data))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
        elif event == "device.cancel":
            self.cancelled.append(int(data["id"]))
        elif event == "device.revoked":
            self.revoked.append(data.get("reason"))

    async def answer(self, data: dict[str, Any]) -> None:
        from app.services.device_namespace import device_progress, device_result

        async def progress(message, level="info"):
            await device_progress(self.sid, {"id": data["id"], "message": message, "level": level})

        outcome = await self.dispatcher.handle(data, progress)
        result = outcome.get("result")
        if isinstance(result, dict):
            result.pop("_after", None)
        await device_result(self.sid, {"id": data["id"], "ok": outcome["status"] == "ok", **outcome})


def environ_for(ip: str = LAN_IP) -> dict[str, Any]:
    return {"asgi.scope": {"client": (ip, 40000)}, "REMOTE_ADDR": ip}


async def connect(token: str, sid: str = "sid-1", ip: str = LAN_IP, hello: dict | None = None) -> bool:
    from app.services.device_namespace import device_connect

    return await device_connect(sid, environ_for(ip), {"token": token, **(hello or {})})


def attach_agent(fake: FakeSio, device_id: int, token: str, *, sid: str = "sid-1", auto: bool = True,
                 dispatcher=None, policy: dict | None = None, ip: str = LAN_IP) -> FakeAgent:
    agent = FakeAgent(fake, device_id, sid, dispatcher or make_dispatcher(policy), auto=auto)
    fake.agents[sid] = agent
    caps = agent.dispatcher.capabilities()
    assert asyncio.run(connect(token, sid, ip, {"os": "Windows 11", "hostname": "GAMER", "capabilities": caps}))
    return agent


# ----------------------------------------------------------------------------- pairing through HTTP
def lan_client(app, ip: str = LAN_IP) -> TestClient:
    return TestClient(app, base_url="http://testserver", client=(ip, 50000))


def create_code(auth_client, name: str = "Gaming PC", kind: str = "agent") -> dict[str, Any]:
    r = auth_client.post("/api/devices/pairings", json={"name": name, "kind": kind}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    return r.json()


def pair_device(auth_client, app, name: str = "Gaming PC", *, ip: str = LAN_IP,
                capabilities: list[str] | None = None) -> tuple[int, str]:
    code = create_code(auth_client, name)["code"]
    r = lan_client(app, ip).post("/api/devices/pair", json={
        "code": code, "os": "Windows 11", "hostname": name.upper().replace(" ", "-"),
        "capabilities": capabilities if capabilities is not None else []})
    assert r.status_code == 200, r.text
    return r.json()["device_id"], r.json()["token"]


def wait_command(auth_client, command_id: int, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        data = auth_client.get(f"/api/devices/commands/{command_id}", headers=api_headers(auth_client)).json()
        if data["status"] not in ("sent", "pending") or time.monotonic() > deadline:
            return data
        time.sleep(0.05)


def reset_devices() -> None:
    """Remove every device / pairing / blocked client (tests share one database)."""
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.devices import BlockedClient, Device, DeviceCommand, DevicePairing
    from app.services.admin_auth import refresh_blocklist

    async def run() -> None:
        async with get_sessionmaker()() as db:
            for model in (DeviceCommand, Device, DevicePairing, BlockedClient):
                await db.execute(delete(model))
            await db.commit()
            await refresh_blocklist(db)

    asyncio.run(run())


@pytest.fixture
def clean_devices(client):
    """Empty device tables (``client`` first: its app lifespan creates the schema)."""
    reset_devices()
    yield
    reset_devices()
