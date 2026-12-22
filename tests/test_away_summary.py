""""Finished while you were away": POST /api/away/seen tracks "last seen" per client (browser) and, after 10+
minutes away, returns ONE summary - jobs finished/failed (routine polling left out), approvals waiting, unread
notifications since then. The tracking table holds no user content."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tests.conftest import api_headers


def db_call(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


def seen(client, reason: str = "load") -> dict:
    r = client.post("/api/away/seen", json={"reason": reason}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def backdate(client, minutes: float) -> None:
    """Pretend this browser was last seen ``minutes`` ago."""
    from app.models.away_models import ClientPresence

    async def go(db):
        rows = (await db.execute(select(ClientPresence))).scalars().all()
        for row in rows:
            row.last_seen_at = datetime.now(UTC) - timedelta(minutes=minutes)
        await db.commit()

    db_call(go)


@pytest.fixture
def fresh(auth_client):
    """A clean slate: no presence rows, no unread notifications, no pending approvals, no finished jobs."""
    from sqlalchemy import delete, update

    from app.models.approvals import Approval
    from app.models.away_models import ClientPresence
    from app.models.jobs import Job
    from app.models.productivity import Notification

    async def go(db):
        await db.execute(delete(ClientPresence))
        await db.execute(update(Notification).values(read=True))
        await db.execute(update(Approval).where(Approval.status == "pending").values(status="expired"))
        await db.execute(update(Job).where(Job.finished_at.is_not(None))
                         .values(finished_at=datetime.now(UTC) - timedelta(days=400)))
        await db.commit()

    db_call(go)
    return auth_client


def add_job(kind: str, status: str, title: str, *, minutes_ago: float = 5, error: str | None = None) -> str:
    from app.models.jobs import Job

    async def go(db):
        job = Job(id=str(uuid.uuid4()), kind=kind, status=status, title=title, error=error, chat_id=None,
                  finished_at=datetime.now(UTC) - timedelta(minutes=minutes_ago))
        db.add(job)
        await db.commit()
        return job.id

    return db_call(go)


def add_notification(title: str) -> int:
    from app.models.productivity import Notification

    async def go(db):
        n = Notification(title=title, body="body " + title, level="info", link="/chat")
        db.add(n)
        await db.commit()
        return n.id

    return db_call(go)


def add_approval(title: str) -> int:
    from app.models.approvals import Approval

    async def go(db):
        a = Approval(kind="mail.send", title=title, risk="medium",
                     expires_at=datetime.now(UTC) + timedelta(minutes=30))
        db.add(a)
        await db.commit()
        return a.id

    return db_call(go)


def test_first_visit_and_short_breaks_show_nothing(fresh):
    first = seen(fresh)
    assert first["summary"] is None and first["away_s"] == 0 and first["threshold_s"] == 600
    add_job("office.create", "succeeded", "Quarterly report qz51")
    again = seen(fresh, "visible")  # a moment later: not away
    assert again["summary"] is None
    backdate(fresh, 5)
    assert seen(fresh, "visible")["summary"] is None  # 5 minutes is not "away"


def test_summary_after_ten_minutes_away(fresh):
    seen(fresh)
    backdate(fresh, 45)
    add_job("office.create", "succeeded", "Quarterly report qz52", minutes_ago=20)
    add_job("media.image", "failed", "Sunset picture qz52", minutes_ago=10, error="FLUX is not running")
    add_job("chat.turn", "dead", "Reply qz52", minutes_ago=8)
    add_job("mail.poll", "succeeded", "Check e-mail qz52", minutes_ago=7)  # routine: left out
    add_job("office.create", "succeeded", "Old report qz52", minutes_ago=90)  # before the break: left out
    add_approval("Send e-mail to Priya qz52")
    add_notification("Reminder: stretch qz52")
    res = seen(fresh, "visible")
    summary = res["summary"]
    assert summary is not None and 2600 < res["away_s"] < 2800 and summary["reason"] == "visible"
    jobs = summary["jobs"]
    assert jobs["succeeded"] == 1 and jobs["failed"] == 2
    titles = [j["title"] for j in jobs["items"]]
    assert "Quarterly report qz52" in titles and "Sunset picture qz52" in titles
    assert not any("Check e-mail" in t or "Old report" in t for t in titles)
    failed = next(j for j in jobs["items"] if j["title"] == "Sunset picture qz52")
    assert failed["status"] == "failed" and failed["error"] == "FLUX is not running"
    assert next(j for j in jobs["items"] if j["title"] == "Reply qz52")["status"] == "failed"  # dead -> failed
    assert summary["approvals"]["pending"] == 1
    assert summary["approvals"]["items"][0]["title"] == "Send e-mail to Priya qz52"
    assert summary["notifications"]["unread"] == 1
    assert summary["notifications"]["items"][0]["title"] == "Reminder: stretch qz52"
    # Shown once: the client is "here" again, so the next call has nothing new.
    assert seen(fresh, "heartbeat")["summary"] is None


def test_job_errors_in_the_summary_are_scrubbed(fresh):
    raw = ("OperationalError: (sqlite3.OperationalError) database is locked\n[SQL: UPDATE jobs SET status=?]\n"
           "[parameters: ('enc1:QUJDREVGR0hJSktMTU5PUA==',)]\n(Background on this error at: https://sqlalche.me/e/21/e3q8)")
    seen(fresh)
    backdate(fresh, 30)
    add_job("media.image", "failed", "Picture qz55", minutes_ago=5, error=raw)
    item = next(j for j in seen(fresh, "visible")["summary"]["jobs"]["items"] if j["title"] == "Picture qz55")
    assert "database is locked" in item["error"]
    assert not any(bad in item["error"] for bad in ("[SQL", "UPDATE jobs", "enc1:", "parameters", "sqlalche.me"))


def test_nothing_happened_means_no_summary(fresh):
    seen(fresh)
    backdate(fresh, 120)
    res = seen(fresh, "visible")
    assert res["away_s"] >= 7000 and res["summary"] is None


def test_last_seen_is_tracked_per_client(fresh, client):
    from fastapi.testclient import TestClient

    from app.models.away_models import ClientPresence
    from tests.conftest import login

    seen(fresh)
    backdate(fresh, 60)
    with TestClient(client.app, base_url="http://testserver", cookies={"elvin_cid": "laptop-qz53"}) as laptop:
        login(laptop)
        add_notification("Arrived while away qz53")
        # A browser never seen before: compared with the user's last activity anywhere (an hour ago).
        first = seen(laptop, "login")
        assert first["summary"] is not None
        titles = [n["title"] for n in first["summary"]["notifications"]["items"]]
        assert "Arrived while away qz53" in titles  # (plus the "signed in" notice of this very login)
        assert seen(laptop, "heartbeat")["summary"] is None  # the laptop is now "here"

    rows = db_call(lambda db: _all(db, ClientPresence))
    assert len(rows) == 2 and len({r.id for r in rows}) == 2
    assert all(len(r.id) == 64 and "laptop" not in r.id for r in rows)  # opaque keys, no content
    # The first browser was still away for an hour: it gets its own summary.
    assert seen(fresh, "visible")["summary"] is not None


async def _all(db, model):
    return (await db.execute(select(model))).scalars().all()


def test_a_busy_database_never_fails_the_heartbeat(fresh, monkeypatch):
    """The ping is best effort: a write that loses a lock answers ok=false with no summary (never a 500), and the
    summary is still there on the next ping (nothing was recorded as shown)."""
    from sqlalchemy.exc import OperationalError

    from app.services import away

    seen(fresh)
    backdate(fresh, 30)
    add_notification("Waiting for you qz54")
    original = away.seen

    async def seen_on_a_busy_db(db, *args, **kwargs):
        async def busy():
            raise OperationalError("UPDATE client_presence", {}, Exception("database is locked"))

        db.commit = busy  # only this request's session loses the lock
        return await original(db, *args, **kwargs)

    monkeypatch.setattr(away, "seen", seen_on_a_busy_db)
    r = fresh.post("/api/away/seen", json={"reason": "visible"}, headers=api_headers(fresh))
    monkeypatch.setattr(away, "seen", original)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["summary"] is None
    later = seen(fresh, "heartbeat")
    assert later["summary"] is not None
    assert "Waiting for you qz54" in [n["title"] for n in later["summary"]["notifications"]["items"]]


def test_seen_needs_login_and_csrf(client):
    r = client.post("/api/away/seen", json={"reason": "load"}, headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)


def test_seen_validates_the_reason(fresh):
    r = fresh.post("/api/away/seen", json={"reason": "hack"}, headers=api_headers(fresh))
    assert r.status_code == 422
    r = fresh.post("/api/away/seen", headers=api_headers(fresh))  # no body: a heartbeat
    assert r.status_code == 200 and r.json()["ok"] is True
