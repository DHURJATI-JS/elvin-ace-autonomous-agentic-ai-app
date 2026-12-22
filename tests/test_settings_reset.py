"""GLOBAL RESET (Prompt 1): password + typed CONFIRM, then a second confirmation spending a one-time token.
Wrong password / missing CONFIRM / missing second confirmation -> nothing deleted. Correct -> every table emptied
except the account (+ its logins), the skills registry and the device blocklist; files only moved when asked.

Runs on its own SQLite database and data folder, so the shared test database is never wiped."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tests.conftest import ADMIN_PASS, api_headers, login


@pytest.fixture
def isolated(app, tmp_path):
    from app.core import config

    base = config.get_settings()
    s = base.model_copy(update={"DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'reset.db').as_posix()}",
                                "DATA_DIR": tmp_path / "data"})
    config.set_settings(s)
    original = app.state.settings  # (pytest's monkeypatch would delete this Starlette State attribute on undo)
    app.state.settings = s
    try:
        with TestClient(app, base_url="http://testserver") as c:
            login(c)
            yield c
    finally:
        app.state.settings = original
    # the lifespan disposed this engine; the next get_sessionmaker() is rebuilt from the restored settings


def _count(model) -> int:
    from app.db.session import get_sessionmaker

    async def run() -> int:
        async with get_sessionmaker()() as db:
            return int((await db.execute(select(func.count()).select_from(model))).scalar_one())

    return asyncio.run(run())


def _seed(c) -> None:
    from app.db.session import get_sessionmaker
    from app.models.devices import BlockedClient
    from app.models.productivity import Note
    from app.models.skills import Skill
    from app.models.system import AiUsage

    h = api_headers(c)
    chat = c.post("/api/chats", json={"title": "to be wiped"}, headers=h).json()
    assert c.post("/api/memories", json={"kind": "like", "content": "Likes: green tea"},
                  headers=api_headers(c)).status_code == 200
    assert c.post("/api/settings/api-keys", json={"name": "k"}, headers=api_headers(c)).status_code == 200

    async def run() -> None:
        async with get_sessionmaker()() as db:
            db.add(Note(title="secret plans", body="b"))
            db.add(AiUsage(provider="gateway", model="gemma", route="general", ok=True, latency_ms=10))
            db.add(Skill(name="kept-skill", version="1", title="Kept", category="test", path="skills/k.md",
                         checksum="0" * 64, status="loaded", builtin=True))
            db.add(BlockedClient(client_id="bad-device", reason="test"))
            await db.commit()

    asyncio.run(run())
    assert chat["id"]


def test_reset_needs_password_confirm_and_second_confirmation(isolated, monkeypatch):
    from app.models.chat import Chat
    from app.models.devices import BlockedClient
    from app.models.memory import Memory
    from app.models.productivity import AuditLog, Note, Notification
    from app.models.skills import Skill
    from app.models.system import AiUsage, ApiKey
    from app.models.user import User
    from app.models.user_session import UserSession

    c = isolated
    _seed(c)
    before = {m: _count(m) for m in (Chat, Memory, Note, ApiKey, AiUsage)}
    assert all(v >= 1 for v in before.values())

    wrong = c.post("/api/settings/reset/check", json={"password": "wrong", "confirm_text": "CONFIRM"},
                   headers=api_headers(c))
    assert wrong.status_code == 403 and "nothing was deleted" in wrong.json()["detail"].lower()
    no_word = c.post("/api/settings/reset/check", json={"password": ADMIN_PASS, "confirm_text": "yes"},
                     headers=api_headers(c))
    assert no_word.status_code == 400
    assert {m: _count(m) for m in before} == before  # nothing deleted

    check = c.post("/api/settings/reset/check", json={"password": ADMIN_PASS, "confirm_text": "CONFIRM"},
                   headers=api_headers(c))
    assert check.status_code == 200, check.text
    plan = check.json()
    assert plan["counts"]["chats"] >= 1 and plan["counts"]["memories"] >= 1 and plan["rows"] >= 5
    assert {"users", "user_sessions", "skills", "blocked_clients"} <= set(plan["keep"])
    assert "users" not in plan["counts"] and "skills" not in plan["counts"]
    token = plan["token"]

    no_ack = c.post("/api/settings/reset", json={"token": token, "confirm_text": "CONFIRM", "acknowledge": False},
                    headers=api_headers(c))
    assert no_ack.status_code == 400
    bad_token = c.post("/api/settings/reset", json={"token": "x" * 40, "confirm_text": "CONFIRM", "acknowledge": True},
                       headers=api_headers(c))
    assert bad_token.status_code == 403
    assert {m: _count(m) for m in before} == before  # still nothing deleted

    events: list[tuple] = []
    from app.services import realtime

    original = realtime.emit_user

    async def capture(user_id, event, data):
        events.append((event, data))
        await original(user_id, event, data)

    monkeypatch.setattr(realtime, "emit_user", capture)
    done = c.post("/api/settings/reset", json={"token": token, "confirm_text": "CONFIRM", "acknowledge": True},
                  headers=api_headers(c))
    assert done.status_code == 200, done.text
    summary = done.json()
    assert summary["ok"] is True and summary["rows_deleted"] >= sum(before.values())
    assert summary["files"] == {"kept": True}
    for model in (Chat, Memory, Note, ApiKey, AiUsage):
        assert _count(model) == 0, model.__tablename__
    assert _count(User) == 1 and _count(UserSession) >= 1 and _count(Skill) == 1 and _count(BlockedClient) == 1
    assert _count(AuditLog) >= 1 and _count(Notification) >= 1  # the reset itself is audit-logged and announced
    assert any(e == "system.reset" for e, _ in events)  # every device is told to reload
    # still signed in, and the token cannot be used twice
    assert c.get("/api/settings").status_code == 200
    again = c.post("/api/settings/reset", json={"token": token, "confirm_text": "CONFIRM", "acknowledge": True},
                   headers=api_headers(c))
    assert again.status_code == 403
    # the account still logs in with the .env password
    assert c.post("/auth/logout", data={"csrf_token": api_headers(c)["X-CSRF-Token"]},
                  follow_redirects=False).status_code == 303
    login(c)
    assert c.get("/api/settings").status_code == 200


def test_reset_moves_files_only_when_asked(isolated):
    from app.services.workspace import root, trash_root

    c = isolated
    doc = root() / "documents" / "keep-me.txt"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("hello", encoding="utf-8")
    plan = c.post("/api/settings/reset/check", json={"password": ADMIN_PASS, "confirm_text": "confirm"},
                  headers=api_headers(c)).json()  # CONFIRM is case-insensitive, like the approval dialogs
    r = c.post("/api/settings/reset", json={"token": plan["token"], "confirm_text": "CONFIRM", "acknowledge": True,
                                            "delete_files": True}, headers=api_headers(c))
    assert r.status_code == 200, r.text
    files = r.json()["files"]
    assert files["moved_entries"] >= 1 and "global-reset-" in files["recycle_path"]
    assert not doc.exists()
    moved = list(trash_root().glob("global-reset-*/workspace/documents/keep-me.txt"))
    assert moved and moved[0].read_text(encoding="utf-8") == "hello"
    assert (root() / "documents").is_dir()  # the workspace layout is recreated


def test_reset_check_is_rate_limited(isolated):
    c = isolated
    codes = [c.post("/api/settings/reset/check", json={"password": "nope", "confirm_text": "CONFIRM"},
                    headers=api_headers(c)).status_code for _ in range(6)]
    assert codes[:5] == [403] * 5 and codes[5] == 429
