"""System assistant (app/services/system_diag.py): "why is it busy?", "who is using the GPU?", "how many devices?" and
"what can't it reach?" - the same numbers-backed answers in the terminal, on the command line, in the chat and on the
System page. psutil, the GPU counters, sockets and services are faked: nothing here looks at the real PC."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import asyncio
import importlib.util
import socket
import subprocess
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import httpx
import psutil
import pytest

from app.services import gpu_memory
from app.services import system_diag as diag
from tests.conftest import ROOT, api_headers, drain_jobs
from tests.test_planner_flow import assistants, new_chat, send
from tests.test_security_gates import llm, plan_run, rec  # noqa: F401

GIB = 1024**3
MIB = 1024**2


# ------------------------------------------------------------------------------------------------- a fake PC
@pytest.fixture
def pc(monkeypatch) -> SimpleNamespace:
    """A PC with 16 threads, 32 GB of memory, a 16 GB graphics card and a few programs."""
    state = SimpleNamespace(
        procs={10: ("llama-server", 320.0, 9 * GIB, 0.0), 11: ("chrome", 80.0, 2 * GIB, 5 * MIB),
               12: ("chrome", 16.0, 1 * GIB, 0.0), 13: ("MsMpEng", 8.0, 300 * MIB, 40 * MIB)},
        known={10: diag.GEMMA}, cpu=60.0, ram=55.0, disk=(1 * MIB, 2 * MIB),
        gpu={10: (9 * GIB, 100 * MIB), 11: (1 * GIB, 0)}, gpu_used=12 * GIB, gpu_shared=0,
        engines={"pid_10_luid_0x0_0x1_phys_0_eng_0_engtype_Compute": 72.0,
                 "pid_11_luid_0x0_0x1_phys_0_eng_0_engtype_Compute": 3.0,
                 "pid_11_luid_0x0_0x1_phys_0_eng_5_engtype_VideoDecode": 20.0},
        jobs={"running": 0, "queued": 0, "titles": []})
    moments = iter(range(10_000))

    def machine(_psutil: Any) -> dict[str, float]:
        n = next(moments) % 2  # first and second reading of one sample
        return {"cpu_total": 100.0 * n, "cpu_busy": state.cpu * n, "disk_read": 0, "disk_write": 0, "switches": 0,
                "interrupts": 0}

    async def jobs() -> dict[str, Any]:
        return state.jobs

    async def no_gateway() -> None:
        return None

    monkeypatch.setattr(diag, "SAMPLE_S", 0.0)
    monkeypatch.setattr(diag, "_windows_processes", lambda _s: dict(state.procs))
    monkeypatch.setattr(diag, "_machine", machine)
    monkeypatch.setattr(diag, "known_processes", lambda _gw=None: dict(state.known))
    monkeypatch.setattr(diag, "gateway_state", no_gateway)
    monkeypatch.setattr(diag, "app_jobs", jobs)
    monkeypatch.setattr(diag, "graphics_cards", lambda: [{"name": "Test Card 16 GB", "total": 16 * GIB}])
    monkeypatch.setattr(diag, "_vram_total", lambda cards: cards[0]["total"])
    monkeypatch.setattr(diag, "gpu_engines", lambda *_a: diag.parse_engines(state.engines))
    monkeypatch.setattr(gpu_memory, "read", lambda total=0: gpu_memory.GpuMemory(
        total=total, used=state.gpu_used, shared=state.gpu_shared, procs=dict(state.gpu)))
    monkeypatch.setattr(psutil, "cpu_count", lambda *a, **k: 16)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(
        percent=state.ram, total=32 * GIB, available=int(32 * GIB * (1 - state.ram / 100))))
    monkeypatch.setattr(psutil, "swap_memory", lambda: SimpleNamespace(percent=12.0))
    monkeypatch.setattr(psutil, "boot_time", lambda: (datetime.now(UTC) - timedelta(hours=5)).timestamp())
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(name=lambda: state.procs[pid][0] + ".exe"))
    return state


@pytest.fixture
def links(monkeypatch) -> dict[str, Any]:
    """Every connection check, faked: ``links["redis"] = ConnectionRefusedError()`` makes Redis fail."""
    state: dict[str, Any] = {"calls": []}
    for key, fn in {"internet": "_internet", "dns": "_dns", "gateway": "_gateway", "model_runner": "_model_runner",
                    "postgres": "_postgres", "redis": "_redis", "clamav": "_clamav"}.items():
        def fake(key: str = key) -> Any:
            async def probe() -> tuple[bool | None, str]:
                state["calls"].append(key)
                result = state.get(key, (True, "answers"))
                if isinstance(result, Exception):
                    raise result
                return result
            return probe
        monkeypatch.setattr(diag, fn, fake())

    async def helper(name: str, base: str) -> tuple[bool | None, str]:
        key = {"embed": "embeddings", "rerank": "reranker"}[name]
        state["calls"].append(key)
        result = state.get(key, (True, "answers"))
        if isinstance(result, Exception):
            raise result
        return result

    async def agents(live: bool) -> tuple[bool | None, str]:
        return state.get("agents", (True, "1 device connected"))

    monkeypatch.setattr(diag, "_helper", helper)
    monkeypatch.setattr(diag, "_agents", agents)
    async def app_running() -> bool:
        return state.get("app", True)

    monkeypatch.setattr(diag, "app_running", app_running)
    monkeypatch.setattr(diag, "docker_running", lambda: state.get("docker", True))
    return state


def ask(question: str = "", **kw: Any) -> dict[str, Any]:
    return asyncio.run(diag.answer(question, **kw))


# ------------------------------------------------------------------------------------------------- questions
@pytest.mark.parametrize(("question", "topics"), [
    ("why is it busy?", ["busy"]), ("Why is my PC so slow right now?", ["busy"]), ("what is eating my RAM", ["busy"]),
    ("who is using the gpu?", ["gpu"]), ("is my GPU busy?", ["gpu"]), ("who uses the gpu memory", ["gpu"]),
    ("is the gpu or the cpu busy?", ["busy", "gpu"]),
    ("how many devices?", ["devices"]), ("how many devices are connected?", ["devices"]),
    ("are my connections ok?", ["connections"]), ("is redis down?", ["connections"]),
    ("fix my connection", ["troubleshoot"]), ("troubleshoot", ["troubleshoot"]), ("try again", ["troubleshoot"]),
    ("", list(diag.TOPICS)), ("system health", list(diag.TOPICS)), ("what's the capital of France?", []),
])
def test_questions_pick_their_reports(question, topics):
    assert diag.classify(question) == topics


@pytest.mark.parametrize(("text", "tool", "direct"), [
    ("why is my PC busy?", "system.diagnose", True), ("Why is it busy?", "system.diagnose", True),
    ("what's using my GPU?", "system.gpu", True), ("how many devices are connected?", "system.devices", True),
    ("which browsers are online?", "system.devices", True),
    ("why can't I reach the gateway?", "system.connections", True),
    ("fix my internet connection", "system.troubleshoot", True), ("is the database down?", "system.connections", True),
    ("why is my laptop slow?", "system.diagnose", False),  # maybe a paired laptop: the model picks the tools
])
def test_chat_questions_reach_the_system_tools(text, tool, direct):
    from app.services import planner
    from app.skills import routing

    intent = planner.detect_intents(text)
    assert intent.actionable and "diagnose" in intent.names, intent
    assert [s.tool for s in planner.rule_based_steps(intent, text, [])] == [tool]
    assert tool in plan_run(tuple(intent.intents)).candidate_tools()
    assert routing.direct(intent.intents, text) is direct


@pytest.mark.parametrize("text", [
    "why can't I reach my goals?", "which GPU should I buy for gaming?", "how many devices can I pair?",
    "is my boss busy today?", "fix my resume", "write a story about a slow computer", "check my email", "what is RAM?",
    "check my database schema", "fix the network in my docker-compose file", "test my database queries",
    "fix the connection between these two tables", "restore my database",
])
def test_ordinary_questions_do_not(text):
    from app.services import planner

    assert "diagnose" not in planner.detect_intents(text).names


@pytest.mark.parametrize(("question", "tool"), [
    ("who is using my gpu?", "system.gpu"), ("why is my PC busy?", "system.diagnose"),
    ("how many devices are connected?", "system.devices"), ("why can't I reach the gateway?", "system.connections"),
    ("fix my connection", "system.troubleshoot"),
])
def test_the_chat_answers_from_the_measurement_without_a_planning_call(auth_client, llm, rec, question, tool):
    rec.install(tool, {"ok": True, "summary": "The GPU is 72% busy.", "details": []})
    chat = new_chat(auth_client)
    send(auth_client, chat, question)
    drain_jobs()
    assert rec.of(tool) == [{}] and "plan" not in llm.seen  # no model call on a PC that is busy already
    reply = assistants(auth_client, chat)[-1]
    assert reply["status"] == "done" and [s["tool"] for s in reply["meta"]["plan"]["steps"]] == [tool]


def test_the_terminal_form_works_in_the_chat_too():
    from app.services import planner

    intent = planner.detect_intents('--system "who is using the gpu?"')
    assert [s.tool for s in planner.rule_based_steps(intent, '--system "who is using the gpu?"', [])] == ["system.gpu"]
    everything = planner.rule_based_steps(planner.detect_intents("elvin --system"), "elvin --system", [])
    assert [s.tool for s in everything] == ["system.diagnose", "system.devices", "system.connections"]


def test_the_answer_prompt_holds_the_measured_numbers(pc):
    """The model writes the reply from the results block: the numbers must fit in it, not be cut off."""
    from app.services.planner import StepRec

    async def measured() -> dict[str, Any]:
        from app.skills.tools import ToolContext, call

        return await call("system.diagnose", ToolContext(user_id=1), {})

    step = StepRec("s1", "system.diagnose", {})
    step.status = "ok"
    run_ = plan_run(("diagnose",), [step], {"s1": asyncio.run(measured())})
    block = run_.results_block()
    for number in ("75% busy with Gemma (gateway)", "CPU 60% of 16 threads", "Google Chrome (2 processes) 6%",
                   "12.0 GB of 16.0 GB in use"):
        assert number in block, number


# ------------------------------------------------------------------------------------------------- why is it busy
def test_why_is_it_busy_adds_up_programs_and_names_the_model_servers(pc):
    report = asyncio.run(diag.busy_report())
    gemma, chrome = report["top_cpu"][:2]
    assert gemma == {"name": diag.GEMMA, "elvin": True, "processes": 1, "cpu_percent": 20.0, "ram_mb": 9216,
                     "io_mb_s": 0.0}
    assert chrome["name"] == "Google Chrome" and chrome["processes"] == 2 and chrome["cpu_percent"] == 6.0
    assert [g["name"] for g in report["top_ram"]][:2] == [diag.GEMMA, "Google Chrome"]
    assert report["top_disk"][0]["name"] == "Windows Defender"
    assert [m["name"] for m in report["models"]] == [diag.GEMMA]
    text = "\n".join(report["lines"])
    assert "CPU 60% of 16 threads" in text and "Google Chrome (2 processes)" in text and "started 5 hours ago" in text
    assert report["summary"].startswith("The GPU is 75% busy with Gemma (gateway), which is writing an answer.")


def _groups() -> list[diag.Group]:
    return [diag.Group("Windows Defender", False, 1, 35.0, 1 * GIB, 180 * MIB),
            diag.Group("Google Chrome", False, 9, 10.0, 6 * GIB, 0)]


@pytest.mark.parametrize(("machine", "gpu", "jobs", "level", "words"), [
    ({"cpu_percent": 92, "ram_percent": 50}, None, {}, "busy",
     "The processor is at 92%, mostly because of Windows Defender with 35%, which is scanning files."),
    ({"cpu_percent": 30, "ram_percent": 94}, None, {}, "busy",
     "Memory is almost full (94% in use), mostly because of Google Chrome with 6.0 GB."),
    ({"cpu_percent": 30, "ram_percent": 50, "disk_read": 200 * MIB, "disk_write": 0}, None, {}, "busy",
     "The disk is busy (200.0 MB/s), mostly because of Windows Defender with 180.0 MB/s"),
    ({"cpu_percent": 30, "ram_percent": 94}, {"memory_spill": 2 * GIB, "programs": [{"name": "Gemma (gateway)"}]}, {},
     "busy", "The GPU's memory is over-full (2.0 GB too much)"),
    ({"cpu_percent": 10, "ram_percent": 50}, None, {"running": 2, "titles": ["Making a picture"]}, "working",
     "Elvin is working on 2 jobs (“Making a picture”)"),
    ({"cpu_percent": 10, "ram_percent": 50}, None, {}, "calm", "The PC is not busy right now: the processor is at 10%"),
])
def test_the_likely_cause_is_one_plain_sentence(machine, gpu, jobs, level, words):
    found, sentence = diag.likely_cause({"groups": _groups(), **machine}, gpu, jobs)
    assert found == level and words in sentence and sentence.endswith(".")


def test_processes_are_read_with_psutil_where_the_windows_counters_are_missing(monkeypatch):
    class Fake:
        def __init__(self, pid: int, name: str, per_look: float) -> None:
            self.pid, self._name, self.per_look, self.looks = pid, name, per_look, 0

        def oneshot(self) -> Any:
            import contextlib

            return contextlib.nullcontext()

        def cpu_times(self) -> Any:
            self.looks += 1
            return SimpleNamespace(user=self.per_look * self.looks, system=0.0)

        def memory_info(self) -> Any:
            return SimpleNamespace(rss=GIB)

        def io_counters(self) -> Any:
            return SimpleNamespace(read_bytes=0, write_bytes=0)

        def name(self) -> str:
            return self._name

    class Gone(Fake):
        def cpu_times(self) -> Any:
            raise psutil.NoSuchProcess(self.pid)

    monkeypatch.setattr(diag, "_windows_processes", lambda _s: None)
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: [Fake(0, "idle", 9), Fake(7, "busy.exe", 5.0),
                                                                 Fake(8, "quiet.exe", 0.0), Gone(9, "gone.exe", 1.0)])
    sample = diag.sample_processes({}, interval=0.01)
    by = {g.label: g for g in sample["groups"]}
    assert set(by) == {"busy", "quiet"} and by["busy"].cpu > 0 == by["quiet"].cpu and by["busy"].rss == GIB


def test_process_counters_are_parsed_without_the_total_and_the_idle_process():
    cpu = {"_Total:0": 900.0, "Idle:0": 800.0, "chrome:41": 50.0, "my:app:42": 10.0}
    assert diag.parse_processes(cpu, {"chrome:41": 5.0}, {"my:app:42": 7.0}) == {
        41: ("chrome", 50.0, 5.0, 0.0), 42: ("my:app", 10.0, 0.0, 7.0)}


def test_a_report_that_cannot_be_measured_says_so(pc, monkeypatch):
    def broken(_known: Any = None, interval: float = 0) -> dict[str, Any]:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(diag, "sample_processes", broken)
    result = ask("why is it busy?")
    assert result["lines"] == ["This could not be measured: the check failed (RuntimeError)."]


# ------------------------------------------------------------------------------------------------- GPU
def test_gpu_engine_time_counts_the_busiest_engine():
    busy, procs = diag.parse_engines({
        "pid_5_luid_0x0_0xA_phys_0_eng_0_engtype_3D": 40.0, "pid_6_luid_0x0_0xA_phys_0_eng_0_engtype_3D": 30.0,
        "pid_5_luid_0x0_0xA_phys_0_eng_3_engtype_Copy": 5.0, "something else": 99.0})
    assert busy == 70.0 and procs == {5: 40.0, 6: 30.0}


def test_who_is_using_the_gpu(pc):
    report = asyncio.run(diag.gpu_report())
    assert report["programs"][0] == {"name": diag.GEMMA, "elvin": True, "memory": 9 * GIB, "busy_percent": 72.0}
    assert report["programs"][1]["name"] == "Google Chrome" and report["programs"][1]["busy_percent"] == 20.0
    assert report["summary"].startswith("The GPU is 75% busy and 12.0 GB of 16.0 GB of GPU memory is in use.")
    assert "Most of it belongs to Gemma (gateway) with 9.0 GB" in report["summary"]
    assert any("Test Card 16 GB" in line for line in report["lines"])


def test_an_over_full_gpu_is_explained(pc):
    pc.gpu_used, pc.gpu_shared = 15 * GIB, 3 * GIB
    assert "over-full: 2.0 GB spilled into normal memory" in asyncio.run(diag.gpu_report())["summary"]


def test_without_gpu_counters_the_answer_is_honest(pc, monkeypatch):
    monkeypatch.setattr(gpu_memory, "read", lambda total=0: None)
    monkeypatch.setattr(diag, "gpu_engines", lambda *_a: None)
    result = ask("who is using the gpu?")
    assert "can't see who uses the GPU" in result["summary"] and result["reports"][0]["ok"] is False


# ------------------------------------------------------------------------------------------------- devices
def _add_devices() -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.devices import Device
    from app.models.user_session import UserSession

    now = datetime.now(UTC)

    async def run() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(UserSession))
            await db.execute(delete(Device))
            for sid, client, label, seen in (("a" * 64, "c1", "Chrome on Windows", 10),
                                             ("b" * 64, "c1", "Chrome on Windows", 4000),
                                             ("c" * 64, "c2", "Safari on iPhone", 90_000)):
                db.add(UserSession(id=sid, user_id=1, client_id=client, device_label=label,
                                   expires_at=now + timedelta(days=1), last_seen_at=now - timedelta(seconds=seen)))
            db.add(Device(name="Test PC", kind="agent", online=True, token_hash="t1", info={"this_pc": True}))
            db.add(Device(name="Old laptop", kind="agent", online=False, token_hash="t2", info={},
                          last_seen_at=now - timedelta(hours=3)))
            await db.commit()

    asyncio.run(run())


def test_how_many_devices(auth_client, monkeypatch):
    from app.services import monitor

    _add_devices()
    monkeypatch.setattr(monitor, "browsers_online", lambda: [{"client_id": "c1", "label": "Chrome on Windows"}])
    live = asyncio.run(diag.devices_report(live=True))
    assert live["browsers_signed_in"] == 2 and live["browsers_online"] == 1 and live["agents_online"] == 1
    assert live["summary"].startswith("2 browsers signed in, 1 online (Chrome on Windows). 2 devices paired")
    assert "This PC's agent is online." in live["summary"]
    assert any("Old laptop" in line and "offline, last seen 3 hours ago" in line for line in live["lines"])

    async def up() -> bool:
        return True

    async def down() -> bool:
        return False

    monkeypatch.setattr(diag, "app_running", up)
    command_line = asyncio.run(diag.devices_report(live=False))  # another process: the browsers seen just now
    assert command_line["browsers_online"] == 1 and "in the last 3 minutes" in command_line["lines"][-1]
    monkeypatch.setattr(diag, "app_running", down)  # the marks in the database are left over from its last run
    stopped = asyncio.run(diag.devices_report(live=False))
    assert stopped["browsers_online"] == 0 == stopped["agents_online"]
    assert stopped["summary"].startswith("Elvin Ace is not running, so no device is connected. 2 browsers signed in")


# ------------------------------------------------------------------------------------------------- connections
def _chain(outer: Exception, inner: Exception) -> Exception:
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(("error", "cause", "words"), [
    (ConnectionRefusedError(10061, "refused 192.0.2.7"), "refused", "nothing is running at its address"),
    (_chain(httpx.ConnectError("failed"), ConnectionRefusedError()), "refused", "nothing is running at its address"),
    (TimeoutError(), "timeout", "it did not answer in time"),
    (httpx.ReadTimeout("http://user:pw@192.0.2.7"), "timeout", "it did not answer in time"),
    (socket.gaierror(11001, "getaddrinfo failed"), "dns", "its name cannot be looked up (DNS)"),
    (RuntimeError('password authentication failed for user "elvin"'), "auth", "it refused the login"),
    (OSError("no route to 192.0.2.7"), "unreachable", "it cannot be reached"),
    (diag.CheckFailed("not_ready", "it is still starting"), "not_ready", "it is still starting"),
    (ValueError("postgres://user:pw@192.0.2.7"), "error", "the check failed (ValueError)"),
])
def test_failures_are_explained_without_addresses_or_logins(error, cause, words):
    assert diag.explain(error) == (cause, words)


def test_a_failing_check_is_a_result_with_its_reason(links):
    links.update(redis=ConnectionRefusedError(), clamav=TimeoutError(), dns=socket.gaierror())
    report = asyncio.run(diag.connections_report())
    by = {c["key"]: c for c in report["checks"]}
    assert report["failing"] == ["DNS (name lookup)", "Redis (job queue)", "ClamAV (virus scan)"]
    assert by["redis"]["cause"] == "refused" and "docker compose start redis" in by["redis"]["hint"]
    assert by["gateway"]["ok"] is True and by["gateway"]["latency_ms"] is not None
    assert report["summary"].startswith("3 of 10 connections do not work: DNS (name lookup):")
    text = "\n".join(report["lines"])
    assert "OK    Internet" in text and "DOWN  Redis (job queue)" in text


def test_docker_that_is_off_is_the_reason_not_each_container(links):
    links.update(redis=ConnectionRefusedError(), postgres=ConnectionRefusedError(), docker=False)
    report = asyncio.run(diag.connections_report())
    hints = {c["key"]: c["hint"] for c in report["checks"] if c["ok"] is False}
    assert hints == {k: "Docker is not running: start Docker Desktop, its services start with it"
                     for k in ("postgres", "redis")}


def test_all_connections_work(links):
    assert ask("are my connections ok?")["summary"] == "All 10 connections work."


@pytest.fixture
def web() -> Iterator[SimpleNamespace]:
    """A tiny local server: ``/200``, ``/401`` ... answer with that status."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(int(self.path.strip("/").split("/")[0]))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}")
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(("status", "cause"), [(200, ""), (404, ""), (401, "auth"), (503, "not_ready")])
def test_http_checks_read_the_status(web, status, cause):
    async def probe() -> tuple[bool | None, str]:
        await diag._get(f"{web.url}/{status}/models")
        return True, "answers"

    result = asyncio.run(diag.check("gateway", "AI gateway", probe))
    assert (result.ok, result.cause) == (not cause, cause)


# ------------------------------------------------------------------------------------------------- the answer
def test_an_unknown_question_gets_help_and_the_full_status(pc, links, auth_client):
    result = ask("what's the capital of France?")
    assert result["known"] is False and result["lines"][0] == diag.HELP
    assert [r["topic"] for r in result["reports"]] == list(diag.TOPICS)


def test_the_command_line_says_when_the_app_itself_is_down(links):
    links["app"] = False
    report = asyncio.run(diag.connections_report(live=False))
    assert report["checks"][0]["name"] == "Elvin Ace" and "elvin.ps1 start" in report["checks"][0]["hint"]
    assert "app" not in {c["key"] for c in asyncio.run(diag.connections_report(live=True))["checks"]}


def test_the_command_line_tries_again_a_few_times(links):
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            links.pop("redis")

    links["redis"] = ConnectionRefusedError()
    report = asyncio.run(diag.recheck(False, waits=(2, 5), sleep=sleep))
    assert waits == [2, 5] and report["tried"] == 3 and report["failing"] == []
    assert links["calls"].count("redis") == 3 and links["calls"].count("gateway") == 1  # only the failing one again
    links["redis"] = ConnectionRefusedError()
    report = asyncio.run(diag.recheck(False, waits=(0,)))
    assert "The running app keeps trying" in report["lines"][-1]


# ------------------------------------------------------------------------------------------------- terminal, CLI, tools
@pytest.fixture
def canned(monkeypatch) -> list[tuple[str, bool]]:
    """The reports replaced by canned ones: ``[(topic, live), ...]`` records what was asked."""
    asked: list[tuple[str, bool]] = []

    async def report(topic: str, *, live: bool = True) -> dict[str, Any]:
        asked.append((topic, live))
        return {"ok": True, "topic": topic, "summary": f"{topic} summary", "lines": [f"{topic} summary", "", "  row"]}

    monkeypatch.setattr(diag, "report", report)
    return asked


def run(client: Any, command: str) -> dict[str, Any]:
    r = client.post("/api/terminal/exec", json={"command": command}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize(("command", "topic"), [
    ("system why is it busy?", "busy"), ('system "who is using the gpu?"', "gpu"),
    ('--system "how many devices?"', "devices"), ('elvin --system "are my connections ok?"', "connections"),
])
def test_the_terminal_answers(auth_client, canned, monkeypatch, command, topic):
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the terminal must never start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    result = run(auth_client, command)
    assert result["ok"] and result["lines"][0] == f"{topic} summary" and canned == [(topic, True)]


def test_the_terminal_without_a_question_and_with_other_words(auth_client, canned, fake_llm):
    assert [t for t, _ in canned] == [] and run(auth_client, "system")["ok"]
    assert [t for t, _ in canned] == list(diag.TOPICS)
    canned.clear()
    assert run(auth_client, "system of a down, which album is best?")["ok"] and canned == []  # a chat question
    assert run(auth_client, "elvin what should I cook tonight?")["ok"] and canned == []
    assert run(auth_client, "--system what should I cook tonight?")["lines"][0] == diag.HELP  # --system is explicit
    assert "system [question]" in "\n".join(run(auth_client, "help")["lines"])


def test_system_fix_only_asks_for_approval(auth_client, monkeypatch):
    from app.services import self_heal

    async def never(command: Any) -> int:
        raise AssertionError("nothing may run before the approval")

    monkeypatch.setattr(self_heal, "_run_command", never)
    res = run(auth_client, "system fix clear-dns")
    assert res["ok"] and "Waiting for your approval: Clear the DNS cache" in res["lines"][0]
    items = auth_client.get("/api/approvals?status=pending&limit=50", headers=api_headers(auth_client)).json()["items"]
    assert [a["title"] for a in items if a["kind"] == "system.fix"] == ["Clear the DNS cache of this PC"]
    assert run(auth_client, "system fix format-disk")["ok"] is False


@pytest.fixture
def manage() -> Any:
    spec = importlib.util.spec_from_file_location("elvin_manage_for_system", ROOT / "manage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_command_line_prints_plain_text(manage, canned, capsys):
    manage.main(["system", "who", "is", "using", "the", "gpu?"])
    assert capsys.readouterr().out == "gpu summary\n\n  row\n" and canned == [("gpu", False)]
    canned.clear()
    manage.main(["system"])
    out = capsys.readouterr().out
    assert [t for t, _ in canned] == list(diag.TOPICS) and "Who is using the GPU?" in out


def test_the_launcher_keeps_its_actions_and_knows_system():
    script = (ROOT / "scripts" / "elvin.ps1").read_text(encoding="utf-8")
    for action in ("install", "start", "stop", "status", "restart"):
        assert f'"{action}" {{' in script, action
    assert '"--system"' in script and "[switch]$System" in script and "manage.py system" in script


def test_the_tools_put_the_summary_first_and_only_read(canned):
    from app.skills.tools import FLOWS, TOOLS, ToolContext, call

    for name, topic in (("system.diagnose", "busy"), ("system.gpu", "gpu"), ("system.devices", "devices"),
                        ("system.connections", "connections")):
        result = asyncio.run(call(name, ToolContext(user_id=1), {}))
        assert list(result)[:2] == ["ok", "summary"] and result["summary"] == f"{topic} summary"
        assert result["details"] == ["row"]
        assert FLOWS[name] == ("private", "read") and not TOOLS[name].needs_approval
    assert FLOWS["system.troubleshoot"] == ("private", "write")


def test_the_system_page_api(auth_client, client, canned):
    r = auth_client.post("/api/system/ask", json={"question": "how many devices?"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json() == {
        "ok": True, "known": True, "topics": ["devices"], "summary": "devices summary",
        "lines": ["devices summary", "", "  row"]}
    state = auth_client.get("/api/system/self-heal").json()
    assert {"enabled", "every_s", "watching", "incidents", "history"} <= set(state)
    page = auth_client.get("/system", headers={"accept": "text/html"}).text
    assert 'id="ask-form"' in page and 'data-ask="troubleshoot"' in page


def test_the_system_page_api_needs_a_login(client):
    assert client.get("/api/system/self-heal").status_code == 401
    assert client.post("/api/system/ask", json={"question": "x"}, headers=api_headers(client)).status_code in (401, 403)
