r"""A separate, throwaway Elvin Ace with invented data - for screenshots, UI audits and the stress test's UI check.

    .venv\Scripts\python.exe scripts\demo_instance.py up       # create, seed and start it (keeps running)
    .venv\Scripts\python.exe scripts\demo_instance.py up --ai  # ... with real answers, e.g. to record videos
    .venv\Scripts\python.exe scripts\demo_instance.py status
    .venv\Scripts\python.exe scripts\demo_instance.py restart  # after a change to Python code (keeps its data)
    .venv\Scripts\python.exe scripts\demo_instance.py exec -- .venv\Scripts\python.exe scripts\stress\run_stress.py
    .venv\Scripts\python.exe scripts\demo_instance.py down     # stop it, drop its database, flush its Redis DB

It never touches the real install:

* its own PostgreSQL database (``elvin_demo``), Redis DB (7), key prefix, data folder (``data/demo-instance/``) and
  port (8790, loopback only). :func:`assert_not_live` aborts when any of them equals the live one;
* ``.env`` is only read into memory, changed there and handed to the child process as its environment. ``ENV_FILE``
  points at a file that does not exist, so nothing in the child reads the real ``.env``;
* ``MODELS_MANAGE=false`` and every AI / GPU-gateway / mail / GitHub address is switched off: no model server is
  started, stopped or moved, and no GPU hand-over, e-mail or feed download can happen;
* ``--ai`` gives it one thing back: it may ask the gateway's chat model, as a client. It still has no control key, so it
  can never take the GPU;
* secrets are never printed or written. The demo's own (login password, session key, encryption key) are derived with
  HMAC from a random nonce of this instance and the ``.env`` SECRET_KEY, so ``exec`` and the audit tools can compute
  them again in memory while ``state.json`` holds only the nonce.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

BASE_DIR = Path(__file__).resolve().parents[1]
DEMO_DIR = BASE_DIR / "data" / "demo-instance"
STATE_FILE = DEMO_DIR / "state.json"
DB_NAME = "elvin_demo"
REDIS_DB = 7
PREFIX = "elvin-demo"
PORT = 8790
USERNAME = "demo"
#: Addresses the demo must never reach (a closed port: every call fails at once and the UI shows its offline state).
CLOSED = "http://127.0.0.1:9"
#: .env keys that are switched off in the demo: cloud keys, mail, GitHub, local model programs.
BLANK = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "HF_TOKEN", "GATEWAY_API_KEY", "GATEWAY_CONTROL_KEY",
         "LLM_API_KEY", "ACESTEP_API_KEY", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "IMAP_HOST", "IMAP_USER",
         "IMAP_PASSWORD", "MAIL_FROM", "MAIL_FROM_NAME", "KOKORO_BASE_URL", "EMBED_MODEL_PATH", "RERANK_MODEL_PATH",
         "QWEN_GPU_MODEL_PATH", "VOICE_PYTHON", "FLUX_MODEL", "FLUX_SERVER_EXE", "ACESTEP_LAUNCH", "SSL_CERTFILE",
         "SSL_KEYFILE", "APP_PUBLIC_URL", "DEVICES_SERVER_URL", "LOCAL_AGENT_SERVER_URL", "TRAINING_DIR")


class DemoError(RuntimeError):
    """A safety check failed or the instance is in the wrong state; the message says what to do."""


# ------------------------------------------------------------------------------------------------ settings
def live_env() -> dict[str, str]:
    """The owner's ``.env``, in memory only."""
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(BASE_DIR / ".env").items() if v is not None}


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(state: dict[str, Any]) -> None:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def derive(live: dict[str, str], nonce: str, what: str) -> bytes:
    """A demo secret: HMAC-SHA256 of this instance's random nonce, keyed with the .env SECRET_KEY."""
    root = live.get("SECRET_KEY") or ""
    if len(root) < 16:
        raise DemoError("SECRET_KEY is missing in .env - run scripts/init_env.py first")
    return hmac.new(root.encode(), f"elvin-demo:{nonce}:{what}".encode(), hashlib.sha256).digest()


def _with_path(url: str, path: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + path, parts.query, parts.fragment))


def demo_env(nonce: str, port: int = PORT, live: dict[str, str] | None = None, *, ai: bool = False) -> dict[str, str]:
    """The complete environment of the demo instance (contains secrets: pass it to a child process, never print it).
    ``ai``: the gateway's chat model answers."""
    live = live_env() if live is None else live
    database = live.get("DATABASE_URL") or ""
    redis = live.get("REDIS_URL") or ""
    if not database.startswith("postgresql") or not redis:
        raise DemoError("DATABASE_URL (PostgreSQL) and REDIS_URL must be set in .env")
    env = {**os.environ, **live}
    env.pop("POSTGRES_PASSWORD", None)  # only docker compose reads it (the app uses DATABASE_URL)
    env.update(dict.fromkeys(BLANK, ""))
    env.update({
        "ENV_FILE": str(DEMO_DIR / "no.env"),
        "APP_ENV": "development", "DEBUG": "false", "HOST": "127.0.0.1", "PORT": str(port), "RELOAD": "false",
        "WORKERS": "1", "ALLOWED_HOSTS": "127.0.0.1,localhost", "CORS_ORIGINS": "", "LOG_LEVEL": "WARNING",
        "PYTHONUTF8": "1",
        "DATABASE_URL": _with_path(database, DB_NAME), "POSTGRES_DB": DB_NAME, "DB_AUTO_CREATE": "true",
        "REDIS_URL": _with_path(redis, str(REDIS_DB)), "RATE_LIMIT_STORAGE_URI": "", "CACHE_KEY_PREFIX": PREFIX,
        "DATA_DIR": str(DEMO_DIR / "data"), "UPLOAD_DIR": str(DEMO_DIR / "uploads"),
        "MINIFY_CACHE_DIR": str(DEMO_DIR / "minified"), "SKILLS_DIR": str(DEMO_DIR / "skills"),
        "VOICE_HOME": str(DEMO_DIR / "voices"),
        "SECRET_KEY": base64.urlsafe_b64encode(derive(live, nonce, "session")).decode(),
        "DATA_ENCRYPTION_KEY": base64.b64encode(derive(live, nonce, "data")).decode(),
        "ADMIN_USERNAME": USERNAME, "ADMIN_PASSWORD": derive(live, nonce, "login").hex(),
        "SESSION_COOKIE": "elvin_demo_session",  # cookies ignore the port: never overwrite the live app's login
        "RATE_LIMIT_DEFAULT": "6000/minute", "RATE_LIMIT_LOGIN": "120/minute",
        # models, GPU and feeds: nothing is started, stopped, moved or downloaded
        "MODELS_MANAGE": "false", "EMBEDDINGS_BACKEND": "hash", "EMBED_BASE_URL": f"{CLOSED}/v1",
        "LLM_BASE_URL": f"{CLOSED}/v1", "GATEWAY_BASE_URL": f"{CLOSED}/v1", "GATEWAY_CONTROL_URL": CLOSED,
        "DMR_BASE_URL": f"{CLOSED}/engines/v1", "ACESTEP_URL": CLOSED,
        "EMBED_MANAGED": "false", "FLUX_ENABLED": "false", "ACESTEP_ENABLED": "false", "VOICE_ENABLED": "false",
        "QWEN_GPU_ENABLED": "false", "SELF_HEAL_ENABLED": "false", "INSIGHTS_SCHEDULER": "false",
        "LOCAL_FEEDS": "false", "TRAINING_IMPORT": "false", "BROWSER_CHANNEL": "bundled", "BROWSER_HEADLESS": "true",
    })
    if ai:  # what .env leaves out has the app's own default (an .env without GATEWAY_BASE_URL left the demo offline)
        sys.path.insert(0, str(BASE_DIR))
        from app.core.config import Settings

        for key in ("GATEWAY_BASE_URL", "GATEWAY_API_KEY", "GATEWAY_MODEL"):
            env[key] = live.get(key) or str(Settings.model_fields[key].default or "")
    return env


def assert_not_live(env: dict[str, str], live: dict[str, str]) -> None:
    """Abort when the demo would use the live database, Redis DB, data folder, port or .env."""
    def db_name(url: str) -> str:
        return urlsplit(url).path.strip("/").lower()

    def redis_id(url: str) -> tuple[str, int, str]:
        p = urlsplit(url)
        return (p.hostname or "", p.port or 6379, p.path.strip("/") or "0")

    live_data = Path(live.get("DATA_DIR") or (BASE_DIR / "data"))
    live_data = (live_data if live_data.is_absolute() else BASE_DIR / live_data).resolve()
    problems = [
        (db_name(env["DATABASE_URL"]) == db_name(live["DATABASE_URL"]), "the live database"),
        (db_name(env["DATABASE_URL"]) != DB_NAME, "a database that is not the demo's"),
        (redis_id(env["REDIS_URL"]) == redis_id(live["REDIS_URL"]), "the live Redis DB"),
        (env["CACHE_KEY_PREFIX"] == (live.get("CACHE_KEY_PREFIX") or "elvin-ace"), "the live Redis key prefix"),
        (Path(env["DATA_DIR"]).resolve() == live_data, "the live data folder"),
        (DEMO_DIR.resolve() not in Path(env["DATA_DIR"]).resolve().parents, "a data folder outside the demo's"),
        (str(env["PORT"]) == str(live.get("PORT") or "8000"), "the live port"),
        (Path(env["ENV_FILE"]).exists(), "an existing .env file"),
        (env["MODELS_MANAGE"] != "false", "the live model servers"),
    ]
    bad = [what for failed, what in problems if failed]
    if bad:
        raise DemoError("refused: the demo would use " + ", ".join(bad))


def demo_login() -> tuple[str, str, str]:
    """``(base URL, user name, password)`` of the running demo - for audit tools; keep the password in memory."""
    state = read_state()
    if not state.get("nonce"):
        raise DemoError("no demo instance - start one with: scripts/demo_instance.py up")
    env = demo_env(state["nonce"], int(state.get("port") or PORT), ai=bool(state.get("ai")))
    return f"http://127.0.0.1:{env['PORT']}", env["ADMIN_USERNAME"], env["ADMIN_PASSWORD"]


# ------------------------------------------------------------------------------------------------ services
def _pg_dsn(url: str, database: str) -> str:
    return _with_path(url.replace("postgresql+asyncpg", "postgresql", 1), database)


async def _admin_sql(live_url: str, statement: str) -> Any:
    """One statement on the server's maintenance database (``postgres``) - never on the live one."""
    import asyncpg

    con = await asyncpg.connect(_pg_dsn(live_url, "postgres"), timeout=15)
    try:
        if statement.lower().startswith("select"):
            return await con.fetchval(statement)
        return await con.execute(statement)
    finally:
        await con.close()


def database_exists(live: dict[str, str]) -> bool:
    return bool(asyncio.run(_admin_sql(live["DATABASE_URL"],
                                       f"SELECT 1 FROM pg_database WHERE datname = '{DB_NAME}'")))  # noqa: S608 - constant


def create_database(live: dict[str, str]) -> None:
    asyncio.run(_admin_sql(live["DATABASE_URL"], f'CREATE DATABASE "{DB_NAME}"'))


def drop_database(live: dict[str, str]) -> None:
    asyncio.run(_admin_sql(live["DATABASE_URL"], f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)'))


def _redis(env: dict[str, str]) -> Any:
    from redis import Redis

    client = Redis.from_url(env["REDIS_URL"], socket_connect_timeout=5, socket_timeout=10)
    if int(client.connection_pool.connection_kwargs.get("db") or 0) != REDIS_DB:
        raise DemoError("refused: not the demo's Redis DB")
    return client


def redis_foreign_keys(env: dict[str, str]) -> int:
    """Keys in the demo's Redis DB that another program wrote. Three kinds are the demo's own: its prefix, slowapi's
    counters (LIMITS...) and the app's counters with a fixed prefix (messages, jobs, double submits...). The live app
    cannot have written those: it uses another Redis DB (:func:`assert_not_live`)."""
    client = _redis(env)
    ours = (PREFIX.encode(), b"LIMITS", b"elvin-ace:")
    return sum(1 for key in client.scan_iter(count=500) if not key.startswith(ours))


def port_free(port: int) -> bool:
    import socket

    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) != 0


def process_of(state: dict[str, Any]) -> Any:
    """The running server process of ``state`` (same PID *and* same start time), or None."""
    import psutil

    try:
        proc = psutil.Process(int(state.get("pid") or 0))
        if proc.pid and abs(proc.create_time() - float(state.get("started") or 0)) < 2:
            return proc
    except (psutil.Error, ValueError):
        pass
    return None


# ------------------------------------------------------------------------------------------------ commands
def _python() -> str:
    return sys.executable


def _copy_skills() -> None:
    """The demo loads its own copy of the built-in skills: nothing it does can change skills/ of the project."""
    target = DEMO_DIR / "skills"
    if not target.exists():
        shutil.copytree(BASE_DIR / "skills" / "builtin", target / "builtin")
        (target / "custom").mkdir(parents=True, exist_ok=True)


def up(port: int, *, seed: bool = True, ai: bool = False) -> int:
    live = live_env()
    state = read_state()
    if process_of(state):
        print(f"already running: port {state['port']}, PID {state['pid']}")
        return 0
    fresh = not state.get("nonce")
    state = {"nonce": state.get("nonce") or secrets.token_hex(16), "port": port, "seeded": bool(state.get("seeded")),
             "ai": ai}
    env = demo_env(state["nonce"], port, live, ai=ai)
    assert_not_live(env, live)
    if not port_free(port):
        raise DemoError(f"port {port} is in use - pick another one with --port")
    if fresh and database_exists(live):
        raise DemoError(f"the database {DB_NAME} exists but this folder has no demo state - drop it first")
    foreign = redis_foreign_keys(env)
    if foreign:
        raise DemoError(f"Redis DB {REDIS_DB} holds {foreign} key(s) of another program")
    print(f"demo instance: database {DB_NAME} | Redis DB {REDIS_DB} | data {env['DATA_DIR']} | port {port}")
    write_state(state)
    _copy_skills()
    if not database_exists(live):
        create_database(live)
        state["seeded"] = False
    logs = DEMO_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    if seed and not state["seeded"]:
        subprocess.run([_python(), str(BASE_DIR / "scripts" / "demo_seed.py")], cwd=str(BASE_DIR), env=env,  # noqa: S603
                       check=True, timeout=600)
        state["seeded"] = True
        write_state(state)
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    with open(logs / "server.log", "ab") as log:
        proc = subprocess.Popen([_python(), str(BASE_DIR / "manage.py"), "run", "--no-reload"], cwd=str(BASE_DIR),  # noqa: S603
                                env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=flags)
    import psutil

    state.update(pid=proc.pid, started=psutil.Process(proc.pid).create_time())
    write_state(state)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise DemoError(f"the server stopped (exit code {proc.returncode}) - see {logs / 'server.log'}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as r:
                if r.status == 200:
                    print(f"running: http://127.0.0.1:{port} (PID {proc.pid})")
                    return 0
        except OSError:
            time.sleep(1)
    raise DemoError("the server did not answer within 2 minutes")


def stop(state: dict[str, Any]) -> bool:
    """Stop the demo server and its children (its own PID + start time: never another process)."""
    import psutil

    proc = process_of(state)
    if proc is None:
        return False
    family = [*proc.children(recursive=True), proc]
    for p in family:
        try:
            p.terminate()
        except psutil.Error:
            continue
    _gone, alive = psutil.wait_procs(family, timeout=20)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            continue
    return True


def down(*, keep_files: bool = False) -> int:
    live = live_env()
    state = read_state()
    if not state.get("nonce"):
        raise DemoError("no demo instance here (data/demo-instance/state.json is missing)")
    env = demo_env(state["nonce"], int(state.get("port") or PORT), live)
    assert_not_live(env, live)
    print("server stopped" if stop(state) else "server was not running")
    drop_database(live)
    print(f"database {DB_NAME} dropped")
    if redis_foreign_keys(env):
        print(f"Redis DB {REDIS_DB} also holds keys of another program: only the demo's keys are removed")
        client = _redis(env)
        for key in client.scan_iter(match=f"{PREFIX}*", count=500):
            client.delete(key)
    else:
        _redis(env).flushdb()
        print(f"Redis DB {REDIS_DB} flushed")
    if keep_files:
        STATE_FILE.unlink(missing_ok=True)
    else:
        shutil.rmtree(DEMO_DIR, ignore_errors=True)
        print(f"removed {DEMO_DIR}" if not DEMO_DIR.exists() else f"some files are left in {DEMO_DIR}")
    return 0


def run_in_demo(command: list[str]) -> int:
    """Run a command with the demo's settings in its environment (its login included, in memory only)."""
    state = read_state()
    if process_of(state) is None:
        raise DemoError("the demo instance is not running - start it with: scripts/demo_instance.py up")
    live = live_env()
    env = demo_env(state["nonce"], int(state["port"]), live, ai=bool(state.get("ai")))
    assert_not_live(env, live)
    env["ELVIN_STRESS_HOST"] = f"http://127.0.0.1:{state['port']}"
    local = BASE_DIR / command[0]  # .venv/Scripts/python.exe: Windows does not find it by a path with "/"
    command = [str(local.resolve()) if local.is_file() else command[0], *command[1:]]
    return subprocess.run(command, cwd=str(BASE_DIR), env=env, check=False).returncode  # noqa: S603


def status() -> int:
    state = read_state()
    proc = process_of(state)
    print(json.dumps({"running": proc is not None, "pid": state.get("pid") if proc else None,
                      "port": state.get("port"), "database": DB_NAME, "redis_db": REDIS_DB,
                      "seeded": state.get("seeded")}))
    return 0 if proc else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("up", help="create, seed and start the demo instance")
    p_up.add_argument("--port", type=int, default=PORT)
    p_up.add_argument("--no-seed", action="store_true", help="start it empty (to look at the empty states)")
    p_up.add_argument("--ai", action="store_true", help="real answers from the gateway's chat model (client only)")
    p_down = sub.add_parser("down", help="stop it, drop its database, flush its Redis DB, delete its files")
    p_down.add_argument("--keep-files", action="store_true", help="keep data/demo-instance (logs)")
    sub.add_parser("status")
    sub.add_parser("restart", help="stop and start the server with the current code; its data stays")
    p_exec = sub.add_parser("exec", help="run a command with the demo's settings: exec -- <command>")
    p_exec.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "up":
            return up(args.port, seed=not args.no_seed, ai=args.ai)
        if args.cmd == "down":
            return down(keep_files=args.keep_files)
        if args.cmd == "status":
            return status()
        if args.cmd == "restart":
            state = read_state()
            if not state.get("nonce"):
                raise DemoError("no demo instance - start one with: scripts/demo_instance.py up")
            stop(state)
            return up(int(state.get("port") or PORT), seed=bool(state.get("seeded")), ai=bool(state.get("ai")))
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            ap.error("exec needs a command: exec -- <command>")
        return run_in_demo(command)
    except DemoError as exc:
        print(f"demo instance: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
