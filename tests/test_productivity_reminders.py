"""Reminders: natural-language time parsing (many phrasings, timezone aware, DST safe), repeat rules, snooze and the
scheduler that delivers each due occurrence exactly once (idempotent, also when run concurrently)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.db.session import get_sessionmaker
from app.models.productivity import Notification, Reminder
from app.services import productivity as prod
from app.services import reminders as rem

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)  # a Wednesday: 11:00 in Berlin, 05:00 in New York
BERLIN = "Europe/Berlin"


@pytest.fixture(scope="module", autouse=True)
def _tables(app):
    """These tests use the services directly (no TestClient lifespan), so make sure the tables exist."""
    from app.db.init_db import create_all

    asyncio.run(create_all())


def _local(when: rem.When, tz: str = BERLIN) -> tuple[int, ...]:
    return when.at.astimezone(ZoneInfo(tz)).timetuple()[:5]


@pytest.mark.parametrize(("phrase", "expected"), [
    ("in 20 minutes", (2026, 12, 16, 11, 20)),
    ("in 5m", (2026, 12, 16, 11, 5)),
    ("in an hour", (2026, 12, 16, 12, 0)),
    ("in half an hour", (2026, 12, 16, 11, 30)),
    ("in an hour and a half", (2026, 12, 16, 12, 30)),
    ("in 1h30", (2026, 12, 16, 12, 30)),
    ("in 2 hrs 15 mins", (2026, 12, 16, 13, 15)),
    ("20 minutes from now", (2026, 12, 16, 11, 20)),
    ("in 1.5 hours", (2026, 12, 16, 12, 30)),
    ("in 3 days", (2026, 12, 19, 11, 0)),
    ("in 2 weeks", (2026, 12, 30, 11, 0)),
    ("in a month", (2027, 1, 16, 11, 0)),
    ("tomorrow", (2026, 12, 17, 9, 0)),
    ("tomorrow at 9am", (2026, 12, 17, 9, 0)),
    ("tomorrow 9:30", (2026, 12, 17, 9, 30)),
    ("Tomorrow Evening", (2026, 12, 17, 19, 0)),
    ("tmrw 7pm", (2026, 12, 17, 19, 0)),
    ("tonight", (2026, 12, 16, 20, 0)),
    ("tonight at 9:30", (2026, 12, 16, 21, 30)),
    ("this evening", (2026, 12, 16, 19, 0)),
    ("today at 5pm", (2026, 12, 16, 17, 0)),
    ("at 5pm", (2026, 12, 16, 17, 0)),
    ("at 17:30", (2026, 12, 16, 17, 30)),
    ("at 5", (2026, 12, 16, 17, 0)),
    ("at 6 in the morning", (2026, 12, 17, 6, 0)),
    ("9.30pm", (2026, 12, 16, 21, 30)),
    ("noon", (2026, 12, 16, 12, 0)),
    ("midnight", (2026, 12, 17, 0, 0)),
    ("half past 3", (2026, 12, 16, 15, 30)),
    ("quarter to 5", (2026, 12, 16, 16, 45)),
    ("next friday 14:00", (2026, 12, 18, 14, 0)),
    ("wednesday", (2026, 12, 23, 9, 0)),  # said on a Wednesday after 9:00 -> next week
    ("on monday at 8", (2026, 12, 21, 8, 0)),
    ("the day after tomorrow at noon", (2026, 12, 18, 12, 0)),
    ("next week", (2026, 12, 23, 9, 0)),
    ("this weekend", (2026, 12, 19, 10, 0)),
    ("end of day", (2026, 12, 16, 17, 0)),
    ("24 december at 10:30", (2026, 12, 24, 10, 30)),
    ("dec 24 at 3pm", (2026, 12, 24, 15, 0)),
    ("Jan 3rd 2027 9am", (2027, 1, 3, 9, 0)),
    ("3rd of january", (2027, 1, 3, 9, 0)),
    ("2026-12-24 18:00", (2026, 12, 24, 18, 0)),
    ("24.12.2026 at 9", (2026, 12, 24, 9, 0)),
    ("12/24", (2026, 12, 24, 9, 0)),
    ("on the 5th", (2027, 1, 5, 9, 0)),
])
def test_parse_one_off_phrasings(phrase, expected):
    when = rem.parse_when(phrase, now=NOW, tz=BERLIN)
    assert when.repeat == "none"
    assert _local(when) == expected, (phrase, when.describe())
    assert when.at.tzinfo is not None and when.at > NOW


@pytest.mark.parametrize(("phrase", "repeat", "expected"), [
    ("every monday 8:00", "weekly", (2026, 12, 21, 8, 0)),
    ("every monday at 8am", "weekly", (2026, 12, 21, 8, 0)),
    ("mondays at 10", "weekly", (2026, 12, 21, 10, 0)),
    ("every sunday evening", "weekly", (2026, 12, 20, 19, 0)),
    ("every week on friday", "weekly", (2026, 12, 18, 9, 0)),
    ("daily at 7:30", "daily", (2026, 12, 17, 7, 30)),
    ("every day at 8", "daily", (2026, 12, 17, 8, 0)),
    ("every morning", "daily", (2026, 12, 17, 9, 0)),
    ("every evening at 8", "daily", (2026, 12, 16, 20, 0)),
    ("every weekday at 9", "weekdays", (2026, 12, 17, 9, 0)),
    ("on weekends at 10", "weekends", (2026, 12, 19, 10, 0)),
    ("every 2 hours", "every:2h", (2026, 12, 16, 13, 0)),
    ("every 30 minutes", "every:30m", (2026, 12, 16, 11, 30)),
    ("hourly", "hourly", (2026, 12, 16, 12, 0)),
    ("every other day", "every:2d", (2026, 12, 18, 9, 0)),
    ("fortnightly", "every:2w", (2026, 12, 30, 9, 0)),
    ("monthly on the 15th", "monthly", (2027, 1, 15, 9, 0)),
    ("every month on the 31st", "monthly:31", (2026, 12, 31, 9, 0)),
    ("every year on march 3", "yearly", (2027, 3, 3, 9, 0)),
])
def test_parse_repeat_rules(phrase, repeat, expected):
    when = rem.parse_when(phrase, now=NOW, tz=BERLIN)
    assert when.repeat == repeat, phrase
    assert _local(when) == expected, (phrase, when.describe())


def test_same_phrase_is_timezone_aware():
    berlin = rem.parse_when("tomorrow at 9am", now=NOW, tz="Europe/Berlin")
    new_york = rem.parse_when("tomorrow at 9am", now=NOW, tz="America/New_York")
    assert berlin.at == datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    assert new_york.at == datetime(2026, 12, 17, 14, 0, tzinfo=UTC)
    # explicit offsets win over the user's zone
    assert rem.parse_when("2026-12-24T10:00:00Z", now=NOW, tz=BERLIN).at == datetime(2026, 12, 24, 10, tzinfo=UTC)
    assert rem.parse_when("2026-12-24T10:00:00+05:30", now=NOW, tz=BERLIN).at == datetime(2026, 12, 24, 4, 30,
                                                                                           tzinfo=UTC)


def test_daily_repeat_keeps_wall_clock_across_dst():
    zone = ZoneInfo(BERLIN)
    first = datetime(2027, 3, 27, 9, 0, tzinfo=zone).astimezone(UTC)  # CET (UTC+1)
    nxt = rem.next_occurrence(first, "daily", BERLIN, first)  # 28 March 2027: clocks go forward (CEST, UTC+2)
    after = rem.next_occurrence(nxt, "daily", BERLIN, nxt)
    assert nxt.astimezone(zone).hour == 9 and after.astimezone(zone).hour == 9
    assert nxt - first == timedelta(hours=23)  # the night of the clock change is one hour shorter
    assert after - nxt == timedelta(hours=24)


def test_next_occurrence_rules():
    jan31 = datetime(2027, 1, 31, 8, 0, tzinfo=UTC)
    feb = rem.next_occurrence(jan31, "monthly:31", "UTC", jan31)
    mar = rem.next_occurrence(feb, "monthly:31", "UTC", feb)
    assert (feb.month, feb.day) == (2, 28) and (mar.month, mar.day) == (3, 31)
    fri = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)  # Friday
    assert rem.next_occurrence(fri, "weekdays", "UTC", fri).weekday() == 0  # -> Monday
    # a long downtime skips missed occurrences instead of replaying them
    start = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    later = rem.next_occurrence(start, "every:30m", "UTC", datetime(2026, 1, 3, 12, 10, tzinfo=UTC))
    assert later == datetime(2026, 1, 3, 12, 30, tzinfo=UTC)


@pytest.mark.parametrize("phrase", ["", "blah", "yesterday", "2020-01-01 10:00", "in 10", "last tuesday",
                                    "2 days ago", "last week at 9"])
def test_bad_or_past_phrases_are_refused(phrase):
    with pytest.raises(rem.WhenError):
        rem.parse_when(phrase, now=NOW, tz=BERLIN)


@pytest.mark.parametrize("value", ["sometimes", "every:2m", "every:0h", "monthly:40"])
def test_bad_repeat_rules(value):
    with pytest.raises(rem.WhenError):
        rem.normalize_repeat(value)


@pytest.mark.parametrize(("sentence", "text", "repeat"), [
    ("Remind me to call mom tomorrow at 9am", "call mom", "none"),
    ("remind me in 20 minutes to check the oven", "check the oven", "none"),
    ("please remind me to take my pills every day at 8pm", "take my pills", "daily"),
    ("Call the dentist every monday at 8", "Call the dentist", "weekly"),
    ("Remind me to send the 2 reports to Anna tomorrow at 9", "send the 2 reports to Anna", "none"),
    ("Don't let me forget to submit the form by friday", "submit the form", "none"),
    ("remind me about the meeting on friday at 3pm", "the meeting", "none"),
])
def test_sentence_split(sentence, text, repeat):
    got_text, when = rem.parse_reminder_sentence(sentence, now=NOW, tz=BERLIN)
    assert got_text == text
    assert when.repeat == repeat


def test_sentence_without_text_or_time():
    with pytest.raises(rem.WhenError):
        rem.parse_reminder_sentence("tomorrow at 9", now=NOW, tz=BERLIN)
    with pytest.raises(rem.WhenError):
        rem.parse_reminder_sentence("call mom", now=NOW, tz=BERLIN)


# ------------------------------------------------------------------------------------------ scheduler
async def _notes_with(marker: str) -> list[Notification]:
    async with get_sessionmaker()() as db:
        # notification texts are encrypted at rest: match them in Python
        rows = [n for n in (await db.execute(select(Notification))).scalars().all() if marker in (n.body or "")]
        await db.commit()
        return list(rows)


def test_scheduler_delivers_each_occurrence_once_and_advances_repeats():
    marker = uuid.uuid4().hex

    async def scenario() -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        async with get_sessionmaker()() as db:
            once = Reminder(text=f"one-off {marker}", remind_at=now - timedelta(minutes=1))
            daily = Reminder(text=f"daily {marker}", remind_at=now - timedelta(minutes=2), repeat="daily")
            future = Reminder(text=f"future {marker}", remind_at=now + timedelta(hours=2))
            closed = Reminder(text=f"closed {marker}", remind_at=now - timedelta(minutes=3), done=True)
            urgent = Reminder(text=f"URGENT take medication {marker}", remind_at=now - timedelta(seconds=30))
            db.add_all([once, daily, future, closed, urgent])
            await db.commit()
        first, second = await asyncio.gather(rem.deliver_due(now), rem.deliver_due(now))
        assert {once.id, daily.id, urgent.id} <= set(first) | set(second)
        assert not ({once.id, daily.id, urgent.id} & set(first) & set(second))
        assert future.id not in first + second and closed.id not in first + second
        assert not {once.id, daily.id, urgent.id} & set(await rem.deliver_due(now + timedelta(seconds=40)))
        notes = await _notes_with(marker)
        assert len(notes) == 3
        assert {n.level for n in notes if "medication" in n.body} == {"urgent"}
        assert all(n.kind == "reminder" and n.link == "/reminders" for n in notes)
        async with get_sessionmaker()() as db:
            d = await db.get(Reminder, daily.id)
            o = await db.get(Reminder, once.id)
            await db.commit()
        assert rem.aware(d.remind_at) > now and rem.aware(d.remind_at) - now <= timedelta(days=1)
        assert rem.status_of(o) == "delivered" and rem.status_of(d) == "upcoming"
        # the next day the daily one fires again - once
        nxt = await rem.deliver_due(now + timedelta(days=1, minutes=1))
        assert daily.id in nxt and once.id not in nxt
        assert len([n for n in await _notes_with(marker) if n.body.startswith(f"daily {marker}")]) == 2
        assert len([n for n in await _notes_with(marker) if n.body.startswith(f"one-off {marker}")]) == 1

    asyncio.run(scenario())


def test_snooze_redelivers_later_and_done_stops():
    marker = uuid.uuid4().hex

    async def scenario() -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        async with get_sessionmaker()() as db:
            r = Reminder(text=f"snooze me {marker}", remind_at=now - timedelta(minutes=1))
            db.add(r)
            await db.commit()
        assert r.id in await rem.deliver_due(now)
        async with get_sessionmaker()() as db:
            r = await db.get(Reminder, r.id)
            await rem.snooze_reminder(db, r, minutes=10, now=now)
            await db.commit()
            assert rem.status_of(r, now) == "snoozed"
        assert r.id not in await rem.deliver_due(now + timedelta(minutes=5))
        assert r.id in await rem.deliver_due(now + timedelta(minutes=11))
        assert r.id not in await rem.deliver_due(now + timedelta(minutes=12))
        (note,) = await _notes_with(marker)  # the same reminder, still unread: one line that counts up
        assert note.body.endswith("(2 times)")
        async with get_sessionmaker()() as db:
            r = await db.get(Reminder, r.id)
            await rem.snooze_reminder(db, r, minutes=1, now=now + timedelta(minutes=12))
            await rem.complete_reminder(db, r)
            await db.commit()
        assert r.id not in await rem.deliver_due(now + timedelta(minutes=30))

    asyncio.run(scenario())


def test_create_update_and_upcoming_cross_reference():
    marker = uuid.uuid4().hex

    async def scenario() -> None:
        async with get_sessionmaker()() as db:
            soon = await rem.create_reminder(db, text=f"pay rent {marker}", when="in 2 hours", tz=BERLIN)
            later = await rem.create_reminder(db, text=f"dentist {marker}", when="in 3 days", tz=BERLIN)
            weekly = await rem.create_reminder(db, text=f"water plants {marker}", when="every monday 8:00",
                                               tz=BERLIN)
            await db.commit()
            assert weekly.repeat == "weekly"
            ids = {r.id for r in await rem.upcoming(db, 3)}
            assert soon.id in ids and later.id not in ids
            ctx = await prod.upcoming_context(db, 3)
            assert f"pay rent {marker}" in ctx and "Reminder (in " in ctx
            await rem.update_reminder(db, later, when="in 1 hour", tz=BERLIN)
            await db.commit()
            assert later.id in {r.id for r in await rem.upcoming(db, 3)}
            with pytest.raises(rem.WhenError):
                await rem.create_reminder(db, text="", when="in 1 hour")
            with pytest.raises(rem.WhenError):
                await rem.create_reminder(db, text="x", when="last tuesday maybe")
            count = (await db.execute(select(func.count()).select_from(Reminder)
                                      .where(Reminder.id.in_([soon.id, later.id, weekly.id])))).scalar_one()
            assert count == 3

    asyncio.run(scenario())
