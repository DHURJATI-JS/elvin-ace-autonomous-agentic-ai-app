"""Server-side sessions, the per-account login limit and app wiring details.

* Sessions: only a random token travels in the signed cookie; the database keeps its
  SHA-256 with an expiry, so logout, expiry, deactivation and "log out everywhere" work.
  Elvin Ace has one account (the admin from the environment), signed in from several devices.
* The per-account login limit stops password guessing spread over many IP addresses.
* Wiring: ``has_route`` in templates, CSRF + ``request.body()``, ``get_current_request``,
  server timestamps after UPDATE (``eager_defaults``), static-folder safety checks, /readyz,
  the navigation of excluded routers.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update

from app.core import templating
from app.core.config import Settings, get_settings
from app.core.minify import AssetMinifier
from app.core.static import setup_static
from app.middleware.request_context import get_current_request
from app.models.user import User
from app.models.user_session import UserSession
from app.services.auth_sessions import SESSION_TOKEN_KEY, revoke_all_sessions
from tests.conftest import ADMIN_PASS, ADMIN_USER, cookie_session, get_csrf, login, run_db

PROTECTED_PAGE = "/notes"
LOGGED_IN_MARKER = 'action="/auth/logout"'  # the sidebar's sign-out form


# ------------------------------------------------------------------ helpers
def logged_in_with(client: TestClient, cookie: str) -> bool:
    """Is a request carrying exactly this session cookie logged in?"""
    name = get_settings().session_cookie_name
    response = client.get(PROTECTED_PAGE, headers={"Cookie": f"{name}={cookie}"}, follow_redirects=False)
    assert response.status_code in (200, 303)
    return response.status_code == 200


def post_login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS):
    token = get_csrf(client, "/auth/login")
    return client.post("/auth/login", data={"username": username, "password": password, "csrf_token": token},
                       follow_redirects=False)


def admin_id(client: TestClient) -> int:
    return run_db(client, lambda db: db.scalar(select(User.id).where(User.email == ADMIN_USER)))


def session_digest(client: TestClient) -> str:
    """The database id of the client's current login: SHA-256 of the token in its cookie."""
    return hashlib.sha256(cookie_session(client)[SESSION_TOKEN_KEY].encode()).hexdigest()


def expire_session(client: TestClient, digest: str) -> None:
    async def expire(db):
        await db.execute(update(UserSession).where(UserSession.id == digest)
                         .values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()

    run_db(client, expire)


def set_admin_active(client: TestClient, active: bool) -> None:
    async def change(db):
        await db.execute(update(User).where(User.email == ADMIN_USER).values(is_active=active))
        await db.commit()

    run_db(client, change)


def add_ghost_user(client: TestClient) -> tuple[int, str]:
    """A throwaway second account (Elvin Ace itself only ever uses the admin); remove it with delete_user()."""
    async def create(db):
        ghost = User(email=f"ghost-{uuid.uuid4().hex[:10]}", password_hash="x", prefs={})
        db.add(ghost)
        await db.commit()
        return ghost.id, ghost.email

    return run_db(client, create)


def delete_user(client: TestClient, user_id: int) -> None:
    async def remove(db):
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()

    run_db(client, remove)


@pytest.fixture
def keep_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_app() replaces the shared Jinja environment: put the original back afterwards."""
    monkeypatch.setattr(templating, "_templates", templating._templates)
    monkeypatch.setattr(templating, "_param_filter", templating._param_filter)


# --------------------------------------------------------- server-side sessions
def test_cookie_holds_a_token_and_the_database_only_its_hash(client):
    assert post_login(client).status_code == 303
    token = cookie_session(client)[SESSION_TOKEN_KEY]
    assert len(token) >= 40
    user_id = admin_id(client)

    async def sessions(db):
        return (await db.scalars(select(UserSession).where(UserSession.user_id == user_id))).all()

    rows = {row.id: row for row in run_db(client, sessions)}
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert digest in rows  # the admin may also be signed in on other "devices" (earlier tests)
    assert token not in rows  # a database leak does not leak live sessions
    assert rows[digest].expires_at is not None


def test_expired_session_is_rejected_and_cleared(client):
    assert post_login(client).status_code == 303
    assert logged_in_with(client, client.cookies.get(get_settings().session_cookie_name))

    expire_session(client, session_digest(client))
    response = client.get(PROTECTED_PAGE, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/auth/login")
    assert SESSION_TOKEN_KEY not in cookie_session(client)  # the dead session was wiped


def test_deactivated_user_is_logged_out_on_the_next_request(client):
    assert post_login(client).status_code == 303
    assert client.get(PROTECTED_PAGE, follow_redirects=False).status_code == 200

    set_admin_active(client, False)
    try:
        assert client.get(PROTECTED_PAGE, follow_redirects=False).status_code == 303
    finally:
        set_admin_active(client, True)  # (startup would also re-activate the admin from .env)


def test_revoking_all_sessions_logs_the_user_out_everywhere(client):
    name = get_settings().session_cookie_name
    assert post_login(client).status_code == 303  # "laptop"
    laptop = client.cookies.get(name)
    client.cookies.clear()
    assert post_login(client).status_code == 303  # "phone"
    phone = client.cookies.get(name)
    assert laptop != phone
    assert logged_in_with(client, laptop) and logged_in_with(client, phone)

    user_id = admin_id(client)
    count = run_db(client, lambda db: db.scalar(select(func.count()).select_from(UserSession)
                                                .where(UserSession.user_id == user_id)))
    assert count >= 2
    assert run_db(client, lambda db: revoke_all_sessions(db, user_id)) == count
    assert not logged_in_with(client, laptop) and not logged_in_with(client, phone)


def test_logout_revokes_only_the_current_session(client):
    name = get_settings().session_cookie_name
    assert post_login(client).status_code == 303
    other_device = client.cookies.get(name)
    client.cookies.clear()
    assert post_login(client).status_code == 303
    token = get_csrf(client, "/legal")
    assert client.post("/auth/logout", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    assert client.get(PROTECTED_PAGE, follow_redirects=False).status_code == 303
    assert logged_in_with(client, other_device)  # still logged in on the other device


# ------------------------------------------------------ per-account login limit
def test_per_account_login_limit_blocks_the_account_not_the_client(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "RATE_LIMIT_LOGIN_ACCOUNT", "2/hour")

    assert post_login(client, ADMIN_USER, "wrong guess 1").status_code == 400
    assert post_login(client, f"  {ADMIN_USER.upper()} ", "wrong guess 2").status_code == 400  # same account
    blocked = post_login(client, ADMIN_USER, "wrong guess 3")
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "300"
    assert "Too many login attempts. Try again later." in blocked.text
    # Even the right password is refused while the account is locked ...
    assert post_login(client, ADMIN_USER, ADMIN_PASS).status_code == 429
    # ... but other user names are not affected (5 requests: still under the per-IP limit).
    assert post_login(client, "someone-else", "wrong").status_code == 400


# -------------------------------------------------------------- app wiring
@pytest.fixture
def wired_app(keep_templates) -> FastAPI:
    """The real factory plus a few probe routes (added after create_app, like user code)."""
    from app.main import create_app

    application = create_app(get_settings())

    async def dependency_view(request: Request) -> bool:
        return get_current_request() is request

    @application.post("/__probe/echo")
    async def echo(request: Request) -> dict[str, object]:
        body = await request.body()  # works although the CSRF check parsed the form first
        form = await request.form()
        return {"bytes": len(body), "x": form.get("x")}

    @application.get("/__probe/current")
    async def current(request: Request, same_in_dependency: bool = Depends(dependency_view)) -> dict[str, bool]:
        request.state.marker = "set-in-route"
        found = get_current_request()
        return {"same": found is request, "dependency": same_in_dependency,
                "state": getattr(found.state, "marker", None) == "set-in-route"}

    return application


def test_csrf_check_keeps_the_raw_body_readable(wired_app):
    with TestClient(wired_app) as browser:
        assert browser.post("/__probe/echo", data={"x": "1"}).status_code == 403  # still protected
        token = get_csrf(browser, "/")
        response = browser.post("/__probe/echo", data={"x": "hello", "csrf_token": token})
    assert response.status_code == 200, response.text
    assert response.json()["x"] == "hello"
    assert response.json()["bytes"] == len(f"x=hello&csrf_token={token}")


def test_get_current_request_returns_fastapis_own_request_object(wired_app):
    with TestClient(wired_app) as browser:
        response = browser.get("/__probe/current")
    assert response.json() == {"same": True, "dependency": True, "state": True}
    assert get_current_request() is None  # outside a request


def test_navigation_hides_links_of_excluded_routers(keep_templates, monkeypatch):
    from app.core import nav
    from app.main import create_app

    monkeypatch.setattr(nav, "_ITEMS", list(nav._ITEMS))  # create_app() refills the shared nav registry
    application = create_app(Settings(AUTOLOAD_EXCLUDE=["app.routers.media", "app.routers.vault"]))
    with TestClient(application) as browser:
        login(browser)
        page = browser.get("/chat")
        assert page.status_code == 200  # no url_path() error for the missing routes
        assert 'href="/media"' not in page.text and 'href="/vault"' not in page.text
        assert 'href="/notes"' in page.text
        assert browser.get("/vault", follow_redirects=False).status_code == 404


def test_server_timestamps_are_readable_after_insert_and_update(client):
    """``eager_defaults``: values set by the database come back with RETURNING, so reading
    ``updated_at`` after an UPDATE needs no lazy load (which would fail in async code)."""

    async def scenario(db):
        user = User(email=f"stamps-{uuid.uuid4().hex[:10]}", password_hash="x", prefs={})
        db.add(user)
        await db.commit()
        created = user.created_at
        user.is_active = False
        await db.commit()
        updated = user.updated_at
        await db.delete(user)  # a throwaway row: Elvin Ace has only the admin account
        await db.commit()
        return created, updated

    created, updated = run_db(client, scenario)
    assert isinstance(created, datetime) and isinstance(updated, datetime)


# ------------------------------------------------------- static folder safety
def test_upload_dir_inside_a_static_folder_is_refused(tmp_path):
    settings = Settings(STATIC_DIR=str(tmp_path / "st"), EXTRA_STATIC_DIRS=[],
                        UPLOAD_DIR=str(tmp_path / "st" / "uploads"))
    with pytest.raises(ValueError, match=r"UPLOAD_DIR .* is inside the public static folder 'static'"):
        setup_static(FastAPI(), settings, None)


def test_minify_cache_inside_a_static_folder_is_refused(tmp_path):
    settings = Settings(STATIC_DIR=str(tmp_path / "st"), EXTRA_STATIC_DIRS=[], UPLOAD_DIR=str(tmp_path / "up"))
    with pytest.raises(ValueError, match="MINIFY_CACHE_DIR"):
        setup_static(FastAPI(), settings, AssetMinifier(tmp_path / "st" / ".cache"))


def test_static_prefix_colliding_with_a_route_is_refused(tmp_path):
    asgi = FastAPI()

    @asgi.get("/auth/login")
    async def login_route() -> dict[str, str]:
        return {}

    settings = Settings(STATIC_DIR=str(tmp_path / "st"), UPLOAD_DIR=str(tmp_path / "up"),
                        EXTRA_STATIC_DIRS=[f"files=/auth|{tmp_path / 'files'}"])
    with pytest.raises(ValueError, match="collides with the route '/auth/login'"):
        setup_static(asgi, settings, None)


# ---------------------------------------------------------------- /readyz
def test_readyz_only_checks_the_database(client, monkeypatch):
    import app.routers.health as health_router
    import app.services.health as health_service

    async def must_not_be_called(*args, **kwargs):
        raise AssertionError("/readyz must not probe Redis, ClamAV or the LLM")

    monkeypatch.setattr(health_service, "service_status", must_not_be_called)
    assert client.get("/readyz").json() == {"ready": True}

    async def database_down() -> bool:
        return False

    monkeypatch.setattr(health_router, "database_ready", database_down)
    response = client.get("/readyz")
    assert response.status_code == 503 and response.json() == {"ready": False}


def test_logging_in_removes_every_users_expired_sessions(client):
    """Expired rows of users who never return are cleaned up by anybody's next login."""
    gone_id, _email = add_ghost_user(client)

    async def expired_session(db):
        db.add(UserSession(id=hashlib.sha256(uuid.uuid4().hex.encode()).hexdigest(), user_id=gone_id,
                           expires_at=datetime.now(UTC) - timedelta(days=1)))
        await db.commit()

    async def count(db):
        return len((await db.scalars(select(UserSession).where(UserSession.user_id == gone_id))).all())

    try:
        run_db(client, expired_session)
        assert run_db(client, count) == 1
        assert post_login(client).status_code == 303  # the admin's login does the housekeeping
        assert run_db(client, count) == 0
    finally:
        delete_user(client, gone_id)


def test_database_outage_serves_pages_as_anonymous_without_logging_out(client, monkeypatch):
    from sqlalchemy.exc import OperationalError

    import app.decorators.auth as auth_module

    assert post_login(client).status_code == 303
    assert LOGGED_IN_MARKER in client.get("/").text  # "/" -> the chat page, inside the logged-in shell

    async def database_down(db, token):
        raise OperationalError("SELECT ...", {}, ConnectionRefusedError("database is down"))

    real_loader = auth_module.load_session_user
    monkeypatch.setattr(auth_module, "load_session_user", database_down)
    home = client.get("/")
    assert home.status_code == 200 and LOGGED_IN_MARKER not in home.text  # the login page - not a 500
    assert SESSION_TOKEN_KEY in cookie_session(client)  # the session was kept ...
    assert client.get(PROTECTED_PAGE, follow_redirects=False).status_code == 303

    monkeypatch.setattr(auth_module, "load_session_user", real_loader)
    assert client.get(PROTECTED_PAGE, follow_redirects=False).status_code == 200  # ... logged in again


@pytest.mark.parametrize(("referer", "expected_next"), [
    ("http://testserver/notes?page=2", "/notes?page=2"),  # back to the page the form was on
    (None, "/"),
])
def test_form_post_with_an_expired_session_returns_to_the_form_page(client, referer, expected_next):
    from urllib.parse import parse_qs, urlsplit

    assert post_login(client).status_code == 303
    token = get_csrf(client, "/legal")
    expire_session(client, session_digest(client))

    headers = {"Referer": referer} if referer else {}
    response = client.post("/legal/accept", data={"csrf_token": token}, headers=headers, follow_redirects=False)
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert location.path == "/auth/login"
    # Not "/legal/accept": after logging in the browser would GET a POST-only URL (405).
    assert parse_qs(location.query)["next"] == [expected_next]


@pytest.mark.parametrize(("referer", "expected"), [
    ("http://testserver/notes?q=a", "/notes?q=a"),
    ("/relative/path", "/relative/path"),
    ("https://evil.example/phish", "/"),  # another site: never a redirect target
    ("http://[::1/broken", "/"),
    ("", "/"),
])
def test_same_site_referer_only_returns_paths_of_this_site(referer, expected):
    from starlette.requests import Request as StarletteRequest

    from app.decorators.auth import _same_site_referer

    headers = [(b"host", b"testserver")] + ([(b"referer", referer.encode())] if referer else [])
    request = StarletteRequest({"type": "http", "method": "POST", "path": "/x", "headers": headers,
                                "query_string": b""})
    assert _same_site_referer(request) == expected


def test_has_route_sees_routes_added_after_the_first_page(keep_templates):
    from app.main import create_app

    application = create_app(get_settings())
    with TestClient(application) as browser:
        assert browser.get("/").status_code == 200  # first render (the login page): route names get cached

        @application.get("/__probe/late", name="late_page")
        async def late() -> dict[str, str]:
            return {}

        assert "late_page" in templating._route_names(application)
