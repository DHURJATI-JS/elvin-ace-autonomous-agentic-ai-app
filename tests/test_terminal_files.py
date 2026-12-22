"""Terminal file commands (NEURONYX nyxsh parity), sandboxed to the workspace: ls, cd, pwd, cat, rm (approval ->
recycle bin, never a permanent delete), trash, restore - and no path can leave ~ (data/workspace)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from tests.conftest import api_headers, drain_jobs, login


def run(client, command: str) -> dict:
    r = client.post("/api/terminal/exec", json={"command": command}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def text(res: dict) -> str:
    return "\n".join(res["lines"])


def db_call(fn):
    from app.db.session import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as db:
            return await fn(db)

    return asyncio.run(go())


def create_text(name: str, body: str, folder: str = "text"):
    from app.services import file_ops

    async def go(db):
        return await file_ops.create_file(db, name=name, data=body.encode("utf-8"), done=True, folder=folder,
                                          origin="user", author="user")

    return db_call(go)


def file_row(file_id: int):
    from app.models.files import WorkspaceFile

    return db_call(lambda db: db.get(WorkspaceFile, file_id))


@pytest.fixture
def folder() -> Iterator[str]:
    """A unique folder text/tt-<id>/ inside the workspace (removed again afterwards)."""
    from app.services import workspace as ws

    name = f"tt-{uuid.uuid4().hex[:8]}"
    rel = f"text/{name}"
    path = ws.root() / "text" / name
    path.mkdir(parents=True, exist_ok=True)
    yield rel
    drain_jobs()  # the search-index jobs of created files

    async def forget(db):  # through the file service, so the next startup integrity check finds nothing missing
        from app.models.files import WorkspaceFile
        from app.services import file_ops

        rows = (await db.execute(select(WorkspaceFile))).scalars().all()
        mine = [r for r in rows if r.path.startswith(rel + "/")
                or str((r.meta or {}).get("original_path") or "").startswith(rel + "/")]
        for r in mine:
            if not r.deleted:
                await file_ops.trash_file(db, r)
        if mine:
            await file_ops.purge(db, ids=[r.id for r in mine])

    db_call(forget)
    shutil.rmtree(path, ignore_errors=True)
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False


@pytest.fixture
def no_processes(monkeypatch):
    calls: list = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError("the terminal must never start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    return calls


def test_ls_cd_pwd_stay_inside_the_workspace(auth_client, folder, no_processes):
    row = create_text("hello-qz31.txt", "hello world\n", folder=folder)
    root = text(run(auth_client, "ls"))
    assert root.startswith("~:") and "text/" in root and "documents/" in root
    moved = run(auth_client, f"cd {folder}")
    assert moved["ok"] and moved["client"] == {"cwd": f"~/{folder}"} and moved["lines"] == []
    assert text(run(auth_client, "pwd")).startswith(f"~/{folder}")
    assert auth_client.get("/api/terminal/cwd").json() == {"cwd": f"~/{folder}", "rel": folder}
    listing = text(run(auth_client, "ls"))
    assert row.name in listing and "1 file(s)" in listing
    assert row.name in text(run(auth_client, "dir"))  # alias
    assert run(auth_client, "cd ..")["client"] == {"cwd": "~/text"}
    assert run(auth_client, "cd ~")["client"] == {"cwd": "~"}
    # Nothing outside ~ can be named: "..", drive letters, UNC paths, variables.
    for line in ("cd ..", "ls ../..", "cd ../../..", "ls C:\\Windows", "cd \\\\server\\share", "cat $HOME/.ssh/id_rsa",
                 "ls %APPDATA%", "cat C:/Windows/win.ini"):
        res = run(auth_client, line)
        assert res["ok"] is False and ("cannot go above ~" in text(res)
                                       or "never runs operating-system commands" in text(res)), line
    # An absolute path is the workspace's: /etc/passwd is looked up inside ~ (and is not there).
    res = run(auth_client, "cat /etc/passwd")
    assert res["ok"] is False and "~/etc/passwd: no such file" in text(res)
    assert run(auth_client, "cd no-such-folder-qz31")["ok"] is False
    assert no_processes == []


def test_cwd_is_per_login(auth_client, folder, client):
    assert run(auth_client, f"cd {folder}")["ok"]
    from fastapi.testclient import TestClient

    with TestClient(client.app, base_url="http://testserver") as other:
        login(other)
        assert other.get("/api/terminal/cwd").json()["cwd"] == "~"
        assert text(run(other, "pwd")).startswith("~\n") or text(run(other, "pwd")).startswith("~(")
    assert auth_client.get("/api/terminal/cwd").json()["cwd"] == f"~/{folder}"
    run(auth_client, "cd ~")


def test_cat_prints_text_and_refuses_what_is_not_text(auth_client, folder):
    from app.services import workspace as ws

    create_text("poem-qz32.txt", "roses are red\r\nviolets are blue\n", folder=folder)
    res = run(auth_client, f"cat {folder}/poem-qz32.txt")
    assert res["ok"] and res["lines"] == ["roses are red", "violets are blue"]
    assert run(auth_client, f"type {folder}/poem-qz32.txt")["lines"] == res["lines"]  # alias
    base = ws.root() / folder
    (base / "blob-qz32.txt").write_bytes(b"\x00\x01\x02binary")
    (base / "big-qz32.txt").write_bytes(b"x" * (70 * 1024))
    (base / "doc-qz32.docx").write_bytes(b"PK\x03\x04 not really")
    assert "not a text file" in text(run(auth_client, f"cat {folder}/blob-qz32.txt"))
    assert "up to 64 KB" in text(run(auth_client, f"cat {folder}/big-qz32.txt"))
    assert "office document" in text(run(auth_client, f"cat {folder}/doc-qz32.docx"))
    assert "is a folder" in text(run(auth_client, f"cat {folder}"))
    assert run(auth_client, "cat")["ok"] is False
    for name in ("blob-qz32.txt", "big-qz32.txt", "doc-qz32.docx"):
        (base / name).unlink()


def test_rm_asks_for_approval_and_only_moves_to_the_recycle_bin(auth_client, folder):
    from app.models.approvals import Approval
    from app.services import workspace as ws

    a = create_text("a-qz33.txt", "first", folder=folder)
    b = create_text("b-qz33.txt", "second", folder=folder)
    dry = run(auth_client, f"rm -n {folder}/a-qz33.txt")
    assert dry["ok"] and "dry run" in text(dry) and "approval #" not in text(dry)
    res = run(auth_client, f"rm {folder}/a-qz33.txt {folder}/b-qz33.txt")
    assert res["ok"] and "rm will move 2 file(s)" in text(res) and "nothing is erased" in text(res)
    assert f"~/{a.path}" in text(res) and f"~/{b.path}" in text(res)
    approval_id = int(text(res).split("approval #")[1].split()[0])
    appr = db_call(lambda db: db.get(Approval, approval_id))
    assert appr.kind == "terminal.rm" and appr.status == "pending" and appr.requires_password is False
    assert "a-qz33" not in appr.title  # titles are not encrypted: no file names in them
    assert len(appr.preview["items"]) == 2
    assert (ws.root() / a.path).is_file() and not file_row(a.id).deleted  # nothing happened yet
    r = auth_client.post(f"/api/approvals/{approval_id}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    assert r.json()["result"] == {"ok": True, "moved": 2, "failed": 0}
    gone = file_row(a.id)
    assert gone.deleted and gone.trash_path and not (ws.root() / a.path).exists()
    assert (ws.trash_root() / gone.trash_path).is_file()  # in the recycle bin, not erased
    listing = text(run(auth_client, "trash"))
    assert f"#{a.id}" in listing and "a-qz33.txt" in listing
    back = run(auth_client, f"restore {a.id}")
    assert back["ok"] and "restored" in text(back)
    assert not file_row(a.id).deleted and (ws.root() / file_row(a.id).path).is_file()
    assert run(auth_client, f"restore {a.id}")["ok"] is False  # no longer in the bin
    run(auth_client, f"restore {b.id}")


def test_rm_folders_need_r_and_declining_changes_nothing(auth_client, folder):
    c = create_text("c-qz34.txt", "third", folder=folder)
    res = run(auth_client, f"rm {folder}")
    assert res["ok"] is False and "use `rm -r" in text(res)
    res = run(auth_client, f"rm -r {folder}")
    assert res["ok"] and "rm will move 1 file(s)" in text(res)
    approval_id = int(text(res).split("approval #")[1].split()[0])
    r = auth_client.post(f"/api/approvals/{approval_id}", json={"approve": False}, headers=api_headers(auth_client))
    assert r.json()["status"] == "declined"
    assert not file_row(c.id).deleted


def test_rm_reports_a_failed_file_scrubbed_and_moves_the_rest(auth_client, folder, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.services import activity, file_ops

    lines: list[str] = []
    original_emit = activity.emit_user

    async def capture(user_id, event, data):
        if event == "terminal" and data.get("source") == "terminal":
            lines.append(data["message"])
        await original_emit(user_id, event, data)

    monkeypatch.setattr(activity, "emit_user", capture)
    ok = create_text("ok-qz36.txt", "fine", folder=folder)
    stuck = create_text("stuck-qz36.txt", "busy", folder=folder)
    real_trash = file_ops.trash_file

    async def flaky(db, row, **kwargs):
        if row.id == stuck.id:
            raise OperationalError("[SQL: UPDATE workspace_files SET path=?]", {"p": "enc1:QUJD"},
                                   Exception("database is locked"))
        return await real_trash(db, row, **kwargs)

    monkeypatch.setattr(file_ops, "trash_file", flaky)
    res = run(auth_client, f"rm {folder}/ok-qz36.txt {folder}/stuck-qz36.txt")
    approval_id = int(text(res).split("approval #")[1].split()[0])
    r = auth_client.post(f"/api/approvals/{approval_id}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.json()["result"] == {"ok": False, "moved": 1, "failed": 1}
    assert file_row(ok.id).deleted and not file_row(stuck.id).deleted
    problem = next(line for line in lines if "not moved" in line)
    assert "stuck-qz36.txt" in problem and "database is locked" in problem
    assert not any(bad in problem for bad in ("[SQL", "UPDATE workspace_files", "enc1:"))
    monkeypatch.setattr(file_ops, "trash_file", real_trash)
    run(auth_client, f"restore {ok.id}")


def test_rm_refusals(auth_client, folder):
    for line, needle in (("rm -rf /", "never runs operating-system commands"),
                         ("rm ~", "never runs operating-system commands"),
                         ("rm ../../x", "cannot go above ~"),
                         ("del /s /q C:\\*", "never runs operating-system commands"),
                         (f"rm -P {folder}/x.txt", "permanent deletion is not possible"),
                         ("rm", "usage: rm"),
                         (f"rm {folder}/missing-qz35.txt", "no such file")):
        res = run(auth_client, line)
        assert res["ok"] is False and needle in text(res), (line, res)

    async def pending(db):
        from app.models.approvals import Approval

        return (await db.execute(select(Approval).where(Approval.kind == "terminal.rm",
                                                        Approval.status == "pending"))).scalars().all()

    assert db_call(pending) == []  # none of these asked for anything
