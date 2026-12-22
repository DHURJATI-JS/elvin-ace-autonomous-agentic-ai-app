# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Editor APIs: tree, open, Ctrl+S save (atomic + versioned + conflict check), image previews, new/rename/delete
(password), uploads, sandbox runs, ghost-text autocomplete, integrity (changes made outside Elvin), pagination."""

from __future__ import annotations

import io

from tests.conftest import ADMIN_PASS, api_headers, drain_jobs
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    code_llm,
    fake_sandbox,
    make_project,
    run,
)


def _h(client):
    return api_headers(client)


def test_tree_open_and_save_is_versioned_with_conflict_check(code_client, make_project):
    p = make_project("Editor", {"src/app.py": "x = 1\n", "node_modules/pkg/index.js": "junk", "README.md": "# hi\n"})
    api = f"/api/code/projects/{p['id']}"
    tree = code_client.get(f"{api}/tree", headers=_h(code_client)).json()["tree"]
    names = {n["name"]: n for n in tree}
    assert names["src"]["type"] == "dir" and names["node_modules"].get("skipped")
    f = code_client.get(f"{api}/file?path=src/app.py", headers=_h(code_client)).json()
    assert f["kind"] == "text" and f["content"] == "x = 1\n" and f["language"] == "python"
    r = code_client.put(f"{api}/file", json={"path": "src/app.py", "content": "x = 2\n", "base_sha": f["sha"]},
                        headers=_h(code_client))
    assert r.status_code == 200 and r.json()["version_no"] >= 1
    assert (p["base"] / "src" / "app.py").read_text() == "x = 2\n"
    # a second device still holding the old sha gets a conflict instead of silently overwriting
    r = code_client.put(f"{api}/file", json={"path": "src/app.py", "content": "x = 3\n", "base_sha": f["sha"]},
                        headers=_h(code_client))
    assert r.status_code == 409 and (p["base"] / "src" / "app.py").read_text() == "x = 2\n"
    # path traversal refused everywhere
    for bad in ("../x.py", "/etc/passwd", ".git/config", "C:/x.py"):
        assert code_client.get(f"{api}/file?path={bad}", headers=_h(code_client)).status_code == 400
        assert code_client.put(f"{api}/file", json={"path": bad, "content": "x", "create": True},
                               headers=_h(code_client)).status_code == 400
    versions = code_client.get(f"{api}/versions?limit=1", headers=_h(code_client)).json()
    assert versions["items"][0]["label"] == "saved src/app.py" and versions["total"] >= 1


def test_image_preview_and_binary_files(code_client, make_project):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    p = make_project("Images", {"img/logo.png": buf.getvalue(), "data.bin": b"\x00\x01\x02binary"})
    api = f"/api/code/projects/{p['id']}"
    f = code_client.get(f"{api}/file?path=img/logo.png", headers=_h(code_client)).json()
    assert f["kind"] == "image" and f["url"].startswith(f"{api}/raw?path=")
    r = code_client.get(f"{api}/raw?path=img/logo.png", headers=_h(code_client))
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert code_client.get(f"{api}/raw?path=data.bin", headers=_h(code_client)).status_code == 404
    assert code_client.get(f"{api}/file?path=data.bin", headers=_h(code_client)).json()["kind"] == "binary"


def test_new_rename_and_delete_needs_password(code_client, make_project):
    p = make_project("Files", {"a.py": "a\n"})
    api = f"/api/code/projects/{p['id']}"
    assert code_client.post(f"{api}/files", json={"path": "pkg/mod.py"}, headers=_h(code_client)).status_code == 200
    assert code_client.post(f"{api}/files", json={"path": "docs", "kind": "folder"},
                            headers=_h(code_client)).status_code == 200
    assert code_client.post(f"{api}/files", json={"path": "a.py"}, headers=_h(code_client)).status_code == 409
    r = code_client.post(f"{api}/rename", json={"path": "pkg", "new_path": "lib"}, headers=_h(code_client))
    assert r.status_code == 200 and (p["base"] / "lib" / "mod.py").exists() and not (p["base"] / "pkg").exists()
    r = code_client.post(f"{api}/delete", json={"paths": ["a.py"]}, headers=_h(code_client))
    assert r.status_code == 403 and (p["base"] / "a.py").exists()
    r = code_client.post(f"{api}/delete", json={"paths": ["a.py"], "password": "wrong"}, headers=_h(code_client))
    assert r.status_code == 403 and (p["base"] / "a.py").exists()
    r = code_client.post(f"{api}/delete", json={"paths": ["a.py", "lib"], "password": ADMIN_PASS},
                         headers=_h(code_client))
    assert r.status_code == 200 and r.json()["deleted"] == 2
    assert not (p["base"] / "a.py").exists() and not (p["base"] / "lib").exists()
    # still recoverable: an earlier version has it
    items = code_client.get(f"{api}/versions", headers=_h(code_client)).json()["items"]
    assert items[0]["label"] == "deleted 2 file(s)"
    files = code_client.get(f"/api/code/versions/{items[1]['id']}", headers=_h(code_client)).json()["files"]
    assert {"a.py", "lib/mod.py"} <= {f["path"] for f in files}


def test_upload_plain_files_scanned(code_client, make_project, monkeypatch):
    from app.core.config import get_settings
    from app.services import clamav

    p = make_project("Upload")
    api = f"/api/code/projects/{p['id']}"
    h = _h(code_client)
    h.pop("Accept", None)
    r = code_client.post(f"{api}/upload", files=[("files", ("hello.py", b"print(1)\n", "text/plain"))],
                         data={"dest": "src"}, headers=h)
    assert r.status_code == 200 and (p["base"] / "src" / "hello.py").read_text() == "print(1)\n"
    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)

    class Down:
        async def scan_bytes(self, data):
            raise clamav.ClamAVUnavailable("down")

    monkeypatch.setattr(clamav, "get_clamav", lambda: Down())
    r = code_client.post(f"{api}/upload", files=[("files", ("x.py", b"x\n", "text/plain"))], headers=_h(code_client))
    assert r.status_code == 503 and not (p["base"] / "x.py").exists()  # fail closed


def test_sandbox_run_from_the_editor(code_client, make_project, fake_sandbox):
    p = make_project("Run", {"main.py": "print('hello')\n"})
    api = f"/api/code/projects/{p['id']}"
    r = code_client.post(f"{api}/runs", json={"command": "python main.py"}, headers=_h(code_client))
    assert r.status_code == 200 and r.json()["status"] == "queued"
    fake_sandbox.results = [("ok", 0, "hello")]
    drain_jobs()
    run_ = code_client.get(f"/api/code/runs/{r.json()['id']}", headers=_h(code_client)).json()
    assert run_["status"] == "ok" and run_["output"] == "hello" and run_["exit_code"] == 0
    refused = code_client.post(f"{api}/runs", json={"command": "sudo rm -rf /"}, headers=_h(code_client))
    assert refused.status_code == 400
    listing = code_client.get(f"{api}/runs", headers=_h(code_client)).json()
    assert listing["items"][0]["id"] == run_["id"] and "output" not in listing["items"][0]


def test_autocomplete_ghost_text(code_client, make_project, code_llm):
    p = make_project("Complete", {"a.py": ""})
    code_llm.text = "```python\nreturn a + b\n```"
    r = code_client.post(f"/api/code/projects/{p['id']}/complete",
                         json={"path": "a.py", "prefix": "def add(a, b):\n    ", "suffix": ""}, headers=_h(code_client))
    assert r.status_code == 200 and r.json()["completion"] == "return a + b"
    from app.services.code.autocomplete import clean_completion

    assert clean_completion("    x = 1", "def f():\n    ", "") == "x = 1" or clean_completion(
        "    x = 1", "def f():\n    ", "").strip() == "x = 1"
    assert clean_completion("\n".join(f"l{i}" for i in range(20)), "x", "").count("\n") == 5


def test_integrity_outside_changes_accept_restore_rebuild(code_client, make_project):
    import shutil

    from app.services.code import versions

    p = make_project("Integrity", {"a.py": "a = 1\n", "b.py": "b = 1\n"})
    api = f"/api/code/projects/{p['id']}"
    assert code_client.get(f"{api}/integrity", headers=_h(code_client)).json()["status"] == "no_versions"
    code_client.post(f"{api}/snapshot", json={"label": "baseline"}, headers=_h(code_client))
    assert code_client.get(f"{api}/integrity", headers=_h(code_client)).json()["status"] == "ok"
    (p["base"] / "a.py").write_text("a = 2  # edited outside\n")
    (p["base"] / "b.py").unlink()
    (p["base"] / "new.py").write_text("n = 1\n")
    rep = code_client.get(f"{api}/integrity", headers=_h(code_client)).json()
    assert rep["status"] == "changed" and rep["changed"] == ["a.py"] and rep["deleted"] == ["b.py"] and \
        rep["added"] == ["new.py"]
    r = code_client.post(f"{api}/integrity/restore", json={}, headers=_h(code_client))
    assert r.status_code == 200
    assert (p["base"] / "a.py").read_text() == "a = 1\n" and (p["base"] / "b.py").exists()
    assert (p["base"] / "new.py").exists()  # restoring never deletes the user's new files
    r = code_client.post(f"{api}/integrity/accept", json={}, headers=_h(code_client))
    assert r.status_code == 200
    assert code_client.get(f"{api}/integrity", headers=_h(code_client)).json()["status"] == "ok"
    shutil.rmtree(p["base"])
    assert code_client.get(f"{api}/integrity", headers=_h(code_client)).json()["status"] == "folder_missing"
    r = code_client.post(f"{api}/integrity/rebuild", json={}, headers=_h(code_client))
    assert r.status_code == 200 and (p["base"] / "new.py").read_text() == "n = 1\n"
    assert versions.blobs_dir(p["id"]).exists()


def test_projects_listing_status_and_pagination(code_client, make_project):
    for i in range(3):
        make_project(f"List{i}")
    r = code_client.get("/api/code/projects?limit=2", headers=_h(code_client)).json()
    assert len(r["items"]) == 2 and r["next_offset"] == 2
    s = code_client.get("/api/code/status", headers=_h(code_client)).json()
    assert "sandbox" in s and s["sandbox"]["timeout_s"] == 180 and s["limits"]["max_steps"]["max"] == 8
    p = make_project("Info", {"a.py": "x"})
    info = code_client.get(f"/api/code/projects/{p['id']}", headers=_h(code_client)).json()
    assert info["files"] == 1 and info["folder"] == f"projects/{p['slug']}"
    assert code_client.get("/api/code/projects/999999", headers=_h(code_client)).status_code == 404
