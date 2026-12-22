"""Folder-aware "New ..." of the Files page (right-click menus): the folder rules the menus are built from
(``file_ops.folder_rules``, embedded in /api/files/tree and /api/files/folders), office files created in a folder
(``folder`` of POST /api/office/files - a sheet in documents/ is refused, in a project folder it is fine), text
files, new / renamed / deleted folders and copies (Duplicate, Paste after Copy)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.services import file_ops
from app.services import workspace as ws
from tests.conftest import api_headers
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    _integrity_safety_net,
    check_integrity,
    get_row,
    png_bytes,
    run,
    uid,
    upload,
)


def _queued_index_jobs() -> set[str]:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.jobs import Job

    async def ids() -> set[str]:
        async with get_sessionmaker()() as db:
            return set((await db.execute(select(Job.id).where(Job.status == "queued", Job.kind == "files.index")))
                       .scalars())

    return run(ids())


@pytest.fixture(autouse=True)
def _index_what_we_created(request: pytest.FixtureRequest) -> Iterator[None]:
    """Tests run without queue workers: the search-index jobs of the files made here are run at the end of each test
    (while its app is still up), so a later test that drains a few jobs (tests/test_files_search.py) is not left
    behind a queue of ours."""
    if "auth_client" not in request.fixturenames:
        yield
        return
    request.getfixturevalue("auth_client")  # set up before (so torn down after) this fixture
    before = _queued_index_jobs()
    yield
    leftover = _queued_index_jobs() - before
    if not leftover:
        return
    from app.services import queue
    from app.services.bg import wait_all

    async def drain() -> None:
        for job_id in sorted(leftover):
            job = await queue._claim(job_id, "test-worker")
            if job is not None:
                await queue.run_job(job, "test-worker")
                await wait_all()

    run(drain())


def _office(client, kind: str, title: str, **extra):
    return client.post("/api/office/files", json={"kind": kind, "title": title, **extra}, headers=api_headers(client))


def _project(client) -> dict:
    r = client.post("/api/projects", json={"name": f"Menus {uid()}"}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------------------------------ the rules
@pytest.mark.parametrize(("folder", "expected"), [
    ("documents", ["doc", "markdown"]),
    ("documents/reports/2026", ["doc", "markdown"]),
    ("spreadsheets", ["sheet"]),
    ("presentations", ["slides"]),
    ("music", ["music"]),
    ("images", ["image"]),
    ("code", ["code"]),
    ("text", ["text"]),
    ("pdfs", []),
    ("videos", []),
    ("downloads", []),
    ("screenshots/old", []),
    ("projects", []),
])
def test_new_kinds_follow_the_category_folders(folder, expected):
    assert file_ops.folder_rules(folder)["new"] == expected


def test_root_and_project_folders_offer_everything():
    every = list(file_ops.NEW_KINDS)
    assert file_ops.folder_rules("")["new"] == every
    assert file_ops.folder_rules("projects/kyoto")["new"] == every
    assert file_ops.folder_rules("projects/kyoto/drafts")["new"] == every
    assert file_ops.folder_rules("projects/kyoto")["accepts"] == "*"
    assert file_ops.folder_rules("documents")["accepts"] == ["documents"]


def test_folder_actions_and_their_reasons():
    root = file_ops.folder_rules("")
    assert root["kind"] == "root" and not root["new_folder"] and "category folders" in root["why"]["new_folder"]
    docs = file_ops.folder_rules("documents")
    assert docs["new_folder"] and docs["upload"] and not docs["rename"] and not docs["delete"]
    assert "Top-level" in docs["why"]["rename"]
    sub = file_ops.folder_rules("documents/reports")
    assert sub["kind"] == "category-sub" and sub["rename"] and sub["delete"] and sub["new_folder"]
    project = file_ops.folder_rules("projects/kyoto")
    assert project["new_folder"] and not project["delete"] and "Projects page" in project["why"]["delete"]
    app_folder = file_ops.folder_rules("downloads")
    assert app_folder["upload"] and not app_folder["new_folder"] and app_folder["new"] == []
    assert "App folders" in app_folder["why"]["new"]
    with pytest.raises(ws.PathRejected):
        file_ops.folder_rules("../outside")


def test_rules_reach_the_page(auth_client):
    h = api_headers(auth_client)
    tree = auth_client.get("/api/files/tree", headers=h).json()
    by_key = {f["key"]: f for f in tree["folders"]}
    assert by_key["documents"]["rules"]["new"] == ["doc", "markdown"]
    assert by_key["music"]["rules"]["new"] == ["music"]
    assert tree["root"]["new"] == list(file_ops.NEW_KINDS)
    rules = auth_client.get("/api/files/folder-rules?folder=spreadsheets", headers=h).json()
    assert rules["new"] == ["sheet"]
    assert auth_client.get("/api/files/folder-rules?folder=..%2Fx", headers=h).status_code == 400


# ------------------------------------------------------------------------------------------------ office files
def test_new_document_in_documents_and_a_sub_folder(auth_client):
    title = f"Minutes {uid()}"
    r = _office(auth_client, "doc", title, folder="documents")
    assert r.status_code == 200, r.text
    assert r.json()["path"] == f"documents/{title}.edoc" and r.json()["url"].startswith("/office/doc/")
    sub = _office(auth_client, "doc", title, folder="documents/meetings")
    assert sub.status_code == 200 and sub.json()["path"] == f"documents/meetings/{title}.edoc"
    assert ws.resolve(sub.json()["path"]).is_file()


def test_a_sheet_in_documents_is_refused(auth_client):
    title = f"Budget {uid()}"
    r = _office(auth_client, "sheet", title, folder="documents")
    assert r.status_code == 400
    assert "spreadsheets" in r.json()["detail"]
    assert not ws.resolve(f"documents/{title}.esheet").exists()
    listed = auth_client.get(f"/api/office/files?q={title.lower()}", headers=api_headers(auth_client)).json()
    assert listed["items"] == []


def test_a_sheet_in_a_project_folder_is_fine(auth_client):
    project = _project(auth_client)
    title = f"Costs {uid()}"
    r = _office(auth_client, "sheet", title, folder=f"projects/{project['slug']}")
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["path"] == f"projects/{project['slug']}/{title}.esheet" and info["project_id"] == project["id"]
    deeper = _office(auth_client, "slides", title, folder=f"projects/{project['slug']}/pitch")
    assert deeper.status_code == 200 and deeper.json()["path"].startswith(f"projects/{project['slug']}/pitch/")


def test_office_folder_must_be_a_real_place(auth_client):
    assert _office(auth_client, "doc", "x", folder="../escape").status_code == 400
    assert _office(auth_client, "doc", "x", folder="projects/no-such-project").status_code == 404
    assert _office(auth_client, "slides", "x", folder="music").status_code == 400


def test_office_duplicate_into_a_folder(auth_client):
    h = api_headers(auth_client)
    original = _office(auth_client, "doc", f"Plan {uid()}", folder="documents/plans").json()
    copy = auth_client.post(f"/api/office/files/{original['id']}/duplicate", json={"folder": "documents/plans"},
                            headers=h)
    assert copy.status_code == 200, copy.text
    assert copy.json()["path"].startswith("documents/plans/") and copy.json()["title"].endswith("(copy)")
    refused = auth_client.post(f"/api/office/files/{original['id']}/duplicate", json={"folder": "images"}, headers=h)
    assert refused.status_code == 400
    plain = auth_client.post(f"/api/office/files/{original['id']}/duplicate", headers=h)  # no body: as before
    assert plain.status_code == 200 and plain.json()["path"].startswith("documents/")


# ------------------------------------------------------------------------------------------------ text files
def test_new_text_file_follows_the_folder(auth_client):
    h = api_headers(auth_client)
    name = f"notes-{uid()}"
    md = auth_client.post("/api/files/new", json={"name": f"{name}.md", "content": "# Hi", "folder": "documents"},
                          headers=h)
    assert md.status_code == 200 and md.json()["path"] == f"documents/{name}.md"
    txt = auth_client.post("/api/files/new", json={"name": f"{name}.txt", "folder": "documents"}, headers=h)
    assert txt.status_code == 400 and "text" in txt.json()["detail"]
    code = auth_client.post("/api/files/new", json={"name": f"{name}.py", "folder": "code/tools"}, headers=h)
    assert code.status_code == 200 and code.json()["path"] == f"code/tools/{name}.py"


# ------------------------------------------------------------------------------------------------ folders
def test_new_folder_is_listed_while_empty(auth_client):
    h = api_headers(auth_client)
    name = f"Reports {uid()}"
    r = auth_client.post("/api/files/folders", json={"parent": "documents", "name": name}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["path"] == f"documents/{name}" and ws.resolve(f"documents/{name}").is_dir()
    subs = auth_client.get("/api/files/folders?folder=documents", headers=h).json()
    listed = next(s for s in subs["subfolders"] if s["name"] == name)
    assert listed["count"] == 0 and listed["rules"]["new"] == ["doc", "markdown"] and listed["rules"]["delete"]
    assert subs["rules"]["kind"] == "category"
    again = auth_client.post("/api/files/folders", json={"parent": "documents", "name": name.upper()}, headers=h)
    assert again.status_code == 409
    sheet = _office(auth_client, "sheet", "Nope", folder=f"documents/{name}")
    assert sheet.status_code == 400
    doc = _office(auth_client, "doc", "Yes", folder=f"documents/{name}")
    assert doc.status_code == 200 and doc.json()["path"] == f"documents/{name}/Yes.edoc"
    assert not run(check_integrity())["blocked"]


@pytest.mark.parametrize(("parent", "name", "status"), [
    ("documents", "../up", 400),
    ("documents", "a/b", 400),
    ("documents", ".git", 400),
    ("documents", "node_modules", 400),
    ("downloads", "mine", 400),
    ("projects", "new-project", 400),
    ("projects/no-such-project", "x", 404),
])
def test_new_folder_refusals(auth_client, parent, name, status):
    r = auth_client.post("/api/files/folders", json={"parent": parent, "name": name}, headers=api_headers(auth_client))
    assert r.status_code == status, r.text


def test_new_folder_at_the_root_is_refused(auth_client):
    r = auth_client.post("/api/files/folders", json={"parent": "", "name": "x"}, headers=api_headers(auth_client))
    assert r.status_code == 422  # the root is never a parent: every file category has its own folder


def test_rename_folder_moves_its_files(auth_client):
    h = api_headers(auth_client)
    folder = f"holiday-{uid()}"
    files = upload(auth_client, [("a.png", png_bytes()), ("b.png", png_bytes((1, 2, 3)))],
                   folder=f"images/{folder}").json()["files"]
    assert all(f["path"].startswith(f"images/{folder}/") for f in files)
    auth_client.post("/api/files/folders", json={"parent": f"images/{folder}", "name": "empty"}, headers=h)
    r = auth_client.post("/api/files/folders/rename", json={"folder": f"images/{folder}", "name": f"{folder}-2026"},
                         headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["path"] == f"images/{folder}-2026" and r.json()["files"] == 2
    for f in files:
        row = run(get_row(f["id"]))
        assert row.path == f"images/{folder}-2026/{f['name']}" and ws.resolve(row.path).is_file()
    assert not ws.resolve(f"images/{folder}").exists() and ws.resolve(f"images/{folder}-2026/empty").is_dir()
    assert not run(check_integrity())["blocked"]
    top = auth_client.post("/api/files/folders/rename", json={"folder": "images", "name": "pictures"}, headers=h)
    assert top.status_code == 400 and "Top-level" in top.json()["detail"]


def test_delete_folder_uses_the_recycle_bin(auth_client):
    h = api_headers(auth_client)
    folder = f"drafts-{uid()}"
    files = upload(auth_client, [("one.txt", b"first"), ("deep/two.txt", b"second")],
                   folder=f"text/{folder}").json()["files"]
    assert len(files) == 2
    r = auth_client.post("/api/files/folders/delete", json={"folder": f"text/{folder}"}, headers=h)
    assert r.status_code == 200 and r.json()["files"] == 2 and r.json()["recycle_bin"] is True
    assert not ws.resolve(f"text/{folder}").exists()
    for f in files:
        row = run(get_row(f["id"]))
        assert row.deleted and (ws.trash_root() / row.trash_path).is_file()
    assert not run(check_integrity())["blocked"]
    deep = next(f for f in files if f["name"] == "two.txt")
    restored = auth_client.post(f"/api/files/{deep['id']}/restore", headers=h).json()
    assert restored["path"] == f"text/{folder}/deep/two.txt" and ws.resolve(restored["path"]).is_file()
    empty = auth_client.post("/api/files/folders", json={"parent": "text", "name": f"{folder}-e"}, headers=h)
    assert empty.status_code == 200
    gone = auth_client.post("/api/files/folders/delete", json={"folder": f"text/{folder}-e"}, headers=h)
    assert gone.status_code == 200 and not ws.resolve(f"text/{folder}-e").exists()
    fixed = auth_client.post("/api/files/folders/delete", json={"folder": "text"}, headers=h)
    assert fixed.status_code == 400


def test_folders_with_unmanaged_files_are_left_alone(auth_client):
    h = api_headers(auth_client)
    project = _project(auth_client)
    src = ws.resolve(f"projects/{project['slug']}/src")
    src.mkdir(parents=True, exist_ok=True)
    (src / "main.py").write_text("print('coding agent file')\n", encoding="utf-8")
    r = auth_client.post("/api/files/folders/delete", json={"folder": f"projects/{project['slug']}/src"}, headers=h)
    assert r.status_code == 409 and "does not manage" in r.json()["detail"]
    renamed = auth_client.post("/api/files/folders/rename", json={"folder": f"projects/{project['slug']}/src",
                                                                  "name": "lib"}, headers=h)
    assert renamed.status_code == 409 and (src / "main.py").is_file()
    # a code folder is not an "empty folder": the Files page does not list what it does not manage
    subs = auth_client.get(f"/api/files/folders?folder=projects/{project['slug']}", headers=h).json()
    assert all(s["name"] != "src" for s in subs["subfolders"])


# ------------------------------------------------------------------------------------------------ copies
def test_duplicate_and_paste_copy(auth_client):
    h = api_headers(auth_client)
    project = _project(auth_client)
    f = upload(auth_client, [(f"pic-{uid()}.png", png_bytes())], folder="images").json()["files"][0]
    dup = auth_client.post(f"/api/files/{f['id']}/duplicate", headers=h)
    assert dup.status_code == 200, dup.text
    stem = f["name"].rsplit(".", 1)[0]
    assert dup.json()["path"] == f"images/{stem} (copy).png" and dup.json()["id"] != f["id"]
    pasted = auth_client.post(f"/api/files/{f['id']}/duplicate", json={"folder": f"projects/{project['slug']}"},
                              headers=h)
    assert pasted.status_code == 200 and pasted.json()["path"] == f"projects/{project['slug']}/{f['name']}"
    assert pasted.json()["project_id"] == project["id"]
    refused = auth_client.post(f"/api/files/{f['id']}/duplicate", json={"folder": "documents"}, headers=h)
    assert refused.status_code == 400
    assert not run(check_integrity())["blocked"]
