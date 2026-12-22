"""Resource governor (app/services/resource_governor.py) and the queue's admission (app/services/queue.py), with fake
metrics: levels and their reasons, smoothing (hysteresis), who may start while busy / overloaded (interactive first,
background AI paused), the maximum wait that still runs a held interactive job (with a warning step), non-AI jobs that
are never held, and the status payload the top bar reads."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.core.limits import DEFAULTS, LIMITS
from app.db.session import get_sessionmaker
from app.models.jobs import Job, JobLog
from app.services import queue
from app.services import resource_governor as rg
from app.services.resource_governor import BUSY, NORMAL, OVERLOADED, ResourceGovernor, Sample
from tests.conftest import api_headers

AI_KIND = "media.governor_test"  # "media." = AI-bound
BG_AI_KIND = "insights.governor_test"  # background AI
PLAIN_KIND = "governor.plain_test"  # not AI-bound: never held

FULL_GPU = Sample(vram_total_mb=16384, vram_used_mb=16100, vram_shared_mb=1100, vram_spill_mb=816)
CALM = Sample(cpu_percent=20, ram_available_percent=60, vram_total_mb=16384, vram_used_mb=11000,
              vram_shared_mb=400, vram_spill_mb=0)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def gov(monkeypatch) -> ResourceGovernor:
    """A fresh governor (fake clock) as the app's singleton; no held / active jobs left behind."""
    g = ResourceGovernor(clock=Clock())
    monkeypatch.setattr(rg, "_GOVERNOR", g)
    monkeypatch.setattr(queue, "_HELD", {})
    monkeypatch.setattr(queue, "_ACTIVE_AI", {})
    for name, value in DEFAULTS.items():
        if name.startswith("governor_"):
            monkeypatch.setitem(LIMITS, name, value)
    return g


def force(g: ResourceGovernor, sample: Sample, monkeypatch) -> None:
    monkeypatch.setitem(LIMITS, "governor_raise_s", 0)
    g.observe(sample, now=g._clock())


@pytest.fixture
def handlers(client, monkeypatch) -> list[str]:
    """Three test job kinds whose handlers only record that they ran (``client``: the app made the tables)."""
    ran: list[str] = []

    async def fn(ctx, payload):
        ran.append(ctx.kind)
        return {"ok": True}

    monkeypatch.setitem(queue._HANDLERS, AI_KIND, queue.HandlerSpec(fn, "interactive", 60, 1, "AI test"))
    monkeypatch.setitem(queue._HANDLERS, BG_AI_KIND, queue.HandlerSpec(fn, "background", 60, 1, "AI bg test"))
    monkeypatch.setitem(queue._HANDLERS, PLAIN_KIND, queue.HandlerSpec(fn, "interactive", 60, 1, "Plain test"))
    return ran


async def _status(job_id: str) -> str:
    async with get_sessionmaker()() as db:
        return (await db.execute(select(Job.status).where(Job.id == job_id))).scalar_one()


async def _steps(job_id: str) -> list[tuple[str, str]]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(JobLog).where(JobLog.job_id == job_id).order_by(JobLog.id))).scalars().all()
        return [(r.level, r.message) for r in rows]


async def _age(job_id: str, seconds: int) -> None:
    async with get_sessionmaker()() as db:
        await db.execute(update(Job).where(Job.id == job_id)
                         .values(created_at=datetime.now(UTC) - timedelta(seconds=seconds)))
        await db.commit()


# ------------------------------------------------------------------------------------------------ levels
def test_each_signal_maps_to_a_level_with_a_plain_reason(gov, monkeypatch):
    level, reasons = rg.evaluate(FULL_GPU, 0)
    assert level == OVERLOADED and reasons[0].signal == "gpu_spill" and reasons[0].short == "GPU memory is full"
    assert "0.8 GB spilled into system RAM" in reasons[0].text
    assert rg.evaluate(Sample(vram_spill_mb=250), 0)[0] == BUSY
    assert rg.evaluate(Sample(vram_spill_mb=100), 0)[0] == NORMAL
    assert rg.evaluate(Sample(ram_available_percent=8, ram_available_mb=3900), 0)[1][0].short == \
        "the PC is almost out of memory"
    assert rg.evaluate(Sample(ram_available_percent=12), 0)[0] == BUSY
    assert rg.evaluate(Sample(swap_percent=95), 0)[0] == BUSY
    hot = Sample(cpu_percent=97)
    assert rg.evaluate(hot, 5)[0] == NORMAL  # not for long enough
    assert rg.evaluate(hot, 12)[0] == BUSY
    assert rg.evaluate(hot, 61)[0] == OVERLOADED
    assert rg.evaluate(Sample(llm_tps=15, llm_baseline_tps=40), 0)[0] == BUSY  # under half its usual speed
    slow = rg.evaluate(Sample(llm_tps=6, llm_baseline_tps=40), 0)
    assert slow[0] == BUSY and "6 tokens/s (usually 40)" in slow[1][0].text  # "very slow" is opt-in
    monkeypatch.setitem(LIMITS, "governor_very_slow_pct", 25)
    assert rg.evaluate(Sample(llm_tps=6, llm_baseline_tps=40), 0)[0] == OVERLOADED
    assert rg.evaluate(Sample(llm_down=True, llm_failures=3), 0)[0] == BUSY
    assert rg.evaluate(CALM, 0) == (NORMAL, [])


def test_a_threshold_of_zero_turns_its_check_off(gov, monkeypatch):
    monkeypatch.setitem(LIMITS, "governor_spill_mb", 0)
    monkeypatch.setitem(LIMITS, "governor_spill_busy_mb", 0)
    assert rg.evaluate(FULL_GPU, 0)[0] == NORMAL
    monkeypatch.setitem(LIMITS, "governor_spill_mb", 2000)  # an env value moves the line
    monkeypatch.setitem(LIMITS, "governor_spill_busy_mb", 700)
    assert rg.evaluate(FULL_GPU, 0)[0] == BUSY


def test_levels_are_smoothed_both_ways(gov):
    clock = gov._clock
    assert gov.observe(FULL_GPU) is False and gov.level == NORMAL  # a single reading changes nothing
    clock.t += 2
    assert gov.observe(FULL_GPU) is False
    clock.t += 2
    assert gov.observe(FULL_GPU) is True and gov.level == OVERLOADED  # held for governor_raise_s (4 s)
    assert gov.summary() == "GPU memory is full"
    clock.t += 2
    assert gov.observe(CALM) is False and gov.level == OVERLOADED  # calm must last governor_calm_s (20 s)
    assert gov.summary() == "GPU memory is full"  # the cause stays visible while it settles
    clock.t += 18
    assert gov.observe(CALM) is False
    clock.t += 2
    assert gov.observe(CALM) is True and gov.level == BUSY  # one step down at a time
    clock.t += 20
    assert gov.observe(CALM) is True and gov.level == NORMAL and gov.summary() == ""
    # a flicker (one bad reading between good ones) never raises the level
    for sample in (FULL_GPU, CALM, FULL_GPU, CALM, FULL_GPU):
        clock.t += 2
        gov.observe(sample)
    assert gov.level == NORMAL
    assert [h["level"] for h in gov.history] == ["overloaded", "busy", "normal"]


def test_cpu_must_stay_high_for_the_whole_window(gov):
    clock = gov._clock
    for _ in range(5):  # 95 % for 8 s ...
        gov.observe(Sample(cpu_percent=95))
        clock.t += 2
    gov.observe(Sample(cpu_percent=40))  # ... a break resets the window
    for _ in range(6):
        clock.t += 2
        gov.observe(Sample(cpu_percent=95))
    assert gov.level == NORMAL and gov.raw_level == BUSY  # 10 s high, raise pending
    for _ in range(2):
        clock.t += 2
        gov.observe(Sample(cpu_percent=95))
    assert gov.level == BUSY and gov.reasons[0].signal == "cpu"


def test_speed_from_usage_rows():
    now = datetime.now(UTC)
    old = [(400, 500, 10_000, None, now - timedelta(hours=2))] * 10  # 40 tokens/s earlier today
    recent = [(100, 500, 20_000, None, now - timedelta(seconds=30)),
              (120, 500, 20_000, None, now - timedelta(seconds=90))]
    tps, usual, n = rg.speed_stats(recent + old, now, window_s=300, samples=2)
    assert n == 2 and tps == pytest.approx(5.5) and usual == pytest.approx(40.0)
    assert rg.speed_stats(recent[:1] + old, now, window_s=300, samples=2)[0] is None  # one reply is no trend
    assert rg.speed_stats(recent, now, window_s=300, samples=2, baseline=37)[1] == 37.0  # LIMIT_GOVERNOR_BASELINE_TPS
    assert rg.speed_stats(recent, now, window_s=300, samples=2)[1] is None  # too few replies to know the usual speed
    # a long prompt with a short answer is not "slow": 25 prompt tokens count as one generated token
    long_prompt = [(100, 7500, 10_000, None, now)] * 2
    assert rg.speed_stats(long_prompt, now, window_s=300, samples=2)[0] == pytest.approx(10.0)
    assert rg.speed_stats(long_prompt, now, window_s=300, samples=2, prompt_per_token=25)[0] == pytest.approx(40.0)


# ------------------------------------------------------------------------------------------------ decisions
def test_admission_rules(gov, monkeypatch):
    ok = gov.decide(AI_KIND, "interactive", waited_s=0, running_ai=5)
    assert ok.run and not ok.forced  # normal: no limit
    force(gov, Sample(vram_spill_mb=300), monkeypatch)
    assert gov.level == BUSY
    assert gov.decide(AI_KIND, "interactive", waited_s=0, running_ai=1).run  # under the busy cap (2)
    held = gov.decide(AI_KIND, "interactive", waited_s=0, running_ai=2)
    assert not held.run and held.reason == "GPU memory is nearly full, so 2 AI tasks run at a time"
    assert not gov.decide(AI_KIND, "interactive", waited_s=0, running_ai=1, ahead=1).run  # older ones first
    paused = gov.decide(BG_AI_KIND, "background", waited_s=0, running_ai=0)
    assert not paused.run and "background AI work is paused" in paused.reason
    assert gov.decide(PLAIN_KIND, "background", waited_s=0, running_ai=9).run  # non-AI: never held
    force(gov, FULL_GPU, monkeypatch)
    assert gov.level == OVERLOADED
    held = gov.decide(AI_KIND, "interactive", waited_s=10, running_ai=0)
    assert not held.run and held.reason == "GPU memory is full"
    assert gov.hold_text(held.reason) == "Waiting for resources: GPU memory is full — keeps answers fast and accurate"
    late = gov.decide(AI_KIND, "interactive", waited_s=90, running_ai=3)
    assert late.run and late.forced  # LIMIT_GOVERNOR_MAX_WAIT_S
    assert not gov.decide(BG_AI_KIND, "background", waited_s=600, running_ai=0).run
    assert gov.decide(BG_AI_KIND, "background", waited_s=1800, running_ai=0).forced
    plain = gov.decide(PLAIN_KIND, "interactive", waited_s=0, running_ai=9)
    assert plain.run and not plain.forced
    monkeypatch.setitem(LIMITS, "governor_enabled", 0)  # switched off: nothing waits, the level is still shown
    assert gov.decide(AI_KIND, "interactive", waited_s=0, running_ai=9).run and gov.public()["level"] == "overloaded"
    assert rg.is_ai_kind("chat.turn") and rg.is_ai_kind("files.index") and not rg.is_ai_kind("mail.poll")
    assert not rg.is_ai_kind("planner.continue")  # what the user just approved starts at once (17 s, live)


# ------------------------------------------------------------------------------------------------ the queue
def test_overloaded_holds_ai_jobs_with_a_visible_reason_but_never_plain_jobs(gov, handlers, monkeypatch):
    force(gov, FULL_GPU, monkeypatch)

    async def scenario() -> tuple[Any, ...]:
        ai = await queue.enqueue(AI_KIND, {}, enforce_limit=False)
        plain = await queue.enqueue(PLAIN_KIND, {}, enforce_limit=False)
        try:
            await queue._process(ai, "w1", "interactive")
            await queue._process(ai, "w1", "interactive")  # re-checked (sweeper): no second step line
            await queue._process(plain, "w2", "interactive")
            stats = await queue.queue_stats()
            return await _status(ai), await _status(plain), await _steps(ai), stats
        finally:
            await queue.cancel(ai)
            await queue.cancel(plain)

    ai_status, plain_status, steps, stats = asyncio.run(scenario())
    assert ai_status == "queued" and plain_status == "succeeded" and handlers == [PLAIN_KIND]
    waiting = [m for lvl, m in steps if m.startswith("Waiting for resources")]
    assert waiting == ["Waiting for resources: GPU memory is full — keeps answers fast and accurate"]
    assert stats["held"] == 1 and stats["resources"]["level"] == "overloaded"
    assert not queue._HELD  # stopping a held job forgets it


def test_a_request_that_needs_no_model_never_waits_for_one(gov, handlers, monkeypatch):
    """"open YouTube" waited 30 of its 34 seconds for GPU memory (live, 2026-12-20)."""
    force(gov, FULL_GPU, monkeypatch)

    async def scenario() -> str:
        job_id = await queue.enqueue(AI_KIND, {"no_wait": True}, enforce_limit=False)
        await queue._process(job_id, "w1", "interactive")
        return await _status(job_id)

    assert asyncio.run(scenario()) == "succeeded" and not queue._HELD


@pytest.mark.parametrize("text,alone", [
    ("open YouTube", True), ("add a to-do: buy milk", True), ("remind me to call mum tomorrow at 5 pm", True),
    ("make a note: herb garden ideas", True),
    ("open YouTube at 5 pm", False), ("save a note and sort out the Sam thing", False), ("hello", False),
    ("what is the capital of Norway?", False), ("öffne YouTube", False), ("write an e-mail to Sam", False), ("", False),
])
def test_which_messages_need_no_model(text, alone):
    from app.services import planner

    assert asyncio.run(planner.runs_without_model(text)) is alone


def test_a_held_interactive_job_runs_after_the_maximum_wait(gov, handlers, monkeypatch):
    force(gov, FULL_GPU, monkeypatch)

    async def scenario() -> tuple[str, list[tuple[str, str]]]:
        job_id = await queue.enqueue(AI_KIND, {}, enforce_limit=False)
        try:
            await queue._process(job_id, "w1", "interactive")
            assert await _status(job_id) == "queued"
            await _age(job_id, 120)  # LIMIT_GOVERNOR_MAX_WAIT_S = 90
            queue._HELD[job_id].due -= 120
            sent: list[str] = []

            async def dispatch(jid: str, lane: str) -> None:
                sent.append(jid)
                await queue._process(jid, "w1", lane)

            monkeypatch.setattr(queue, "_dispatch", dispatch)
            assert await queue.release_held() == 1 and sent == [job_id]
            return await _status(job_id), await _steps(job_id)
        finally:
            await queue.cancel(job_id)

    status, steps = asyncio.run(scenario())
    assert status == "succeeded" and handlers == [AI_KIND]
    warning = [m for lvl, m in steps if lvl == "warn"]
    assert len(warning) == 1 and warning[0].startswith("Starting after waiting 1")
    assert "although GPU memory is full — this answer may be slower than usual" in warning[0]


def test_busy_runs_fewer_ai_jobs_interactive_first_and_pauses_background_ai(gov, handlers, monkeypatch):
    monkeypatch.setitem(LIMITS, "governor_busy_ai_jobs", 1)
    force(gov, Sample(vram_spill_mb=300), monkeypatch)
    sent: list[str] = []

    async def dispatch(jid: str, lane: str) -> None:
        sent.append(jid)

    monkeypatch.setattr(queue, "_dispatch", dispatch)

    async def scenario() -> dict[str, Any]:
        out: dict[str, Any] = {}
        background = await queue.enqueue(BG_AI_KIND, {}, enforce_limit=False)
        first = await queue.enqueue(AI_KIND, {}, enforce_limit=False)
        second = await queue.enqueue(AI_KIND, {}, enforce_limit=False)
        await _age(background, 30)
        await _age(first, 20)
        await _age(second, 10)
        ids = (background, first, second)
        sent.clear()  # enqueue's own dispatches
        try:
            queue._ACTIVE_AI["running-elsewhere"] = AI_KIND  # the one busy slot is taken
            for jid, lane in ((background, "background"), (first, "interactive"), (second, "interactive")):
                await queue._process(jid, "w1", lane)
            out["held"] = sorted(queue._HELD)
            queue._ACTIVE_AI.clear()  # the slot frees up
            await queue.release_held()
            out["sent_busy"] = list(sent)
            await queue._process(first, "w1", "interactive")
            out["first"] = await _status(first)
            sent.clear()
            for h in queue._HELD.values():
                h.dispatched_at = 0.0
            force(gov, CALM, monkeypatch)  # back to normal (calm_s 0 in this test)
            out["level"] = gov.level
            await queue.release_held()
            out["sent_normal"] = list(sent)
            out["ids"] = ids
            return out
        finally:
            for jid in ids:
                await queue.cancel(jid)

    monkeypatch.setitem(LIMITS, "governor_calm_s", 0)
    out = asyncio.run(scenario())
    background, first, second = out["ids"]
    assert out["held"] == sorted(out["ids"])  # all three waited while the slot was taken
    assert out["sent_busy"] == [first]  # one slot: the oldest interactive job; background AI stays paused
    assert out["first"] == "succeeded"
    assert out["level"] == NORMAL and out["sent_normal"] == [second, background]  # interactive first


# ------------------------------------------------------------------------------------------------ status payload
def test_status_api_carries_level_reasons_and_metrics(auth_client, gov, monkeypatch):
    force(gov, FULL_GPU, monkeypatch)
    body = auth_client.get("/api/queue", headers=api_headers(auth_client)).json()
    res = body["resources"]
    assert body["held"] == 0 and res["level"] == "overloaded" and res["summary"] == "GPU memory is full"
    assert res["reasons"][0]["signal"] == "gpu_spill" and res["reasons"][0]["level"] == "overloaded"
    assert res["metrics"]["vram_spill_mb"] == 816 and res["metrics"]["vram_total_mb"] == 16384
    assert res["title"].startswith("Resources: overloaded — GPU memory is full")
    assert "New AI tasks wait (up to 90 s)" in res["title"]
    assert res["gpu_title"] == "GPU memory: 15.7 GB of 16.0 GB in use, 1.1 GB shared, 0.8 GB spilled into system RAM"
    force(gov, CALM, monkeypatch)
    monkeypatch.setitem(LIMITS, "governor_calm_s", 0)
    gov.observe(CALM, now=gov._clock())
    gov.observe(CALM, now=gov._clock())
    calm = auth_client.get("/api/queue", headers=api_headers(auth_client)).json()["resources"]
    assert calm["level"] == "normal" and calm["reasons"] == [] and calm["title"].startswith("Resources: normal")


def test_background_embedding_pauses_while_busy(gov, monkeypatch):
    from app.services import embed_backfill

    assert embed_backfill._resources_busy() is False
    force(gov, Sample(vram_spill_mb=300), monkeypatch)
    assert gov.level == BUSY and embed_backfill._resources_busy() is True
    monkeypatch.setitem(LIMITS, "governor_background_max_wait_s", 0)  # paused long enough: it runs again
    assert embed_backfill._resources_busy() is False
    monkeypatch.setitem(LIMITS, "governor_background_max_wait_s", 1800)
    monkeypatch.setitem(LIMITS, "governor_enabled", 0)
    assert embed_backfill._resources_busy() is False


def test_concurrent_workers_never_exceed_the_busy_cap(gov, handlers, monkeypatch):
    monkeypatch.setitem(LIMITS, "governor_busy_ai_jobs", 1)
    force(gov, Sample(vram_spill_mb=300), monkeypatch)
    gate = asyncio.Event()

    async def slow(ctx, payload):
        await gate.wait()
        return {}

    monkeypatch.setattr(queue._HANDLERS[AI_KIND], "fn", slow)

    async def scenario() -> tuple[list[str], int]:
        ids = [await queue.enqueue(AI_KIND, {}, enforce_limit=False) for _ in range(3)]
        try:
            workers = [asyncio.create_task(queue._process(jid, f"w{n}", "interactive")) for n, jid in enumerate(ids)]
            await asyncio.sleep(0.5)
            running = [await _status(jid) for jid in ids]
            held = len(queue._HELD)
            gate.set()
            await asyncio.gather(*workers)
            return running, held
        finally:
            for jid in ids:
                await queue.cancel(jid)

    running, held = asyncio.run(scenario())
    assert running.count("running") == 1 and running.count("queued") == 2 and held == 2
    assert not queue._ACTIVE_AI  # finished jobs free their slot
