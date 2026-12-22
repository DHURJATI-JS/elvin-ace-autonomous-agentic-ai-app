"""Git & GitHub pages and APIs of the coding agent (included by app/routers/code.py).

Pages: ``/code/p/{id}/git`` (local repository, push with approval, create repository, push history) and
``/code/github`` (account, statistics, suggestions, every repository with search/filters, read-only viewer).
Every GitHub write goes through the permission dialog; the API itself never pushes or creates directly.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.guards import page, page_args
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.code_models import CodeGithubRepo
from app.services.code import github_api as gh
from app.services.code import gitops
from app.services.code.gitcore import GitRefused, current_github_token, token_source
from app.services.code.paths import project_root
from app.services.code.procs import which
from app.services.code.web import DISCLAIMER, project_or_404, project_page, rate_limit
from app.skills.tools import ToolContext

router = APIRouter(tags=["code"])


class PushBody(BaseModel):
    repo: str = Field(min_length=1, max_length=200)
    branch: str = Field(default="main", min_length=1, max_length=100)
    message: str = Field(default="", max_length=500)
    private: bool = True
    create: bool = True


class CreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    private: bool = True
    description: str = Field(default="", max_length=350)
    org: str | None = Field(default=None, max_length=39)
    project_id: int | None = None


def _refused(result: dict[str, Any], status: int = 422) -> JSONResponse:
    """An expected refusal (secrets found, no token, ...) - readable detail + the masked findings."""
    body: dict[str, Any] = {"detail": result.get("error") or "refused", "ok": False}
    if result.get("secrets"):
        body["secrets"] = result["secrets"]
    return JSONResponse(body, status_code=status)


def _gh_error(exc: Exception) -> HTTPException:
    if isinstance(exc, gh.GitHubNotConfigured):
        return HTTPException(409, gh.NOT_CONFIGURED)
    if isinstance(exc, GitRefused):
        return HTTPException(403, str(exc))
    status = getattr(exc, "status", None)
    return HTTPException(404 if status == 404 else 502, str(exc))


# ------------------------------------------------------------------ pages
@router.get("/code/p/{project_id}/git", response_class=HTMLResponse, include_in_schema=False)
async def git_page(project_id: int, user: CurrentUser, db: DbSession) -> Response:
    project = await project_or_404(db, project_id)
    token = await current_github_token()
    return project_page("code/git.html", project, "git", f"Git & GitHub · {project.name}",
                        {"token_configured": bool(token), "git_available": bool(which("git")),
                         "github_disclaimer": gitops.GITHUB_DISCLAIMER})


@router.get("/code/github", response_class=HTMLResponse, include_in_schema=False)
async def github_page(user: CurrentUser) -> Response:
    token = await current_github_token()
    return render("code/github.html", {"title": "GitHub", "configured": bool(token), "source": token_source(),
                                       "disclaimer": DISCLAIMER, "github_disclaimer": gitops.GITHUB_DISCLAIMER,
                                       "filters": gh.FILTERS})


# ------------------------------------------------------------------ project git
@router.get("/api/code/projects/{project_id}/git")
async def api_git_status(project_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    project = await project_or_404(db, project_id)
    status = await gitops.local_status(project_root(project.slug))
    rows = (await db.execute(select(CodeGithubRepo).where(CodeGithubRepo.project_id == project.id)
                             .order_by(CodeGithubRepo.updated_at.desc()).limit(20))).scalars().all()
    return {**status, "token_configured": bool(await current_github_token()), "folder": f"projects/{project.slug}",
            "pushes": [gitops.repo_row_dict(r) for r in rows]}


@router.post("/api/code/projects/{project_id}/github/push", response_model=None)
async def api_push(project_id: int, body: PushBody, user: CurrentUser, db: DbSession) -> Any:
    project = await project_or_404(db, project_id)
    await rate_limit(user.id, "github", 30)
    ctx = ToolContext(user_id=user.id, skill="code-agent")
    result = await gitops.github_push(ctx, repo=body.repo, project=project.id, message=body.message or None,
                                      branch=body.branch, private=body.private, create=body.create)
    if not result.get("ok"):
        return _refused(result, 409 if result.get("error") == gh.NOT_CONFIGURED else 422)
    return result


@router.post("/api/code/github/repos", response_model=None)
async def api_create_repo(body: CreateBody, user: CurrentUser) -> Any:
    await rate_limit(user.id, "github", 30)
    ctx = ToolContext(user_id=user.id, skill="code-agent")
    result = await gitops.github_create_repo(ctx, name=body.name, private=body.private,
                                             description=body.description, org=body.org or None,
                                             project=body.project_id)
    if not result.get("ok"):
        return _refused(result, 409 if result.get("error") == gh.NOT_CONFIGURED else 422)
    return result


@router.get("/api/code/github/pushes")
async def api_pushes(user: CurrentUser, db: DbSession, project_id: int | None = None, offset: int = 0,
                     limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20, maximum=100)
    stmt = select(CodeGithubRepo)
    if project_id is not None:
        stmt = stmt.where(CodeGithubRepo.project_id == project_id)
    rows = (await db.execute(stmt.order_by(CodeGithubRepo.updated_at.desc(), CodeGithubRepo.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    return page([gitops.repo_row_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


# ------------------------------------------------------------------ read-only GitHub
@router.get("/api/code/github/account")
async def api_account(user: CurrentUser, refresh: bool = False) -> dict[str, Any]:
    if not await current_github_token():
        return {"configured": False, "message": gh.NOT_CONFIGURED}
    await rate_limit(user.id, "github", 30)
    try:
        return await gh.overview(refresh=refresh)
    except (gh.GitHubError, GitRefused) as exc:
        raise _gh_error(exc) from exc


@router.get("/api/code/github/repos")
async def api_repos(user: CurrentUser, q: str = Query(default="", max_length=100), filter: str = "all",
                    offset: int = 0, limit: int = 30, refresh: bool = False) -> dict[str, Any]:
    if not await current_github_token():
        raise HTTPException(409, gh.NOT_CONFIGURED)
    await rate_limit(user.id, "github-list", 120)
    off, lim = page_args(offset, limit, default=30, maximum=100)
    try:
        acct = await gh.account(refresh=refresh)
        items = await gh.repos(refresh=refresh)
    except (gh.GitHubError, GitRefused) as exc:
        raise _gh_error(exc) from exc
    found = gh.filter_repos(items, login=acct["login"], q=q, kind=filter)
    return page(found[off:off + lim], off, lim, len(found) > off + lim, total=len(found))


@router.get("/api/code/github/repos/{owner}/{repo}/readme")
async def api_readme(owner: str, repo: str, user: CurrentUser) -> dict[str, Any]:
    await rate_limit(user.id, "github", 30)
    try:
        return await gh.readme(owner, repo)
    except (gh.GitHubError, GitRefused) as exc:
        raise _gh_error(exc) from exc


@router.get("/api/code/github/repos/{owner}/{repo}/files")
async def api_files(owner: str, repo: str, user: CurrentUser,
                    path: str = Query(default="", max_length=1000)) -> dict[str, Any]:
    await rate_limit(user.id, "github", 30)
    try:
        return await gh.files(owner, repo, path)
    except (gh.GitHubError, GitRefused) as exc:
        raise _gh_error(exc) from exc


@router.get("/api/code/github/repos/{owner}/{repo}/commits")
async def api_commits(owner: str, repo: str, user: CurrentUser) -> dict[str, Any]:
    await rate_limit(user.id, "github", 30)
    try:
        return {"items": await gh.commits(owner, repo)}
    except (gh.GitHubError, GitRefused) as exc:
        raise _gh_error(exc) from exc
