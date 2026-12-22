"""Startup integrity check + /integrity gate: moved, missing, changed and unknown files are detected, every page is
locked until the user decides, and rearranging (or accepting / moving out) repairs the workspace and opens the gate."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

import os

from fastapi.testclient import TestClient

from app.core.access import INTEGRITY
from app.services import file_ops
from app.services import workspace as ws
from tests.conftest import api_headers, login
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    MALWARE_MARK,
    _integrity_safety_net,
    check_integrity,
    clam,
    create_text,
    get_row,
    pdf_bytes,
    pe_bytes,
    png_bytes,
    resolve_integrity,
    run,
    uid,
    upload,
    versions_of,
)


def test_moved_file_locks_the_app_until_rearranged(auth_client, clam):
    f = upload(auth_client, [(f"photo-{uid()}.png", png_bytes())]).json()["files"][0]
    src = ws.resolve(f["path"])
    dst = ws.root() / "documents" / src.name
    os.replace(src, dst)
    h = api_headers(auth_client)
    check = auth_client.post("/api/integrity/recheck", headers=h).json()
    assert check["blocked"] is True and INTEGRITY["blocked"] is True
    item = next(m for m in check["report"]["moved"] if m["file_id"] == f["id"])
    assert item["from"] == f["path"] and item["to"] == f"documents/{src.name}" and item["accept_ok"] is False
    # the gate: every page leads to the dialog, changes are refused, the dialog itself stays usable
    page = auth_client.get("/files", headers={"accept": "text/html"}, follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/integrity"
    assert auth_client.get("/chat", headers={"accept": "text/html"}, follow_redirects=False).headers["location"] \
        == "/integrity"
    assert auth_client.post("/api/chats", json={"title": "x"}, headers=h).status_code == 423
    assert upload(auth_client, [("late.txt", b"x")]).status_code == 423
    integrity_page = auth_client.get("/integrity", headers={"accept": "text/html"})
    assert integrity_page.status_code == 200 and "integrity.js" in integrity_page.text
    assert auth_client.get("/api/integrity", headers=h).json()["report"]["counts"]["moved"] >= 1
    # "Rearrange files to their folders"
    res = auth_client.post("/api/integrity/resolve", json={"mode": "rearrange"}, headers=h).json()
    assert res["blocked"] is False and INTEGRITY["blocked"] is False
    assert any(r["kind"] == "moved" and r["status"] == "done" for r in res["results"])
    assert src.is_file() and not dst.exists()
    assert auth_client.get("/files", headers={"accept": "text/html"}).status_code == 200
    assert auth_client.post("/api/chats", json={"title": "after"}, headers=h).status_code == 200


def test_accept_keeps_a_valid_new_location(auth_client, clam):
    f = upload(auth_client, [(f"pic-{uid()}.png", png_bytes())]).json()["files"][0]
    sub = f"images/album-{uid()}"
    (ws.root() / sub).mkdir(parents=True)
    os.replace(ws.resolve(f["path"]), ws.root() / sub / f["name"])
    assert run(check_integrity())["blocked"]
    res = run(resolve_integrity(mode="accept"))
    assert not res["blocked"]
    assert run(get_row(f["id"])).path == f"{sub}/{f['name']}"


def test_accept_still_files_a_wrong_kind_of_folder(auth_client, clam):
    f = upload(auth_client, [(f"wrong-{uid()}.png", png_bytes())]).json()["files"][0]
    os.replace(ws.resolve(f["path"]), ws.root() / "text" / f["name"])
    run(check_integrity())
    res = run(resolve_integrity(mode="accept"))
    assert not res["blocked"]
    assert run(get_row(f["id"])).path == f"images/{f['name']}"
    assert ws.resolve(f"images/{f['name']}").is_file()


def test_missing_file_is_restored_from_its_history():
    row = run(create_text(f"precious-{uid()}.txt", "irreplaceable notes"))
    ws.resolve(row.path).unlink()
    report = run(check_integrity())
    item = next(m for m in report["missing"] if m["file_id"] == row.id)
    assert report["blocked"] and item["restorable"] is True
    res = run(resolve_integrity(mode="rearrange"))
    assert not res["blocked"]
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "irreplaceable notes"


def test_missing_file_without_a_copy_goes_to_the_recycle_bin(monkeypatch):
    monkeypatch.setattr(file_ops, "VERSION_BLOB_MAX_BYTES", 0)  # no version copies kept
    row = run(create_text(f"nocopy-{uid()}.txt", "gone for good"))
    ws.resolve(row.path).unlink()
    report = run(check_integrity())
    assert next(m for m in report["missing"] if m["file_id"] == row.id)["restorable"] is False
    res = run(resolve_integrity(mode="rearrange"))
    assert not res["blocked"]
    fresh = run(get_row(row.id))
    assert fresh.deleted and fresh.meta.get("lost") and fresh.meta.get("original_path") == row.path


def test_changed_outside_the_app_keep_or_revert(clam):
    keep = run(create_text(f"keep-{uid()}.txt", "draft one"))
    revert = run(create_text(f"revert-{uid()}.txt", "the good version"))
    ws.resolve(keep.path).write_text("edited in another editor - longer now", encoding="utf-8")
    report = run(check_integrity())
    assert keep.id in {c["file_id"] for c in report["changed"]}
    res = run(resolve_integrity(mode="custom", choices={"changed": "keep"}))
    assert not res["blocked"]
    versions = run(versions_of(keep.id))
    assert versions[-1].author == "system" and "outside" in versions[-1].note
    assert run(get_row(keep.id)).size == len("edited in another editor - longer now")
    assert ws.resolve(keep.path).read_text(encoding="utf-8") == "edited in another editor - longer now"
    # another outside change, this time put back to the last saved version
    ws.resolve(revert.path).write_text("vandalised!!!!!!!!!!!!!!!!!!!", encoding="utf-8")
    report = run(check_integrity())
    item = next(c for c in report["changed"] if c["file_id"] == revert.id)
    assert item["revertable"] is True
    res = run(resolve_integrity(mode="custom", choices={"changed": "revert"}))
    assert not res["blocked"]
    assert ws.resolve(revert.path).read_text(encoding="utf-8") == "the good version"
    assert len(run(versions_of(revert.id))) == 1  # reverting adds no version


def test_unknown_files_are_scanned_added_and_filed(clam):
    tag = uid()
    misplaced = ws.root() / "images" / f"note-{tag}.txt"
    in_place = ws.root() / "text" / f"ok-{tag}.txt"
    misplaced.write_text("dropped into the wrong folder by hand", encoding="utf-8")
    in_place.write_text("dropped by hand", encoding="utf-8")
    report = run(check_integrity())
    unknown = {u["path"]: u for u in report["unknown"]}
    assert unknown[f"images/note-{tag}.txt"]["in_place_ok"] is False
    assert unknown[f"text/ok-{tag}.txt"]["in_place_ok"] is True
    scans_before = clam.scans
    res = run(resolve_integrity(mode="rearrange"))
    assert not res["blocked"] and clam.scans >= scans_before + 2
    assert not misplaced.exists() and (ws.root() / "text" / f"note-{tag}.txt").is_file() and in_place.is_file()


def test_unknown_program_and_infected_files_are_moved_out(clam):
    tag = uid()
    program = ws.root() / "other" / f"tool-{tag}.bin"
    infected = ws.root() / "text" / f"evil-{tag}.txt"
    program.write_bytes(pe_bytes())
    infected.write_bytes(b"hello " + MALWARE_MARK)
    run(check_integrity())
    res = run(resolve_integrity(mode="rearrange"))
    assert not res["blocked"]
    assert not program.exists() and not infected.exists()

    async def records():
        from sqlalchemy import select

        from app.db.session import get_sessionmaker
        from app.models.files import WorkspaceFile

        async with get_sessionmaker()() as db:
            return list((await db.execute(select(WorkspaceFile).where(
                WorkspaceFile.scan_status == "quarantined", WorkspaceFile.name.in_([program.name, infected.name]))))
                .scalars())

    found = {r.name: r for r in run(records())}
    assert "program" in (found[program.name].meta.get("reason") or "")
    assert found[infected.name].meta["signature"] == "Elvin.Test.Malware"
    kept = ws.data_abs(found[infected.name].trash_path)
    assert kept.is_file() and MALWARE_MARK not in kept.read_bytes()  # neutralised: encrypted copy


def test_scanner_down_keeps_the_app_locked_until_files_are_moved_out(clam):
    clam.mode = "down"
    stray = ws.root() / "text" / f"stray-{uid()}.txt"
    stray.write_text("unscannable right now", encoding="utf-8")
    assert run(check_integrity())["blocked"]
    res = run(resolve_integrity(mode="rearrange"))
    assert res["blocked"] and any(r["status"] == "error" and "unavailable" in r["message"] for r in res["results"])
    res = run(resolve_integrity(mode="custom", choices={"unknown": "quarantine"}))
    assert not res["blocked"] and not stray.exists()
    assert list(ws.quarantine_root().glob(f"*/{stray.name}"))


def test_app_folder_files_wait_for_the_scanner_without_blocking(clam):
    clam.mode = "down"
    names = [f"shot-{uid()}-{i}.png" for i in range(3)]
    for name in names:
        (ws.root() / "screenshots" / name).write_bytes(png_bytes())
    report = run(check_integrity())
    assert not report["blocked"] and clam.scans == 1  # pending, not blocking; the outage is detected once
    assert {m["path"] for m in report["managed"]} >= {f"screenshots/{n}" for n in names}
    clam.mode = "ok"
    report = run(check_integrity())
    assert not report["managed"] and all((ws.root() / "screenshots" / n).is_file() for n in names)


def test_files_in_app_folders_are_registered_automatically(clam):
    download = ws.root() / "downloads" / f"invoice-{uid()}.pdf"
    download.write_bytes(pdf_bytes("Invoice 42"))
    report = run(check_integrity())
    assert not report["blocked"]
    assert any(a["path"] == f"downloads/{download.name}" and a["status"] == "registered" for a in report["auto"])

    async def row_for():
        from sqlalchemy import select

        from app.db.session import get_sessionmaker
        from app.models.files import WorkspaceFile

        async with get_sessionmaker()() as db:
            return (await db.execute(select(WorkspaceFile).where(
                WorkspaceFile.path == f"downloads/{download.name}"))).scalar_one()

    row = run(row_for())
    assert row.origin == "generated" and row.scan_status == "clean"


def test_a_fresh_start_detects_changes_made_while_the_app_was_off(app):
    row = run(create_text(f"boot-{uid()}.txt", "start me"))
    path = ws.resolve(row.path)
    elsewhere = ws.root() / "documents" / path.name
    os.replace(path, elsewhere)
    with TestClient(app, base_url="http://testserver") as fresh:
        assert INTEGRITY["blocked"] is True  # set by the startup check in the lifespan
        login(fresh)
        r = fresh.get("/chat", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/integrity"
        res = fresh.post("/api/integrity/resolve", json={"mode": "rearrange"}, headers=api_headers(fresh)).json()
        assert res["blocked"] is False
    assert path.is_file() and not elsewhere.exists()


def test_registered_files_inside_skipped_folders_never_lock_the_app():
    """The integrity walk never enters .git / node_modules / venv...: rows registered there earlier must not be
    reported as missing (which locked the whole app behind /integrity)."""
    from sqlalchemy import update

    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    row = run(create_text(f"hook-{uid()}.txt", "a git hook"))
    hidden = f"projects/demo-{uid()}/.git/hooks/{row.name}"

    async def move_row():
        async with get_sessionmaker()() as db:
            await db.execute(update(WorkspaceFile).where(WorkspaceFile.id == row.id).values(path=hidden))
            await db.commit()

    run(move_row())
    ws.resolve(row.path).unlink()  # the only copy of the file is gone, and the row points into .git
    report = run(check_integrity())
    assert all(m["file_id"] != row.id for m in report["missing"])
    assert ws.in_skipped_dir(hidden) and not ws.in_skipped_dir("projects/demo/src/git_helpers.py")
