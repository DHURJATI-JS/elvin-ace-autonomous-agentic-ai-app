"""Run the Locust stress test headless against the running Elvin Ace and store the results for /results.

Usage (from the project folder, with the app running)::

    .venv/Scripts/python.exe scripts/stress/run_stress.py --users 10 --spawn-rate 2 --run-time 60s --name smoke
    .venv/Scripts/python.exe scripts/stress/run_stress.py --users 50 --run-time 5m --no-ai      # skip LLM endpoints
    .venv/Scripts/python.exe scripts/stress/run_stress.py --with-media    # + one FLUX image / ACE-Step track (GPU)
    .venv/Scripts/python.exe scripts/stress/run_stress.py --ui            # + the UI check at phone/tablet/desktop width
    .venv/Scripts/python.exe scripts/stress/run_stress.py --host http://127.0.0.1:18977 --env-file my-test.env
    .venv/Scripts/python.exe scripts/stress/run_stress.py --import data/results/run-20261216-101500.json

What it does:
1. reads the admin login from the instance's env file (``.env``, or ``--env-file`` for another instance; never
   printed) and hands it to Locust through environment variables; with ``--env-file`` the run is also stored in that
   instance's database (the file becomes ``ENV_FILE`` before any app module is imported),
2. creates a temporary API key for the /v1 scenarios (revoked again at the end),
3. runs ``locust --headless`` with CSV output (``--csv-full-history``) into <DATA_DIR>/results/<run>/; the
   locustfile exercises every built-in feature (one ``[feature]`` group each) and writes a coverage file,
4. parses the CSV files (app/services/stress_results.py), builds the feature coverage table
   (stress_coverage.py: feature -> requests, failures, p95, covered/skipped with the reason), prints it, writes
   <DATA_DIR>/results/<run>.json (with a ``coverage`` field) and stores the run in the ``stress_runs`` table,
5. tells every open /results page about the new run (Socket.IO through Redis), and prints a short summary.

``--ui`` (optional, after the load): a headless browser signs in, opens the main pages at phone, tablet and desktop
width and records layout problems (overflow, overlaps, small buttons, contrast), script errors and load times
(scripts/stress/ui_check.py). It only looks: nothing is clicked and the pages cannot send a changing request. The
result is stored with the run and shown in the "UI check" section of /results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[2]
LOCUSTFILE = Path(__file__).with_name("locustfile.py")
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from stress_coverage import (  # noqa: E402 - the folder is put on sys.path just above
    COVERAGE_MARKER,
    build_coverage,
    coverage_lines,
    coverage_marker,
)

#: ``endpoints`` entry that carries the UI check in the ``stress_runs`` row (app/routers/results.py reads it).
UI_MARKER = "__ui__"
MAX_USERS = 500
MAX_ENDPOINTS = 300  # app/services/stress_results.py keeps this many endpoint rows


def parse_duration(text: str) -> int:
    """'90', '90s', '5m', '1h30m' -> seconds."""
    text = text.strip().lower()
    if text.isdigit():
        return int(text)
    parts = re.findall(r"(\d+)\s*([hms])", text)
    if not parts or "".join(f"{n}{u}" for n, u in parts) != re.sub(r"\s+", "", text):
        raise ValueError(f"invalid duration: {text!r} (use e.g. 60s, 5m, 1h30m)")
    return sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts)


def read_login(env_file: Path, *, prefer_environment: bool = True) -> tuple[str, str]:
    """The admin login of the instance under test. ``prefer_environment``: ADMIN_USERNAME / ADMIN_PASSWORD already
    set in the process environment win (how .env values reach a running app); False for another instance's file."""
    from dotenv import dotenv_values

    values = dotenv_values(env_file) if env_file.is_file() else {}
    env = os.environ if prefer_environment else {}
    user = (env.get("ADMIN_USERNAME") or values.get("ADMIN_USERNAME") or "admin").strip()
    password = env.get("ADMIN_PASSWORD") or values.get("ADMIN_PASSWORD") or ""
    return user, password


def use_env_file(path: str) -> Path:
    """Point the app settings at another instance's env file (must happen before ``app`` is imported)."""
    env_path = Path(path).expanduser().resolve()
    if not env_path.is_file():
        raise FileNotFoundError(f"env file not found: {env_path}")
    if "app.core.config" in sys.modules and os.environ.get("ENV_FILE") != str(env_path):
        print("note: the app settings were already loaded in this process - --env-file only selects the login")
    os.environ["ENV_FILE"] = str(env_path)
    return env_path


def build_command(*, host: str, users: int, spawn_rate: float, run_time_s: int, csv_prefix: Path,
                  ai: bool, media: bool = False) -> list[str]:
    """The Locust command line (an argument list - no shell is ever involved)."""
    cmd = [sys.executable, "-m", "locust", "-f", str(LOCUSTFILE), "--headless", "-u", str(users),
           "-r", str(spawn_rate), "-t", f"{run_time_s}s", "--host", host, "--csv", str(csv_prefix),
           "--csv-full-history", "--only-summary", "--exit-code-on-error", "0", "--stop-timeout", "15",
           "--loglevel", "WARNING"]
    excluded = [t for t, on in (("ai", ai), ("media", media)) if not on]
    if excluded:
        cmd += ["--exclude-tags", *excluded]
    return cmd


def read_sidecar(path: Path) -> dict[str, Any] | None:
    """The locustfile's coverage file (None when Locust did not get far enough to write it)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def with_coverage(run: dict[str, Any], sidecar: dict[str, Any] | None) -> dict[str, Any]:
    """``run`` + its ``coverage`` table (and the cleanup report of the locustfile, if any)."""
    run["coverage"] = build_coverage(run.get("endpoints") or [], sidecar)
    if sidecar and sidecar.get("cleanup"):
        run["cleanup"] = sidecar["cleanup"]
    return run


def db_copy(run: dict[str, Any]) -> dict[str, Any]:
    """The run as stored in ``stress_runs``: the coverage table and the UI check travel as the first ``endpoints``
    entries (they have no columns of their own; /results serves them from there)."""
    endpoints = [e for e in run.get("endpoints") or []
                 if not (isinstance(e, dict) and e.get("name") in (COVERAGE_MARKER, UI_MARKER))]
    markers = []
    rows, ui = run.get("coverage"), run.get("ui")
    if isinstance(rows, list) and rows:
        markers.append(coverage_marker(rows))
    if isinstance(ui, dict) and ui.get("rows"):
        markers.append({"method": "", "name": UI_MARKER, "kind": "ui", "requests": 0, "failures": 0,
                        "failure_pct": 0.0, "errors": [], "ui": ui})
    return {**run, "endpoints": [*markers, *endpoints[: MAX_ENDPOINTS - len(markers)]]}


def ui_check(host: str, user: str, password: str, pages: str = "") -> dict[str, Any] | None:
    """The read-only UI check against ``host``; None (with the reason printed) when it could not run. It never fails
    the stress run."""
    from ui_check import Options, UiCheckError, check

    try:
        return asyncio.run(check(Options(host=host, user=user, password=password,
                                         pages=tuple(p.strip() for p in pages.split(",") if p.strip())), log=print))
    except (UiCheckError, ImportError) as exc:
        print(f"UI check skipped: {exc}", file=sys.stderr)
        return None


async def _temp_api_key(name: str) -> tuple[int, str] | None:
    from app.db.session import dispose_engine, get_sessionmaker
    from app.services.api_keys import create_key

    try:  # each asyncio.run() has its own loop: never keep pooled connections across them
        async with get_sessionmaker()() as db:
            row, raw = await create_key(db, name)
            await db.commit()
            return row.id, raw
    finally:
        await dispose_engine()


async def _drop_api_key(key_id: int) -> None:
    from app.db.session import dispose_engine, get_sessionmaker
    from app.models.system import ApiKey

    try:
        async with get_sessionmaker()() as db:
            row = await db.get(ApiKey, key_id)
            if row is not None:
                await db.delete(row)
                await db.commit()
    finally:
        await dispose_engine()


async def store(run: dict[str, Any]) -> int:
    from app.db.session import dispose_engine, get_sessionmaker
    from app.services.stress_results import save_run

    try:
        async with get_sessionmaker()() as db:
            row = await save_run(db, db_copy(run))
            await db.commit()
            run_id = row.id
    finally:
        await dispose_engine()
    await notify_pages(run_id)
    return run_id


async def notify_pages(run_id: int) -> None:
    """Best effort: emit the same ``sync`` event the app emits, through the shared Socket.IO Redis channel."""
    try:
        import socketio

        from app.core.config import get_settings

        s = get_settings()
        if not s.REDIS_ENABLED:
            return
        mgr = socketio.AsyncRedisManager(s.REDIS_URL, channel=f"{s.cache_prefix}-sio", write_only=True)
        await mgr.emit("sync", {"entity": "stress_run", "action": "create", "id": run_id, "data": None,
                                "t": time.time()})
        await asyncio.sleep(0.3)
    except Exception as exc:  # noqa: BLE001 - best effort: pages also refresh the next time they load
        print(f"(live refresh of open /results pages skipped: {type(exc).__name__})")


def summary_lines(run: dict[str, Any]) -> list[str]:
    fails = run["failures"]
    pct = 100.0 * fails / run["requests"] if run["requests"] else 0.0
    lines = [f"{run['name']}: {run['users']} users | {run['duration_s']} s | {run['requests']} requests | "
             f"{fails} failures ({pct:.2f}%) | {run['rps']:.2f} req/s",
             f"latency p50 {run['p50_ms']:.0f} ms | p95 {run['p95_ms']:.0f} ms | p99 {run['p99_ms']:.0f} ms | "
             f"max {run['max_ms']:.0f} ms"]
    endpoints = [e for e in run["endpoints"] if e.get("name") != COVERAGE_MARKER]
    worst = sorted(endpoints, key=lambda e: e.get("p95", 0), reverse=True)[:5]
    for e in worst:
        lines.append(f"  slowest p95 {e.get('p95', 0):>7.0f} ms  {e.get('method', ''):<6} {e['name']}  "
                     f"({e.get('requests', 0)} req, {e.get('failures', 0)} failed)")
    for f in run.get("failures_detail", [])[:5]:
        lines.append(f"  failure x{f['occurrences']}: {f['method']} {f['name']} - {f['error'][:120]}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", default=os.environ.get("ELVIN_STRESS_HOST", "http://127.0.0.1:8777"))
    ap.add_argument("--env-file", default="", help="env file of the instance under test (default: .env); its "
                                                   "login is used and the run is stored in its database")
    ap.add_argument("--users", type=int, default=10)
    ap.add_argument("--spawn-rate", type=float, default=2.0)
    ap.add_argument("--run-time", default="60s")
    ap.add_argument("--name", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--no-ai", action="store_true", help="skip the endpoints that call the language model")
    ap.add_argument("--with-media", action="store_true",
                    help="also generate one FLUX image and one ACE-Step track (GPU-heavy, off by default)")
    ap.add_argument("--ui", action="store_true", help="afterwards open the main pages at phone, tablet and desktop "
                                                      "width and record layout problems and load times (read-only)")
    ap.add_argument("--ui-pages", default="", help="with --ui: page keys of ui_check.py, comma separated, or 'all'")
    ap.add_argument("--no-db", action="store_true", help="only write the JSON file")
    ap.add_argument("--import", dest="import_json", default="", help="store an earlier run JSON in the database")
    args = ap.parse_args(argv)

    env_file = BASE_DIR / ".env"
    if args.env_file:
        try:
            env_file = use_env_file(args.env_file)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    from app.services.stress_results import parse_locust_csv, results_dir, write_json

    if args.import_json:
        run = json.loads(Path(args.import_json).read_text(encoding="utf-8"))
        run_id = asyncio.run(store(run))
        print(f"stored {args.import_json} as run #{run_id} - open /results?run={run_id}")
        return 0

    if not 1 <= args.users <= MAX_USERS:
        ap.error(f"--users must be 1-{MAX_USERS}")
    run_time_s = parse_duration(args.run_time)
    if args.users > 50:
        print(f"note: {args.users} users is a heavy test - make sure nobody depends on this instance right now")
    user, password = read_login(env_file, prefer_environment=not args.env_file)
    if not password:
        print(f"ADMIN_PASSWORD is not set in {env_file.name} - cannot log in", file=sys.stderr)
        return 2

    try:  # fail fast: a run against an app that is down would only record connection errors
        import requests

        if requests.get(f"{args.host.rstrip('/')}/healthz", timeout=10).status_code != 200:
            raise RuntimeError("health check failed")
    except Exception as exc:  # noqa: BLE001 - reported to the user, the run continues
        print(f"Elvin Ace is not reachable at {args.host} ({type(exc).__name__}) - start it first. Nothing was run.",
              file=sys.stderr)
        return 2

    stamp = time.strftime("run-%Y%m%d-%H%M%S")
    out_dir = results_dir() / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    coverage_file = out_dir / "coverage.json"
    extras = [x for x, on in (("no AI", args.no_ai), ("with media", args.with_media)) if on]
    name = args.name or f"{args.users} users, {run_time_s} s" + "".join(f", {x}" for x in extras)
    env = {**os.environ, "ELVIN_STRESS_USER": user, "ELVIN_STRESS_PASSWORD": password,
           "ELVIN_STRESS_AI": "0" if args.no_ai else "1", "ELVIN_STRESS_MEDIA": "1" if args.with_media else "0",
           "ELVIN_STRESS_COVERAGE_FILE": str(coverage_file), "ELVIN_STRESS_USERS": str(args.users),
           "PYTHONUTF8": "1"}
    env.pop("ELVIN_STRESS_API_KEY", None)
    key_id = None
    if not args.no_db:
        try:
            made = asyncio.run(_temp_api_key(f"stress test {stamp}"))
            if made:
                key_id, env["ELVIN_STRESS_API_KEY"] = made
        except Exception as exc:  # noqa: BLE001 - reported to the user, the run continues
            print(f"(no temporary API key - the /v1 scenarios are skipped: {type(exc).__name__})")
    cmd = build_command(host=args.host, users=args.users, spawn_rate=args.spawn_rate, run_time_s=run_time_s,
                        csv_prefix=out_dir / "locust", ai=not args.no_ai, media=args.with_media)
    print(f"running Locust: {args.users} users, spawn {args.spawn_rate}/s, {run_time_s} s against {args.host}"
          + (f" ({', '.join(extras)})" if extras else ""))
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, env=env, cwd=str(BASE_DIR), timeout=run_time_s + 300, check=False)  # noqa: S603 - fixed argument list, no shell
    finally:
        if key_id is not None:
            try:
                asyncio.run(_drop_api_key(key_id))
            except Exception as exc:  # noqa: BLE001 - reported to the user, the run continues
                print(f"warning: could not remove the temporary API key #{key_id}: {exc}")
    if proc.returncode not in (0, 1):
        print(f"Locust exited with code {proc.returncode}", file=sys.stderr)
    sidecar = read_sidecar(coverage_file)
    if sidecar and sidecar.get("error"):
        print(f"Locust stopped early: {sidecar['error']}", file=sys.stderr)
    try:
        run = parse_locust_csv(out_dir / "locust", name=name, users=args.users,
                               notes=(args.notes or f"host {args.host}, wall time {time.monotonic() - started:.0f} s"
                                      + (", AI endpoints skipped" if args.no_ai else "")
                                      + (", with FLUX/ACE-Step generation" if args.with_media else "")))
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    run = with_coverage(run, sidecar)
    if args.ui or args.ui_pages:
        print("UI check: opening the pages at phone, tablet and desktop width")
        ui = ui_check(args.host, user, password, args.ui_pages)
        if ui:
            run["ui"] = ui
    path = write_json(run, results_dir(), stamp)
    print(f"results JSON: {path}")
    if not args.no_db:
        try:
            run_id = asyncio.run(store(run))
            print(f"stored as run #{run_id} - open /results?run={run_id}")
        except Exception as exc:  # noqa: BLE001 - reported to the user, the run continues
            print(f"could not store the run in the database ({type(exc).__name__}: {exc}); "
                  f"import it later with --import {path}", file=sys.stderr)
    for line in summary_lines(run):
        print(line)
    for line in coverage_lines(run["coverage"]):
        print(line)
    if run.get("ui"):
        from ui_check import summary_lines as ui_lines

        print("\n".join(ui_lines(run["ui"])))
    cleanup = run.get("cleanup") or {}
    if cleanup.get("failed"):
        print(f"cleanup: could not delete {cleanup['failed']} - look for 'stress-' items", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
