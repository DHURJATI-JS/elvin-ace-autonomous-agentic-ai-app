"""Load Test: Locust, run headless as a subprocess against systems on this computer or the LAN.

* **Targets** are refused unless every address the host resolves to is loopback or a private LAN address
  (``LOADTEST_ALLOW_PUBLIC=true`` in .env also allows public addresses). Cloud metadata addresses, multicast /
  unspecified addresses and the app's own infrastructure (database, Redis, ClamAV, LLM gateway, Docker model
  runner, embeddings and model runtimes, the Docker engine API and Elvin Ace itself) are always refused. The
  target is checked when the test is created and again right before Locust starts.
* **Locust never runs inside the app process** (it monkey-patches with gevent): a constant locustfile is written
  next to a ``config.json`` and started with ``python -m locust --headless``. User input is only ever DATA in
  ``config.json`` - never code. The child process gets a minimal environment (no app secrets) and its own
  HOME, so no ``~/.locust.conf`` / ``.netrc`` of the user is read.
* **Live charts**: Locust writes ``run_stats_history.csv`` every second; a poller reads the new rows every ~2 s
  and pushes points (``code.loadtest.point``) to every device. At the end the per-endpoint statistics,
  failures and the history are stored with the run (CSV export).
* AI-initiated runs always need the user's approval (``code.loadtest``); runs started on the Load Test page
  require the user to confirm that they own or are authorised to test the target.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import importlib.util
import inspect
import io
import ipaddress
import json
import logging
import shutil
import socket
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models.chat import Project
from app.models.code_models import CodeLoadTest, CodeLoadTestPreset
from app.models.jobs import Job
from app.services.approvals import approval_executor, create_approval, wait_for_decision
from app.services.code import limits as L
from app.services.code.fsutil import code_data_root
from app.services.code.procs import ProcResult, base_env, run_process
from app.services.code.projects import get_project, iso
from app.services.queue import JobContext, enqueue, job_handler
from app.services.realtime import emit_user, sync

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ module limits (see the final report)
MIN_DURATION_S = 5
MAX_RUNNING_PER_PROJECT = 1
MAX_RUNNING_TOTAL = 2
MAX_BODY_BYTES = 10 * 1024
MAX_HISTORY_POINTS = 1800
MAX_FAILURE_ROWS = 100
REQUEST_TIMEOUT_S = 30
POLL_INTERVAL_S = 2.0
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")
WAITS = {"none": "no think time (maximum pressure)", "short": "0.5-1.5 s between requests",
         "realistic": "1-5 s between requests"}
ACTIVE = ("queued", "running")
OWN_NOTE = "Only load-test systems you own or are explicitly authorised to test."

#: test id -> the asyncio task running Locust (cancelling it kills the process)
_RUNNING: dict[int, asyncio.Task] = {}
#: test id -> live state while running: {"points": [...], "t0": float | None}
_LIVE: dict[int, dict[str, Any]] = {}

LOCUSTFILE = '''"""Elvin Ace load test - written by the app. All settings come from config.json (data, never code)."""
import json
from pathlib import Path

import locust.stats
from locust import HttpUser, between, constant

# one CSV row per second, flushed at once: the app draws live charts from run_stats_history.csv
locust.stats.CSV_STATS_INTERVAL_SEC = 1
locust.stats.CSV_STATS_FLUSH_INTERVAL_SEC = 1

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
WAITS = {"none": (0.0, 0.0), "short": (0.5, 1.5), "realistic": (1.0, 5.0)}
BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
TIMEOUT = float(CONFIG.get("timeout_s", 30))
VERIFY_TLS = bool(CONFIG.get("verify_tls", True))
if not VERIFY_TLS:
    import urllib3

    urllib3.disable_warnings()


def make_task(endpoint):
    method = endpoint["method"]
    path = endpoint["path"]
    name = endpoint.get("name") or path
    body = endpoint.get("body")
    send_body = body is not None and method in BODY_METHODS

    def run(user):
        kwargs = {"name": name, "timeout": TIMEOUT}
        if send_body:
            kwargs["json"] = body
        user.client.request(method, path, **kwargs)

    run.__name__ = "endpoint"
    return run


_LOW, _HIGH = WAITS.get(CONFIG.get("wait", "short"), WAITS["short"])


class ElvinAceUser(HttpUser):
    wait_time = between(_LOW, _HIGH) if _HIGH > 0 else constant(0)
    tasks = {make_task(ep): max(1, int(ep.get("weight", 1))) for ep in CONFIG["endpoints"]}

    def on_start(self):
        self.client.verify = VERIFY_TLS
'''


class TargetRefused(ValueError):
    """The load-test target is not allowed (message is safe to show)."""


class ConfigError(ValueError):
    """The load-test configuration is invalid (message is safe to show)."""


# ------------------------------------------------------------------ target allow-list
_METADATA = {ipaddress.ip_address(a) for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200",
                                               "fd00:ec2::254")}
_LAN_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_OWN_CACHE: dict[str, Any] = {"at": 0.0, "addrs": set()}


def classify(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """loopback | lan | linklocal | public | metadata | unspecified | multicast | reserved | other"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip in _METADATA:
        return "metadata"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_multicast:
        return "multicast"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "linklocal"
    if any(ip.version == net.version and ip in net for net in _LAN_NETS):
        return "lan"
    if ip.is_reserved or (isinstance(ip, ipaddress.IPv4Address) and ip == ipaddress.ip_address("255.255.255.255")):
        return "reserved"
    if ip.is_global:
        return "public"
    return "other"  # CGNAT (100.64/10), documentation and benchmarking ranges


async def _resolve(host: str, port: int) -> list[str]:
    """All addresses of ``host`` (tests monkeypatch this)."""
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=8)
    return sorted({str(info[4][0]).split("%", 1)[0] for info in infos})


def _own_addresses_sync() -> set[Any]:
    addrs: set[Any] = set()
    with contextlib.suppress(OSError, UnicodeError):
        for info in socket.getaddrinfo(socket.gethostname(), None):
            with contextlib.suppress(ValueError):
                addrs.add(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
    return addrs


async def _own_addresses() -> set[Any]:
    """Addresses of this computer (services bound to 0.0.0.0 are reachable on them too)."""
    if time.monotonic() - _OWN_CACHE["at"] > 60:
        _OWN_CACHE["addrs"] = await asyncio.to_thread(_own_addresses_sync)
        _OWN_CACHE["at"] = time.monotonic()
    return set(_OWN_CACHE["addrs"])


def _host_port(url: str, default_port: int | None = None) -> tuple[str | None, int | None]:
    try:
        parts = urlsplit(url or "")
        port = parts.port or default_port
    except ValueError:
        return None, None
    return (parts.hostname or None), port


def infrastructure() -> list[tuple[str, str | None, int]]:
    """(label, host, port) of every service the app itself depends on - never a load-test target.
    ``host=None`` means "this computer"."""
    s = get_settings()
    out: list[tuple[str, str | None, int]] = []

    def add(label: str, host: str | None, port: int | None) -> None:
        if port:
            out.append((label, host, int(port)))

    db_url = str(getattr(s, "DATABASE_URL", "") or "")
    if not db_url.startswith("sqlite"):
        default = 3306 if "mysql" in db_url.split("://", 1)[0] else 5432
        add("the app's database", *_host_port(db_url, default))
    add("the app's Redis", *_host_port(str(getattr(s, "REDIS_URL", "") or ""), 6379))
    add("the ClamAV virus scanner", getattr(s, "CLAMAV_HOST", "127.0.0.1"), getattr(s, "CLAMAV_PORT", None))
    for label, attr in (("the Gemma LLM gateway", "GATEWAY_BASE_URL"), ("the LLM gateway control API",
                                                                         "GATEWAY_CONTROL_URL"),
                        ("the Docker model runner", "DMR_BASE_URL"), ("the embeddings server", "EMBED_BASE_URL"),
                        ("the LLM endpoint", "LLM_BASE_URL"), ("the Kokoro voice server", "KOKORO_BASE_URL"),
                        ("the ACE-Step music server", "ACESTEP_URL")):
        url = str(getattr(s, attr, "") or "")
        if url:
            host, port = _host_port(url, 443 if url.startswith("https") else 80)
            add(label, host, port)
    for label, attr in (("the FLUX image runtime", "FLUX_PORT"), ("the voice runtime", "VOICE_PORT"),
                        ("the Qwen GPU coder runtime", "QWEN_GPU_PORT"), ("the reranker runtime", "RERANK_PORT")):
        add(label, None, getattr(s, attr, None))
    add("the Docker engine API", None, 2375)
    add("the Docker engine API", None, 2376)
    add("Elvin Ace itself", None, getattr(s, "PORT", None))
    return out


def _is_local_host(host: str | None) -> bool:
    if host is None:
        return True
    h = host.strip("[]").lower()
    if h in ("localhost", "0.0.0.0", "::", "127.0.0.1", "::1") or h.endswith(".localhost"):  # noqa: S104
        return True
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_unspecified
    return h == socket.gethostname().lower()


def check_syntax(url: str) -> tuple[str, str, int]:
    """Normalise a target URL (scheme://host[:port][/base]) or raise TargetRefused. Returns (url, host, port)."""
    raw = (url or "").strip()
    if not raw:
        raise TargetRefused("Enter the address of the system to test, e.g. http://127.0.0.1:8000")
    if len(raw) > 500:
        raise TargetRefused("The target address is too long.")
    if any(ord(c) < 33 for c in raw):
        raise TargetRefused("The target address may not contain spaces or control characters.")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise TargetRefused("The target address is not a valid URL (check the port).") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise TargetRefused("Only http:// and https:// targets can be load-tested.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise TargetRefused("Credentials in the target URL are not allowed.")
    host = (parts.hostname or "").strip()
    if not host:
        raise TargetRefused("The target address has no host name.")
    if parts.query or parts.fragment:
        raise TargetRefused("Give only the base address (no ?query or #fragment); add paths as endpoints.")
    port = port or (443 if scheme == "https" else 80)
    path = parts.path.rstrip("/")
    netloc = parts.netloc.lower() if not parts.netloc.startswith("[") else parts.netloc
    return urlunsplit((scheme, netloc, path, "", "")), host, int(port)


async def validate_target(url: str) -> str:
    """The normalised target URL if it may be load-tested, else :class:`TargetRefused` (user-safe message)."""
    normalized, host, port = check_syntax(url)
    literal: Any = None
    with contextlib.suppress(ValueError):
        literal = ipaddress.ip_address(host.strip("[]"))
    if literal is not None:
        addresses = [literal]
    else:
        try:
            resolved = await _resolve(host, port)
        except (OSError, TimeoutError, UnicodeError) as exc:
            raise TargetRefused(f"Cannot resolve {host} - is the name right and the machine on?") from exc
        addresses = []
        for addr in resolved:
            with contextlib.suppress(ValueError):
                addresses.append(ipaddress.ip_address(addr))
        if not addresses:
            raise TargetRefused(f"Cannot resolve {host}.")
    allow_public = L.loadtest_allow_public()
    for ip in addresses:
        kind = classify(ip)
        if kind == "metadata":
            raise TargetRefused(f"{ip} is a cloud metadata address and can never be load-tested.")
        if kind in ("unspecified", "multicast", "reserved"):
            raise TargetRefused(f"{ip} is not a valid load-test target (use the machine's real address, "
                                "e.g. 127.0.0.1).")
        if kind in ("loopback", "lan", "linklocal"):
            continue
        if allow_public:
            continue
        raise TargetRefused(f"{host} resolves to {ip}, which is outside this computer and your local network. "
                            "Load tests are limited to this computer and the LAN (set LOADTEST_ALLOW_PUBLIC=true "
                            "in .env only for public servers you are authorised to test).")
    await _check_infrastructure(host, port, addresses)
    return normalized


async def _check_infrastructure(host: str, port: int, addresses: list[Any]) -> None:
    own = await _own_addresses()
    target_local = any(classify(ip) == "loopback" or ip in own for ip in addresses) or _is_local_host(host)
    for label, infra_host, infra_port in infrastructure():
        if infra_port != port:
            continue
        if _is_local_host(infra_host):
            if target_local:
                raise TargetRefused(f"Port {port} on this computer is {label} - Elvin Ace never load-tests its "
                                    "own infrastructure.")
            continue
        infra_addrs: set[Any] = set()
        with contextlib.suppress(ValueError):
            infra_addrs.add(ipaddress.ip_address(str(infra_host).strip("[]")))
        if not infra_addrs and infra_host:
            with contextlib.suppress(OSError, TimeoutError, UnicodeError):
                for addr in await _resolve(str(infra_host), infra_port):
                    with contextlib.suppress(ValueError):
                        infra_addrs.add(ipaddress.ip_address(addr))
        if (infra_host or "").lower() == host.lower() or any(ip in infra_addrs for ip in addresses):
            raise TargetRefused(f"{host}:{port} is {label} - Elvin Ace never load-tests its own infrastructure.")


# ------------------------------------------------------------------ configuration
def _int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{field} must be a number.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field} must be a number.") from exc
    if number != int(number):
        raise ConfigError(f"{field} must be a whole number.")
    return int(number)


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalised configuration or :class:`ConfigError` with a user-safe message."""
    if not isinstance(cfg, dict):
        raise ConfigError("The load-test configuration must be an object.")
    users = _int(cfg.get("users", 10), "Users")
    if not 1 <= users <= L.LOADTEST_MAX_USERS:
        raise ConfigError(f"Users must be between 1 and {L.LOADTEST_MAX_USERS}.")
    raw_rate = cfg.get("spawn_rate")
    if raw_rate in (None, ""):
        spawn_rate = float(min(users, 10))
    else:
        try:
            spawn_rate = float(raw_rate)
        except (TypeError, ValueError) as exc:
            raise ConfigError("Spawn rate must be a number.") from exc
    max_rate = min(users, L.LOADTEST_MAX_SPAWN_RATE)
    if not 0 < spawn_rate <= max_rate:
        raise ConfigError(f"Spawn rate must be above 0 and at most {max_rate:g} users per second.")
    duration = _int(cfg.get("duration_s", cfg.get("duration", 60)), "Duration")
    if not MIN_DURATION_S <= duration <= L.LOADTEST_MAX_DURATION_S:
        raise ConfigError(f"Duration must be between {MIN_DURATION_S} and {L.LOADTEST_MAX_DURATION_S} seconds.")
    wait = str(cfg.get("wait") or "short")
    if wait not in WAITS:
        raise ConfigError("Think time must be none, short or realistic.")
    endpoints_in = cfg.get("endpoints")
    if not isinstance(endpoints_in, list) or not endpoints_in:
        raise ConfigError("Add at least one endpoint (method + path).")
    if len(endpoints_in) > L.LOADTEST_MAX_ENDPOINTS:
        raise ConfigError(f"At most {L.LOADTEST_MAX_ENDPOINTS} endpoints per load test.")
    endpoints: list[dict[str, Any]] = []
    for n, ep in enumerate(endpoints_in, 1):
        if not isinstance(ep, dict):
            raise ConfigError(f"Endpoint {n} is invalid.")
        method = str(ep.get("method") or "GET").strip().upper()
        if method not in METHODS:
            raise ConfigError(f"Endpoint {n}: method must be one of {', '.join(METHODS)}.")
        path = str(ep.get("path") or "").strip()
        if not path.startswith("/") or path.startswith("//") or "://" in path:
            raise ConfigError(f"Endpoint {n}: the path must start with / (e.g. /api/items) - no host or scheme.")
        if len(path) > 500 or any(ord(c) < 33 or c == "\\" for c in path):
            raise ConfigError(f"Endpoint {n}: the path is too long or contains spaces/control characters.")
        weight = _int(ep.get("weight", 1), f"Endpoint {n} weight")
        if not 1 <= weight <= L.LOADTEST_MAX_WEIGHT:
            raise ConfigError(f"Endpoint {n}: weight must be between 1 and {L.LOADTEST_MAX_WEIGHT}.")
        name = str(ep.get("name") or "").strip()
        if len(name) > 80 or any(ord(c) < 32 for c in name):
            raise ConfigError(f"Endpoint {n}: the name must be at most 80 characters on one line.")
        item: dict[str, Any] = {"method": method, "path": path, "weight": weight, "name": name}
        body = ep.get("body")
        if isinstance(body, str):
            body = body.strip()
            if body:
                try:
                    body = json.loads(body)
                except ValueError as exc:
                    raise ConfigError(f"Endpoint {n}: the body must be valid JSON.") from exc
            else:
                body = None
        if body is not None and method in BODY_METHODS:
            if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > MAX_BODY_BYTES:
                raise ConfigError(f"Endpoint {n}: the JSON body is larger than {MAX_BODY_BYTES // 1024} KB.")
            item["body"] = body
        endpoints.append(item)
    return {"users": users, "spawn_rate": round(spawn_rate, 3), "duration_s": duration, "wait": wait,
            "verify_tls": bool(cfg.get("verify_tls", True)), "endpoints": endpoints}


# ------------------------------------------------------------------ process
def run_dir(test_id: int) -> Path:
    return code_data_root() / "loadtests" / str(int(test_id))


def build_command(folder: Path, target: str, cfg: dict[str, Any]) -> list[str]:
    """The Locust command line (no shell; every value is a separate argument)."""
    return [sys.executable, "-m", "locust", "-f", str(folder / "locustfile.py"), "--headless",
            "-u", str(int(cfg["users"])), "-r", f"{float(cfg['spawn_rate']):g}", "-t", f"{int(cfg['duration_s'])}s",
            "--host", target, "--csv", str(folder / "run"), "--csv-full-history", "--only-summary",
            "--stop-timeout", "5", "--exit-code-on-error", "0", "--loglevel", "WARNING"]


def build_env(folder: Path) -> dict[str, str]:
    """Minimal environment: no app secrets, and HOME inside the run folder (no user ~/.locust.conf/.netrc)."""
    return base_env({"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(folder),
                     "USERPROFILE": str(folder)})


def write_run_files(folder: Path, cfg: dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "locustfile.py").write_text(LOCUSTFILE, encoding="utf-8")
    data = {**cfg, "timeout_s": REQUEST_TIMEOUT_S}
    (folder / "config.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def locust_available() -> bool:
    return importlib.util.find_spec("locust") is not None


# ------------------------------------------------------------------ CSV parsing
def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN -> None


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


PERCENTILE_KEYS = (("50%", "p50"), ("66%", "p66"), ("75%", "p75"), ("80%", "p80"), ("90%", "p90"), ("95%", "p95"),
                   ("98%", "p98"), ("99%", "p99"), ("99.9%", "p999"), ("99.99%", "p9999"), ("100%", "p100"))


def _stats_row(row: dict[str, str]) -> dict[str, Any]:
    requests = int(_num(row.get("Request Count")) or 0)
    failures = int(_num(row.get("Failure Count")) or 0)
    out: dict[str, Any] = {
        "method": row.get("Type") or "", "name": row.get("Name") or "", "requests": requests, "failures": failures,
        "fail_ratio": round(failures / requests, 4) if requests else 0.0,
        "median_ms": _round(_num(row.get("Median Response Time"))),
        "avg_ms": _round(_num(row.get("Average Response Time"))),
        "min_ms": _round(_num(row.get("Min Response Time"))), "max_ms": _round(_num(row.get("Max Response Time"))),
        "avg_size": _round(_num(row.get("Average Content Size"))),
        "rps": _round(_num(row.get("Requests/s")), 2), "fail_s": _round(_num(row.get("Failures/s")), 2),
    }
    for column, key in PERCENTILE_KEYS:
        out[key] = _round(_num(row.get(column)))
    return out


def parse_stats_csv(text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Locust ``*_stats.csv`` -> (aggregated totals, per-endpoint rows)."""
    total: dict[str, Any] = {}
    endpoints: list[dict[str, Any]] = []
    for row in csv.DictReader(io.StringIO(text)):
        if not row.get("Name"):
            continue
        item = _stats_row(row)
        if row.get("Name") == "Aggregated" and not row.get("Type"):
            total = item
        else:
            endpoints.append(item)
    return total, endpoints


def parse_failures_csv(text: str) -> list[dict[str, Any]]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        if not row.get("Name") and not row.get("Error"):
            continue
        out.append({"method": row.get("Method") or "", "name": row.get("Name") or "",
                    "error": (row.get("Error") or "")[:500], "occurrences": int(_num(row.get("Occurrences")) or 0)})
        if len(out) >= MAX_FAILURE_ROWS:
            break
    return out


def history_points(rows: list[dict[str, str]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """Aggregated history rows -> chart points. ``state`` carries t0 and the previous totals between calls, so
    requests/s and failures/s are exact per-interval rates."""
    points: list[dict[str, Any]] = []
    for row in rows:
        if row.get("Name") != "Aggregated" or row.get("Type"):
            continue
        ts = _num(row.get("Timestamp"))
        if ts is None:
            continue
        total = int(_num(row.get("Total Request Count")) or 0)
        fails = int(_num(row.get("Total Failure Count")) or 0)
        prev = state.get("prev")
        if prev is not None and ts <= prev[0]:
            continue
        if state.get("t0") is None:
            state["t0"] = ts
        if prev is not None:
            dt = ts - prev[0]
            rps = max(0.0, (total - prev[1]) / dt)
            fail_s = max(0.0, (fails - prev[2]) / dt)
        else:
            rps = _num(row.get("Requests/s")) or 0.0
            fail_s = _num(row.get("Failures/s")) or 0.0
        state["prev"] = (ts, total, fails)
        points.append({"t": int(ts - state["t0"]), "users": int(_num(row.get("User Count")) or 0),
                       "rps": round(rps, 2), "fail_s": round(fail_s, 2), "p50": _round(_num(row.get("50%"))),
                       "p95": _round(_num(row.get("95%"))), "avg": _round(_num(row.get("Total Average Response Time"))),
                       "requests": total, "failures": fails})
    return points


class HistoryTail:
    """Reads only the rows appended to ``run_stats_history.csv`` since the last call (never a partial line)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.partial = b""
        self.header: list[str] | None = None

    def read_new(self) -> list[dict[str, str]]:
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
                self.offset = fh.tell()
        except OSError:
            return []
        data = self.partial + chunk
        lines = data.split(b"\n")
        self.partial = lines.pop()
        rows: list[dict[str, str]] = []
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if not line:
                continue
            fields = next(csv.reader([line]))
            if self.header is None:
                self.header = fields
                continue
            if len(fields) == len(self.header):
                rows.append(dict(zip(self.header, fields, strict=True)))
        return rows


def downsample(points: list[dict[str, Any]], limit: int = MAX_HISTORY_POINTS) -> list[dict[str, Any]]:
    if len(points) <= limit:
        return points
    step = len(points) / limit
    return [points[int(i * step)] for i in range(limit - 1)] + [points[-1]]


# ------------------------------------------------------------------ serialisation + CSV export
def test_dict(t: CodeLoadTest, *, full: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": t.id, "project_id": t.project_id, "name": t.name, "target": t.target, "config": t.config or {},
        "status": t.status, "stats": t.stats or {}, "error": t.error, "job_id": t.job_id,
        "running": t.id in _RUNNING, "created_at": iso(t.created_at), "finished_at": iso(t.finished_at),
    }
    if full:
        live = _LIVE.get(t.id)
        data["endpoints"] = t.endpoints or []
        data["history"] = list(live["points"]) if live and t.status in ACTIVE else (t.history or [])
        data["failures"] = t.failures or []
    return data


def _cell(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_csv(test: CodeLoadTest, kind: str = "stats") -> str:
    """Per-endpoint statistics (or ``kind="history"``: the time series) as CSV, safe to open in a spreadsheet."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    if kind == "history":
        writer.writerow(["second", "users", "requests_per_s", "failures_per_s", "p50_ms", "p95_ms", "avg_ms",
                         "total_requests", "total_failures"])
        for p in test.history or []:
            writer.writerow([p.get("t"), p.get("users"), p.get("rps"), p.get("fail_s"), p.get("p50"), p.get("p95"),
                             p.get("avg"), p.get("requests"), p.get("failures")])
        return buf.getvalue()
    header = ["Type", "Name", "Requests", "Failures", "Failure ratio", "Median ms", "Average ms", "Min ms", "Max ms",
              "Average size (bytes)", "Requests/s", "Failures/s", *[k for k, _ in PERCENTILE_KEYS]]
    writer.writerow(header)
    rows = list(test.endpoints or [])
    if test.stats:
        rows.append({**test.stats, "method": "", "name": "Aggregated"})
    for r in rows:
        writer.writerow([_cell(r.get("method", "")), _cell(r.get("name", "")), r.get("requests"), r.get("failures"),
                         r.get("fail_ratio"), r.get("median_ms"), r.get("avg_ms"), r.get("min_ms"), r.get("max_ms"),
                         r.get("avg_size"), r.get("rps"), r.get("fail_s"), *[r.get(key) for _, key in PERCENTILE_KEYS]])
    failures = test.failures or []
    if failures:
        writer.writerow([])
        writer.writerow(["Failure method", "Failure name", "Error", "Occurrences"])
        for f in failures:
            writer.writerow([_cell(f.get("method", "")), _cell(f.get("name", "")), _cell(f.get("error", "")),
                             f.get("occurrences")])
    return buf.getvalue()


# ------------------------------------------------------------------ lifecycle
async def _maybe(fn: Any, *args: Any) -> None:
    """Call an optional (sync or async) progress callback; a UI hiccup never breaks the test."""
    if fn is None:
        return
    with contextlib.suppress(Exception):
        res = fn(*args)
        if inspect.isawaitable(res):
            await res


async def _log(ctx: Any, message: str, level: str = "info") -> None:
    """Terminal line: JobContext.log(message, level) or ToolContext.log(message)."""
    if isinstance(ctx, JobContext):
        with contextlib.suppress(Exception):
            await ctx.log(message, level=level, source="loadtest")
        return
    await _maybe(getattr(ctx, "log", None), message)


async def reconcile(db: AsyncSession, tests: list[CodeLoadTest]) -> bool:
    """Runs left 'queued'/'running' by a restart or a crashed job are closed (they never stay stuck)."""
    changed = False
    now = datetime.now(UTC)
    for t in tests:
        if t.status not in ACTIVE or t.id in _RUNNING:
            continue
        job = await db.get(Job, t.job_id) if t.job_id else None
        if job is None:
            created = t.created_at or now
            created = created if created.tzinfo else created.replace(tzinfo=UTC)
            if t.job_id is None and now - created < timedelta(seconds=90):
                continue  # just created: the job id is being recorded
            t.status = "failed"
        elif job.status in ("queued", "running", "waiting"):
            continue  # still alive (queued, or running in a worker)
        else:
            t.status = "stopped" if job.status == "cancelled" else "failed"
        t.error = t.error or "interrupted (the app restarted or the job ended before the test finished)"
        t.finished_at = now
        changed = True
    if changed:
        await db.commit()
    return changed


async def _active_counts(db: AsyncSession, project_id: int) -> tuple[int, int]:
    rows = (await db.execute(select(CodeLoadTest).where(CodeLoadTest.status.in_(ACTIVE)))).scalars().all()
    await reconcile(db, list(rows))
    active = [r for r in rows if r.status in ACTIVE]
    return sum(1 for r in active if r.project_id == project_id), len(active)


async def start(db: AsyncSession, project: Project, *, target: str, config: dict[str, Any], name: str = "",
                user_id: int | None = None, enqueue_job: bool = True) -> CodeLoadTest:
    """Validate, store and queue a load test (job ``code.loadtest``). ``enqueue_job=False`` = caller runs it."""
    target = await validate_target(target)
    cfg = validate_config(config)
    per_project, total = await _active_counts(db, project.id)
    if per_project >= MAX_RUNNING_PER_PROJECT:
        raise ConfigError("A load test is already running for this project - stop it or wait until it ends.")
    if total >= MAX_RUNNING_TOTAL:
        raise ConfigError(f"At most {MAX_RUNNING_TOTAL} load tests can run at the same time.")
    host = urlsplit(target).netloc
    label = (name or "").strip()[:120] or f"{cfg['users']} users → {host}"
    test = CodeLoadTest(project_id=project.id, name=label, target=target, config=cfg, status="queued")
    db.add(test)
    # Committed before the job exists (the worker must see it). No refresh afterwards: created_at comes back
    # with the INSERT, and a read transaction left open here would go stale while enqueue() writes.
    await db.commit()
    if enqueue_job:
        try:
            job_id = await enqueue("code.loadtest", {"test_id": test.id}, title=f"Load test: {label}"[:200],
                                   lane="background", user_id=user_id)
        except Exception:
            test.status = "failed"
            test.error = "could not queue the load test"
            test.finished_at = datetime.now(UTC)
            await db.commit()
            raise
        test.job_id = job_id
        await db.commit()
    await sync(user_id, "code_loadtest", "create", test.id, test_dict(test))
    return test


async def _set_status(test_id: int, user_id: int | None, **fields: Any) -> CodeLoadTest | None:
    async with get_sessionmaker()() as db:
        test = await db.get(CodeLoadTest, test_id)
        if test is None:
            return None
        for key, value in fields.items():
            setattr(test, key, value)
        await db.commit()
        data = test_dict(test)
    await sync(user_id, "code_loadtest", "update", test_id, data)
    return test


async def run(test_id: int, *, ctx: Any = None, user_id: int | None = None) -> dict[str, Any]:
    """Run a queued load test right here (the job handler and the AI tool call this). Never raises for a failed
    test - the result says what happened. A Stop (``stop_test``) kills Locust and keeps the partial results."""
    user_id = user_id if user_id is not None else getattr(ctx, "user_id", None)
    async with get_sessionmaker()() as db:
        test = await db.get(CodeLoadTest, test_id)
        if test is None:
            raise ValueError("load test not found")
        if test.status != "queued":
            return {"ok": False, "test_id": test_id, "status": test.status, "error": "this load test already ran"}
        target, raw_cfg, project_id = test.target, dict(test.config or {}), test.project_id
    try:
        if not locust_available():
            raise ConfigError("Locust is not installed in the app's Python environment (pip install locust).")
        target = await validate_target(target)  # re-checked right before launching
        cfg = validate_config(raw_cfg)
    except ValueError as exc:
        await _set_status(test_id, user_id, status="failed", error=str(exc)[:500], finished_at=datetime.now(UTC))
        await _log(ctx, f"Load test refused: {exc}", "error")
        return {"ok": False, "test_id": test_id, "project_id": project_id, "status": "failed", "error": str(exc)}

    folder = run_dir(test_id)
    shutil.rmtree(folder, ignore_errors=True)
    await asyncio.to_thread(write_run_files, folder, cfg)
    live: dict[str, Any] = {"points": [], "state": {}, "tail": HistoryTail(folder / "run_stats_history.csv")}
    _LIVE[test_id] = live
    await _set_status(test_id, user_id, status="running", error=None)
    await _maybe(getattr(ctx, "step", None), f"Load test: {cfg['users']} users → {target} for {cfg['duration_s']} s")
    started = time.monotonic()

    async def poll() -> None:
        while True:
            await asyncio.sleep(POLL_INTERVAL_S)
            rows = await asyncio.to_thread(live["tail"].read_new)
            points = history_points(rows, live["state"])
            for point in points:
                live["points"].append(point)
                await emit_user(user_id, "code.loadtest.point", {"test_id": test_id, "project_id": project_id,
                                                                 **point})
            elapsed = time.monotonic() - started
            await _maybe(getattr(ctx, "progress", None), min(0.99, elapsed / max(1, cfg["duration_s"])), None)

    poller = asyncio.ensure_future(poll())
    proc = asyncio.ensure_future(run_process(build_command(folder, target, cfg), timeout=cfg["duration_s"] + 90,
                                             env=build_env(folder), cwd=str(folder), max_output=60_000))
    _RUNNING[test_id] = proc
    result: ProcResult | None = None
    stopped = False
    outer_cancelled = False
    try:
        result = await proc
    except asyncio.CancelledError:
        stopped = True
        task = asyncio.current_task()
        outer_cancelled = bool(task is not None and task.cancelling())
    finally:
        _RUNNING.pop(test_id, None)
        poller.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await poller
    finalize = asyncio.ensure_future(_finalize(test_id, project_id, folder, live, result, stopped, user_id, ctx))
    summary = await asyncio.shield(finalize)  # a second cancel leaves the finalisation running on its own
    if outer_cancelled:
        raise asyncio.CancelledError()
    return summary


async def _finalize(test_id: int, project_id: int, folder: Path, live: dict[str, Any], result: ProcResult | None,
                    stopped: bool, user_id: int | None, ctx: Any) -> dict[str, Any]:
    try:
        rows = await asyncio.to_thread(live["tail"].read_new)
        live["points"].extend(history_points(rows, live["state"]))

        def read(name: str) -> str:
            path = folder / name
            return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

        total, endpoints = parse_stats_csv(await asyncio.to_thread(read, "run_stats.csv"))
        failures = parse_failures_csv(await asyncio.to_thread(read, "run_failures.csv"))
        error: str | None = None
        if stopped:
            status = "stopped"
        elif result is None:
            status, error = "failed", "the load test did not run"
        elif result.error:
            status, error = "failed", result.error
        elif result.timed_out:
            status, error = "failed", "Locust did not finish in time and was stopped"
        elif result.returncode != 0:
            tail = "\n".join(result.output.strip().splitlines()[-6:])
            status, error = "failed", f"Locust exited with code {result.returncode}: {tail}"[:500]
        else:
            status = "done"
            if not total.get("requests"):
                error = "No request was completed - is the target running and reachable?"
        async with get_sessionmaker()() as db:
            test = await db.get(CodeLoadTest, test_id)
            if test is None:
                return {"ok": False, "test_id": test_id, "status": "deleted"}
            test.status = status
            test.stats = total
            test.endpoints = endpoints
            test.history = downsample(live["points"])
            test.failures = failures
            test.error = error[:500] if error else None
            test.finished_at = datetime.now(UTC)
            await db.commit()
            data = test_dict(test)
            await _prune(db, project_id)
        await sync(user_id, "code_loadtest", "update", test_id, data)
        if status == "done":
            await _log(ctx, f"Load test finished: {total.get('requests', 0)} requests, {total.get('failures', 0)} "
                            f"failures, {total.get('rps') or 0} req/s, p95 {total.get('p95')} ms", "ok")
        elif status == "failed":
            await _log(ctx, f"Load test failed: {error}", "error")
        summary = {"ok": status == "done", "test_id": test_id, "project_id": project_id, "status": status,
                   "error": error, "requests": total.get("requests", 0), "failures": total.get("failures", 0),
                   "fail_ratio": total.get("fail_ratio", 0.0), "rps": total.get("rps"), "p50_ms": total.get("p50"),
                   "p95_ms": total.get("p95"), "max_ms": total.get("max_ms"),
                   "endpoints": [{k: e.get(k) for k in ("method", "name", "requests", "failures", "p95", "rps")}
                                 for e in endpoints[:10]]}
        return summary
    finally:
        _LIVE.pop(test_id, None)
        shutil.rmtree(folder, ignore_errors=True)


async def _prune(db: AsyncSession, project_id: int) -> None:
    rows = (await db.execute(select(CodeLoadTest.id).where(CodeLoadTest.project_id == project_id,
                                                           CodeLoadTest.status.not_in(ACTIVE))
                             .order_by(CodeLoadTest.id.desc()).offset(L.LOADTEST_RUNS_KEPT))).scalars().all()
    for old_id in rows:
        old = await db.get(CodeLoadTest, old_id)
        if old is not None:
            await db.delete(old)
    if rows:
        await db.commit()


async def stop_test(db: AsyncSession, test: CodeLoadTest, *, user_id: int | None = None) -> dict[str, Any]:
    """Stop a queued or running test: Locust is killed, partial results are kept."""
    task = _RUNNING.get(test.id)
    if task is not None and not task.done():
        task.cancel()
        return {"ok": True, "status": "stopping"}
    if test.status not in ACTIVE:
        return {"ok": False, "status": test.status, "error": "this load test is not running"}
    job = await db.get(Job, test.job_id) if test.job_id else None
    own_job = job is not None and job.kind == "code.loadtest"
    test.status = "stopped"
    test.error = test.error or "stopped before it started"
    test.finished_at = datetime.now(UTC)
    await db.commit()  # our write first: the job cancel below writes through another session
    if own_job and test.job_id:
        from app.services.queue import cancel

        await cancel(test.job_id)  # a queued job will never start; a job elsewhere is told to stop
    await sync(user_id, "code_loadtest", "update", test.id, test_dict(test))
    return {"ok": True, "status": "stopped"}


def delete_files(test_id: int) -> None:
    shutil.rmtree(run_dir(test_id), ignore_errors=True)


@job_handler("code.loadtest", lane="background", timeout_s=L.LOADTEST_MAX_DURATION_S + 300, max_attempts=1,
             title="Load test")
async def _job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await run(int(payload["test_id"]), ctx=ctx)


# ------------------------------------------------------------------ AI-initiated runs (always approved first)
def _endpoints_from_paths(paths: list[str] | None) -> list[dict[str, Any]]:
    clean = [str(p).strip() for p in (paths or ["/"]) if str(p).strip()][:L.LOADTEST_MAX_ENDPOINTS]
    return [{"method": "GET", "path": p if p.startswith("/") else "/" + p, "weight": 1, "name": ""}
            for p in (clean or ["/"])]


def _preview_items(target: str, cfg: dict[str, Any]) -> list[str]:
    items = [f"Target: {target}", f"Users: {cfg['users']} (spawn rate {cfg['spawn_rate']:g}/s)",
             f"Duration: {cfg['duration_s']} s", f"Think time: {WAITS[cfg['wait']]}"]
    for ep in cfg["endpoints"][:12]:
        items.append(f"{ep['method']} {ep['path']} (weight {ep['weight']})")
    if len(cfg["endpoints"]) > 12:
        items.append(f"… and {len(cfg['endpoints']) - 12} more endpoints")
    items.append(OWN_NOTE)
    return items


@approval_executor("code.loadtest")
async def _approved(db: AsyncSession, approval: Any) -> dict[str, Any]:
    """Runs when the user approves an AI-requested load test that no job is waiting for: queue it."""
    data = approval.payload or {}
    async with get_sessionmaker()() as session:
        project = await session.get(Project, int(data.get("project_id") or 0))
        if project is None:
            return {"ok": False, "error": "the project no longer exists"}
        test = await start(session, project, target=str(data.get("target") or ""), config=data.get("config") or {},
                           name=str(data.get("name") or ""), user_id=data.get("user_id"))
        return {"ok": True, "test_id": test.id, "job_id": test.job_id, "url": _url(project.id, test.id)}


def _url(project_id: int, test_id: int) -> str:
    return f"/code/p/{project_id}/loadtest?test={test_id}"


async def tool_load_test(ctx: Any, project: Any, target: str, users: int = 10, duration: int = 30,
                         spawn_rate: float | None = None, paths: list[str] | None = None) -> dict[str, Any]:
    """AI tool: load-test ``target`` - ALWAYS after the user's approval (permission dialog with the plan)."""
    try:
        cfg = validate_config({"users": users, "spawn_rate": spawn_rate, "duration_s": duration,
                               "endpoints": _endpoints_from_paths(paths)})
        target = await validate_target(target)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    async with get_sessionmaker()() as db:
        try:
            proj = await get_project(db, project)
        except LookupError as exc:
            return {"ok": False, "error": str(exc)}
        project_id, project_name = proj.id, proj.name
    user_id = getattr(ctx, "user_id", None)
    job_id = getattr(ctx, "job_id", None)
    title = f"Load-test {urlsplit(target).netloc} with {cfg['users']} users for {cfg['duration_s']} s"
    summary = (f"Elvin wants to run a **Locust load test** for project **{project_name}** against `{target}`.\n\n"
               f"{OWN_NOTE} A load test can slow down or crash the target while it runs.")
    payload = {"project_id": project_id, "target": target, "config": cfg, "name": "", "user_id": user_id}
    appr = await create_approval("code.loadtest", title, summary, payload=payload,
                                 preview={"items": _preview_items(target, cfg)}, risk="high", job_id=job_id,
                                 chat_id=getattr(ctx, "chat_id", None),
                                 skill=getattr(ctx, "skill", None) or "code-agent", ttl_s=L.APPROVAL_TTL_S,
                                 user_id=user_id)
    if not job_id:
        return {"ok": True, "pending_approval": appr.id, "status": "awaiting approval",
                "message": "The load test waits for your approval in the permission dialog; it runs only after "
                           "you approve it.", "url": f"/code/p/{project_id}/loadtest"}
    await _maybe(getattr(ctx, "step", None), "Waiting for your approval to start the load test…")
    decision = await wait_for_decision(appr.id, timeout=L.APPROVAL_TTL_S)
    if decision != "approved":
        return {"ok": False, "status": decision, "error": f"The load test was not run ({decision})."}
    async with get_sessionmaker()() as db:
        proj = await db.get(Project, project_id)
        if proj is None:
            return {"ok": False, "error": "the project no longer exists"}
        try:
            test = await start(db, proj, target=target, config=cfg, user_id=user_id, enqueue_job=False)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        test.job_id = job_id
        await db.commit()
        test_id = test.id
    result = await run(test_id, ctx=ctx, user_id=user_id)
    await _mark_approval(appr.id, result)
    url = _url(project_id, test_id)
    result.update({"url": url, "artifacts": [{"type": "link", "url": url, "title": "Load test results"}]})
    return result


async def _mark_approval(approval_id: int, result: dict[str, Any]) -> None:
    from app.models.approvals import Approval

    with contextlib.suppress(Exception):
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, approval_id)
            if appr is not None and appr.status == "approved":
                appr.status = "executed" if result.get("ok") else "failed"
                appr.result = {k: result.get(k) for k in ("ok", "test_id", "status", "error", "requests", "failures")}
                await db.commit()


async def count_presets(db: AsyncSession, project_id: int) -> int:
    return int((await db.execute(select(func.count()).select_from(CodeLoadTestPreset)
                                 .where(CodeLoadTestPreset.project_id == project_id))).scalar_one())
