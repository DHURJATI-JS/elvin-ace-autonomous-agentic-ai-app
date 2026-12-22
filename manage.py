#!/usr/bin/env python
"""Elvin Ace command line.  Run ``python manage.py --help`` for the list of commands.

    python manage.py run                     # the web server (run.bat, scripts/elvin.ps1 start)
    python manage.py check                   # settings + Postgres, Redis, ClamAV, gateway, Model Runner, embeddings
    python manage.py system "why is it busy?" # ask about this PC: load, GPU, devices, connections (elvin --system)
    python manage.py wait-services           # wait until Postgres (and Redis) accept connections
    python manage.py init-db                 # pgvector + tables from the models, then the migration history
    python manage.py db revision -m "msg"    # autogenerate a migration (see migrations/versions/README.md)
    python manage.py embed "some text"       # embed a text the way the app does (the embedding server)
    python manage.py scan FILE               # scan a file with ClamAV
    python manage.py env-set KEY [VALUE]     # change one .env setting (--stdin for secrets)
    python manage.py gen-secret              # print a new random SECRET_KEY
    python manage.py routes                  # every route and static mount
    python manage.py minify                  # pre-build minified JS/CSS
    python manage.py add-static assets       # create + mount another PUBLIC static folder
    python manage.py new router blog         # scaffold a router/service/decorator/model/schema

.env itself (admin login, SECRET_KEY, DATA_ENCRYPTION_KEY, database password...) is written by
``python scripts/init_env.py``, which the installer (install.bat) runs.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import keyword
import math
import os
import re
import secrets
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # imported for type hints only: app.* is imported inside the commands
    from app.core.config import Settings
    from app.core.static import StaticFolder

# How this file is organised:
#   * helpers         small shared functions (.env writing, Alembic config, DB error hints, service probes)
#   * commands        one ``cmd_<name>(args)`` function per sub-command: ``env-set`` runs cmd_env_set()
#   * build_parser()  declares every sub-command with its options and binds it to its cmd_* function
# To add a command: write ``def cmd_foo(args: argparse.Namespace) -> None`` and register it in
# build_parser() with ``sub.add_parser("foo", help=...).set_defaults(func=cmd_foo)``.
#
# ``app.*`` modules are imported inside the functions, never up here: importing the settings reads and
# validates .env, so a top-level import would make every command, even gen-secret and env-set, fail on
# an invalid configuration (e.g. APP_ENV=production without SECRET_KEY). It also keeps --help fast.
#
# Who calls what: run.bat runs ``run``; scripts/elvin.ps1 start (Start-ElvinAce.bat) runs ``run --no-reload``
# in the background and Stop-ElvinAce.bat stops it. install.bat -> scripts/elvin.ps1 install writes .env with
# scripts/init_env.py and starts the services of docker-compose.yml (db, redis, clamav, kokoro; the app
# itself is not a container). .github/workflows/ci.yml runs ruff and the pytest suite, where
# tests/test_manage.py covers every command. Keep command names, options and exit codes stable.

BASE_DIR = Path(__file__).resolve().parent
# The folder the command was started from: ``scan FILE`` resolves a relative FILE from here.
INVOCATION_DIR = Path.cwd()
# Work from the project root wherever manage.py is started from: ``import app`` finds this project's
# package, and relative settings paths (a relative ENV_FILE, add-static --path...) are resolved
# inside the project.
sys.path.insert(0, str(BASE_DIR))
os.chdir(BASE_DIR)

if sys.platform == "win32":  # make Unicode output safe on legacy Windows consoles
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]


# ----------------------------------------------------------------- helpers
def _settings():
    """The app settings (.env + environment variables), imported lazily: see the note at the top."""
    from app.core.config import get_settings

    return get_settings()


def _env_path() -> Path:
    """The .env file the app reads (``ENV_FILE`` overrides the default ``<project>/.env``).

    Same rule as ``app.core.config.ENV_FILE``, repeated here so env-set never imports the settings.
    """
    return Path(os.environ.get("ENV_FILE") or (BASE_DIR / ".env"))


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` readable by the owner only (it holds secrets)."""
    # 0o600 = read/write for the owner, nothing for group/others. Given to os.open(), it is applied
    # the moment a new file is created, so the secrets are never readable by other users, even briefly.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # encoding="utf-8" writes no BOM; newline="\n" keeps LF line endings on Windows too.
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)  # also for an existing file (no effect on Windows ACLs)


def _set_env_value(key: str, value: str) -> Path:
    """Set ``key=value`` in .env (created owner-only if missing), keeping every other line; return its path.

    Used by ``env-set`` and ``add-static``.
    """
    from dotenv import set_key

    env_path = _env_path()
    if not env_path.exists():
        _write_private(env_path, "")
    # quote_mode="auto" single-quotes any value that is not purely alphanumeric, so spaces, "#",
    # quotes... read back intact.
    set_key(str(env_path), key, value, quote_mode="auto")
    # set_key() swaps in a rewritten temporary copy of the file: make sure the result is still owner-only.
    with contextlib.suppress(OSError):
        os.chmod(env_path, 0o600)
    return env_path


def _alembic_config():
    """Alembic's settings: alembic.ini plus an absolute path to migrations/.

    The database URL is not in alembic.ini: migrations/env.py takes DATABASE_URL from the app settings.
    """
    from alembic.config import Config

    # stdout given explicitly: Alembic's default is the sys.stdout of the moment alembic.config was first
    # imported, which `db current` / `db history` would write to even after sys.stdout was replaced.
    cfg = Config(str(BASE_DIR / "alembic.ini"), stdout=sys.stdout)
    cfg.set_main_option("script_location", str(BASE_DIR / "migrations"))
    return cfg


def _ok(msg: str) -> None:
    print(f"  [ok] {msg}")


def _warn(msg: str) -> None:
    print(f"  [!!] {msg}")


def _skip(msg: str) -> None:
    print(f"  [--] {msg}")


async def _database_error(url: str) -> BaseException | None:
    """``None`` when the database at ``url`` answers ``SELECT 1``, else the exception (callers classify it)."""
    from sqlalchemy import text

    from app.db.session import build_engine

    # A one-off engine, built and disposed inside the caller's event loop (connections cannot be
    # reused across asyncio.run() loops).
    engine = build_engine(url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return None
    except Exception as exc:  # noqa: BLE001 - classified by the caller
        return exc
    finally:
        await engine.dispose()


async def _redis_error(url: str) -> BaseException | None:
    """``None`` when Redis at ``url`` answers PING (2 s timeouts), else the exception."""
    from redis.asyncio import Redis

    client = Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    try:
        await client.ping()
        return None
    except Exception as exc:  # noqa: BLE001 - reported by the caller
        return exc
    finally:
        await client.aclose()


# ---------------------------------------------------------------- commands
def cmd_run(args: argparse.Namespace) -> None:
    """Start the web server (uvicorn serving ``app.main:asgi``: the app behind Socket.IO); runs until Ctrl+C.

    run.bat starts it in a console window; scripts/elvin.ps1 start (Start-ElvinAce.bat) runs
    ``run --no-reload`` in the background on HOST / PORT from .env (8777). The options override HOST /
    PORT / WORKERS / RELOAD from .env. Auto-reload restarts the server when a ``.py`` file under app/
    changes; it is on by default in development with 1 worker. .env is read only at start: restart
    after editing it.
    """
    import uvicorn

    s = _settings()
    workers = args.workers or s.WORKERS
    # --reload/--no-reload > RELOAD in .env > default: reload in development with 1 worker.
    if args.reload is not None:
        reload = args.reload
    elif s.RELOAD is not None:
        reload = s.RELOAD
    else:
        reload = not s.is_production and workers == 1
    if reload and workers > 1:
        print("Auto-reload cannot be combined with several workers: using 1 worker "
              "(set RELOAD=false or pass --no-reload to run WORKERS processes)")
        workers = 1
    if sys.platform == "win32" and (reload or workers > 1):
        # uvicorn restarts/stops worker processes with CTRL_C_EVENT; make sure this process
        # tree has Ctrl+C enabled (it is disabled when launched from some IDEs/services).
        import ctypes

        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    uvicorn.run(
        # An import string, not the app object: reload and workers import the app again in new processes.
        "app.main:asgi",
        host=args.host or s.HOST,
        port=args.port if args.port is not None else s.PORT,
        reload=reload,
        # Watch only app/; by default uvicorn would watch the whole project folder, .venv/ included.
        reload_dirs=[str(BASE_DIR / "app")] if reload else None,
        workers=None if reload else workers,
        # Trust X-Forwarded-For / X-Forwarded-Proto only from FORWARDED_ALLOW_IPS (your reverse proxy),
        # so rate limits and logs see the real client IP.
        proxy_headers=True,
        forwarded_allow_ips=s.FORWARDED_ALLOW_IPS,
        log_level=s.LOG_LEVEL.lower(),
        # No "server: uvicorn" response header: do not advertise the server software.
        server_header=False,
        # Idle keep-alive connections stay open 15 s (uvicorn's 5 s raced clients that pause 3-8 s between requests:
        # they reused a connection exactly as it was closed and got a reset).
        timeout_keep_alive=15,
        # The big WebSocket messages are the live view's JPEG frames: compressing them again gains nothing and kept the
        # event loop busy (each picture arrived ~12 ms later).
        ws_per_message_deflate=False,
        # HTTPS on the home network when SSL_CERTFILE / SSL_KEYFILE are set (scripts/make_local_cert.py).
        **_tls_options(s),
    )


def _tls_options(s: Settings) -> dict[str, str]:
    """uvicorn's TLS arguments, or nothing for plain http. Exits with a clear message when a file is missing."""
    if not s.tls_enabled:
        return {}
    for path in (s.SSL_CERTFILE, s.SSL_KEYFILE):
        if not Path(path).is_file():
            sys.exit(f"{path} does not exist - run: python scripts/make_local_cert.py (or clear SSL_CERTFILE / "
                     "SSL_KEYFILE in .env for plain http)")
    print(f"HTTPS on: certificate {s.SSL_CERTFILE}")
    return {"ssl_certfile": str(s.SSL_CERTFILE), "ssl_keyfile": str(s.SSL_KEYFILE)}


def cmd_init_db(args: argparse.Namespace) -> None:
    """Prepare the database: pgvector extension, every table, migration history.

    The schema baseline is the models in app/models, not a migration file. A database without
    migration history (new install, or one built by DB_AUTO_CREATE) gets its missing tables straight
    from the models (``metadata.create_all``) and is then recorded as migrated (``alembic stamp
    head``), the way Alembic documents building an up-to-date database from scratch. A database that
    already has a history gets only the pending migrations (``alembic upgrade head``). Safe to
    repeat. ``--create-all`` forces the create_all + stamp path. Changes the database only.
    """
    import sqlalchemy as sa
    from alembic import command
    from sqlalchemy.exc import DBAPIError

    from app.db.init_db import create_all, ensure_extensions
    from app.db.session import dispose_engine, init_engine

    s = _settings()

    # Step 1 (async): enable pgvector, list the tables that already exist, and create the missing
    # ones from the models when there is no migration history yet (or when asked to).
    async def _prepare() -> set[str]:
        engine = init_engine(s)
        try:
            async with engine.begin() as conn:
                await ensure_extensions(conn)  # PostgreSQL only; needs a superuser the first time
            async with engine.connect() as conn:
                tables = await conn.run_sync(lambda sync_conn: set(sa.inspect(sync_conn).get_table_names()))
            if args.create_all or "alembic_version" not in tables:
                await create_all(engine)
            return tables
        finally:
            await dispose_engine()

    try:
        tables = asyncio.run(_prepare())
    except (OSError, DBAPIError) as exc:
        # Server down / unknown host (OSError) or refused by PostgreSQL (DBAPIError): print a short
        # message with the password masked and a hint, instead of a traceback.
        sys.exit(f"Cannot use the database at {_redact(s.DATABASE_URL)}: {exc}\n{_db_error_hint(exc)}")
    # Step 2: Alembic. It runs outside asyncio.run() above because migrations/env.py starts its own
    # event loop, and event loops cannot be nested.
    cfg = _alembic_config()
    if args.create_all or "alembic_version" not in tables:
        # The tables now match the models, so every migration is already "applied": record that,
        # so a later `init-db` / `db upgrade` only runs migrations written after today.
        command.stamp(cfg, "head")
        print("Tables created from the models (create_all) and marked as migrated (alembic stamp head).")
        return
    command.upgrade(cfg, "head")
    print("Database is up to date (alembic upgrade head).")


def _redact(url: str) -> str:
    """``url`` with its password replaced by ``***``, safe to print (CI logs, screen sharing...)."""
    from app.utils.urls import redact_url

    return redact_url(url)


# PostgreSQL error codes (SQLSTATE) of connection errors that retrying will never fix:
# 28P01 invalid_password, 28000 invalid_authorization_specification (e.g. the role does not exist),
# 3D000 invalid_catalog_name (the database named in DATABASE_URL does not exist).
_FATAL_SQLSTATES = {"28P01": "wrong password", "28000": "user not allowed", "3D000": "database does not exist"}


def _db_error_kind(exc: BaseException) -> str | None:
    """'wrong password' / ... for errors that waiting will never fix, else None.

    SQLAlchemy wraps the driver's exception (``.orig``, ``.driver_exception``, ``__cause__``), so every
    exception in the chain is checked for a PostgreSQL error code (asyncpg ``sqlstate``, psycopg2
    ``pgcode``) or a known asyncpg exception class name.
    """
    # Follow __cause__ / __context__ links; ``seen`` stops a cyclic chain from looping forever.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for candidate in (current, getattr(current, "orig", None), getattr(current, "driver_exception", None)):
            code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
            if code in _FATAL_SQLSTATES:
                return _FATAL_SQLSTATES[code]
            name = type(candidate).__name__
            if name == "InvalidPasswordError":
                return "wrong password"
            if name == "InvalidAuthorizationSpecificationError":
                return "user not allowed"
            if name == "InvalidCatalogNameError":
                return "database does not exist"
        current = current.__cause__ or current.__context__
    return None


def _db_error_hint(exc: BaseException) -> str:
    """One line of advice printed under a database connection error (init-db, wait-services)."""
    kind = _db_error_kind(exc)
    if kind == "wrong password":
        return ("The password in DATABASE_URL does not match the database. PostgreSQL keeps the password it was "
                "first created with: restore the old POSTGRES_PASSWORD/DATABASE_URL in .env, or recreate the "
                "database volume with `docker compose down -v` (DELETES ALL DATA) and run the installer again.")
    if kind == "database does not exist":
        return "Create the database (or fix the name at the end of DATABASE_URL)."
    if kind == "user not allowed":
        return ("The database user in DATABASE_URL does not exist or may not connect. The Docker database "
                "creates POSTGRES_USER only when its volume is first initialised: use that user name in "
                "DATABASE_URL, or recreate the volume with `docker compose down -v` (DELETES ALL DATA).")
    # Anything else (server down, wrong host/port...) gets the generic hint.
    return "Start it with `docker compose up -d db` (or fix DATABASE_URL in .env)."


def cmd_db(args: argparse.Namespace) -> None:
    """Run an Alembic command: ``python manage.py db <action> [revision] [-m MESSAGE] [--empty]``.

    * ``upgrade [rev]``: apply migrations up to ``rev`` (default ``head``, the newest)
    * ``downgrade [rev]``: undo migrations (default ``-1``: only the last one)
    * ``revision -m "msg"``: write a new file in migrations/versions/, autogenerated by comparing the
      models with the database, which must be running and up to date (``--empty``: a blank file to fill
      in by hand). Review the file before committing it: autogenerate does not detect everything.
    * ``current`` / ``history``: show the database's revision / the list of migrations
    * ``stamp [rev]``: record ``rev`` (default ``head``) as applied WITHOUT running anything

    upgrade, downgrade and stamp change the database; revision only writes a file.
    """
    from alembic import command

    cfg = _alembic_config()
    if args.action == "upgrade":
        command.upgrade(cfg, args.revision or "head")
    elif args.action == "downgrade":
        command.downgrade(cfg, args.revision or "-1")
    elif args.action == "revision":
        command.revision(cfg, message=args.message or "change", autogenerate=not args.empty)
    elif args.action == "current":
        command.current(cfg, verbose=True)
    elif args.action == "history":
        command.history(cfg, verbose=False)
    elif args.action == "stamp":
        command.stamp(cfg, args.revision or "head")


def cmd_minify(args: argparse.Namespace) -> None:
    """Minify every .js / .mjs / .css file of every static folder into MINIFY_CACHE_DIR.

    Optional: the server also minifies files on first request (and at startup when
    MINIFY_PREBUILD=true). Use it to warm the cache before a deploy or to see the savings.
    Writes only to the cache folder (source files are never modified) and deletes stale cache
    files unless ``--no-clean`` is given.
    """
    from app.core.minify import AssetMinifier
    from app.core.static import StaticRegistry, parse_static_spec

    s = _settings()
    # Resolve folders exactly like the server does (~, $VARS, relative to the project).
    # create=False: a folder that does not exist is skipped, not created.
    registry = StaticRegistry()
    registry.register("static", s.STATIC_DIR, s.STATIC_URL, create=False)
    for spec in s.EXTRA_STATIC_DIRS:
        name, url, path = parse_static_spec(spec)
        registry.register(name, path, url, create=False)
    folders = [folder.directory for folder in registry]
    stats = AssetMinifier(s.MINIFY_CACHE_DIR, keep_license_comments=s.MINIFY_KEEP_LICENSE_COMMENTS).prebuild(
        folders, clean=not args.no_clean)
    print(f"Minified {stats['files']} file(s), saved {stats['bytes_saved']} bytes, "
          f"{stats['failed']} failed, {stats['stale_removed']} stale cache file(s) removed.")
    print(f"Cache: {s.MINIFY_CACHE_DIR}")


def cmd_add_static(args: argparse.Namespace) -> None:
    """Create another PUBLIC static folder and register it in EXTRA_STATIC_DIRS in .env.

    ``add-static downloads --url /files`` creates ``<project>/downloads``, served at ``/files``
    (defaults: URL ``/<name>``, folder ``<project>/<name>``; ``--path`` may point anywhere).
    Anyone can download its files without logging in: it is for public assets only (Elvin Ace keeps
    user files and media private, behind the login). Refused when a page uses the same URL prefix.
    Restart the server to start serving it.
    """
    from app.core.static import StaticRegistry, normalize_url_prefix, parse_static_spec

    s = _settings()
    name = args.name
    # EXTRA_STATIC_DIRS is one comma-separated list of "name[=url][|path]" entries (app/core/static.py).
    for label, value in (("--url", args.url), ("--path", args.path)):
        if value and any(ch in value for ch in ",|="):
            sys.exit(f"{label} must not contain ',', '|' or '=' (they separate EXTRA_STATIC_DIRS entries)")
    # Everything is validated before anything is created or written; problems end with one clear line.
    try:
        url = normalize_url_prefix(args.url) if args.url else None
        # A throw-away registry holding the folders that already exist: register() for the new folder
        # raises ValueError on a bad or duplicate name or a clashing URL prefix.
        registry = StaticRegistry()
        registry.register("static", s.STATIC_DIR, s.STATIC_URL, create=False)
        for existing in s.EXTRA_STATIC_DIRS:
            ename, eurl, epath = parse_static_spec(existing)
            registry.register(ename, epath, eurl, create=False)
        folder = registry.register(name, args.path, url, create=False)
        # A page under the same URL prefix (e.g. a folder named "auth") would stop the server starting.
        _check_page_routes(folder)
    except ValueError as exc:
        sys.exit(f"Cannot add the static folder: {exc}")
    spec = name + (f"={url}" if url else "") + (f"|{args.path}" if args.path else "")
    folder.directory.mkdir(parents=True, exist_ok=True)
    # Append to the current list (from .env or the environment; Elvin Ace's default is empty).
    _set_env_value("EXTRA_STATIC_DIRS", ",".join([*s.EXTRA_STATIC_DIRS, spec]))
    print(f"Created {folder.directory} - it will be served at {folder.url}/ after a restart.")
    # Four braces in an f-string print two: the output shows the Jinja syntax {{ ... }}.
    print(f"Templates: {{{{ static_urls.{name} }}}} -> {folder.url}   "
          f"{{{{ static('file.png', folder='{name}') }}}}")


def _check_page_routes(folder: StaticFolder) -> None:
    """``ValueError`` when a page route lives under ``folder.url`` (setup_static would refuse to start).

    Builds the app (routers are discovered exactly as at startup) without running its lifespan:
    no database or other service is contacted.
    """
    from app.core.static import StaticRegistry, _check_route_collisions
    from app.main import create_app

    only_new = StaticRegistry()
    only_new.register(folder.name, folder.directory, folder.url, create=False)
    _check_route_collisions(create_app(_settings()), only_new)


# Templates for ``python manage.py new <kind> <name>``: kind -> (file to create, its content).
# Both are filled in with str.format(): {name} "blog_post", {title} "Blog Post", {cls} "BlogPost",
# {url} "blog-post". Literal braces in the generated code are therefore doubled ({{ and }}).
_SCAFFOLDS = {
    "router": ("app/routers/{name}.py", '''"""{title} pages - auto-included, nothing to register. Behind the login."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.core.templating import render
from app.decorators.auth import CurrentUser

router = APIRouter(prefix="/{url}", tags=["{name}"])
# The sidebar entry (app/core/nav.py). Groups: Work, Create, Life, Insights, Control, System.
NAV = [{{"label": "{title}", "href": "/{url}", "icon": "circle", "group": "Work"}}]


@router.get("", response_class=HTMLResponse, name="{name}_index")
async def index(user: CurrentUser) -> HTMLResponse:
    return render("{name}/index.html", {{"title": "{title}"}})
'''),
    "service": ("app/services/{name}.py", '''"""{title} service - importable as `from app.services import ...`."""

from __future__ import annotations

__all__ = ["{name}_hello"]


async def {name}_hello(name: str = "world") -> str:
    return f"Hello, {{name}} from the {name} service"
'''),
    # "<name>_decorator.py", not "<name>.py": a module named like its function would make
    # `from app.decorators import <name>` return the module instead of the decorator.
    "decorator": ("app/decorators/{name}_decorator.py", '''"""`@{name}` decorator.

Importable as `from app.decorators import {name}` (auto-exported).
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

__all__ = ["{name}"]


def {name}(fn: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            # before
            result = await fn(*args, **kwargs)
            # after
            return result

        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    return wrapper
'''),
    "model": ("app/models/{name}.py", '''"""{title} model - picked up by create_all and Alembic autogenerate."""

from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

__all__ = ["{cls}"]


class {cls}(TimestampMixin, Base):
    __tablename__ = "{name}s"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
'''),
    "schema": ("app/schemas/{name}.py", '''"""{title} schemas - importable as `from app.schemas import {cls}In`."""

from __future__ import annotations

from pydantic import BaseModel, Field

__all__ = ["{cls}In", "{cls}Out"]


class {cls}In(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class {cls}Out({cls}In):
    id: int
'''),
}

# The page created with a new router (app/templates/<name>/index.html), also filled in with
# str.format(): {{% ... %}} and {{{{ title }}}} come out as the Jinja tags {% ... %} and {{ title }}.
# "content" is the logged-in layout of base.html (sidebar, top bar, terminal).
_ROUTER_TEMPLATE = '''{{% extends "base.html" %}}

{{% block content %}}
<section class="card p-6 m-4">
  <h1 class="text-lg font-semibold">{{{{ title }}}}</h1>
  <p class="mt-2 text-sm text-ink-muted">Edit app/templates/{name}/index.html and app/routers/{name}.py.</p>
</section>
{{% endblock %}}
'''


def cmd_new(args: argparse.Namespace) -> None:
    """Scaffold a module: ``python manage.py new <router|service|decorator|model|schema> <name>``.

    Creates one file under app/ (plus app/templates/<name>/index.html for a router) and never
    overwrites anything. Nothing needs registering: routers are included (their page requires the
    login and gets a sidebar entry) and the other modules are importable from their package
    automatically (app/core/autoload.py). A new model still needs a migration: the command prints
    the next steps.
    """
    name = args.name.strip().lower().replace("-", "_")
    # The name becomes a module (file) name, so it must be a lowercase Python identifier and not a
    # keyword ("class.py" could never be imported).
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", name) or keyword.iskeyword(name):
        sys.exit(f"Invalid name {args.name!r}: use lowercase letters, digits and _")
    path_tpl, code_tpl = _SCAFFOLDS[args.kind]
    title = name.replace("_", " ").title()
    # e.g. "blog_post" -> title "Blog Post", cls "BlogPost" (class names), url "blog-post" (URL prefix).
    values = {"name": name, "title": title, "cls": title.replace(" ", ""), "url": name.replace("_", "-")}
    target = BASE_DIR / path_tpl.format(**values)
    if target.exists():
        sys.exit(f"{target.relative_to(BASE_DIR)} already exists")
    if target.with_suffix("").is_dir():
        # A package with the same name wins over the module: the new file would never load.
        sys.exit(f"{target.with_suffix('').relative_to(BASE_DIR)}/ already exists as a package; choose another name")
    target.write_text(code_tpl.format(**values), encoding="utf-8")
    print(f"Created {target.relative_to(BASE_DIR)}")
    if args.kind == "router":
        page = BASE_DIR / "app" / "templates" / name / "index.html"
        page.parent.mkdir(parents=True, exist_ok=True)
        if not page.exists():
            page.write_text(_ROUTER_TEMPLATE.format(name=name), encoding="utf-8")
            print(f"Created {page.relative_to(BASE_DIR)}")
        print(f"Restart the server and open /{values['url']} (also in the sidebar) - no registration needed.")
    elif args.kind == "model":
        print('Now run: python manage.py db revision -m "add ' + name + '" && python manage.py db upgrade')


def _embedding_server(settings) -> str:
    """Where the app's embeddings come from (app/services/vectors.py), for ``check`` and ``embed``."""
    if not settings.EMBEDDINGS_ENABLED:
        return "disabled (EMBEDDINGS_ENABLED=false)"
    if settings.EMBEDDINGS_BACKEND == "hash":
        return f"hash backend (EMBEDDINGS_BACKEND=hash: no server, not semantic), {settings.EMBEDDING_DIM} dims"
    runtime = "started by the app" if settings.EMBED_MANAGED else "external server"
    return (f"{_redact(settings.llm_base_url)}  model={settings.LLM_EMBEDDING_MODEL}  "
            f"{settings.EMBEDDING_DIM} dims ({runtime})")


async def _probe_openai_server(base_url: str, api_key, key_name: str = "") -> tuple[bool | None, str]:
    """GET ``<base_url>/models`` of an OpenAI-compatible server. Like the LLM router's own probe
    (app/services/llm_router.py), anything below HTTP 400 means the server is up."""
    import httpx

    if not base_url:
        return None, "not configured"
    headers = {"Authorization": f"Bearer {api_key.get_secret_value()}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0), trust_env=False) as client:
            response = await client.get(base_url.rstrip("/") + "/models", headers=headers)
    except (httpx.HTTPError, OSError) as exc:
        return False, type(exc).__name__
    if response.status_code < 400:
        return True, ""
    hint = f" - check {key_name}" if key_name and response.status_code in (401, 403) else ""
    return False, f"HTTP {response.status_code}{hint}"


async def _service_report(s) -> dict[str, tuple[bool | None, str]]:
    """``{service: (reachable, detail)}`` for every service of ``check``; ``None`` = disabled / not used."""
    from app.services.clamav import ClamAVClient
    from app.services.llm import close_llm, get_llm

    async def database() -> tuple[bool | None, str]:
        error = await _database_error(s.DATABASE_URL)
        return (True, "") if error is None else (False, _db_error_kind(error) or type(error).__name__)

    async def redis() -> tuple[bool | None, str]:
        if not s.REDIS_ENABLED:
            return None, "disabled (REDIS_ENABLED=false)"
        error = await _redis_error(s.REDIS_URL)
        return (True, "") if error is None else (False, type(error).__name__)

    async def clamav() -> tuple[bool | None, str]:
        if not s.CLAMAV_ENABLED:
            return None, "disabled (CLAMAV_ENABLED=false): uploads are refused unless CLAMAV_FAIL_OPEN=true"
        client = ClamAVClient.from_settings(s)
        if not await client.ping():
            return False, ""
        version = ""
        with contextlib.suppress(Exception):
            version = (await client.version())[:80]
        return True, version

    async def embedding_server() -> tuple[bool | None, str]:
        if not s.EMBEDDINGS_ENABLED or s.EMBEDDINGS_BACKEND == "hash":
            return None, _embedding_server(s)
        if not s.LLM_ENABLED:
            return None, "disabled (LLM_ENABLED=false)"
        if await get_llm().ping():
            return True, ""
        return False, "the app starts it (EMBED_MANAGED=true): it answers while the app runs" if s.EMBED_MANAGED else ""

    async def bounded(check) -> tuple[bool | None, str]:
        try:
            return await asyncio.wait_for(check(), timeout=8)
        except TimeoutError:
            return False, "no answer within 8 s"
        except Exception as exc:  # noqa: BLE001 - a probe reports, it never stops the others
            return False, type(exc).__name__

    checks = {
        "database": database,
        "redis": redis,
        "clamav": clamav,
        "llm gateway": lambda: _probe_openai_server(s.GATEWAY_BASE_URL, s.GATEWAY_API_KEY, "GATEWAY_API_KEY"),
        "model runner": lambda: _probe_openai_server(s.DMR_BASE_URL, None),
        "embedding server": embedding_server,
    }
    try:
        results = await asyncio.gather(*(bounded(check) for check in checks.values()))
    finally:
        await close_llm()  # the shared embedding client belongs to this event loop
    return dict(zip(checks, results, strict=True))


def cmd_check(args: argparse.Namespace) -> None:
    """Print the active settings and whether each service Elvin Ace uses answers. Changes nothing.

    Shows which .env is used and every service address (passwords masked, API keys only as set /
    not set), then probes them all at once: PostgreSQL (DATABASE_URL), Redis (REDIS_URL), ClamAV
    (CLAMAV_HOST:CLAMAV_PORT), the LLM gateway (GATEWAY_BASE_URL), Docker Model Runner (DMR_BASE_URL)
    and the embedding server (LLM_BASE_URL - the llama-server the app itself starts when
    EMBED_MANAGED=true, so it answers only while the app runs). Disabled services are listed as such,
    missing secrets are reported. Exits with 0 even when a service is down: scripts that must wait
    use ``wait-services``.
    """
    from app.core.config import ENV_FILE

    s = _settings()
    clamd = s.CLAMAV_UNIX_SOCKET or f"{s.CLAMAV_HOST}:{s.CLAMAV_PORT}"
    # Every URL is printed with its password masked (CI logs, screen sharing...).
    print(f"Environment  : {s.APP_ENV} (debug={s.DEBUG})  .env: {ENV_FILE if ENV_FILE.exists() else 'missing'}")
    print(f"Database     : {_redact(s.DATABASE_URL)}")
    print(f"Redis        : {_redact(s.REDIS_URL) if s.REDIS_ENABLED else 'disabled'}")
    print(f"ClamAV       : {clamd if s.CLAMAV_ENABLED else 'disabled'}")
    print(f"LLM gateway  : {_redact(s.GATEWAY_BASE_URL)}  model={s.GATEWAY_MODEL}  "
          f"API key {'set' if s.GATEWAY_API_KEY else 'not set'}")
    print(f"Model Runner : {_redact(s.DMR_BASE_URL)}  models={s.DMR_GEMMA_MODEL}, {s.DMR_QWEN_MODEL}")
    print(f"Embeddings   : {_embedding_server(s)}")
    # 0o077 = any permission for group/others. Not checked on Windows, which uses ACLs, not mode bits.
    if os.name != "nt" and ENV_FILE.exists() and ENV_FILE.stat().st_mode & 0o077:
        _warn(f"{ENV_FILE} is readable by other users: chmod 600 {ENV_FILE}")

    for name, (ok, detail) in asyncio.run(_service_report(s)).items():
        suffix = f" ({detail})" if detail else ""
        if ok is None:
            _skip(f"{name}: {detail}")
        elif ok:
            _ok(f"{name}: reachable{suffix}")
        else:
            _warn(f"{name}: NOT reachable{suffix}")
    if not s.SECRET_KEY:
        _warn("SECRET_KEY is not set (run: python scripts/init_env.py, or python manage.py gen-secret)")
    if not s.ADMIN_PASSWORD:
        _warn("ADMIN_PASSWORD is not set: nobody can log in (run: python scripts/init_env.py)")
    if not s.DATA_ENCRYPTION_KEY:
        _warn("DATA_ENCRYPTION_KEY is not set: encrypted columns use a key derived from SECRET_KEY "
              "(run: python scripts/init_env.py before storing data; never change it afterwards)")


def cmd_system(args: argparse.Namespace) -> None:
    """Answer a question about this PC in plain text (``elvin --system "..."``). Changes nothing.

    "why is it busy?", "who is using the gpu?", "how many devices?", "are my connections ok?", "troubleshoot" (checks
    again a few times); without a question a full status report. The answers are the ones of the chat and the in-app
    terminal (app/services/system_diag.py). Repairs are made by the running app (app/services/self_heal.py).
    """
    import logging

    from app.db.session import get_engine
    from app.services import system_diag

    question = " ".join(args.question).strip()
    logging.disable(logging.WARNING)  # a service that is down is part of the answer, not of a log

    async def ask() -> dict:
        try:
            return await system_diag.answer(question, live=False)
        finally:
            with contextlib.suppress(Exception):
                await get_engine().dispose()

    try:
        result = asyncio.run(ask())
    finally:
        logging.disable(logging.NOTSET)
    print("\n".join(result["lines"]))


def cmd_gen_secret(args: argparse.Namespace) -> None:
    """Print a new random SECRET_KEY (64 URL-safe characters). Changes nothing by itself.

    To store it without the value ever appearing on a command line:
    ``python manage.py gen-secret | python manage.py env-set SECRET_KEY --stdin``.
    A new SECRET_KEY signs everybody out (session cookies are signed with it).
    """
    print(secrets.token_urlsafe(48))


def cmd_env_set(args: argparse.Namespace) -> None:
    """Set one KEY=value in .env (creates the file if needed).

    ``--stdin`` reads the value from standard input, so secrets (tokens, passwords) never
    appear on the command line where other users / process listings could see them.
    Every other line of .env is kept. Restart the server afterwards: it reads .env only at startup.
    """
    # Setting names are UPPER_CASE (letters, digits, _), as in .env.example.
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", args.key):
        sys.exit(f"Invalid key {args.key!r}")
    if args.stdin:
        value = sys.stdin.readline().rstrip("\r\n")
    elif args.value is not None:
        value = args.value
    else:
        sys.exit("Give a value or use --stdin")
    env_path = _set_env_value(args.key, value)
    print(f"{args.key} updated in {env_path.name}")


def cmd_wait_services(args: argparse.Namespace) -> None:
    """Wait until PostgreSQL (and Redis, if enabled) accept connections.

    For scripts that run right after ``docker compose up -d``: the containers need a few seconds
    (more on the very first start) before they accept connections. Retries every 2 s; exits with an
    error once ``--timeout`` seconds have passed, or at once for errors that waiting cannot fix
    (wrong password, missing database...). Changes nothing. ClamAV (slow to load its signatures)
    and the model servers are not waited for: ``check`` shows them.
    """
    import time

    s = _settings()
    # One deadline for all the services together, not --timeout per service.
    deadline = time.monotonic() + args.timeout

    # Each attempt runs in a fresh asyncio.run() event loop with its own engine / client. Errors are
    # returned, not raised, so the loop below can decide whether waiting longer makes sense.
    checks = {"database": lambda: _database_error(s.DATABASE_URL)}
    if s.REDIS_ENABLED:
        checks["redis"] = lambda: _redis_error(s.REDIS_URL)
    for name, check in checks.items():
        print(f"Waiting for {name} ...", end="", flush=True)
        # check() returns None once the service answers, else the exception it got.
        while (error := asyncio.run(check())) is not None:
            if name == "database" and _db_error_kind(error):
                # Waiting cannot fix a wrong password or a missing database: say so now.
                print(" failed")
                sys.exit(f"{name}: {error}\n{_db_error_hint(error)}")
            if time.monotonic() > deadline:
                print(" timed out")
                sys.exit(f"{name} is not reachable: {error}\nIs Docker running? (docker compose ps)")
            print(".", end="", flush=True)
            time.sleep(2)
        print(" ready")


def cmd_routes(args: argparse.Namespace) -> None:
    """List every static mount and every route: methods, path and route name (for ``url_for``).

    Handy to check that a new router was picked up. Importing app.main builds the app without
    starting it, so the database and Redis do not need to be running.
    """
    from fastapi.routing import iter_route_contexts
    from starlette.routing import Mount

    from app.main import app

    for route in app.routes:  # static mounts
        if isinstance(route, Mount):
            print(f"{'MOUNT':12} {route.path:40} {route.name}")
    # FastAPI >= 0.166 keeps included routers lazily; iter_route_contexts flattens them.
    for ctx in iter_route_contexts(app.routes):
        if isinstance(ctx.original_route, Mount):
            continue  # already listed above
        methods = ",".join(sorted(ctx.methods or [])) or "-"
        print(f"{methods:12} {ctx.path:40} {ctx.name}")


def cmd_scan(args: argparse.Namespace) -> None:
    """Scan one file with ClamAV (clamd at CLAMAV_HOST:CLAMAV_PORT) and print ``CLEAN`` or ``INFECTED: <signature>``.

    Use it to check that the scanner works, e.g. with the harmless EICAR test file. A relative path
    is resolved from the folder the command was started in. Exit codes as with clamdscan: 0 = clean,
    1 = infected, 2 = the scan itself failed (file missing, clamd unreachable, error reply...).
    """
    from app.services.clamav import ClamAVError, get_clamav

    path = Path(args.file)
    path = path if path.is_absolute() else INVOCATION_DIR / path

    async def _run() -> bool:
        client = get_clamav()
        print(f"clamd {await client.version()}")
        result = await client.scan_file(path)
        print("CLEAN" if result.clean else f"INFECTED: {result.signature}")
        return result.clean

    if not path.is_file():
        print(f"Scan failed: no such file: {path}", file=sys.stderr)
        sys.exit(2)
    try:
        clean = asyncio.run(_run())
    except ClamAVError as exc:
        print(f"Scan failed: {exc}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0 if clean else 1)


def cmd_embed(args: argparse.Namespace) -> None:
    """Embed one text the way the app does (app/services/vectors.py); print the vector's size and first values.

    Tests the embedding server: LLM_BASE_URL + LLM_EMBEDDING_MODEL, i.e. the llama-server that the app
    starts itself when EMBED_MANAGED=true (from the command line it must already be running, e.g. while
    the app runs), or the dependency-free hash backend (EMBEDDINGS_BACKEND=hash). The text is embedded
    as a search query (``--task`` picks the retrieval instruction of Qwen3 models) or, with
    ``--document``, as a stored document. Exits with 1 when no vector comes back (server down or slower
    than ``--timeout``, wrong model or dimension, embeddings disabled).
    """
    from app.services import vectors
    from app.services.llm import close_llm

    s = _settings()
    formatted = vectors.format_document(args.text) if args.document else vectors.format_query(args.text, args.task)
    # flush: a failing server logs its warning to stderr, which must come after these lines.
    print(f"Embeddings : {_embedding_server(s)}", flush=True)
    print(f"Input      : {formatted!r}", flush=True)

    async def _run() -> list[float] | None:
        try:
            if args.document:
                return await asyncio.wait_for(vectors.embed_document(args.text), timeout=args.timeout)
            return await vectors.embed_query(args.text, args.task, timeout=args.timeout)
        except TimeoutError:
            return None
        finally:
            await close_llm()  # the shared embedding client belongs to this event loop

    vector = asyncio.run(_run())
    if not vector:
        if not s.EMBEDDINGS_ENABLED:
            sys.exit("No vector: embeddings are disabled (EMBEDDINGS_ENABLED=false).")
        sys.exit(f"No vector: the embedding server did not answer within {args.timeout:g} s or failed "
                 "(see the message above; is it running? python manage.py check).")
    norm = math.sqrt(sum(v * v for v in vector))
    print(f"dim={len(vector)} norm={norm:.4f} first values={[round(v, 4) for v in vector[:6]]}")


# -------------------------------------------------------------------- main
# The query tasks of app/services/vectors.TASKS, repeated so that --help never imports the app
# (tests/test_manage.py checks that both lists match).
_EMBED_TASKS = ("chat", "dedupe", "file", "knowledge", "memory", "news", "search", "skill")


def build_parser() -> argparse.ArgumentParser:
    """Declare every sub-command and its options; ``set_defaults(func=...)`` names the cmd_* to run."""
    # --help prints the module docstring at the top of this file, then the list of sub-commands.
    parser = argparse.ArgumentParser(prog="manage.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="start the web server (uvicorn)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--workers", type=int)
    # --reload and --no-reload both set args.reload; None (neither given) lets cmd_run use RELOAD / its default.
    p.add_argument("--reload", dest="reload", action="store_true", default=None)
    p.add_argument("--no-reload", dest="reload", action="store_false")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("init-db", help="prepare the database: pgvector, tables from the models + alembic stamp "
                                         "on a new database, else alembic upgrade head")
    p.add_argument("--create-all", action="store_true",
                   help="create the missing tables from the models and stamp head, even with a migration history")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("db", help="alembic migrations")
    p.add_argument("action", choices=["upgrade", "downgrade", "revision", "current", "history", "stamp"])
    p.add_argument("revision", nargs="?")
    p.add_argument("-m", "--message")
    p.add_argument("--empty", action="store_true", help="revision without autogenerate")
    p.set_defaults(func=cmd_db)

    p = sub.add_parser("minify", help="pre-build the minified JS/CSS cache")
    p.add_argument("--no-clean", action="store_true", help="keep stale cache files")
    p.set_defaults(func=cmd_minify)

    p = sub.add_parser("add-static", help="create another PUBLIC static folder and register it in .env")
    p.add_argument("name")
    p.add_argument("--url", help="URL prefix (default /<name>)")
    p.add_argument("--path", help="folder on disk (default ./<name>)")
    p.set_defaults(func=cmd_add_static)

    p = sub.add_parser("new", help="scaffold a router/service/decorator/model/schema")
    p.add_argument("kind", choices=sorted(_SCAFFOLDS))
    p.add_argument("name")
    p.set_defaults(func=cmd_new)

    sub.add_parser("check", help="show the settings and probe Postgres, Redis, ClamAV, the LLM gateway, "
                                 "Docker Model Runner and the embedding server").set_defaults(func=cmd_check)
    p = sub.add_parser("system", help='ask about this PC: "why is it busy?", "who is using the gpu?", "how many '
                                      'devices?", "troubleshoot" (no question: full status)')
    p.add_argument("question", nargs="*")
    p.set_defaults(func=cmd_system)
    sub.add_parser("gen-secret", help="print a new random SECRET_KEY").set_defaults(func=cmd_gen_secret)

    p = sub.add_parser("env-set", help="set KEY=value in .env")
    p.add_argument("key")
    p.add_argument("value", nargs="?")
    p.add_argument("--stdin", action="store_true", help="read the value from standard input (for secrets)")
    p.set_defaults(func=cmd_env_set)

    p = sub.add_parser("wait-services", help="wait until the database (and Redis) accept connections")
    p.add_argument("--timeout", type=float, default=120, help="seconds before giving up (default 120)")
    p.set_defaults(func=cmd_wait_services)
    sub.add_parser("routes", help="list every route and static mount").set_defaults(func=cmd_routes)

    p = sub.add_parser("scan", help="scan a file with ClamAV (exit code 0 clean, 1 infected, 2 error)")
    p.add_argument("file")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("embed", help="embed a text the way the app does (the embedding server at LLM_BASE_URL)")
    p.add_argument("text")
    p.add_argument("--document", action="store_true", help="embed it as a stored document, not a search query")
    p.add_argument("--task", default="search", choices=sorted(_EMBED_TASKS),
                   help="retrieval instruction of the query (Qwen3 embedding models)")
    p.add_argument("--timeout", type=float, default=30, help="seconds to wait for the vector (default 30)")
    p.set_defaults(func=cmd_embed)
    return parser


def main(argv: list[str] | None = None) -> None:
    """Entry point: parse the command line (``argv``, default ``sys.argv``) and run the chosen command."""
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
