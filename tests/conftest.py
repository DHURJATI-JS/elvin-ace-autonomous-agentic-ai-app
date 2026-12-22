"""Shared test fixtures for Elvin Ace.

The environment is configured *before* the app is imported: SQLite in a temp folder, no Redis/ClamAV/LLM network,
hash embeddings, fast bcrypt, in-memory rate limits, no background workers, a fixed admin login, and the
developer's own .env ignored. Feature tests use:

* ``client`` - TestClient with the app lifespan; ``auth_client`` - logged in + legal notice accepted;
* ``api_headers(client)`` - CSRF + Origin headers for JSON calls (add X-Idempotency-Key yourself if needed);
* ``fake_llm`` - every LLM call returns canned text (``fake_llm.reply = "..."``, ``fake_llm.json_reply = {...}``);
* ``drain_jobs()`` - run every queued job synchronously (the queue has no workers in tests);
* ``run_db(client, fn)`` - ``await fn(db)`` on a running TestClient's event loop;
* ``cookie_session(client)`` - the client's (signed) session cookie, decoded;
* ``login_limit`` - POST /auth/login throttled at the production default (5/minute) for one test;
* ``NONCE_HEADER_RE`` / ``NONCE_ATTR_RE`` - the CSP nonce in the header / in ``nonce="..."`` attributes.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="elvin-tests-"))
ADMIN_USER = "admin"
ADMIN_PASS = "test-admin-password-123"
os.environ.update({
    "ENV_FILE": str(_TMP / "no.env"),
    "APP_ENV": "test",
    "DEBUG": "false",
    "SECRET_KEY": "test-secret-key-for-the-test-suite-0123456789",
    "DATA_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    "DATABASE_URL": f"sqlite+aiosqlite:///{(_TMP / 'test.db').as_posix()}",
    "DB_AUTO_CREATE": "true",
    "REDIS_ENABLED": "false",
    "CLAMAV_ENABLED": "false",
    "EMBEDDINGS_BACKEND": "hash",
    "EMBEDDING_DIM": "768",
    "EMBEDDINGS_PRELOAD": "false",
    "LLM_ENABLED": "true",
    "LLM_BASE_URL": "http://127.0.0.1:9/v1",
    "GATEWAY_BASE_URL": "http://127.0.0.1:9/v1",
    "DMR_BASE_URL": "http://127.0.0.1:9/engines/v1",
    "GATEWAY_CONTROL_URL": "http://127.0.0.1:9",
    "LLM_MAX_RETRIES": "0",
    "BCRYPT_ROUNDS": "4",
    "RATE_LIMIT_ENABLED": "true",
    "RATE_LIMIT_DEFAULT": "5000/minute",
    "RATE_LIMIT_LOGIN": "1000/minute",
    "RATE_LIMIT_LOGIN_ACCOUNT": "1000/hour",
    "MINIFY_CACHE_DIR": str(_TMP / "minified"),
    "UPLOAD_DIR": str(_TMP / "uploads"),
    "DATA_DIR": str(_TMP / "data"),
    "ALLOWED_HOSTS": "*",
    "LOG_LEVEL": "WARNING",
    "ADMIN_USERNAME": ADMIN_USER,
    "ADMIN_PASSWORD": ADMIN_PASS,
    "QUEUE_RUN_WORKERS": "false",
    "EMBED_MANAGED": "false",
    "FLUX_ENABLED": "false",
    "ACESTEP_ENABLED": "false",
    "VOICE_ENABLED": "false",
    "QWEN_GPU_ENABLED": "false",
    "BROWSER_HEADLESS": "true",
    "KOKORO_BASE_URL": "",
})
for _key in [k for k in os.environ if k.upper().startswith("RATELIMIT_")]:
    del os.environ[_key]

from fastapi.testclient import TestClient  # noqa: E402

from app.core import config as _config  # noqa: E402
from app.core.rate_limit import limiter  # noqa: E402
from app.main import app as _app  # noqa: E402

_BASELINE_SETTINGS = _config._override
CSRF_FIELD_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)"')
#: The per-request nonce inside the Content-Security-Policy header: ``'nonce-<value>'``.
NONCE_HEADER_RE = re.compile(r"'nonce-([A-Za-z0-9_-]+)'")
#: Every ``nonce="..."`` attribute of a page (each one must carry the header's nonce).
NONCE_ATTR_RE = re.compile(r'(?<![\w-])nonce="([^"]*)"')


@pytest.fixture(scope="session")
def tmp_root() -> Path:
    return _TMP


@pytest.fixture(scope="session")
def app():
    return _app


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app, base_url="http://testserver") as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _restore_global_settings() -> Iterator[None]:
    yield
    _config.set_settings(_BASELINE_SETTINGS)


@pytest.fixture(autouse=True)
def _reset_rate_limits() -> Iterator[None]:
    limiter.reset()
    from app.core import guards
    from app.services import bg

    guards._LOCAL.clear()
    yield
    limiter.reset()
    bg.discard_deferred()


def get_csrf(client: TestClient, path: str = "/auth/login") -> str:
    response = client.get(path, headers={"accept": "text/html"})
    match = CSRF_FIELD_RE.search(response.text) or CSRF_META_RE.search(response.text)
    assert match, f"no CSRF token found on {path} ({response.status_code})"
    return match.group(1)


def login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    token = get_csrf(client, "/auth/login")
    r = client.post("/auth/login", data={"username": username, "password": password, "csrf_token": token},
                    follow_redirects=False)
    assert r.status_code == 303, r.text[:400]
    page = client.get("/legal", headers={"accept": "text/html"})
    if "I understand and accept" in page.text:
        tok = CSRF_FIELD_RE.search(page.text).group(1)
        assert client.post("/legal/accept", data={"csrf_token": tok}, follow_redirects=False).status_code == 303


def api_headers(client: TestClient, idem: str | None = None) -> dict[str, str]:
    page = client.get("/legal", headers={"accept": "text/html"})
    token = CSRF_META_RE.search(page.text).group(1)
    headers = {"X-CSRF-Token": token, "Origin": "http://testserver", "Accept": "application/json"}
    if idem:
        headers["X-Idempotency-Key"] = idem
    return headers


@pytest.fixture
def auth_client(client: TestClient) -> TestClient:
    login(client)
    return client


def cookie_session(client: TestClient) -> dict[str, Any]:
    """The client's session cookie decoded, not verified (Starlette signs base64(JSON).timestamp.signature);
    ``{}`` when there is none (an emptied session deletes the cookie)."""
    import base64

    raw = client.cookies.get(_config.get_settings().session_cookie_name)
    if raw is None:
        return {}
    data = raw.split(".", 1)[0]
    return json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))


def run_db(client: TestClient, fn: Any) -> Any:
    """``await fn(db)`` on the app's event loop (``client.portal``: use the client inside its ``with`` block),
    with a session from the app's own session factory."""
    from app.db.session import get_sessionmaker

    assert client.portal is not None, "use the client inside its `with` block (lifespan running)"

    async def runner() -> Any:
        async with get_sessionmaker()() as db:
            return await fn(db)

    return client.portal.call(runner)


@pytest.fixture
def login_limit(monkeypatch) -> int:
    """Throttle POST /auth/login at the production default RATE_LIMIT_LOGIN (5/minute) for one test; the suite
    itself runs with 1000/minute. Returns the number of attempts allowed per minute."""
    from limits import parse
    from slowapi.wrappers import Limit

    default = _config.Settings.model_fields["RATE_LIMIT_LOGIN"].default
    name = "app.routers.auth.login"  # slowapi registers route limits as "<module>.<function>"
    strict = [Limit(parse(default), lim.key_func, lim.scope, lim.per_method, lim.methods, lim.error_message,
                    lim.exempt_when, lim.cost, lim.override_defaults) for lim in limiter._route_limits[name]]
    assert strict, f"{name} has no @limiter.limit"
    monkeypatch.setitem(limiter._route_limits, name, strict)
    return parse(default).amount


class FakeLLM:
    def __init__(self) -> None:
        self.reply = "Hello from the fake model."
        self.json_reply: Any = None
        self.calls: list[list[dict[str, Any]]] = []


@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
    from app.services import llm_router
    from app.services.llm_router import LLMResult

    fake = FakeLLM()

    async def stream(self, messages, *, route="general", effort="medium", max_tokens=None, temperature=None,
                     json_mode=False, on_provider=None, log=None):
        fake.calls.append(list(messages))
        if on_provider:
            res = on_provider(LLMResult("", "gateway", "gemma", 5, False, effort, False))
            if asyncio.iscoroutine(res):
                await res
        text = json.dumps(fake.json_reply) if (fake.json_reply is not None and json_mode) else fake.reply
        for i in range(0, len(text), 7):
            yield text[i:i + 7]

    async def json_call(self, messages, *, schema=None, route="general", effort="medium", retries=1,
                        max_tokens=None, log=None, fix=None):
        fake.calls.append(list(messages))
        if fake.json_reply is None:
            raise ValueError("fake_llm.json_reply not set")
        return copy.deepcopy(fake.json_reply)  # like a model: a new answer each time, whatever was done to the last one

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    return fake


def drain_jobs(max_jobs: int = 50) -> list[str]:
    """Run queued jobs synchronously (tests have no workers). Returns the job ids that ran."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.jobs import Job
    from app.services import queue

    async def _run() -> list[str]:
        ran: list[str] = []
        for _ in range(max_jobs):
            async with get_sessionmaker()() as db:
                job_id = (await db.execute(select(Job.id).where(Job.status == "queued").order_by(Job.created_at)
                                           .limit(1))).scalar()
            if not job_id:
                break
            job = await queue._claim(job_id, "test-worker")
            if job is None:
                break
            await queue.run_job(job, "test-worker")
            from app.services.bg import wait_all

            await wait_all()
            ran.append(job_id)
        return ran

    return asyncio.run(_run())
