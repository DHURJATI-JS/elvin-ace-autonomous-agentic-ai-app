"""scripts/elvin_api_client.py against the real API over HTTP: ask, files with checksums, download, follow, errors."""

from __future__ import annotations

import importlib.util
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import drain_jobs
from tests.ext_api_support import clam, fresh_limits, make_key  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fresh_limits")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "elvin_api_client.py"


@pytest.fixture(scope="module")
def lib():
    spec = importlib.util.spec_from_file_location("elvin_api_client", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def server(client, app):
    """The test app on a free local port (its lifespan already runs in ``client``)."""
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="error"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(10)


def test_the_example_client(server, lib, clam, fake_llm, tmp_path):  # noqa: F811
    auth, _, chat_id = make_key()
    elvin = lib.Elvin(server, auth["Authorization"].split()[1])
    assert elvin.me()["name"] == "Phone app" and elvin.chats()[0]["id"] == chat_id
    first, second = tmp_path / "menu.md", tmp_path / "prices; \"new\".csv"
    first.write_bytes(b"soup\n" * 2000)
    try:
        second.write_bytes(b"a;b\n1;2\n")
    except OSError:  # Windows does not allow quotes in names
        second = tmp_path / "prices; new.csv"
        second.write_bytes(b"a;b\n1;2\n")
    fake_llm.reply = "Got both."
    worker = threading.Timer(1.0, drain_jobs)
    worker.start()
    answer = elvin.send("Two files", files=[first, second], wait=30)
    worker.join()
    assert answer["status"] == "done" and answer["reply"]["text"] == "Got both."
    names = [f["name"] for f in answer["message"]["files"]]
    assert names[0] == "menu.md" and names[1].startswith("prices")
    saved = elvin.download(answer["message"]["files"][0]["id"], tmp_path / "down")
    assert saved.read_bytes() == first.read_bytes()
    got = []
    for message in elvin.follow(chat_id):
        got.append(message["author"])
        if len(got) == 2:
            break
    assert got == ["client", "assistant"]
    with pytest.raises(lib.ApiError) as refused:
        elvin.upload([SCRIPT.parent / "elvin_api_client.py", tmp_path / "menu.md"] * 6)
    assert refused.value.status == 422 and refused.value.code == "too_many_files"
    with pytest.raises(lib.ApiError) as missing:
        elvin.download(987654)
    assert missing.value.status == 404 and missing.value.code == "not_found"


def test_the_command_line(server, lib, fake_llm, monkeypatch, capsys):
    auth, _, _ = make_key()
    monkeypatch.setenv("ELVIN_URL", server)
    monkeypatch.delenv("ELVIN_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["elvin_api_client.py", "me"])
    assert lib.main() == 2 and "ELVIN_API_KEY" in capsys.readouterr().err
    monkeypatch.setenv("ELVIN_API_KEY", auth["Authorization"].split()[1])
    assert lib.main() == 0 and '"tools": "none"' in capsys.readouterr().out
    fake_llm.reply = "Hello there."
    worker = threading.Timer(1.0, drain_jobs)
    worker.start()
    monkeypatch.setattr(sys, "argv", ["elvin_api_client.py", "ask", "Hi", "--wait", "30"])
    assert lib.main() == 0
    worker.join()
    assert "Elvin: Hello there." in capsys.readouterr().out
    monkeypatch.setenv("ELVIN_API_KEY", "elv_" + "q" * 43)
    assert lib.main() == 1 and "401 invalid_key" in capsys.readouterr().err
