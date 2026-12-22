"""Project folders: deleting a project moves its files to the recycle bin (restorable per file, back into their
category folder once the project is gone) or keeps them outside the workspace - the contract the project deletion
in app/routers/chat.py relies on (``remove_project_files(slug, delete=...)``)."""

from __future__ import annotations

from app.services import workspace as ws
from tests.conftest import ADMIN_PASS, api_headers
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    _integrity_safety_net,
    check_integrity,
    get_row,
    png_bytes,
    run,
    uid,
    upload,
)


def _project_with_files(client) -> tuple[dict, list[dict]]:
    h = api_headers(client)
    project = client.post("/api/projects", json={"name": f"Album {uid()}"}, headers=h).json()
    body = upload(client, [("photos/a.png", png_bytes()), ("notes.txt", b"captions")], project_id=project["id"]).json()
    assert len(body["files"]) == 2
    return project, body["files"]


def test_deleting_a_project_with_its_files_uses_the_recycle_bin(auth_client):
    project, files = _project_with_files(auth_client)
    folder = ws.project_dir(project["slug"])
    assert folder.is_dir()
    h = api_headers(auth_client)
    res = auth_client.post(f"/api/projects/{project['id']}/delete", json={"delete_files": True, "password": ADMIN_PASS},
                           headers=h).json()
    assert res["files"]["files"] == "moved to the recycle bin" and not folder.exists()
    rows = [run(get_row(f["id"])) for f in files]
    assert all(r.deleted and r.trash_path.startswith(f"project-{project['slug']}-") for r in rows)
    assert all((ws.trash_root() / r.trash_path).is_file() for r in rows)
    assert not run(check_integrity())["blocked"]
    # restoring one file brings it back into its category folder (the project no longer exists)
    png = next(f for f in files if f["name"] == "a.png")
    restored = auth_client.post(f"/api/files/{png['id']}/restore", headers=h).json()
    assert restored["path"].startswith("images/") and ws.resolve(restored["path"]).is_file()
    assert restored["project_id"] is None


def test_deleting_a_project_but_keeping_its_files(auth_client):
    project, files = _project_with_files(auth_client)
    h = api_headers(auth_client)
    res = auth_client.post(f"/api/projects/{project['id']}/delete", json={"delete_files": False}, headers=h).json()
    kept = res["files"]
    assert kept["files"] == "kept" and "removed-projects" in kept["path"]
    assert not ws.project_dir(project["slug"]).exists()
    from pathlib import Path

    assert (Path(kept["path"]) / "photos" / "a.png").is_file()  # nothing lost, outside the workspace now
    assert all(run(get_row(f["id"])) is None for f in files)  # no longer tracked as workspace files
    assert not run(check_integrity())["blocked"]


def test_deleting_files_needs_the_password(auth_client):
    project, _files = _project_with_files(auth_client)
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/projects/{project['id']}/delete", json={"delete_files": True, "password": "wrong"},
                         headers=h)
    assert r.status_code == 403 and ws.project_dir(project["slug"]).is_dir()
