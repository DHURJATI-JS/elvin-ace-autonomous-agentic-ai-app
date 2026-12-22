"""Authentication end to end: the single admin login, logout, sessions and password hashing.

Elvin Ace has no sign-up: exactly one account, whose user name and password come from
ADMIN_USERNAME / ADMIN_PASSWORD in .env (app/services/admin_auth.py; the tests use the conftest
values). Every test drives the real app (``client`` fixture) through its HTML forms, including the
CSRF token, and inspects the database through the app's own session factory on the app's event
loop (``run_db``). Tests that change the stored account put it back (``admin_account`` fixture).
"""

from __future__ import annotations

import html
import re
import uuid
from collections.abc import Iterator
from typing import Any

import bcrypt
import pytest
from fastapi.testclient import TestClient
from markupsafe import escape
from sqlalchemy import select, update

from app.core import security
from app.core.config import get_settings
from app.models.user import User
from tests.conftest import ADMIN_PASS, ADMIN_USER, CSRF_FIELD_RE, get_csrf, run_db

LOGOUT_FORM = 'action="/auth/logout"'
PROTECTED_PAGE = "/notes"  # cheap page behind CurrentUser
INVALID_CREDENTIALS = "Wrong username or password."
GRINNING = "\N{GRINNING FACE}"  # 4 UTF-8 bytes

_ERROR_RE = re.compile(r'<div class="alert alert-error" role="alert">(.*?)</div>', re.S)


# ------------------------------------------------------------------ helpers
def form_errors(page: str) -> list[str]:
    """The (unescaped) messages of the login form's error box, ``[]`` when there is none."""
    return [html.unescape(message) for message in _ERROR_RE.findall(page)]


def session_cookie_name() -> str:
    return get_settings().session_cookie_name


def fetch_admin(client: TestClient) -> User:
    return run_db(client, lambda db: db.scalar(select(User).where(User.email == ADMIN_USER)))


def update_admin(client: TestClient, **values: Any) -> None:
    async def change(db):
        await db.execute(update(User).where(User.email == ADMIN_USER).values(**values))
        await db.commit()

    run_db(client, change)


def is_logged_in(client: TestClient) -> bool:
    response = client.get(PROTECTED_PAGE, follow_redirects=False)
    assert response.status_code in (200, 303), response.text[:300]
    return response.status_code == 200


def post_login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS, *,
               next_url: str | None = None, token: str | None = None, headers: dict[str, str] | None = None):
    """POST the login form (anonymous clients only: GET /auth/login redirects logged-in users)."""
    token = token if token is not None else get_csrf(client, "/auth/login")
    data = {"username": username, "password": password, "csrf_token": token}
    if next_url is not None:
        data["next"] = next_url
    return client.post("/auth/login", data=data, headers=headers, follow_redirects=False)


def post_logout(client: TestClient, token: str):
    return client.post("/auth/logout", data={"csrf_token": token}, follow_redirects=False)


@pytest.fixture
def admin_account(client: TestClient) -> Iterator[User]:
    """The admin row; its password hash and active flag are put back after the test."""
    admin = fetch_admin(client)
    yield admin
    update_admin(client, password_hash=admin.password_hash, is_active=True)


# ---------------------------------------------------------- password hashing
def test_admin_password_is_stored_as_a_bcrypt_hash(client):
    admin = fetch_admin(client)  # created from ADMIN_USERNAME / ADMIN_PASSWORD at startup
    assert admin is not None and admin.is_active is True
    rounds = get_settings().BCRYPT_ROUNDS
    assert admin.password_hash.startswith(f"$2b${rounds:02d}$")
    assert security.hash_rounds(admin.password_hash) == rounds
    assert ADMIN_PASS not in admin.password_hash
    assert bcrypt.checkpw(ADMIN_PASS.encode(), admin.password_hash.encode())


def test_password_byte_limit_counts_utf8_bytes_not_characters():
    euro = "\N{EURO SIGN}"  # 3 UTF-8 bytes
    assert security.password_problems(euro * 24) == []  # 24 chars = 72 bytes: allowed
    assert security.password_problems(euro * 24 + "x") == ["Password must be at most 72 bytes long."]
    assert security.password_problems(GRINNING * 18) == []  # 72 bytes
    assert security.password_problems(GRINNING * 19) == ["Password must be at most 72 bytes long."]


async def test_verify_password_without_a_hash_is_false_but_still_runs_bcrypt(monkeypatch):
    compared: list[str] = []
    real = security.verify_password_sync

    def spy(password: str, hashed: str) -> bool:
        compared.append(hashed)
        return real(password, hashed)

    monkeypatch.setattr(security, "verify_password_sync", spy)

    assert await security.verify_password("any password at all", None) is False
    assert await security.verify_password("any password at all", "") is False
    # A dummy hash is still checked so unknown users cost the same bcrypt time.
    assert compared == [security._dummy_hash(), security._dummy_hash()]
    assert security.hash_rounds(security._dummy_hash()) is not None


@pytest.mark.parametrize("stored", [
    "",
    "not-a-bcrypt-hash",
    "$2b$04$tooshort",
    "$2b$04$" + "!" * 53,
    "$2b$99$" + "a" * 53,
    "$3b$04$" + "a" * 53,
    "ünicode-hash",
], ids=["empty", "garbage", "truncated", "bad-alphabet", "bad-cost", "bad-prefix", "non-ascii"])
def test_verify_password_sync_returns_false_for_malformed_hashes(stored):
    assert security.verify_password_sync(ADMIN_PASS, stored) is False


def test_needs_rehash_compares_the_cost_factor():
    hashed = security.hash_password_sync(ADMIN_PASS, rounds=4)

    assert hashed.startswith("$2b$04$")
    assert security.hash_rounds(hashed) == 4
    assert security.needs_rehash(hashed, rounds=4) is False
    assert security.needs_rehash(hashed, rounds=5) is True
    assert security.hash_rounds("garbage") is None
    assert security.needs_rehash("garbage", rounds=4) is True


# -------------------------------------------------------------------- login
def test_login_success_redirects_home_and_records_the_login(client):
    name = session_cookie_name()
    token = get_csrf(client, "/auth/login")
    pre_login_cookie = client.cookies.get(name)
    before = fetch_admin(client).last_login_at

    response = post_login(client, token=token)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    [set_cookie] = [c for c in response.headers.get_list("set-cookie") if c.startswith(f"{name}=")]
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()
    session_cookie = client.cookies.get(name)
    assert session_cookie and session_cookie != pre_login_cookie  # fresh session after login
    after = fetch_admin(client).last_login_at
    assert after is not None and after != before
    assert is_logged_in(client)
    assert LOGOUT_FORM in client.get("/chat").text


def test_login_username_is_case_and_whitespace_insensitive(client):
    response = post_login(client, f"  {ADMIN_USER.upper()}  ")

    assert response.status_code == 303
    assert is_logged_in(client)


@pytest.mark.parametrize("case", ["wrong-password", "unknown-user"])
def test_failed_login_shows_one_generic_message(client, case):
    attempted = ADMIN_USER if case == "wrong-password" else f"ghost-{uuid.uuid4().hex[:8]}"

    response = post_login(client, attempted, ADMIN_PASS + "!" if case == "wrong-password" else ADMIN_PASS)

    assert response.status_code == 400
    assert form_errors(response.text) == [INVALID_CREDENTIALS]  # no hint which part was wrong
    assert f'value="{escape(attempted)}"' in response.text
    assert not is_logged_in(client)


def test_unknown_user_login_still_performs_a_bcrypt_check(client, monkeypatch):
    compared: list[str] = []
    real = security.verify_password_sync

    def spy(password: str, hashed: str) -> bool:
        compared.append(hashed)
        return real(password, hashed)

    monkeypatch.setattr(security, "verify_password_sync", spy)

    response = post_login(client, f"nobody-{uuid.uuid4().hex[:8]}", "some password")

    assert response.status_code == 400
    # Exactly one real bcrypt check, as for the right user name: timing does not reveal the account name.
    assert len(compared) == 1 and security.hash_rounds(compared[0]) is not None


def test_inactive_user_cannot_log_in(client, admin_account):
    update_admin(client, is_active=False)

    response = post_login(client)

    assert response.status_code == 400
    assert form_errors(response.text) == [INVALID_CREDENTIALS]
    assert not is_logged_in(client)


@pytest.mark.parametrize("password", [
    "a" * 73,
    GRINNING * 20,
    ADMIN_PASS + "x" * 60,
    "x" * 1024,  # the form's max_length
    ADMIN_PASS + "\x00",
], ids=["ascii-73-bytes", "emoji-80-bytes", "real-password-plus-suffix", "1024-chars", "nul-byte"])
def test_overlong_or_nul_password_on_login_is_invalid_not_500(client, password):
    response = post_login(client, ADMIN_USER, password)

    assert response.status_code == 400
    assert form_errors(response.text) == [INVALID_CREDENTIALS]
    assert not is_logged_in(client)


def test_password_is_never_silently_truncated_at_72_bytes(client, admin_account):
    password = "p" * 72  # exactly bcrypt's limit: accepted
    update_admin(client, password_hash=security.hash_password_sync(password))

    # bcrypt itself ignores everything after byte 72 - the app must not.
    assert post_login(client, ADMIN_USER, password + "-and-more").status_code == 400
    assert not is_logged_in(client)
    assert post_login(client, ADMIN_USER, password).status_code == 303


def test_login_with_a_malformed_stored_hash_fails_cleanly(client, admin_account):
    update_admin(client, password_hash="not-a-bcrypt-hash")

    response = post_login(client)

    assert response.status_code == 400
    assert form_errors(response.text) == [INVALID_CREDENTIALS]


def test_login_rehashes_the_password_when_bcrypt_rounds_change(client, admin_account, monkeypatch):
    settings = get_settings()
    old_hash = admin_account.password_hash
    assert security.hash_rounds(old_hash) == settings.BCRYPT_ROUNDS
    new_rounds = settings.BCRYPT_ROUNDS + 1
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", new_rounds)

    # A failed attempt must not touch the stored hash.
    assert post_login(client, ADMIN_USER, ADMIN_PASS + "!").status_code == 400
    assert fetch_admin(client).password_hash == old_hash

    assert post_login(client).status_code == 303
    new_hash = fetch_admin(client).password_hash
    assert new_hash != old_hash
    assert new_hash.startswith(f"$2b${new_rounds:02d}$")
    assert bcrypt.checkpw(ADMIN_PASS.encode(), new_hash.encode())

    # Already at the configured cost: the next login keeps the hash as it is.
    client.cookies.clear()
    assert post_login(client).status_code == 303
    assert fetch_admin(client).password_hash == new_hash


def test_login_rotates_the_session_and_invalidates_the_pre_login_csrf_token(client):
    name = session_cookie_name()
    pre_login_token = get_csrf(client, "/auth/login")
    pre_login_cookie = client.cookies.get(name)
    assert pre_login_cookie

    response = post_login(client, token=pre_login_token)

    assert response.status_code == 303
    post_login_cookie = client.cookies.get(name)
    assert post_login_cookie and post_login_cookie != pre_login_cookie

    # A cookie planted/known before the login never becomes an authenticated session.
    planted = client.get(PROTECTED_PAGE, headers={"Cookie": f"{name}={pre_login_cookie}"}, follow_redirects=False)
    assert planted.status_code == 303

    fresh_token = get_csrf(client, "/")
    assert fresh_token != pre_login_token
    stale = post_logout(client, pre_login_token)
    assert stale.status_code == 403  # the old token died with the old session
    assert is_logged_in(client)
    assert post_logout(client, fresh_token).status_code == 303
    assert not is_logged_in(client)


UNSAFE_NEXT = [
    "//evil.com",
    "https://evil.com",
    "/\\evil.com",
    "\\\\evil.com",
    "///evil.com",
    "/\t/evil.com",
    "  //evil.com",
    "http:evil.com",
    "javascript:alert(1)",
]


@pytest.mark.parametrize("target", UNSAFE_NEXT)
def test_login_ignores_unsafe_next_targets(client, target):
    response = post_login(client, next_url=target)

    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.parametrize("target", ["/notes", "/notes?tab=open&page=2", "/chat"])
def test_login_honours_a_safe_next_target(client, target):
    response = post_login(client, next_url=target)

    assert response.status_code == 303
    assert response.headers["location"] == target


@pytest.mark.parametrize(("target", "kept"), [
    ("//evil.com", ""),
    ("https://evil.com", ""),
    ("/\\evil.com", ""),
    ("/notes", "/notes"),
])
def test_login_page_only_carries_a_safe_next_into_the_form(client, target, kept):
    response = client.get("/auth/login", params={"next": target})

    assert response.status_code == 200
    assert f'name="next" value="{kept}"' in response.text


@pytest.mark.parametrize(("target", "location"), [
    ("https://evil.com", "/"),
    ("//evil.com", "/"),
    ("/notes", "/notes"),
])
def test_logged_in_user_on_the_login_page_is_redirected_safely(auth_client, target, location):
    response = auth_client.get("/auth/login", params={"next": target}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == location


def test_protected_page_round_trip_through_the_login_form(client):
    bounced = client.get("/notes", follow_redirects=False)
    assert bounced.status_code == 303
    assert bounced.headers["location"] == "/auth/login?next=%2Fnotes"

    login_page = client.get(bounced.headers["location"])
    assert 'name="next" value="/notes"' in login_page.text
    token = CSRF_FIELD_RE.search(login_page.text).group(1)

    response = post_login(client, next_url="/notes", token=token)
    assert response.headers["location"] == "/notes"
    assert client.get("/notes", follow_redirects=False).status_code == 200


# ------------------------------------------------------------------- logout
def test_logout_rejects_get(auth_client):
    response = auth_client.get("/auth/logout", follow_redirects=False)

    assert response.status_code == 405
    assert is_logged_in(auth_client)


@pytest.mark.parametrize("data", [{}, {"csrf_token": ""}, {"csrf_token": "forged-token"}],
                         ids=["no-token", "empty-token", "forged-token"])
def test_logout_requires_a_valid_csrf_token(auth_client, data):
    response = auth_client.post("/auth/logout", data=data, follow_redirects=False)

    assert response.status_code == 403
    assert is_logged_in(auth_client)


def test_logout_clears_the_session_and_returns_to_the_login_page(auth_client):
    client = auth_client
    token = get_csrf(client, "/")

    response = post_logout(client, token)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login"
    login_page = client.get("/chat")  # redirected to the login page
    assert 'action="/auth/login"' in login_page.text
    assert LOGOUT_FORM not in login_page.text

    protected = client.get(PROTECTED_PAGE, follow_redirects=False)
    assert protected.status_code == 303
    assert protected.headers["location"] == "/auth/login?next=%2Fnotes"


def test_logout_accepts_the_csrf_header_used_by_fetch(auth_client):
    token = get_csrf(auth_client, "/")

    response = auth_client.post("/auth/logout", headers={get_settings().CSRF_HEADER_NAME: token},
                                follow_redirects=False)

    assert response.status_code == 303
    assert not is_logged_in(auth_client)


def test_login_redirect_keeps_the_query_string_in_next(client):
    response = client.get("/notes?tab=pinned&page=2", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login?next=%2Fnotes%3Ftab%3Dpinned%26page%3D2"


@pytest.mark.parametrize("path", ["/notes", "/chat", "/settings"])
def test_api_clients_get_401_json_instead_of_a_redirect(client, path):
    response = client.get(path, headers={"Accept": "application/json"}, follow_redirects=False)

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": "Authentication required"}
    assert "location" not in response.headers


def test_browsers_that_also_accept_json_are_still_redirected(client):
    response = client.get("/notes", headers={"Accept": "text/html,application/json;q=0.9"},
                          follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/auth/login?next=")


# ---------------------------------------------------------- confirmed bugs
def test_session_cookie_captured_before_logout_is_rejected_afterwards(auth_client):
    client = auth_client
    name = session_cookie_name()
    token = get_csrf(client, "/")
    captured = client.cookies.get(name)  # e.g. stolen from a shared computer
    assert captured and is_logged_in(client)

    assert post_logout(client, token).status_code == 303
    assert not is_logged_in(client)

    replay = client.get(PROTECTED_PAGE, headers={"Cookie": f"{name}={captured}"}, follow_redirects=False)
    assert replay.status_code == 303  # expected: the logged-out session is dead
