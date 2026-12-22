"""Login (credentials from .env), logout, legal notice. No sign-up: Elvin Ace has exactly one account,
used from up to 10 devices at once.

The sign-in page doubles as the app's public showcase (features, how it works, live numbers from the latest
stress runs - see app/routers/public_pages.py for what visitors may see). The legal notice is public too; only
its "I understand and accept" form (and the POST behind it) needs the login.

Login throttling: every attempt counts against RATE_LIMIT_LOGIN per IP (slowapi). Only FAILED attempts
count against the account: RATE_LIMIT_LOGIN_ACCOUNT per account from one IP address, and
ACCOUNT_FAILS_ALL_IPS times that per account from all addresses together. Once a limit is used up,
every attempt (even the right password) gets a 429 until the window ends; a successful login clears
that IP's failures. So the owner's own successful logins never lock the account, and one guessing
client cannot lock the owner out on other networks."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import update

from app.core.config import get_settings
from app.core.errors import error_response
from app.core.guards import CLIENT_COOKIE, client_blocked, client_id, client_ip
from app.core.rate_limit import clear_limit, hit_limit, limit_reached, limiter, scaled_limit
from app.core.templating import render
from app.core.url_params import is_safe_redirect
from app.db.session import DbSession
from app.decorators.auth import CurrentUser, OptionalUser, login_user, logout_user
from app.models.user_session import UserSession
from app.routers.public_pages import FEATURES, verified_summary
from app.services.admin_auth import check_login, enforce_session_cap
from app.services.auth_sessions import SESSION_TOKEN_KEY, _digest
from app.services.notifications import audit, notify
from app.services.realtime import _label

router = APIRouter(tags=["auth"])
ROUTER_ORDER = 5
#: Failed logins allowed per account from all IP addresses together, as a multiple of RATE_LIMIT_LOGIN_ACCOUNT
#: (which applies per account and IP address).
ACCOUNT_FAILS_ALL_IPS = 3


def _failure_limits(account: str, ip: str) -> list[tuple[str, tuple[str, ...]]]:
    """``(limit, identifiers)`` of the failed-login counters: per account + IP, and per account (all IPs)."""
    per_client = get_settings().RATE_LIMIT_LOGIN_ACCOUNT
    return [(per_client, ("login-fail", account, ip)),
            (scaled_limit(per_client, ACCOUNT_FAILS_ALL_IPS), ("login-fail", account))]


def _safe_next(target: str | None) -> str:
    return target if is_safe_redirect(target) else ""


def _with_cid(request: Request, response: Response) -> Response:
    if not client_id(request):
        response.set_cookie(CLIENT_COOKIE, secrets.token_hex(16), max_age=10 * 365 * 86400, httponly=True,
                            samesite="lax", secure=get_settings().session_https_only)
    return response


async def _login_form(request: Request, db: DbSession, *, next_url: str, username: str = "",
                      errors: list[str] | None = None, status_code: int = 200) -> Response:
    """The sign-in page: the form plus the public showcase (features, live stress-run numbers)."""
    return _with_cid(request, render("auth/login.html", {
        "title": "Sign in", "next_url": next_url, "username": username, "errors": errors or [],
        "features": FEATURES, "verified": await verified_summary(db),
    }, status_code=status_code))


@router.get("/auth/login", response_class=HTMLResponse, name="login_page")
async def login_page(request: Request, db: DbSession, user: OptionalUser, next: str | None = None) -> Response:
    if user is not None:
        return RedirectResponse(_safe_next(next) or "/", status_code=303)
    return await _login_form(request, db, next_url=_safe_next(next))


@router.post("/auth/login", response_class=HTMLResponse, name="login")
@limiter.limit(get_settings().RATE_LIMIT_LOGIN)
async def login(request: Request, db: DbSession, username: Annotated[str, Form(max_length=120)],
                password: Annotated[str, Form(max_length=1024)],
                next: Annotated[str, Form(max_length=2048)] = "") -> Response:
    if client_blocked(request):  # its client-id cookie or its IP address
        return error_response(request, 403, "This device has been blocked from using Elvin Ace.")
    failures = _failure_limits(username.strip().lower(), client_ip(request))
    if any(limit_reached(limit, *ids) for limit, ids in failures):  # only failed attempts are counted
        return error_response(request, 429, "Too many login attempts. Try again later.",
                              headers={"Retry-After": "300"}, retry_after=300)
    user = await check_login(db, username, password)
    if user is None:
        for limit, ids in failures:
            hit_limit(limit, *ids)
        await audit("login.failed", username[:80], {"ip": client_ip(request)}, ip=client_ip(request))
        return await _login_form(request, db, next_url=_safe_next(next), username=username,
                                 errors=["Wrong username or password."], status_code=400)
    per_client, client_ids = failures[0]
    clear_limit(per_client, *client_ids)  # the right password: forget this IP's earlier typos
    await login_user(request, db, user)
    token = request.session.get(SESSION_TOKEN_KEY)
    cid = client_id(request) or secrets.token_hex(16)
    request.session["cid"] = cid
    label = _label(request.headers.get("user-agent", ""))
    await db.execute(update(UserSession).where(UserSession.id == _digest(token)).values(
        ip=client_ip(request), client_id=cid, device_label=label, last_seen_at=datetime.now(UTC)))
    await db.commit()
    dropped = await enforce_session_cap(db, user.id)
    await audit("login", label, {"ip": client_ip(request)}, ip=client_ip(request))
    await notify("New sign-in", f"{label} ({client_ip(request)}) signed in.", level="info", kind="security",
                 link="/devices")
    if dropped:
        await notify("Old session signed out", "More than 10 devices were signed in: the oldest was signed out.",
                     level="warn", kind="security", link="/devices")
    response = RedirectResponse(_safe_next(next) or "/", status_code=303)
    if not client_id(request):
        response.set_cookie(CLIENT_COOKIE, cid, max_age=10 * 365 * 86400, httponly=True, samesite="lax",
                            secure=get_settings().session_https_only)
    return response


@router.post("/auth/logout", name="logout")
async def logout(request: Request, db: DbSession) -> RedirectResponse:
    await logout_user(request, db)
    return RedirectResponse("/auth/login", status_code=303)


@router.get("/legal", response_class=HTMLResponse, name="legal_page")
async def legal_page(user: OptionalUser) -> Response:
    """The disclaimer, readable without signing in (it is linked from the sign-in page). Only a signed-in user
    gets the "I understand and accept" form; its POST below still needs the login. The access gate
    (app/core/access.py) sends signed-in users here until they accepted the current LEGAL_VERSION."""
    version = get_settings().LEGAL_VERSION
    accepted = user is not None and user.legal_accepted == version
    return render("legal.html", {"title": "Disclaimer", "accepted": accepted, "legal_version": version})


@router.post("/legal/accept", name="legal_accept")
async def legal_accept(user: CurrentUser, db: DbSession) -> RedirectResponse:
    user.legal_accepted = get_settings().LEGAL_VERSION
    db.add(user)
    await db.commit()
    return RedirectResponse("/", status_code=303)
