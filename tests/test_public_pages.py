"""Public pages (no login): the sign-in showcase (/auth/login), the disclaimer (/legal) and the stress-test summary
(/stress, app/routers/public_pages.py).

* visitors can open all three; the pages are strict-CSP compatible and carry the short disclaimer;
* they never show private data: no endpoint paths (a public API map was a security finding), failure messages,
  notes, hosts or addresses of stored stress runs - only an allow-list of aggregate numbers;
* the login form works exactly as before (fields, CSRF, next, errors, the client-id cookie);
* accepting the legal notice still needs the login; the CSRF and legal gates are unchanged;
* the access gate opens exactly one new path, /stress.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError

from app.core.config import get_settings
from app.core.guards import CLIENT_COOKIE
from app.routers import public_pages
from tests.conftest import ADMIN_PASS, ADMIN_USER, CSRF_FIELD_RE, api_headers, get_csrf, login, run_db
from tests.test_core_flow import _reset_legal
from tests.test_security_headers import LOGGED_IN_MARKER, assert_strict_csp_compatible

PUBLIC_PAGES = ["/auth/login", "/legal", "/stress"]
SHORT_DISCLAIMER = "AI can be wrong - check important facts. Risky actions always ask for your approval."
# Private details of a stored run that must never reach a public page.
PRIVATE_PATH = "/api/secret-endpoint-for-the-test"
PRIVATE_ERROR = "HTTPError('private failure message marker')"
PRIVATE_NOTE = "host http://10.9.8.7:8777 private-note-marker"
RUNS = [  # oldest first
    {"name": "Older run", "users": 10, "duration_s": 60, "requests": 1000, "failures": 0, "rps": 16.5,
     "p50_ms": 20, "p95_ms": 150, "p99_ms": 400, "max_ms": 900},
    {"name": "Middle run", "users": 30, "duration_s": 256, "requests": 2888, "failures": 1, "rps": 11.32,
     "p50_ms": 15, "p95_ms": 330, "p99_ms": 4200, "max_ms": 9000},
    {"name": f"Newest run against {PRIVATE_PATH} on http://192.168.1.50:8777", "users": 60, "duration_s": 180,
     "requests": 4592, "failures": 0, "rps": 25.53, "p50_ms": 13, "p95_ms": 110, "p99_ms": 170, "max_ms": 800},
]
STATIC = get_settings().STATIC_DIR


def page(client, path: str):
    return client.get(path, headers={"accept": "text/html"}, follow_redirects=False)


@pytest.fixture
def seeded_runs(client, monkeypatch):
    """The three RUNS stored through the results service - with a per-endpoint table, failure messages, history and
    notes that must stay private - as the newest runs; the public lists are cut to exactly these three."""
    from app.models.system import StressRun
    from app.services.stress_results import save_run

    endpoint = {"method": "GET", "name": PRIVATE_PATH, "requests": 10, "failures": 1, "failure_pct": 10.0,
                "errors": [{"error": PRIVATE_ERROR, "occurrences": 1}]}

    async def seed(db):
        ids = []
        start = datetime.now(UTC) + timedelta(minutes=5)  # newer than runs other tests may have left behind
        for i, spec in enumerate(RUNS):
            row = await save_run(db, {**spec, "endpoints": [endpoint], "history": [{"t": 1, "p95": 99}],
                                      "notes": PRIVATE_NOTE})
            row.created_at = start + timedelta(minutes=i)
            ids.append(row.id)
        await db.commit()
        return ids

    ids = run_db(client, seed)
    monkeypatch.setattr(public_pages, "STRESS_PAGE_RUNS", len(RUNS))
    monkeypatch.setattr(public_pages, "VERIFIED_RUNS", len(RUNS))
    yield ids

    async def cleanup(db):
        await db.execute(delete(StressRun).where(StressRun.id.in_(ids)))
        await db.commit()

    run_db(client, cleanup)


# ------------------------------------------------------------------ anonymous access
@pytest.mark.parametrize("path", PUBLIC_PAGES)
def test_visitors_can_open_the_public_pages(client, path):
    response = page(client, path)

    assert response.status_code == 200, response.text[:300]
    assert response.headers["content-type"].startswith("text/html")
    assert_strict_csp_compatible(response)  # nonce on every script, no inline handlers / style attributes
    assert LOGGED_IN_MARKER not in response.text  # the public layout, not the app shell
    assert SHORT_DISCLAIMER in response.text
    assert 'href="/legal"' in response.text and 'href="/stress"' in response.text


@pytest.mark.parametrize("path", PUBLIC_PAGES)
def test_public_pages_never_show_endpoints_or_private_run_details(client, seeded_runs, path):
    text = page(client, path).text

    for secret in (PRIVATE_PATH, "secret-endpoint", PRIVATE_ERROR, "private failure", "private-note-marker",
                   "10.9.8.7", "192.168.1.50", "192.168.1.50:8777"):
        assert secret not in text, secret
    assert "/api/" not in text and "/v1/" not in text  # no API paths at all on a public page
    assert ADMIN_USER not in re.findall(r'value="([^"]*)"', text)  # the account name is never pre-filled


def test_run_names_lose_paths_urls_and_addresses():
    clean = public_pages.public_name
    assert clean("load /api/chats only") == "load … only"
    assert clean("models (/v1/models?x=1)") == "models (…)"
    assert clean("host http://127.0.0.1:8777 run") == "host … run"
    assert clean("10.0.0.5:8777 smoke") == "… smoke"
    for keep in ("Pages + APIs, 60 users, 3 min", "50/50 mix, users/s", "Stress run 2026-12-16 16:09"):
        assert clean(keep) == keep
    assert clean("") == clean(None) == "Stress run"
    long = clean("x" * 300)
    assert len(long) == 90 and long.endswith("…")


def test_public_runs_are_an_allow_list_of_the_results_service_numbers(client, seeded_runs):
    from app.models.system import StressRun
    from app.services.stress_results import run_summary

    newest_id = seeded_runs[-1]
    row = run_db(client, lambda db: db.get(StressRun, newest_id))
    full = run_summary(row)
    public = next(r for r in run_db(client, lambda db: public_pages.public_runs(db, 3)) if r["requests"] == 4592)

    assert set(public) == {*public_pages.PUBLIC_RUN_FIELDS, "date", "display"}
    for key in public_pages.PUBLIC_RUN_FIELDS:
        if key != "name":
            assert public[key] == full[key], key  # the same maths as the signed-in /results page
    assert public["name"] == "Newest run against … on …"
    assert full["notes"] == PRIVATE_NOTE and full["endpoint_count"] == 1  # private: never copied
    assert public["display"]["p95"] == "110 ms" and public["display"]["duration"] == "3 min"


def test_unreadable_database_gives_no_numbers_instead_of_an_error():
    class BrokenSession:
        rolled_back = False

        async def execute(self, *args, **kwargs):
            raise OperationalError("SELECT ...", {}, ConnectionRefusedError("database is down"))

        async def rollback(self):
            self.rolled_back = True

    db = BrokenSession()
    assert asyncio.run(public_pages.public_runs(db, 3)) is None
    assert db.rolled_back
    assert asyncio.run(public_pages.verified_summary(BrokenSession())) is None


def test_public_pages_render_while_the_database_is_down(client, monkeypatch):
    def unreachable(*columns):
        raise OperationalError("SELECT ...", {}, ConnectionRefusedError("database is down"))

    monkeypatch.setattr(public_pages, "select", unreachable)
    login_page = page(client, "/auth/login")
    assert login_page.status_code == 200 and 'action="/auth/login"' in login_page.text
    stress = page(client, "/stress")
    assert stress.status_code == 200 and "cannot be read right now" in stress.text


# ------------------------------------------------------------------ the sign-in showcase
def test_login_page_shows_every_feature_area_of_the_readme(client):
    text = page(client, "/auth/login").text
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    table = readme.split("## What it does", 1)[1].split("\n## ", 1)[0]
    areas = re.findall(r"^\| \*\*(.+?)\*\* \|", table, re.MULTILINE)
    titles = [f["title"] for f in public_pages.FEATURES]

    assert len(areas) >= 12
    for area in areas:  # e.g. "Browser" -> "Browser + extension"
        assert any(title.lower().startswith(area.lower()) for title in titles), area
    assert "Security" in titles
    for feature in public_pages.FEATURES:
        assert f'id="feat-{feature["key"]}"' in text and html.escape(feature["title"]) in text
        assert html.escape(feature["text"], quote=False) in text
    for chip in ("Notes", "To-dos", "Reminders", "Contacts", "Mail", "Media"):  # Life covers all of them
        assert f'<li class="feat-tag">{chip}</li>' in text


def test_login_page_has_the_hero_and_the_how_it_works_diagram(client):
    text = page(client, "/auth/login").text

    assert re.search(r'<h1 id="hero-title"[^>]*>Elvin <span class="pub-gradient">Ace</span></h1>', text)
    assert "A local-first agentic AI workspace that plans and completes multi-step work" in text
    assert text.count("<h1") == 1
    for layout in ("hww", "hwt"):  # the wide and the tall drawing, each one labelled image
        assert f'role="img" aria-labelledby="{layout}-title {layout}-desc"' in text
        assert f'<title id="{layout}-title">How Elvin Ace works</title>' in text
    for label in ("Your devices", "Local models", "Data &amp; security", "GPU hand-over", "encrypted at rest"):
        assert label in text, label
    assert 'id="features"' in text and 'id="how"' in text and 'id="verified"' in text
    assert not re.search(r'(?:src|href)="(?:https?:)?//', text)  # no CDN fonts or scripts: everything is local


def test_login_page_shows_the_latest_stress_run_in_the_verified_strip(client, seeded_runs):
    text = page(client, "/auth/login").text
    strip = text.split('id="verified"', 1)[1].split('id="features"', 1)[0]

    assert "Verified under load" in strip and 'href="/stress"' in strip
    assert "“Newest run against … on …”" in strip and "60 users" in strip and "3 min" in strip
    assert re.search(r"<dt>Requests</dt><dd>4,592<span[^>]*>25.53 per second</span>", strip)  # the latest run
    assert re.search(r"<dt>p95 latency</dt><dd>110 ms<span[^>]*>p50 13 ms · p99 170 ms</span>", strip)
    assert "No failed requests" in strip and "0% of requests" in strip
    assert re.search(r"<dt>Last 3 runs</dt><dd>8,480<span[^>]*>requests · 1 failed</span>", strip)  # totals
    assert re.search(r'<time datetime="[^"]+" data-local-time>\d\d \w{3} \d{4}, \d\d:\d\d UTC</time>', strip)


def test_login_page_without_any_run_says_so(client, monkeypatch):
    async def no_runs(db, limit):
        return []

    monkeypatch.setattr(public_pages, "public_runs", no_runs)
    text = page(client, "/auth/login").text
    assert "No stress run has been recorded yet." in text and "Verified under load" in text


def test_login_template_without_the_showcase_data_still_renders_the_form():
    """A caller that passes only the form values (e.g. an older route during a reload) gets no empty sections."""
    from fastapi.testclient import TestClient

    from app.core.templating import init_templates, render
    from app.main import create_app

    application = create_app()

    @application.get("/probe-login-template")
    async def probe():
        return render("auth/login.html", {"title": "x", "next_url": "", "username": "", "errors": []})

    try:
        text = TestClient(application).get("/probe-login-template").text
    finally:
        init_templates(get_settings())  # create_app() re-initialised the shared Jinja environment
    assert 'action="/auth/login"' in text and 'id="how"' in text
    assert 'id="features"' not in text and 'id="verified"' not in text


def test_login_form_is_unchanged(client):
    response = page(client, "/auth/login?next=%2Fnotes")
    text = response.text

    assert response.status_code == 200
    forms = re.findall(r"<form\b[^>]*>", text)
    assert forms == ['<form method="post" action="/auth/login" class="pub-signin-card space-y-4" autocomplete="on">']
    assert CSRF_FIELD_RE.search(text)
    assert '<input type="hidden" name="next" value="/notes">' in text
    assert re.search(r'<input class="input mt-1" name="username" value="" autocomplete="username" required '
                     r'maxlength="120" autofocus>', text)
    assert re.search(r'<input class="input mt-1" type="password" name="password" autocomplete="current-password" '
                     r'required maxlength="1024">', text)
    submits = re.findall(r"<button\b[^>]*>.*?</button>", text, re.S)
    assert [b for b in submits if 'type="submit"' in b] == ['<button class="btn btn-primary w-full" type="submit">'
                                                            'Sign in</button>']
    assert CLIENT_COOKIE in response.cookies  # the device's client id, as before
    assert "httponly" in next(c for c in response.headers.get_list("set-cookie") if c.startswith(CLIENT_COOKIE)).lower()


def test_login_still_works_and_errors_render_on_the_showcase(client):
    token = get_csrf(client, "/auth/login")
    wrong = client.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS + "!",
                                             "csrf_token": token, "next": "/notes"}, follow_redirects=False)
    assert wrong.status_code == 400
    assert '<div class="alert alert-error" role="alert">Wrong username or password.</div>' in wrong.text
    assert f'name="username" value="{ADMIN_USER}"' in wrong.text and 'name="next" value="/notes"' in wrong.text
    assert "Verified under load" in wrong.text and 'id="features"' in wrong.text

    right = client.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token,
                                             "next": "/notes"}, follow_redirects=False)
    assert right.status_code == 303 and right.headers["location"] == "/notes"
    assert page(client, "/auth/login").status_code == 303  # signed in: the showcase is for visitors


def test_login_without_csrf_token_is_still_refused(client):
    get_csrf(client, "/auth/login")
    response = client.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS},
                           headers={"accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 403


# ------------------------------------------------------------------ /legal
def test_legal_text_is_public_but_has_no_accept_form_for_visitors(client):
    text = page(client, "/legal").text

    assert "No warranty, no liability, no responsibility." in text
    assert "AI output can be wrong." in text and "Third-party models, services and sites" in text
    assert "I understand and accept" not in text and 'action="/legal/accept"' not in text
    assert 'href="/auth/login"' in text  # visitors are pointed to the sign-in instead
    assert f"version {get_settings().LEGAL_VERSION}" in text


def test_accepting_the_legal_notice_still_needs_the_login(client):
    token = get_csrf(client, "/legal")
    response = client.post("/legal/accept", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/auth/login?next=")
    assert client.post("/legal/accept", data={}, follow_redirects=False).status_code == 403  # CSRF gate unchanged


def test_signed_in_users_still_accept_the_legal_notice_first(client):
    _reset_legal()
    token = get_csrf(client, "/auth/login")
    assert client.post("/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
                       follow_redirects=False).status_code == 303

    gated = page(client, "/chat")
    assert gated.status_code == 303 and gated.headers["location"] == "/legal"
    assert page(client, "/results").headers.get("location") == "/legal"  # the full results stay behind the gate
    legal = page(client, "/legal")
    assert legal.status_code == 200 and LOGGED_IN_MARKER in legal.text  # the app shell for signed-in users
    assert "I understand and accept" in legal.text and 'action="/legal/accept"' in legal.text
    stress = page(client, "/stress")  # public: open before the notice was accepted (OPEN_PREFIXES) ...
    assert stress.status_code == 200 and LOGGED_IN_MARKER not in stress.text  # ... without the app shell, whose
    assert 'data-user=""' in stress.text and 'href="/">Open the app</a>' in stress.text  # scripts would write (428)
    refused = client.post("/api/notes", json={"title": "x", "body": "y"}, headers=api_headers(client))
    assert refused.status_code == 428

    login(client)  # accepts the notice
    accepted = page(client, "/legal").text
    assert "You accepted these terms." in accepted and "I understand and accept" not in accepted
    assert page(client, "/chat").status_code == 200


def test_access_gate_opens_exactly_the_public_stress_page():
    from app.core.access import OPEN_PREFIXES

    assert set(OPEN_PREFIXES) == {"/auth", "/static", "/socket.io", "/healthz", "/readyz", "/legal", "/integrity",
                                  "/favicon", "/api/integrity", "/v1/", "/stress"}
    assert "/" not in OPEN_PREFIXES and "/api" not in OPEN_PREFIXES and "/results" not in OPEN_PREFIXES


# ------------------------------------------------------------------ /stress
def test_stress_page_lists_the_latest_runs_with_aggregate_numbers(client, seeded_runs):
    text = page(client, "/stress").text

    names = ["Newest run against … on …", "Middle run", "Older run"]
    positions = [text.index(name) for name in names]
    assert positions == sorted(positions)  # newest first
    for value in ("4,592", "2,888", "1,000", "60", "3 min", "4 min 16 s", "1 min",  # requests, users, duration
                  "13 ms", "110 ms", "170 ms", "330 ms", "4.2 s", "400 ms"):  # p50 / p95 / p99
        assert value in text, value
    kpis = text.split("<dl", 1)[1].split("</dl>", 1)[0]
    assert "<dd>3</dd>" in kpis and "<dd>8,480</dd>" in kpis and "<dd>60</dd>" in kpis  # runs, requests, peak users
    assert "Some requests failed" in kpis and "0.012% of requests" in kpis  # 1 of 8,480
    assert 'href="/auth/login?next=%2Fresults"' in text  # the details need the login
    assert "Disclaimer:</strong> results describe one run on this hardware" in text


def test_stress_chart_data_holds_only_the_chart_numbers(client, seeded_runs):
    text = page(client, "/stress").text
    raw = re.search(r'<script id="stress-chart-data" type="application/json" nonce="[^"]+">(.*?)</script>', text,
                    re.S).group(1)
    points = json.loads(raw)

    assert [p["name"] for p in points] == ["Newest run against … on …", "Middle run", "Older run"]
    assert all(set(p) == {"name", "at", "p50", "p95", "p99"} for p in points)
    assert points[0]["p95"] == 110 and points[1]["p99"] == 4200
    assert datetime.fromisoformat(points[0]["at"]) > datetime.fromisoformat(points[1]["at"])  # newest first
    assert re.search(r'<script src="/static/vendor/chart\.umd\.min\.js\?v=\w+" nonce="', text)  # vendored, local
    assert re.search(r'<script type="module" src="/static/js/pages/login-stress\.js\?v=\w+" nonce="', text)


def test_stress_page_without_runs_has_no_chart(client, monkeypatch):
    async def no_runs(db, limit):
        return []

    monkeypatch.setattr(public_pages, "public_runs", no_runs)
    text = page(client, "/stress").text
    assert "No stress run has been recorded yet." in text
    assert "stress-chart-data" not in text and "chart.umd.min.js" not in text


def test_signed_in_users_see_the_summary_in_the_app_shell(auth_client, seeded_runs):
    response = page(auth_client, "/stress")

    assert response.status_code == 200
    assert_strict_csp_compatible(response)
    assert LOGGED_IN_MARKER in response.text and 'href="/results"' in response.text
    assert PRIVATE_PATH not in response.text and "private-note-marker" not in response.text


def test_stress_page_leaves_the_shell_out_while_the_integrity_gate_blocks(auth_client, monkeypatch):
    from app.core import access

    monkeypatch.setitem(access.INTEGRITY, "blocked", True)
    assert page(auth_client, "/chat").headers.get("location") == "/integrity"  # the gate itself is unchanged
    stress = page(auth_client, "/stress")
    assert stress.status_code == 200 and LOGGED_IN_MARKER not in stress.text and "Open the app" in stress.text
    monkeypatch.setitem(access.INTEGRITY, "blocked", False)
    assert LOGGED_IN_MARKER in page(auth_client, "/stress").text


def test_stress_route_lives_in_its_own_public_router(app):
    from fastapi.routing import iter_route_contexts

    assert app.url_path_for("stress_public") == "/stress"
    owners = {ctx.path: ctx.endpoint.__module__ for ctx in iter_route_contexts(app.routes) if ctx.endpoint}
    assert owners.get("/stress") == "app.routers.public_pages"


# ------------------------------------------------------------------ scripts
@pytest.mark.parametrize("name", ["login.js", "login-stress.js"])
def test_public_scripts_follow_the_ui_and_csp_rules(name):
    source = (STATIC / "js" / "pages" / name).read_text(encoding="utf-8")
    assert not re.search(r"\b(alert|confirm|prompt)\s*\(", source)
    assert not re.search(r"\beval\s*\(|new Function\s*\(|\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML", source)
    assert 'setAttribute("style"' not in source and "/api/" not in source
