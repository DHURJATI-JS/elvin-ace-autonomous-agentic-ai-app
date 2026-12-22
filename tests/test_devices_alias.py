"""'This device' and its aliases: the device the user is chatting FROM (``meta.origin`` of the chat message).

* alias detection ("this device", "my pc", "here", "localhost" ...) without swallowing named devices;
* resolution table: this PC for loopback / the host's own addresses, else the agent at the origin's address (or
  one it reports), else the only online agent, else "Which device?" - browsers are never devices;
* the tools and the device-controller skill use the chat origin; ipconfig requests are network reads;
* planner: device / network intents, and no useless reflection - the "no device" turn costs 2 model calls (plan +
  answer) instead of 4.
"""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio
import hashlib
import uuid

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_devices_local_support import (  # noqa: F401
    IPCONFIG,
    call_tool,
    chat_with_origin,
    local_pc,
    reset_local_agent,
    set_origin,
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

SELF = ["this device", "my device", "on my device", "current device", "the current device", "here", "right here",
        "this pc", "this PC", "this computer", "my computer", "my laptop", "my pc", "my PC", "localhost",
        "this machine", "my machine", "this laptop", "my own pc", "the computer I'm on", "the pc i am using",
        "this computer's", "127.0.0.1", "::1", "On this device.", "my desktop"]
NOT_SELF = ["Gaming PC", "my gaming pc", "the mac", "my phone", "the laptop", "pc", "laptop", "work laptop",
            "my tablet", "chrome", "this tab", "my browser", "192.168.0.50", "3", ""]


@pytest.mark.parametrize("ref", SELF)
def test_aliases_mean_the_current_device(ref):
    from app.services import devices as svc

    assert svc.is_self_ref(ref), ref


@pytest.mark.parametrize("ref", NOT_SELF)
def test_names_are_not_aliases(ref):
    from app.services import devices as svc

    assert not svc.is_self_ref(ref), ref


def test_self_phrases_inside_requests():
    from app.services import devices as svc

    found = {text: svc.find_self_phrase(text) for text in (
        "open ipconfig on this device", "on my device open ipconfig", "open notepad here", "launch chrome on my pc",
        "open notepad on my gaming pc", "here is a link, open it please", "open spotify on localhost")}
    assert found == {"open ipconfig on this device": "on this device", "on my device open ipconfig": "on my device",
                     "open notepad here": "here", "launch chrome on my pc": "on my pc",
                     "open notepad on my gaming pc": "", "here is a link, open it please": "",
                     "open spotify on localhost": "on localhost"}


# ----------------------------------------------------------------------------- the resolution table
def _add(*specs):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    async def run():
        async with get_sessionmaker()() as db:
            rows = [Device(name=name, os="Windows 11", hostname=name.upper().replace(" ", "-"), online=online,
                           last_ip=ip, info=info or {}, token_hash=hashlib.sha256(name.encode()).hexdigest())
                    for name, ip, online, info in specs]
            db.add_all(rows)
            await db.commit()
            return [r.id for r in rows]

    return asyncio.run(run())


def _resolve(ref, origin_ip=None):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    origin = {"ip": origin_ip, "label": "Chrome on Android", "client_id": "c1"} if origin_ip else None

    async def run():
        async with get_sessionmaker()() as db:
            return (await svc.resolve_device(db, ref, origin=origin)).name

    return asyncio.run(run())


HOST_LAN = "192.168.0.226"
TABLE = [  # (reference, the browser's address, expected device | exception, a phrase of its message)
    ("this device", "127.0.0.1", "HOSTPC (this PC)", None),
    ("my pc", "::1", "HOSTPC (this PC)", None),
    ("here", HOST_LAN, "HOSTPC (this PC)", None),  # a browser on this PC using its LAN address
    ("this computer", "::ffff:127.0.0.1", "HOSTPC (this PC)", None),
    ("my device", "192.168.0.50", "Gaming PC", None),  # the agent connected from the browser's address
    ("this pc", "::ffff:192.168.0.50", "Gaming PC", None),
    ("my laptop", "192.168.0.77", "Work Laptop", None),  # an address the laptop's agent reports
    ("current device", "192.168.0.23", "LocalAgentNeeded", None),  # set per case below
    ("Gaming PC", "127.0.0.1", "Gaming PC", None),  # a name is a name, wherever the browser is
    ("my gaming pc", None, "Gaming PC", None),
    ("the laptop", None, "Work Laptop", None),
]


@pytest.fixture
def host_ip(monkeypatch):
    from app.services import devices as svc

    monkeypatch.setattr(svc, "host_ips", lambda: {HOST_LAN, "127.0.0.1"})
    return HOST_LAN


def test_resolution_table(client, clean_devices, host_ip):
    from app.services import devices as svc

    _add(("HOSTPC (this PC)", "127.0.0.1", True, {"this_pc": True}), ("Gaming PC", "192.168.0.50", True, None),
         ("Work Laptop", "192.168.0.51", False, {"addresses": ["192.168.0.77"]}))
    for ref, ip, expected, _ in TABLE:
        if expected == "LocalAgentNeeded":
            continue
        assert _resolve(ref, ip) == expected, (ref, ip)
    assert _resolve("my laptop", "192.168.0.23") == "Work Laptop"  # a phone: "laptop" names one computer
    with pytest.raises(svc.DeviceError) as exc:  # a phone: two online computers, none at its address
        _resolve("current device", "192.168.0.23")
    detail = exc.value.detail
    assert exc.value.status_code == 409 and detail.startswith("Which device?") and "a browser" in detail
    assert "Gaming PC (online)" in detail and "Work Laptop (offline)" in detail and "not devices" in detail


def test_resolution_fallbacks(client, clean_devices, host_ip):
    from app.services import devices as svc

    with pytest.raises(svc.LocalAgentNeeded):  # nothing paired: offer to pair this PC (from anywhere)
        _resolve("this device", "192.168.0.23")
    with pytest.raises(svc.LocalAgentNeeded):
        _resolve("my device", "127.0.0.1")
    _add(("Gaming PC", "192.168.0.50", True, None))
    with pytest.raises(svc.LocalAgentNeeded):  # on this PC "this device" is this PC, not the gaming PC
        _resolve("this device", "127.0.0.1")
    assert _resolve("this device", "192.168.0.23") == "Gaming PC"  # a phone: the only online computer
    assert _resolve("this device") == "Gaming PC"  # no origin recorded: the only online computer
    _add(("Manual agent", "127.0.0.1", False, None))  # started by hand on this PC (no this-PC marker)
    assert _resolve("here", HOST_LAN) == "Manual agent"
    with pytest.raises(svc.DeviceError) as exc:
        _resolve("the fridge", "127.0.0.1")
    assert exc.value.status_code == 404 and "No device matches" in exc.value.detail


def test_blocked_or_offline_match_is_kept_so_the_reason_is_shown(client, clean_devices, host_ip):
    from app.db.session import get_sessionmaker
    from app.models.devices import Device

    (dev_id,) = _add(("HOSTPC (this PC)", "127.0.0.1", False, {"this_pc": True}))

    async def block():
        async with get_sessionmaker()() as db:
            (await db.get(Device, dev_id)).blocked = True
            await db.commit()

    asyncio.run(block())
    assert _resolve("this device", "127.0.0.1") == "HOSTPC (this PC)"


# ----------------------------------------------------------------------------- the chat origin in the tools
def test_chat_origin_comes_from_the_users_message(client, clean_devices):
    from app.skills.device_tools import chat_origin

    chat = chat_with_origin("::ffff:192.168.0.50", label="Firefox on Windows")
    assert asyncio.run(chat_origin(tool_ctx(chat))) == {"ip": "192.168.0.50", "client_id": "client-abc",
                                                         "label": "Firefox on Windows"}
    assert asyncio.run(chat_origin(tool_ctx(chat_with_origin(None)))) is None
    assert asyncio.run(chat_origin(tool_ctx(None))) is None


def test_tools_act_on_the_device_the_user_chats_from(auth_client, app, clean_devices, fake_sio):
    gaming_id, gaming_token = pair_device(auth_client, app, "Gaming PC")
    laptop_id, laptop_token = pair_device(auth_client, app, "Work Laptop", ip="192.168.0.51")
    gaming = attach_agent(fake_sio, gaming_id, gaming_token,
                          dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    laptop = attach_agent(fake_sio, laptop_id, laptop_token, sid="sid-2", ip="192.168.0.51",
                          dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    chat = chat_with_origin("192.168.0.51", label="Chrome on Windows")  # chatting from the laptop
    res = call_tool("device.network_info", {"device": "this device"}, tool_ctx(chat))
    assert res["ok"] and res["device"] == "Work Laptop" and [c["action"] for c in laptop.commands] == ["network_info"]
    res = call_tool("device.launch_app", {"device": "on my device", "app": "ipconfig"}, tool_ctx(chat))
    assert res["ok"] and res["device"] == "Work Laptop" and res["action"] == "network_info"
    assert gaming.commands == []
    phone = chat_with_origin("192.168.0.23", label="Chrome on Android")
    res = call_tool("device.network_info", {"device": "my phone"}, tool_ctx(phone))
    assert res["ok"] is False and "not devices" in res["error"] and res["retryable"] is False
    res = call_tool("device.network_info", {"device": "this device"}, tool_ctx(phone))
    assert res["ok"] is False and res["error"].startswith("Which device?") and "Chrome on Android" in res["error"]


def test_device_controller_skill_understands_this_device(auth_client, app, clean_devices, fake_sio):
    from app.skills.registry import get_handler

    gaming_id, gaming_token = pair_device(auth_client, app, "Gaming PC")
    laptop_id, laptop_token = pair_device(auth_client, app, "Work Laptop", ip="192.168.0.51")
    attach_agent(fake_sio, gaming_id, gaming_token)
    laptop = attach_agent(fake_sio, laptop_id, laptop_token, sid="sid-2", ip="192.168.0.51",
                          dispatcher=make_dispatcher(runner=FakeRunner(out=IPCONFIG)))
    chat = chat_with_origin("192.168.0.51")
    handler = get_handler("device-controller")
    res = asyncio.run(handler(tool_ctx(chat), {"request": "open ipconfig on this device"}))
    assert res["done"] and res["device"] == "Work Laptop", res
    assert [c["action"] for c in laptop.commands] == ["network_info"]
    assert "192.168.0.226/24" in res["summary"]


def test_device_controller_offers_pairing_this_pc(auth_client, local_pc):
    from app.skills.registry import get_handler

    chat = chat_with_origin("127.0.0.1")
    res = asyncio.run(get_handler("device-controller")(tool_ctx(chat), {"request": "on my device open ipconfig"}))
    assert res["ok"] is False and "approval" in res["error"] and local_pc.spawned == []
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    assert [a["title"] for a in pending if a["kind"] == "device.local_agent"] == \
        ["Pair this PC so Elvin can control it"]


# ----------------------------------------------------------------------------- planner
@pytest.mark.parametrize("text,intents", [
    ("open ipconfig on this device", {"device", "network"}),
    ("on my device open ipconfig", {"device", "network"}),
    ("open ipconfig now, on this device", {"device", "network"}),
    ("ipconfig", {"network"}),
    ("what's my ip address?", {"network"}),
    ("show me the network adapters", {"network"}),
    ("what are my dns servers", {"network"}),
    ("whats the mac address of this pc", {"network", "device"}),
    ("open notepad here", {"device"}),
])
def test_device_and_network_requests_are_actionable(text, intents):
    from app.services.planner import INTENT_TOOLS, detect_intents

    found = detect_intents(text)
    assert found.actionable and intents <= found.names, (text, found)
    offered = {t for i in found.intents for t in INTENT_TOOLS.get(i, [])}
    assert "device.network_info" in offered or "network" not in intents


@pytest.mark.parametrize("text", ["what is a mac address?", "how does dns work?", "explain ip addresses"])
def test_network_knowledge_questions_stay_plain_answers(text):
    from app.services.planner import detect_intents

    assert not detect_intents(text).actionable, text


def test_offline_rules_read_the_network_info():
    from app.services.planner import detect_intents, rule_based_steps

    steps = rule_based_steps(detect_intents("open ipconfig on this device"), "open ipconfig on this device", [])
    assert [(s.tool, s.args) for s in steps][:2] == [("device.network_info", {"device": "this device"}),
                                                     ("device.list", {})]


def _turn_calls(fake_llm) -> dict[str, int]:
    """The model calls of one chat turn by kind (the chat-title call of a first turn is not part of the turn)."""
    kinds = {"plan": 0, "reflect": 0, "answer": 0, "other": 0}
    for messages in fake_llm.calls:
        system = str(messages[0].get("content") or "")
        if "short chat titles" in system:
            continue
        kind = ("plan" if "planner of Elvin Ace" in system else "reflect" if "review an agent's progress" in system
                else "answer" if "Work done for this request" in system else "other")
        kinds[kind] += 1
    return kinds


def _plan(*steps):
    return {"mode": "tools", "skill": None, "inputs": {}, "reply_hint": "",
            "steps": [{"id": f"s{i}", "tool": tool, "args": args, "why": "the user asked"}
                      for i, (tool, args) in enumerate(steps, 1)]}


def _ask(client, text: str, origin: str | None) -> tuple[int, dict]:
    cid = client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]
    r = client.post(f"/api/chats/{cid}/messages", json={"content": text, "effort": "max"},
                    headers=api_headers(client, uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    if origin:
        set_origin(cid, origin)
    drain_jobs()
    msgs = client.get(f"/api/chats/{cid}/messages?limit=50", headers=api_headers(client)).json()["items"]
    return cid, [m for m in msgs if m["role"] == "assistant"][-1]


@pytest.fixture
def scripted(monkeypatch, fake_llm):
    """The model's JSON answers by prompt: ``plan`` for the planner, ``reflect`` for the review round (every call is
    still counted in ``fake_llm.calls``)."""
    import copy

    from app.services import llm_router

    script: dict = {}

    async def json_call(self, messages, *, schema=None, route="general", effort="medium", retries=1,
                        max_tokens=None, log=None, fix=None):
        fake_llm.calls.append(list(messages))
        system = str(messages[0].get("content") or "")
        key = "plan" if "planner of Elvin Ace" in system else "reflect" if "review an agent's progress" in system \
            else None
        if key is None or script.get(key) is None:
            raise ValueError("no scripted reply")
        return copy.deepcopy(script[key])

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    fake_llm.reply = "Here is what happened."
    return script


@pytest.mark.parametrize("case", ["no device paired", "unknown device"])
def test_the_no_device_turn_answers_without_reflection(auth_client, local_pc, fake_llm, scripted, monkeypatch, case):
    """The owner's turn: "on my device open ipconfig" with no device paired. Before: the plan, two review rounds
    whose read steps hit the same wall, the answer = 4 model calls (181 s on the real model). Now: plan + answer, and
    when everything waits for the user, the plan alone: the reply names what to approve (PlanRun.only_waiting).
    "no device paired" = this PC from this PC: the pairing card, nothing to retry until the user decides; "unknown
    device" = the original failure ("No device matches ... none paired yet"), which no retry can fix."""
    from app.services import planner

    if case == "no device paired":
        text = "on my device open ipconfig"
        step, again = ("device.launch_app", {"device": "my device", "app": "ipconfig"}), {"device": "my device"}
    else:
        text, step, again = ("open ipconfig on the fridge", ("device.network_info", {"device": "the fridge"}),
                             {"device": "the fridge"})
    scripted["plan"] = _plan(step)
    scripted["reflect"] = {"done": False, "steps": [{"id": "r1", "tool": "device.network_info", "args": again,
                                                     "why": "read it instead"}]}
    _cid, answer = _ask(auth_client, text, "127.0.0.1")
    waiting = case == "no device paired"
    assert _turn_calls(fake_llm) == {"plan": 1, "reflect": 0, "answer": int(not waiting), "other": 0}
    (s1,) = answer["meta"]["plan"]["steps"]
    if case == "no device paired":
        assert s1["status"] == "pending_approval"
        (card,) = answer["meta"]["cards"]
        assert card["kind"] == "device.local_agent" and card["title"] == "Pair this PC so Elvin can control it"
    else:
        assert s1["status"] == "failed" and "No device matches" in s1["error"] and "none paired yet" in s1["error"]
    assert local_pc.spawned == []

    # control: the same turn with the old behaviour (always reflect) costs 4 calls
    fake_llm.calls.clear()
    monkeypatch.setattr(planner.PlanRun, "nothing_to_retry", lambda self: False)
    _cid, answer = _ask(auth_client, text, "127.0.0.1")
    assert _turn_calls(fake_llm) == {"plan": 1, "reflect": 2, "answer": int(not waiting), "other": 0}
    assert len(answer["meta"]["plan"]["steps"]) == 3 and local_pc.spawned == []


def test_partial_success_still_reflects(auth_client, local_pc, fake_llm, scripted):
    """A step that worked keeps the review round (it may finish the job)."""
    scripted["plan"] = _plan(("device.list", {}), ("device.network_info", {"device": "the fridge"}))
    scripted["reflect"] = {"done": True, "steps": []}
    _ask(auth_client, "list my devices and open ipconfig on the fridge", "127.0.0.1")
    assert _turn_calls(fake_llm)["reflect"] >= 1


def test_final_failure_rules():
    from app.services.planner import Intent, PlanRun, StepRec

    run = PlanRun(None, 1, 1, "x", "max", 16, Intent(["device"], True, False))
    cases = [("failed", "No device matches “x”. Paired devices: none paired yet.", None, True),
             ("failed", "Gaming PC is offline - start the Elvin agent on it.", None, True),
             ("failed", "the device refused: launching 'cmd' is denied by this device's policy", None, True),
             ("failed", "This PC (HOSTPC) is not paired yet - no Elvin agent runs there. Asked for your approval "
                        "(“Pair this PC so Elvin can control it”) - nothing has been done yet.", None, True),
             ("unavailable", "FLUX is switched off", None, True),
             ("failed", "no answer from the device within 40 s", None, False),
             ("failed", "Could not reach Gaming PC.", {"retryable": True}, False),
             ("failed", "something odd", {"retryable": False}, True)]
    for i, (status, error, out, final) in enumerate(cases):
        step = StepRec(f"s{i}", "device.command", {}, status=status, error=error)
        if out is not None:
            run.outputs[step.id] = out
        assert run._final_failure(step) is final, error
    run.steps = [StepRec("a", "t", {}, status="failed", error="No device matches x"),
                 StepRec("b", "t", {}, status="pending_approval")]
    assert run.nothing_to_retry()
    run.steps.append(StepRec("c", "t", {}, status="ok"))
    assert not run.nothing_to_retry()  # partial success: reflect
    run.steps = [StepRec("a", "t", {}, status="failed", error="timed out after 600s")]
    assert not run.nothing_to_retry()  # another try may work
