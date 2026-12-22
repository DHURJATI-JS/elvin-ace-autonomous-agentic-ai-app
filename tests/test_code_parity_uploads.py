# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Folder upload into a code project (folder picker / drag & drop): every path checked before anything is
uploaded (no traversal, reserved names, collisions), .git/dependency folders skipped, size/count limits, ClamAV on
every file failing closed, staged outside the workspace, written all-or-nothing (no symlinks/junctions on the way),
one version, cancel."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    make_project,
)


def _plan(client, pid: int, files: dict[str, bytes], dest: str = "") -> Any:
    body = {"dest": dest, "files": [{"path": p, "size": len(d)} for p, d in files.items()]}
    return client.post(f"/api/code/projects/{pid}/uploads", json=body, headers=api_headers(client))


def _send(client, pid: int, upload_id: str, files: dict[str, bytes]) -> Any:
    parts = [("files", (p.rsplit("/", 1)[-1], d, "application/octet-stream")) for p, d in files.items()]
    return client.post(f"/api/code/projects/{pid}/uploads/{upload_id}/files", files=parts,
                       data={"paths": list(files)}, headers=api_headers(client))


def _staging(upload_id: str) -> Path:
    from app.services.code import uploads

    return uploads.uploads_root() / upload_id


def _versions(client, pid: int) -> int:
    return client.get(f"/api/code/projects/{pid}/versions", headers=api_headers(client)).json()["total"]


@pytest.mark.parametrize("bad", ["../evil.py", "site/../../evil.py", "/etc/passwd", "C:/Windows/x.py",
                                 "C:\\Windows\\x.py", "\\\\server\\share\\x.py"])
def test_escaping_paths_refuse_the_whole_upload(code_client, make_project, bad):
    p = make_project("Escape")
    r = _plan(code_client, p["id"], {"site/ok.py": b"x = 1\n", bad: b"boom"})
    assert r.status_code == 400 and "nothing was uploaded" in r.json()["detail"], r.text
    assert not (p["base"] / "site").exists()


@pytest.mark.parametrize("bad", ["site/con.txt", "site/a:b.py", "site/name.", "site/x?.py"])
def test_reserved_and_invalid_names_refuse_the_whole_upload(code_client, make_project, bad):
    p = make_project("Names")
    r = _plan(code_client, p["id"], {"site/ok.py": b"x\n", bad: b"y"})
    assert r.status_code == 400, r.text


def test_collisions_and_file_folder_conflicts(code_client, make_project):
    p = make_project("Collide")
    r = _plan(code_client, p["id"], {"app/Main.py": b"1", "app/main.py": b"2"})
    assert r.status_code == 400 and "same file" in r.json()["detail"]
    r = _plan(code_client, p["id"], {"app/src": b"file", "app/src/x.py": b"2"})
    assert r.status_code == 400 and "both a file and a folder" in r.json()["detail"]


def test_skips_git_dependencies_and_junk(code_client, make_project):
    p = make_project("Skip")
    files = {"repo/app.py": b"print(1)\n", "repo/.git/config": b"[core]", "repo/node_modules/x/index.js": b"x",
             "repo/__pycache__/a.pyc": b"\x00", "repo/.DS_Store": b"\x00", "repo/__MACOSX/._a": b"\x00",
             "repo/sub/Thumbs.db": b"\x00", "repo/sub/util.py": b"y = 2\n"}
    r = _plan(code_client, p["id"], files)
    assert r.status_code == 200, r.text
    plan = r.json()
    assert sorted(f["target"] for f in plan["files"]) == ["repo/app.py", "repo/sub/util.py"]
    assert plan["skipped_count"] == 6 and plan["batch_bytes"] < 26 * 1024 * 1024
    only_junk = _plan(code_client, p["id"], {"x/.git/HEAD": b"ref"})
    assert only_junk.status_code == 400 and "nothing to upload" in only_junk.json()["detail"]
    code_client.delete(f"/api/code/projects/{p['id']}/uploads/{plan['upload_id']}", headers=api_headers(code_client))


def test_limits(code_client, make_project, monkeypatch):
    from app.services.code import limits as L

    p = make_project("Limits")
    monkeypatch.setattr(L, "UPLOAD_MAX_FILES", 2)
    r = _plan(code_client, p["id"], {"a.py": b"1", "b.py": b"2", "c.py": b"3"})
    assert r.status_code == 400 and "at most 2" in r.json()["detail"]
    monkeypatch.setattr(L, "UPLOAD_MAX_FILES", 2000)
    monkeypatch.setattr(L, "UPLOAD_MAX_TOTAL_BYTES", 10)
    r = _plan(code_client, p["id"], {"a.py": b"123456", "b.py": b"123456"})
    assert r.status_code == 400 and "in total" in r.json()["detail"]
    monkeypatch.setattr(L, "UPLOAD_MAX_TOTAL_BYTES", 200 * 1024 * 1024)
    monkeypatch.setattr(L, "UPLOAD_MAX_FILE_BYTES", 4)
    r = _plan(code_client, p["id"], {"big.bin": b"12345"})
    assert r.status_code == 400 and "larger than" in r.json()["detail"]


def test_folder_upload_happy_path_is_all_or_nothing_and_versioned(code_client, make_project):
    p = make_project("Folder", {"site/old.txt": "keep me\n", "site/index.html": "<p>old</p>\n"})
    files = {"site/index.html": b"<p>new</p>\n", "site/css/app.css": b"body{}\n", "site/js/app.js": b"1;\n",
             "site/img/logo.png": b"\x89PNG\r\n\x1a\nbinary"}
    before = _versions(code_client, p["id"])
    plan = _plan(code_client, p["id"], files).json()
    upload_id = plan["upload_id"]
    assert plan["count"] == 4 and _staging(upload_id).is_dir()
    first = dict(list(files.items())[:2])
    r = _send(code_client, p["id"], upload_id, first)
    assert r.status_code == 200 and r.json()["received"] == 2 and r.json()["total"] == 4, r.text
    assert not (p["base"] / "site" / "css").exists()  # nothing is written before the commit
    early = code_client.post(f"/api/code/projects/{p['id']}/uploads/{upload_id}/commit", json={},
                             headers=api_headers(code_client))
    assert early.status_code == 409 and "not arrived" in early.json()["detail"]
    again = _send(code_client, p["id"], upload_id, {"site/css/app.css": b"body{}\n"})
    assert again.status_code == 400 and "sent twice" in again.json()["detail"]
    rest = dict(list(files.items())[2:])
    assert _send(code_client, p["id"], upload_id, rest).status_code == 200
    done = code_client.post(f"/api/code/projects/{p['id']}/uploads/{upload_id}/commit", json={},
                            headers=api_headers(code_client))
    assert done.status_code == 200, done.text
    res = done.json()
    assert res["files"] == 4 and res["replaced"] == 1 and res["version_no"]
    for rel, data in files.items():
        assert (p["base"] / rel).read_bytes() == data
    assert (p["base"] / "site" / "old.txt").read_text() == "keep me\n"  # uploads never delete anything
    assert _versions(code_client, p["id"]) == before + 1
    assert not _staging(upload_id).exists()  # staging removed
    gone = code_client.post(f"/api/code/projects/{p['id']}/uploads/{upload_id}/commit", json={},
                            headers=api_headers(code_client))
    assert gone.status_code == 404


def test_upload_into_a_folder_and_size_checks(code_client, make_project):
    p = make_project("Dest")
    plan = _plan(code_client, p["id"], {"lib/a.py": b"a = 1\n"}, dest="vendor").json()
    assert plan["files"] == [{"path": "lib/a.py", "target": "vendor/lib/a.py"}]
    wrong = _send(code_client, p["id"], plan["upload_id"], {"lib/a.py": b"a = 12345\n"})
    assert wrong.status_code == 400 and "announced" in wrong.json()["detail"]
    stranger = _send(code_client, p["id"], plan["upload_id"], {"lib/b.py": b"x"})
    assert stranger.status_code == 400 and "not part of this upload" in stranger.json()["detail"]
    other = make_project("Other")
    foreign = _send(code_client, other["id"], plan["upload_id"], {"lib/a.py": b"a = 1\n"})
    assert foreign.status_code == 404  # an upload belongs to its project
    assert _send(code_client, p["id"], plan["upload_id"], {"lib/a.py": b"a = 1\n"}).status_code == 200
    r = code_client.post(f"/api/code/projects/{p['id']}/uploads/{plan['upload_id']}/commit", json={},
                         headers=api_headers(code_client))
    assert r.status_code == 200 and (p["base"] / "vendor" / "lib" / "a.py").read_text() == "a = 1\n"


class _Clam:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.scanned: list[bytes] = []

    async def scan_bytes(self, data: bytes) -> Any:
        from app.services.clamav import ClamAVUnavailable, ScanResult

        self.scanned.append(data)
        if self.mode == "down":
            raise ClamAVUnavailable("clamd is not reachable")
        if b"EICAR" in data:
            return ScanResult(False, "Eicar-Test-Signature")
        return ScanResult(True)


def test_clamav_scans_every_file_and_fails_closed(code_client, make_project, monkeypatch):
    from app.core.config import get_settings
    from app.services import clamav

    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    p = make_project("Clam")
    files = {"pkg/a.py": b"a = 1\n", "pkg/b.py": b"b = 2\n"}
    # 1. scanner unreachable: refused (503), the upload is cancelled, nothing written
    down = _Clam("down")
    monkeypatch.setattr(clamav, "get_clamav", lambda: down)
    plan = _plan(code_client, p["id"], files).json()
    r = _send(code_client, p["id"], plan["upload_id"], files)
    assert r.status_code == 503 and "ClamAV" in r.json()["detail"] and "cancelled" in r.json()["detail"]
    assert not _staging(plan["upload_id"]).exists() and not (p["base"] / "pkg").exists()
    # 2. malware: the whole upload is cancelled
    clean = _Clam("ok")
    monkeypatch.setattr(clamav, "get_clamav", lambda: clean)
    files["pkg/evil.txt"] = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    plan = _plan(code_client, p["id"], files).json()
    r = _send(code_client, p["id"], plan["upload_id"], files)
    assert r.status_code == 400 and "malware" in r.json()["detail"] and "Eicar-Test-Signature" in r.json()["detail"]
    assert len(clean.scanned) == 3  # every file was scanned
    assert not (p["base"] / "pkg").exists()
    # 3. clean files pass
    del files["pkg/evil.txt"]
    plan = _plan(code_client, p["id"], files).json()
    assert _send(code_client, p["id"], plan["upload_id"], files).status_code == 200
    ok = code_client.post(f"/api/code/projects/{p['id']}/uploads/{plan['upload_id']}/commit", json={},
                          headers=api_headers(code_client))
    assert ok.status_code == 200 and (p["base"] / "pkg" / "b.py").read_bytes() == b"b = 2\n"


def _make_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return True
        except OSError:
            return False
    return False


def test_links_inside_the_project_are_never_followed(code_client, make_project, tmp_path):
    p = make_project("Links")
    outside = tmp_path / "outside"
    outside.mkdir()
    if not _make_link(p["base"] / "escape", outside):
        pytest.skip("this system cannot create symlinks or junctions")
    files = {"escape/payload.py": b"print('x')\n"}
    plan = _plan(code_client, p["id"], files).json()
    assert _send(code_client, p["id"], plan["upload_id"], files).status_code == 200
    r = code_client.post(f"/api/code/projects/{p['id']}/uploads/{plan['upload_id']}/commit", json={},
                         headers=api_headers(code_client))
    assert r.status_code == 400 and "nothing was written" in r.json()["detail"]
    assert not (outside / "payload.py").exists()
    assert not _staging(plan["upload_id"]).exists()


def test_cancel_and_auth(code_client, make_project, client):
    p = make_project("Cancel")
    plan = _plan(code_client, p["id"], {"a.py": b"1"}).json()
    assert _staging(plan["upload_id"]).is_dir()
    r = code_client.delete(f"/api/code/projects/{p['id']}/uploads/{plan['upload_id']}",
                           headers=api_headers(code_client))
    assert r.status_code == 200 and r.json()["cancelled"] is True and not _staging(plan["upload_id"]).exists()
    bad_id = code_client.post(f"/api/code/projects/{p['id']}/uploads/..%2F..%2Fx/commit", json={},
                              headers=api_headers(code_client))
    assert bad_id.status_code == 404
    no_csrf = code_client.post(f"/api/code/projects/{p['id']}/uploads", json={"files": [{"path": "a", "size": 1}]},
                               headers={"Accept": "application/json", "Origin": "http://testserver"})
    assert no_csrf.status_code == 403
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.post(f"/api/code/projects/{p['id']}/uploads", json={"files": [{"path": "a", "size": 1}]},
                     headers={"Accept": "application/json"}).status_code in (401, 403)


def test_stale_uploads_are_cleaned_up(code_client, make_project):
    from app.services.code import uploads

    p = make_project("Stale")
    plan = _plan(code_client, p["id"], {"a.py": b"1"}).json()
    assert uploads.cleanup_stale(max_age_s=3600) == 0 and _staging(plan["upload_id"]).is_dir()
    assert uploads.cleanup_stale(max_age_s=-1) >= 1 and not _staging(plan["upload_id"]).exists()
