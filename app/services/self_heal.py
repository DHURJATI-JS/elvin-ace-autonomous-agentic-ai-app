"""Self-healing connections: when a connection of Elvin Ace fails, find out why, try again with growing pauses, and
repair Elvin's own parts. Everything it does is told in the terminal, on the System page and in the audit log.

Watched every ``SELF_HEAL_S`` seconds (30): the AI gateway, Postgres, Redis, the embeddings and reranker helpers, this
PC's agent and the other device agents. A failure must show twice, a few seconds apart, before anything happens.

**What it may do alone** - only safe, reversible steps on the app's own parts:
    Redis, Postgres          drop idle connections, so the next use opens fresh ones
    embeddings, reranker     start a helper that stopped (``model_manager.ensure``), never a second copy
    this PC's agent          restart it (``local_agent.stop_this_pc`` / ``start_this_pc``) while the user has it on
    gateway, other devices   nothing but asking again: the gateway is another program, the devices reconnect themselves

**What needs the user's approval first** (:data:`FIXES`, approval kind ``system.fix``): clearing the DNS cache, starting
a stopped container. It never ends or re-prioritises a program, never changes network settings, never restarts Docker
or the gateway.

**No loops**: at most :data:`MAX_ATTEMPTS` repairs per failure with growing pauses (:data:`BACKOFF_S`), and at most
:data:`RESTARTS_PER_HOUR` restarts per part and hour, even when it keeps coming back for a moment. After that it only
looks every few minutes and tells the user once. A wrong password or key is never retried.

``SELF_HEAL_ENABLED=false`` turns the watcher off; "troubleshoot" (terminal, chat, System page) always works.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.config import BASE_DIR, env
from app.services import system_diag as diag
from app.services.approvals import approval_executor, create_approval
from app.services.startup import on_shutdown, on_startup, spawn

logger = logging.getLogger(__name__)

ENABLED: bool = env("SELF_HEAL_ENABLED", True, bool)
WATCH_S: int = max(10, env("SELF_HEAL_S", 30, int))
START_DELAY_S = 60  # the app's own services are still starting
CONFIRM_S = 5  # a first failure is looked at again before it counts (a blip is no failure)
#: failed repair attempts before a helper that runs but does not answer is restarted
HUNG_AFTER = 2
BACKOFF_S = (5, 15, 45, 120, 300)  # the pause after the 1st, 2nd ... attempt
MAX_ATTEMPTS = len(BACKOFF_S)
GAVE_UP_RECHECK_S = 300  # then it only looks, every few minutes
RESTARTS_PER_HOUR = 3
NOTIFY_EVERY_S = 900  # at most one notification per part in this time (a connection that comes and goes)
RESTART_WAIT_S = 90
#: The connections of :func:`system_diag.run_checks` the watcher looks at (this PC's agent and devices have their own).
WATCHED = ("gateway", "postgres", "redis", "embeddings", "reranker")
HELPERS = {"embeddings": "embed", "reranker": "rerank"}
FIX_KIND = "system.fix"


@dataclass(frozen=True)
class Fix:
    """A step outside the app: runs only after the user's approval, with exactly this command."""

    id: str
    title: str
    why: str
    command: tuple[str, ...]
    check: str  # the connection to look at afterwards


FIXES: dict[str, Fix] = {f.id: f for f in (
    Fix("clear-dns", "Clear the DNS cache of this PC", "The internet works, but names like example.com are not found. "
        "Windows may remember an old address.", ("ipconfig", "/flushdns"), "dns"),
    Fix("start-redis", "Start the Redis container", "Redis is not running, so jobs are not shared or saved.",
        ("docker", "compose", "start", "redis"), "redis"),
    Fix("start-clamav", "Start the ClamAV container", "The virus scanner is not running, so uploads are refused.",
        ("docker", "compose", "start", "clamav"), "clamav"),
)}


def needed_fixes(checks: list[diag.Check], docker: bool | None) -> list[Fix]:
    """The steps that could help but need the user's approval."""
    by = {c.key: c for c in checks}

    def down(key: str, *causes: str) -> bool:
        return key in by and by[key].ok is False and (not causes or by[key].cause in causes)

    out = []
    if down("dns") and not down("internet") and os.name == "nt":
        out.append(FIXES["clear-dns"])
    if docker is not False:  # Docker itself is off: the user starts Docker Desktop, its containers start with it
        out += [FIXES[f"start-{key}"] for key in ("redis", "clamav") if down(key, "refused", "unreachable")]
    return out


@dataclass
class Incident:
    """One failing connection, from the first failed look until it works again."""

    key: str
    name: str
    reason: str
    cause: str
    hint: str = ""
    since: float = field(default_factory=time.time)
    attempts: int = 0
    next_at: float = 0.0  # when to look again (monotonic clock)
    state: str = "noticed"  # noticed | retrying | gave_up
    done: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        state = "offline" if self.key.startswith("device:") else self.state  # a sleeping laptop needs nobody
        return {"key": self.key, "name": self.name, "state": state, "reason": self.reason, "hint": self.hint,
                "since": self.since, "attempts": self.attempts, "max_attempts": MAX_ATTEMPTS, "done": self.done}


def _seconds(s: float) -> str:
    return f"{s:.0f} seconds" if s < 100 else f"{s / 60:.0f} minutes"


class SelfHealer:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.incidents: dict[str, Incident] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=60)
        self.last_look: float | None = None
        self._restarts: dict[str, deque[float]] = {}
        self._notified: dict[str, float] = {}
        self._unsaved: deque[tuple[str, str, dict[str, Any]]] = deque(maxlen=100)  # audit rows while Postgres is down
        self._lock = asyncio.Lock()  # one repair at a time (the watcher and a manual "troubleshoot")
        self._starting: set[asyncio.Task] = set()
        self._seen_online: set[str] = set()  # device agents that were connected since the app started
        self.closing = False  # the app shuts down: what stops now stops on purpose

    # ------------------------------------------------------------------ telling the user
    def _db_down(self) -> bool:
        return "postgres" in self.incidents

    async def say(self, message: str, level: str = "info", key: str = "") -> None:
        """A terminal line, kept in the history of the System page and in the server log."""
        from app.services.activity import log_activity

        self.history.append({"t": time.time(), "key": key, "level": level, "message": message})
        logger.info("self-heal: %s", message)
        with contextlib.suppress(Exception):
            await log_activity(message, level=level, source="self-heal", persist=not self._db_down())

    async def record(self, action: str, name: str, detail: dict[str, Any]) -> None:
        """Every repair goes to the audit log; while the database is down the rows wait in memory."""
        self._unsaved.append((action, name, detail))
        if self._db_down():
            return
        from app.services.notifications import audit

        while self._unsaved:
            act, target, info = self._unsaved.popleft()
            await audit(f"self_heal.{act}", target, info, actor="elvin")

    async def _notify(self, key: str, title: str, body: str, level: str) -> None:
        now, kind = self.clock(), f"{key}:{level}"  # "needs you" is told even right after a "works again"
        if now - self._notified.get(kind, -1e9) < NOTIFY_EVERY_S:
            return
        self._notified[kind] = now
        from app.services.notifications import notify

        with contextlib.suppress(Exception):
            await asyncio.wait_for(notify(title, body, level=level, kind="system", link="/system"), timeout=10)

    async def publish(self) -> None:
        from app.services.realtime import sync

        await sync(None, "self_heal", "update", None, self.state())

    def state(self) -> dict[str, Any]:
        return {"enabled": ENABLED, "every_s": WATCH_S, "last_look": self.last_look,
                "watching": ["AI gateway", "Postgres", "Redis", "embeddings helper", "reranker helper",
                             "this PC's agent", "device agents"],
                "incidents": [i.public() for i in self.incidents.values() if i.state != "noticed"],
                "history": list(self.history)[-30:][::-1]}

    # ------------------------------------------------------------------ looking
    async def check(self, keys: list[str] | None = None) -> list[diag.Check]:
        wanted = [k for k in WATCHED if keys is None or k in keys]
        checks = self._adjust(await diag.run_checks(True, wanted) if wanted else [])
        if "postgres" not in {c.key for c in checks if c.ok is False} and (keys is None or any(
                k == "this_pc" or k.startswith("device:") for k in keys)):
            checks += [c for c in await self._device_checks() if keys is None or c.key in keys]
        return checks

    def _adjust(self, checks: list[diag.Check]) -> list[diag.Check]:
        """What only the running app knows: a lent GPU is no failure, and why a model helper stopped."""
        for c in checks:
            if c.key == "gateway" and c.ok is False and self._gpu_is_lent():
                c.ok, c.detail, c.hint = None, "its GPU is lent to another model right now", ""
            elif c.key in HELPERS and c.ok is False:
                self._explain_helper(c)
        return checks

    @staticmethod
    def _gpu_is_lent() -> bool:
        with contextlib.suppress(Exception):
            from app.services.model_manager import get_manager

            mgr = get_manager()
            return bool(mgr.gpu_released or mgr.external_handover or mgr.gateway_warming())
        return False

    @staticmethod
    def _explain_helper(c: diag.Check) -> None:
        with contextlib.suppress(Exception):
            from app.services.model_manager import get_manager

            rt = get_manager().runtimes[HELPERS[c.key]]
            if rt.state == "error" and rt.last_error:
                c.detail = f"it stopped: {rt.last_error}"
            elif rt.state == "running" and rt.proc is not None and rt.proc.poll() is None:
                c.detail = "it runs but does not answer"
                c.hint = "Elvin restarts it after a few failed looks; search works by keywords meanwhile"

    async def _device_checks(self) -> list[diag.Check]:
        """This PC's agent (while it is switched on), and other agents that were connected before."""
        from sqlalchemy import select

        from app.db.session import get_sessionmaker
        from app.models.devices import Device
        from app.services import devices as svc
        from app.services.local_agent import local_agent_status

        out: list[diag.Check] = []
        with contextlib.suppress(Exception):
            st = await local_agent_status()
            if st["enabled"] and st["paired"] and st["supported"] and st["state"] not in ("starting", "blocked"):
                reason = "it runs but is not connected" if st["running"] else "it is not running"
                out.append(diag.Check("this_pc", "This PC's agent", bool(st["online"]), None,
                                      "connected" if st["online"] else reason,
                                      "" if st["online"] else "timeout" if st["running"] else "refused"))
        with contextlib.suppress(Exception):
            async with get_sessionmaker()() as db:
                rows = (await db.execute(select(Device).where(Device.kind == "agent",
                                                              Device.blocked.is_(False)))).scalars().all()
            others = [d for d in rows if not svc.is_this_pc(d)]
            away = [d for d in others if not d.online]
            for d in others:
                key = f"device:{d.id}"
                if d.online:
                    self._seen_online.add(key)
                elif key not in self._seen_online:
                    continue  # it was not connected since the app started: switched off, nothing to repair
                if d.online:
                    out.append(diag.Check(key, d.name, True, None, "connected"))
                    continue
                why = ("every device is offline at once, so the network of this PC is the likely cause"
                       if len(away) == len(others) > 1 else "it is switched off, asleep or not on the network")
                out.append(diag.Check(key, d.name, False, None, why, "unreachable",
                                      "it connects again by itself when it is awake"))
        return out

    # ------------------------------------------------------------------ repairing (Elvin's own parts only)
    async def _may_restart(self, key: str, name: str) -> bool:
        """Counts a restart; False when this part was restarted too often in the last hour."""
        times = self._restarts.setdefault(key, deque())
        now = self.clock()
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= RESTARTS_PER_HOUR:
            await self.say(f"{name} was restarted {RESTARTS_PER_HOUR} times in the last hour, so Elvin leaves it alone "
                           "for now", "warn", key)
            return False
        times.append(now)
        return True

    async def repair(self, c: diag.Check) -> str:
        """One safe step for a failing connection; returns what was done ("" = only asked again)."""
        if self.closing:
            return ""
        if c.key == "redis":
            from app.services.redis_client import get_redis

            client = get_redis()
            if client is None:
                return ""
            await client.connection_pool.disconnect(inuse_connections=False)
            return "opened fresh connections"
        if c.key == "postgres":
            from app.db.session import get_engine

            await get_engine().dispose()  # idle connections only: work in progress keeps its own
            return "opened fresh connections"
        if c.key in HELPERS:
            return await self._start_helper(c, HELPERS[c.key])
        if c.key == "this_pc":
            return await self._restart_agent()
        return ""

    async def _start_helper(self, c: diag.Check, name: str) -> str:
        from app.services.model_manager import get_manager

        mgr = get_manager()
        rt = mgr.runtimes[name]
        if mgr.follower or rt.external:
            return ""  # another program runs it
        alive = rt.proc is not None and rt.proc.poll() is None
        if rt.state in ("starting", "stopping"):
            return ""  # it is loading
        if rt.state == "running" and alive:
            inc = self.incidents.get(c.key)
            if inc is None or inc.attempts < HUNG_AFTER:
                return ""  # it may only be slow: never start a second copy
            if not await self._may_restart(c.key, c.name):
                return ""
            await asyncio.wait_for(mgr.restart_aux(name), timeout=RESTART_WAIT_S + 60)
            return "restarted it (it ran but did not answer)"
        if not await self._may_restart(c.key, c.name):
            return ""
        task = asyncio.ensure_future(mgr.ensure(name))  # never cancelled half-way: the model manager owns the process
        self._starting.add(task)
        task.add_done_callback(lambda t: (self._starting.discard(t), t.cancelled() or t.exception()))
        await asyncio.wait({task}, timeout=RESTART_WAIT_S)
        return "started it again" if task.done() and not task.cancelled() and task.exception() is None else (
            "started it again, it is still loading" if not task.done() else "tried to start it again")

    async def _restart_agent(self) -> str:
        from app.services import local_agent

        st = await local_agent.local_agent_status()
        if not st["enabled"] or st["online"] or st["state"] in ("starting", "blocked", "not_paired"):
            return ""
        if not await self._may_restart("this_pc", "This PC's agent"):
            return ""
        if st["running"]:  # it runs but lost its connection: a fresh start (it stays switched on)
            await local_agent.stop_this_pc(disable=False)
        result = await local_agent.start_this_pc()
        return "restarted it" if result.get("ok") else "tried to restart it"

    # ------------------------------------------------------------------ the watcher
    async def tick(self) -> None:
        """One look at everything that is due; repairs what is confirmed to be down."""
        now = self.clock()
        waiting = {k for k, i in self.incidents.items() if i.next_at > now}
        self.last_look = time.time()
        for c in await self.check():
            if self.closing:
                return
            if c.ok or c.key not in waiting:  # a recovery is told at once, the next repair waits for its time
                await self._handle(c)

    async def _handle(self, c: diag.Check) -> None:
        inc, now = self.incidents.get(c.key), self.clock()
        if c.ok is None:
            return  # loading, lent out or switched off: neither a failure nor a recovery
        if c.ok:
            if inc is not None:
                await self._recovered(inc)
            return
        if inc is None:
            self.incidents[c.key] = Incident(c.key, c.name, c.detail, c.cause, c.hint, next_at=now + CONFIRM_S)
            return
        inc.reason, inc.cause, inc.hint = c.detail, c.cause, c.hint
        if inc.state == "gave_up":
            inc.next_at = now + GAVE_UP_RECHECK_S
            return
        if inc.state == "noticed":
            inc.state = "retrying"
            device = c.key.startswith("device:")
            await self.say(f"{inc.name} is offline: {inc.reason}; {inc.hint}." if device else
                           f"{inc.name} does not work: {inc.reason}. Trying to get it back…",
                           "info" if device else "warn", c.key)
            if inc.cause == "auth":
                await self._give_up(inc, "Trying again cannot help")
                return
        async with self._lock:
            if self.incidents.get(c.key) is not inc:
                return  # a manual "troubleshoot" repaired it while this round waited
            inc.attempts += 1
            done = await self._try(c)
            if done:
                inc.done.append(done)
            quiet = c.key.startswith("device:")  # a sleeping laptop is no news every few seconds
            if not quiet:
                await self.record("repair" if done else "retry", inc.name, {
                    "attempt": inc.attempts, "of": MAX_ATTEMPTS, "cause": inc.cause, "done": done or "asked again"})
            again = next(iter(await self.check([c.key])), c)
        if again.ok:
            await self._recovered(inc)
            return
        if again.ok is None:  # a helper that loads its model: the next looks tell whether it worked
            inc.next_at = self.clock() + BACKOFF_S[inc.attempts - 1]
            await self.say(f"{inc.name}: {done or 'asked again'}; it {again.detail.removeprefix('it ')}", "info", c.key)
            await self.publish()
            return
        if not quiet:
            await self.say(f"{inc.name}: attempt {inc.attempts} of {MAX_ATTEMPTS} did not help"
                           + (f" ({done})" if done else "") + f": {again.detail or inc.reason}", "info", c.key)
        if inc.attempts >= MAX_ATTEMPTS:
            await self._give_up(inc, f"It did not come back after {MAX_ATTEMPTS} attempts")
        else:
            inc.next_at = self.clock() + BACKOFF_S[inc.attempts - 1]
            await self.publish()

    async def _try(self, c: diag.Check) -> str:
        try:
            return await self.repair(c)
        except Exception as exc:
            logger.warning("self-heal: repairing %s failed", c.key, exc_info=True)
            return f"the repair failed: {diag.explain(exc)[1]}"

    async def _give_up(self, inc: Incident, why: str) -> None:
        inc.state, inc.next_at = "gave_up", self.clock() + GAVE_UP_RECHECK_S
        advice = f" What helps: {inc.hint}." if inc.hint else ""
        await self.record("gave_up", inc.name, {"attempts": inc.attempts, "cause": inc.cause})
        if not inc.key.startswith("device:"):  # a device that is switched off is nothing to worry about
            await self.say(f"{inc.name}: {why[:1].lower()}{why[1:]}, so Elvin now only looks every "
                           f"{GAVE_UP_RECHECK_S // 60} minutes.{advice}", "error", inc.key)
            await self._notify(inc.key, f"{inc.name} needs you", f"{inc.reason[:1].upper()}{inc.reason[1:]}. {why}."
                               f"{advice}", "warn")
        await self.publish()

    async def _recovered(self, inc: Incident) -> None:
        self.incidents.pop(inc.key, None)
        if inc.state == "noticed":
            return  # a blip: it worked again a few seconds later
        took = _seconds(time.time() - inc.since)
        what = f" Elvin {_unique(inc.done)}." if inc.done else ""
        text = f"{inc.name} works again after {took}.{what}"
        await self.say(text, "ok", inc.key)
        await self.record("recovered", inc.name, {"after_s": round(time.time() - inc.since), "done": inc.done})
        if inc.key == "gateway":
            with contextlib.suppress(Exception):
                from app.services.llm_router import get_router

                await get_router().probe("gateway")  # replies go back to it right away
        if inc.key == "redis":
            from app.services.redis_client import mark_redis_success

            mark_redis_success()
        if not inc.key.startswith("device:"):
            await self._notify(inc.key, f"{inc.name} works again", f"It was down for {took}: {inc.reason}.{what}",
                               "success")
        await self.publish()

    def next_wait(self) -> float:
        due = [i.next_at - self.clock() for i in self.incidents.values()]
        return max(1.0, min([WATCH_S, *due]))

    async def run(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        await sleep(START_DELAY_S)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("self-heal round failed", exc_info=True)
            await sleep(self.next_wait())

    # ------------------------------------------------------------------ "troubleshoot" (terminal, chat, System page)
    async def troubleshoot(self, *, ask: bool = False, chat_id: int | None = None, user_id: int | None = None,
                           sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
        """Check everything, repair Elvin's own parts now, and list what needs the user's approval. ``ask``: also put
        that approval in front of the user (the chat)."""
        async with self._lock:
            checks = self._adjust(await diag.run_checks(True))
            devices = await self._device_checks()
            this_pc = next((c for c in devices if c.key == "this_pc"), None)
            checks = [c for c in checks if c.key != "agents" or c.ok is not False] + ([this_pc] if this_pc else [])
            before = {c.key: c for c in checks if c.ok is False}
            done: dict[str, str] = {}
            for c in before.values():
                if c.cause != "auth":
                    done[c.key] = await self._try(c)
                    await self.record("manual_repair", c.name, {"cause": c.cause,
                                                                "done": done[c.key] or "asked again"})
            for wait in (1, 4):
                still = [c.key for c in checks if c.ok is False]
                if not still:
                    break
                await sleep(wait)
                again = self._adjust(await diag.run_checks(True, still))
                fresh = {c.key: c for c in again + (await self._device_checks() if "this_pc" in still else [])}
                checks = [fresh.get(c.key, c) for c in checks]
        fixed = [c for c in checks if c.key in before and c.ok]
        down = [c for c in checks if c.ok is False]
        fixes = needed_fixes(checks, diag.docker_running() if down else None)
        for c in fixed:
            if c.key in self.incidents:
                self.incidents[c.key].done.append(done.get(c.key) or "asked again")
                await self._recovered(self.incidents[c.key])
        ask = ask and "postgres" not in {c.key for c in down}  # approvals are stored in the database
        asked = [await request_fix(f.id, chat_id=chat_id, user_id=user_id) for f in fixes[:2]] if ask else []
        await self.publish()
        return _troubleshoot_result(checks, before, done, fixed, down, fixes, asked)


def _unique(steps: list[str]) -> str:
    return " and ".join(dict.fromkeys(steps))


def _troubleshoot_result(checks: list[diag.Check], before: dict[str, diag.Check], done: dict[str, str],
                         fixed: list[diag.Check], down: list[diag.Check], fixes: list[Fix],
                         asked: list[dict[str, Any]]) -> dict[str, Any]:
    used = sum(1 for c in checks if c.ok is not None)
    if not before:
        summary = f"All {used} connections work, so there is nothing to repair."
    else:
        parts = [f"{c.name} works again" + (f" ({done[c.key]})" if done.get(c.key) else "") for c in fixed]
        parts += [f"{c.name}: {done.get(c.key) or c.detail}" for c in checks if c.key in before and c.ok is None]
        parts += [f"{c.name} still does not work: {c.detail}" + (f"; {c.hint}" if c.hint else "") for c in down]
        summary = ". ".join(parts) + "."
    if asked:
        summary += " Waiting for your approval in the dialog: " + "; ".join(a["title"] for a in asked) + "."
    elif fixes:
        summary += " With your approval Elvin can also: " + "; ".join(f.title for f in fixes) + "."
    lines = [summary, ""]
    for c in checks:
        state = "OK" if c.ok else "--" if c.ok is None else "DOWN"
        lines.append(f"  {'FIXED' if c in fixed else state:<6} {c.name:<21} {c.detail}"
                     + (f" ({done[c.key]})" if done.get(c.key) else ""))
        if c.ok is False and c.hint:
            lines.append(f"  {'':<28} -> {c.hint}")
    if fixes and not asked:
        lines += ["", "These steps need your approval first:"]
        lines += [f"  {f.id:<14} {f.title} ({' '.join(f.command)})" for f in fixes]
        lines.append(f"Type `system fix {fixes[0].id}` and approve it in the dialog.")
    return {"ok": True, "topic": "troubleshoot", "summary": summary, "lines": lines,
            "checks": [c.public() for c in checks], "repaired": [c.name for c in fixed],
            "still_down": [c.name for c in down], "approval_requests": [a["title"] for a in asked],
            "needs_approval": [{"id": f.id, "title": f.title, "command": " ".join(f.command)} for f in fixes]}


# =============================================================================== steps that need the user's approval
async def request_fix(fix_id: str, *, chat_id: int | None = None, user_id: int | None = None) -> dict[str, Any]:
    """Ask the user (a dialog on every device). Nothing runs before they approve; the same question is asked once."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    fix = FIXES[fix_id]
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Approval).where(Approval.kind == FIX_KIND, Approval.status == "pending")
                                 .order_by(Approval.id.desc()).limit(20))).scalars().all()
    for row in rows:
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if (row.payload or {}).get("fix") == fix_id and (expires is None or expires > datetime.now(UTC)):
            return {"approval_id": row.id, "title": fix.title}
    appr = await create_approval(FIX_KIND, fix.title, fix.why, payload={"fix": fix.id}, risk="medium", chat_id=chat_id,
                                 user_id=user_id, preview={"items": [f"Runs: {' '.join(fix.command)}",
                                                                     "Nothing else is changed."]})
    return {"approval_id": appr.id, "title": fix.title}


async def _run_command(command: tuple[str, ...]) -> int:
    """One of the fixed commands above (never user input, never a shell)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = await asyncio.create_subprocess_exec(*command, cwd=str(BASE_DIR), stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL, creationflags=flags)
    return await asyncio.wait_for(proc.wait(), timeout=90)


@approval_executor(FIX_KIND)
async def _run_fix(db: Any, approval: Any) -> dict[str, Any]:
    """Approved: run the step (looked up by its id, so a stored approval can never carry another command), then look
    whether it helped."""
    fix = FIXES.get(str((approval.payload or {}).get("fix")))
    healer = get_healer()
    if fix is None:
        return {"ok": False, "error": "This step is not known."}
    try:
        code = await _run_command(fix.command)
    except Exception as exc:  # noqa: BLE001 - not installed, no rights, too slow: told in plain words
        code = -1
        logger.warning("approved step %s failed: %s", fix.id, type(exc).__name__)
    await healer.record("approved_fix", fix.title, {"fix": fix.id, "exit_code": code})
    result = next(iter(await diag.run_checks(True, [fix.check])), None) if code == 0 else None
    works = result is not None and result.ok is not False
    text = (f"{fix.title}: done, and {result.name} works again." if works and result else
            f"{fix.title}: done, but it does not answer yet. It can need a minute to start." if code == 0 else
            f"{fix.title}: this did not work (code {code}).")
    await healer.say(text, "ok" if works else "warn", fix.check)
    await healer.publish()
    return {"ok": code == 0, "message": text}


_HEALER: SelfHealer | None = None


def get_healer() -> SelfHealer:
    global _HEALER
    if _HEALER is None:
        _HEALER = SelfHealer()
    return _HEALER


@on_startup
async def _start_healer(settings: Any) -> None:
    if ENABLED:
        spawn(get_healer().run(), "self-heal")


@on_shutdown
async def _stop_healer() -> None:
    get_healer().closing = True
