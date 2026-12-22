# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Connect / disconnect GitHub from the UI: the token is tested with GET /user (faked at safe_http), stored
encrypted (twice) in app_settings, preferred over GITHUB_TOKEN in .env, and never sent back to the browser."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.conftest import api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    make_project,
    run,
)

GOOD = "github_pat_" + "G" * 40
OTHER = "ghp_" + "E" * 36  # the .env token
BAD = "ghp_" + "B" * 36


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.accounts = {GOOD: "octo", OTHER: "env-octo"}

    async def __call__(self, method: str, url: str, *, headers: dict[str, str] | None = None, data: Any = None,
                       json_body: Any = None, timeout: float = 20.0, max_bytes: int = 0, allow_private: bool = False,
                       follow_redirects: bool = True) -> Any:
        from app.services.safe_http import SafeResponse

        parts = urlsplit(url)
        assert parts.hostname == "api.github.com" and follow_redirects is False
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        self.calls.append({"method": method, "path": parts.path, "token": token})
        login = self.accounts.get(token)
        if login is None:
            return SafeResponse(401, {"content-type": "application/json"},
                                json.dumps({"message": "Bad credentials"}).encode(), url)
        if parts.path == "/user":
            body = {"login": login, "id": 7, "name": "Octo", "html_url": f"https://github.com/{login}",
                    "followers": 1, "following": 2, "public_repos": 3, "created_at": "2020-01-01T00:00:00Z"}
            return SafeResponse(200, {"content-type": "application/json", "x-oauth-scopes": "repo, read:user"},
                                json.dumps(body).encode(), url)
        return SafeResponse(200, {"content-type": "application/json"}, b"[]", url)


@pytest.fixture
def github(monkeypatch):
    from app.core.config import get_settings
    from app.services import safe_http
    from app.services.code import gitcore, github_api

    fake = FakeGitHub()
    monkeypatch.setattr(safe_http, "safe_request", fake)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(get_settings(), "GITHUB_TOKEN", None)
    github_api.clear_cache()
    yield fake

    async def forget() -> None:
        from app.db.session import get_sessionmaker
        from app.services.settings_store import clear_github_token

        async with get_sessionmaker()() as db:
            await clear_github_token(db)
            await db.commit()

    run(forget())
    gitcore.remember_stored_token("", "")
    github_api.clear_cache()


def _connect(client, token: str) -> Any:
    return client.post("/api/code/github/connect", json={"token": token}, headers=api_headers(client))


def test_connect_checks_the_token_and_never_returns_it(code_client, github):
    from app.services.code import gitcore

    state = code_client.get("/api/code/github/connection", headers=api_headers(code_client)).json()
    assert state == {"connected": False, "source": None, "login": None, "scopes": [], "connected_at": None,
                     "can_disconnect": False}
    bad = _connect(code_client, BAD)
    assert bad.status_code == 400 and "rejected" in bad.json()["detail"] and "nothing was saved" in bad.json()["detail"]
    assert gitcore.token_source() is None
    garbage = _connect(code_client, "not a token at all, sorry!")
    assert garbage.status_code == 400 and "does not look like" in garbage.json()["detail"]
    assert _connect(code_client, "short").status_code == 422
    ok = _connect(code_client, GOOD)
    assert ok.status_code == 200, ok.text
    assert ok.json()["login"] == "octo" and ok.json()["source"] == "ui" and ok.json()["scopes"] == ["repo", "read:user"]
    assert GOOD not in ok.text
    assert github.calls[-1] == {"method": "GET", "path": "/user", "token": GOOD}
    state = code_client.get("/api/code/github/connection", headers=api_headers(code_client))
    assert state.json()["connected"] is True and state.json()["login"] == "octo" and state.json()["can_disconnect"]
    assert GOOD not in state.text
    page = code_client.get("/code/github", headers={"accept": "text/html"})
    assert page.status_code == 200 and 'data-configured="yes"' in page.text and GOOD not in page.text
    assert 'id="gh-connection"' in page.text and " style=\"" not in page.text


def test_token_is_encrypted_at_rest(code_client, github):
    from sqlalchemy import text

    from app.db.session import get_sessionmaker
    from app.services.settings_store import GITHUB_TOKEN_KEY, get_github_token

    assert _connect(code_client, GOOD).status_code == 200

    async def read() -> tuple[str, dict[str, Any] | None]:
        async with get_sessionmaker()() as db:
            raw = (await db.execute(text("SELECT value FROM app_settings WHERE key = :k"),
                                    {"k": GITHUB_TOKEN_KEY})).scalar_one()
            return raw, await get_github_token(db)

    raw, stored = run(read())
    assert raw.startswith("enc1:") and GOOD not in raw and "octo" not in raw  # the row itself is ciphertext
    assert stored["token"] == GOOD and stored["login"] == "octo"


def test_ui_token_is_preferred_over_env_and_disconnect_falls_back(code_client, github, monkeypatch):
    from app.services.code import gitcore

    monkeypatch.setenv("GITHUB_TOKEN", OTHER)
    assert gitcore.token_source() == "env" and gitcore.github_token() == OTHER
    assert _connect(code_client, GOOD).status_code == 200
    assert gitcore.token_source() == "ui" and gitcore.github_token() == GOOD
    account = code_client.get("/api/code/github/account", headers=api_headers(code_client))
    assert account.status_code == 200 and account.json()["account"]["login"] == "octo"
    assert {c["token"] for c in github.calls if c["path"] == "/user"} >= {GOOD}
    assert all(c["token"] == GOOD for c in github.calls[1:])  # every GitHub call after connecting used the UI token
    off = code_client.post("/api/code/github/disconnect", json={}, headers=api_headers(code_client))
    assert off.status_code == 200 and off.json()["removed"] is True and off.json()["source"] == "env"
    assert "GITHUB_TOKEN from .env is used now" in off.json()["message"]
    assert gitcore.github_token() == OTHER
    state = code_client.get("/api/code/github/connection", headers=api_headers(code_client)).json()
    assert state["source"] == "env" and state["login"] == "env-octo" and state["can_disconnect"] is False
    monkeypatch.delenv("GITHUB_TOKEN")
    again = code_client.post("/api/code/github/disconnect", json={}, headers=api_headers(code_client)).json()
    assert again["removed"] is False and again["connected"] is False


def test_other_processes_see_the_stored_token(code_client, github):
    """A token saved by another worker process is picked up from the database (cache refresh)."""
    from app.services.code import gitcore

    assert _connect(code_client, GOOD).status_code == 200
    gitcore.remember_stored_token("", "")  # this process "forgot" it
    assert run(gitcore.refresh_stored_token(force=True)) is None and gitcore.github_token() == GOOD


def test_connect_requires_auth_and_csrf(client, code_client, github):
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.post("/api/code/github/connect", json={"token": GOOD},
                     headers={"Accept": "application/json"}).status_code in (401, 403)
    assert anon.get("/api/code/github/connection", headers={"Accept": "application/json"}).status_code == 401
    no_csrf = code_client.post("/api/code/github/connect", json={"token": GOOD},
                               headers={"Accept": "application/json", "Origin": "http://testserver"})
    assert no_csrf.status_code == 403
    assert github.calls == []  # nothing reached GitHub
