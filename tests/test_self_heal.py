"""Self-healing connections (app/services/self_heal.py): a failure must be confirmed, repairs touch only Elvin's own
parts, attempts are capped and pause longer each time, restarts are capped per hour, and every step outside the app
waits for the user's approval. Services, the model manager, the agent and the clock are faked."""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import self_heal
from app.services import system_diag as diag
from tests.conftest import api_headers

OK = (True, "answers", "")
REFUSED = (False, "nothing is running at its address", "refused")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class World:
    """Fake services: ``world.links["redis"] = REFUSED``; records repairs, terminal lines, notifications, audit rows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        self.links: dict[str, tuple[bool | None, str, str]] = dict.fromkeys(self_heal.WATCHED, OK)
        self.devices: list[diag.Check] = []
        self.repairs: list[tuple[str, float]] = []
        self.on_repair: Any = None
        self.notes: list[tuple[str, str, str]] = []
        self.audit: list[tuple[str, str, dict[str, Any]]] = []
        self.said: list[tuple[str, str, bool]] = []
        self.healer = self_heal.SelfHealer(self.clock)

        async def run_checks(live: bool = True, keys: Any = None) -> list[diag.Check]:
            checks = [diag.Check(k, k.title(), v[0], 1, v[1], v[2]) for k, v in self.links.items()
                      if keys is None or k in set(keys)]
            diag.add_hints(checks, True)
            return checks

        async def device_checks() -> list[diag.Check]:
            return list(self.devices)

        async def repair(c: diag.Check) -> str:
            self.repairs.append((c.key, self.clock.now))
            return (self.on_repair(c) if self.on_repair else "") or ""

        async def notify(title: str, body: str = "", **kw: Any) -> int:
            self.notes.append((title, body, kw["level"]))
            return 1

        async def audit(action: str, target: str = "", detail: Any = None, **kw: Any) -> None:
            self.audit.append((action, target, detail))

        async def log_activity(message: str, *, level: str = "info", persist: bool = True, **kw: Any) -> None:
            self.said.append((level, message, persist))

        monkeypatch.setattr(diag, "run_checks", run_checks)
        monkeypatch.setattr(diag, "docker_running", lambda: True)
        monkeypatch.setattr(self.healer, "_device_checks", device_checks)
        monkeypatch.setattr(self.healer, "_gpu_is_lent", lambda: False)
        self.real_repair = self.healer.repair
        monkeypatch.setattr(self.healer, "repair", repair)
        monkeypatch.setattr("app.services.notifications.notify", notify)
        monkeypatch.setattr("app.services.notifications.audit", audit)
        monkeypatch.setattr("app.services.activity.log_activity", log_activity)

    def run(self, seconds: float, step: float = 5.0) -> None:
        """Let ``seconds`` pass, looking every ``step`` seconds (far more often than the real watcher)."""
        async def go() -> None:
            end = self.clock.now + seconds
            while self.clock.now < end:
                await self.healer.tick()
                self.clock.now += step

        asyncio.run(go())


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


# ------------------------------------------------------------------------------------------------- the watcher
def test_a_blip_is_no_failure(world):
    world.links["redis"] = REFUSED
    asyncio.run(world.healer.tick())
    assert world.healer.state()["incidents"] == []  # seen once: only looked at again
    world.links["redis"] = OK
    world.run(30)
    assert world.repairs == [] and world.notes == [] and world.said == []


def test_attempts_pause_longer_each_time_and_stop_at_the_cap(world):
    world.links["redis"] = REFUSED
    start = world.clock.now
    world.run(3600)
    times = [t - start for key, t in world.repairs]
    assert len(times) == self_heal.MAX_ATTEMPTS == 5
    pauses = [b - a for a, b in itertools.pairwise(times)]
    assert pauses == [5, 15, 45, 120] and pauses == sorted(pauses)
    assert world.healer.incidents["redis"].state == "gave_up"
    assert [n[0] for n in world.notes] == ["Redis needs you"] and "docker compose start redis" in world.notes[0][1]
    world.run(6 * 3600, step=60)  # hours later: it only looks, nothing is repaired or reported again
    assert len(world.repairs) == 5 and len(world.notes) == 1
    assert sum(1 for level, _m, _p in world.said if level == "error") == 1


def test_a_repair_that_helps_is_reported_everywhere(world):
    def fix(c: diag.Check) -> str:
        if len(world.repairs) == 2:
            world.links["postgres"] = OK
        return "opened fresh connections"

    world.links["postgres"], world.on_repair = REFUSED, fix
    world.run(60)
    assert [k for k, _ in world.repairs] == ["postgres", "postgres"] and world.healer.incidents == {}
    title, body, level = world.notes[0]
    assert (title, level) == ("Postgres works again", "success") and "Elvin opened fresh connections." in body
    messages = [m for _l, m, _p in world.said]
    assert messages[0].startswith("Postgres does not work: nothing is running at its address.")
    assert messages[-1].startswith("Postgres works again after")
    # the database was down: nothing is written to it meanwhile, and every action reaches the audit log afterwards
    assert [p for _l, _m, p in world.said] == [False] * (len(messages) - 1) + [True]
    assert [a for a, _t, _d in world.audit] == ["self_heal.repair", "self_heal.repair", "self_heal.recovered"]
    assert world.healer.state()["history"][0]["message"] == messages[-1]


def test_after_giving_up_a_recovery_is_noticed_at_the_next_look(world):
    world.links["redis"] = REFUSED
    world.run(400)
    assert world.healer.incidents["redis"].state == "gave_up"
    world.links["redis"] = OK
    world.run(5)  # not only at the next slow look, minutes later
    assert world.healer.incidents == {} and [n[2] for n in world.notes] == ["warn", "success"]


def test_it_fails_again_right_after_a_recovery_and_still_tells_the_user(world):
    def fix(c: diag.Check) -> str:
        if len(world.repairs) == 1:
            world.links["redis"] = OK
        return "opened fresh connections"

    world.links["redis"], world.on_repair = REFUSED, fix
    world.run(20)
    world.links["redis"] = REFUSED
    world.run(600)
    assert [n[0] for n in world.notes] == ["Redis works again", "Redis needs you"]


def test_a_helper_that_is_loading_is_given_time(world):
    def fix(c: diag.Check) -> str:
        world.links["embeddings"] = (None, "is loading its model", "")
        return "started it again, it is still loading"

    world.links["embeddings"], world.on_repair = REFUSED, fix
    world.run(120)
    assert len(world.repairs) == 1 and world.notes == []
    assert world.said[-1][1] == "Embeddings: started it again, it is still loading; it is loading its model"
    world.links["embeddings"] = OK
    world.run(10)
    assert [n[0] for n in world.notes] == ["Embeddings works again"]


def test_a_rejected_password_is_never_retried(world):
    world.links["gateway"] = (False, "it refused Elvin's key", "auth")
    world.run(3600)
    assert world.repairs == [] and [n[0] for n in world.notes] == ["Gateway needs you"]
    assert "GATEWAY_API_KEY" in world.notes[0][1]


def test_a_lent_gpu_is_not_a_broken_gateway(world, monkeypatch):
    monkeypatch.setattr(world.healer, "_gpu_is_lent", lambda: True)
    world.links["gateway"] = (False, "it answers, but is not ready (HTTP 503)", "not_ready")
    world.run(600)
    assert world.healer.incidents == {} and world.notes == []


def test_the_gateway_is_only_asked_again(world):
    assert asyncio.run(world.real_repair(diag.Check("gateway", "AI gateway", False, cause="refused"))) == ""


def test_a_device_that_went_to_sleep_is_no_alarm(world):
    world.devices = [diag.Check("device:7", "Old laptop", False, None, "it is switched off, asleep or not on the "
                                "network", "unreachable", "it connects again by itself when it is awake")]
    world.run(3600)
    assert [m for _l, m, _p in world.said] == ["Old laptop is offline: it is switched off, asleep or not on the "
                                               "network; it connects again by itself when it is awake."]
    assert world.notes == [] and not [a for a, _t, _d in world.audit if a == "self_heal.retry"]
    assert [i["state"] for i in world.healer.state()["incidents"]] == ["offline"]
    world.devices = [diag.Check("device:7", "Old laptop", True, None, "connected")]
    world.run(400)
    assert world.said[-1][1].startswith("Old laptop works again") and world.notes == []


def test_the_watcher_survives_a_failing_round(world, monkeypatch):
    rounds = []

    async def broken() -> None:
        rounds.append(1)
        raise RuntimeError("boom")

    async def sleep(_s: float) -> None:
        if len(rounds) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(world.healer, "tick", broken)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(world.healer.run(sleep))
    assert len(rounds) == 3


def test_nothing_is_restarted_while_the_app_closes(world):
    world.links["embeddings"] = REFUSED
    asyncio.run(world.healer.tick())
    world.healer.closing = True
    world.run(300)
    assert world.repairs == [] and asyncio.run(world.real_repair(diag.Check("this_pc", "Agent", False))) == ""


def test_the_watcher_is_registered_when_the_app_starts():
    import app.main  # noqa: F401 - loads every service module
    from app.services.startup import _SHUTDOWN, _STARTUP

    assert self_heal._start_healer in _STARTUP and self_heal._stop_healer in _SHUTDOWN


def test_it_looks_again_when_the_next_attempt_is_due(world):
    assert world.healer.next_wait() == self_heal.WATCH_S
    world.links["redis"] = REFUSED
    asyncio.run(world.healer.tick())
    assert world.healer.next_wait() == self_heal.CONFIRM_S


# ------------------------------------------------------------------------------------------------- safe repairs
class Manager:
    """The model manager's public side: ``ensure`` starts a helper."""

    def __init__(self, state: str = "error", alive: bool = False, follower: bool = False) -> None:
        self.follower, self.calls = follower, 0
        proc = SimpleNamespace(poll=lambda: None) if alive else None
        self.runtimes = {"embed": SimpleNamespace(state=state, proc=proc, external=False, last_error="")}

    async def ensure(self, name: str) -> None:
        self.calls += 1


@pytest.fixture
def helper(monkeypatch):
    def use(**kw: Any) -> Manager:
        mgr = Manager(**kw)
        monkeypatch.setattr("app.services.model_manager.get_manager", lambda: mgr)
        return mgr
    return use


EMBED = diag.Check("embeddings", "Embeddings helper", False, cause="refused")


def test_a_stopped_helper_is_started_again(world, helper):
    mgr = helper()
    assert asyncio.run(world.real_repair(EMBED)) == "started it again" and mgr.calls == 1


@pytest.mark.parametrize("kw", [{"state": "starting"}, {"state": "stopping"}, {"state": "running", "alive": True},
                                {"follower": True}])
def test_a_second_copy_of_a_helper_is_never_started(world, helper, kw):
    mgr = helper(**kw)
    assert asyncio.run(world.real_repair(EMBED)) == "" and mgr.calls == 0


def test_a_helper_that_keeps_crashing_is_left_alone_for_an_hour(world, helper):
    mgr = helper()

    async def flapping() -> None:
        for _ in range(20):  # it comes back for a moment each time
            await world.real_repair(EMBED)
            world.clock.now += 60

    asyncio.run(flapping())
    assert mgr.calls == self_heal.RESTARTS_PER_HOUR == 3
    assert any("leaves it alone" in m for _l, m, _p in world.said)
    world.clock.now += 3600
    asyncio.run(world.real_repair(EMBED))
    assert mgr.calls == 4


def test_a_helper_that_runs_but_hangs_is_explained(world, helper):
    helper(state="running", alive=True)
    c = diag.Check("embeddings", "Embeddings helper", False, None, "it did not answer in time", "timeout")
    assert world.healer._adjust([c])[0].detail == "it runs but does not answer"
    assert "restarts it after a few failed looks" in c.hint


@pytest.mark.parametrize(("status", "calls"), [
    ({"enabled": True, "online": False, "state": "stopped", "running": False}, ["start"]),
    ({"enabled": True, "online": False, "state": "connecting", "running": True}, ["stop", "start"]),
    ({"enabled": False, "online": False, "state": "stopped", "running": False}, []),  # the user switched it off
    ({"enabled": True, "online": False, "state": "blocked", "running": False}, []),
    ({"enabled": True, "online": True, "state": "online", "running": True}, []),
])
def test_this_pcs_agent_is_restarted_only_while_the_user_wants_it(world, monkeypatch, status, calls):
    from app.services import local_agent

    seen: list[str] = []

    async def state() -> dict[str, Any]:
        return status

    async def stop(*, disable: bool = True) -> dict[str, Any]:
        assert disable is False  # it stays switched on
        seen.append("stop")
        return {"ok": True}

    async def start(**kw: Any) -> dict[str, Any]:
        seen.append("start")
        return {"ok": True}

    monkeypatch.setattr(local_agent, "local_agent_status", state)
    monkeypatch.setattr(local_agent, "stop_this_pc", stop)
    monkeypatch.setattr(local_agent, "start_this_pc", start)
    asyncio.run(world.real_repair(diag.Check("this_pc", "This PC's agent", False)))
    assert seen == calls


def test_redis_only_drops_idle_connections(world, monkeypatch):
    seen: list[dict[str, Any]] = []

    async def disconnect(**kw: Any) -> None:
        seen.append(kw)

    client = SimpleNamespace(connection_pool=SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr("app.services.redis_client.get_redis", lambda: client)
    assert asyncio.run(world.real_repair(diag.Check("redis", "Redis", False))) == "opened fresh connections"
    assert seen == [{"inuse_connections": False}]


# ------------------------------------------------------------------------------------------------- troubleshoot
async def no_sleep(_s: float) -> None:
    return None


def test_troubleshoot_repairs_lists_approvals_and_runs_none_of_them(world, monkeypatch):
    def fix(c: diag.Check) -> str:
        if c.key == "redis":
            world.links["redis"] = OK
            return "opened fresh connections"
        return ""

    async def never(command: Any) -> int:
        raise AssertionError("nothing outside the app may run without approval")

    monkeypatch.setattr(self_heal, "_run_command", never)
    world.links.update({"redis": REFUSED, "clamav": REFUSED, "internet": OK})
    world.on_repair = fix
    report = asyncio.run(world.healer.troubleshoot(sleep=no_sleep))
    assert report["repaired"] == ["Redis"] and report["still_down"] == ["Clamav"]
    assert report["needs_approval"] == [{"id": "start-clamav", "title": "Start the ClamAV container",
                                         "command": "docker compose start clamav"}]
    assert report["approval_requests"] == []
    text = "\n".join(report["lines"])
    assert "FIXED  Redis" in text and "(opened fresh connections)" in text and "system fix start-clamav" in text


def test_troubleshoot_tells_when_a_helper_is_still_loading(world):
    def fix(c: diag.Check) -> str:
        world.links["embeddings"] = (None, "is loading its model", "")
        return "started it again, it is still loading"

    world.links["embeddings"], world.on_repair = REFUSED, fix
    report = asyncio.run(world.healer.troubleshoot(sleep=no_sleep))
    assert report["summary"] == "Embeddings: started it again, it is still loading."


def test_the_watcher_leaves_what_a_manual_run_just_repaired(world):
    def fix(c: diag.Check) -> str:
        world.links["redis"] = OK
        return "opened fresh connections"

    async def both() -> None:
        world.links["redis"] = REFUSED
        await world.healer.tick()
        world.clock.now += self_heal.CONFIRM_S
        world.on_repair = fix
        await asyncio.gather(world.healer.troubleshoot(sleep=no_sleep), world.healer.tick())

    asyncio.run(both())
    assert [k for k, _ in world.repairs] == ["redis"] and world.healer.incidents == {}


def test_troubleshoot_with_nothing_wrong(world):
    report = asyncio.run(world.healer.troubleshoot(sleep=no_sleep))
    assert report["summary"] == "All 5 connections work, so there is nothing to repair." and world.repairs == []


def test_needed_fixes_stay_small_and_fit_the_failure(monkeypatch):
    def down(key: str, cause: str = "refused") -> diag.Check:
        return diag.Check(key, key, False, cause=cause)

    def ids(*checks: diag.Check, docker: bool | None = True) -> list[str]:
        return [f.id for f in self_heal.needed_fixes(list(checks), docker)]

    monkeypatch.setattr(self_heal.os, "name", "nt")
    assert ids(down("dns", "dns")) == ["clear-dns"]
    assert ids(down("dns", "dns"), down("internet")) == []  # no internet: the DNS cache is not the problem
    assert ids(down("redis"), down("clamav")) == ["start-redis", "start-clamav"]
    assert ids(down("redis"), docker=False) == []  # Docker is off: the user starts Docker Desktop
    assert ids(down("redis", "auth")) == []
    for fix in self_heal.FIXES.values():  # never Docker itself, never the gateway, never ends anything
        assert not {"restart", "stop", "kill", "down", "rm", "taskkill", "netsh"} & set(fix.command)


@pytest.fixture
def commands(monkeypatch) -> list[tuple[str, ...]]:
    ran: list[tuple[str, ...]] = []

    async def run(command: tuple[str, ...]) -> int:
        ran.append(command)
        return 0

    async def checks(live: bool = True, keys: Any = None) -> list[diag.Check]:
        return [diag.Check(k, k, True) for k in keys or []]

    monkeypatch.setattr(self_heal, "_run_command", run)
    monkeypatch.setattr(diag, "run_checks", checks)
    return ran


def _ask(client: Any, fix_id: str) -> int:
    async def run() -> int:
        first = await self_heal.request_fix(fix_id)
        again = await self_heal.request_fix(fix_id)
        assert first["approval_id"] == again["approval_id"]  # the same question is asked once
        return int(first["approval_id"])

    return asyncio.run(run())


def _decide(client: Any, approval_id: int, approve: bool) -> dict[str, Any]:
    r = client.post(f"/api/approvals/{approval_id}", json={"approve": approve}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_step_outside_the_app_runs_only_after_the_approval(auth_client, commands):
    declined = _ask(auth_client, "start-redis")
    assert commands == []
    _decide(auth_client, declined, False)
    assert commands == []
    _decide(auth_client, _ask(auth_client, "clear-dns"), True)
    assert commands == [("ipconfig", "/flushdns")]


def test_an_approval_cannot_carry_another_command(auth_client, commands):
    approval = SimpleNamespace(payload={"fix": "start-redis", "command": ["format", "c:"]})
    assert asyncio.run(self_heal._run_fix(None, approval))["ok"] is True
    assert commands == [("docker", "compose", "start", "redis")]
    unknown = SimpleNamespace(payload={"fix": "format c:"})
    assert asyncio.run(self_heal._run_fix(None, unknown)) == {"ok": False, "error": "This step is not known."}
    assert len(commands) == 1


def test_the_chat_tool_asks_for_the_approval_itself(auth_client, world, monkeypatch):
    from app.skills.tools import ToolContext, call

    async def never(command: Any) -> int:
        raise AssertionError("nothing may run before the approval")

    monkeypatch.setattr(self_heal, "_run_command", never)
    monkeypatch.setattr(self_heal, "get_healer", lambda: world.healer)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    world.links["clamav"] = REFUSED
    result = asyncio.run(call("system.troubleshoot", ToolContext(user_id=1), {}))
    assert result["ok"] and result["approval_requests"] == ["Start the ClamAV container"]
    assert "Waiting for your approval in the dialog: Start the ClamAV container." in result["summary"]
    items = auth_client.get("/api/approvals?status=pending&limit=50", headers=api_headers(auth_client)).json()["items"]
    assert "Start the ClamAV container" in [a["title"] for a in items]


def test_a_helper_that_runs_but_never_answers_is_restarted_after_gentle_tries(monkeypatch):
    """It could only be restarted by restarting Elvin before: model_manager had no public way."""
    from types import SimpleNamespace

    from app.services import model_manager, self_heal

    restarted: list[str] = []

    async def restart_aux(name):
        restarted.append(name)

    proc = SimpleNamespace(poll=lambda: None)
    rt = SimpleNamespace(state="running", proc=proc, external=False, label="Embeddings")
    mgr = SimpleNamespace(follower=False, runtimes={"embed": rt}, restart_aux=restart_aux)
    monkeypatch.setattr(model_manager, "get_manager", lambda: mgr)
    healer = self_heal.SelfHealer.__new__(self_heal.SelfHealer)
    healer._restarts = {}
    healer.incidents = {}

    async def allowed(key, name):
        return True

    monkeypatch.setattr(healer, "_may_restart", allowed)
    check = SimpleNamespace(key="embeddings", name="Embeddings helper")
    for attempts, expected in ((1, []), (2, ["embed"])):
        healer.incidents["embeddings"] = SimpleNamespace(attempts=attempts)
        asyncio.run(healer._start_helper(check, "embed"))
        assert restarted == expected
