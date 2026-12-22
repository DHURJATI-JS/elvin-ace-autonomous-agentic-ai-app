"""End to end over the network: a real uvicorn server (Socket.IO + FastAPI) on a free loopback port, the real agent
pairing over HTTP (agent.pair), the real AgentClient connecting to /device with its token, a command round trip
(open_url + a screenshot through the socket), then blocking: the agent is kicked and refused on reconnect."""
# ruff: noqa: F811 - pytest fixtures imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import socket
import threading
import time

import pytest

from tests.test_devices_support import FakeRunner, clean_devices, load_agent, make_dispatcher  # noqa: F401


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(client, clean_devices):
    import uvicorn

    from app.main import asgi
    from app.services import devices

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    loop = asyncio.new_event_loop()

    def serve():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.serve())

    thread = threading.Thread(target=serve, name="e2e-uvicorn", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    yield f"http://127.0.0.1:{port}", loop
    server.should_exit = True
    thread.join(10)
    devices._DEVICE_SIDS.clear()
    devices._SID_DEVICE.clear()


def on_server(loop, coro, timeout=20):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


def test_pair_connect_command_block_over_the_network(live_server):
    from app.db.session import get_sessionmaker
    from app.services import devices as svc

    url, server_loop = live_server
    agent_mod = load_agent()

    async def new_code():
        async with get_sessionmaker()() as db:
            return (await svc.create_pairing(db, "E2E Box"))[1]

    code = on_server(server_loop, new_code())
    runner = FakeRunner()
    dispatcher = make_dispatcher(runner=runner)
    hello = agent_mod.system_hello(dispatcher)
    answer = agent_mod.pair(url, code, "ignored-name", hello)  # real HTTP from the agent
    device_id, token = answer["device_id"], answer["token"]
    assert answer["name"] == "E2E Box" and len(token) >= 60

    async def scenario():
        client = agent_mod.AgentClient(url, token, dispatcher)
        task = asyncio.ensure_future(client.connect_once())
        for _ in range(200):
            if svc.online_sids(device_id):
                break
            await asyncio.sleep(0.05)
        assert svc.online_sids(device_id), f"agent did not connect: {client.refused}"

        sent = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
            svc.run_command(device_id, "open_url", {"url": "https://example.com/e2e"}), server_loop))
        assert sent["status"] == "ok", sent
        assert ("open_url", "https://example.com/e2e") in runner.calls

        shot = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
            svc.run_command(device_id, "screenshot", {"max_width": 400}), server_loop))
        assert shot["status"] == "ok" and shot["result"]["width"] == 400
        assert svc.screenshot_path(shot["id"]).read_bytes()[:3] == b"\xff\xd8\xff"

        refused = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
            svc.run_command(device_id, "list_processes", {"limit": 3}), server_loop))
        assert refused["status"] == "ok" and len(refused["result"]["processes"]) <= 3

        async def block():
            async with get_sessionmaker()() as db:
                await svc.block_device(db, device_id, reason="e2e")

        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(block(), server_loop))
        await asyncio.wait_for(task, 15)  # the server closed the connection
        assert client.revoked == "blocked"
        assert not svc.online_sids(device_id)

        import socketio

        again = agent_mod.AgentClient(url, token, dispatcher)
        with pytest.raises(socketio.exceptions.ConnectionError):
            await again.connect_once()
        assert again.refused and "blocked" in again.refused

        bogus = agent_mod.AgentClient(url, "x" * 64, dispatcher)
        with pytest.raises(socketio.exceptions.ConnectionError):
            await bogus.connect_once()
        assert "invalid token" in (bogus.refused or "")

    asyncio.run(scenario())
