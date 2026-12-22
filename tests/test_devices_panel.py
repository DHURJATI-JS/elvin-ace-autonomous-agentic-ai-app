"""The top bar's devices panel: ``GET /api/devices/recognition`` (+ ``/sessions``) and its page wiring.

* shape: this browser, what "this device" / "my device" / "my PC" / "here" mean from it, the paired computers with
  the phrases that pick them, counts and notes; the browser list is paged like every list (``page()``);
* the SAME answers as the planner's device tools for the same origin - the origin is built by the chat router's own
  ``message_origin`` and read back by the tools' ``chat_origin``: loopback = This PC, the agent at the browser's
  address, nothing paired = the pairing offer (the same card title the tools create), two agents = "Which device?";
* login required; read-only: no approvals, pairing codes or cards, writes or sync events;
* the chip opens it from every page (base.html + core/shell.js), the script follows the UI / CSP rules.
"""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from tests.conftest import api_headers, login
from tests.test_devices_local_support import (  # noqa: F401
    IPCONFIG,
    call_tool,
    local_pc,
    tool_ctx,
)
from tests.test_devices_support import (  # noqa: F401
    FakeRunner,
    attach_agent,
    clean_devices,
    fake_sio,
    make_dispatcher,
    pair_device,
)

ROOT = Path(__file__).resolve().parents[1]
HOST_LAN = "192.168.0.226"
PHONE_IP = "192.168.0.23"
ANDROID = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile "
           "Safari/537.36")
WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 "
           "Safari/537.36")
SELF = ["this device", "my device", "my PC", "here"]


@pytest.fixture
def host_ip(monkeypatch):
    """This PC's own addresses, fixed (the test machine's real ones must not decide what "this PC" is)."""
    from app.services import devices as svc

    monkeypatch.setattr(svc, "host_ips", lambda: {HOST_LAN, "127.0.0.1"})
    return HOST_LAN


def browser(app, ip: str, ua: str = WINDOWS) -> TestClient:
    """A signed-in browser of its own (cookie jar, User-Agent) at ``ip``."""
    other = TestClient(app, base_url="http://testserver", client=(ip, 50000), headers={"user-agent": ua})
    login(other)
    return other


def recognition(client: TestClient) -> dict[str, Any]:
    r = client.get("/api/devices/recognition", headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def this_device(data: dict[str, Any]) -> dict[str, Any]:
    """The answer for "this device" - and every other self phrase must have answered the same (the resolver's
    message may quote the phrase: “my PC” is the PC Elvin Ace runs on ...)."""
    phrases = data["this_device"]["phrases"]
    assert [p["phrase"] for p in phrases] == SELF
    first = phrases[0]
    for p in phrases[1:]:
        assert (p["outcome"], p["device"], p["offer"]) == (first["outcome"], first["device"], first["offer"]), p
        expected = first["message"].replace("“this device”", f"“{p['phrase']}”") if first["message"] else None
        assert p["message"] == expected, p
    return first


def origin_of(client: TestClient, ip: str) -> dict[str, Any]:
    """What app/routers/chat.py records as ``meta.origin`` for a message this browser sends (its own function)."""
    from app.routers.chat import message_origin

    cid = client.cookies.get("elvin_cid") or ""
    scope = {"type": "http", "method": "POST", "path": "/api/chats/1/messages", "query_string": b"",
             "client": (ip, 50000), "server": ("testserver", 80), "scheme": "http",
             "headers": [(b"user-agent", client.headers["user-agent"].encode()),
                         (b"cookie", f"elvin_cid={cid}".encode())]}
    return message_origin(Request(scope))


def chat_from(origin: dict[str, Any]) -> int:
    """A chat whose latest user message carries ``origin`` as ``meta.origin`` (exactly what the chat router stores)."""
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.services import chat_service

    async def run() -> int:
        async with get_sessionmaker()() as db:
            chat = Chat(title="Devices panel test")
            db.add(chat)
            await db.flush()
            await chat_service.add_message(db, chat, "user", "open ipconfig on this device", meta={"origin": origin})
            await db.commit()
            return chat.id

    return asyncio.run(run())


def mark_this_pc(device_id: int) -> None:
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run() -> None:
        async with get_sessionmaker()() as db:
            row = await db.get(Device, device_id)
            row.info = {**dict(row.info or {}), "this_pc": True, "addresses": [HOST_LAN]}
            await db.commit()

    asyncio.run(run())


def counts() -> dict[str, Any]:
    """Rows a side effect would add or change: approvals, pairing codes, devices, sessions (with their last seen)."""
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.models.devices import Device, DeviceCommand, DevicePairing
    from app.models.user_session import UserSession

    async def run() -> dict[str, Any]:
        async with get_sessionmaker()() as db:
            out = {m.__name__: int((await db.execute(select(func.count()).select_from(m))).scalar_one())
                   for m in (Approval, DevicePairing, Device, DeviceCommand, UserSession)}
            out["seen"] = sorted((r.id, str(r.last_seen_at)) for r in
                                 (await db.execute(select(UserSession))).scalars().all())
            out["devices"] = sorted((d.id, d.online, d.blocked, str(d.last_seen_at), str(d.info))
                                    for d in (await db.execute(select(Device))).scalars().all())
            return out

    return asyncio.run(run())


# ----------------------------------------------------------------------------- shape + auth
def test_login_required(client):
    for path in ("/api/devices/recognition", "/api/devices/recognition/sessions"):
        r = client.get(path, headers={"accept": "application/json"})
        assert r.status_code == 401, (path, r.status_code)


def test_shape(app, clean_devices, host_ip):
    me = browser(app, "127.0.0.1")
    data = recognition(me)
    assert set(data) == {"origin", "this_browser", "this_device", "agents", "extensions", "this_pc", "counts",
                         "notes", "links"}
    assert data["origin"] == {"ip": "127.0.0.1", "label": "Chrome on Windows", "this_pc": True}
    tb = data["this_browser"]
    assert tb["current"] is True and tb["label"] == "Chrome on Windows" and tb["ip"] == "127.0.0.1"
    assert {"id", "client", "online", "tabs", "blocked", "created_at", "last_seen_at", "expires_at"} <= set(tb)
    for p in data["this_device"]["phrases"]:
        assert set(p) == {"phrase", "self_ref", "outcome", "device", "ready", "message", "offer"} and p["self_ref"]
    assert isinstance(data["this_device"]["also"], list)
    assert data["agents"] == [] and data["extensions"] == []
    assert set(data["counts"]) == {"browsers_online", "sessions", "agents", "agents_online", "extensions"}
    assert data["counts"]["sessions"] >= 1 and data["counts"]["agents"] == 0
    assert "not devices" in data["notes"]["browsers"] and data["links"] == {"devices": "/devices"}
    assert {"state", "paired", "online", "enabled", "supported", "name", "hostname"} <= set(data["this_pc"])


# ----------------------------------------------------------------------------- the same answers as the planner
def planner_origin_of(chat_id: int) -> dict[str, Any] | None:
    """The origin as the device tools read it back from the chat (app/skills/device_tools.py chat_origin)."""
    from app.skills.device_tools import chat_origin

    return asyncio.run(chat_origin(tool_ctx(chat_id)))


def planner_runs(origin: dict[str, Any], ref: str = "this device") -> dict[str, Any]:
    """What the planner's device tools do for ``ref`` in a chat whose message was sent with ``origin``."""
    chat = chat_from(origin)
    from app.services.device_recognition import planner_origin

    assert planner_origin_of(chat) == planner_origin(origin)  # the panel normalises the origin like the tools
    return call_tool("device.network_info", {"device": ref}, tool_ctx(chat))


def resolve(ref: str, origin: dict[str, Any] | None) -> str:
    from app.db.session import get_sessionmaker
    from app.services import devices as svc
    from app.services.device_recognition import planner_origin

    async def run() -> str:
        async with get_sessionmaker()() as db:
            return (await svc.resolve_device(db, ref, origin=planner_origin(origin))).name

    return asyncio.run(run())


def set_addresses(device_id: int, addresses: list[str]) -> None:
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run() -> None:
        async with get_sessionmaker()() as db:
            row = await db.get(Device, device_id)
            row.info = {**dict(row.info or {}), "addresses": addresses}
            await db.commit()

    asyncio.run(run())


def agents_online(app, auth_client, fake_sio, *, this_pc: bool = False) -> dict[str, Any]:
    """Gaming PC (192.168.0.50) and Work Laptop (192.168.0.51) online - and This PC on 127.0.0.1 if asked."""
    out: dict[str, Any] = {}
    specs = [("Gaming PC", "192.168.0.50"), ("Work Laptop", "192.168.0.51")]
    if this_pc:
        specs.insert(0, ("HOSTPC (this PC)", "127.0.0.1"))
    paired = [(name, ip, *pair_device(auth_client, app, name, ip=ip)) for name, ip in specs]
    for n, (name, ip, device_id, token) in enumerate(paired):
        if name.endswith("(this PC)"):
            mark_this_pc(device_id)
        out[name] = attach_agent(fake_sio, device_id, token, sid=f"sid-{n}", ip=ip,
                                 dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    return out


def test_loopback_means_this_pc_like_the_planner(app, auth_client, clean_devices, fake_sio, host_ip):
    agents = agents_online(app, auth_client, fake_sio, this_pc=True)
    me = browser(app, "127.0.0.1")
    data = recognition(me)
    answer = this_device(data)
    assert answer["outcome"] == "device" and answer["device"]["name"] == "HOSTPC (this PC)"
    assert answer["device"]["this_pc"] and answer["ready"] and answer["message"] is None and answer["offer"] is None
    origin = origin_of(me, "127.0.0.1")
    assert data["origin"] == {"ip": "127.0.0.1", "label": origin["label"], "this_pc": True}
    res = planner_runs(origin)  # "open ipconfig on this device", typed in the same browser
    assert res["ok"] and (res["device"], res["device_id"]) == (answer["device"]["name"], answer["device"]["id"])
    assert [c["action"] for c in agents["HOSTPC (this PC)"].commands] == ["network_info"]
    assert agents["Gaming PC"].commands == [] and agents["Work Laptop"].commands == []
    listed = {a["name"]: a for a in data["agents"]}
    pc = listed["HOSTPC (this PC)"]
    assert pc["this_pc"] and pc["online"] and pc["addresses"] == [HOST_LAN] and pc["this_device_here"]
    assert {"HOSTPC (this PC)", *SELF, "this PC"} <= set(pc["phrases"])
    assert "Gaming PC" in listed["Gaming PC"]["phrases"] and not set(SELF) & set(listed["Gaming PC"]["phrases"])
    assert not listed["Gaming PC"]["this_device_here"] and listed["Gaming PC"]["last_ip"] == "192.168.0.50"
    for agent in data["agents"]:  # every listed phrase is what the resolver itself answers from this browser
        for phrase in agent["phrases"]:
            assert resolve(phrase, origin) == agent["name"], phrase
    assert data["counts"]["agents"] == 3 and data["counts"]["agents_online"] == 3


def test_the_agent_at_the_browsers_address_like_the_planner(app, auth_client, clean_devices, fake_sio, host_ip):
    agents = agents_online(app, auth_client, fake_sio)
    laptop = browser(app, "192.168.0.51")  # a browser on the laptop: its agent connected from the same address
    answer = this_device(recognition(laptop))
    assert answer["outcome"] == "device" and answer["device"]["name"] == "Work Laptop" and answer["ready"]
    res = planner_runs(origin_of(laptop, "192.168.0.51"))
    assert res["ok"] and res["device"] == "Work Laptop"
    assert [c["action"] for c in agents["Work Laptop"].commands] == ["network_info"]
    assert agents["Gaming PC"].commands == []
    set_addresses(agents["Work Laptop"].device_id, ["192.168.0.77"])  # another adapter, as the laptop's agent reports
    wifi = browser(app, "192.168.0.77")
    data = recognition(wifi)
    assert this_device(data)["device"]["name"] == "Work Laptop"
    assert planner_runs(origin_of(wifi, "192.168.0.77"))["device"] == "Work Laptop"
    listed = {a["name"]: a for a in data["agents"]}
    assert listed["Work Laptop"]["addresses"] == ["192.168.0.77"] and listed["Work Laptop"]["this_device_here"]


@pytest.mark.parametrize("ip", ["127.0.0.1", PHONE_IP])
def test_nothing_paired_offers_pairing_like_the_planner(app, auth_client, local_pc, host_ip, ip):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.services.device_recognition import PAIR_TITLE

    me = browser(app, ip, ua=ANDROID if ip == PHONE_IP else WINDOWS)
    api_headers(me)
    before = counts()
    data = recognition(me)
    answer = this_device(data)
    assert counts() == before  # the offer is only described: no approval, no pairing code
    assert answer["outcome"] == "pair" and answer["device"] is None and answer["ready"] is False
    assert answer["offer"]["kind"] == "pair" and answer["offer"]["title"] == PAIR_TITLE and answer["offer"]["approval"]
    expected = ("“this device” is the PC Elvin Ace runs on, and no Elvin agent runs there yet." if ip != PHONE_IP
                else "No device is paired yet, so “this device” cannot be controlled.")
    assert answer["message"] == expected and data["agents"] == [] and data["this_pc"]["paired"] is False
    res = planner_runs(origin_of(me, ip))  # the planner: the same reason and exactly this approval card
    assert res["status"] == "awaiting_approval" and local_pc.spawned == []

    async def card() -> Approval:
        async with get_sessionmaker()() as db:
            return await db.get(Approval, res["approval_id"])

    approval = asyncio.run(card())
    assert approval.title == answer["offer"]["title"] and approval.summary.startswith(answer["message"])
    assert counts()["Approval"] == before["Approval"] + 1  # (the tool did create one: the check above can see it)


def test_two_agents_ask_which_device_like_the_planner(app, auth_client, clean_devices, fake_sio, host_ip):
    agents = agents_online(app, auth_client, fake_sio)
    phone = browser(app, PHONE_IP, ua=ANDROID)  # a phone: no agent at its address, two computers online
    data = recognition(phone)
    answer = this_device(data)
    assert answer["outcome"] == "ask" and answer["device"] is None and answer["offer"] is None
    assert answer["message"].startswith("Which device?") and "Chrome on Android (192.168.0.23)" in answer["message"]
    assert "Gaming PC (online)" in answer["message"] and "Work Laptop (online)" in answer["message"]
    res = planner_runs(origin_of(phone, PHONE_IP))
    assert res["ok"] is False and res["error"] == answer["message"]  # word for word what the chat would answer
    assert agents["Gaming PC"].commands == [] and agents["Work Laptop"].commands == []
    phrases = {a["name"]: a["phrases"] for a in data["agents"]}
    assert "Gaming PC" in phrases["Gaming PC"] and "Work Laptop" in phrases["Work Laptop"]
    assert "my laptop" in phrases["Work Laptop"]  # "laptop" names exactly one paired computer
    assert not set(SELF) & (set(phrases["Gaming PC"]) | set(phrases["Work Laptop"]))
    assert planner_runs(origin_of(phone, PHONE_IP), "my laptop")["device"] == "Work Laptop"


def test_this_pc_stopped_or_offline_is_described_not_started(app, auth_client, clean_devices, fake_sio, host_ip):
    """This PC paired but not connected: "this device" still means it; the panel says why it cannot run anything
    and what the tools would do (ask to start it) - without starting it."""
    from app.services import local_agent as la

    device_id, _token = pair_device(auth_client, app, "HOSTPC (this PC)", ip="127.0.0.1")
    mark_this_pc(device_id)
    me = browser(app, "127.0.0.1")
    api_headers(me)
    before = counts()
    answer = this_device(recognition(me))
    assert counts() == before and la._STATE.proc is None
    assert answer["outcome"] == "device" and answer["device"]["this_pc"] and answer["ready"] is False
    assert "offline" in answer["message"] and "This PC" in answer["message"]
    assert answer["offer"]["kind"] in ("start", "auto")


# ----------------------------------------------------------------------------- the browser list (paged)
def test_each_browser_says_what_this_device_means_there(app, auth_client, clean_devices, fake_sio, host_ip):
    from app.services import realtime

    agents = agents_online(app, auth_client, fake_sio)
    on_laptop = browser(app, "192.168.0.51")
    phone = browser(app, PHONE_IP, ua=ANDROID)
    me = browser(app, "127.0.0.1")
    items = me.get("/api/devices/recognition/sessions?limit=50", headers=api_headers(me)).json()["items"]
    by_client = {s["client"]: s for s in items}
    mine = items[0]
    assert mine["current"] and mine["live_ip"] == "127.0.0.1" and mine["this_device"]["outcome"] == "pair"
    row = by_client[on_laptop.cookies.get("elvin_cid")[:6] + "…"]
    assert row["label"] == "Chrome on Windows" and not row["current"] and row["live_ip"] is None
    assert row["this_device"]["device"]["name"] == "Work Laptop"
    phone_row = by_client[phone.cookies.get("elvin_cid")[:6] + "…"]
    assert phone_row["this_device"]["outcome"] == "ask"  # two computers online, none at the phone's address
    # while a browser is online its live address counts (the phone joined the laptop's network meanwhile)
    realtime.PRESENCE["sid-phone"] = {"user_id": 1, "session_id": phone_row["id"], "label": "Chrome on Android",
                                      "client_id": phone.cookies.get("elvin_cid"), "ip": "192.168.0.51",
                                      "since": 0.0}
    try:
        items = me.get("/api/devices/recognition/sessions?limit=50", headers=api_headers(me)).json()["items"]
        phone_row = next(s for s in items if s["id"] == phone_row["id"])
        assert phone_row["online"] and phone_row["live_ip"] == "192.168.0.51" and phone_row["ip"] == PHONE_IP
        assert phone_row["this_device"]["device"]["name"] == "Work Laptop"
    finally:
        realtime.PRESENCE.pop("sid-phone", None)
    assert agents["Work Laptop"].commands == []


def test_browser_list_is_paged(app, clean_devices):
    others = [browser(app, f"192.168.0.{60 + n}") for n in range(3)]
    me = browser(app, "127.0.0.1")
    first = me.get("/api/devices/recognition/sessions?limit=2", headers=api_headers(me)).json()
    assert len(first["items"]) == 2 and first["next_offset"] == 2 and first["items"][0]["current"]
    seen = [s["id"] for s in first["items"]]
    offset = first["next_offset"]
    while offset is not None:
        page = me.get(f"/api/devices/recognition/sessions?offset={offset}&limit=2", headers=api_headers(me)).json()
        assert page["offset"] == offset and not any(s["current"] for s in page["items"])
        seen += [s["id"] for s in page["items"]]
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) >= 4
    clients = {s["client"] for s in me.get("/api/devices/recognition/sessions?limit=100",
                                           headers=api_headers(me)).json()["items"]}
    assert {o.cookies.get("elvin_cid")[:6] + "…" for o in others} <= clients


# ----------------------------------------------------------------------------- read-only
def test_read_only_no_approvals_cards_writes_or_events(app, auth_client, local_pc, host_ip):
    from app.models.devices import Device  # noqa: F401 - the tables exist

    pair_device(auth_client, app, "Gaming PC")  # offline: "this device" from a phone = asks / offers
    me = browser(app, "127.0.0.1")
    phone = browser(app, PHONE_IP, ua=ANDROID)
    headers = {c: api_headers(c) for c in (me, phone)}
    before = counts()
    events = len(local_pc.fake.events)
    for _ in range(3):
        for c in (me, phone):
            for path in ("/api/devices/recognition", "/api/devices/recognition/sessions?limit=5"):
                assert c.get(path, headers=headers[c]).status_code == 200
    assert counts() == before  # no approval, pairing code, device or session change (not even "last seen")
    assert local_pc.fake.events[events:] == []  # no sync / approval / notify event
    assert local_pc.spawned == []


# ----------------------------------------------------------------------------- the chip and the script
JS = ROOT / "app" / "static" / "js"


def test_the_chip_opens_the_panel_on_every_page(auth_client):
    html = auth_client.get("/", headers={"accept": "text/html"}).text
    chip = re.search(r'<button[^>]*id="devices-pill"[^>]*>', html)
    assert chip, "the devices chip is a button"
    tag = chip.group(0)
    assert 'aria-haspopup="dialog"' in tag and 'aria-expanded="false"' in tag and 'aria-controls="devices-panel"' in tag
    assert "hidden" not in re.search(r'class="([^"]*)"', tag).group(1).split()  # on phones too (bottom sheet)
    shell = (JS / "core" / "shell.js").read_text(encoding="utf-8")
    assert 'from "../devices-panel.js"' in shell and "initDevicesPanel();" in shell
    served = auth_client.get("/static/js/devices-panel.js")
    assert served.status_code == 200 and "javascript" in served.headers["content-type"]


def test_panel_script_follows_the_ui_and_csp_rules():
    source = (JS / "devices-panel.js").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    for bad in (r"(?<![\w.])alert\(", r"(?<![\w.])confirm\(", r"(?<![\w.])prompt\(", r"\.innerHTML\b",
                r"\.outerHTML\b", r"insertAdjacentHTML", r"setAttribute\(\s*[\"']style", r"\bonclick\s*=",
                r"\beval\s*\(", r"new Function\s*\(", r"style: "):
        assert not re.search(bad, code), bad
    assert 'from "./core/ui.js"' in code and 'from "./core/api.js"' in code and "liveList(" in code
    assert '"/api/devices/recognition"' in code and '"/api/devices/recognition/sessions"' in code
    for live in ('on("presence"', 'on("device.status"', 'onSync("device"', 'onSync("device_session"',
                 'onSync("device_block"', 'onSync("local_agent"'):
        assert live in code, live
    assert 'e.key === "Escape"' in code and re.search(r'e\.key [!=]== "Tab"', code) and '"aria-modal"' in code
    assert "S.chip.focus()" in code and 'setAttribute("aria-expanded"' in code  # focus returns to the chip
    assert 'href: "/devices"' in code


def test_tailwind_has_the_panel_classes():
    css = (ROOT / "app" / "static" / "css" / "tailwind.css").read_text(encoding="utf-8").replace("\\", "")
    for cls in ("max-h-[88dvh]", "w-[min(440px,calc(100vw-24px))]", "pb-[env(safe-area-inset-bottom)]"):
        assert "." + cls in css, cls


def test_my_laptop_names_the_paired_laptop_even_when_chatting_from_this_pc():
    """Found by the devices panel: from this PC, "my laptop" meant This PC although a "Work Laptop" was paired. Naming
    a kind of computer wins over where the user chats from; "this laptop" still means the one in front of them."""
    from types import SimpleNamespace

    from app.services import devices as svc

    this_pc = SimpleNamespace(id=1, kind="agent", name="DESKTOP-AB12CD3 (this PC)", hostname="DESKTOP-AB12CD3",
                              last_ip="127.0.0.1", info={"this_pc": True}, last_seen_at=None, blocked=False,
                              online=True)
    laptop = SimpleNamespace(id=2, kind="agent", name="Work Laptop", hostname="LAPTOP-1", last_ip="192.168.0.77",
                             info={}, last_seen_at=None, blocked=False, online=True)
    origin = {"ip": "127.0.0.1", "label": "Chrome on Windows"}
    assert svc.resolve_self([this_pc, laptop], origin, "my laptop") is laptop
    assert svc.resolve_self([this_pc, laptop], origin, "on my laptop") is laptop
    assert svc.resolve_self([this_pc, laptop], {"ip": "192.168.0.77"}, "this laptop") is laptop  # chatting from it
