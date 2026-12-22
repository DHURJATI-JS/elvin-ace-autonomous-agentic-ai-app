"""Version history, the done=true failsafe, all-or-nothing multi-file writes, version pruning, diff/restore and
crash recovery from the write-ahead journal."""

from __future__ import annotations

import hashlib
import os

import pytest

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.services import file_ops
from app.services import workspace as ws
from tests.conftest import api_headers
from tests.test_files_support import (
    _integrity_safety_net,  # noqa: F401 - autouse pytest fixture
    check_integrity,
    create_text,
    get_row,
    png_bytes,
    run,
    uid,
    versions_of,
)


async def _save(file_id: int, text: str, *, done=True, author: str = "ai", note: str = "") -> object:
    async with get_sessionmaker()() as db:
        row = await db.get(file_ops.WorkspaceFile, file_id)
        return await file_ops.save_file(db, row, text.encode("utf-8"), done=done, author=author, note=note)


def test_every_save_is_a_version_and_restore_asks_nothing_destructive(auth_client):
    row = run(create_text(f"essay-{uid()}.txt", "line one\nline two\n"))
    run(_save(row.id, "line one\nline 2 changed\nline three\n", note="AI rewrite"))
    versions = run(versions_of(row.id))
    assert [(v.version_no, v.author) for v in versions] == [(1, "user"), (2, "ai")]
    assert versions[1].note == "AI rewrite" and all(v.blob_path for v in versions)
    h = api_headers(auth_client)
    listing = auth_client.get(f"/api/files/{row.id}/versions", headers=h).json()
    assert [v["version_no"] for v in listing["items"]] == [2, 1] and listing["items"][0]["current"] is True
    diff = auth_client.get(f"/api/files/{row.id}/versions/1/diff", headers=h).json()
    assert "-line two" in diff["diff"] and "+line 2 changed" in diff["diff"]
    blob = auth_client.get(f"/api/files/{row.id}/versions/1/download", headers=h)
    assert blob.content == b"line one\nline two\n" and "attachment" in blob.headers["content-disposition"]
    restored = auth_client.post(f"/api/files/{row.id}/versions/1/restore", headers=h)
    assert restored.status_code == 200 and restored.json()["version_count"] == 3
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "line one\nline two\n"
    assert run(versions_of(row.id))[-1].note == "Restored version 1"
    # restoring the content that is already current is refused (no pointless version)
    assert auth_client.post(f"/api/files/{row.id}/versions/1/restore", headers=h).status_code == 409


def test_version_blobs_are_encrypted_at_rest():
    row = run(create_text(f"secret-{uid()}.txt", "my private diary entry"))
    blob = ws.data_abs(run(versions_of(row.id))[0].blob_path)
    raw = blob.read_bytes()
    assert raw.startswith(b"ELV1") and b"private diary" not in raw


@pytest.mark.parametrize("done", [False, None, "true", 1, "yes"])
def test_write_without_done_true_is_refused_and_saves_nothing(done):
    row = run(create_text(f"failsafe-{uid()}.txt", "original"))
    with pytest.raises(file_ops.WriteRefused):
        run(_save(row.id, "half-finished AI output", done=done))
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "original"
    assert len(run(versions_of(row.id))) == 1
    fresh = run(get_row(row.id))
    assert fresh.sha256 == hashlib.sha256(b"original").hexdigest() and fresh.version_count == 1


def test_save_from_response_failsafe():
    row = run(create_text(f"resp-{uid()}.md", "# v1"))

    async def go(response):
        async with get_sessionmaker()() as db:
            current = await db.get(file_ops.WorkspaceFile, row.id)
            return await file_ops.save_from_response(db, current, response)

    with pytest.raises(file_ops.WriteRefused):
        run(go({"content": "# v2", "done": False}))
    with pytest.raises(file_ops.WriteRefused):
        run(go({"content": "# v2"}))
    assert run(go({"content": "# v2", "done": True})).version_count == 2
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "# v2"


def test_versions_are_pruned_to_the_limit(monkeypatch):
    monkeypatch.setitem(LIMITS, "versions_per_file", 3)
    row = run(create_text(f"pruned-{uid()}.txt", "v1"))
    first_blob = ws.data_abs(run(versions_of(row.id))[0].blob_path)
    for n in range(2, 6):
        run(_save(row.id, f"v{n}"))
    versions = run(versions_of(row.id))
    assert [v.version_no for v in versions] == [3, 4, 5]
    assert not first_blob.exists()
    assert run(get_row(row.id)).version_count == 5


def test_multi_file_write_is_all_or_nothing():
    a = run(create_text(f"multi-a-{uid()}.txt", "A1"))
    b = run(create_text(f"multi-b-{uid()}.txt", "B1"))

    async def write(plans):
        async with get_sessionmaker()() as db:
            return await file_ops.commit_writes(db, plans, done=True, author="ai")

    async def rows():
        async with get_sessionmaker()() as db:
            return await db.get(file_ops.WorkspaceFile, a.id), await db.get(file_ops.WorkspaceFile, b.id)

    ra, rb = run(rows())
    new_name = f"multi-new-{uid()}.png"
    # the third file is invalid (text in a .png) -> nothing at all is written
    plans = [file_ops.WritePlan(data=b"A2", file=ra), file_ops.WritePlan(data=b"B2", file=rb),
             file_ops.WritePlan(data=b"not an image", rel=f"images/{new_name}", origin="ai")]
    with pytest.raises(file_ops.ContentRefused):
        run(write(plans))
    assert ws.resolve(a.path).read_bytes() == b"A1" and ws.resolve(b.path).read_bytes() == b"B1"
    assert not (ws.root() / "images" / new_name).exists()
    assert len(run(versions_of(a.id))) == 1 and len(run(versions_of(b.id))) == 1
    # a valid set is written together
    ra, rb = run(rows())
    done = run(write([file_ops.WritePlan(data=b"A2", file=ra), file_ops.WritePlan(data=b"B2", file=rb),
                      file_ops.WritePlan(data=png_bytes(), rel=f"images/{new_name}", origin="ai")]))
    assert [r.version_count for r in done] == [2, 2, 1]
    assert ws.resolve(a.path).read_bytes() == b"A2" and ws.resolve(f"images/{new_name}").is_file()


def test_failure_while_swapping_files_rolls_everything_back(monkeypatch):
    a = run(create_text(f"swap-a-{uid()}.txt", "A1"))
    b = run(create_text(f"swap-b-{uid()}.txt", "B1"))
    original_install = file_ops._install
    calls = {"n": 0}

    async def flaky_install(db, journal, plan, op):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk unplugged")
        await original_install(db, journal, plan, op)

    monkeypatch.setattr(file_ops, "_install", flaky_install)

    async def write():
        async with get_sessionmaker()() as db:
            ra = await db.get(file_ops.WorkspaceFile, a.id)
            rb = await db.get(file_ops.WorkspaceFile, b.id)
            await file_ops.commit_writes(db, [file_ops.WritePlan(data=b"A2", file=ra),
                                              file_ops.WritePlan(data=b"B2", file=rb)], done=True)

    with pytest.raises(OSError):
        run(write())
    assert ws.resolve(a.path).read_bytes() == b"A1"  # the first file was swapped in, then put back
    assert ws.resolve(b.path).read_bytes() == b"B1"
    assert run(get_row(a.id)).sha256 == hashlib.sha256(b"A1").hexdigest()
    assert len(run(versions_of(a.id))) == 1 and len(run(versions_of(b.id))) == 1
    assert not list(ws.journal_root().glob("*.json"))
    leftovers = [p for p in ws.resolve(a.path).parent.iterdir() if p.name.startswith(".elvin-")]
    assert leftovers == []
    assert len(list((ws.versions_root() / str(a.id)).iterdir())) == 1  # the new version's blob was removed too


def _crash_mid_write(row, new: bytes) -> tuple[ws.Journal, object]:
    """Reproduce what a crash between 'swap files in' and 'database commit' leaves on disk."""
    target = ws.resolve(row.path)
    journal = ws.Journal(f"crash{uid()}")
    tmp = target.parent / journal.tmp_name(0)
    backup = target.parent / journal.bak_name(0)
    journal.ops = [{"kind": "write", "file_id": row.id, "created": False, "target": ws.data_rel(target),
                    "tmp": ws.data_rel(tmp), "backup": ws.data_rel(backup), "sha": hashlib.sha256(new).hexdigest(),
                    "blob": None, "ws_target": row.path}]
    journal.pid = 1  # the writer process is gone
    tmp.write_bytes(new)
    journal.state = "committing"
    journal.save()
    os.replace(target, backup)
    os.replace(tmp, target)
    return journal, target


def test_crash_before_commit_is_rolled_back_from_the_journal():
    row = run(create_text(f"crash-{uid()}.txt", "safe content"))
    journal, target = _crash_mid_write(row, b"torn half-written content")
    assert target.read_bytes() == b"torn half-written content"

    async def recover():
        async with get_sessionmaker()() as db:
            return await ws.recover_journals(db)

    run(recover())
    assert target.read_bytes() == b"safe content"
    assert not journal.path.exists()
    assert not any(p.name.startswith(".elvin-") for p in target.parent.iterdir())
    assert not run(check_integrity())["blocked"]


def test_crash_after_commit_is_rolled_forward_from_the_journal():
    row = run(create_text(f"crash2-{uid()}.txt", "old"))
    journal, target = _crash_mid_write(row, b"new committed content")

    async def commit_then_recover():
        async with get_sessionmaker()() as db:
            current = await db.get(file_ops.WorkspaceFile, row.id)
            current.sha256 = hashlib.sha256(b"new committed content").hexdigest()
            current.size = len(b"new committed content")
            await db.commit()
            await ws.recover_journals(db)

    run(commit_then_recover())
    assert target.read_bytes() == b"new committed content"
    assert not journal.path.exists()
    assert not any(p.name.startswith(".elvin-") for p in target.parent.iterdir())


def test_prepared_journal_only_cleans_temp_files():
    row = run(create_text(f"prep-{uid()}.txt", "keep me"))
    target = ws.resolve(row.path)
    journal = ws.Journal(f"prep{uid()}")
    tmp = target.parent / journal.tmp_name(0)
    tmp.write_bytes(b"partial")
    journal.ops = [{"kind": "write", "file_id": row.id, "created": False, "target": ws.data_rel(target),
                    "tmp": ws.data_rel(tmp), "backup": None, "sha": "0" * 64, "blob": None, "ws_target": row.path}]
    journal.pid = 1
    journal.save()
    report = run(check_integrity())  # the startup check recovers journals first
    assert not tmp.exists() and target.read_bytes() == b"keep me" and not journal.path.exists()
    assert not report["blocked"]


def test_live_journal_of_a_running_write_is_left_alone():
    journal = ws.Journal(f"live{uid()}").begin()  # owned by this (running) process
    try:
        async def recover():
            async with get_sessionmaker()() as db:
                await ws.recover_journals(db)

        run(recover())
        assert journal.path.exists()
    finally:
        journal.discard()


def test_text_edit_api_uses_optimistic_concurrency(auth_client):
    row = run(create_text(f"edit-{uid()}.md", "# Title\n"))
    h = api_headers(auth_client)
    text = auth_client.get(f"/api/files/{row.id}/text", headers=h).json()
    assert text["editable"] is True and text["text"] == "# Title\n"
    ok = auth_client.put(f"/api/files/{row.id}/text", json={"content": "# Title\nmore\n", "base_sha256": text["sha256"],
                                                            "note": "typo"}, headers=h)
    assert ok.status_code == 200 and ok.json()["version_count"] == 2
    stale = auth_client.put(f"/api/files/{row.id}/text", json={"content": "lost update", "base_sha256": text["sha256"]},
                            headers=h)
    assert stale.status_code == 409
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "# Title\nmore\n"
