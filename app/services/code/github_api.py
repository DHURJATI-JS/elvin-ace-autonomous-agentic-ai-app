"""GitHub REST API - read-only, plus "create a repository" (nothing else is ever written).

Every request is checked by :func:`app.services.code.gitcore.guard_github_api` first, goes through the SSRF-safe
``safe_http.safe_request`` and carries the token (connected in the UI and stored encrypted, else ``GITHUB_TOKEN``
in .env) only on that one request. Redirects are followed manually and only to ``api.github.com`` so the token
never reaches another host.

Results are cached for five minutes (a manual Refresh clears the cache): account, statistics (repositories,
stars, followers, open pull requests and issues, review requests, unread notifications, contributions of the
last 90 days from the events API), every repository (owned, forks, organisations - up to GITHUB_REPOS_LISTED),
rule-based suggestions and a read-only viewer (README, files, recent commits).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlsplit

from app.services import safe_http
from app.services.code import limits as L
from app.services.code.gitcore import current_github_token, github_token, guard_github_api

API_BASE = "https://api.github.com"
API_HOST = "api.github.com"
JSON_ACCEPT = "application/vnd.github+json"
RAW_ACCEPT = "application/vnd.github.raw"
API_VERSION = "2022-11-28"
CACHE_TTL = 300.0
NOT_CONFIGURED = "GITHUB_TOKEN is not configured in .env"
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
FILTERS = ("all", "owned", "forks", "org", "private", "public", "archived")
_CACHE: dict[str, tuple[float, Any]] = {}


class GitHubError(RuntimeError):
    """A GitHub request failed (message is safe to show)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubNotConfigured(GitHubError):
    pass


def configured() -> bool:
    return bool(github_token())


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def clear_cache() -> None:
    _CACHE.clear()


def _cache_get(key: str) -> Any:
    hit = _CACHE.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    return None


def _cache_put(key: str, value: Any) -> None:
    if len(_CACHE) > 500:
        now = time.monotonic()
        for k in [k for k, (exp, _) in _CACHE.items() if exp < now]:
            _CACHE.pop(k, None)
    _CACHE[key] = (time.monotonic() + CACHE_TTL, value)


def check_owner(owner: str) -> str:
    owner = (owner or "").strip()
    if not OWNER_RE.match(owner):
        raise GitHubError(f"invalid GitHub owner name: {owner[:60]!r}")
    return owner


def check_repo(name: str) -> str:
    name = (name or "").strip()
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not REPO_RE.match(name) or name in (".", ".."):
        raise GitHubError("repository names may only contain letters, digits, '.', '-' and '_' (max 100)")
    return name


def _error_message(status: int, data: Any) -> str:
    msg = ""
    if isinstance(data, dict):
        msg = str(data.get("message") or "")
        errors = data.get("errors") or []
        detail = "; ".join(str(e.get("message") or e.get("code") or "") for e in errors if isinstance(e, dict))
        if detail:
            msg = f"{msg} ({detail})" if msg else detail
    if status == 401:
        return ("GitHub rejected the token (401) - connect GitHub again on the GitHub page (or check "
                "GITHUB_TOKEN in .env)")
    if status == 403 and "rate limit" in msg.lower():
        return "GitHub API rate limit reached - try again in a few minutes"
    if status == 403:
        return f"The GitHub token lacks the permission for this ({msg or 'forbidden'})"
    if status == 404:
        return "Not found on GitHub (or the token cannot see it)"
    return f"GitHub answered HTTP {status}: {msg or 'error'}"[:300]


async def request(method: str, path: str, *, params: dict[str, Any] | None = None, json_body: Any = None,
                  accept: str = JSON_ACCEPT, timeout: float = 20.0, max_bytes: int = 8 * 1024 * 1024,
                  token: str | None = None) -> safe_http.SafeResponse:
    """One GitHub API request (guarded, token only on this call, same-host redirects only). ``token`` overrides
    the configured one (used to test a token before it is saved)."""
    path = "/" + path.lstrip("/")
    guard_github_api(method, path)
    if token is None:
        token = await current_github_token()
    if not token:
        raise GitHubNotConfigured(NOT_CONFIGURED)
    url = API_BASE + path + (("?" + urlencode(params)) if params else "")
    headers = {"Authorization": f"Bearer {token}", "Accept": accept, "X-GitHub-Api-Version": API_VERSION,
               "User-Agent": "Elvin-Ace"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    for _hop in range(4):
        try:
            resp = await safe_http.safe_request(method, url, headers=headers, json_body=json_body, timeout=timeout,
                                                max_bytes=max_bytes, follow_redirects=False)
        except Exception as exc:  # network, TLS, SSRF refusal, size cap (re-raised as GitHubError)
            raise GitHubError(f"GitHub is unreachable ({type(exc).__name__})") from exc
        if resp.status_code in (301, 302, 307, 308):
            target = urljoin(url, resp.headers.get("location", ""))
            parts = urlsplit(target)
            if parts.scheme != "https" or (parts.hostname or "").lower() != API_HOST:
                raise GitHubError("GitHub redirected to an unexpected host - stopped (token not sent)")
            guard_github_api(method, parts.path)
            url = target
            continue
        return resp
    raise GitHubError("too many redirects from GitHub")


async def get_json(path: str, *, params: dict[str, Any] | None = None, allow_404: bool = False) -> Any:
    resp = await request("GET", path, params=params)
    if allow_404 and resp.status_code == 404:
        return None
    try:
        data = resp.json() if resp.content else None
    except ValueError:
        data = None
    if resp.status_code != 200:
        raise GitHubError(_error_message(resp.status_code, data), resp.status_code)
    return data


async def _cached(key: str, refresh: bool, loader: Any) -> Any:
    full = f"{_fingerprint(github_token())}:{key}"
    if not refresh:
        hit = _cache_get(full)
        if hit is not None:
            return hit
    value = await loader()
    _cache_put(full, value)
    return value


# ------------------------------------------------------------------ account + repositories
def _account_view(u: dict[str, Any]) -> dict[str, Any]:
    return {"login": u.get("login", ""), "id": u.get("id"), "name": u.get("name") or "",
            "html_url": u.get("html_url") or f"https://github.com/{u.get('login', '')}",
            "public_repos": u.get("public_repos", 0), "private_repos": u.get("total_private_repos"),
            "followers": u.get("followers", 0), "following": u.get("following", 0),
            "created_at": u.get("created_at"), "company": u.get("company") or "", "bio": (u.get("bio") or "")[:300]}


async def account(*, refresh: bool = False) -> dict[str, Any]:
    async def load() -> dict[str, Any]:
        data = await get_json("/user")
        if not isinstance(data, dict) or not data.get("login"):
            raise GitHubError("GitHub did not return the account")
        return _account_view(data)

    return await _cached("account", refresh, load)


async def check_token(token: str) -> dict[str, Any]:
    """``GET /user`` with a token that is not saved yet ("Connect GitHub"): the account it belongs to and the
    classic-token scopes GitHub reports. Raises GitHubError (401 = rejected); the token itself is never logged."""
    resp = await request("GET", "/user", token=token)
    try:
        data = resp.json() if resp.content else None
    except ValueError:
        data = None
    if resp.status_code != 200:
        if resp.status_code == 401:
            raise GitHubError("GitHub rejected this token (401) - check that it is complete and not expired", 401)
        raise GitHubError(_error_message(resp.status_code, data), resp.status_code)
    if not isinstance(data, dict) or not data.get("login"):
        raise GitHubError("GitHub did not return the account")
    scopes = [s.strip() for s in str(resp.headers.get("x-oauth-scopes") or "").split(",") if s.strip()]
    return {"account": _account_view(data), "scopes": scopes[:20]}


def noreply_email(acct: dict[str, Any]) -> str:
    """GitHub's private commit address ``<id>+<login>@users.noreply.github.com``."""
    login = acct.get("login") or "elvin-ace"
    ident = acct.get("id")
    return f"{ident}+{login}@users.noreply.github.com" if ident else f"{login}@users.noreply.github.com"


def _repo_view(r: dict[str, Any]) -> dict[str, Any]:
    owner = r.get("owner") or {}
    lic = r.get("license") or {}
    return {"full_name": r.get("full_name", ""), "name": r.get("name", ""), "owner": owner.get("login", ""),
            "owner_type": owner.get("type", "User"), "private": bool(r.get("private")), "fork": bool(r.get("fork")),
            "archived": bool(r.get("archived")), "description": (r.get("description") or "")[:300],
            "language": r.get("language") or "", "stars": int(r.get("stargazers_count") or 0),
            "forks": int(r.get("forks_count") or 0), "open_issues": int(r.get("open_issues_count") or 0),
            "topics": list(r.get("topics") or [])[:20], "license": lic.get("spdx_id") or lic.get("key") or "",
            "default_branch": r.get("default_branch") or "main", "html_url": r.get("html_url") or "",
            "pushed_at": r.get("pushed_at"), "updated_at": r.get("updated_at"), "size_kb": r.get("size", 0),
            "can_push": (r.get("permissions") or {}).get("push")}


async def repos(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Every repository the token can see (owned, collaborator, organisation member), newest first."""
    async def load() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        per_page = 100
        for page_no in range(1, L.GITHUB_REPOS_LISTED // per_page + 2):
            data = await get_json("/user/repos", params={"per_page": per_page, "page": page_no, "sort": "updated",
                                                         "affiliation": "owner,collaborator,organization_member"})
            if not isinstance(data, list):
                break
            out.extend(_repo_view(r) for r in data if isinstance(r, dict))
            if len(data) < per_page or len(out) >= L.GITHUB_REPOS_LISTED:
                break
        return out[:L.GITHUB_REPOS_LISTED]

    return await _cached("repos", refresh, load)


def filter_repos(items: list[dict[str, Any]], *, login: str, q: str = "", kind: str = "all") -> list[dict[str, Any]]:
    kind = kind if kind in FILTERS else "all"
    needle = (q or "").strip().lower()[:100]
    out = []
    for r in items:
        if kind == "owned" and (r["owner"].lower() != login.lower() or r["fork"]):
            continue
        if kind == "forks" and not r["fork"]:
            continue
        if kind == "org" and r["owner_type"] != "Organization":
            continue
        if kind == "private" and not r["private"]:
            continue
        if kind == "public" and r["private"]:
            continue
        if kind == "archived" and not r["archived"]:
            continue
        if needle:
            hay = " ".join([r["full_name"], r["description"], r["language"], " ".join(r["topics"])]).lower()
            if needle not in hay:
                continue
        out.append(r)
    return out


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def suggestions(items: list[dict[str, Any]], login: str, *, limit: int = 15) -> list[dict[str, Any]]:
    """Rule-based tips for the user's own repositories (Elvin Ace never changes anything on GitHub itself)."""
    now = datetime.now(UTC)
    tips: list[tuple[int, dict[str, Any]]] = []
    for r in items:
        if r["owner"].lower() != login.lower() or r["fork"] or r["archived"]:
            continue
        name = r["full_name"]
        if not r["description"]:
            tips.append((1, {"repo": name, "kind": "description",
                             "text": f"Add a short description to {name} so visitors know what it is."}))
        if not r["private"] and not r["license"]:
            tips.append((0, {"repo": name, "kind": "licence",
                             "text": f"{name} is public without a licence - nobody may legally reuse it. Add one."}))
        if not r["private"] and not r["topics"]:
            tips.append((3, {"repo": name, "kind": "topics", "text": f"Add topics to {name} to make it discoverable."}))
        pushed = _parse_time(r.get("pushed_at"))
        if pushed and now - pushed > timedelta(days=365):
            tips.append((4, {"repo": name, "kind": "stale",
                             "text": f"{name} has had no pushes for over a year - archive it on GitHub if it is "
                                     "finished (Elvin Ace never archives anything for you)."}))
        if r["open_issues"] >= 20:
            tips.append((2, {"repo": name, "kind": "issues",
                             "text": f"{name} has {r['open_issues']} open issues and pull requests - time to triage."}))
    tips.sort(key=lambda t: t[0])
    return [t[1] for t in tips[:limit]]


async def _search_count(query: str) -> int | None:
    try:
        data = await get_json("/search/issues", params={"q": query, "per_page": 1})
    except GitHubError:
        return None
    return int((data or {}).get("total_count") or 0) if isinstance(data, dict) else None


async def _notifications() -> int | None:
    try:
        data = await get_json("/notifications", params={"per_page": 50})
    except GitHubError:
        return None  # the token may not have the notifications scope
    return len(data) if isinstance(data, list) else None


async def _contributions(login: str) -> dict[str, int] | None:
    counts = {"commits": 0, "pull_requests": 0, "issues": 0, "reviews": 0, "repos_created": 0}
    since = datetime.now(UTC) - timedelta(days=90)
    try:
        for page_no in range(1, 4):
            data = await get_json(f"/users/{quote(login)}/events", params={"per_page": 100, "page": page_no})
            if not isinstance(data, list) or not data:
                break
            for ev in data:
                created = _parse_time(ev.get("created_at"))
                if created and created < since:
                    continue
                payload = ev.get("payload") or {}
                kind = ev.get("type")
                if kind == "PushEvent":
                    counts["commits"] += int(payload.get("size") or payload.get("distinct_size") or 1)
                elif kind == "PullRequestEvent" and payload.get("action") == "opened":
                    counts["pull_requests"] += 1
                elif kind == "IssuesEvent" and payload.get("action") == "opened":
                    counts["issues"] += 1
                elif kind == "PullRequestReviewEvent":
                    counts["reviews"] += 1
                elif kind == "CreateEvent" and payload.get("ref_type") == "repository":
                    counts["repos_created"] += 1
            if len(data) < 100:
                break
    except GitHubError:
        return None
    return counts


async def stats(*, refresh: bool = False) -> dict[str, Any]:
    acct = await account(refresh=refresh)
    login = acct["login"]

    async def load() -> dict[str, Any]:
        items = await repos(refresh=refresh)
        own = [r for r in items if r["owner"].lower() == login.lower()]
        own_sources = [r for r in own if not r["fork"]]
        prs, issues, reviews, merged, notes, contrib = await asyncio.gather(
            _search_count(f"author:{login} type:pr state:open"),
            _search_count(f"author:{login} type:issue state:open"),
            _search_count(f"review-requested:{login} type:pr state:open"),
            _search_count(f"author:{login} type:pr is:merged"),
            _notifications(), _contributions(login))
        return {"repos_total": len(items), "repos_owned": len(own_sources), "forks_owned": len(own) - len(own_sources),
                "private": sum(1 for r in items if r["private"]), "archived": sum(1 for r in items if r["archived"]),
                "org_repos": sum(1 for r in items if r["owner_type"] == "Organization"),
                "stars": sum(r["stars"] for r in own_sources), "forks_received": sum(r["forks"] for r in own_sources),
                "followers": acct.get("followers", 0), "following": acct.get("following", 0),
                "open_prs": prs, "open_issues": issues, "review_requests": reviews, "merged_prs": merged,
                "unread_notifications": notes, "contributions_90d": contrib,
                "refreshed_at": datetime.now(UTC).isoformat()}

    return await _cached("stats", refresh, load)


async def overview(*, refresh: bool = False) -> dict[str, Any]:
    """Account + statistics + suggestions for the GitHub page."""
    acct = await account(refresh=refresh)
    st = await stats(refresh=refresh)
    items = await repos(refresh=False)
    return {"configured": True, "account": acct, "stats": st, "suggestions": suggestions(items, acct["login"])}


# ------------------------------------------------------------------ viewer (read-only)
def _repo_path(owner: str, repo: str) -> str:
    return f"/repos/{quote(check_owner(owner))}/{quote(check_repo(repo))}"


async def repo_info(owner: str, repo: str) -> dict[str, Any] | None:
    """The repository, or None when it does not exist (or the token cannot see it)."""
    data = await get_json(_repo_path(owner, repo), allow_404=True)
    return _repo_view(data) if isinstance(data, dict) else None


async def owner_type(owner: str) -> str | None:
    data = await get_json(f"/users/{quote(check_owner(owner))}", allow_404=True)
    return (data or {}).get("type") if isinstance(data, dict) else None


async def readme(owner: str, repo: str) -> dict[str, Any]:
    resp = await request("GET", f"{_repo_path(owner, repo)}/readme", accept=RAW_ACCEPT, max_bytes=2 * 1024 * 1024)
    if resp.status_code == 404:
        return {"text": "", "missing": True}
    if resp.status_code != 200:
        raise GitHubError(_error_message(resp.status_code, None), resp.status_code)
    text = resp.content[:512 * 1024].decode("utf-8", "replace")
    return {"text": text, "missing": False, "truncated": len(resp.content) > 512 * 1024}


def _clean_repo_subpath(path: str) -> str:
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    for p in parts:
        if p == ".." or "\x00" in p or len(p) > 255:
            raise GitHubError("invalid path")
    return "/".join(parts)


async def files(owner: str, repo: str, path: str = "") -> dict[str, Any]:
    sub = _clean_repo_subpath(path)
    api_path = f"{_repo_path(owner, repo)}/contents" + (f"/{quote(sub)}" if sub else "")
    data = await get_json(api_path, allow_404=True)
    if data is None:
        raise GitHubError("Not found on GitHub", 404)
    if isinstance(data, list):
        entries = [{"name": e.get("name", ""), "path": e.get("path", ""), "type": e.get("type", "file"),
                    "size": int(e.get("size") or 0)} for e in data if isinstance(e, dict)]
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return {"path": sub, "entries": entries[:1000]}
    if isinstance(data, dict):
        out: dict[str, Any] = {"name": data.get("name", ""), "path": data.get("path", sub),
                               "size": int(data.get("size") or 0), "html_url": data.get("html_url") or ""}
        content = data.get("content")
        if content and data.get("encoding") == "base64" and out["size"] <= 300 * 1024:
            try:
                raw = base64.b64decode(content)
            except ValueError:
                raw = b""
            if b"\x00" not in raw[:8192]:
                out["text"] = raw.decode("utf-8", "replace")
            else:
                out["binary"] = True
        else:
            out["too_large"] = out["size"] > 300 * 1024
        return {"path": sub, "file": out}
    raise GitHubError("unexpected answer from GitHub")


async def commits(owner: str, repo: str, *, limit: int = 20) -> list[dict[str, Any]]:
    data = await get_json(f"{_repo_path(owner, repo)}/commits", params={"per_page": max(1, min(50, limit))},
                          allow_404=True)
    out = []
    for c in data or []:
        if not isinstance(c, dict):
            continue
        info = c.get("commit") or {}
        author = info.get("author") or {}
        out.append({"sha": c.get("sha", ""), "short": str(c.get("sha", ""))[:7],
                    "message": str(info.get("message") or "").splitlines()[0][:200] if info.get("message") else "",
                    "author": author.get("name") or (c.get("author") or {}).get("login") or "",
                    "date": author.get("date"), "html_url": c.get("html_url") or ""})
    return out


# ------------------------------------------------------------------ the only write: create a repository
async def create_repo(name: str, *, private: bool = True, description: str = "", org: str | None = None
                      ) -> dict[str, Any]:
    name = check_repo(name)
    path = f"/orgs/{quote(check_owner(org))}/repos" if org else "/user/repos"
    body = {"name": name, "private": bool(private), "description": (description or "")[:350], "auto_init": False}
    resp = await request("POST", path, json_body=body)
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = {}
    if resp.status_code == 201 and isinstance(data, dict):
        clear_cache()
        return _repo_view(data)
    if resp.status_code == 422 and "already exists" in str(data).lower():
        where = "that organisation" if org else "your account"
        raise GitHubError(f"A repository named '{name}' already exists on {where}", 422)
    raise GitHubError(_error_message(resp.status_code, data), resp.status_code)
