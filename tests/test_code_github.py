"""Git & GitHub of the coding agent: guards, approval before any git, token only in the push call's environment,
secret scan, safe .gitignore (+ version), no-reply e-mail, never forced, create repo, read-only viewer, auth/CSRF.

GitHub's API is faked at ``safe_http.safe_request``; git runs for real on local folders (init, ls-files, add,
commit...) except ``git push``, which is intercepted - no network is used."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import api_headers, drain_jobs

TOKEN = "ghp_" + "T" * 36
GIT = shutil.which("git") or "git"
LOGIN = "octo"
USER_ID = 4242
NOREPLY = f"{USER_ID}+{LOGIN}@users.noreply.github.com"


# ------------------------------------------------------------------ fakes
class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.repos: dict[str, dict[str, Any]] = {}
        self.orgs = {"acme"}

    def add_repo(self, full: str, **extra: Any) -> dict[str, Any]:
        owner, name = full.split("/")
        repo = {"full_name": full, "name": name, "owner": {"login": owner, "type": "Organization" if owner in self.orgs
                                                           else "User"},
                "private": True, "fork": False, "archived": False, "description": "", "language": "Python",
                "stargazers_count": 0, "forks_count": 0, "open_issues_count": 0, "topics": [], "license": None,
                "default_branch": "main", "html_url": f"https://github.com/{full}",
                "pushed_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:00:00Z", "size": 10}
        repo.update(extra)
        self.repos[full.lower()] = repo
        return repo

    async def __call__(self, method: str, url: str, *, headers: dict[str, str] | None = None, data: Any = None,
                       json_body: Any = None, timeout: float = 20.0, max_bytes: int = 0, allow_private: bool = False,
                       follow_redirects: bool = True) -> Any:
        from app.services.safe_http import SafeResponse

        parts = urlsplit(url)
        path = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.calls.append({"method": method, "url": url, "path": path, "headers": dict(headers or {}),
                           "json": json_body, "query": query})
        assert parts.hostname == "api.github.com"
        assert (headers or {}).get("Authorization") == f"Bearer {TOKEN}"

        def reply(status: int, body: Any, raw: bool = False) -> SafeResponse:
            content = body.encode() if raw else json.dumps(body).encode()
            return SafeResponse(status, {"content-type": "application/json"}, content, url)

        if method == "GET" and path == "/user":
            return reply(200, {"login": LOGIN, "id": USER_ID, "name": "Octo Cat", "html_url": f"https://github.com/{LOGIN}",
                               "followers": 3, "following": 1, "public_repos": 2, "total_private_repos": 1,
                               "created_at": "2020-01-01T00:00:00Z"})
        if method == "GET" and path.startswith("/users/") and path.endswith("/events"):
            return reply(200, [{"type": "PushEvent", "payload": {"size": 3}, "created_at": "2026-12-10T00:00:00Z"},
                               {"type": "PullRequestEvent", "payload": {"action": "opened"},
                                "created_at": "2026-12-11T00:00:00Z"}])
        if method == "GET" and path.startswith("/users/"):
            name = path.split("/")[2]
            return reply(200, {"login": name, "type": "Organization" if name in self.orgs else "User"})
        if method == "GET" and path == "/user/repos":
            items = list(self.repos.values())
            page = int(query.get("page", "1"))
            per = int(query.get("per_page", "100"))
            return reply(200, items[(page - 1) * per: page * per])
        if method == "POST" and (path == "/user/repos" or path.startswith("/orgs/")):
            owner = LOGIN if path == "/user/repos" else path.split("/")[2]
            full = f"{owner}/{json_body['name']}"
            if full.lower() in self.repos:
                return reply(422, {"message": "Repository creation failed.",
                                   "errors": [{"message": "name already exists on this account"}]})
            repo = self.add_repo(full, private=json_body.get("private", True),
                                 description=json_body.get("description", ""))
            return reply(201, repo)
        if method == "GET" and path == "/search/issues":
            return reply(200, {"total_count": 2, "items": []})
        if method == "GET" and path == "/notifications":
            return reply(200, [{"id": "1"}])
        if method == "GET" and path.startswith("/repos/"):
            bits = path.split("/")
            full = f"{bits[2]}/{bits[3]}".lower()
            repo = self.repos.get(full)
            if repo is None:
                return reply(404, {"message": "Not Found"})
            rest = bits[4:]
            if not rest:
                return reply(200, repo)
            if rest[0] == "readme":
                return reply(200, "# Hello\n\nSome **README** text", raw=True)
            if rest[0] == "commits":
                return reply(200, [{"sha": "a" * 40, "html_url": "https://github.com/x/y/commit/a",
                                    "commit": {"message": "First commit\n\nbody",
                                               "author": {"name": "Octo", "date": "2026-12-01T10:00:00Z"}}}])
            if rest[0] == "contents":
                sub = "/".join(rest[1:])
                if not sub:
                    return reply(200, [{"name": "src", "path": "src", "type": "dir", "size": 0},
                                       {"name": "README.md", "path": "README.md", "type": "file", "size": 30}])
                return reply(200, {"name": sub.rsplit("/", 1)[-1], "path": sub, "size": 12, "encoding": "base64",
                                   "content": base64.b64encode(b"print('hi')\n").decode(),
                                   "html_url": f"https://github.com/{full}/blob/main/{sub}"})
        return reply(404, {"message": "Not Found"})


def _sub(args: list[str]) -> str:
    i = 1  # args[0] is the git executable
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-c", "-C") else 1
    return args[i] if i < len(args) else ""


@pytest.fixture
def github(monkeypatch) -> FakeGitHub:
    from app.services import safe_http
    from app.services.code import github_api

    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github_api.clear_cache()
    fake = FakeGitHub()
    monkeypatch.setattr(safe_http, "safe_request", fake)
    yield fake
    github_api.clear_cache()


@pytest.fixture
def git_spy(monkeypatch):
    from app.services.code import gitcore
    from app.services.code.procs import ProcResult

    real = gitcore.run_process
    spy = SimpleNamespace(calls=[], push_result=None)

    async def fake(args, *, timeout, env=None, cwd=None, max_output=200_000, on_line=None, kill_cmd=None,
                   stdin_data=None):
        args = [str(a) for a in args]
        spy.calls.append({"args": args, "env": dict(env or {}), "cwd": cwd, "sub": _sub(args)})
        if _sub(args) == "push":
            return spy.push_result or ProcResult(
                0, "To https://github.com/octo/demo.git\n*\tHEAD:refs/heads/main\t[new branch]\nDone")
        return await real(args, timeout=timeout, env=env, cwd=cwd, max_output=max_output, on_line=on_line,
                          kill_cmd=kill_cmd, stdin_data=stdin_data)

    monkeypatch.setattr(gitcore, "run_process", fake)
    return spy


_CREATED: list[Path] = []


def _rmtree(path: Path) -> None:
    def onexc(func: Any, target: str, _exc: BaseException) -> None:  # git objects are read-only on Windows
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onexc=onexc)


@pytest.fixture(scope="module", autouse=True)
def _restore_legal_acceptance():
    """Logging in accepts the legal notice; put the account back as it was so module order never matters."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.user import User

    async def read() -> dict[int, Any]:
        async with get_sessionmaker()() as db:
            return {u.id: u.legal_accepted for u in (await db.execute(select(User))).scalars().all()}

    async def write(before: dict[int, Any]) -> None:
        async with get_sessionmaker()() as db:
            for u in (await db.execute(select(User))).scalars().all():
                u.legal_accepted = before.get(u.id)
            await db.commit()

    try:
        before = asyncio.run(read())
    except Exception:  # tables not created yet (first module of the session): nobody accepted anything
        before = {}
    yield
    asyncio.run(write(before))


@pytest.fixture(autouse=True)
def _clean_created_folders():
    """Remove the folders these tests create, so other test modules see a clean workspace."""
    yield
    while _CREATED:
        _rmtree(_CREATED.pop())


@pytest.fixture
def gclient(auth_client):
    """Logged-in client. Files the coding agent writes straight into project folders are not registered with the
    Files module, whose startup integrity check would otherwise lock the app (423) for the rest of the session."""
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    return auth_client


def _project(gclient, name: str, files: dict[str, str]) -> dict[str, Any]:
    from app.services.code.paths import project_root

    r = gclient.post("/api/projects", json={"name": name}, headers=api_headers(gclient))
    assert r.status_code == 200, r.text
    proj = r.json()
    base = project_root(proj["slug"])
    _CREATED.append(base)
    for rel, text in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    proj["path"] = base
    return proj


def _ctx(**kw: Any) -> Any:
    from app.skills.tools import ToolContext

    return ToolContext(user_id=1, **kw)


def _approvals(kind: str) -> list[Any]:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def run() -> list[Any]:
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Approval).where(Approval.kind == kind)
                                          .order_by(Approval.id))).scalars().all())

    return asyncio.run(run())


def _basic(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


# ------------------------------------------------------------------ guards
@pytest.mark.parametrize("args", [
    ["push", "--force", "origin", "main"], ["push", "-f", "origin", "main"], ["push", "--mirror", "origin"],
    ["push", "--delete", "origin", "x"], ["push", "-d", "origin", "x"], ["push", "origin", "+main"],
    ["push", "origin", ":main"], ["push", "origin", "+HEAD:refs/heads/main"], ["push", "--force-with-lease"],
    ["push", "origin", "main:"], ["reset", "--hard"], ["filter-branch"], ["branch", "-D", "x"],
])
def test_git_guard_refuses_destructive_commands(args):
    from app.services.code.gitcore import GitRefused, guard_git_args

    with pytest.raises(GitRefused):
        guard_git_args(args)


def test_git_guard_allows_the_push_we_build():
    from app.services.code.gitcore import guard_git_args

    guard_git_args(["push", "--porcelain", "https://github.com/octo/demo.git", "HEAD:refs/heads/main"])
    guard_git_args(["-c", "user.name=Elvin Ace", "-c", f"user.email={NOREPLY}", "commit", "--message=x"])


@pytest.mark.parametrize("method,path", [("DELETE", "/repos/octo/demo"), ("PATCH", "/repos/octo/demo"),
                                         ("PUT", "/repos/octo/demo/contents/a.py"), ("POST", "/repos/octo/demo/forks"),
                                         ("POST", "/graphql"), ("DELETE", "/repos/octo/demo/releases/1"),
                                         ("POST", "/repos/octo/demo/transfer")])
def test_github_api_guard_refuses_writes(method, path):
    from app.services.code.gitcore import GitRefused, guard_github_api

    with pytest.raises(GitRefused):
        guard_github_api(method, path)


def test_github_api_guard_allows_reads_and_create():
    from app.services.code.gitcore import guard_github_api

    for method, path in [("GET", "/user"), ("GET", "/repos/a/b/readme"), ("POST", "/user/repos"),
                         ("POST", "/orgs/acme/repos")]:
        guard_github_api(method, path)


def test_request_refuses_destructive_call_before_any_network(github):
    from app.services.code import github_api
    from app.services.code.gitcore import GitRefused

    with pytest.raises(GitRefused):
        asyncio.run(github_api.request("DELETE", "/repos/octo/demo"))
    assert github.calls == []


# ------------------------------------------------------------------ .gitignore + config safety
def test_gitignore_matcher_follows_git_rules():
    from app.services.code.gitops import is_ignored, parse_gitignore

    rules = [("", parse_gitignore("*.log\n!keep.log\nbuild/\n/top.txt\ndocs/**/secret.md\n.env.*\n!.env.example\n")),
             ("sub", parse_gitignore("local.txt\n"))]
    assert is_ignored("a.log", False, rules) and not is_ignored("keep.log", False, rules)
    assert is_ignored("x/y/z.log", False, rules)
    assert is_ignored("build", True, rules) and not is_ignored("build", False, rules)
    assert is_ignored("top.txt", False, rules) and not is_ignored("x/top.txt", False, rules)
    assert is_ignored("docs/a/b/secret.md", False, rules) and is_ignored("docs/secret.md", False, rules)
    assert is_ignored(".env.local", False, rules) and not is_ignored(".env.example", False, rules)
    assert is_ignored("sub/local.txt", False, rules) and not is_ignored("local.txt", False, rules)


def test_safe_gitignore_is_merged_never_dropping_user_lines(tmp_path):
    from app.services.code.gitops import gitignore_additions, merge_gitignore

    (tmp_path / ".gitignore").write_text("# mine\n*.sqlite\n.env\n", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    existing, adds = gitignore_additions(tmp_path)
    assert ".env" not in adds and ".env.*" in adds and "*.pem" in adds and "node_modules/" in adds
    assert adds.index("!.env.example") == adds.index(".env.*") + 1
    assert "dist/" not in adds and "build/" in adds  # an existing dist/ folder is never silently ignored
    merged = merge_gitignore(existing, adds)
    assert merged.startswith("# mine\n*.sqlite\n.env\n") and "Added by Elvin Ace" in merged


def test_dangerous_repo_config_is_refused(tmp_path):
    from app.services.code.gitops import repo_config_problems

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
                                              '[remote "origin"]\n\turl = https://github.com/a/b.git\n',
                                              encoding="utf-8")
    assert repo_config_problems(tmp_path) == []
    for bad in ("[core]\n\tfsmonitor = evil.exe\n", '[filter "x"]\n\tclean = evil\n', "[http]\n\tproxy = http://x\n",
                '[url "https://evil.example/"]\n\tinsteadOf = https://github.com/\n', "[include]\n\tpath = ../x\n"):
        (tmp_path / ".git" / "config").write_text(bad, encoding="utf-8")
        assert repo_config_problems(tmp_path), bad


# ------------------------------------------------------------------ push
def test_push_needs_approval_then_runs_git_safely(gclient, github, git_spy):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeGithubRepo, CodeVersion
    from app.services.code import gitops

    proj = _project(gclient, "Push Demo", {
        "app.py": "print('hello')\n", "README.md": "# Demo\n",
        ".env": f"GITHUB_TOKEN={TOKEN}\nSECRET_KEY=abcdefghijklmnop\n",  # must never be committed
        "node_modules/lib/index.js": "module.exports = 1\n", "src/util.py": "X = 1\n"})
    result = asyncio.run(gitops.github_push(_ctx(), repo="demo", project=proj["id"], message="First push"))
    assert result["ok"] is True and result["pending_approval"]
    assert git_spy.calls == []  # NOTHING ran before the approval
    appr = _approvals("github.push")[-1]
    assert appr.id == result["pending_approval"] and appr.status == "pending" and appr.risk == "high"
    items = "\n".join(appr.preview["items"])
    assert "octo/demo (private) - will be CREATED" in items and NOREPLY in items and "no secrets found" in items
    assert ".gitignore: will add" in items and "never forced" in items
    assert "app.py" in appr.preview["text"] and ".env" not in appr.preview["text"].split()
    assert "node_modules" not in appr.preview["text"]
    assert not (proj["path"] / ".git").exists() and not (proj["path"] / ".gitignore").exists()

    r = gclient.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=api_headers(gclient))
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    ran = drain_jobs()
    assert ran
    subs = [c["sub"] for c in git_spy.calls]
    order = [subs.index(s) for s in ("init", "ls-files", "add", "commit", "push")]
    assert order == sorted(order), subs
    assert subs.count("push") == 1
    push_calls = [c for c in git_spy.calls if c["sub"] == "push"]
    for call in git_spy.calls:
        joined = " ".join(call["args"])
        assert TOKEN not in joined and _basic(TOKEN) not in joined  # never in argv
        env_blob = json.dumps(call["env"])
        if call in push_calls:
            assert _basic(TOKEN) in env_blob  # only the push call carries it, in its environment
        else:
            assert _basic(TOKEN) not in env_blob and TOKEN not in env_blob
        assert "--force" not in call["args"] and "-f" not in call["args"]
    push = push_calls[0]["args"]
    assert push[-2] == "https://github.com/octo/demo.git" and push[-1] == "HEAD:refs/heads/main"
    commit = next(c["args"] for c in git_spy.calls if c["sub"] == "commit")
    assert f"user.email={NOREPLY}" in commit and "--message=First push" in commit
    # the repository was created first (only allowed write) and nothing else was written on GitHub
    writes = [c for c in github.calls if c["method"] != "GET"]
    assert [(c["method"], c["path"]) for c in writes] == [("POST", "/user/repos")]
    assert writes[0]["json"]["name"] == "demo" and writes[0]["json"]["private"] is True
    # safe .gitignore written and versioned; .env and node_modules were not committed
    gitignore = (proj["path"] / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore.splitlines() and "node_modules/" in gitignore
    committed = subprocess.run([GIT, "ls-files"], cwd=proj["path"], capture_output=True, text=True,  # noqa: S603
                               check=True).stdout.split()
    assert "app.py" in committed and "src/util.py" in committed and ".gitignore" in committed
    assert ".env" not in committed and not any(p.startswith("node_modules") for p in committed)
    config = (proj["path"] / ".git" / "config").read_text(encoding="utf-8")
    assert TOKEN not in config and "extraheader" not in config.lower()

    async def rows() -> tuple[Any, Any]:
        async with get_sessionmaker()() as db:
            repo = (await db.execute(select(CodeGithubRepo).where(CodeGithubRepo.project_id == proj["id"])))\
                .scalar_one()
            version = (await db.execute(select(CodeVersion).where(CodeVersion.project_id == proj["id"])
                                        .order_by(CodeVersion.version_no.desc()))).scalars().first()
            return repo, version

    repo, version = asyncio.run(rows())
    head = subprocess.run([GIT, "rev-parse", "HEAD"], cwd=proj["path"], capture_output=True,  # noqa: S603
                          text=True, check=True).stdout.strip()
    assert repo.full_name == "octo/demo" and repo.last_commit == head and repo.last_push_at is not None
    assert version is not None and "gitignore" in version.label.lower()


def test_secret_in_project_refuses_push_without_approval(gclient, github, git_spy):
    from app.services.code import gitops

    proj = _project(gclient, "Leaky", {"config.py": 'AWS_KEY = "AKIAABCDEFGHIJKLMNOP"\n', "a.py": "x = 1\n"})
    before = len(_approvals("github.push"))
    result = asyncio.run(gitops.github_push(_ctx(), repo="leaky", project=proj["id"]))
    assert result["ok"] is False and "secret" in result["error"].lower()
    assert result["secrets"][0]["file"] == "config.py" and "AKIAABCDEFGHIJKLMNOP" not in json.dumps(result)
    assert len(_approvals("github.push")) == before and git_spy.calls == []
    r = gclient.post(f"/api/code/projects/{proj['id']}/github/push", json={"repo": "leaky"},
                         headers=api_headers(gclient))
    assert r.status_code == 422 and r.json()["secrets"]


def test_rejected_push_is_reported_and_never_forced(gclient, github, git_spy):
    from app.models.jobs import Job
    from app.services.code import gitops
    from app.services.code.procs import ProcResult

    github.add_repo("octo/existing", private=False)
    proj = _project(gclient, "Diverged", {"main.py": "print(1)\n"})
    result = asyncio.run(gitops.github_push(_ctx(), repo="octo/existing", project=proj["id"], create=False))
    assert result["ok"], result
    appr = _approvals("github.push")[-1]
    assert "(public) - exists" in "\n".join(appr.preview["items"])
    git_spy.push_result = ProcResult(1, "To https://github.com/octo/existing.git\n!\tHEAD:refs/heads/main\t"
                                        "[rejected] (non-fast-forward)\nDone\nerror: failed to push some refs")
    decided = gclient.post(f"/api/approvals/{appr.id}", json={"approve": True}, headers=api_headers(gclient))
    assert decided.status_code == 200
    job_id = decided.json()["result"]["queued"]
    drain_jobs()
    pushes = [c for c in git_spy.calls if c["sub"] == "push"]
    assert len(pushes) == 1 and not any(a.startswith(("--force", "+")) or a == "-f" for a in pushes[0]["args"])
    assert not [c for c in github.calls if c["method"] == "POST"]  # existing repo: nothing created

    from app.db.session import get_sessionmaker

    async def the_job() -> Job:
        async with get_sessionmaker()() as db:
            return await db.get(Job, job_id)

    job = asyncio.run(the_job())
    assert job.status == "failed" and "non-fast-forward" in job.error and "never force" in job.error


def test_secret_in_earlier_commits_refuses_push(gclient, github, git_spy):
    from app.models.jobs import Job
    from app.services.code import gitops

    proj = _project(gclient, "History Leak", {"app.py": "print(1)\n"})
    base = proj["path"]
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([GIT, "init", "-q", "-b", "main"], cwd=base, check=True)  # noqa: S603
    (base / "creds.txt").write_text('password = "hunter2hunter2"\n', encoding="utf-8")
    subprocess.run([GIT, *ident, "add", "-A"], cwd=base, check=True)  # noqa: S603
    subprocess.run([GIT, *ident, "commit", "-qm", "oops"], cwd=base, check=True)  # noqa: S603
    (base / "creds.txt").unlink()
    subprocess.run([GIT, *ident, "add", "-A"], cwd=base, check=True)  # noqa: S603
    subprocess.run([GIT, *ident, "commit", "-qm", "remove it"], cwd=base, check=True)  # noqa: S603
    result = asyncio.run(gitops.github_push(_ctx(), repo="history", project=proj["id"]))
    assert result["ok"], result  # the current files are clean: the preview cannot see the history
    decided = gclient.post(f"/api/approvals/{result['pending_approval']}", json={"approve": True},
                           headers=api_headers(gclient))
    job_id = decided.json()["result"]["queued"]
    drain_jobs()

    async def the_job() -> Job:
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            return await db.get(Job, job_id)

    job = asyncio.run(the_job())
    assert job.status == "failed" and "earlier commits" in job.error
    assert not [c for c in git_spy.calls if c["sub"] == "push"]


def test_history_findings_parser():
    from app.services.code.gitops import history_findings

    log = ("commit abc\ndiff --git a/.env b/.env\nnew file mode 100644\n--- /dev/null\n+++ b/.env\n@@ -0,0 +1 @@\n"
           "+API_KEY=abcdefghijklmnopqrstuvwxyz\ndiff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
           "@@ -1 +1 @@\n-old = 1\n+token = \"ghp_" + "a" * 36 + "\"\n")
    found = history_findings(log)
    files = {f["file"] for f in found}
    assert ".env (in git history)" in files and "app.py (in git history)" in files
    assert all("ghp_" + "a" * 36 not in f["excerpt"] for f in found)


def test_push_inside_a_job_waits_for_the_decision(gclient, github, git_spy):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.services import approvals
    from app.services.code import gitops

    proj = _project(gclient, "Inline Push", {"x.py": "print(2)\n"})
    steps: list[str] = []

    async def step(msg: str) -> None:
        steps.append(msg)

    async def run() -> tuple[dict[str, Any], str]:
        task = asyncio.create_task(gitops.github_push(_ctx(job_id="job-inline-1", step=step), repo="inline",
                                                      project=proj["id"]))
        appr_id = None
        for _ in range(200):
            await asyncio.sleep(0.05)
            async with get_sessionmaker()() as db:
                from sqlalchemy import select

                row = (await db.execute(select(Approval).where(Approval.job_id == "job-inline-1"))).scalar_one_or_none()
                if row is not None:
                    appr_id = row.id
                    break
        assert appr_id is not None
        assert not [c for c in git_spy.calls if c["sub"] == "push"]  # still waiting: nothing pushed
        async with get_sessionmaker()() as db:
            await approvals.decide(db, appr_id, True, user_id=1)
        result = await asyncio.wait_for(task, timeout=60)
        async with get_sessionmaker()() as db:
            status = (await db.get(Approval, appr_id)).status
        return result, status

    result, status = asyncio.run(run())
    assert result["ok"] is True and result["repo"] == "octo/inline" and result["artifacts"][0]["type"] == "link"
    assert status == "executed"
    assert any("approval" in s.lower() for s in steps) and any("never forced" in s for s in steps)


def test_declined_push_does_nothing(gclient, github, git_spy):
    from app.services.code import gitops

    proj = _project(gclient, "Declined", {"x.py": "print(3)\n"})
    result = asyncio.run(gitops.github_push(_ctx(), repo="declined", project=proj["id"]))
    r = gclient.post(f"/api/approvals/{result['pending_approval']}", json={"approve": False},
                         headers=api_headers(gclient))
    assert r.status_code == 200 and r.json()["status"] == "declined"
    drain_jobs()
    assert git_spy.calls == [] and not [c for c in github.calls if c["method"] == "POST"]


# ------------------------------------------------------------------ create repository
def test_create_repo_needs_approval_then_posts_user_repos(gclient, github):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeGithubRepo
    from app.services.code import gitops

    result = asyncio.run(gitops.github_create_repo(_ctx(), name="fresh-repo", private=True, description="New"))
    assert result["ok"] and result["pending_approval"]
    assert not [c for c in github.calls if c["method"] == "POST"]
    appr = _approvals("github.create_repo")[-1]
    assert appr.risk == "medium" and "octo/fresh-repo" in "\n".join(appr.preview["items"])
    assert gclient.post(f"/api/approvals/{appr.id}", json={"approve": True},
                            headers=api_headers(gclient)).json()["status"] == "executed"
    drain_jobs()
    posts = [c for c in github.calls if c["method"] == "POST"]
    assert len(posts) == 1 and posts[0]["path"] == "/user/repos"
    assert posts[0]["json"] == {"name": "fresh-repo", "private": True, "description": "New", "auto_init": False}

    async def row() -> Any:
        async with get_sessionmaker()() as db:
            return (await db.execute(select(CodeGithubRepo).where(CodeGithubRepo.full_name == "octo/fresh-repo")))\
                .scalar_one()

    assert asyncio.run(row()).private is True
    again = asyncio.run(gitops.github_create_repo(_ctx(), name="fresh-repo"))
    assert again["ok"] is False and "already exists" in again["error"]
    bad = asyncio.run(gitops.github_create_repo(_ctx(), name="bad name!"))
    assert bad["ok"] is False


def test_create_repo_from_the_git_page_links_the_project(gclient, github):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeGithubRepo

    proj = _project(gclient, "Linked Repo", {"a.py": "x = 1\n"})
    r = gclient.post("/api/code/github/repos", json={"name": "linked", "private": False, "project_id": proj["id"]},
                     headers=api_headers(gclient))
    assert r.status_code == 200 and r.json()["pending_approval"], r.text
    assert gclient.post(f"/api/approvals/{r.json()['pending_approval']}", json={"approve": True},
                        headers=api_headers(gclient)).json()["status"] == "executed"
    drain_jobs()

    async def row() -> Any:
        async with get_sessionmaker()() as db:
            return (await db.execute(select(CodeGithubRepo).where(CodeGithubRepo.full_name == "octo/linked")))\
                .scalar_one()

    linked = asyncio.run(row())
    assert linked.project_id == proj["id"] and linked.private is False and linked.last_push_at is None
    pushes = gclient.get(f"/api/code/github/pushes?project_id={proj['id']}", headers=api_headers(gclient)).json()
    assert [p["full_name"] for p in pushes["items"]] == ["octo/linked"]
    bad = gclient.post("/api/code/github/repos", json={"name": "x", "project_id": 999999},
                       headers=api_headers(gclient))
    assert bad.status_code == 422 and "project not found" in bad.json()["detail"]


def test_missing_token_is_a_clean_error(gclient, monkeypatch):
    from app.core.config import get_settings
    from app.services.code import gitops

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(get_settings(), "GITHUB_TOKEN", None)
    proj = _project(gclient, "No Token", {"a.py": "x = 1\n"})
    assert asyncio.run(gitops.github_push(_ctx(), repo="x", project=proj["id"])) == \
        {"ok": False, "error": "GITHUB_TOKEN is not configured in .env"}
    assert asyncio.run(gitops.github_create_repo(_ctx(), name="x"))["error"] == "GITHUB_TOKEN is not configured in .env"
    r = gclient.post(f"/api/code/projects/{proj['id']}/github/push", json={"repo": "x"},
                         headers=api_headers(gclient))
    assert r.status_code == 409 and r.json()["detail"] == "GITHUB_TOKEN is not configured in .env"
    assert gclient.get("/api/code/github/account", headers=api_headers(gclient)).json()["configured"] is False


def test_push_folder_outside_projects_and_bad_folders(gclient, github, git_spy):
    from app.services import workspace
    from app.services.code import gitops

    folder = workspace.resolve("code/tools-demo")
    folder.mkdir(parents=True, exist_ok=True)
    _CREATED.append(folder)
    (folder / "tool.py").write_text("print('tool')\n", encoding="utf-8")
    result = asyncio.run(gitops.github_push(_ctx(), repo="tools", folder="code/tools-demo"))
    items = "\n".join(_approvals("github.push")[-1].preview["items"])
    assert result["ok"] and "workspace folder code/tools-demo" in items
    github.add_repo("octo/readonly", permissions={"push": False})
    assert "not allowed to push" in asyncio.run(gitops.github_push(_ctx(), repo="readonly",
                                                                   folder="code/tools-demo"))["error"]
    github.add_repo("octo/old", archived=True)
    assert "archived" in asyncio.run(gitops.github_push(_ctx(), repo="old", folder="code/tools-demo"))["error"]
    for bad in ("../outside", "projects", "code/does-not-exist", "C:/Windows"):
        res = asyncio.run(gitops.github_push(_ctx(), repo="tools", folder=bad))
        assert res["ok"] is False, bad
    assert git_spy.calls == []


# ------------------------------------------------------------------ API, pages, read-only viewer
def test_git_api_requires_auth_and_csrf(client, gclient, github):
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.get("/api/code/github/account", headers={"accept": "application/json"}).status_code == 401
    assert anon.get("/api/code/github/repos", headers={"accept": "application/json"}).status_code == 401
    proj = _project(gclient, "Csrf Git", {"a.py": "x = 1\n"})
    r = gclient.post(f"/api/code/projects/{proj['id']}/github/push", json={"repo": "x"},
                         headers={"Origin": "http://testserver", "Accept": "application/json"})
    assert r.status_code == 403
    r = gclient.post("/api/code/github/repos", json={"name": "x"},
                         headers={"Origin": "http://testserver", "Accept": "application/json"})
    assert r.status_code == 403


def test_git_pages_and_status(gclient, github):
    proj = _project(gclient, "Page Git", {"a.py": "x = 1\n"})
    page = gclient.get(f"/code/p/{proj['id']}/git", headers={"accept": "text/html"})
    assert page.status_code == 200 and "Push this project to GitHub" in page.text
    assert "never deletes, archives, renames or force-pushes" in page.text and "code-git.js" in page.text
    gh_page = gclient.get("/code/github", headers={"accept": "text/html"})
    assert gh_page.status_code == 200 and "code-github.js" in gh_page.text
    status = gclient.get(f"/api/code/projects/{proj['id']}/git", headers=api_headers(gclient)).json()
    assert status["is_repo"] is False and status["token_configured"] is True and status["pushes"] == []


def test_github_overview_repos_and_viewer(gclient, github):
    github.add_repo("octo/alpha", description="", private=False, stargazers_count=5)
    github.add_repo("octo/beta", description="Beta tool", fork=True, private=True)
    github.add_repo("acme/gamma", description="Org repo", private=False,
                    license={"spdx_id": "MIT"}, topics=["x"])
    h = api_headers(gclient)
    data = gclient.get("/api/code/github/account", headers=h).json()
    assert data["account"]["login"] == LOGIN and data["stats"]["repos_total"] == 3
    assert data["stats"]["stars"] == 5 and data["stats"]["open_prs"] == 2
    assert data["stats"]["unread_notifications"] == 1 and data["stats"]["contributions_90d"]["commits"] == 3
    kinds = {s["kind"] for s in data["suggestions"] if s["repo"] == "octo/alpha"}
    assert {"description", "licence", "topics"} <= kinds
    forks = gclient.get("/api/code/github/repos?filter=forks", headers=h).json()
    assert [r["full_name"] for r in forks["items"]] == ["octo/beta"]
    org = gclient.get("/api/code/github/repos?filter=org", headers=h).json()
    assert [r["full_name"] for r in org["items"]] == ["acme/gamma"]
    search = gclient.get("/api/code/github/repos?q=beta%20tool", headers=h).json()
    assert search["total"] == 1
    paged = gclient.get("/api/code/github/repos?limit=2", headers=h).json()
    assert len(paged["items"]) == 2 and paged["next_offset"] == 2 and paged["total"] == 3
    readme = gclient.get("/api/code/github/repos/octo/alpha/readme", headers=h).json()
    assert readme["text"].startswith("# Hello")
    files = gclient.get("/api/code/github/repos/octo/alpha/files", headers=h).json()
    assert files["entries"][0]["type"] == "dir"
    one = gclient.get("/api/code/github/repos/octo/alpha/files?path=src/app.py", headers=h).json()
    assert one["file"]["text"] == "print('hi')\n"
    commits = gclient.get("/api/code/github/repos/octo/alpha/commits", headers=h).json()
    assert commits["items"][0]["message"] == "First commit"
    assert gclient.get("/api/code/github/repos/octo/alpha/files?path=../../etc", headers=h).status_code == 502
    assert gclient.get("/api/code/github/repos/bad!owner/x/readme", headers=h).status_code in (404, 502)
    # everything above was read-only
    assert {c["method"] for c in github.calls} == {"GET"}
