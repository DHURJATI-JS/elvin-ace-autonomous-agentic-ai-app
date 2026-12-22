"""``manage.py`` command line.

manage.py changes the working directory, ``sys.path`` and the console encoding when it is
imported, so it is loaded once with importlib and all of that is restored. Commands that
write files run against a temp project (``manage.BASE_DIR`` and ``app.core.static.BASE_DIR``
are monkeypatched, ``ENV_FILE`` points into it) and an autouse guard checks that the real
project is never modified: only the listings of its packages and the modification time of its
.env are compared, the real .env is never opened. Databases are SQLite files in temp folders;
"remote" services are closed ports, fake transports or a throwaway HTTP server on an ephemeral port.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import py_compile
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import jinja2
import openai
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import nav, templating
from app.core import static as static_module
from app.core.config import Settings, set_settings
from app.core.static import setup_static
from app.db.base import Base
from tests.conftest import login

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = {"run", "init-db", "db", "minify", "add-static", "new", "check", "gen-secret", "env-set",
            "wait-services", "routes", "scan", "embed", "system"}
URLSAFE = re.compile(r"^[A-Za-z0-9_-]+$")
WATCHED_DIRS = ("app/routers", "app/services", "app/decorators", "app/models", "app/schemas", "app/templates",
                "app/static", "migrations/versions")
DEAD = "127.0.0.1:9"  # the discard port: nothing ever listens there


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def manage():
    """Import manage.py without leaking its import-time side effects (cwd, sys.path, stdio)."""
    cwd, path = os.getcwd(), list(sys.path)
    streams = [(s, s.encoding, s.errors) for s in (sys.stdout, sys.stderr) if hasattr(s, "reconfigure")]
    spec = importlib.util.spec_from_file_location("elvin_manage_under_test", ROOT / "manage.py")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        os.chdir(cwd)
        sys.path[:] = path
        for stream, encoding, errors in streams:
            try:
                if (stream.encoding, stream.errors) != (encoding, errors):
                    stream.reconfigure(encoding=encoding, errors=errors)
            except (AttributeError, ValueError, OSError):
                pass
    assert module.BASE_DIR == ROOT
    return module


def _snapshot() -> tuple:
    """Listings of the packages commands write into + the real .env's modification time (never its content)."""
    def relevant(name: str) -> bool:  # ignore tool caches (__pycache__ ...)
        return name != "__pycache__"

    env_file = ROOT / ".env"
    listings = tuple(sorted(p.name for p in (ROOT / d).iterdir() if relevant(p.name)) for d in WATCHED_DIRS)
    return (env_file.exists() and env_file.stat().st_mtime_ns, listings)


@pytest.fixture(autouse=True)
def real_project_untouched():
    before = _snapshot()
    yield
    assert _snapshot() == before, "a manage.py test modified the real project"


@pytest.fixture
def keep_app_globals(monkeypatch):
    """create_app() (add-static's page-route check, the router scaffold test) replaces the shared Jinja
    environment and refills the navigation registry: put both back afterwards."""
    monkeypatch.setattr(templating, "_templates", templating._templates)
    monkeypatch.setattr(templating, "_param_filter", templating._param_filter)
    monkeypatch.setattr(nav, "_ITEMS", list(nav._ITEMS))


@pytest.fixture
def project(tmp_path, monkeypatch, manage, keep_app_globals):
    """A throw-away project folder (with a space and parentheses in its name) with one extra static folder."""
    root = tmp_path / "My Project (Test)"
    for sub in ("app/routers", "app/services", "app/decorators", "app/models", "app/schemas", "app/templates",
                "app/static"):
        (root / sub).mkdir(parents=True)
    settings = Settings(STATIC_DIR=str(root / "app" / "static"), EXTRA_STATIC_DIRS=["downloads"],
                        MINIFY_CACHE_DIR=str(root / ".cache" / "minified"))
    monkeypatch.setattr(manage, "BASE_DIR", root)
    monkeypatch.setattr(static_module, "BASE_DIR", root)
    monkeypatch.setattr(manage, "_settings", lambda: settings)
    # manage.py writes the .env that the app reads: ENV_FILE (conftest points it elsewhere).
    monkeypatch.setenv("ENV_FILE", str(root / ".env"))
    return SimpleNamespace(root=root, settings=settings, env=root / ".env")


def run(manage, *argv: str) -> None:
    args = manage.build_parser().parse_args(list(argv))
    args.func(args)


def load_module(path: Path, monkeypatch):
    name = f"elvin_scaffold_{uuid.uuid4().hex[:10]}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def use_settings(**values: Any) -> Settings:
    """Make ``Settings(**values)`` the active settings (conftest restores the baseline after the test).

    Commands read them through ``get_settings()``, and so do migrations/env.py and the embedding client.
    """
    settings = Settings(**values)
    set_settings(settings)
    return settings


def sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


# -------------------------------------------------------------------- parser
def test_parser_has_every_command(manage):
    parser = manage.build_parser()
    [subparsers] = [a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction"]
    assert set(subparsers.choices) == COMMANDS


def test_boilerplate_commands_are_gone(manage):
    # create-user made accounts that can never log in (only the .env admin can); init-env duplicated
    # scripts/init_env.py, which the installer runs.
    for name in ("cmd_create_user", "cmd_init_env", "_slug", "_free_port"):
        assert not hasattr(manage, name), name


@pytest.mark.parametrize(("argv", "handler", "expected"), [
    (["run"], "cmd_run", {"host": None, "port": None, "workers": None, "reload": None}),
    (["run", "--host", "192.0.2.10", "--port", "9000", "--workers", "2", "--no-reload"], "cmd_run",
     {"host": "192.0.2.10", "port": 9000, "workers": 2, "reload": False}),
    (["run", "--reload"], "cmd_run", {"reload": True}),
    (["init-db"], "cmd_init_db", {"create_all": False}),
    (["init-db", "--create-all"], "cmd_init_db", {"create_all": True}),
    (["db", "revision", "-m", "msg", "--empty"], "cmd_db", {"action": "revision", "message": "msg", "empty": True}),
    (["db", "downgrade", "-1"], "cmd_db", {"action": "downgrade", "revision": "-1"}),
    (["minify", "--no-clean"], "cmd_minify", {"no_clean": True}),
    (["add-static", "assets", "--url", "/a", "--path", "x"], "cmd_add_static",
     {"name": "assets", "url": "/a", "path": "x"}),
    (["new", "router", "blog"], "cmd_new", {"kind": "router", "name": "blog"}),
    (["check"], "cmd_check", {}),
    (["gen-secret"], "cmd_gen_secret", {}),
    (["system"], "cmd_system", {"question": []}),
    (["system", "why is it busy?"], "cmd_system", {"question": ["why is it busy?"]}),
    (["env-set", "KEY", "value"], "cmd_env_set", {"key": "KEY", "value": "value", "stdin": False}),
    (["env-set", "KEY", "--stdin"], "cmd_env_set", {"key": "KEY", "value": None, "stdin": True}),
    (["wait-services"], "cmd_wait_services", {"timeout": 120}),
    (["wait-services", "--timeout", "2.5"], "cmd_wait_services", {"timeout": 2.5}),
    (["routes"], "cmd_routes", {}),
    (["scan", "file.txt"], "cmd_scan", {"file": "file.txt"}),
    (["embed", "hello world"], "cmd_embed", {"text": "hello world", "document": False, "task": "search",
                                             "timeout": 30}),
    (["embed", "x", "--document", "--task", "memory", "--timeout", "5"], "cmd_embed",
     {"document": True, "task": "memory", "timeout": 5}),
])
def test_commands_parse_to_their_handlers(manage, argv, handler, expected):
    args = manage.build_parser().parse_args(argv)
    assert args.func is getattr(manage, handler)
    for key, value in expected.items():
        assert getattr(args, key) == value, key


@pytest.mark.parametrize("argv", [
    [], ["nope"], ["new", "widget", "x"], ["new", "router"], ["db", "explode"], ["run", "--port", "abc"],
    ["init-env"], ["create-user", "a@example.com"], ["embed", "x", "--task", "nope"], ["embed"],
])
def test_parser_rejects_bad_input(manage, argv, capsys):
    with pytest.raises(SystemExit) as exc:
        manage.build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_new_offers_every_scaffold_kind(manage):
    assert set(manage._SCAFFOLDS) == {"router", "service", "decorator", "model", "schema"}


def test_embed_tasks_match_the_app(manage):
    from app.services.vectors import TASKS

    assert tuple(sorted(TASKS)) == manage._EMBED_TASKS  # --help must not import the app, so they are repeated


# ---------------------------------------------------------------- subprocess
def _run_cli(*args: str) -> subprocess.CompletedProcess:
    # The child inherits ENV_FILE from conftest (a file that does not exist), never the real .env.
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter + manage.py
        [sys.executable, "manage.py", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        timeout=60, env={**os.environ, "PYTHONIOENCODING": "utf-8"}, check=False,
    )


def test_help_exits_zero_and_lists_the_commands():
    result = _run_cli("--help")
    assert result.returncode == 0, result.stderr
    assert "usage: manage.py" in result.stdout
    for command in COMMANDS:
        assert command in result.stdout
    assert "init-env" not in result.stdout and "create-user" not in result.stdout
    assert "scripts/init_env.py" in result.stdout  # where .env comes from now


def test_gen_secret_from_the_command_line(manage, capsys):
    result = _run_cli("gen-secret")
    assert result.returncode == 0, result.stderr
    secret = result.stdout.strip()
    assert len(secret) == 64 and URLSAFE.match(secret)

    run(manage, "gen-secret")
    run(manage, "gen-secret")
    first, second = capsys.readouterr().out.split()
    assert len(first) == len(second) == 64 and first != second


# ---------------------------------------------------------------- add-static
def test_add_static_creates_the_folder_and_registers_it(manage, project, capsys):
    assert not project.env.exists()
    run(manage, "add-static", "assets")
    assert (project.root / "assets").is_dir()
    assert not (ROOT / "assets").exists()
    assert dotenv_values(project.env)["EXTRA_STATIC_DIRS"] == "downloads,assets"
    out = capsys.readouterr().out
    assert "/assets" in out and "static_urls.assets" in out


def test_add_static_with_url_and_path_is_servable(manage, project):
    target = project.root / "shared files" / "dl"
    run(manage, "add-static", "dl", "--url", "files-public/", "--path", str(target))
    assert target.is_dir()
    spec = dotenv_values(project.env)["EXTRA_STATIC_DIRS"]
    assert spec == f"downloads,dl=/files-public|{target}"

    (target / "hello.txt").write_text("served", encoding="utf-8")
    asgi = FastAPI()
    registry = setup_static(asgi, Settings(STATIC_DIR=str(project.root / "app" / "static"),
                                           EXTRA_STATIC_DIRS=spec), None)
    assert registry.urls()["dl"] == "/files-public"
    assert TestClient(asgi).get("/files-public/hello.txt").text == "served"


def test_add_static_keeps_the_rest_of_the_env_file(manage, project):
    project.env.write_text("# my settings\nAPP_NAME=Mine\nEXTRA_STATIC_DIRS=downloads\nPORT=9000\n", encoding="utf-8")
    run(manage, "add-static", "assets", "--url", "/a")
    text = project.env.read_text(encoding="utf-8")
    assert text.startswith("# my settings\n")
    assert dotenv_values(project.env) == {"APP_NAME": "Mine", "EXTRA_STATIC_DIRS": "downloads,assets=/a",
                                          "PORT": "9000"}


@pytest.mark.parametrize("argv", [
    ["add-static", "1bad"], ["add-static", "a b"], ["add-static", "downloads"], ["add-static", "static"],
    ["add-static", "zz", "--url", "/downloads"], ["add-static", "zz", "--url", "/static"],
    ["add-static", "zz", "--url", "/"], ["add-static", "zz", "--url", "/a b"], ["add-static", "zz", "--url", ".."],
])
def test_add_static_rejects_invalid_input_without_side_effects(manage, project, argv):
    with pytest.raises(SystemExit, match="Cannot add the static folder: "):  # a message, not a traceback
        run(manage, *argv)
    assert not project.env.exists()
    assert not (project.root / "zz").exists()


@pytest.mark.parametrize("argv", [["add-static", "auth"], ["add-static", "public", "--url", "/chat"],
                                  ["add-static", "files"]])
def test_add_static_refuses_a_url_that_page_routes_use(manage, project, argv):
    # /auth/login, /chat and /files are pages: the server would refuse to start with this folder.
    with pytest.raises(SystemExit, match="collides with the route"):
        run(manage, *argv)
    assert not project.env.exists()
    assert not (project.root / argv[1]).exists()


# ----------------------------------------------------------------------- new
def test_new_router_scaffold(manage, project, capsys):
    run(manage, "new", "router", "My-Blog")
    out = capsys.readouterr().out
    module_path = project.root / "app" / "routers" / "my_blog.py"
    template_path = project.root / "app" / "templates" / "my_blog" / "index.html"
    assert module_path.is_file() and template_path.is_file()
    py_compile.compile(str(module_path), doraise=True)
    jinja2.Environment(autoescape=True).parse(template_path.read_text(encoding="utf-8"))
    code = module_path.read_text(encoding="utf-8")
    assert 'APIRouter(prefix="/my-blog", tags=["my_blog"])' in code
    assert 'name="my_blog_index"' in code
    assert "async def index(user: CurrentUser)" in code  # behind the login, like every page
    assert "open /my-blog" in out


def test_new_router_scaffold_serves_a_page_behind_the_login(manage, project, monkeypatch):
    from app.main import create_app

    run(manage, "new", "router", "blog")
    module = load_module(project.root / "app" / "routers" / "blog.py", monkeypatch)
    assert module.NAV == [{"label": "Blog", "href": "/blog", "icon": "circle", "group": "Work"}]
    fresh = create_app(Settings(EXTRA_TEMPLATE_DIRS=[str(project.root / "app" / "templates")]))
    fresh.include_router(module.router)

    with TestClient(fresh) as browser:
        anonymous = browser.get("/blog", follow_redirects=False)
        assert anonymous.status_code == 303 and anonymous.headers["location"] == "/auth/login?next=%2Fblog"
        login(browser)
        response = browser.get("/blog")
    assert response.status_code == 200
    assert '<h1 class="text-lg font-semibold">Blog</h1>' in response.text
    assert "Edit app/templates/blog/index.html" in response.text
    assert 'action="/auth/logout"' in response.text  # rendered inside the logged-in layout
    assert fresh.url_path_for("blog_index") == "/blog"


def test_new_service_scaffold(manage, project, monkeypatch):
    run(manage, "new", "service", "billing")
    module = load_module(project.root / "app" / "services" / "billing.py", monkeypatch)
    assert module.__all__ == ["billing_hello"]
    assert asyncio.run(module.billing_hello("Ada")) == "Hello, Ada from the billing service"


def test_new_decorator_scaffold(manage, project, monkeypatch):
    run(manage, "new", "decorator", "audit")
    # <name>_decorator.py: a module named like its function would shadow it on package import.
    assert not (project.root / "app" / "decorators" / "audit.py").exists()
    module = load_module(project.root / "app" / "decorators" / "audit_decorator.py", monkeypatch)

    @module.audit
    def add(a, b):
        return a + b

    @module.audit
    async def mul(a, b):
        return a * b

    assert add(2, 3) == 5 and add.__name__ == "add"
    assert asyncio.run(mul(2, 3)) == 6 and mul.__name__ == "mul"


def test_new_schema_scaffold(manage, project, monkeypatch):
    run(manage, "new", "schema", "invoice_item")
    module = load_module(project.root / "app" / "schemas" / "invoice_item.py", monkeypatch)
    assert module.InvoiceItemIn(name="x").name == "x"
    assert module.InvoiceItemOut(id=1, name="y").id == 1
    with pytest.raises(ValidationError):
        module.InvoiceItemIn(name="")


def test_new_model_scaffold_compiles(manage, project, capsys):
    run(manage, "new", "model", "order_line")
    path = project.root / "app" / "models" / "order_line.py"
    py_compile.compile(str(path), doraise=True)  # not imported: it would join the shared metadata
    code = path.read_text(encoding="utf-8")
    assert "class OrderLine(TimestampMixin, Base):" in code
    assert '__tablename__ = "order_lines"' in code
    assert "db revision" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["Bad Name", "1abc", "class", "a" * 42, "", "café", "a.b", "../x", "x/y",
                                  "x\\y", "_private"])
def test_new_rejects_invalid_names(manage, project, name):
    with pytest.raises(SystemExit) as exc:
        run(manage, "new", "router", name)
    assert "Invalid name" in str(exc.value.code)
    assert list((project.root / "app" / "routers").iterdir()) == []
    assert list((project.root / "app" / "templates").iterdir()) == []


def test_new_refuses_to_overwrite(manage, project):
    run(manage, "new", "service", "billing")
    path = project.root / "app" / "services" / "billing.py"
    path.write_text("# customised\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        run(manage, "new", "service", "billing")
    assert "already exists" in str(exc.value.code)
    assert path.read_text(encoding="utf-8") == "# customised\n"


def test_new_router_refuses_a_name_shadowed_by_an_existing_package(manage, project):
    package = project.root / "app" / "routers" / "api"
    package.mkdir()
    (package / "__init__.py").write_text('ROUTER_PREFIX = "/api"\n', encoding="utf-8")
    with pytest.raises(SystemExit):
        run(manage, "new", "router", "api")


# ------------------------------------------------------------------- env-set
def test_env_set_creates_and_updates_keys(manage, project, capsys):
    run(manage, "env-set", "FEATURE_FLAG", "1")
    assert dotenv_values(project.env) == {"FEATURE_FLAG": "1"}
    project.env.write_text("# keep\nOTHER=x\nFEATURE_FLAG=1\n", encoding="utf-8")
    run(manage, "env-set", "FEATURE_FLAG", "2")
    assert dotenv_values(project.env) == {"OTHER": "x", "FEATURE_FLAG": "2"}
    assert project.env.read_text(encoding="utf-8").startswith("# keep\n")
    assert "FEATURE_FLAG updated" in capsys.readouterr().out


def test_env_set_reads_secrets_from_stdin(manage, project, monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("s3cret value#1\r\n"))
    run(manage, "env-set", "GATEWAY_API_KEY", "--stdin")
    assert dotenv_values(project.env) == {"GATEWAY_API_KEY": "s3cret value#1"}
    with pytest.raises(SystemExit, match="Give a value or use --stdin"):
        run(manage, "env-set", "GATEWAY_API_KEY")


@pytest.mark.parametrize("key", ["lower", "1ABC", "WITH-DASH", "A B", ""])
def test_env_set_rejects_invalid_keys(manage, project, key):
    with pytest.raises(SystemExit):
        run(manage, "env-set", key, "v")
    assert dotenv_values(project.env) == {}


@pytest.mark.parametrize("value", ["plain", 'a"b', "x=y", "back\\slash", "$HOME", "https://example.com/v1?x=1&y=2",
                                   "Zoë", "p@ss:w/rd%"])
def test_env_set_round_trips_values(manage, project, value):
    run(manage, "env-set", "SOME_KEY", value)
    assert dotenv_values(project.env)["SOME_KEY"] == value


@pytest.mark.parametrize("value", ["Answer in Markdown #headings", " leading space", "trailing space ", "'quoted'"])
def test_env_set_round_trips_values_with_comment_chars_spaces_or_quotes(manage, project, value):
    run(manage, "env-set", "LLM_SYSTEM_PROMPT", value)
    assert dotenv_values(project.env)["LLM_SYSTEM_PROMPT"] == value


# -------------------------------------------------------------------- minify
def test_minify_command_prebuilds_every_static_folder(manage, project, capsys):
    (project.root / "app" / "static" / "a.js").write_text("function  a ( ) {  return 1 ; }", encoding="utf-8")
    (project.root / "downloads").mkdir()
    (project.root / "downloads" / "m.css").write_text("a  {  color : red ;  }", encoding="utf-8")
    cache = project.settings.MINIFY_CACHE_DIR

    run(manage, "minify")
    assert "Minified 2 file(s)" in capsys.readouterr().out
    names = sorted(p.name for p in cache.iterdir())
    assert len(names) == 2 and names[0].startswith("a.") and names[1].startswith("m.")
    assert (cache / names[0]).read_text(encoding="utf-8") == "function a(){return 1;}"

    stale = cache / "stale.0123456789abcdef0123.js"  # named like a cache entry
    stale.write_text("x", encoding="utf-8")
    foreign = cache / "notes.txt"  # not a cache entry: must never be deleted
    foreign.write_text("keep me", encoding="utf-8")
    run(manage, "minify", "--no-clean")
    assert stale.exists()
    run(manage, "minify")
    assert "1 stale cache file(s) removed" in capsys.readouterr().out
    assert not stale.exists() and foreign.exists()


def test_minify_command_resolves_folders_like_the_server(manage, project, monkeypatch, capsys):
    external = project.root / "external assets"
    external.mkdir()
    (external / "x.js").write_text("var  x = 1 ;", encoding="utf-8")
    monkeypatch.setenv("ELVIN_EXTERNAL_ASSETS", str(external))
    settings = Settings(STATIC_DIR=str(project.root / "app" / "static"),
                        EXTRA_STATIC_DIRS=["ext|$ELVIN_EXTERNAL_ASSETS"],
                        MINIFY_CACHE_DIR=str(project.root / ".cache" / "minified"))
    monkeypatch.setattr(manage, "_settings", lambda: settings)
    registry = setup_static(FastAPI(), settings, None)
    assert registry.get("ext").directory == external.resolve()  # the server finds the folder ...

    run(manage, "minify")
    assert "Minified 1 file(s)" in capsys.readouterr().out  # ... the minify command should too


# ------------------------------------------------------------------- routes / run
def test_routes_command_lists_mounts_and_routes(manage, capsys):
    run(manage, "routes")
    out = capsys.readouterr().out
    assert re.search(r"^MOUNT\s+/static\s+static$", out, re.MULTILINE)
    assert not re.search(r"^MOUNT\s+/media\b", out, re.MULTILINE)  # media is served behind the login
    assert re.search(r"^GET\s+/healthz\s+healthz$", out, re.MULTILINE)
    assert re.search(r"^POST\s+/auth/login\s+login$", out, re.MULTILINE)
    assert re.search(r"^GET\s+/chat\s+chat_page$", out, re.MULTILINE)
    assert re.search(r"^GET\s+/v1/models\s+list_models$", out, re.MULTILINE)


@pytest.fixture
def fake_uvicorn(monkeypatch, manage):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(run=lambda app, **kw: calls.append({"app": app, **kw})))
    if sys.platform == "win32":
        import ctypes

        monkeypatch.setattr(ctypes.windll.kernel32, "SetConsoleCtrlHandler", lambda *a: 1)
    return calls


def _patch_settings(monkeypatch, manage, **kwargs) -> Settings:
    settings = Settings(**kwargs)
    monkeypatch.setattr(manage, "_settings", lambda: settings)
    return settings


def test_run_command_development_defaults(manage, fake_uvicorn, monkeypatch):
    settings = _patch_settings(monkeypatch, manage, APP_ENV="development", HOST="127.0.0.1", PORT=8123,
                               FORWARDED_ALLOW_IPS="10.0.0.1", LOG_LEVEL="WARNING")
    run(manage, "run")
    [call] = fake_uvicorn
    assert call["app"] == "app.main:asgi"  # the app behind the Socket.IO server
    assert call["reload"] is True and call["workers"] is None
    assert call["reload_dirs"] == [str(ROOT / "app")]
    assert (call["host"], call["port"]) == ("127.0.0.1", 8123)
    assert call["proxy_headers"] is True and call["forwarded_allow_ips"] == settings.FORWARDED_ALLOW_IPS
    assert call["server_header"] is False
    assert call["log_level"] == "warning"


def test_run_command_options(manage, fake_uvicorn, monkeypatch, capsys):
    _patch_settings(monkeypatch, manage, APP_ENV="development")
    run(manage, "run", "--host", "192.0.2.10", "--port", "9000", "--workers", "4")
    assert fake_uvicorn[-1]["reload"] is False and fake_uvicorn[-1]["workers"] == 4  # several workers: no reload
    assert (fake_uvicorn[-1]["host"], fake_uvicorn[-1]["port"]) == ("192.0.2.10", 9000)

    run(manage, "run", "--reload", "--workers", "3")
    assert "cannot be combined" in capsys.readouterr().out
    assert fake_uvicorn[-1]["reload"] is True and fake_uvicorn[-1]["workers"] is None


def test_run_command_without_reload_as_the_launcher_starts_it(manage, fake_uvicorn, monkeypatch):
    # scripts/elvin.ps1 start: `manage.py run --no-reload`, HOST/PORT from .env.
    _patch_settings(monkeypatch, manage, APP_ENV="development", HOST="0.0.0.0", PORT=8777, RELOAD=None)  # noqa: S104
    run(manage, "run", "--no-reload")
    call = fake_uvicorn[-1]
    assert call["reload"] is False and call["reload_dirs"] is None and call["workers"] == 1
    assert (call["host"], call["port"]) == ("0.0.0.0", 8777)  # noqa: S104


def test_run_command_in_production(manage, fake_uvicorn, monkeypatch):
    _patch_settings(monkeypatch, manage, APP_ENV="production", SECRET_KEY="p" * 40, ALLOWED_HOSTS=["example.com"],
                    WORKERS=3)
    run(manage, "run")
    assert fake_uvicorn[-1]["reload"] is False
    assert fake_uvicorn[-1]["workers"] == 3
    assert fake_uvicorn[-1]["reload_dirs"] is None


# ------------------------------------------------- database error classification
def _driver_error(class_name: str, **attributes: Any) -> Exception:
    error = type(class_name, (Exception,), {})("driver says no")
    for key, value in attributes.items():
        setattr(error, key, value)
    return error


@pytest.mark.parametrize(("error", "kind", "hint_part"), [
    (_driver_error("InvalidPasswordError"), "wrong password", "password in DATABASE_URL"),
    (_driver_error("X", sqlstate="28P01"), "wrong password", "password in DATABASE_URL"),
    (_driver_error("InvalidAuthorizationSpecificationError"), "user not allowed", "database user"),
    (_driver_error("X", sqlstate="28000"), "user not allowed", "database user"),
    (_driver_error("InvalidCatalogNameError"), "database does not exist", "Create the database"),
    (ConnectionRefusedError("refused"), None, "docker compose up -d db"),
])
def test_database_errors_are_classified_with_a_matching_hint(manage, error, kind, hint_part):
    wrapped = RuntimeError("connect failed")
    wrapped.__cause__ = error  # SQLAlchemy wraps the driver's exception
    assert manage._db_error_kind(wrapped) == kind
    assert hint_part in manage._db_error_hint(wrapped)


# ------------------------------------------------------------------- init-db / db
def table_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


@pytest.fixture
def scratch_db(tmp_path, monkeypatch, manage):
    """A new, empty SQLite database made the active DATABASE_URL (migrations/env.py reads it from the
    settings); Alembic is told to leave the test's logging configuration alone."""
    path = tmp_path / "scratch.db"
    use_settings(DATABASE_URL=sqlite_url(path))
    real_config = manage._alembic_config

    def quiet_config():
        cfg = real_config()
        cfg.attributes["configure_logger"] = False
        return cfg

    monkeypatch.setattr(manage, "_alembic_config", quiet_config)
    return path


def test_init_db_creates_the_schema_then_only_upgrades(manage, scratch_db, capsys):
    run(manage, "init-db")
    assert "Tables created from the models (create_all) and marked as migrated (alembic stamp head)." in \
        capsys.readouterr().out
    tables = table_names(scratch_db)
    assert set(Base.metadata.tables) <= tables
    assert "alembic_version" in tables  # the history now exists ...

    run(manage, "init-db")  # ... so a second run only applies pending migrations
    assert "Database is up to date (alembic upgrade head)." in capsys.readouterr().out
    assert table_names(scratch_db) == tables


def test_init_db_adopts_a_database_built_by_db_auto_create(manage, scratch_db, capsys):
    from app.db.init_db import create_all
    from app.db.session import build_engine

    async def auto_create() -> None:  # what the app's startup does with DB_AUTO_CREATE=true
        engine = build_engine(sqlite_url(scratch_db))
        try:
            await create_all(engine)
        finally:
            await engine.dispose()

    asyncio.run(auto_create())
    with sqlite3.connect(scratch_db) as conn:
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('kept', '\"yes\"')")
    assert "alembic_version" not in table_names(scratch_db)

    run(manage, "init-db")
    assert "marked as migrated (alembic stamp head)" in capsys.readouterr().out
    assert "alembic_version" in table_names(scratch_db)
    with sqlite3.connect(scratch_db) as conn:  # existing rows are kept
        assert conn.execute("SELECT value FROM app_settings WHERE key = 'kept'").fetchone() == ('"yes"',)


def test_init_db_create_all_restores_missing_tables_of_a_migrated_database(manage, scratch_db, capsys):
    run(manage, "init-db")
    with sqlite3.connect(scratch_db) as conn:
        conn.execute("DROP TABLE todos")

    run(manage, "init-db")  # a migration history exists: only `alembic upgrade head`, no create_all
    assert "todos" not in table_names(scratch_db)
    run(manage, "init-db", "--create-all")
    assert "todos" in table_names(scratch_db)
    assert "marked as migrated" in capsys.readouterr().out


def test_init_db_reports_an_unreachable_database_without_the_password(manage):
    use_settings(DATABASE_URL=f"postgresql+asyncpg://elvin:s3cret-pw@{DEAD}/elvin")
    with pytest.raises(SystemExit) as info:
        run(manage, "init-db")
    message = str(info.value.code)
    assert message.startswith(f"Cannot use the database at postgresql+asyncpg://elvin:***@{DEAD}/elvin: ")
    assert "s3cret-pw" not in message
    assert "docker compose up -d db" in message


def test_db_command_writes_and_applies_migrations(manage, scratch_db, tmp_path, monkeypatch, capsys):
    # A copy of migrations/: `db revision` must never write into the real project.
    scripts = tmp_path / "migrations"
    shutil.copytree(ROOT / "migrations", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    quiet_config = manage._alembic_config

    def copied_scripts():
        cfg = quiet_config()
        cfg.set_main_option("script_location", str(scripts))
        return cfg

    monkeypatch.setattr(manage, "_alembic_config", copied_scripts)
    run(manage, "init-db")
    run(manage, "db", "revision", "-m", "add things", "--empty")
    [migration] = (scripts / "versions").glob("*.py")
    assert migration.name.endswith("_add_things.py")
    revision = re.search(r"^revision: str = ['\"]([0-9a-f]+)['\"]", migration.read_text(encoding="utf-8"),
                         re.MULTILINE)[1]

    capsys.readouterr()
    run(manage, "db", "upgrade")
    run(manage, "db", "current")
    assert revision in capsys.readouterr().out
    with sqlite3.connect(scratch_db) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(revision,)]
    run(manage, "db", "history")
    assert "add things" in capsys.readouterr().out
    run(manage, "db", "downgrade")
    with sqlite3.connect(scratch_db) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == []


# ----------------------------------------------------------------- wait-services
def test_wait_services_returns_once_the_database_answers(manage, tmp_path, capsys):
    use_settings(DATABASE_URL=sqlite_url(tmp_path / "w.db"), REDIS_ENABLED=False)
    run(manage, "wait-services", "--timeout", "5")
    assert capsys.readouterr().out == "Waiting for database ... ready\n"


def test_wait_services_gives_up_after_the_timeout(manage, capsys):
    use_settings(DATABASE_URL=f"postgresql+asyncpg://elvin:pw@{DEAD}/elvin", REDIS_ENABLED=False)
    with pytest.raises(SystemExit) as info:
        run(manage, "wait-services", "--timeout", "0")
    assert str(info.value.code).startswith("database is not reachable: ")
    assert capsys.readouterr().out.endswith(" timed out\n")


def test_wait_services_stops_at_once_on_a_wrong_password(manage, monkeypatch, capsys):
    async def wrong_password(url: str) -> Exception:
        return _driver_error("InvalidPasswordError")

    use_settings(REDIS_ENABLED=False)
    monkeypatch.setattr(manage, "_database_error", wrong_password)
    with pytest.raises(SystemExit) as info:
        run(manage, "wait-services", "--timeout", "60")
    assert "password in DATABASE_URL" in str(info.value.code)
    assert capsys.readouterr().out.endswith(" failed\n")


def test_wait_services_waits_for_redis_too(manage, tmp_path, capsys):
    use_settings(DATABASE_URL=sqlite_url(tmp_path / "w.db"), REDIS_ENABLED=True, REDIS_URL=f"redis://{DEAD}/0")
    with pytest.raises(SystemExit) as info:
        run(manage, "wait-services", "--timeout", "0")
    assert str(info.value.code).startswith("redis is not reachable: ")
    out = capsys.readouterr().out
    assert out.startswith("Waiting for database ... ready\nWaiting for redis ...") and out.endswith(" timed out\n")


# ------------------------------------------------------------------------ check
@pytest.fixture
def models_server() -> Iterator[SimpleNamespace]:
    """A throwaway OpenAI-compatible server on an ephemeral 127.0.0.1 port: GET .../models answers 200
    with a model list, everything else 404. Records the Authorization header of every request."""
    seen: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            body = json.dumps({"object": "list", "data": [{"id": "gemma", "object": "model", "created": 1,
                                                           "owned_by": "test"}]}).encode()
            self.send_response(200 if self.path.endswith("/models") else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:  # keep the test output quiet
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}", seen=seen)
    finally:
        server.shutdown()
        server.server_close()


def test_check_reports_every_elvin_ace_service(manage, models_server, tmp_path, monkeypatch, capsys):
    import app.services.llm as llm_module

    monkeypatch.setattr(llm_module, "_gateway", None)  # check builds (and closes) its own embedding client
    use_settings(
        DATABASE_URL=sqlite_url(tmp_path / "check.db"),
        REDIS_ENABLED=True, REDIS_URL=f"redis://:hunter2@{DEAD}/0",
        CLAMAV_ENABLED=False,
        GATEWAY_BASE_URL=f"{models_server.url}/v1", GATEWAY_API_KEY="gw-key-123", GATEWAY_MODEL="gemma",
        DMR_BASE_URL=f"http://{DEAD}/engines/v1",
        EMBEDDINGS_ENABLED=True, EMBEDDINGS_BACKEND="openai", LLM_ENABLED=True,
        LLM_BASE_URL=f"{models_server.url}/v1", LLM_EMBEDDING_MODEL="test-embed", EMBED_MANAGED=False,
    )
    run(manage, "check")
    out = capsys.readouterr().out

    assert "Database     : sqlite+aiosqlite:///" in out
    assert f"Redis        : redis://:***@{DEAD}/0" in out and "hunter2" not in out  # passwords masked
    assert "ClamAV       : disabled" in out
    assert f"LLM gateway  : {models_server.url}/v1  model=gemma  API key set" in out and "gw-key-123" not in out
    assert f"Model Runner : http://{DEAD}/engines/v1  models=" in out
    assert f"Embeddings   : {models_server.url}/v1  model=test-embed  768 dims (external server)" in out
    assert "[ok] database: reachable" in out
    assert re.search(r"^  \[!!\] redis: NOT reachable \(\w+\)$", out, re.MULTILINE)
    assert "[--] clamav: disabled (CLAMAV_ENABLED=false)" in out
    assert "[ok] llm gateway: reachable" in out
    assert re.search(r"^  \[!!\] model runner: NOT reachable \(\w+\)$", out, re.MULTILINE)
    assert "[ok] embedding server: reachable" in out
    assert "[!!] SECRET_KEY" not in out and "[!!] ADMIN_PASSWORD" not in out  # all secrets are set
    assert models_server.seen.count("Bearer gw-key-123") == 1  # the gateway probe sends GATEWAY_API_KEY
    assert llm_module._gateway is None  # the embedding client was closed


def test_check_reports_disabled_services_and_missing_secrets(manage, tmp_path, monkeypatch, capsys):
    use_settings(DATABASE_URL=sqlite_url(tmp_path / "check.db"), REDIS_ENABLED=False, CLAMAV_ENABLED=False,
                 GATEWAY_BASE_URL="", DMR_BASE_URL="", EMBEDDINGS_BACKEND="hash",
                 SECRET_KEY="", ADMIN_PASSWORD="", DATA_ENCRYPTION_KEY="")
    run(manage, "check")
    out = capsys.readouterr().out
    assert "[--] redis: disabled (REDIS_ENABLED=false)" in out
    assert "[--] llm gateway: not configured" in out and "[--] model runner: not configured" in out
    assert "[--] embedding server: hash backend" in out
    assert "[!!] SECRET_KEY is not set" in out
    assert "[!!] ADMIN_PASSWORD is not set: nobody can log in" in out
    assert "[!!] DATA_ENCRYPTION_KEY is not set" in out


def test_check_hints_at_a_rejected_gateway_key(manage, monkeypatch):
    import httpx

    class Rejecting:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> Rejecting:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str]) -> Any:
            return SimpleNamespace(status_code=401)

    monkeypatch.setattr(httpx, "AsyncClient", Rejecting)
    result = asyncio.run(manage._probe_openai_server("http://gw.test/v1", None, "GATEWAY_API_KEY"))
    assert result == (False, "HTTP 401 - check GATEWAY_API_KEY")


# ------------------------------------------------------------------------ embed
def _install_embedding_upstream(monkeypatch, handler) -> None:
    """Route the app's embedding client (get_llm()) to a fake OpenAI-compatible transport."""
    import app.services.llm as llm_module
    import app.services.vectors as vectors
    from app.core.config import get_settings
    from app.services.llm import LLMGateway

    http_client = openai.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(llm_module, "_gateway", LLMGateway(get_settings(), http_client=http_client))
    monkeypatch.setattr(vectors, "_QUERY_CACHE", OrderedDict())
    monkeypatch.setattr(vectors, "_embed_down_until", 0.0)  # a failure pauses embeddings for 20 s


def test_embed_command_with_the_hash_backend(manage, capsys):
    # The suite runs with EMBEDDINGS_BACKEND=hash: deterministic vectors, no server.
    run(manage, "embed", "hello world")
    out = capsys.readouterr().out
    assert "Embeddings : hash backend" in out
    assert "dim=768 norm=1.0000 first values=[" in out


def test_embed_command_uses_the_embedding_server_like_the_app(manage, monkeypatch, capsys):
    import app.services.llm as llm_module
    from app.services.vectors import TASKS

    use_settings(EMBEDDINGS_BACKEND="openai", LLM_BASE_URL="http://embed.test/v1",
                 LLM_EMBEDDING_MODEL="qwen3-embedding")
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={"object": "list", "model": "qwen3-embedding", "usage": {
            "prompt_tokens": 1, "total_tokens": 1}, "data": [{"object": "embedding", "index": 0,
                                                             "embedding": [0.5] * 1024}]})

    _install_embedding_upstream(monkeypatch, handler)
    run(manage, "embed", "hello world", "--task", "memory")
    out = capsys.readouterr().out
    assert "Embeddings : http://embed.test/v1  model=qwen3-embedding  768 dims" in out
    assert requests[0]["model"] == "qwen3-embedding"
    assert requests[0]["input"] == [f"Instruct: {TASKS['memory']}\nQuery: hello world"]  # Qwen3 query format
    assert "dim=768 norm=1.0000" in out  # Matryoshka-truncated to EMBEDDING_DIM and normalised
    assert llm_module._gateway is None  # the command closed the client of its event loop

    _install_embedding_upstream(monkeypatch, handler)
    run(manage, "embed", "a stored note", "--document")
    assert requests[-1]["input"] == ["a stored note"]  # documents get no instruction


def test_embed_command_exits_with_1_when_no_vector_comes_back(manage, monkeypatch, capsys):
    use_settings(EMBEDDINGS_BACKEND="openai", LLM_BASE_URL="http://embed.test/v1")

    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused")

    _install_embedding_upstream(monkeypatch, down)
    with pytest.raises(SystemExit) as info:
        run(manage, "embed", "hello")
    assert isinstance(info.value.code, str) and info.value.code.startswith("No vector: the embedding server")

    use_settings(EMBEDDINGS_ENABLED=False)
    with pytest.raises(SystemExit, match=r"EMBEDDINGS_ENABLED=false"):
        run(manage, "embed", "hello")


# ------------------------------------------------------------------- scan
class _FakeClamd:
    def __init__(self, signature: str | None = None, error: Exception | None = None) -> None:
        self.signature, self.error, self.scanned = signature, error, []

    async def version(self) -> str:
        return "ClamAV 1.5"

    async def scan_file(self, path: Path) -> Any:
        if self.error:
            raise self.error
        self.scanned.append(Path(path))
        return SimpleNamespace(clean=self.signature is None, signature=self.signature)


def test_scan_exit_codes_follow_clamdscan_and_paths_are_relative_to_the_callers_folder(
        manage, monkeypatch, tmp_path, capsys):
    import app.services.clamav as clamav_module

    target = tmp_path / "doc.txt"
    target.write_text("hello", encoding="utf-8")
    monkeypatch.setattr(manage, "INVOCATION_DIR", tmp_path)  # "the folder the command was run from"

    def scan(file: str, clamd: _FakeClamd) -> int:
        monkeypatch.setattr(clamav_module, "get_clamav", lambda: clamd)
        with pytest.raises(SystemExit) as info:
            manage.cmd_scan(argparse.Namespace(file=file))
        return info.value.code

    clean = _FakeClamd()
    assert scan("doc.txt", clean) == 0 and clean.scanned == [target]
    assert scan(str(target), _FakeClamd("Eicar-Test-Signature")) == 1
    assert "INFECTED: Eicar-Test-Signature" in capsys.readouterr().out
    assert scan("missing.txt", _FakeClamd()) == 2
    assert scan("doc.txt", _FakeClamd(error=clamav_module.ClamAVError("clamd is down"))) == 2
    assert "Scan failed: clamd is down" in capsys.readouterr().err
