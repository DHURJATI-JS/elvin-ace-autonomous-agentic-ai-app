# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Version-history switch per project (off needs a confirmation and never deletes versions; deleting them is an
explicit second choice with the password), safety copies while history is off, and the paginated run history."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import ADMIN_PASS, api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    make_project,
    run,
)


@pytest.fixture(autouse=True)
def _forget_history_switches():
    """History switches written here are deleted afterwards (app_settings is shared by every test)."""
    from sqlalchemy import delete, select

    from app.db.init_db import create_all
    from app.db.session import get_sessionmaker
    from app.models.system import AppSetting

    async def keys() -> set[str]:
        await create_all()
        async with get_sessionmaker()() as db:
            return set((await db.execute(select(AppSetting.key).where(AppSetting.key.startswith("code.history."))))
                       .scalars().all())

    async def forget(before: set[str]) -> None:
        async with get_sessionmaker()() as db:
            for key in await keys() - before:
                await db.execute(delete(AppSetting).where(AppSetting.key == key))
            await db.commit()

    before = run(keys())
    yield
    run(forget(before))


def _setting(client, pid: int) -> dict[str, Any]:
    return client.get(f"/api/code/projects/{pid}/history-setting", headers=api_headers(client)).json()


def _set(client, pid: int, **body: Any) -> Any:
    return client.post(f"/api/code/projects/{pid}/history-setting", json=body, headers=api_headers(client))


def _save(client, pid: int, path: str, content: str) -> dict[str, Any]:
    r = client.put(f"/api/code/projects/{pid}/file", json={"path": path, "content": content, "create": True},
                   headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def test_history_is_on_by_default_and_off_needs_confirmation(code_client, make_project):
    p = make_project("Hist", {"app.py": "x = 1\n"})
    assert _save(code_client, p["id"], "app.py", "x = 2\n")["version_no"] == 1
    s = _setting(code_client, p["id"])
    assert s["enabled"] is True and s["versions"] == 1
    r = _set(code_client, p["id"], enabled=False)
    assert r.status_code == 400 and "confirmation" in r.json()["detail"]
    assert _setting(code_client, p["id"])["enabled"] is True
    r = _set(code_client, p["id"], enabled=False, confirm=True)
    assert r.status_code == 200 and r.json()["enabled"] is False and r.json()["versions"] == 1  # nothing deleted
    assert "kept" in r.json()["message"]


def test_history_off_skips_routine_versions_but_keeps_safety_copies(code_client, make_project):
    from app.db.session import get_sessionmaker
    from app.models.chat import Project
    from app.services.code import versions

    p = make_project("Safety", {"a.py": "a = 1\n", "b.py": "b = 1\n"})
    _save(code_client, p["id"], "a.py", "a = 2\n")
    assert _set(code_client, p["id"], enabled=False, confirm=True).status_code == 200
    assert _save(code_client, p["id"], "a.py", "a = 3\n")["version_no"] is None  # no routine version
    assert _setting(code_client, p["id"])["versions"] == 1
    integrity = code_client.get(f"/api/code/projects/{p['id']}/integrity", headers=api_headers(code_client)).json()
    assert integrity["status"] == "history_off"  # no false "changed outside Elvin" warnings
    # deleting a file still keeps a safety copy first (the file stays recoverable)
    r = code_client.post(f"/api/code/projects/{p['id']}/delete", json={"paths": ["b.py"], "password": ADMIN_PASS},
                         headers=api_headers(code_client))
    assert r.status_code == 200 and not (p["base"] / "b.py").exists()
    rows = code_client.get(f"/api/code/projects/{p['id']}/versions", headers=api_headers(code_client)).json()
    assert rows["total"] == 2 and rows["items"][0]["label"] == "before deleting files"
    # explicit save points are still possible; the start of an Elvin task is an essential safety copy
    snap = code_client.post(f"/api/code/projects/{p['id']}/snapshot", json={"label": "manual"},
                            headers=api_headers(code_client)).json()
    assert snap["created"] is True

    async def task_start() -> tuple[Any, bool]:
        async with get_sessionmaker()() as db:
            proj = await db.get(Project, p["id"])
            (p["base"] / "a.py").write_text("a = 4\n")
            return await versions.snapshot(db, proj, label="start of task #1", author="system", essential=True)

    version, created = run(task_start())
    assert created and version is not None
    # turning history on again records the current state
    on = _set(code_client, p["id"], enabled=True)
    assert on.status_code == 200 and on.json()["enabled"] is True
    assert _save(code_client, p["id"], "a.py", "a = 5\n")["version_no"] is not None
    integrity = code_client.get(f"/api/code/projects/{p['id']}/integrity", headers=api_headers(code_client)).json()
    assert integrity["status"] == "ok"


def test_deleting_versions_is_a_second_explicit_choice(code_client, make_project):
    from app.services.code import versions

    p = make_project("Purge", {"main.py": "print(1)\n"})
    _save(code_client, p["id"], "main.py", "print(2)\n")
    _save(code_client, p["id"], "main.py", "print(3)\n")
    url = f"/api/code/projects/{p['id']}/versions/delete-all"
    h = api_headers(code_client)
    r = code_client.post(url, json={"password": ADMIN_PASS, "confirm": "DELETE"}, headers=h)
    assert r.status_code == 409 and "off first" in r.json()["detail"]  # never while history is on
    _set(code_client, p["id"], enabled=False, confirm=True)
    assert code_client.post(url, json={"password": ADMIN_PASS, "confirm": "yes"}, headers=h).status_code == 400
    wrong = code_client.post(url, json={"password": "not-the-password", "confirm": "DELETE"}, headers=h)
    assert wrong.status_code == 403 and _setting(code_client, p["id"])["versions"] == 2
    assert versions.blobs_dir(p["id"]).exists()
    ok = code_client.post(url, json={"password": ADMIN_PASS, "confirm": "delete"}, headers=h)
    assert ok.status_code == 200 and ok.json()["deleted"] == 2, ok.text
    assert _setting(code_client, p["id"])["versions"] == 0
    assert not versions.blobs_dir(p["id"]).exists() and not versions.manifests_dir(p["id"]).exists()
    assert (p["base"] / "main.py").read_text() == "print(3)\n"  # the project files are untouched


def test_versions_are_not_deleted_while_elvin_works(code_client, make_project):
    from app.db.session import get_sessionmaker
    from app.models.system import CodeTask

    p = make_project("Busy", {"main.py": "x\n"})
    _save(code_client, p["id"], "main.py", "y\n")
    _set(code_client, p["id"], enabled=False, confirm=True)

    async def add_task() -> None:
        async with get_sessionmaker()() as db:
            db.add(CodeTask(project_id=p["id"], prompt="work", status="awaiting", plan={"meta": {}}))
            await db.commit()

    run(add_task())
    r = code_client.post(f"/api/code/projects/{p['id']}/versions/delete-all",
                         json={"password": ADMIN_PASS, "confirm": "DELETE"}, headers=api_headers(code_client))
    assert r.status_code == 409 and "stop the task" in r.json()["detail"]
    assert _setting(code_client, p["id"])["versions"] == 1


def test_history_switch_auth_and_sync(code_client, make_project, client, monkeypatch):
    from app.services.code import api_history

    events: list[tuple[str, str]] = []

    async def fake_sync(user_id, entity, action, ident=None, data=None):
        events.append((entity, action))

    monkeypatch.setattr(api_history, "sync", fake_sync)
    p = make_project("Sync")
    _set(code_client, p["id"], enabled=False, confirm=True)
    assert ("code_history", "update") in events
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.get(f"/api/code/projects/{p['id']}/history-setting",
                    headers={"Accept": "application/json"}).status_code == 401
    assert code_client.get("/api/code/projects/999999/history-setting",
                           headers=api_headers(code_client)).status_code == 404


def test_run_history_is_paginated_with_output_tails(code_client, make_project):
    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeRun
    from app.services.code import limits as L

    p = make_project("Runs")

    async def add_runs() -> None:
        async with get_sessionmaker()() as db:
            for i in range(5):
                db.add(CodeRun(project_id=p["id"], command=f"python step{i}.py", status="ok" if i % 2 else "failed",
                               exit_code=0 if i % 2 else 1, duration_ms=100 * (i + 1), source="editor",
                               output=("line\n" * 400) + f"END {i}"))
            await db.commit()

    run(add_runs())
    h = api_headers(code_client)
    first = code_client.get(f"/api/code/projects/{p['id']}/runs?offset=0&limit=2", headers=h).json()
    assert [r["command"] for r in first["items"]] == ["python step4.py", "python step3.py"]
    assert first["next_offset"] == 2
    item = first["items"][0]
    assert item["output_tail"].endswith("END 4") and len(item["output_tail"]) == L.RUN_TAIL_CHARS
    assert item["output_chars"] > L.RUN_TAIL_CHARS and "output" not in item
    assert item["status"] == "failed" and item["exit_code"] == 1 and item["duration_ms"] == 500
    rest = code_client.get(f"/api/code/projects/{p['id']}/runs?offset=4&limit=2", headers=h).json()
    assert [r["command"] for r in rest["items"]] == ["python step0.py"] and rest["next_offset"] is None
    full = code_client.get(f"/api/code/runs/{item['id']}", headers=h).json()
    assert full["output"].endswith("END 4") and full["output"].startswith("line\n")


def test_a_switch_left_by_a_deleted_project_is_ignored(code_client, make_project):
    """Project ids can be reused (SQLite): the switch is bound to the project's creation time."""
    from app.db.session import get_sessionmaker
    from app.services.code import versions
    from app.services.settings_store import set_setting

    p = make_project("Reused", {"a.py": "1\n"})

    async def stale_row() -> None:
        async with get_sessionmaker()() as db:
            await set_setting(db, versions.HISTORY_KEY.format(p["id"]),
                              {"enabled": False, "project": f"{p['slug']}|2001-01-01T00:00:00+00:00"})
            await db.commit()

    run(stale_row())
    assert _setting(code_client, p["id"])["enabled"] is True
    assert _save(code_client, p["id"], "a.py", "2\n")["version_no"] is not None
