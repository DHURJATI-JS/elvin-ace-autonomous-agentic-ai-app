"""Shared helpers for the This PC / alias / network-info tests (no tests here).

* ``LocalAgentSim`` - stands in for ``agent/elvin_agent.py`` started by the server (app/services/local_agent.py
  ``_spawn``): it records the argv / environment, redeems the pairing code through the real pairing service from
  127.0.0.1, writes the agent's config file and connects a ``FakeAgent`` (the REAL dispatcher with fake screen,
  mouse, OCR and a recording runner) to the real ``/device`` handlers. Nothing touches the real desktop.
* ``local_pc`` - fixture: clean devices, This PC state + setting reset, ``_spawn`` replaced by the simulator;
* ``chat_with_origin`` - a chat whose latest user message carries ``meta.origin`` (what the chat page records);
* ``IPCONFIG`` / ``IP_ADDR`` / ``IP_ROUTE`` / ``IFCONFIG`` / ``NETSTAT`` - sample outputs.
"""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.test_devices_support import FakeAgent, FakeRunner, clean_devices, connect, fake_sio, make_dispatcher  # noqa: F401

IPCONFIG = """
Windows IP Configuration

   Host Name . . . . . . . . . . . . : HOSTPC
   Primary Dns Suffix  . . . . . . . :
   Node Type . . . . . . . . . . . . : Hybrid
   IP Routing Enabled. . . . . . . . : No
   WINS Proxy Enabled. . . . . . . . : No

Ethernet adapter Ethernet:

   Media State . . . . . . . . . . . : Media disconnected
   Connection-specific DNS Suffix  . :
   Description . . . . . . . . . . . : Realtek PCIe GbE Family Controller
   Physical Address. . . . . . . . . : 00-11-22-33-44-55
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes

Wireless LAN adapter Wi-Fi:

   Connection-specific DNS Suffix  . : home
   Description . . . . . . . . . . . : Intel(R) Wi-Fi 6 AX201 160MHz
   Physical Address. . . . . . . . . : A8-6D-AA-11-22-33
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes
   Link-local IPv6 Address . . . . . : fe80::1c2d:3e4f:5a6b:7c8d%12(Preferred)
   IPv4 Address. . . . . . . . . . . : 192.168.0.226(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Lease Obtained. . . . . . . . . . : Tuesday, December 15, 2026 8:36:45 PM
   Lease Expires . . . . . . . . . . : Wednesday, December 16, 2026 7:36:45 PM
   Default Gateway . . . . . . . . . : fe80::1%12
                                       192.168.0.1
   DHCP Server . . . . . . . . . . . : 192.168.0.1
   DHCPv6 Client DUID. . . . . . . . : 00-01-00-01-2A-BB-CC-DD-A8-6D-AA-11-22-33
   DNS Servers . . . . . . . . . . . : 192.168.0.1
                                       1.1.1.1
   NetBIOS over Tcpip. . . . . . . . : Enabled
"""
IP_ADDR = """1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN group default qlen 1000
    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00
    inet 127.0.0.1/8 scope host lo
       valid_lft forever preferred_lft forever
2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc fq_codel state UP group default qlen 1000
    link/ether 52:54:00:12:34:56 brd ff:ff:ff:ff:ff:ff
    inet 192.168.0.10/24 brd 192.168.0.255 scope global dynamic eth0
       valid_lft 85000sec preferred_lft 85000sec
    inet6 fe80::5054:ff:fe12:3456/64 scope link
3: wlan0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state DOWN group default qlen 1000
    link/ether 11:22:33:44:55:66 brd ff:ff:ff:ff:ff:ff
"""
IP_ROUTE = """default via 192.168.0.1 dev eth0 proto dhcp metric 100
192.168.0.0/24 dev eth0 proto kernel scope link src 192.168.0.10
"""
IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether a4:83:e7:12:34:56
\tinet6 fe80::1c2d:3e4f:5a6b:7c8d%en0 prefixlen 64 secured scopeid 0x6
\tinet 192.168.0.20 netmask 0xffffff00 broadcast 192.168.0.255
\tstatus: active
utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
\tinet6 fe80::abcd%utun0 prefixlen 64 scopeid 0xa
"""
NETSTAT = """Routing tables

Internet:
Destination        Gateway            Flags               Netif Expire
default            192.168.0.1        UGScg                 en0
127                127.0.0.1          UCS                   lo0
"""


class MapRunner(FakeRunner):
    """A recording runner that answers per command line (" ".join(argv) -> stdout)."""

    def __init__(self, outputs: dict[str, str]) -> None:
        super().__init__()
        self.outputs = outputs

    def run(self, argv, *, timeout=30.0, input_text=None, cwd=None, env=None):
        self.calls.append(("run", list(argv)))
        for key, out in self.outputs.items():
            if " ".join(argv).endswith(key):
                return 0, out, ""
        return 1, "", f"{argv[0]}: not found"


class FakeProc:
    """What ``subprocess.Popen`` returns for the simulated agent: terminate() closes its socket like a real exit."""

    def __init__(self, sim: LocalAgentSim, argv: list[str]) -> None:
        self.sim, self.argv, self.pid, self.returncode = sim, argv, 40000 + len(sim.spawned), None
        self.sid: str | None = None
        self.terminated = False
        self._gone = threading.Event()

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is not None:
            self._gone.set()
            return
        self.returncode = 0
        sid = self.sid

        async def bye() -> None:
            from app.services.device_namespace import device_disconnect

            if sid:
                self.sim.fake.agents.pop(sid, None)
                await device_disconnect(sid)
            self._gone.set()

        asyncio.get_running_loop().create_task(bye())

    kill = terminate

    def wait(self, timeout: float | None = None) -> int | None:
        self._gone.wait(timeout if timeout is not None else 10)
        return self.returncode


class LocalAgentSim:
    def __init__(self, fake: Any, runner: FakeRunner | None = None) -> None:
        self.fake = fake
        self.runner = runner or FakeRunner(out=IPCONFIG)
        self.spawned: list[dict[str, Any]] = []
        self.procs: list[FakeProc] = []
        self.mode = "ok"  # "ok" | "exit" (dies at once) | "silent" (never connects)

    def spawn(self, argv: list[str], *, env: dict[str, str], cwd: Path, log_file: Path) -> FakeProc:
        self.spawned.append({"argv": list(argv), "env": dict(env), "cwd": cwd, "log": log_file})
        proc = FakeProc(self, list(argv))
        self.procs.append(proc)
        if self.mode == "exit":
            proc.returncode = 2
            Path(log_file).write_text("Connection refused: invalid token\n", encoding="utf-8")
        elif self.mode == "ok":
            asyncio.get_running_loop().create_task(self._run(list(argv), proc))
        return proc

    async def _run(self, argv: list[str], proc: FakeProc) -> None:
        from app.db.session import get_sessionmaker
        from app.services import devices as svc

        flags = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
        config = Path(flags["--config"])
        dispatcher = make_dispatcher(runner=self.runner)
        caps = dispatcher.capabilities()
        if "--pair" in flags:
            async with get_sessionmaker()() as db:
                device, token = await svc.redeem_pairing(
                    db, flags["--pair"], ip="127.0.0.1", name=flags["--name"], os_name="Windows 11",
                    hostname="HOSTPC", capabilities=caps, info={"version": "1.1.0", "addresses": ["192.168.0.226"]})
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"server": flags["--server"], "token": token, "device_id": device.id,
                                          "name": device.name}), encoding="utf-8")
        data = json.loads(config.read_text(encoding="utf-8"))
        sid = f"local-{len(self.spawned)}"
        proc.sid = sid
        self.fake.agents[sid] = FakeAgent(self.fake, data["device_id"], sid, dispatcher)
        await connect(data["token"], sid, "127.0.0.1", {"os": "Windows 11", "hostname": "HOSTPC",
                                                        "capabilities": caps})


def reset_local_agent() -> None:
    """Forget This PC: process state, the app setting, its files and undecided pairing offers."""
    from sqlalchemy import delete, update

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.models.system import AppSetting
    from app.services import local_agent as la

    la._STATE.__init__()
    la._LOCKS.clear()
    for path in (la.config_path(), la.pid_path(), la.policy_path(), la.log_path()):
        path.unlink(missing_ok=True)

    async def run() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(AppSetting).where(AppSetting.key == la.LOCAL_AGENT_SETTING))
            await db.execute(update(Approval).where(Approval.kind == la.LOCAL_AGENT_APPROVAL,
                                                    Approval.status == "pending").values(status="expired"))
            await db.commit()

    asyncio.run(run())


@pytest.fixture
def local_pc(client, clean_devices, fake_sio, monkeypatch):
    """This PC with the agent process simulated (``sim.spawned`` records every start)."""
    from app.services import local_agent as la

    reset_local_agent()
    sim = LocalAgentSim(fake_sio)
    monkeypatch.setattr(la, "_spawn", sim.spawn)
    yield sim
    for proc in sim.procs:  # the simulated agents stop like the server stops its child
        if proc.returncode is None:
            proc.returncode = 0
    reset_local_agent()


def chat_with_origin(ip: str | None, label: str = "Chrome on Windows", text: str = "open ipconfig on this device",
                     client_id: str = "client-abc") -> int:
    """A chat with one user message whose ``meta.origin`` is the browser it came from."""
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.services import chat_service

    async def run() -> int:
        async with get_sessionmaker()() as db:
            chat = Chat(title="Device test")
            db.add(chat)
            await db.flush()
            meta = {"origin": {"ip": ip, "client_id": client_id, "label": label}} if ip else {}
            await chat_service.add_message(db, chat, "user", text, meta=meta)
            await db.commit()
            return chat.id

    return asyncio.run(run())


def set_origin(chat_id: int, ip: str, label: str = "Chrome on Windows") -> None:
    """Put ``meta.origin`` on the latest user message of a chat (what app/routers/chat.py records)."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.chat import Message

    async def run() -> None:
        async with get_sessionmaker()() as db:
            msg = (await db.execute(select(Message).where(Message.chat_id == chat_id, Message.role == "user")
                                    .order_by(Message.id.desc()).limit(1))).scalars().first()
            msg.meta = {**dict(msg.meta or {}), "origin": {"ip": ip, "client_id": "client-xyz", "label": label}}
            await db.commit()

    asyncio.run(run())


def tool_ctx(chat_id: int | None = None, **kw: Any) -> Any:
    from app.skills.tools import ToolContext

    steps: list[str] = []

    async def step(message: str) -> None:
        steps.append(message)

    ctx = ToolContext(user_id=1, chat_id=chat_id, step=step, **kw)
    ctx.extra["steps"] = steps
    return ctx


def call_tool(name: str, args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    from app.skills.tools import call

    return asyncio.run(call(name, ctx or tool_ctx(), args))


def run_background() -> None:
    """Run the background work spawned meanwhile (deferred in tests): e.g. pairing after an approval."""
    from app.services.bg import wait_all

    asyncio.run(wait_all())
