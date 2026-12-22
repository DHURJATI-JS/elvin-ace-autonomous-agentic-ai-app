"""Daily update scheduler: next-run computation (local wall clock), catch-up decision, hour parsing, startup hook."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest


@pytest.mark.parametrize(
    "now,hour,expected",
    [
        (datetime(2026, 12, 16, 6, 59, 59), 7, datetime(2026, 12, 16, 7, 0)),
        (datetime(2026, 12, 16, 7, 0, 0), 7, datetime(2026, 12, 17, 7, 0)),  # exactly at the hour -> tomorrow
        (datetime(2026, 12, 16, 23, 30), 7, datetime(2026, 12, 17, 7, 0)),
        (datetime(2026, 12, 31, 8, 0), 7, datetime(2027, 1, 1, 7, 0)),  # year rollover
        (datetime(2028, 2, 28, 22, 0), 21, datetime(2028, 2, 29, 21, 0)),  # leap day
        (datetime(2026, 12, 16, 0, 0), 0, datetime(2026, 12, 17, 0, 0)),
        (datetime(2026, 12, 16, 5, 0), 30, datetime(2026, 12, 16, 23, 0)),  # clamped to 23
    ],
)
def test_next_run(now, hour, expected):
    from app.services.insights.scheduler import next_run, seconds_until

    assert next_run(now, hour) == expected
    assert seconds_until(now, hour) == (expected - now).total_seconds()
    assert next_run(now, hour) > now


def test_last_scheduled_and_catch_up():
    from app.services.insights.scheduler import last_scheduled, needs_catch_up

    now = datetime(2026, 12, 16, 9, 0)
    assert last_scheduled(now, 7) == datetime(2026, 12, 16, 7, 0)
    assert last_scheduled(datetime(2026, 12, 16, 6, 0), 7) == datetime(2026, 12, 15, 7, 0)
    assert needs_catch_up(now, 7, None) is True  # never updated
    assert needs_catch_up(now, 7, datetime(2026, 12, 16, 7, 5)) is False  # today's run happened
    assert needs_catch_up(now, 7, datetime(2026, 12, 15, 20, 0)) is True  # missed this morning
    assert needs_catch_up(datetime(2026, 12, 16, 6, 0), 7, datetime(2026, 12, 15, 7, 1)) is False


def test_daily_hour_from_env(monkeypatch):
    from app.services.insights.scheduler import daily_hour

    monkeypatch.delenv("DAILY_UPDATE_HOUR", raising=False)
    assert daily_hour() == 7
    monkeypatch.setenv("DAILY_UPDATE_HOUR", "18")
    assert daily_hour() == 18
    monkeypatch.setenv("DAILY_UPDATE_HOUR", "99")
    assert daily_hour() == 23
    monkeypatch.setenv("DAILY_UPDATE_HOUR", "seven")
    assert daily_hour() == 7


def test_startup_hook_registered_and_inert_in_tests():
    from app.services import startup
    from app.services.insights import scheduler

    assert scheduler._start_daily_scheduler in startup._STARTUP

    class S:
        is_test = True

    before = len(startup._TASKS)
    asyncio.run(scheduler._start_daily_scheduler(S()))
    assert len(startup._TASKS) == before  # tests never spawn the loop


def test_daily_loop_enqueues_once_per_day(client, monkeypatch):
    """Drive the loop with a fake clock: catch-up at start, then exactly one job per scheduled day."""
    from app.services.insights import scheduler

    calls: list[dict] = []

    async def fake_enqueue(**kw):
        calls.append(kw)
        return "job", True

    clock = {"now": datetime(2026, 12, 16, 6, 0)}

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    sleeps = {"n": 0}

    async def fake_sleep(seconds):
        sleeps["n"] += 1
        clock["now"] += timedelta(seconds=max(seconds, 1))
        if sleeps["n"] > 40:
            raise asyncio.CancelledError

    async def no_last_ok():
        return None

    monkeypatch.setattr(scheduler, "enqueue_update", fake_enqueue)
    monkeypatch.setattr(scheduler, "datetime", FakeDT)
    monkeypatch.setattr(scheduler, "_last_ok_local", no_last_ok)
    monkeypatch.setattr(scheduler.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scheduler.daily_loop())
    reasons = [c["reason"] for c in calls]
    assert reasons[0] == "catch-up"  # nothing was ever fetched
    daily = [c for c in calls if c["reason"] == "daily"]
    assert daily and daily[0]["idempotency_key"] == "insights-daily-2026-12-16"
    keys = [c["idempotency_key"] for c in daily]
    assert len(keys) == len(set(keys))  # one job per day at most
