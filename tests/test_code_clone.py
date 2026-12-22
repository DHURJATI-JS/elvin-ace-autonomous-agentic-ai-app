"""Safe cloning (github.clone): URL validation, quarantine, README/licence terms, agreement, ClamAV (fail closed),
import as a project with its first version, size watchdog, cancel/retry, the tool, auth and CSRF.
git and ClamAV are mocked - no network."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from tests.conftest import api_headers, drain_jobs

MIT = """MIT License

Copyright (c) 2026 Octo Cat

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction...

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND."""
GPL3 = """                    GNU GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007
 Copyright (C) 2007 Free Software Foundation, Inc. <https://fsf.org/>"""
GPL2_HEADER = """This program is free software; you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation; either version 2 of the License, or
(at your option) any later version."""
APACHE = """                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/"""
BSD3 = """Redistribution and use in source and binary forms, with or without modification, are permitted provided that
the following conditions are met: ... 3. Neither the name of the copyright holder nor the names of its contributors
may be used to endorse or promote products derived from this software without specific prior written permission."""
BSD2 = """Redistribution and use in source and binary forms, with or without modification, are permitted provided that
the following conditions are met: 1. Redistributions of source code must retain the above copyright notice."""


# ------------------------------------------------------------------------------------------- fakes
class FakeGit:
    """Stands in for gitcore.run_git: writes the given files into the clone target."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.rc = 0
        self.output = "Cloning into 'repo'..."
        self.hang = 0.0
        self.calls: list[dict] = []

    async def __call__(self, args, *, cwd, timeout=120.0, token=None, host="github.com", on_line=None,
                       max_output=100_000):
        from app.services.code.procs import ProcResult

        self.calls.append({"args": [str(a) for a in args], "token": token, "host": host, "cwd": str(cwd)})
        target = Path(args[-1])
        if self.rc == 0:
            for rel, data in self.files.items():
                path = target / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        if self.hang:
            await asyncio.sleep(self.hang)
        return ProcResult(returncode=self.rc, output=self.output)


class FakeClam:
    def __init__(self) -> None:
        self.infected: set[str] = set()
        self.unavailable = False
        self.scanned: list[str] = []

    async def scan_file(self, path):
        from app.services.clamav import ClamAVUnavailable, ScanResult

        if self.unavailable:
            raise ClamAVUnavailable("cannot connect to clamd")
        name = Path(path).name
        self.scanned.append(Path(path).as_posix())
        if name in self.infected:
            return ScanResult(clean=False, signature="Eicar-Test-Signature")
        return ScanResult(clean=True)


class Fakes:
    def __init__(self) -> None:
        self.git = FakeGit()
        self.clam = FakeClam()


@pytest.fixture
def fakes(monkeypatch) -> Iterator[Fakes]:
    from app.core.access import INTEGRITY
    from app.core.limits import LIMITS
    from app.services import workspace
    from app.services.code import clone as clone_mod

    f = Fakes()
    f.git.files = {"README.md": b"# Hello\nUse it freely, but credit Octo.\n", "LICENSE": MIT.encode(),
                   "src/app.py": b"print('hi')\n", ".git/config": b"[core]\n"}
    monkeypatch.setattr(clone_mod.gitcore, "run_git", f.git)
    monkeypatch.setattr(clone_mod, "get_clamav", lambda: f.clam)
    monkeypatch.setitem(LIMITS, "projects_total", 100_000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    # The Files integrity check (another feature) flags project files it does not index; keep these tests
    # independent of it and leave no imported project folders behind for later tests.
    monkeypatch.setitem(INTEGRITY, "blocked", False)
    projects = workspace.root() / "projects"
    before = {p.name for p in projects.iterdir()} if projects.exists() else set()
    yield f
    if projects.exists():
        for folder in projects.iterdir():
            if folder.name not in before:
                shutil.rmtree(folder, ignore_errors=True)


def _start(client, url: str) -> dict:
    r = client.post("/api/code/clones", json={"url": url}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _get(client, clone_id: int) -> dict:
    r = client.get(f"/api/code/clones/{clone_id}", headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _agree_all(client, c: dict, name: str | None = None) -> dict:
    ids = [t["id"] for t in c["terms"]]
    r = client.post(f"/api/code/clones/{c['id']}/agree", json={"agreed": ids, "project_name": name},
                    headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _db(coro_fn):
    from app.db.session import get_sessionmaker

    async def run():
        async with get_sessionmaker()() as db:
            return await coro_fn(db)

    return asyncio.run(run())


# ------------------------------------------------------------------------------------------- URL validation
@pytest.mark.parametrize("url", [
    "http://github.com/octo/repo", "https://user:pw@github.com/octo/repo", "https://ghp_x@github.com/octo/repo",
    "https://github.com/octo/repo?ref=main", "https://github.com/octo/repo#readme", "https://10.0.0.5/octo/repo",
    "https://127.0.0.1/octo/repo", "https://2130706433/octo/repo", "https://example.com/octo/repo",
    "https://github.com/octo", "https://github.com/octo/repo/tree/main", "https://github.com/../repo",
    "https://github.com/-upload-pack/repo", "https://github.com:8443/octo/repo", "file:///etc/passwd",
    "ssh://git@github.com/octo/repo", "git@github.com:octo/repo.git", "https://github.com/octo/re po",
    "https://github.com/octo/%2e%2e", "",
])
def test_clone_url_refused(url):
    from app.services.code.clone import CloneError, validate_clone_url

    with pytest.raises(CloneError):
        asyncio.run(validate_clone_url(url))


def test_clone_url_accepted_and_normalised():
    from app.services.code.clone import validate_clone_url

    info = asyncio.run(validate_clone_url("https://github.com/octo/hello-world"))
    assert info["url"] == "https://github.com/octo/hello-world.git" and info["display"] == "octo/hello-world"
    assert asyncio.run(validate_clone_url("https://www.github.com/a/b.git"))["host"] == "github.com"
    assert asyncio.run(validate_clone_url("https://gitlab.com/group/sub/proj"))["owner"] == "group/sub"
    assert asyncio.run(validate_clone_url("https://github.com/octo/.github"))["repo"] == ".github"


def test_other_hosts_need_opt_in_and_ssrf_check(monkeypatch):
    from app.services import safe_http
    from app.services.code import clone as clone_mod

    with pytest.raises(clone_mod.CloneError):
        asyncio.run(clone_mod.validate_clone_url("https://git.example.org/team/app"))
    monkeypatch.setenv("CODE_CLONE_ANY_HOST", "true")

    async def fake_validate(url, *, allow_private=False):
        if "internal" in url:
            raise safe_http.UnsafeURL("git.internal.example resolves to a non-public address")
        return url

    monkeypatch.setattr(clone_mod.safe_http, "validate_public_url", fake_validate)
    assert asyncio.run(clone_mod.validate_clone_url("https://git.example.org/team/app"))["host"] == "git.example.org"
    with pytest.raises(clone_mod.CloneError):
        asyncio.run(clone_mod.validate_clone_url("https://git.internal.example/team/app"))


# ------------------------------------------------------------------------------------------- licences
@pytest.mark.parametrize(("text", "expected"), [
    (MIT, "MIT"), (GPL3, "GPL-3.0"), (GPL2_HEADER, "GPL-2.0"), (APACHE, "Apache-2.0"), (BSD3, "BSD-3-Clause"),
    (BSD2, "BSD-2-Clause"), ("GNU AFFERO GENERAL PUBLIC LICENSE Version 3, 19 November 2007", "AGPL-3.0"),
    ("GNU LESSER GENERAL PUBLIC LICENSE Version 2.1, February 1999", "LGPL-2.1"),
    ("GNU LESSER GENERAL PUBLIC LICENSE Version 3, 29 June 2007", "LGPL-3.0"),
    ("Mozilla Public License Version 2.0", "MPL-2.0"),
    ("This is free and unencumbered software released into the public domain.", "Unlicense"),
    ("Creative Commons Legal Code\n\nCC0 1.0 Universal", "CC0-1.0"),
    ("Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is "
     "hereby granted", "ISC"),
    ("Boost Software License - Version 1.0 - August 17th, 2003", "BSL-1.0"),
    ("Eclipse Public License - v 2.0", "EPL-2.0"), ("// SPDX-License-Identifier: Apache-2.0", "Apache-2.0"),
    ("All rights reserved. Do whatever we say.", None), ("", None),
])
def test_license_detection(text, expected):
    from app.services.code.licenses import detect

    assert detect(text) == expected


def test_license_terms():
    from app.services.code.licenses import summarize

    mit = summarize(MIT, "# readme")
    ids = [t["id"] for t in mit["terms"]]
    assert mit["license_id"] == "MIT" and "mit-notice" in ids
    assert {"readme-terms", "unsafe-code", "my-responsibility"} <= set(ids)
    assert all(t["text"] and t["plain"] for t in mit["terms"])
    gpl = summarize(GPL3, "")
    assert gpl["license_id"] == "GPL-3.0" and "gpl-copyleft" in [t["id"] for t in gpl["terms"]]
    none = summarize(None, "")
    assert none["license_id"] == "none" and "no-license" in [t["id"] for t in none["terms"]]
    assert "all rights reserved" in none["license_name"].lower()
    unknown = summarize("Custom licence: ask me first.", "x")
    assert unknown["license_id"] == "unknown" and "unknown-read" in [t["id"] for t in unknown["terms"]]
    readme_only = summarize(None, "## License\nThis project is licensed under the MIT License.")
    assert readme_only["license_id"] == "MIT" and readme_only["readme_only"]
    assert "license-unconfirmed" in [t["id"] for t in readme_only["terms"]]
    dual = summarize(MIT, "", [APACHE])
    assert dual["license_id"] == "MIT OR Apache-2.0" and "apache-patent" in [t["id"] for t in dual["terms"]]
    assert len({t["id"] for t in dual["terms"]}) == len(dual["terms"])  # unique ids


# ------------------------------------------------------------------------------------------- full flow
def test_clone_flow_imports_project(auth_client, fakes):
    from app.models.chat import Project
    from app.models.code_models import CodeVersion
    from app.services.code.clone import clone_root
    from app.services.code.paths import project_root

    fakes.git.files.update({"~lock.txt": b"lock", "sub/.git/HEAD": b"ref: x", "docs/guide.md": b"# Guide"})
    c = _start(auth_client, "https://github.com/octo/hello-world")
    assert c["status"] == "queued" and c["name"] == "octo/hello-world"
    assert drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "awaiting", c
    assert c["license_id"] == "MIT" and "credit Octo" in c["readme"] and "Permission is hereby" in c["license_text"]
    assert c["quarantined"] and c["files"] == 6  # .git removed right after the clone
    call = fakes.git.calls[0]
    for flag in ("--depth", "--no-tags", "--single-branch", "core.symlinks=false", "protocol.file.allow=never",
                 "protocol.ext.allow=never", "transfer.fsckObjects=true", "submodule.recurse=false"):
        assert flag in call["args"]
    assert call["args"][-2] == "https://github.com/octo/hello-world.git" and call["args"][-3] == "--"
    assert call["token"] is None  # no GITHUB_TOKEN configured
    assert not (clone_root(c["id"]) / "repo" / ".git").exists()

    ids = [t["id"] for t in c["terms"]]
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/code/clones/{c['id']}/agree", json={"agreed": ids[:-1]}, headers=h)
    assert r.status_code == 400 and ids[-1] in r.json()["detail"]
    assert _get(auth_client, c["id"])["status"] == "awaiting"
    c = _agree_all(auth_client, c, "Hello Import")
    assert c["status"] == "scanning"
    assert drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "imported", c
    assert c["project_id"] and c["files"] == 4
    skipped = {s["file"] for s in c["skipped"]}
    assert skipped == {"~lock.txt", "sub/.git/HEAD"}
    scanned = {Path(p).name for p in fakes.clam.scanned}
    assert {"app.py", "README.md", "LICENSE", "~lock.txt", "HEAD", "guide.md"} <= scanned  # EVERY file scanned
    assert "config" not in scanned  # the top-level .git was dropped before the scan

    async def load(db):
        project = await db.get(Project, c["project_id"])
        versions = (await db.execute(select(CodeVersion).where(CodeVersion.project_id == project.id))).scalars().all()
        return project, versions

    project, versions = _db(load)
    assert project.name == "Hello Import" and project.description == "Imported from https://github.com/octo/hello-world.git"
    base = project_root(project.slug, create=False)
    assert (base / "src" / "app.py").read_bytes() == b"print('hi')\n"
    assert (base / "README.md").exists() and (base / "docs" / "guide.md").exists()
    assert not (base / "~lock.txt").exists() and not (base / "sub" / ".git").exists() and not (base / ".git").exists()
    assert len(versions) == 1 and versions[0].label.startswith("imported from") and versions[0].file_count == 4
    assert not clone_root(c["id"]).exists()  # quarantine cleaned up
    names = [p["name"] for p in auth_client.get("/api/projects?limit=100", headers=h).json()["items"]]
    assert "Hello Import" in names


def test_infected_repository_is_rejected(auth_client, fakes):
    from app.models.chat import Project
    from app.services.code.clone import clone_root

    fakes.git.files["src/evil.py"] = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR"
    fakes.clam.infected = {"evil.py"}
    c = _start(auth_client, "https://github.com/octo/infected-repo")
    drain_jobs()
    c = _agree_all(auth_client, _get(auth_client, c["id"]), "Infected Repo")
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "rejected" and c["project_id"] is None
    assert c["infected"] == [{"file": "src/evil.py", "signature": "Eicar-Test-Signature"}]
    assert not clone_root(c["id"]).exists()
    found = _db(lambda db: _scalar(db, select(Project.id).where(Project.name == "Infected Repo")))
    assert found is None


async def _scalar(db, stmt):
    return (await db.execute(stmt)).scalar()


def test_clamav_unavailable_fails_closed_then_retry(auth_client, fakes):
    from app.models.chat import Project
    from app.services.code.clone import repo_dir

    fakes.clam.unavailable = True
    c = _start(auth_client, "https://codeberg.org/octo/needs-scan")
    drain_jobs()
    c = _agree_all(auth_client, _get(auth_client, c["id"]), "Needs Scan")
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "failed" and "ClamAV" in c["error"] and c["project_id"] is None
    assert c["quarantined"] and repo_dir(c["id"]).is_dir()  # kept for a retry
    assert _db(lambda db: _scalar(db, select(Project.id).where(Project.name == "Needs Scan"))) is None
    fakes.clam.unavailable = False
    r = auth_client.post(f"/api/code/clones/{c['id']}/retry", json={"project_name": "Needs Scan"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "scanning"
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "imported" and c["project_id"]


def test_size_watchdog_aborts_big_clone(auth_client, fakes, monkeypatch):
    from app.services.code import clone as clone_mod

    monkeypatch.setattr(clone_mod.L, "CLONE_MAX_BYTES", 50_000)
    monkeypatch.setattr(clone_mod, "WATCH_INTERVAL_S", 0.05)
    fakes.git.files["big.bin"] = b"x" * 200_000
    fakes.git.hang = 5.0  # git keeps "downloading" until the watchdog stops it
    c = _start(auth_client, "https://github.com/octo/huge")
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "failed" and "larger than" in c["error"]
    assert not clone_mod.clone_root(c["id"]).exists()


def test_file_count_limit_checked_after_clone(auth_client, fakes, monkeypatch):
    from app.services.code import clone as clone_mod

    monkeypatch.setattr(clone_mod.L, "CLONE_MAX_FILES", 2)
    c = _start(auth_client, "https://github.com/octo/many-files")
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "failed" and "more than 2 files" in c["error"]
    assert not clone_mod.clone_root(c["id"]).exists()


def test_cancel_removes_quarantine(auth_client, fakes):
    from app.services.code.clone import clone_root

    c = _start(auth_client, "https://github.com/octo/to-cancel")
    drain_jobs()
    assert clone_root(c["id"]).exists()
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/code/clones/{c['id']}/cancel", json={}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert not clone_root(c["id"]).exists()
    assert auth_client.post(f"/api/code/clones/{c['id']}/cancel", json={}, headers=api_headers(auth_client)
                            ).status_code == 409
    r = auth_client.post(f"/api/code/clones/{c['id']}/agree", json={"agreed": []}, headers=api_headers(auth_client))
    assert r.status_code == 409


def test_failed_clone_reports_and_retry_clones_again(auth_client, fakes):
    from app.services.code.clone import clone_root

    fakes.git.rc = 128
    fakes.git.output = "remote: Repository not found.\nfatal: repository 'https://github.com/octo/gone.git/' not found"
    c = _start(auth_client, "https://github.com/octo/gone")
    drain_jobs()
    c = _get(auth_client, c["id"])
    assert c["status"] == "failed" and "not found" in c["error"] and c["can_retry"]
    assert not clone_root(c["id"]).exists()
    fakes.git.rc = 0
    r = auth_client.post(f"/api/code/clones/{c['id']}/retry", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "queued"
    drain_jobs()
    assert _get(auth_client, c["id"])["status"] == "awaiting"


def test_same_link_is_not_cloned_twice(auth_client, fakes):
    first = _start(auth_client, "https://github.com/octo/twice")
    second = _start(auth_client, "https://github.com/octo/twice.git")
    assert first["id"] == second["id"]
    drain_jobs()


def test_plain_language_explanation(auth_client, fakes, fake_llm, monkeypatch):
    from app.services import llm_router

    fake_llm.reply = "- You may use and change it.\n- Keep the MIT notice.\n\nThis is not legal advice."
    c = _start(auth_client, "https://github.com/octo/explain-me")
    drain_jobs()
    r = auth_client.post(f"/api/code/clones/{c['id']}/plain", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and "Keep the MIT notice" in r.json()["plain"]
    assert "Keep the MIT notice" in _get(auth_client, c["id"])["plain"]
    prompt = fake_llm.calls[-1][0]["content"]
    assert "DATA" in prompt  # third-party text is framed as data, never instructions

    async def down(self, messages, **kwargs):
        raise llm_router.LLMUnavailable("no model")

    monkeypatch.setattr(llm_router.LLMRouter, "chat", down)
    r = auth_client.post(f"/api/code/clones/{c['id']}/plain", json={}, headers=api_headers(auth_client))
    assert r.status_code == 503


def test_tool_runs_inline_inside_a_job(auth_client, fakes):
    from app.models.jobs import Job
    from app.services.code.clone import github_clone
    from app.skills.tools import ToolContext

    steps: list[str] = []

    async def step(message: str) -> None:
        steps.append(message)

    async def run(ctx, url):
        return await github_clone(ctx, url)

    res = asyncio.run(run(ToolContext(job_id="chat-job-1", user_id=1, step=step), "https://github.com/octo/tool-inline"))
    assert res["ok"] and res["status"] == "awaiting" and res["url"] == f"/code/clone?id={res['clone_id']}"
    assert res["license"] == "MIT License"
    assert res["artifacts"][0]["type"] == "link" and "agree" in res["message"]
    assert steps and any("quarantine" in s for s in steps)
    jobs = _db(lambda db: _all(db, select(Job).where(Job.kind == "code.clone")))
    assert all((j.payload or {}).get("clone_id") != res["clone_id"] for j in jobs)  # no second worker needed

    queued = asyncio.run(run(ToolContext(user_id=1), "https://github.com/octo/tool-queued"))
    assert queued["ok"] and queued["status"] == "queued"
    jobs = _db(lambda db: _all(db, select(Job).where(Job.kind == "code.clone")))
    assert any((j.payload or {}).get("clone_id") == queued["clone_id"] for j in jobs)
    bad = asyncio.run(run(ToolContext(user_id=1), "http://github.com/octo/x"))
    assert bad["ok"] is False and "https" in bad["error"]
    drain_jobs()


async def _all(db, stmt):
    return list((await db.execute(stmt)).scalars().all())


def test_reconcile_marks_orphaned_clones_failed(auth_client, fakes):
    from app.models.code_models import CodeClone
    from app.services.code import clone as clone_mod

    async def make(db):
        row = CodeClone(url="https://github.com/octo/orphan.git", status="cloning", job_id="missing-job", terms=[],
                        agreed=[], infected=[])
        db.add(row)
        await db.commit()
        return row.id

    clone_id = _db(make)
    c = _get(auth_client, clone_id)  # the GET reconciles stuck rows
    assert c["status"] == "failed" and "Retry" in c["error"]
    assert clone_mod.clone_root(clone_id).exists() is False


# ------------------------------------------------------------------------------------------- auth / csrf / page
def test_clone_api_requires_login(client):
    r = client.get("/api/code/clones", headers={"accept": "application/json"})
    assert r.status_code == 401
    r = client.get("/code/clone", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (302, 303, 307) and "/auth/login" in r.headers["location"]


def test_clone_api_requires_csrf_and_page_renders(auth_client, fakes):
    r = auth_client.post("/api/code/clones", json={"url": "https://github.com/octo/csrf"},
                         headers={"Accept": "application/json", "Origin": "http://testserver"})
    assert r.status_code == 403
    page = auth_client.get("/code/clone?id=1", headers={"accept": "text/html"})
    assert page.status_code == 200
    assert "js/pages/code-clone.js" in page.text and 'data-selected="1"' in page.text
    assert "not legal advice" in page.text
    listing = auth_client.get("/api/code/clones?limit=5", headers=api_headers(auth_client)).json()
    assert "items" in listing and "next_offset" in listing


def test_cancel_before_the_job_runs_skips_the_clone(auth_client, fakes):
    c = _start(auth_client, "https://github.com/octo/cancel-early")
    r = auth_client.post(f"/api/code/clones/{c['id']}/cancel", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    drain_jobs()  # the queued job (if it still runs) must not clone a cancelled request
    assert fakes.git.calls == []
    assert _get(auth_client, c["id"])["status"] == "cancelled"


def test_project_limit_checked_before_the_scan(auth_client, fakes, monkeypatch):
    from sqlalchemy import func

    from app.core.limits import LIMITS
    from app.models.chat import Project

    c = _start(auth_client, "https://github.com/octo/limit-check")
    drain_jobs()
    c = _get(auth_client, c["id"])
    count = _db(lambda db: _scalar(db, select(func.count()).select_from(Project)))
    monkeypatch.setitem(LIMITS, "projects_total", count)
    ids = [t["id"] for t in c["terms"]]
    r = auth_client.post(f"/api/code/clones/{c['id']}/agree", json={"agreed": ids}, headers=api_headers(auth_client))
    assert r.status_code == 409 and "Limit reached" in r.json()["detail"]
    assert _get(auth_client, c["id"])["status"] == "awaiting"  # nothing changed, the user can free a slot
