"""Uploads: virus scan before anything is written (clean / infected / scanner down), category and project
placement, folder uploads with relative paths, executables and fake extensions refused, name collisions, size
limits, chat grants, pagination, live sync events and the auth requirement."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

from app.core.limits import LIMITS
from app.services import file_ops
from app.services import workspace as ws
from tests.conftest import api_headers
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    MALWARE_MARK,
    _integrity_safety_net,
    clam,
    get_row,
    pe_bytes,
    png_bytes,
    run,
    uid,
    upload,
    versions_of,
)


def test_clean_upload_is_scanned_filed_and_versioned(auth_client, clam):
    tag = uid()
    r = upload(auth_client, [(f"notes-{tag}.txt", b"hello workspace"), (f"photo-{tag}.png", png_bytes())])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rejected"] == []
    paths = {f["name"]: f for f in body["files"]}
    assert paths[f"notes-{tag}.txt"]["path"] == f"text/notes-{tag}.txt"
    assert paths[f"photo-{tag}.png"]["path"] == f"images/photo-{tag}.png"
    assert all(f["scan_status"] == "clean" for f in body["files"])
    assert clam.scans == 2
    for f in body["files"]:
        assert ws.resolve(f["path"]).is_file()
        row = run(get_row(f["id"]))
        assert row.sha256 and row.size == f["size"] and row.origin == "upload"
        versions = run(versions_of(f["id"]))
        assert [v.version_no for v in versions] == [1] and versions[0].blob_path


def test_infected_upload_is_refused_recorded_and_notified(auth_client, clam):
    name = f"invoice-{uid()}.txt"
    r = upload(auth_client, [(name, b"looks harmless " + MALWARE_MARK)])
    body = r.json()
    assert body["files"] == []
    assert "Malware detected (Elvin.Test.Malware)" in body["rejected"][0]["reason"]
    assert not (ws.root() / "text" / name).exists()
    h = api_headers(auth_client)
    records = auth_client.get("/api/files/quarantine", headers=h).json()["items"]
    record = next(i for i in records if i["name"] == name)
    assert record["signature"] == "Elvin.Test.Malware" and record["kept_copy"] is False
    notes = auth_client.get("/api/notifications?limit=10", headers=h).json()["items"]
    assert any(n["title"] == "Malware blocked" and name in n["body"] for n in notes)
    # deleting the record (the page asks first) removes it
    assert auth_client.delete(f"/api/files/quarantine/{record['id']}", headers=h).status_code == 200
    assert all(i["id"] != record["id"] for i in auth_client.get("/api/files/quarantine", headers=h).json()["items"])


def test_scanner_down_fails_closed(auth_client, clam):
    clam.mode = "down"
    name = f"report-{uid()}.txt"
    body = upload(auth_client, [(name, b"quarterly numbers")]).json()
    assert body["files"] == []
    assert "unavailable" in body["rejected"][0]["reason"]
    assert not (ws.root() / "text" / name).exists()


def test_scanner_down_is_not_retried_for_every_file(auth_client, clam):
    clam.mode = "down"
    tag = uid()
    body = upload(auth_client, [(f"many-{tag}-{i}.txt", b"x") for i in range(12)]).json()
    assert body["files"] == [] and len(body["rejected"]) == 12
    assert all("unavailable" in r["reason"] for r in body["rejected"])
    assert clam.scans <= file_ops.SCAN_CONCURRENCY  # one outage, not one connect timeout per file


def test_scanner_down_with_fail_open_accepts_unscanned(auth_client, clam, monkeypatch):
    from app.core.config import get_settings

    clam.mode = "down"
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", True)
    body = upload(auth_client, [(f"open-{uid()}.txt", b"ok")]).json()
    assert body["files"][0]["scan_status"] == "unscanned"


def test_folder_upload_keeps_structure_inside_category_folders(auth_client, clam):
    repo = f"repo-{uid()}"
    files = [(f"{repo}/src/app.py", b"print('hi')\n"), (f"{repo}/README.md", b"# Repo\n"),
             (f"{repo}/assets/logo.png", png_bytes()), (f"{repo}/data/table.csv", b"a,b\n1,2\n"),
             (f"{repo}/../../escape.txt", b"nope")]
    body = upload(auth_client, files, batch="folder-batch-1").json()
    got = {f["rel_path"]: f["path"] for f in body["files"]}
    assert got[f"{repo}/src/app.py"] == f"code/{repo}/src/app.py"
    assert got[f"{repo}/README.md"] == f"documents/{repo}/README.md"
    assert got[f"{repo}/assets/logo.png"] == f"images/{repo}/assets/logo.png"
    assert got[f"{repo}/data/table.csv"] == f"spreadsheets/{repo}/data/table.csv"
    # ".." components never escape: the file lands safely inside the workspace
    assert got[f"{repo}/escape.txt"] == f"text/{repo}/escape.txt"
    assert {run(get_row(f["id"])).meta["batch"] for f in body["files"]} == {"folder-batch-1"}


def test_project_upload_goes_to_project_folder(auth_client, clam):
    h = api_headers(auth_client)
    project = auth_client.post("/api/projects", json={"name": f"Trip {uid()}"}, headers=h).json()
    body = upload(auth_client, [("plan/day1.md", b"# Day 1"), ("map.png", png_bytes())],
                  project_id=project["id"]).json()
    assert sorted(f["path"] for f in body["files"]) == sorted([f"projects/{project['slug']}/plan/day1.md",
                                                              f"projects/{project['slug']}/map.png"])
    assert all(run(get_row(f["id"])).project_id == project["id"] for f in body["files"])
    # a chat inside the project also routes its attachments there, and grants them to that chat
    chat = auth_client.post("/api/chats", json={"title": "trip chat", "project_id": project["id"]}, headers=h).json()
    body = upload(auth_client, [("budget.csv", b"item,cost\nhotel,100\n")], chat_id=chat["id"]).json()
    assert body["files"][0]["path"] == f"projects/{project['slug']}/budget.csv"

    async def granted() -> bool:
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            return await file_ops.is_granted(db, chat["id"], body["files"][0]["id"])

    assert run(granted())


def test_upload_into_a_subfolder(auth_client, clam):
    sub = f"images/holiday-{uid()}"
    body = upload(auth_client, [("beach.png", png_bytes()), ("notes.txt", b"sunny")], folder=sub).json()
    got = {f["name"]: f["path"] for f in body["files"]}
    assert got["beach.png"] == f"{sub}/beach.png"
    assert got["notes.txt"] == "text/notes.txt" or got["notes.txt"].startswith("text/notes")


def test_executables_and_fake_extensions_are_refused(auth_client, clam):
    tag = uid()
    body = upload(auth_client, [(f"setup-{tag}.exe", pe_bytes()), (f"cat-{tag}.png", pe_bytes()),
                                (f"fake-{tag}.png", b"I am text"), (f"evil-{tag}.docm", b"PK\x03\x04xx")]).json()
    assert body["files"] == []
    reasons = {r["name"]: r["reason"] for r in body["rejected"]}
    assert "not allowed" in reasons[f"setup-{tag}.exe"]
    assert "program" in reasons[f"cat-{tag}.png"]
    assert "does not match" in reasons[f"fake-{tag}.png"]
    assert "not allowed" in reasons[f"evil-{tag}.docm"]
    assert clam.scans == 0  # refused before anything was scanned or written


def test_name_collisions_get_numbered(auth_client, clam):
    name = f"same-{uid()}.txt"
    first = upload(auth_client, [(name, b"one")]).json()["files"][0]
    second = upload(auth_client, [(name, b"two")]).json()["files"][0]
    stem = name[:-4]
    assert first["path"] == f"text/{name}"
    assert second["path"] == f"text/{stem} (2).txt"
    assert ws.resolve(second["path"]).read_bytes() == b"two"


def test_size_limit(auth_client, clam, monkeypatch):
    monkeypatch.setitem(LIMITS, "file_mb", 1)
    body = upload(auth_client, [(f"big-{uid()}.txt", b"a" * (1024 * 1024 + 10))]).json()
    assert body["files"] == [] and "Larger than 1 MB" in body["rejected"][0]["reason"]


def test_listing_pagination_tree_and_sync(auth_client, clam, monkeypatch):
    events = []

    async def record(user_id, entity, action, ident=None, data=None):
        events.append((entity, action))

    monkeypatch.setattr(file_ops, "sync", record)
    folder = f"pag-{uid()}"
    upload(auth_client, [(f"{folder}/{i}.txt", f"file {i}".encode()) for i in range(5)])
    assert ("file", "bulk") in events
    h = api_headers(auth_client)
    page1 = auth_client.get(f"/api/files?folder=text/{folder}&limit=2&sort=name&order=asc", headers=h).json()
    assert [i["name"] for i in page1["items"]] == ["0.txt", "1.txt"] and page1["next_offset"] == 2
    assert page1["total"] == 5
    page3 = auth_client.get(f"/api/files?folder=text/{folder}&limit=2&offset=4", headers=h).json()
    assert len(page3["items"]) == 1 and page3["next_offset"] is None
    tree = auth_client.get("/api/files/tree", headers=h).json()
    assert next(f for f in tree["folders"] if f["key"] == "text")["count"] >= 5
    subs = auth_client.get("/api/files/folders?folder=text", headers=h).json()
    assert any(s["name"] == folder and s["count"] == 5 for s in subs["subfolders"])
    usage = auth_client.get("/api/files/usage", headers=h).json()
    assert usage["files"] >= 5 and usage["disk"]["free"] > 0


def test_upload_requires_login(client):
    assert client.get("/api/files", headers={"Accept": "application/json"}).status_code == 401
    r = client.get("/files", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (302, 303) and "/auth/login" in r.headers["location"]


def test_upload_without_files_is_rejected(auth_client):
    r = auth_client.post("/api/files/upload", data={"chat_id": "1"}, headers=api_headers(auth_client))
    assert r.status_code == 400
