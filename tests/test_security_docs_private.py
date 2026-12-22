"""The API docs and the OpenAPI schema are for the signed-in owner only (the app listens on the LAN)."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/docs/oauth2-redirect"])
def test_docs_pages_redirect_anonymous_visitors_to_login(client, path):
    response = client.get(path, follow_redirects=False, headers={"accept": "text/html"})
    assert response.status_code in (302, 303)
    assert "/auth/login" in response.headers["location"]


def test_openapi_schema_needs_login(client):
    response = client.get("/openapi.json", follow_redirects=False)
    assert response.status_code in (303, 401)
    assert "paths" not in response.text


@pytest.mark.parametrize("path", ["/docs", "/redoc"])
def test_docs_pages_work_for_the_owner(auth_client, path):
    response = auth_client.get(path)
    assert response.status_code == 200 and "/openapi.json" in response.text


def test_openapi_schema_for_the_owner_hides_the_docs_routes(auth_client):
    schema = auth_client.get("/openapi.json").json()
    assert "/api/queue" in schema["paths"]
    assert not {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"} & set(schema["paths"])


def test_nothing_can_be_changed_before_the_legal_notice_is_accepted(client):
    """Pages redirect to /legal; state-changing API calls are refused (reads stay open for the page shell)."""
    from tests.conftest import ADMIN_PASS, api_headers, get_csrf, login
    from tests.test_core_flow import _reset_legal

    _reset_legal()
    token = get_csrf(client)
    assert client.post("/auth/login", data={"username": "admin", "password": ADMIN_PASS, "csrf_token": token},
                       follow_redirects=False).status_code == 303
    headers = api_headers(client)
    refused = client.post("/api/notes", json={"title": "before legal", "body": "x"}, headers=headers)
    assert refused.status_code == 428 and "legal notice" in refused.json()["detail"]
    assert client.get("/api/queue", headers={"accept": "application/json"}).status_code == 200
    login(client)  # accepts the notice
    created = client.post("/api/notes", json={"title": "after legal", "body": "x"}, headers=api_headers(client))
    assert created.status_code in (200, 201), created.text


def test_https_settings_need_both_files_and_turn_on_secure_cookies(tmp_path):
    from pydantic import ValidationError

    from app.core.config import BASE_DIR, Settings

    plain = Settings(APP_ENV="development", SSL_CERTFILE="", SSL_KEYFILE="")
    assert not plain.tls_enabled and plain.session_https_only is False
    with pytest.raises(ValidationError, match="SSL_CERTFILE and SSL_KEYFILE"):
        Settings(APP_ENV="development", SSL_CERTFILE="data/tls/server.crt")
    tls = Settings(APP_ENV="development", SSL_CERTFILE="data/tls/server.crt", SSL_KEYFILE="data/tls/server.key")
    assert tls.tls_enabled and tls.session_https_only is True  # cookies get the Secure flag over HTTPS
    certfile = tls.SSL_CERTFILE
    assert certfile == (BASE_DIR / "data" / "tls" / "server.crt").resolve()  # relative to the project root


def test_only_windows_connection_resets_are_quieted():
    import asyncio

    from app.main import quiet_connection_resets

    seen = []
    loop = asyncio.new_event_loop()
    try:
        loop.default_exception_handler = lambda context: seen.append(context["message"])  # type: ignore[method-assign]
        quiet_connection_resets(loop)
        handler = loop.get_exception_handler()
        handler(loop, {"message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
                       "exception": ConnectionResetError(10054, "forcibly closed")})
        handler(loop, {"message": "Task exception was never retrieved", "exception": RuntimeError("real bug")})
    finally:
        loop.close()
    assert seen == ["Task exception was never retrieved"]
